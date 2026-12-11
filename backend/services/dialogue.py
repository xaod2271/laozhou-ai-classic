"""构造带本地记忆的请求，解析百炼回复的文本增量与句界。"""
import asyncio
import json
import re
from contextlib import aclosing
from uuid import uuid4

import httpx
from fastapi import HTTPException

from backend.integrations.bailian_api import auth_headers, check_upstream
from backend.schemas import ChatRequest
from backend.settings import CHAT_URL, config

# 等待下一个字，便于把同一句末尾的引号和连续标点一起送去朗读。
SENTENCE_END = re.compile(r"""[。！？!?；;]+[”’」』）】"']*|\.(?=\s)|\n+""")


def build_messages(store, body, turn_id):
    messages = store.context(body.message, exclude_id=turn_id)
    messages[0]["content"] += "用适合口头交流的自然中文回答，避免朗读困难的排版。只有用户主动发起对话时你才会回复，不要声称能定时提醒。"
    # 旧客户端的 history 可能已经在本机数据库中。只补充本地缺失的轮次。
    known_questions = {
        re.sub(r"^〔[^〕]+〕", "", item["content"]).strip()
        for item in messages if item["role"] == "user"
    }
    if body.history:
        legacy = [(turn.question, turn.answer) for turn in body.history[-4:]]
        for question, answer in store.filter_legacy_history(legacy, exclude_id=turn_id):
            if question.strip() not in known_questions:
                messages.append({"role": "user", "content": question})
                messages.append({"role": "assistant", "content": answer})
    messages.append({"role": "user", "content": body.message.strip()})
    return messages


def turn_payload(store, body, turn_id):
    return {
        "model": config.get("DASHSCOPE_MODEL") or "qwen3.5-flash",
        "messages": build_messages(store, body, turn_id),
        "enable_thinking": False,
    }


async def prepare_voice_draft(state, text):
    # Read the same context the final POST will construct, without creating a turn.
    payload = await asyncio.to_thread(turn_payload, state.memory, ChatRequest(message=text, source="voice"), None)
    headers = auth_headers()
    return payload, lambda ready: model_deltas(state.cloud_http, headers, ready, video=True)


async def begin_turn(store, body):
    headers = auth_headers()
    message = body.message.strip()
    if not message:
        raise HTTPException(422, "请输入问题或重新说一句话")
    turn_id = str(body.turn_id or uuid4())
    if not await asyncio.to_thread(store.start_turn, turn_id, message, body.source):
        raise HTTPException(409, "这轮对话已经提交或已被打断")
    try:
        payload = await asyncio.to_thread(turn_payload, store, body, turn_id)
    except Exception:
        store.finish(turn_id, "failed")
        raise
    return turn_id, headers, payload


def take_sentences(buffer, final=False, *, keep_spacing=False):
    sentences = []
    start = 0
    for boundary in SENTENCE_END.finditer(buffer):
        if boundary.end() == len(buffer) and not final:
            break
        text = buffer[start:boundary.end()]
        if keep_spacing and not text.strip():
            continue  # Carry paragraph spacing into the next spoken text.
        if text.strip():
            sentences.append(text if keep_spacing else text.strip())
        start = boundary.end()
    remaining = buffer[start:]
    if final and remaining.strip():
        sentences.append(remaining if keep_spacing else remaining.strip())
        remaining = ""
    return sentences, remaining


def event(kind, **values):
    return json.dumps({"type": kind, **values}, ensure_ascii=False) + "\n"


async def model_deltas(client, headers, payload, *, video=False):
    if video:
        payload["messages"][0]["content"] += "你是正在和用户视频聊天的老周。用连贯、口语化的话直接回应，日常聊天尽量简短。尊重用户对原文和长度的要求。"
    try:
        async with client.stream("POST", CHAT_URL, headers=headers, json={**payload, "stream": True}) as response:
            check_upstream(response, "对话")
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                if not data:
                    continue
                chunk = json.loads(data)
                if chunk.get("error"):
                    raise HTTPException(502, "百炼在生成回复时返回了错误")
                choices = chunk.get("choices") or []
                if choices:
                    text = choices[0].get("delta", {}).get("content")
                    if text:
                        yield text
    except (httpx.ConnectError, httpx.ProxyError) as exc:
        raise HTTPException(503, "无法连接百炼对话服务，请检查网络或代理后重试。") from exc
    except httpx.TimeoutException as exc:
        raise HTTPException(504, "等待百炼对话回复超时，请重新发送。") from exc
    except httpx.RequestError as exc:
        raise HTTPException(502, "接收百炼对话时连接中断，请重新发送。") from exc
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        raise HTTPException(502, "百炼对话返回了无法解析的回复，请重新发送。") from exc
    raise HTTPException(502, "回复连接提前结束")


SILENT_GREETING = "[静默]"


async def greeting_deltas(source, allow_silence, on_silence):
    """Consume a possibly fragmented control word before sending any text to TTS."""
    async with aclosing(source):
        prefix = ""
        decided = not allow_silence
        async for part in source:
            if decided:
                yield part
                continue
            prefix = (prefix + part).lstrip()
            if prefix.startswith(SILENT_GREETING):
                on_silence()
                return
            if not SILENT_GREETING.startswith(prefix):
                decided = True
                yield prefix
                prefix = ""
        if prefix:
            # A truncated control word must not be spoken or persisted.
            raise HTTPException(502, "主动问候决策不完整")


async def model_sentences(client, headers, payload):
    pending = ""
    async for delta in model_deltas(client, headers, payload):
        sentences, pending = take_sentences(pending + delta)
        for text in sentences:
            yield text
    for text in take_sentences(pending, final=True)[0]:
        yield text
