"""Process-wide singletons. Initialized on FastAPI startup."""
from __future__ import annotations

from typing import Optional

from .db import HistoryStore
from .debug_log import DebugLogger


store: Optional[HistoryStore] = None
debug_log: Optional[DebugLogger] = None


def set_store(value: HistoryStore) -> None:
    global store
    store = value


def set_debug_log(value: DebugLogger) -> None:
    global debug_log
    debug_log = value
