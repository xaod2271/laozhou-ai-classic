"""Run the real CPU video subprocess through the scoped meeting routes, with local fixture speech."""
from contextlib import ExitStack
import io
import json
import math
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
from unittest.mock import patch
from uuid import uuid4
import wave

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def run():
    with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
        scratch = Path(name)
        stack.enter_context(patch.dict(os.environ, {
            "ZHOU_LEGACY_MODE":"0", "ZHOU_PROVIDER":"cpu", "ZHOU_MODEL_CACHE":str(scratch/"model"),
            "PEOPLE_MEMORY_PATH":str(scratch/"legacy.db"), "PEOPLE_IDENTITY_PATH":str(scratch/"identity.db"),
            "PYTHONDONTWRITEBYTECODE":"1",
        }))
        original_connect = socket.socket.connect
        def local_only(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                raise AssertionError("external network disabled")
            return original_connect(sock, address)
        stack.enter_context(patch.object(socket.socket, "connect", local_only))
        with patch("dotenv.dotenv_values", return_value={"DASHSCOPE_API_KEY":"fixture","DASHSCOPE_VOICE_ID":"fixture"}):
            from backend import app as application
        from backend.avatar.zhou_video import ZhouVideo
        from backend.services.streaming_voice import TimedPCM
        sys.path.insert(0, str(ROOT/"assets/avatar/runtime"))
        import av

        def chat(request):
            payload = json.loads(request.content)
            assert payload["stream"] and payload["messages"][-1]["content"] == "本机播放测试"
            words = ["你好", "今天天气好。", "再见。"]
            packets = ["data: " + json.dumps({"choices":[{"delta":{"content":w}}]},ensure_ascii=False) for w in words]
            return httpx.Response(200, text="\n\n".join([*packets, "data: [DONE]", ""]))
        def cloud(**kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(chat),trust_env=False)

        async def speech(parts, **kwargs):
            samples = b"".join(struct.pack("<h", int(5000*math.sin(i*2*math.pi/120))) for i in range(2400))
            end = 0
            async for text in parts:
                end += .1
                yield TimedPCM(samples,[{"text":text, "end":end}])
        stack.enter_context(patch.object(application,"BailianClient",side_effect=cloud))
        stack.enter_context(patch("backend.services.video_reply.stream_voice",speech))
        stack.enter_context(patch.object(application,"ZhouVideo",side_effect=lambda root: ZhouVideo(root,cache_dir=scratch/"clips")))
        app = application.create_app()
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 56021)) as client:
            started = client.post("/api/meeting/start").json()
            r = client.post("/api/meeting/chat-stream?with_video=true&with_audio=true",json={
                "visit":started["visit"], "turn_id":str(uuid4()), "roi_ready":True, "message":"本机播放测试"})
            assert r.status_code == 200, r.text
            events = [json.loads(line) for line in r.text.splitlines()]
            types = [evt["type"] for evt in events]
            assert {"audio","audio_meta","sentence","caption"} <= set(types) and types[-1] == "done", events
            media = next(e for e in events if e["type"] == "audio")
            video_url, wav_url = media["video_url"], media["audio_url"]
            response = client.get(video_url)
            assert response.status_code == 200, response.text[:200]
            with av.open(io.BytesIO(response.content)) as video:
                frames = list(video.decode(video=0))
                assert len(frames) == 9 and (frames[0].width,frames[0].height) == (288,240)
            response = client.get(wav_url)
            assert response.status_code == 200, response.text[:200]
            with wave.open(io.BytesIO(response.content)) as wav:
                assert (wav.getnframes(),wav.getframerate()) == (7200,24000)
            assert client.post("/api/meeting/stop",params={"visit":started["visit"]}).status_code == 200
            assert all(client.get(p).status_code == 404 for p in [video_url,wav_url])
        assert not (scratch/"legacy.db").exists()
        print("PASS meeting render: 9 decoded frames (288x240), 7200 samples at 24 kHz, media URLs returned 404 after changing visit.", types)


if __name__ == "__main__":
    run()
