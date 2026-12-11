"""Exercise browser-facing consent, recognition and memory boundaries with synthetic input.

No physical camera, biometric data or paid services are used. Only the visual observations
and cloud transport are replaced. Identity matching, persistence, prompts, ASGI routes,
stream parsing, consent and deletion are the deployed implementations.
"""
import asyncio
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import unittest
import wave
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import cv2
import httpx
import numpy as np
from fastapi.testclient import TestClient


class CameraFixture:
    def __init__(self):
        self.frames = {}
        self.captured = []
        for i, label in enumerate(("first", "second", "ambiguous", "empty", "multiple", "poor")):
            pixels = np.full((112, 112, 3), 40 + i * 30, dtype=np.uint8)
            jpeg = cv2.imencode(".jpg", pixels)[1].tobytes()
            self.frames[label] = jpeg

    def extract(self, data, *, enrollment=False):
        kind = next(k for k,v in self.frames.items() if v == data)
        if kind in ("empty","multiple","poor"):
            return ("none" if kind == "empty" else kind), None, None
        vector = np.zeros(128, np.float32)
        if kind == "ambiguous":
            vector[:2] = [.4, np.sqrt(.84)]
        else:
            vector[0 if kind == "first" else 2] = 1
        if enrollment:
            self.captured.append(kind)
        return "single", vector, data if enrollment else None


class MeetingCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "id.sqlite3"
        self.legacy = Path(self.tmp.name) / "legacy.sqlite3"
        self.frames = CameraFixture()
        self.calls = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, {"PEOPLE_IDENTITY_PATH":str(self.db),
                                                         "PEOPLE_MEMORY_PATH":str(self.legacy)}))
        before = socket.socket.connect
        def local_only(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                raise AssertionError("offline test attempted an external connection")
            return before(sock, address)
        self.stack.enter_context(patch.object(socket.socket, "connect", local_only))
        with patch("dotenv.dotenv_values", return_value={}):
            from backend import app as application
        self.application = application
        self.stack.enter_context(patch.dict(application.config, {"DASHSCOPE_API_KEY":"offline-fixture"}, clear=True))
        self.stack.enter_context(patch.object(application.ZhouVideo, "start", new_callable=AsyncMock))
        self.stack.enter_context(patch.object(application.ZhouVideo, "close", new_callable=AsyncMock))
        self.stack.enter_context(patch.object(application, "BailianClient", side_effect=self.transport))
        self.stack.enter_context(patch("backend.api.transcription.BailianClient", side_effect=self.transport))

    def transport(self, **kwargs):
        def respond(request):
            payload = json.loads(request.content)
            self.calls.append(payload)
            if "asr_options" in payload:
                return httpx.Response(200, json={"choices":[{"message":{"content":"测试称呼"}}]})
            self.assertTrue(payload["stream"])
            # The assertion checks the real messages sent upstream, independent of this canned fixture.
            msg = json.dumps({"choices":[{"delta":{"content":"模拟服务已收到会面上下文。"}}]}, ensure_ascii=False)
            return httpx.Response(200, text=f"data: {msg}\n\ndata: [DONE]\n\n")
        return httpx.AsyncClient(trust_env=False, transport=httpx.MockTransport(respond))

    @contextmanager
    def browser(self):
        app = self.application.create_app()
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 54321), headers={"origin":"http://localhost"}) as client:
            self.client = client
            self.state = self.ok(client.post("/api/meeting/start"))
            app.state.recognizer = self.frames
            self.app = app
            yield client

    def ok(self, response):
        self.assertLess(response.status_code, 300, response.text)
        return response.json()

    def command(self, path, **fields):
        return self.client.post("/api/meeting/" + path, json={"visit":self.state["visit"], **fields})

    def observe(self, kind, n=1, token=None):
        for _ in range(n):
            params = {"visit":self.state["visit"]}
            if token is not None:
                params["capture_token"] = token
            self.state = self.ok(self.client.post("/api/meeting/frame", params=params,
                content=self.frames.frames[kind], headers={"content-type":"image/jpeg"}))
        return self.state["phase"]

    def enroll(self, kind="first", name="测试甲"):
        self.assertEqual(self.observe(kind, 3), "ask_name")
        self.state = self.ok(self.command("name", name=name))
        self.assertEqual(self.state["phase"], "consent")
        self.state = self.ok(self.command("consent", agree=True))
        self.assertEqual(self.state["phase"], "enrolling")
        token = self.state["capture_token"]
        self.assertEqual(self.observe(kind, token=token), "known")

    def chat(self, text=None, *, voice=False):
        auto = text is None
        turn = str(uuid4())
        response = self.command("chat-stream?with_video=false&with_audio=false", message=text or "见面",
                                source="voice" if voice else "text", event=self.state["event"] if auto else None,
                                turn_id=turn)
        self.assertEqual(response.status_code, 200, response.text)
        events = [json.loads(s) for s in response.text.splitlines()]
        self.assertEqual(events[-1]["type"], "done", events)
        self.assertIn("sentence", [e["type"] for e in events])
        return turn, json.dumps(self.calls[-1]["messages"], ensure_ascii=False)

    def personal(self, method, path, **kwargs):
        return self.client.request(method, "/api/meeting/" + path, params={"visit":self.state["visit"]}, **kwargs)

    def count_people(self):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT count(*) FROM people").fetchone()[0]

    def test_consent_and_persistent_returning_conversation(self):
        with self.browser():
            self.assertEqual(self.observe("first", 3), "ask_name")
            _, introduction = self.chat()
            self.assertIn("称呼", introduction)
            self.assertEqual(self.count_people(), 0)
            self.state = self.ok(self.command("name", name="测试甲"))
            _, permission = self.chat()
            self.assertIn("测试甲", permission)
            self.assertIn("同意", permission)
            self.assertEqual(self.frames.captured, [])
            self.state = self.ok(self.command("consent", agree=True))
            token = self.state["capture_token"]
            self.assertEqual(self.count_people(), 0)
            self.assertEqual(self.observe("first", token=token), "known")
            self.assertEqual(self.frames.captured, ["first"])
            self.assertEqual(self.count_people(), 1)
            _, greeted = self.chat()
            self.assertIn("测试甲", greeted)
            question = "我在试做蓝莓果酱。"
            turn, _ = self.chat(question)
            self.assertEqual(self.ok(self.personal("GET", "profile"))["memories"], [])
            self.ok(self.command("remember", turn_id=turn))
            self.chat("这句只在本次聊天。")
        with self.browser():
            self.assertEqual(self.observe("first", 3), "known")
            _, returning = self.chat()
            self.assertIn("测试甲", returning)
            self.assertIn("蓝莓果酱", returning)
            self.assertNotIn("这句只在本次聊天", returning)
            profile = self.ok(self.personal("GET", "profile"))
            self.assertEqual(len(profile["memories"]), 1)
            mid = profile["memories"][0]["memory_id"]
            self.state = self.ok(self.client.patch("/api/meeting/memories/" + mid,
                json={"visit":self.state["visit"],"question":"我在制作柠檬茶。","answer":"","consent":True}))
            self.assertNotIn("蓝莓果酱", str(self.ok(self.personal("GET","profile"))))
            self.ok(self.client.patch("/api/meeting/profile", json={"visit":self.state["visit"],"name":"新称呼"}))
            self.assertEqual(self.ok(self.personal("GET", "profile"))["name"], "新称呼")
            self.observe("empty")
            self.assertIn(self.personal("GET", "profile").status_code, (401,403,409))
            self.assertEqual(self.observe("ambiguous", 3), "uncertain")
            self.assertIn(self.personal("GET", "profile").status_code, (401,403,409))
            self.enroll("second", "测试乙")
            _, new = self.chat()
            self.assertNotIn("柠檬茶", new)
            self.assertNotIn("新称呼", new)
            self.assertEqual(self.ok(self.personal("GET", "profile"))["memories"], [])
            self.observe("empty")
            self.assertEqual(self.observe("first", 3), "known")
            _, returning = self.chat()
            self.assertIn("新称呼", returning)
            self.assertIn("柠檬茶", returning)
            self.assertNotIn("蓝莓果酱", returning)
            self.ok(self.personal("DELETE","profile"))
        with self.browser():
            self.assertEqual(self.observe("first", 3), "ask_name")
            self.assertEqual(self.count_people(), 1)
            with closing(sqlite3.connect(self.db)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM personal_turns").fetchone()[0], 0)

    def test_decline_and_drop_stale_consent(self):
        with self.browser():
            self.assertEqual(self.observe("first",3), "ask_name")
            self.state = self.ok(self.command("name", name="测试拒绝"))
            self.state = self.ok(self.command("consent", agree=False))
            _, msg = self.chat("能聊下雨天吗？")
            self.assertIn("能聊下雨天吗", msg)
            self.assertFalse(self.state["can_save"])
            self.assertEqual(self.frames.captured, [])
            self.assertEqual(self.count_people(), 0)
            self.observe("empty")
            self.observe("first",3)
            self.state = self.ok(self.command("name", name="过期样例"))
            self.state = self.ok(self.command("consent", agree=True))
            frozen = self.state.copy()
            self.observe("multiple")
            response = self.client.post("/api/meeting/frame",
                params={"visit":frozen["visit"],"capture_token":frozen["capture_token"]},
                content=self.frames.frames["second"], headers={"content-type":"image/jpeg"})
            self.assertIn(response.status_code, (403,409))
            self.assertEqual(self.count_people(), 0)
            self.assertEqual(self.observe("poor"), "poor")

    def test_different_stranger_cannot_reuse_agreed_capture(self):
        with self.browser():
            self.observe("first", 3)
            self.state = self.ok(self.command("name", name="授权者"))
            self.state = self.ok(self.command("consent", agree=True))
            visit = self.state["visit"]
            capture_token = self.state["capture_token"]

            # Another visitor immediately replaces the consenting visitor in frame.
            self.assertEqual(self.observe("second", token=capture_token), "waiting")
            self.assertNotEqual(self.state["visit"], visit)
            self.assertEqual(self.frames.captured, [])
            self.assertEqual(self.count_people(), 0)

    def test_legacy_isolation_session_binding_and_asr(self):
        with self.browser() as client:
            for path in ("/api/history","/api/memory/days"):
                self.assertEqual(client.get(path).status_code,404)
            self.assertEqual(client.post("/api/chat",json={"message":"你好"}).status_code,404)
            self.enroll()
            self.client.cookies.clear()
            self.assertIn(self.personal("GET","profile").status_code,(401,403,409))
            self.state = self.ok(client.post("/api/meeting/start"))
            wave_buf = io.BytesIO()
            with wave.open(wave_buf, "wb") as wav:
                wav.setparams((1,2,16000,0,"NONE","not compressed"))
                wav.writeframes(bytes.fromhex("003000c0") * 1000)
            r = self.client.post("/api/transcribe", content=wave_buf.getvalue(), headers={"content-type":"audio/wav"})
            self.assertEqual(self.ok(r)["text"], "测试称呼")
            self.chat("测试称呼", voice=True)

    def test_profile_is_not_returned_during_a_switch(self):
        with self.browser():
            self.enroll()
            old_visit = self.state["visit"]
            started, release = threading.Event(), threading.Event()
            def slow_frame(*args, **kwargs):
                started.set()
                if not release.wait(timeout=3):
                    raise RuntimeError("timed out waiting for simultaneous profile request")
                return "none", None, None
            def stop_frame():
                return self.client.post("/api/meeting/frame", params={"visit":old_visit},
                                        content=self.frames.frames["empty"], headers={"content-type":"image/jpeg"})
            with patch.object(self.frames,"extract",side_effect=slow_frame), ThreadPoolExecutor(2) as pool:
                frame = pool.submit(stop_frame)
                self.assertTrue(started.wait(2))
                profile = pool.submit(self.personal, "GET", "profile")
                try:
                    self.assertRaises(TimeoutError, profile.result, timeout=.12)
                finally:
                    release.set()
                self.state = self.ok(frame.result())
                self.assertEqual(self.state["phase"], "none")
                self.assertIn(profile.result().status_code, (403,409))
            self.observe("first",3)
            with patch.object(self.frames,"extract",side_effect=cv2.error("test model failure")):
                response = self.client.post("/api/meeting/frame", params={"visit":self.state["visit"]},
                            content=self.frames.frames["first"], headers={"content-type":"image/jpeg"})
                self.assertEqual(response.status_code,503)
            self.assertIn(self.personal("GET","profile").status_code,(403,409))

    def test_date_deletion_and_expired_session(self):
        with self.browser():
            self.enroll()
            for q in ("档案里有海洋主题插图。","我的小提琴正在换弦。"):
                turn,_ = self.chat(q)
                self.ok(self.command("remember",turn_id=turn))
            profile = self.ok(self.personal("GET","profile"))
            self.assertEqual(profile["days"][0]["count"],2)
            day = profile["days"][0]["day"]
            self.state = self.ok(self.personal("DELETE","memories/" + profile["memories"][0]["memory_id"]))
            self.state = self.ok(self.client.delete("/api/meeting/memories",params={"visit":self.state["visit"],"day":day}))
            self.assertEqual(self.ok(self.personal("GET","profile"))["days"], [])
            spoof = self.client.get("/api/meeting/profile", params={"visit":self.state["visit"]},
                                      headers={"origin":"https://different.invalid"})
            self.assertEqual(spoof.status_code,403)
            self.app.state.meeting.visit.last_seen = time.monotonic() - 10
            self.assertEqual(self.personal("GET","profile").status_code,409)

    def test_websocket_live_asr_has_no_stale_prepared_chat(self):
        class AsrStub:
            def __init__(self):
                self.events = asyncio.Queue()
            def __aiter__(self):
                return self
            async def __anext__(self):
                return json.dumps(await self.events.get())
            async def send(self, raw):
                msg = json.loads(raw)["type"]
                if msg == "session.update":
                    await self.events.put({"type":"session.updated"})
                elif msg == "input_audio_buffer.append":
                    await self.events.put({"type":"input_audio_buffer.speech_started","item_id":"test"})
                    await self.events.put({"type":"conversation.item.input_audio_transcription.text",
                                           "item_id":"test","text":"今天"})
                elif msg == "session.finish":
                    await self.events.put({"type":"conversation.item.input_audio_transcription.completed",
                                           "item_id":"test","transcript":"今天要聊天。"})
                    await self.events.put({"type":"session.finished"})

        @asynccontextmanager
        async def asr_socket(*args,**kwargs):
            yield AsrStub()
        with patch("backend.api.transcription.open_bailian_socket",asr_socket), patch.object(self.application,"warm_voice"), self.browser():
            with self.client.websocket_connect("ws://localhost/api/transcribe/live?draft=1") as ws:
                self.assertEqual(ws.receive_json(),{"type":"ready"})
                ws.send_bytes(bytes.fromhex("003000c0")*160)
                self.assertEqual(ws.receive_json()["text"],"今天")
                ws.send_json({"type":"finish"})
                self.assertEqual(ws.receive_json()["type"],"partial")
                self.assertEqual(ws.receive_json(),{"type":"final","text":"今天要聊天。"})
            self.assertEqual(self.calls, [])
            self.chat("今天要聊天。",voice=True)



if __name__ == "__main__":
    unittest.main()
