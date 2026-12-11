"""Bounded, local-only health samples from the actual foreground device window."""
from collections import deque
import time
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from backend.api.meeting import local_request


class DisplaySample(BaseModel):
    stage: Literal["visible", "playing"]
    window_ms: int = Field(ge=0, le=300000)
    total: int = Field(ge=0, le=100000)
    dropped: int = Field(ge=0, le=100000)
    width: int = Field(ge=1, le=8192)
    height: int = Field(ge=1, le=8192)
    page_ms: int = Field(ge=0, le=2**53-1)


def display_health_router():
    router = APIRouter(prefix="/api/device/display", dependencies=[Depends(local_request)])
    recent = deque(maxlen=120)

    @router.post("", status_code=204)
    def record(sample: DisplaySample):
        row = sample.model_dump()
        row["uptime_s"] = round(time.monotonic(), 3)
        recent.append(row)

    @router.get("")
    def read():
        return {"samples": list(recent)}

    return router
