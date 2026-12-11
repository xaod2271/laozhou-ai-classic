"""一次完整对话的生命周期：入库、生成、输出事件以及中断收尾。"""
import logging
from contextlib import aclosing

import httpx
from fastapi import HTTPException

from backend.avatar.zhou_video import VideoInterrupted
from backend.integrations.bailian_api import check_upstream
from backend.schemas import SpeechRequest
from backend.services.dialogue import begin_turn, event, greeting_deltas, model_sentences, take_sentences
from backend.services.speech import synthesize
from backend.services.video_reply import video_events
from backend.settings import CHAT_URL

logger = logging.getLogger("uvicorn.error")


async def whole_reply(state, body, *, with_audio=False):
    store = state.memory
    turn_id, headers, payload = await begin_turn(store, body)
    try:
        client = state.cloud_http
        res = await client.post(CHAT_URL, headers=headers, json=payload)
        check_upstream(res, "对话")
        reply = res.json()["choices"][0]["message"]["content"]
        if not isinstance(reply, str) or not reply.strip():
            raise ValueError()
        for index, text in enumerate(take_sentences(reply, final=True)[0], 1):
            if not store.add_sentence(turn_id, index, text):
                raise HTTPException(409, "这轮对话已被打断")
        output = {"reply": reply, "turn_id": turn_id}
        if with_audio:
            output.update(await synthesize(client, SpeechRequest(text=reply)))
        if not store.finish(turn_id):
            raise HTTPException(409, "这轮对话已结束或已清除")
        return output
    except HTTPException:
        store.finish(turn_id, "failed")
        raise
    except (httpx.RequestError, ValueError, KeyError, TypeError, IndexError) as exc:
        store.finish(turn_id, "failed")
        raise HTTPException(502, "获取百炼回复失败，请稍后再试") from exc


async def reply_events(state, body, turn_id, headers, payload, *, with_audio, with_video):
    store = state.memory
    terminal = False
    prepared = None
    try:
        client = state.cloud_http
        device_audio = (with_audio or with_video) and getattr(getattr(state, "zhou", None), "audio_only", False) is True
        allow_silence = getattr(state, "allow_silence", False) is True
        if with_video or device_audio:
            if body.source == "voice" and body.draft_id:
                prepared = state.drafts.claim(body.draft_id, body.message.strip(), payload)
            video = video_events(
                client, store, state.zhou, turn_id, headers, payload, prepared,
                region_only=body.roi_ready, standby=state.voice_warm,
                **({"audio_only": True} if device_audio else {}),
                **({"allow_silence": True} if allow_silence else {}),
                **({"cancellation": state.cancellation} if getattr(state, "cancellation", None) else {}),
            )
            async with aclosing(video) as items:
                async for item in items:
                    yield item
        else:
            index = 0
            silent = False

            def mark_silent():
                nonlocal silent
                silent = True

            async for text in greeting_deltas(model_sentences(client, headers, payload), allow_silence, mark_silent):
                index += 1
                if not store.add_sentence(turn_id, index, text):
                    return
                yield event("sentence", index=index, text=text)
                if with_audio:
                    if store.is_interrupted(turn_id):
                        return
                    audio = await synthesize(client, SpeechRequest(text=text))
                    if store.is_interrupted(turn_id):
                        return
                    yield event("audio", index=index, **audio)
            if silent:
                yield event("silent")
            elif not index:
                raise HTTPException(502, "模型返回了空回复，请再试一次")
        if not store.finish(turn_id):
            return
        terminal = True
        yield event("done", turn_id=turn_id)
    except VideoInterrupted:
        return
    except (httpx.RequestError, ValueError, KeyError, TypeError, HTTPException) as exc:
        store.finish(turn_id, "failed")
        terminal = True
        logger.warning("对话流中断 turn=%s error=%s cause=%s", turn_id,
                       type(exc).__name__, type(exc.__cause__).__name__ if exc.__cause__ else "-")
        message = exc.detail if isinstance(exc, HTTPException) else "处理这轮回复时出错，请重新发送。"
        yield event("error", text=message)
    finally:
        if prepared:
            prepared.cancel()
        if not terminal:
            store.finish(turn_id, "interrupted")
            if with_video:
                await state.zhou.interrupt(turn_id)
