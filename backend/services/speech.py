"""百炼语音合成与备用 WAV 的解析。"""
import base64
import io
import json
import wave
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from backend.integrations.bailian_api import auth_headers, check_upstream
from backend.services.streaming_voice import VOICE_MODEL
from backend.settings import TTS_URL, config


async def timed_voice_url(client, payload, timings):
    """Read the backup HTTP synthesis timestamps and the URL of that same completed WAV."""
    headers = {**auth_headers(), "X-DashScope-SSE": "enable"}
    payload["input"]["word_timestamp_enabled"] = True
    async with client.stream("POST", TTS_URL, headers=headers, json=payload) as response:
        check_upstream(response, "配音")
        if "text/event-stream" not in response.headers.get("content-type", ""):
            # An older gateway can return the usual non-streaming audio response.
            await response.aread()
            return response.json()["output"]["audio"]["url"]
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            message = json.loads(line[5:])
            if message.get("code"):
                raise HTTPException(502, "百炼备用配音失败")
            output = message.get("output", {})
            timings.update(output)
            if output.get("finish_reason") == "stop":
                return output["audio"]["url"]
    raise ValueError("备用配音连接提前结束")


async def synthesize(client, body, *, timings=None):
    voice = config.get("DASHSCOPE_VOICE_ID")
    if not voice:
        raise HTTPException(500, "请在服务配置中设置 DASHSCOPE_VOICE_ID")
    try:
        payload = {
            "model": VOICE_MODEL,
            "input": {"text": body.text, "instruction": body.instruction, "voice": voice, "format": "wav"},
        }
        if timings is None:
            response = await client.post(TTS_URL, headers=auth_headers(), json=payload)
            check_upstream(response, "配音")
            url = response.json()["output"]["audio"]["url"]
        else:
            url = await timed_voice_url(client, payload, timings)
        if not isinstance(url, str) or not url:
            raise ValueError()
        location = urlsplit(url)
        if location.scheme == "http" and (location.hostname or "").endswith(".aliyuncs.com"):
            url = location._replace(scheme="https").geturl()
    except httpx.RequestError as exc:
        raise HTTPException(502, "连接百炼配音服务失败或超时") from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(502, "百炼配音服务未返回音频链接") from exc
    return {"audio_url": url}


async def read_voice_wav(client, url):
    """Read the audio URL furnished by Bailian; handle streamed WAVs with open-ended headers."""
    maximum = 16 * 1024 * 1024
    if url.startswith("data:audio/"):
        header, sep, data = url.partition(",")
        if not sep or not header.endswith(";base64") or len(data) > maximum * 4 // 3 + 4:
            raise ValueError("invalid audio data")
        content = base64.b64decode(data, validate=True)
    else:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not (parsed.hostname or "").endswith((".aliyuncs.com", ".aliyun.com", ".alibabacloud.com")):
            raise ValueError("unsupported voice URL")
        content = bytearray()
        async with client.stream("GET", url, timeout=15) as response:
            response.raise_for_status()
            async for block in response.aiter_bytes():
                if len(content) + len(block) > maximum:
                    raise ValueError("audio input is too large")
                content.extend(block)

    with wave.open(io.BytesIO(content)) as wav:
        channels, width, rate = wav.getnchannels(), wav.getsampwidth(), wav.getframerate()
        if width != 2 or channels not in (1, 2) or not 8000 <= rate <= 96000:
            raise ValueError("unsupported voice format")
        pcm = wav.readframes(wav.getnframes())
    if not pcm or len(pcm) % (channels * width):
        raise ValueError("incomplete voice data")
    normalized = io.BytesIO()
    with wave.open(normalized, "wb") as result:
        result.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        result.writeframes(pcm)
    return normalized.getvalue()
