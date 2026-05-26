from datetime import datetime
import uuid


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def now_iso_us() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def short_id(prefix: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
    return f"{prefix}_{stamp}_{uuid.uuid4().hex[:8]}"


def normalize_text(text) -> str:
    return " ".join((text or "").split())


def estimate_tokens(text) -> int:
    return max(0, (len(text or "") + 3) // 4)


def parse_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def extract_usage_details(usage: dict) -> dict:
    input_details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    output_details = usage.get("output_tokens_details") or usage.get("completion_tokens_details") or {}
    cached_tokens = (
        input_details.get("cached_tokens")
        or usage.get("cached_prompt_text_tokens")
        or 0
    )
    cost_ticks = usage.get("cost_in_usd_ticks")
    details = {
        "cached_tokens": int(cached_tokens or 0),
        "cost_in_usd_ticks": int(cost_ticks or 0) if cost_ticks is not None else None,
        "cost_usd": (int(cost_ticks) / 10_000_000_000) if cost_ticks is not None else None,
        "input_tokens_details": input_details,
        "output_tokens_details": output_details,
        "num_sources_used": usage.get("num_sources_used"),
    }
    return {key: value for key, value in details.items() if value not in (None, {}, [])}


def clean_dialogue_title(title: str, fallback_text: str = "") -> str:
    title = normalize_text(title).strip(" \"'`.,:;")
    if not title:
        title = normalize_text(fallback_text)
    words = title.split()
    if len(words) > 6:
        title = " ".join(words[:6])
    return title[:48].strip() or "New dialogue"
