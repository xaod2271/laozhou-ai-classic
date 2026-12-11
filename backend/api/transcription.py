"""Bailian speech recognition for one local microphone utterance. Audio lives in RAM."""
import asyncio
import base64
import io
import json
import re
import wave
from array import array
from contextlib import suppress
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from backend.integrations.bailian_transport import BailianClient
from backend.integrations.bailian_socket import open_bailian_socket
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

HTTP_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
LIVE_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen3-asr-flash-realtime"
# The batch API limits the Base64 field to 10 MB and the recording to 5 minutes.
MAX_WAV_BYTES = 7_499_970
MAX_SECONDS = 300
LIVE_RATE = 16_000


def contains_signal(raw):
    """Reject digital silence/near-silence. Browser VAD handles speech boundaries."""
    samples = array("h")
    samples.frombytes(raw)
    return bool(samples) and (max(samples) - min(samples)) > 32


def check_wav(data):
    try:
        with wave.open(io.BytesIO(data)) as wav:
            rate, frames = wav.getframerate(), wav.getnframes()
            if wav.getsampwidth() != 2 or wav.getnchannels() != 1 or wav.getcomptype() != "NONE":
                raise HTTPException(422, "需要单声道 16 位 PCM WAV 录音")
            if not 8_000 <= rate <= 192_000 or frames > rate * MAX_SECONDS:
                raise HTTPException(422, "录音时长或采样率超出支持范围")
            raw = wav.readframes(frames)
            if len(raw) != frames * 2:
                raise HTTPException(422, "录音数据不完整")
    except (wave.Error, EOFError, ValueError, OSError) as exc:
        raise HTTPException(422, "无法读取 WAV 录音") from exc
    return contains_signal(raw)


def cloud_event(kind, **fields):
    return json.dumps({"type": kind, "event_id": uuid4().hex, **fields})


async def relay_live(client, upstream, *, drafts=None, prepare=None):
    """Forward only microphone frames and ASR text; the browser never sees the API key."""
    await upstream.send(cloud_event("session.update", session={
        "input_audio_format": "pcm",
        "sample_rate": LIVE_RATE,
        "input_audio_transcription": {"language": "zh"},
        "turn_detection": {"type": "server_vad", "threshold": 0.0, "silence_duration_ms": 400},
    }))
    speech_seen = asyncio.Event()
    fast_finish = asyncio.get_running_loop().create_future()
    certified = None
    sent_samples = last_voiced_sample = 0

    def covers_audio(control):
        if not certified or control.get("confirmation") != certified["key"]:
            return False
        count, last = control.get("captured_samples"), control.get("last_voiced_sample")
        return (
            type(count) is int and type(last) is int and last > 0
            and count == sent_samples and last == last_voiced_sample == certified["last_voiced"]
            and last <= certified["end_ms"] * (LIVE_RATE // 1000)
            and count - last >= int(0.69 * LIVE_RATE)
        )

    async def upload():
        nonlocal sent_samples, last_voiced_sample
        finishing = False
        while True:
            message = await asyncio.wait_for(client.receive(), 12 if finishing else 25)
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect()
            frame = message.get("bytes")
            if frame is not None:
                if finishing:
                    raise ValueError("会话已结束")
                if not 0 < len(frame) <= 65_536 or len(frame) % 2:
                    raise ValueError("PCM 音频块格式错误")
                samples = memoryview(frame).cast("h")
                sent_samples += len(samples)
                # Match the microphone worklet's full-block RMS threshold in mic.js.
                if sum(v * v for v in samples) > len(samples) * (32768 * 0.012) ** 2:
                    last_voiced_sample = sent_samples
                if sent_samples > LIVE_RATE * MAX_SECONDS:
                    raise ValueError("录音过长")
                await upstream.send(cloud_event("input_audio_buffer.append",
                                                audio=base64.b64encode(frame).decode("ascii")))
            else:
                control = json.loads(message.get("text") or "null")
                if not isinstance(control, dict):
                    raise ValueError("未知录音控制消息")
                kind = control.get("type")
                if kind != ("confirm_finish" if finishing else "finish"):
                    raise ValueError("未知录音控制消息")
                if not fast_finish.done() and covers_audio(control):
                    fast_finish.set_result(control)
                if finishing:  # A confirmation can arrive after the ordinary finish was sent.
                    continue
                # For a very short turn the browser can finish before server VAD
                # acknowledges the start. Give the remote detector time to catch up.
                if sent_samples and not speech_seen.is_set():
                    with suppress(TimeoutError):
                        await asyncio.wait_for(speech_seen.wait(), 1)
                await upstream.send(cloud_event("session.finish"))
                finishing = True

    draft_id = None
    draft_text = ""
    draft_attempts = 0

    def discard_draft():
        nonlocal draft_id, draft_text
        if draft_id:
            drafts.discard(draft_id)
        draft_id, draft_text = None, ""

    async def download():
        nonlocal draft_id, draft_text, draft_attempts, certified
        parts = {}
        finalized = set()
        stopped_at = {}
        async for raw in upstream:
            event = json.loads(raw)
            kind = event["type"]
            item_id = event.get("item_id")
            if kind == "session.updated":
                await client.send_json({"type": "ready"})
            elif kind == "input_audio_buffer.speech_started":
                certified = None
                discard_draft()
                speech_seen.set()
                parts.setdefault(item_id, "")
            elif kind == "input_audio_buffer.speech_stopped":
                certified = None
                parts.setdefault(item_id, "")
                end_ms = event.get("audio_end_ms")
                if type(end_ms) is int and end_ms >= 0:
                    stopped_at[item_id] = end_ms
            elif kind == "conversation.item.input_audio_transcription.text":
                if item_id not in finalized:
                    certified = None
                    parts[item_id] = (event.get("text") or "") + (event.get("stash") or "")
                    partial = "".join(parts.values())
                    if draft_id and partial.strip() != draft_text:
                        discard_draft()
                    await client.send_json({"type": "partial", "text": partial})
            elif kind == "conversation.item.input_audio_transcription.completed":
                certified = None
                parts[item_id] = event["transcript"].strip()
                finalized.add(item_id)
                update = {"type": "partial", "text": "".join(parts.values())}
                if item_id in stopped_at and finalized == parts.keys() and item_id == next(reversed(parts)):
                    update["segment_end_ms"] = stopped_at[item_id]
                    candidate = update["text"].strip()
                    certified = {
                        "key": uuid4().hex,
                        "text": candidate,
                        "end_ms": stopped_at[item_id],
                        "last_voiced": last_voiced_sample,
                    }
                    update["confirmation"] = certified["key"]
                    if draft_id and candidate != draft_text:
                        discard_draft()
                    # Only a fully confirmed, substantive segment can prepare a request.
                    # A short vocative like “老周。” often precedes the actual question.
                    if (drafts is not None and not draft_id and draft_attempts < 2
                            and 5 <= len(candidate) <= 2000 and re.search(r"[。！？!?][”’」』\"]?$", candidate)):
                        draft_attempts += 1
                        draft_id = drafts.start(candidate, prepare)
                        draft_text = candidate
                await client.send_json(update)
            elif kind == "session.finished":
                if parts.keys() - finalized:
                    raise ValueError("实时识别不完整")
                return "".join(parts.values()).strip()
            elif kind in ("error", "conversation.item.input_audio_transcription.failed"):
                raise ValueError("实时识别未成功")
        raise OSError("识别连接提前结束")

    sender = asyncio.create_task(upload())
    receiver = asyncio.create_task(download())
    pending = {sender, receiver, fast_finish}
    fast_final = False
    try:
        while True:
            finished, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if sender in finished:
                sender.result()  # A disconnected client must never commit a turn.
            if receiver in finished:
                text = receiver.result()
                break
            if fast_finish in finished:
                # Recheck after the scheduling boundary: a newer speech_started may
                # have revoked the token in the same event-loop turn as local finish.
                if covers_audio(fast_finish.result()):
                    text = certified["text"]
                    fast_final = True
                    break
                pending.discard(fast_finish)
        final = {"type": "final", "text": text}
        if fast_final:
            final["confirmed_endpoint"] = True
        if draft_id and text == draft_text:
            final["draft_id"] = draft_id
        await client.send_json(final)
        if "draft_id" in final:
            draft_id = None
    finally:
        discard_draft()
        for task in (sender, receiver, fast_finish):
            task.cancel()
        await asyncio.gather(sender, receiver, return_exceptions=True)


def make_transcription_router(config, *, draft_prepare=None, warm_voice=None):
    router = APIRouter()

    @router.post("/api/transcribe")
    async def transcribe(request: Request):
        if request.app.state.device:
            from backend.api.meeting import local_request, session
            local_request(request)
            session(request)
        mime = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if mime not in ("audio/wav", "audio/x-wav", "audio/wave"):
            raise HTTPException(415, "请发送 WAV 录音")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_WAV_BYTES:
                raise HTTPException(413, "录音过长，请分段说话")
            data.extend(chunk)
        if not check_wav(data):
            return {"text": ""}
        key = config.get("DASHSCOPE_API_KEY")
        if not key:
            raise HTTPException(503, "请在服务配置中设置百炼 API Key")
        payload = {
            "model": "qwen3-asr-flash",
            "messages": [{"role": "user", "content": [{
                "type": "input_audio",
                "input_audio": {"data": "data:audio/wav;base64," + base64.b64encode(data).decode("ascii")},
            }]}],
            "asr_options": {"language": "zh", "enable_itn": True},
        }
        try:
            async with BailianClient(timeout=httpx.Timeout(50, connect=8)) as client:
                response = await client.post(HTTP_URL, headers={"Authorization": f"Bearer {key}"}, json=payload)
                response.raise_for_status()
            text = response.json()["choices"][0]["message"]["content"]
            if not isinstance(text, str):
                raise ValueError("识别结果格式异常")
        except httpx.HTTPStatusError as exc:
            raise HTTPException(502, f"百炼语音识别返回 HTTP {exc.response.status_code}") from None
        except (httpx.RequestError, ValueError, KeyError, TypeError, IndexError):
            raise HTTPException(502, "语音识别服务暂时不可用，请重试") from None
        return {"text": text.strip()}

    @router.websocket("/api/transcribe/live")
    async def live(client: WebSocket):
        if client.app.state.device:
            from backend.api.meeting import local_request, session
            try:
                local_request(client)
                session(client)
            except HTTPException:
                await client.close(code=1008)
                return
        origin = client.headers.get("origin")
        if origin and urlsplit(origin).netloc != client.headers.get("host"):
            await client.close(code=1008)
            return
        await client.accept()
        key = config.get("DASHSCOPE_API_KEY")
        try:
            if not key:
                await client.send_json({"type": "error", "detail": "本机缺少百炼 API Key"})
                return
            if warm_voice:
                warm_voice()
            drafts = client.app.state.drafts if draft_prepare and client.query_params.get("draft") == "1" else None
            async with open_bailian_socket(connect, LIVE_URL, additional_headers={"Authorization": f"Bearer {key}"},
                               open_timeout=6, close_timeout=1) as upstream:
                async with asyncio.timeout(MAX_SECONDS + 20):
                    await relay_live(client, upstream, drafts=drafts, prepare=draft_prepare)
        except WebSocketDisconnect:
            pass
        except (TimeoutError, OSError, WebSocketException, ValueError, KeyError, TypeError):
            with suppress(WebSocketDisconnect, RuntimeError):
                await client.send_json({"type": "error", "detail": "实时语音识别暂时不可用"})
        finally:
            with suppress(WebSocketDisconnect, RuntimeError):
                await client.close()

    return router
