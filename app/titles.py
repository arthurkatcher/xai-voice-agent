"""Async dialogue-title generator using httpx."""
from __future__ import annotations

import httpx

from .log import logger
from .settings import settings
from .utils import clean_dialogue_title, normalize_text


async def _request_title(user_text: str, api_key: str) -> str:
    payload = {
        "model": settings.title_model,
        "temperature": 0,
        "max_tokens": 18,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Name a voice-chat dialogue from the user's first message. "
                    "Return only a concise title, 2 to 6 words, no quotes, no "
                    "punctuation at the end."
                ),
            },
            {"role": "user", "content": user_text},
        ],
    }
    async with httpx.AsyncClient(timeout=8.0) as client:
        response = await client.post(
            settings.chat_completions_url,
            json=payload,
            headers={"Authorization": f"Bearer {api_key}"},
        )
        response.raise_for_status()
        data = response.json()
    content = data["choices"][0]["message"]["content"]
    return clean_dialogue_title(content, fallback_text=user_text)


async def generate_dialogue_title(user_text: str, api_key: str | None = None) -> str:
    api_key = api_key or settings.xai_api_key
    user_text = normalize_text(user_text)
    if not api_key or not user_text:
        return clean_dialogue_title(user_text, fallback_text=user_text)
    try:
        return await _request_title(user_text, api_key)
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
        logger.info("TITLE_GENERATION_FAILED: %s", exc)
        return clean_dialogue_title(user_text, fallback_text=user_text)
