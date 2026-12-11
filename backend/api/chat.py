"""对话、单独配音与客户端播放反馈接口。"""
import asyncio
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from backend.schemas import ChatRequest, PlaybackProgress, SpeechRequest
from backend.services.dialogue import begin_turn
from backend.services.reply import reply_events, whole_reply
from backend.services.speech import synthesize

router = APIRouter()


@router.post("/api/tts")
async def speak(body: SpeechRequest, request: Request):
    return await synthesize(request.app.state.cloud_http, body)


@router.post("/api/chat")
async def chat(body: ChatRequest, request: Request):
    return await whole_reply(request.app.state, body)


@router.post("/api/chat-and-speak")
async def chat_and_speak(body: ChatRequest, request: Request):
    return await whole_reply(request.app.state, body, with_audio=True)


@router.post("/api/chat-stream")
async def chat_stream(body: ChatRequest, request: Request, with_audio: bool = False, with_video: bool = False):
    state = request.app.state
    turn_id, headers, payload = await begin_turn(state.memory, body)
    events = reply_events(state, body, turn_id, headers, payload, with_audio=with_audio, with_video=with_video)
    return StreamingResponse(
        events, media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Turn-ID": turn_id},
    )


@router.post("/api/turns/{turn_id}/progress")
async def playback_progress(turn_id: UUID, body: PlaybackProgress, request: Request):
    state = request.app.state
    turn = str(turn_id)
    await asyncio.to_thread(
        state.memory.progress, turn, body.heard,
        interrupted=body.interrupted, played_ms=body.played_ms,
    )
    if body.interrupted:
        await state.zhou.interrupt(turn)
    return {"ok": True}
