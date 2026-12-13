import logging
import re
import sys
from typing import Iterable

from app.core.config import settings

_SECRET_PATTERNS = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(/bot\d+:)[A-Za-z0-9_\-]{15,}"), r"\1[REDACTED]"),
    (re.compile(r"([?&](?:key|api_key|token|apikey)=)[^&\s'\"]+", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"((?:postgres(?:ql)?(?:\+\w+)?|https?)://[^:\s/]+:)[^@\s/]+(@)", re.IGNORECASE), r"\1[REDACTED]\2"),
    (re.compile(r"\bsk-or-v1-[A-Za-z0-9]{10,}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"), "[REDACTED]"),
)


def _configured_secrets() -> Iterable[str]:
    candidates = (
        settings.BOT_TOKEN,
        settings.OPENROUTER_API_KEY,
        settings.GEMINI_API_KEY,
        settings.AI_HORDE_API_KEY,
        settings.DB_PASSWORD,
    )
    for val in candidates:
        if val and len(val) >= 6 and val != "0000000000":
            yield val


def sanitize_secrets(text: str) -> str:
    """Redacts known configured secrets and common credential patterns from logs/errors."""
    if not text:
        return text
    masked = text
    for secret in _configured_secrets():
        if secret in masked:
            masked = masked.replace(secret, "[REDACTED]")
    for pattern, replacement in _SECRET_PATTERNS:
        masked = pattern.sub(replacement, masked)
    return masked


class RedactingFormatter(logging.Formatter):
    """Logging formatter that masks secrets in both log messages and exception tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        return sanitize_secrets(formatted)


def setup_logger():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))

    logging.basicConfig(
        level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
        handlers=[handler],
        force=True,
    )
    # Quiet overly verbose third party loggers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("aiogram").setLevel(logging.INFO)