"""WebSocket bridge between the browser and the xAI Realtime API."""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
import websockets

from . import state
from .log import logger
from .settings import settings
from .titles import generate_dialogue_title
from .utils import normalize_text


router = APIRouter()


async def maybe_generate_dialogue_title(
    conversation_id: str,
    user_text: str,
    send_client,
    title_func=generate_dialogue_title,
) -> None:
    """Fire-and-forget title generation after the first user message."""
    conversation = await state.store.get(conversation_id)
    if not conversation or conversation.get("title_status") not in ("draft", "error"):
        return

    await state.store.mark_title_loading(conversation_id)
    if state.debug_log is not None:
        await state.debug_log.write(
            conversation_id=conversation_id,
            message_id="",
            direction="server",
            event_type="title_generation_started",
            payload={"user_text_chars": len(user_text), "model": settings.title_model},
        )
    await send_client({
        "type": "title_loading",
        "conversation_id": conversation_id,
        "title_status": "loading",
    })

    title = await title_func(user_text)
    await state.store.set_title(conversation_id, title, status="ready")
    if state.debug_log is not None:
        await state.debug_log.write(
            conversation_id=conversation_id,
            message_id="",
            direction="server",
            event_type="title_generation_done",
            payload={"title": title, "model": settings.title_model},
        )
    await send_client({
        "type": "title_update",
        "conversation_id": conversation_id,
        "title": title,
        "title_status": "ready",
    })


def _new_state() -> dict:
    return {
        "active_response": False,
        "discard_response": False,
        "user_message_open": False,
        "current_user_text": "",
        "current_assistant_text": "",
        "current_user_message_id": "",
        "response_user_message_id": "",
        "current_assistant_message_id": "",
        "response_started_at": 0.0,
        "client_audio_chunks": 0,
        "xai_audio_chunks": 0,
    }


@router.websocket("/ws/{conversation_id}")
async def websocket_endpoint(websocket: WebSocket, conversation_id: str) -> None:
    await websocket.accept()

    if not settings.xai_api_key:
        await websocket.send_text(json.dumps({"type": "error", "message": "XAI_API_KEY is not set"}))
        await websocket.close()
        return

    s = _new_state()
    debug = state.debug_log

    active_settings = await state.store.get_current_settings()
    if active_settings is None:
        active_settings = await state.store.ensure_settings_seed({
            "voice": settings.voice,
            "instructions": settings.instructions,
            "temperature": settings.temperature,
            "max_response_output_tokens": settings.max_response_output_tokens,
            "vad_threshold": settings.vad_threshold,
            "vad_silence_ms": settings.vad_silence_ms,
        })
    settings_version_id = active_settings["id"]

    async def log(direction: str, event_type: str, payload=None, *, message_id: str = "", note: str = "", io: bool = False):
        if debug is None:
            return None
        return await debug.write(
            conversation_id=conversation_id,
            message_id=message_id,
            direction=direction,
            event_type=event_type,
            payload=payload,
            note=note,
            io=io,
        )

    async def send_client(payload: dict, *, message_id: str = "", note: str = ""):
        await log("server->browser", payload.get("type", "unknown"), payload, message_id=message_id, note=note, io=True)
        await websocket.send_text(json.dumps(payload))

    async def send_xai(xai_ws, payload: dict, *, message_id: str = "", note: str = ""):
        await log("server->xai", payload.get("type", "unknown"), payload, message_id=message_id, note=note, io=True)
        await xai_ws.send(json.dumps(payload))

    async def interrupt_response(xai_ws, reason: str) -> None:
        s["discard_response"] = True
        s["current_assistant_text"] = ""
        if not s["active_response"]:
            await send_client({"type": "interrupted", "reason": reason},
                              message_id=s["current_assistant_message_id"])
            return
        try:
            await send_xai(xai_ws, {"type": "response.cancel"},
                           message_id=s["current_assistant_message_id"], note=reason)
        except Exception as exc:
            logger.info("RESPONSE_CANCEL_FAILED: %s", exc)
        await send_client({"type": "interrupted", "reason": reason},
                          message_id=s["current_assistant_message_id"])

    headers = {"Authorization": f"Bearer {settings.xai_api_key}"}

    try:
        async with websockets.connect(
            settings.ws_url,
            extra_headers=headers,
            ping_interval=settings.ws_ping_interval,
            ping_timeout=settings.ws_ping_timeout,
        ) as xai_ws:
            config = {
                "type": "session.update",
                "session": {
                    "voice": active_settings["voice"],
                    "instructions": active_settings["instructions"],
                    "temperature": active_settings["temperature"],
                    "max_response_output_tokens": active_settings["max_response_output_tokens"],
                    "turn_detection": {
                        "type": "server_vad",
                        "threshold": active_settings["vad_threshold"],
                        "silence_duration_ms": active_settings["vad_silence_ms"],
                    },
                    "input_audio_transcription": {"model": settings.transcription_model},
                    "tools": [{"type": "web_search"}, {"type": "x_search"}],
                    "audio": {
                        "input": {"format": {"type": "audio/pcm", "rate": settings.sample_rate}},
                        "output": {"format": {"type": "audio/pcm", "rate": settings.sample_rate}},
                    },
                },
            }
            await send_xai(xai_ws, config, note=f"settings_version={settings_version_id}")

            async def client_to_xai() -> None:
                while True:
                    message = await websocket.receive_text()
                    event = json.loads(message)
                    event_type = event.get("type")
                    if event_type == "audio":
                        s["client_audio_chunks"] += 1
                        await send_xai(xai_ws, {
                            "type": "input_audio_buffer.append",
                            "audio": event.get("audio", ""),
                        })
                    elif event_type == "interrupt":
                        await interrupt_response(xai_ws, "client_voice")

            async def xai_to_client() -> None:
                async for raw in xai_ws:
                    event = json.loads(raw)
                    event_type = event.get("type") or ""
                    await log("xai->server", event_type, event, message_id=s["current_assistant_message_id"], io=True)

                    if event_type == "session.updated":
                        await send_client({"type": "ready", "sample_rate": settings.sample_rate})

                    elif event_type == "input_audio_buffer.speech_started":
                        if s["active_response"] and time.monotonic() - s["response_started_at"] < 0.9:
                            continue
                        s["current_user_message_id"] = ""
                        s["user_message_open"] = False
                        s["current_user_text"] = ""
                        await interrupt_response(xai_ws, "server_vad")
                        await send_client({"type": "speech_started"})

                    elif event_type == "conversation.item.input_audio_transcription.completed":
                        text = normalize_text(event.get("transcript", ""))
                        if not text:
                            continue
                        if s["user_message_open"] and text == s["current_user_text"]:
                            continue
                        if (
                            s["user_message_open"]
                            and len(text) < len(s["current_user_text"])
                            and s["current_user_text"].startswith(text)
                        ):
                            continue

                        s["current_user_text"] = text
                        s["user_message_open"] = True
                        message = await state.store.upsert_message(
                            conversation_id, "user", text,
                            settings_version_id=settings_version_id,
                        )
                        s["current_user_message_id"] = message["id"] if message else ""
                        conversation_after = await state.store.get(conversation_id)
                        if conversation_after and conversation_after.get("title_status") in ("draft", "error"):
                            asyncio.create_task(
                                maybe_generate_dialogue_title(conversation_id, text, send_client)
                            )
                        await send_client(
                            {"type": "user_transcript", "id": s["current_user_message_id"], "text": text},
                            message_id=s["current_user_message_id"],
                        )

                    elif event_type == "response.created":
                        s["active_response"] = True
                        s["response_started_at"] = time.monotonic()
                        s["discard_response"] = False
                        s["current_assistant_message_id"] = ""
                        s["response_user_message_id"] = s["current_user_message_id"]
                        s["xai_audio_chunks"] = 0

                    elif event_type == "response.output_audio.delta":
                        s["active_response"] = True
                        if not s["response_started_at"]:
                            s["response_started_at"] = time.monotonic()
                        if not s["discard_response"]:
                            s["xai_audio_chunks"] += 1
                            await send_client(
                                {
                                    "type": "audio",
                                    "audio": event.get("delta", ""),
                                    "chunk_index": s["xai_audio_chunks"],
                                },
                                message_id=s["current_assistant_message_id"],
                            )

                    elif event_type == "response.output_audio_transcript.delta":
                        s["active_response"] = True
                        if not s["response_started_at"]:
                            s["response_started_at"] = time.monotonic()
                        if s["discard_response"]:
                            continue
                        delta = event.get("delta", "")
                        s["user_message_open"] = False
                        s["current_assistant_text"] += delta
                        # Only emit the delta to the client; we'll persist
                        # the assistant message once .done arrives instead of
                        # rewriting the row on every delta.
                        await send_client(
                            {
                                "type": "assistant_delta",
                                "id": s["current_assistant_message_id"] or None,
                                "text": delta,
                            },
                            message_id=s["current_assistant_message_id"],
                        )

                    elif event_type == "response.output_audio_transcript.done":
                        if not s["discard_response"] and s["current_assistant_text"]:
                            saved = await state.store.upsert_message(
                                conversation_id,
                                "assistant",
                                s["current_assistant_text"],
                                replace_same_role=False,
                                settings_version_id=settings_version_id,
                            )
                            s["current_assistant_message_id"] = saved["id"]
                            await send_client(
                                {
                                    "type": "assistant_done",
                                    "id": s["current_assistant_message_id"],
                                    "text": s["current_assistant_text"],
                                },
                                message_id=s["current_assistant_message_id"],
                            )
                        s["current_assistant_text"] = ""

                    elif event_type == "response.done":
                        s["active_response"] = False
                        s["response_started_at"] = 0.0
                        response = event.get("response", {})
                        usage = response.get("usage") or event.get("usage")
                        if usage:
                            saved = await state.store.add_usage(
                                conversation_id,
                                usage,
                                response.get("id") or event.get("response_id", ""),
                                user_message_id=s["response_user_message_id"] or s["current_user_message_id"],
                                assistant_message_id=s["current_assistant_message_id"],
                            )
                            if saved:
                                await send_client(
                                    {
                                        "type": "usage_update",
                                        "usage": saved["usage"],
                                        "message_usage": saved.get("message_usage", {}),
                                        "usage_details": saved.get("usage_details", {}),
                                    },
                                    message_id=s["current_assistant_message_id"],
                                )
                        s["response_user_message_id"] = ""
                        s["discard_response"] = False

                    elif event_type == "error":
                        await send_client({
                            "type": "error",
                            "message": event.get("message", "Unknown xAI error"),
                        })

            tasks = [
                asyncio.create_task(client_to_xai()),
                asyncio.create_task(xai_to_client()),
            ]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for task in pending:
                task.cancel()
            for task in done:
                try:
                    task.result()
                except (WebSocketDisconnect, websockets.ConnectionClosed):
                    pass
    except (WebSocketDisconnect, websockets.ConnectionClosed):
        pass
    except Exception as exc:
        logger.exception("WS_BRIDGE_FAILED: %s", exc)
        try:
            await websocket.send_text(json.dumps({"type": "error", "message": str(exc)}))
        except Exception:
            pass
