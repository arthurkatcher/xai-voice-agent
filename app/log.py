import logging

from .settings import settings


def configure_logging() -> logging.Logger:
    logging.basicConfig(
        filename=str(settings.log_path),
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        filemode="a",
    )
    return logging.getLogger("voice-fastapi")


logger = configure_logging()
