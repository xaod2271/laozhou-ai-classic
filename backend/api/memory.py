"""历史查询及按本地日期、轮次删除记忆。"""
import asyncio
from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

router = APIRouter()


@router.get("/api/history")
def history(request: Request, response: Response, limit: int = Query(30, ge=1, le=200)):
    response.headers["Cache-Control"] = "no-store"
    return {"turns": request.app.state.memory.history(limit)}


def memory_day(day: str) -> str:
    try:
        parsed = date.fromisoformat(day)
    except ValueError:
        parsed = None
    if parsed is None or parsed.isoformat() != day:
        raise HTTPException(422, "日期请使用 YYYY-MM-DD 格式")
    return day


@router.get("/api/memory/days")
def memory_days(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"days": request.app.state.memory.days()}


@router.get("/api/memory/days/{day}")
def memory_turns(request: Request, response: Response, day: str = Depends(memory_day)):
    response.headers["Cache-Control"] = "no-store"
    return {"turns": request.app.state.memory.turns_for_day(day)}


async def forget_turns(state, day: str, turn_id: str | None = None):
    deleted = await asyncio.to_thread(state.memory.delete_history, day, turn_id)
    if deleted:
        state.drafts.discard_pending()
        await state.zhou.interrupt_deleted(deleted)
    return {"deleted_ids": deleted}


@router.delete("/api/memory/days/{day}")
async def forget_day(request: Request, day: str = Depends(memory_day)):
    return await forget_turns(request.app.state, day)


@router.delete("/api/memory/days/{day}/turns/{turn_id}")
async def forget_one(request: Request, turn_id: UUID, day: str = Depends(memory_day)):
    return await forget_turns(request.app.state, day, str(turn_id))
