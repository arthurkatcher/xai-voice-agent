#!/usr/bin/env python3
"""xAI Voice Agent — uvicorn entrypoint.

The app itself lives in the ``app`` package; this module just runs it.
"""
from __future__ import annotations

import threading
import webbrowser

import uvicorn

from app.main import app
from app.settings import settings


def _open_browser() -> None:
    webbrowser.open(f"http://{settings.host}:{settings.port}")


def main() -> None:
    if settings.open_browser:
        threading.Timer(0.8, _open_browser).start()
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
