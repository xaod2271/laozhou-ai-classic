"""把连续文本增量送入同一次配音任务，为播放端生成同步的视频和字幕事件。"""
import asyncio
import base64
import logging
import math
import wave
from contextlib import aclosing

import httpx
from fastapi import HTTPException

from backend.avatar.zhou_video import VideoInterrupted, ZhouVideoError
from backend.schemas import SpeechRequest
from backend.services.dialogue import SENTENCE_END, event, greeting_deltas, model_deltas, take_sentences
from backend.services.speech import read_voice_wav, synthesize
from backend.services.streaming_voice import (
    SAMPLE_RATE, VoiceStreamError, WordClock, stream_voice, trim_leading_quiet,
)
from backend.settings import DIALOGUE_STYLE, config

logger = logging.getLogger("uvicorn.error")
# Size the exceptional long-answer chunks for the local renderer, which accepts at most
# 180 seconds of PCM per job. Ordinary chat replies go to TTS together with all punctuation.
SPEECH_GROUP_CHARS = 360


class SpeechGroup:
    """One continuous synthesis task. Retain its text for pre-playback recovery."""
    def __init__(self, first):
        self.first = first
        self.through = first - 1
        self.text = ""
        self.pending = asyncio.Queue()
        self.closed = asyncio.Event()

    def append(self, text):
        self.text += text
        self.pending.put_nowait(text)

    def close(self):
        self.closed.set()
        self.pending.put_nowait(None)

    async def fragments(self):
        while (part := await self.pending.get()) is not None:
            yield part


async def buffered_speech(client, renderer, turn_id, group, offset, emit):
    """The existing full-text voice path, available before any video goes on air."""
    await group.closed.wait()
    timings = WordClock()
    audio = await synthesize(client, SpeechRequest(text=group.text, instruction=DIALOGUE_STYLE), timings=timings)
    cues = timings.take()
    if cues:
        await emit("caption", index=group.first, cues=cues)
    published = False
    try:
        wav = await read_voice_wav(client, audio["audio_url"])
        ticket = await renderer.begin_render(wav, turn_id, group.first, offset)
        clip = await asyncio.shield(ticket.early)
        await emit("audio", index=group.first, through=group.through, **audio,
                   video_url=clip["video_url"], progressive=clip["progressive"], duration=clip["duration"])
        published = True
        return (await asyncio.shield(ticket.complete))["frames"]
    except VideoInterrupted:
        raise
    except (ZhouVideoError, httpx.HTTPError, ValueError, EOFError, wave.Error):
        if not published:
            await emit("audio", index=group.first, through=group.through, **audio)
        return 0


class ClipCaptions:
    """Announce only cues belonging to the media source actually committed for playback."""
    def __init__(self, emit, index):
        self.emit, self.index = emit, index
        self.trimmed = 0.
        self.samples = 0
        self.onset = None
        self.pending = []
        self.published = False

    async def collect(self, source):
        async for block in source:
            self.pending.extend(getattr(block, "cues", ()))
            if block:
                if self.onset is None:
                    # Pin any zero/early provider cue to an actual audible sample.
                    samples = memoryview(block)[:len(block) // 2 * 2].cast("h")
                    for i, value in enumerate(samples):
                        if abs(value) > 96:
                            self.onset = (self.samples + i + 1) / SAMPLE_RATE
                            break
                    self.samples += len(samples)
                yield block

    def set_trim(self, seconds):
        self.trimmed = seconds

    async def flush(self):
        if self.published and self.pending and self.onset is not None:
            cues = [{"end": max(self.onset, cue["end"]) - self.trimmed, "text": cue["text"]}
                    for cue in self.pending]
            self.pending.clear()
            await self.emit("caption", index=self.index, cues=cues)

    async def publish(self):
        self.published = True
        await self.flush()


async def live_speech(client, renderer, turn_id, group, offset, emit, outstanding, *, region_only=False, standby=None):
    stream = stream_voice(group.fragments(), api_key=config.get("DASHSCOPE_API_KEY"),
                          voice=config.get("DASHSCOPE_VOICE_ID"), instruction=DIALOGUE_STYLE,
                          standby=standby)
    published = False
    ticket = pump = None
    captions = ClipCaptions(emit, group.first)
    try:
        async with aclosing(stream) as raw, aclosing(captions.collect(raw)) as pcm, aclosing(
                trim_leading_quiet(pcm, on_trim=captions.set_trim) if group.first == 1 else pcm) as chunks:
            # Open the local encoder in parallel with cloud synthesis. It waits on
            # the real PCM file before predicting the first mouth shape.
            ticket = await renderer.begin_stream(turn_id, group.first, offset, sample_rate=SAMPLE_RATE,
                                                 region_only=region_only)
            first_pcm = await anext(chunks, None)
            if not first_pcm:
                raise VoiceStreamError("配音服务返回了空音频")
            ticket.estimate_duration(min(180., len(group.text) / 4.8))

            async def feed_audio():
                await ticket.feed(first_pcm)
                async for block in chunks:
                    await ticket.feed(block)
                    await captions.flush()
                await captions.flush()
                return await ticket.finish_audio()

            pump = asyncio.create_task(feed_audio())
            try:
                # Watch both paths so a cloud error before the first fragment doesn't
                # leave the encoder waiting for PCM or the browser waiting for media.
                first_media = ticket.first_fragment
                await asyncio.wait((first_media, pump), return_when=asyncio.FIRST_COMPLETED)
                if pump.done():
                    pump.result()
                try:
                    pre = await asyncio.shield(first_media)
                    if pre["progressive"] and not ticket.early.done():
                        await emit("video_preload", index=group.first, video_url=pre["video_url"], progressive=True,
                                   **({"region": pre["region"]} if pre.get("region") else {}))
                    # Cloud failure while the playback buffer is filling must wake this
                    # path, rather than leaving both renderer and browser waiting.
                    if not pump.done():
                        await asyncio.wait((ticket.early, pump), return_when=asyncio.FIRST_COMPLETED)
                        if pump.done():
                            pump.result()
                    clip = await asyncio.shield(ticket.early)
                except VideoInterrupted:
                    raise
                except ZhouVideoError:
                    duration = await pump
                    await emit("audio", index=group.first, through=group.through,
                               audio_url=ticket.audio_url, duration=duration)
                    await captions.publish()
                    return 0
                await emit("audio", index=group.first, through=0, live=True, video_url=clip["video_url"],
                           progressive=clip["progressive"], audio_url=ticket.audio_url, duration=0,
                           **({"region": clip["region"]} if clip.get("region") else {}))
                published = True
                await captions.publish()
                duration = await pump
                await emit("audio_meta", index=group.first, through=group.through, duration=duration)
                # Once the PCM length is known, the next group's TTS can run while
                # the serial renderer is still painting the end of this one.
                outstanding.append(ticket.complete)
                return math.ceil(round(duration * SAMPLE_RATE) * 30 / SAMPLE_RATE)
            finally:
                if not pump.done():
                    pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)
    except (asyncio.CancelledError, VideoInterrupted):
        if ticket is not None:
            await ticket.abort()
        raise
    except (VoiceStreamError, ZhouVideoError, OSError):
        if ticket is not None:
            await ticket.abort()
        if published:
            raise HTTPException(502, "配音连接中断，请重新发送。") from None
        logger.warning("流式配音尚未起播，使用整段配音重试")
        return await buffered_speech(client, renderer, turn_id, group, offset, emit)


async def device_speech(renderer, group, emit, standby):
    """Send live 24 kHz mono S16LE and retain the identical audio for local replay."""
    stream = stream_voice(group.fragments(), api_key=config.get("DASHSCOPE_API_KEY"),
                          voice=config.get("DASHSCOPE_VOICE_ID"), instruction=DIALOGUE_STYLE,
                          standby=standby)
    captions = ClipCaptions(emit, group.first)
    data = bytearray()
    try:
        async with aclosing(stream) as raw, aclosing(captions.collect(raw)) as pcm, aclosing(
                trim_leading_quiet(pcm, on_trim=captions.set_trim) if group.first == 1 else pcm) as chunks:
            async for block in chunks:
                if len(data) + len(block) > 180 * SAMPLE_RATE * 2:
                    raise HTTPException(502, "本段语音超过时长限制")
                data.extend(block)
                for start in range(0, len(block), 16384):
                    await emit("pcm", index=group.first, rate=SAMPLE_RATE,
                               data=base64.b64encode(block[start:start + 16384]).decode("ascii"))
                await captions.publish()
            await captions.flush()
        if not data or len(data) % 2:
            raise VoiceStreamError("配音服务返回了无效音频")
        writer = asyncio.create_task(asyncio.to_thread(renderer.cache_pcm, data, SAMPLE_RATE))
        try:
            url = await asyncio.shield(writer)
            await emit("audio", index=group.first, through=group.through,
                       duration=len(data) / (2 * SAMPLE_RATE), audio_url=url, pcm_complete=True)
        except (asyncio.CancelledError, VideoInterrupted):
            url = await writer
            (renderer.cache / url.rsplit("/", 1)[-1]).unlink(missing_ok=True)
            raise
    except VoiceStreamError as exc:
        raise HTTPException(502, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "设备本机配音缓存不可用") from exc


async def video_events(client, store, renderer, turn_id, headers, payload, prepared=None, *, region_only=False, standby=None, audio_only=False, allow_silence=False, cancellation=None):
    output = asyncio.Queue(maxsize=8)
    groups = asyncio.Queue(maxsize=2)

    async def emit(kind, **data):
        if store.is_interrupted(turn_id):
            raise VideoInterrupted()
        if audio_only and kind == "audio":
            # Own this file before queueing, so rotating the visit also revokes
            # a completed WAV that the browser disconnected before receiving.
            store.media.add(data["audio_url"])
        await output.put(event(kind, **data))

    async def reply_deltas():
        if prepared:
            started = False
            try:
                async for delta in prepared.deltas():
                    started = True
                    yield delta
                if started:
                    return
            except (httpx.RequestError, ValueError, KeyError, TypeError, HTTPException):
                if started:
                    raise
        # A preparation that failed before delivering a token is safe to retry.
        async for delta in model_deltas(client, headers, payload, video=True):
            yield delta

    async def read_text():
        index = 0
        pending = ""

        async def record(final):
            nonlocal index, pending
            sentences, pending = take_sentences(pending, final=final, keep_spacing=True)
            for text in sentences:
                index += 1
                if not store.add_sentence(turn_id, index, text):
                    raise VideoInterrupted()
                group.through = index
                await emit("sentence", index=index, text=text)

        # Start the voice connection in parallel with the model, so even its
        # first text fragment can be handed to the same continuous TTS task.
        group = None if allow_silence else SpeechGroup(1)
        if group is not None:
            await groups.put(group)
        silent = False

        def mark_silent():
            nonlocal silent
            silent = True

        async for delta in greeting_deltas(reply_deltas(), allow_silence, mark_silent):
            while delta:
                if group is None:
                    if not delta.strip():
                        break
                    group = SpeechGroup(index + 1)
                    await groups.put(group)
                room = SPEECH_GROUP_CHARS - len(group.text)
                piece = delta[:room]
                boundary = None
                if len(group.text) + len(piece) >= 300:
                    # Prefer a natural boundary near the cap on exceptional long answers.
                    tail = max(0, 300 - len(group.text))
                    boundary = SENTENCE_END.search(piece, tail)
                    if boundary:
                        piece = piece[:boundary.end()]
                delta = delta[len(piece):]
                group.append(piece)
                pending += piece
                split = boundary is not None or len(group.text) >= SPEECH_GROUP_CHARS
                await record(final=split)
                if split:
                    group.close()
                    group = None
        if group is not None:
            await record(final=True)
            group.close()
        if silent:
            await emit("silent")
        elif not index:
            raise HTTPException(502, "模型返回了空回复，请再试一次")
        await groups.put(None)

    async def speak_groups():
        offset = 0
        outstanding = []
        while (group := await groups.get()) is not None:
            if audio_only:
                await device_speech(renderer, group, emit, standby)
                continue
            offset += await live_speech(
                client, renderer, turn_id, group, offset, emit, outstanding,
                region_only=region_only, standby=standby,
            )
        for video in outstanding:
            try:
                await asyncio.shield(video)
            except VideoInterrupted:
                raise
            except ZhouVideoError:
                # The player already has the exact fallback WAV and its duration.
                pass
        await output.put(None)

    async def run(action):
        try:
            await action()
        except Exception as exc:
            await output.put(exc)

    async def watch_interrupt():
        await cancellation.wait()
        raise VideoInterrupted("会面或播放已经停止")

    actions = [read_text, speak_groups]
    if cancellation is not None:
        actions.append(watch_interrupt)
    tasks = [asyncio.create_task(run(action)) for action in actions]
    try:
        while (item := await output.get()) is not None:
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
