"""本机单设备会面。私有数据访问依据 cookie、到访编号和近期稳定的视觉确认。"""
import asyncio
from contextlib import aclosing
import json
import ipaddress

import cv2
import secrets
import sqlite3
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, StrictBool

from backend.api.memory import memory_day
from backend.integrations.bailian_api import auth_headers
from backend.schemas import ChatRequest, PlaybackProgress
from backend.services.encounter import Encounter
from backend.services.reply import reply_events
from backend.settings import identity_path
from backend.storage.people_store import PeopleStore, clean_name
from backend.storage.personal_memory import PersonalMemory
from device.vision.recognizer import FaceRecognizer, MAX_JPEG_BYTES

COOKIE = "zhou_meeting"


def local_request(request: Request):
    host = request.url.hostname
    origin = request.headers.get("origin")
    try:
        loopback = bool(request.client and ipaddress.ip_address(request.client.host).is_loopback)
    except ValueError:
        loopback = False
    scheme = {"ws": "http", "wss": "https"}.get(request.url.scheme, request.url.scheme)
    if not loopback or host not in {"127.0.0.1", "localhost", "::1"} or (
        origin and origin != f"{scheme}://{request.url.netloc}"
    ) or request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "请在本机页面访问会面功能")


router = APIRouter(prefix="/api/meeting", dependencies=[Depends(local_request)])


class Action(BaseModel):
    visit: int


class Name(Action):
    name: str = Field(min_length=1, max_length=40)


class Consent(Action):
    agree: StrictBool


class Save(Action):
    turn_id: UUID


class Edit(Action):
    question: str = Field(min_length=1, max_length=6000)
    answer: str = Field(max_length=12000)
    consent: StrictBool


class Message(ChatRequest):
    visit: int
    message: str = Field(min_length=1, max_length=6000)
    event: str | None = None


def name_value(value):
    try:
        return clean_name(value)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def session(request):
    hub = request.app.state.meeting
    token = request.cookies.get(COOKIE, "")
    if not hub or not hub.cookie or not secrets.compare_digest(token.encode(), hub.cookie.encode()):
        raise HTTPException(403, "请重新开启本机会面")
    return hub


def current(request, visit, *, known=False, fresh=True):
    v = session(request).visit
    if v.id != visit or v.closed or (fresh and not v.valid()):
        raise HTTPException(409, "当前访客已变化，请重新确认")
    if known and (v.phase != "known" or not v.person_id):
        raise HTTPException(403, "请先在镜头前确认身份")
    return v


def reply(v):
    state = v.state()
    if v.phase == "enrolling":
        state["capture_token"] = v.capture_token
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


@router.post("/start")
async def start(request: Request):
    app = request.app.state
    async with app.meeting_lock:
        if app.meeting is None:
            path = identity_path()
            try:
                app.meeting = Encounter(PeopleStore(path), PersonalMemory(path), app.zhou)
            except OSError as exc:
                raise HTTPException(503, "人员数据库无法打开，请检查本机目录权限和磁盘空间。") from exc
        hub = app.meeting
        hub.cookie = secrets.token_urlsafe(32)
        await hub.reset("guest")
        response = reply(hub.visit)
        response.set_cookie(COOKIE, hub.cookie, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", path="/")
        return response


@router.post("/stop")
async def stop(request: Request, visit: int):
    async with request.app.state.meeting_lock:
        current(request, visit, fresh=False)
        hub = session(request)
        await hub.reset("guest")
        return reply(hub.visit)


@router.post("/frame")
async def frame(request: Request, visit: int, capture_token: str = ""):
    app = request.app.state
    current(request, visit, fresh=False)
    if request.headers.get("content-type", "").partition(";")[0] != "image/jpeg":
        raise HTTPException(415, "请发送摄像头 JPEG 帧")
    data = bytearray()
    async for block in request.stream():
        if len(data) + len(block) > MAX_JPEG_BYTES:
            raise HTTPException(413, "摄像头画面过大")
        data.extend(block)
    async with app.meeting_lock:
        v = current(request, visit, fresh=False)
        hub = session(request)
        enroll = v.phase == "enrolling" and v.valid() and capture_token == v.capture_token
        try:
            if app.recognizer is None:
                app.recognizer = await asyncio.to_thread(FaceRecognizer)
            jpeg = bytes(data)
            quality, vector, _ = await asyncio.to_thread(app.recognizer.extract, jpeg)
            await hub.observe(quality, vector, None)
            # Only encode an enrollment photo after this exact frame has passed
            # the continuity check for the person who granted the capture token.
            if enroll and hub.visit is v and v.phase == "enrolling":
                quality, vector, photo = await asyncio.to_thread(
                    app.recognizer.extract, jpeg, enrollment=True)
                await hub.observe(quality, vector, photo)
        except (cv2.error, RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
            await hub.reset("poor")
            raise HTTPException(503, "视觉或本机人员库暂不可用，请关闭后重新开启认人。") from exc
        return reply(hub.visit)


@router.post("/name")
async def name(request: Request, body: Name):
    async with request.app.state.meeting_lock:
        v = current(request, body.visit)
        if v.phase != "ask_name":
            raise HTTPException(409, "当前没有等待姓名")
        v.name = name_value(body.name)
        v.phase = "consent"
        v.announce("consent")
        return reply(v)


@router.post("/consent")
async def consent(request: Request, body: Consent):
    async with request.app.state.meeting_lock:
        v = current(request, body.visit)
        if v.phase not in {"ask_name", "consent"} or (body.agree and v.phase != "consent"):
            raise HTTPException(409, "当前没有待确认的登记")
        if body.agree:
            v.phase = "enrolling"
            v.capture_token = secrets.token_urlsafe(24)
            v.event = None
        else:
            v.phase = "guest"
            v.announce("declined")
        return reply(v)


@router.get("/profile")
async def profile(request: Request, visit: int, day: str | None = None):
    async with request.app.state.meeting_lock:
        v = current(request, visit, known=True)
        memory = session(request).memories
        rows = memory.for_day(v.person_id, memory_day(day)) if day else memory.list(v.person_id)
        return {"name": v.name, "memories": rows, "days": memory.days(v.person_id)}

@router.patch("/profile")
async def rename(request: Request, body: Name):
    async with request.app.state.meeting_lock:
        v = current(request, body.visit, known=True)
        value = name_value(body.name)
        session(request).people.rename(v.person_id, value)
        v.name = value
        return reply(v)

@router.delete("/profile")
async def forget(request: Request, visit: int):
    async with request.app.state.meeting_lock:
        v = current(request, visit, known=True)
        hub = session(request)
        hub.people.delete(v.person_id)
        if hub.previous_greeting and hub.previous_greeting[0] == v.person_id:
            hub.previous_greeting = None
        anchor, seen = v.anchor, v.last_seen
        await hub.reset("guest")
        hub.visit.anchor, hub.visit.last_seen = anchor, seen
        hub.visit.announce("declined")
        return reply(hub.visit)


@router.post("/remember")
async def remember(request: Request, body: Save):
    async with request.app.state.meeting_lock:
        v = current(request, body.visit, known=True)
        key = str(body.turn_id)
        turn = v.turns.get(key)
        if not turn or turn.automatic or turn.status != "completed":
            raise HTTPException(409, "请选择本次会面中已完成的一轮对话")
        try:
            identifier = session(request).memories.remember(
                v.person_id, turn.question, "".join(turn.parts), consent=True, turn_id=key)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        turn.saved = identifier
        return {"memory_id": identifier}

async def clear_context(request, v):
    # Forgetting a topic invalidates in-flight replies and the short chat buffer too.
    hub = session(request)
    identity, name, anchor, last_seen = v.person_id, v.name, v.anchor, v.last_seen
    await hub.reset("known")
    next_visit = hub.visit
    next_visit.name = name
    next_visit.person_id = next_visit.candidate = identity
    next_visit.anchor = anchor
    next_visit.last_seen = last_seen
    return next_visit


@router.delete("/memories")
async def delete_day(request: Request, visit: int, day: str):
    async with request.app.state.meeting_lock:
        v = current(request, visit, known=True)
        session(request).memories.delete_day(v.person_id, memory_day(day))
        return reply(await clear_context(request, v))


@router.delete("/memories/{memory_id}")
async def delete_one(request: Request, visit: int, memory_id: UUID):
    async with request.app.state.meeting_lock:
        v = current(request, visit, known=True)
        if not session(request).memories.delete(v.person_id, str(memory_id)):
            raise HTTPException(404, "找不到这条记忆")
        return reply(await clear_context(request, v))


@router.patch("/memories/{memory_id}")
async def edit(request: Request, memory_id: UUID, body: Edit):
    async with request.app.state.meeting_lock:
        v = current(request, body.visit, known=True)
        if not body.consent:
            raise HTTPException(403, "尚未同意保存修改")
        ok = session(request).memories.update(v.person_id, str(memory_id), body.question,
                                               body.answer, consent=True)
        if not ok:
            raise HTTPException(404, "找不到这条记忆")
        return reply(await clear_context(request, v))


@router.post("/chat-stream")
async def chat(request: Request, body: Message, with_audio: bool = False, with_video: bool = False):
    app = request.app.state
    async with request.app.state.meeting_lock:
        v = current(request, body.visit)
        if v.phase not in {"guest", "ask_name", "consent", "known"}:
            raise HTTPException(409, "请等待单人画面稳定，或关闭摄像头进入普通聊天")
        automatic = body.event is not None
        if automatic and (not v.event or not secrets.compare_digest(body.event.encode(), v.event.encode())):
            raise HTTPException(409, "这次见面事件已经处理")
        headers = auth_headers()
        text = body.message.strip()
        if not text:
            raise HTTPException(422, "请输入对话内容")
        hub = session(request)
        payload = v.payload(hub.memories, text, automatic)
        if app.device:
            payload["messages"][0]["content"] += (
                "仅根据本机会面资料和用户原话作答。没有设备检测结果时，不声称看清画面、"
                "听清声音或知道信号强度。对方要求只说指定内容时，照其要求直接回答。"
            )
        allow_silence = app.device and automatic and v.intent == "known"
        if allow_silence:
            last = hub.previous_greeting
            elapsed = (round(time.monotonic() - last[1]) if last and last[0] == v.person_id else None)
            payload["messages"][-1]["content"] = (
                "你看见已经认识的这位访客。结合称呼、已授权的记忆、当前情境，自主决定问候或安静陪伴。"
                "适合说话时简短地称呼、自然延续话题；刚问候过或没有合适的话题时可仅输出[静默]。"
                + (f"本次开机曾在约{elapsed}秒前问候过这位访客。" if elapsed is not None else "本次没有近期问候记录。")
            )
        turn_id = str(body.turn_id or uuid4())
        v.begin(turn_id, text, automatic)
        if automatic:
            v.event = None
        state = SimpleNamespace(memory=v, cloud_http=app.cloud_http, zhou=app.zhou, voice_warm=app.voice_warm,
                                allow_silence=allow_silence,
                                cancellation=v.turns[turn_id].cancelled)
        clean = body.model_copy(update={"draft_id": None, "history": []})

    async def events():
        items = reply_events(state, clean, turn_id, headers, payload, with_video=with_video, with_audio=with_audio)
        async with aclosing(items):
            async for line in items:
                async with app.meeting_lock:
                    if not v.valid() or v.is_interrupted(turn_id):
                        break
                    packet = json.loads(line)
                    if allow_silence and packet.get("type") == "sentence" and packet.get("index") == 1:
                        hub.previous_greeting = (v.person_id, time.monotonic())
                    for key in ("video_url", "audio_url"):
                        url = packet.get(key, "")
                        if url.startswith(("/api/zhou/clips/", "/api/zhou/audio/")):
                            v.media.add(urlsplit(url).path)
                yield line
    return StreamingResponse(events(), media_type="application/x-ndjson", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Turn-ID": turn_id})


@router.post("/turns/{turn_id}/progress")
async def progress(request: Request, turn_id: UUID, body: PlaybackProgress):
    v = session(request).visit
    key = str(turn_id)
    turn = v.turns.get(key)
    if not v.valid() or turn is None:
        raise HTTPException(409, "会面已变化")
    turn.heard = max(turn.heard, min(body.heard, len(turn.parts)))
    if body.interrupted:
        turn.status = "interrupted"
        turn.cancelled.set()
        await request.app.state.zhou.interrupt(key)
    return {"ok": True}
