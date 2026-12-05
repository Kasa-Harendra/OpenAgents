import logging
import sys
from typing import Optional


def get_harness_logger(name: str = "openagents") -> logging.Logger:
    """
    Return a configured logger for OpenAgents harness execution steps.
    Uses a single StreamHandler on the 'openagents' root logger with propagate=False
    so logs appear cleanly in the terminal without duplicating Uvicorn's root handler.
    """
    root = logging.getLogger("openagents")
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        formatter = logging.Formatter(
            fmt="%(asctime)s | %(levelname)-5s | %(name)s | %(message)s",
            datefmt="%H:%M:%S",
        )
        handler.setFormatter(formatter)
        root.addHandler(handler)
        root.setLevel(logging.INFO)
        root.propagate = False

    return logging.getLogger(name)


def short_id(value: Optional[str], length: int = 8) -> str:
    if not value:
        return "-"
    return str(value)[:length]


def preview_text(value: object, max_chars: int = 120) -> str:
    if value is None:
        return ""
    text = " ".join(str(value).split())
    if len(text) > max_chars:
        return text[:max_chars] + "..."
    return text
