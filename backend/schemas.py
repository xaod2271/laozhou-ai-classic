"""前后端交换的对话、配音和播放进度数据。"""
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from backend.settings import VOICE_STYLE


class ChatTurn(BaseModel):
    question: str
    answer: str


class ChatRequest(BaseModel):
    message: str = Field(min_length=1)
    history: list[ChatTurn] = Field(default_factory=list)
    turn_id: UUID | None = None
    source: Literal["text", "voice"] = "text"
    draft_id: UUID | None = None
    roi_ready: bool = False


class SpeechRequest(BaseModel):
    text: str = Field(min_length=1)
    instruction: str = VOICE_STYLE


class PlaybackProgress(BaseModel):
    heard: int = Field(ge=0)
    played_ms: int | None = Field(default=None, ge=0, le=2147483647)
    interrupted: bool = False
