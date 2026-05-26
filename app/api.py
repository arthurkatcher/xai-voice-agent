"""REST API endpoints — Pydantic-typed, no GET-side-effects."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import state
from .settings import settings


router = APIRouter()


class ConversationSummary(BaseModel):
    id: str
    title: str
    title_status: str
    updated_at: str
    total_tokens: int


class Message(BaseModel):
    id: str
    role: str
    text: str
    input_tokens: int = 0
    input_tokens_estimated: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    settings_version_id: Optional[str] = None


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


class Conversation(BaseModel):
    id: str
    title: str
    title_status: str
    created_at: str
    updated_at: str
    messages: list[Message] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    counted_response_ids: list[str] = Field(default_factory=list)


class DeleteResult(BaseModel):
    deleted: bool


class VersionInfo(BaseModel):
    build_id: str


class SearchHit(BaseModel):
    id: str
    conversation_id: str
    conversation_title: Optional[str] = None
    role: str
    text: str
    position: int


class SettingsVersion(BaseModel):
    id: str
    created_at: str
    voice: str
    instructions: str
    temperature: float = Field(ge=0.0, le=2.0)
    max_response_output_tokens: int = Field(ge=1, le=32768)
    vad_threshold: float = Field(ge=0.0, le=1.0)
    vad_silence_ms: int = Field(ge=0, le=10000)
    is_current: bool = False


class SettingsCreate(BaseModel):
    voice: str
    instructions: str
    temperature: float = Field(ge=0.0, le=2.0)
    max_response_output_tokens: int = Field(ge=1, le=32768)
    vad_threshold: float = Field(ge=0.0, le=1.0)
    vad_silence_ms: int = Field(ge=0, le=10000)


@router.get("/api/version", response_model=VersionInfo)
async def version() -> VersionInfo:
    return VersionInfo(build_id=settings.build_id)


@router.get("/api/conversations", response_model=list[ConversationSummary])
async def list_conversations() -> list[ConversationSummary]:
    await state.store.ensure_one()
    return [ConversationSummary(**c) for c in await state.store.list()]


@router.post("/api/conversations", response_model=Conversation)
async def new_conversation() -> Conversation:
    return Conversation(**await state.store.new())


@router.get("/api/conversations/{conversation_id}", response_model=Conversation)
async def get_conversation(conversation_id: str) -> Conversation:
    conversation = await state.store.get(conversation_id)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return Conversation(**conversation)


@router.delete("/api/conversations/{conversation_id}", response_model=DeleteResult)
async def delete_conversation(conversation_id: str) -> DeleteResult:
    deleted = await state.store.delete(conversation_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return DeleteResult(deleted=True)


@router.get("/api/search", response_model=list[SearchHit])
async def search(q: str, limit: int = 20) -> list[SearchHit]:
    if not q.strip():
        return []
    hits = await state.store.search(q, limit=limit)
    return [SearchHit(**h) for h in hits]


@router.get("/api/settings", response_model=SettingsVersion)
async def get_current_settings() -> SettingsVersion:
    record = await state.store.get_current_settings()
    if not record:
        raise HTTPException(status_code=404, detail="No settings configured")
    return SettingsVersion(**record, is_current=True)


@router.post("/api/settings", response_model=SettingsVersion)
async def create_settings(payload: SettingsCreate) -> SettingsVersion:
    record = await state.store.create_settings_version(payload.model_dump())
    return SettingsVersion(**record, is_current=True)


@router.get("/api/settings/versions", response_model=list[SettingsVersion])
async def list_settings_versions() -> list[SettingsVersion]:
    return [SettingsVersion(**r) for r in await state.store.list_settings_versions()]


@router.get("/api/settings/{settings_version_id}", response_model=SettingsVersion)
async def get_settings_version(settings_version_id: str) -> SettingsVersion:
    record = await state.store.get_settings(settings_version_id)
    if not record:
        raise HTTPException(status_code=404, detail="Settings version not found")
    current = await state.store.get_current_settings()
    return SettingsVersion(**record, is_current=bool(current and current["id"] == record["id"]))


@router.post("/api/settings/{settings_version_id}/select", response_model=SettingsVersion)
async def select_settings_version(settings_version_id: str) -> SettingsVersion:
    record = await state.store.set_current_settings(settings_version_id)
    if not record:
        raise HTTPException(status_code=404, detail="Settings version not found")
    return SettingsVersion(**record, is_current=True)


@router.get("/api/messages/{message_id}/settings", response_model=SettingsVersion)
async def get_message_settings(message_id: str) -> SettingsVersion:
    record = await state.store.get_settings_for_message(message_id)
    if not record:
        raise HTTPException(status_code=404, detail="No settings attached to this message")
    current = await state.store.get_current_settings()
    return SettingsVersion(**record, is_current=bool(current and current["id"] == record["id"]))
