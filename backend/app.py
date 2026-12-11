"""装配 HTTP/WebSocket 路由，管理记忆、云连接与视频工作进程的生命周期。"""
import asyncio
import logging
import os
import sqlite3
import tempfile
from contextlib import asynccontextmanager, suppress
from functools import partial

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from backend.api.chat import router as chat_router
from backend.api.display_health import display_health_router
from backend.api.frontend import router as frontend_router
from backend.api.meeting import router as meeting_router
from backend.api.memory import router as memory_router
from backend.api.transcription import make_transcription_router
from backend.avatar.zhou_video import ZhouVideo, make_video_router
from backend.integrations.bailian_transport import BailianClient
from backend.paths import FRONTEND_DIR, PROJECT_ROOT
from backend.services.dialogue import prepare_voice_draft
from backend.services.streaming_voice import WarmVoice
from backend.services.voice_drafts import DraftBroker
from backend.settings import DIALOGUE_STYLE, config, device_mode, identity_path, legacy_mode, memory_path
from backend.storage.memory_store import MemoryStore

logger = logging.getLogger("uvicorn.error")


async def maintain_memory(store):
    while True:
        await asyncio.sleep(60)
        try:
            await asyncio.to_thread(store.rollover)
        except Exception:
            logger.exception("整理本地对话记忆失败，稍后会重试")


async def expire_camera_visits(app):
    while True:
        await asyncio.sleep(1)
        async with app.state.meeting_lock:
            hub = app.state.meeting
            if hub and not hub.visit.valid():
                # Keep the request sequence usable for the next scan. A new face gets a new visit.
                previous = hub.visit.id
                await hub.reset("none")
                hub.visit.id = previous


@asynccontextmanager
async def lifespan(app):
    app.state.meeting = None
    app.state.meeting_lock = asyncio.Lock()
    app.state.recognizer = None
    if app.state.device:
        import cv2
        cv2.setNumThreads(2)
    task = None
    if app.state.legacy:
        path = memory_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        store = MemoryStore(path)
        store.recover_pending()
        store.rollover()
        app.state.memory = store
        task = asyncio.create_task(maintain_memory(store))
    else:
        task = asyncio.create_task(expire_camera_visits(app))
    app.state.drafts = DraftBroker()
    app.state.voice_warm = WarmVoice()
    app.state.chat_preconnect = None
    app.state.zhou = (ZhouVideo(PROJECT_ROOT, audio_only=app.state.renderer == "audio")
                      if app.state.device else ZhouVideo(PROJECT_ROOT))
    await app.state.zhou.start()
    try:
        async with BailianClient(timeout=45, limits=httpx.Limits(keepalive_expiry=60)) as client:
            app.state.cloud_http = client
            yield
    finally:
        if task:
            task.cancel()
        await app.state.drafts.close()
        if app.state.chat_preconnect is not None:
            app.state.chat_preconnect.cancel()
            await asyncio.gather(app.state.chat_preconnect, return_exceptions=True)
        await app.state.voice_warm.close()
        await app.state.zhou.close()
        if task:
            with suppress(asyncio.CancelledError):
                await task


async def preconnect_chat(client):
    # Establish TLS to the same origin as the chat API while the microphone is in use.
    # No message content, credentials or model invocation is needed for this request.
    with suppress(httpx.HTTPError):
        await client.head("https://dashscope.aliyuncs.com/", timeout=2)


def warm_voice(state):
    state.voice_warm.prepare(
        api_key=config.get("DASHSCOPE_API_KEY"),
        voice=config.get("DASHSCOPE_VOICE_ID"),
        instruction=DIALOGUE_STYLE,
    )
    pending = state.chat_preconnect
    if pending is None or pending.done():
        state.chat_preconnect = asyncio.create_task(preconnect_chat(state.cloud_http))


DEVICE_SCRIPTS = (
    "chat-ui.js", "meeting.js", "scene-controls.js", "device-pcm.js", "device-mouth.js",
    "captions.js", "mic.js", "mic-worklet.js", "local-mse.js", "roi-view.js", "memory-controls.js",
)


def readable_asset(path):
    try:
        if not path.is_file():
            return False
        with path.open("rb") as asset:
            return bool(asset.read(1))
    except OSError:
        return False


def writable_directory(directory, *, create=False):
    if directory is None:
        return False
    try:
        if create:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # open() checks actual mount, quota, and permissions. Linux can use an
        # anonymous inode; on other systems the temporary file is closed/unlinked.
        with tempfile.TemporaryFile(dir=directory) as probe:
            probe.write(b"1")
            probe.flush()
        return True
    except OSError:
        return False


def create_app():
    app = FastAPI(lifespan=lifespan)
    app.state.device = device_mode()
    app.state.renderer = ("audio" if app.state.device and os.environ.get("LAOZHOU_RENDERER") != "local"
                          else "local")
    app.state.legacy = legacy_mode()
    app.include_router(make_video_router())
    app.include_router(make_transcription_router(
        config,
        draft_prepare=partial(prepare_voice_draft, app.state) if app.state.legacy else None,
        warm_voice=partial(warm_voice, app.state),
    ))
    if app.state.legacy:
        app.include_router(chat_router)
        app.include_router(memory_router)
    else:
        app.include_router(meeting_router)

        @app.exception_handler(sqlite3.Error)
        async def unavailable_database(request: Request, exc):
            return JSONResponse({"detail": "本机人员或记忆数据库暂时不可用，请检查目录权限和可用空间。"}, status_code=503)

        @app.middleware("http")
        async def private_media(request: Request, call_next):
            path = request.url.path
            if path.startswith(("/api/zhou/clips/", "/api/zhou/audio/")):
                async with request.app.state.meeting_lock:
                    hub = request.app.state.meeting
                    if (not hub or request.cookies.get("zhou_meeting") != hub.cookie or
                            not hub.visit.valid() or path not in hub.visit.media):
                        return JSONResponse({"detail": "媒体已过期"}, status_code=404)
            result = await call_next(request)
            if path.startswith(("/api/meeting/", "/api/zhou/clips/", "/api/zhou/audio/")):
                result.headers["Cache-Control"] = "no-store"
            return result

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/device/status")
    def device_status():
        return {"device": app.state.device, "renderer": app.state.renderer}

    @app.get("/api/ready")
    def readiness():
        # Local playback is available offline. This probe never submits billable requests.
        manager = app.state.zhou
        components = {
            "frontend": readable_asset(FRONTEND_DIR / "index.html"),
            "idle": readable_asset(manager.idle_path()),
            "poster": readable_asset(manager.avatar_dir / "poster.jpg"),
            "media_cache": writable_directory(manager.work),
        }
        if app.state.device:
            components["memory_directory"] = writable_directory(identity_path().parent, create=True)
            components["scripts"] = all(readable_asset(FRONTEND_DIR / "js" / name) for name in DEVICE_SCRIPTS)
            if manager.audio_only:
                avatar = manager.root / "device" / "avatar"
                for name in ("idle.mp4", "mouth.png", "track.json"):
                    components[name] = readable_asset(avatar / name)
        ready = all(components.values())
        return JSONResponse({"ready": ready, "local": components, "renderer": app.state.renderer,
                             "cloud_configured": bool(config.get("DASHSCOPE_API_KEY") and config.get("DASHSCOPE_VOICE_ID"))},
                            status_code=200 if ready else 503)

    if app.state.device:
        app.include_router(display_health_router())
    app.include_router(frontend_router)
    return app


app = create_app()
