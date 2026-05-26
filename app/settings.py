from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


PACKAGE_DIR = Path(__file__).resolve().parent
APP_DIR = PACKAGE_DIR.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=APP_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    xai_api_key: str = Field(default="", alias="XAI_API_KEY")

    host: str = "127.0.0.1"
    port: int = 8765
    open_browser: bool = True

    ws_url: str = "wss://api.x.ai/v1/realtime?model=grok-voice-latest"
    chat_completions_url: str = "https://api.x.ai/v1/chat/completions"
    title_model: str = "grok-3-mini-fast"
    transcription_model: str = "grok-2-audio"

    voice: str = "eve"
    instructions: str = "You are a helpful voice assistant. Keep responses concise."
    sample_rate: int = 24000
    vad_threshold: float = 0.85
    vad_silence_ms: int = 800
    temperature: float = 0.8
    max_response_output_tokens: int = 4096

    ws_ping_interval: float = 20.0
    ws_ping_timeout: float = 20.0

    log_io_events: bool = Field(default=False, alias="XAI_VOICE_LOG_IO")
    log_full_audio: bool = Field(default=False, alias="XAI_VOICE_LOG_FULL_AUDIO")
    log_jsonl: bool = Field(default=False, alias="XAI_VOICE_LOG_JSONL")

    db_path: Path = APP_DIR / "voice_agent.db"
    debug_jsonl_path: Path = APP_DIR / "debug_events.jsonl"
    log_path: Path = APP_DIR / "voice_agent.log"
    static_dir: Path = APP_DIR / "static"

    build_id: str = "ten-out-of-ten-1"


settings = Settings()
