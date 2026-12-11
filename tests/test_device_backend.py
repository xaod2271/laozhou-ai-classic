"""Offline appliance checks; isolated storage, synthetic speech, no camera or cloud."""
import asyncio
import base64
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
import wave

import httpx
from fastapi.testclient import TestClient


class DeviceBackend(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.root = root
        self.stack.enter_context(patch.dict(os.environ, {
            "LAOZHOU_DEVICE": "1", "LAOZHOU_RENDERER": "audio", "XDG_DATA_HOME": str(root),
            "PEOPLE_IDENTITY_PATH": str(root / "identity.sqlite3"), "LAOZHOU_CONFIG": "",
        }))
        # A test initiating any real network action is an error.
        original = socket.socket.connect
        def local_only(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                raise AssertionError("unexpected network connection")
            return original(sock, address)
        self.stack.enter_context(patch.object(socket.socket, "connect", local_only))
        with patch("dotenv.dotenv_values", return_value={}):
            from backend import app as application
        self.application = application
        self.stack.enter_context(patch.dict(application.config, {"DASHSCOPE_API_KEY": "fixture",
                                                                 "DASHSCOPE_VOICE_ID": "fixture"}, clear=True))
        self.stack.enter_context(patch.object(application, "BailianClient", side_effect=self.transport))
        self.stack.enter_context(patch.object(application, "ZhouVideo",
            side_effect=lambda folder, **options: self.manager_class(
                folder, cache_dir=root / "media", **options)))
        from backend.avatar.zhou_video import ZhouVideo
        self.manager_class = ZhouVideo
        self.app = application.create_app()
        self.browser = self.stack.enter_context(TestClient(self.app, base_url="http://localhost",
            client=("127.0.0.1", 1025), headers={"origin": "http://localhost"}))
        self.words = ["早上", "好。"]

    def transport(self, **_kwargs):
        def model(req):
            self.assertTrue(json.loads(req.content)["stream"])
            lines = ["data: " + json.dumps({"choices": [{"delta": {"content": word}}]})
                     for word in self.words]
            return httpx.Response(200, text="\n\n".join([*lines, "data: [DONE]", ""]))
        return httpx.AsyncClient(transport=httpx.MockTransport(model))

    def start(self):
        response = self.browser.post("/api/meeting/start")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["visit"]

    def chat(self, visit, event=None, media=True):
        r = self.browser.post("/api/meeting/chat-stream",
            params={"with_audio": media, "with_video": media},
            json={"message": "测试", "visit": visit, "source": "text", "event": event})
        self.assertEqual(r.status_code, 200, r.text)
        return [json.loads(line) for line in r.text.splitlines()]

    def test_ready_offline_worker_disabled_and_no_legacy_leak(self):
        self.assertIsNone(self.app.state.zhou.proc)
        self.assertIsNone(self.app.state.zhou.warmup)
        self.assertTrue(self.app.state.zhou.audio_only)
        with patch.dict(self.application.config, {}, clear=True):
            response = self.browser.get("/api/ready")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["ready"])
            self.assertFalse(response.json()["cloud_configured"])
        self.assertEqual(self.browser.get("/api/device/status").json(), {"device": True, "renderer": "audio"})
        self.assertEqual(self.browser.get("/api/health").json(), {"status": "ok"})
        self.assertEqual(self.browser.head("/zhou/idle.mp4").status_code, 200)
        self.assertEqual(self.browser.get("/device/avatar/identity.sqlite3").status_code, 404)
        self.assertIsNone(self.app.state.meeting)
        self.assertFalse((self.root / "identity.sqlite3").exists())
        self.assertEqual(self.browser.post("/api/transcribe").status_code, 403)
        self.start()
        self.assertEqual(self.browser.post("/api/transcribe", headers={"origin":"https://elsewhere.invalid"}).status_code, 403)

    def test_readiness_rejects_missing_avatar_scripts_and_unwritable_storage(self):
        manager = self.app.state.zhou
        # The original clip is still on disk, but cannot qualify an incomplete
        # appliance release as ready in place of its lower-decode-cost variant.
        with patch.object(manager, "root", self.root):
            result = self.browser.get("/api/ready")
            self.assertEqual(result.status_code,503)
            local = result.json()["local"]
            self.assertTrue(local["idle"])
            for name in ("idle.mp4","mouth.png","track.json"):
                self.assertFalse(local[name])
        with patch.object(self.application, "FRONTEND_DIR", self.root):
            self.assertFalse(self.browser.get("/api/ready").json()["local"]["scripts"])
        blocked = self.root / "file-is-not-a-directory"
        blocked.touch()
        with patch.dict(os.environ, {"PEOPLE_IDENTITY_PATH": str(blocked / "id.sqlite3")}), patch.object(manager, "work", blocked):
            for _ in range(12):
                result = self.browser.get("/api/ready")
                self.assertEqual(result.status_code,503)
                self.assertFalse(result.json()["local"]["media_cache"])
                self.assertFalse(result.json()["local"]["memory_directory"])
        self.assertEqual(self.browser.get("/api/ready").status_code,200)

    def test_cloud_failure_then_next_request_recovers_without_duplicate_reply(self):
        visit = self.start()
        # Inject an upstream failure without touching lookups, OS networking or secrets.
        async def offline(*args, **kwargs):
            from fastapi import HTTPException
            raise HTTPException(503, "百炼暂时无法连接")
            yield
        with patch("backend.services.dialogue.model_deltas", offline):
            first = self.chat(visit, media=False)
        self.assertEqual([item["type"] for item in first], ["error"])
        second = self.chat(visit, media=False)
        self.assertEqual([item["type"] for item in second], ["sentence", "done"])
        self.assertEqual(self.browser.get("/api/ready").status_code,200)

    def test_streamed_samples_captions_protected_replay_and_revocation(self):
        from backend.services.streaming_voice import TimedPCM
        pcm = b"\x10\x10" * 3600
        async def voice(fragments, **_options):
            self.assertEqual("".join([piece async for piece in fragments]), "早上好。")
            yield pcm[:2400]
            yield TimedPCM(pcm[2400:], [{"text": "早上", "end": .05}])
            yield TimedPCM(b"", [{"text": "好。", "end": .15}])
        visit = self.start()
        with patch("backend.services.video_reply.stream_voice", voice):
            events = self.chat(visit)
        replay = next(e for e in events if e["type"] == "audio")
        self.assertTrue(replay["pcm_complete"])
        self.assertEqual(replay["through"], 1)
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(b"".join(base64.b64decode(e["data"]) for e in events if e["type"]=="pcm"), pcm)
        cues = [c for e in events if e["type"]=="caption" for c in e["cues"]]
        self.assertEqual(cues, [{"end":.05,"text":"早上"},{"end":.15,"text":"好。"}])
        response = self.browser.get(replay["audio_url"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        with wave.open(io.BytesIO(response.content), "rb") as stream:
            self.assertEqual(stream.getframerate(), 24000)
            self.assertEqual(stream.readframes(stream.getnframes()), pcm)
        self.start()
        self.assertEqual(self.browser.get(replay["audio_url"]).status_code, 404)
        self.assertFalse(list((self.root / "media").glob("*.wav")))

    def test_silent_decision_is_split_safe_and_never_sent_to_voice(self):
        from backend.services.dialogue import greeting_deltas
        async def source():
            for word in (" [", "静", "默]"):
                yield word
        seen = []
        async def check():
            return [x async for x in greeting_deltas(source(), True, lambda: seen.append(True))]
        self.assertEqual(asyncio.run(check()), [])
        self.assertEqual(seen, [True])
        for media in (True, False):
            visit = self.start()
            hub = self.app.state.meeting
            hub.visit.phase = "known"
            hub.visit.announce("known")
            self.words = [" [", "静", "默]"]
            token = hub.visit.event
            with patch("backend.services.video_reply.stream_voice", side_effect=AssertionError("silent TTS")):
                events = self.chat(visit, token, media=media)
            self.assertEqual([e["type"] for e in events], ["silent", "done"])
            self.assertFalse(hub.visit.media)

    def test_pcm_precedes_model_completion_and_interrupt_closes_cloud_streams(self):
        from contextlib import aclosing
        from backend.avatar.zhou_video import VideoInterrupted
        from backend.services.encounter import Visit
        from backend.services.video_reply import video_events

        async def check():
            visit = Visit()
            key = "synthetic"
            visit.begin(key, "测试", False)
            never = asyncio.Event()
            llm_closed = asyncio.Event()
            tts_closed = asyncio.Event()

            async def slow_model(*args, **kwargs):
                try:
                    yield "我听着。"
                    await never.wait()
                finally:
                    llm_closed.set()

            async def slow_voice(fragments, **kwargs):
                try:
                    async for fragment in fragments:
                        self.assertEqual(fragment, "我听着。")
                        yield b"\x10\x10" * 2400
                        await never.wait()
                finally:
                    tts_closed.set()

            with patch("backend.services.video_reply.model_deltas", slow_model), patch(
                "backend.services.video_reply.stream_voice", slow_voice
            ):
                items = video_events(None, visit, self.app.state.zhou, key, {}, {}, audio_only=True,
                                     cancellation=visit.turns[key].cancelled)
                async with aclosing(items):
                    first = json.loads(await asyncio.wait_for(anext(items), 2))
                    self.assertEqual(first["type"], "pcm")
                    self.assertFalse(llm_closed.is_set())
                    visit.turns[key].cancelled.set()
                    with self.assertRaises(VideoInterrupted):
                        await asyncio.wait_for(anext(items), 2)
                await asyncio.wait_for(llm_closed.wait(), 2)
                await asyncio.wait_for(tts_closed.wait(), 2)
                self.assertFalse(visit.media)
        asyncio.run(check())

    def test_device_private_settings_and_linux_data_path(self):
        from backend.settings import load_cloud_config, identity_path
        private = self.root / "device.env"
        private.write_text("DASHSCOPE_MODEL=private-model\n", encoding="utf-8")
        private.chmod(0o644)
        with patch.dict(os.environ, {"LAOZHOU_CONFIG": str(private), "PEOPLE_IDENTITY_PATH": ""}):
            with self.assertRaises(PermissionError):
                load_cloud_config()
            private.chmod(0o600)
            with patch.dict(os.environ, {"DASHSCOPE_MODEL": "override"}):
                self.assertEqual(load_cloud_config()["DASHSCOPE_MODEL"], "override")
            self.assertEqual(identity_path(), self.root / "laozhou" / "identity.sqlite3")

if __name__ == "__main__":
    unittest.main()
