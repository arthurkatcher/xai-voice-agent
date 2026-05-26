"""Async debug event logger — rotating JSONL only.

By default verbose per-frame audio events are dropped at the source. Set
``XAI_VOICE_LOG_IO=1`` to keep IO-level events; set
``XAI_VOICE_LOG_FULL_AUDIO=1`` to keep their raw base64 payloads.

Storage is a single JSONL file rotated by size — default cap is 10 MB
with one ``.1`` backup (so worst-case footprint is 20 MB). Nothing
touches the SQLite database.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from .utils import now_iso_us, short_id


# Event types we never persist — they fire many times per second and
# carry base64 audio. Opt in for one debugging session by setting both
# XAI_VOICE_LOG_IO=1 and XAI_VOICE_LOG_FULL_AUDIO=1 in .env.
VERBOSE_EVENT_TYPES = frozenset({
    "audio",
    "client_audio_chunk_seen",
    "input_audio_buffer.append",
    "response.output_audio.delta",
})


def summarize_value(value, log_full_audio: bool):
    if not isinstance(value, str):
        return value
    if log_full_audio or len(value) < 512:
        return value
    return {
        "_base64_omitted": True,
        "chars": len(value),
        "sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
        "head": value[:96],
        "tail": value[-96:],
    }


def summarize_payload(payload, log_full_audio: bool):
    if isinstance(payload, dict):
        return {k: summarize_value(v, log_full_audio) for k, v in payload.items()}
    return summarize_value(payload, log_full_audio)


class DebugLogger:
    """Append-only JSONL event log with size-based rotation."""

    def __init__(
        self,
        jsonl_path,
        *,
        log_io_events: bool = False,
        log_full_audio: bool = False,
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 1,
    ) -> None:
        self.jsonl_path = Path(jsonl_path)
        self.log_io_events = log_io_events
        self.log_full_audio = log_full_audio
        self.lock = asyncio.Lock()

        self._handler = RotatingFileHandler(
            self.jsonl_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        self._handler.setFormatter(logging.Formatter("%(message)s"))
        self._logger = logging.getLogger(f"debug-events:{self.jsonl_path}")
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        # Avoid duplicate handlers if the same logger name is reused.
        for h in list(self._logger.handlers):
            self._logger.removeHandler(h)
        self._logger.addHandler(self._handler)

    async def close(self) -> None:
        self._handler.close()
        self._logger.removeHandler(self._handler)

    async def write(
        self,
        *,
        conversation_id: Optional[str],
        message_id: Optional[str],
        direction: str,
        event_type: str,
        payload=None,
        note: str = "",
        io: bool = False,
    ) -> Optional[str]:
        # Two gates: high-frequency event types are dropped unless both
        # log_io_events and log_full_audio are on; explicit io=True calls
        # require log_io_events.
        if event_type in VERBOSE_EVENT_TYPES:
            if not (self.log_io_events and self.log_full_audio):
                return None
        if io and not self.log_io_events:
            return None

        event_id = short_id("evt")
        payload = summarize_payload(payload or {}, self.log_full_audio)
        record = {
            "id": event_id,
            "ts": now_iso_us(),
            "conversation_id": conversation_id,
            "message_id": message_id,
            "direction": direction,
            "event_type": event_type,
            "note": note,
            "payload": payload,
        }
        async with self.lock:
            await asyncio.to_thread(
                self._logger.info, json.dumps(record, ensure_ascii=False)
            )
        return event_id


# Module-level singleton, initialized by app startup.
debug_log: Optional[DebugLogger] = None


def init_debug_log(jsonl_path, **kwargs) -> DebugLogger:
    global debug_log
    debug_log = DebugLogger(jsonl_path, **kwargs)
    return debug_log
