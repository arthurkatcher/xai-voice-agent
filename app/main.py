"""FastAPI app factory + composition root."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import api, realtime, state
from .db import HistoryStore
from .debug_log import DebugLogger
from .log import logger
from .settings import settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.xai_api_key:
        logger.warning("XAI_API_KEY is not set — WebSocket connections will fail.")

    debug = DebugLogger(
        settings.debug_jsonl_path,
        log_io_events=settings.log_io_events,
        log_full_audio=settings.log_full_audio,
    )
    state.set_debug_log(debug)

    store = await HistoryStore.create(settings.db_path)
    state.set_store(store)
    await store.ensure_settings_seed({
        "voice": settings.voice,
        "instructions": settings.instructions,
        "temperature": settings.temperature,
        "max_response_output_tokens": settings.max_response_output_tokens,
        "vad_threshold": settings.vad_threshold,
        "vad_silence_ms": settings.vad_silence_ms,
    })

    try:
        yield
    finally:
        await store.close()
        await debug.close()
        state.set_store(None)  # type: ignore[arg-type]
        state.set_debug_log(None)  # type: ignore[arg-type]


def create_app() -> FastAPI:
    app = FastAPI(title="xAI Voice Agent", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(settings.static_dir)), name="static")
    app.include_router(api.router)
    app.include_router(realtime.router)

    @app.middleware("http")
    async def no_cache_static(request, call_next):
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
            response.headers["X-xAI-Voice-Build"] = settings.build_id
        return response

    @app.get("/")
    async def index():
        return FileResponse(settings.static_dir / "index.html")

    return app


app = create_app()
