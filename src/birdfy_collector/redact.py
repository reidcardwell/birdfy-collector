"""Secret redaction for logs and messages."""

import logging
import re
import sys

_secrets: set[str] = set()
_URL_QUERY = re.compile(r"(https?://[^\s?#\"'<>]*)(?:\?[^\s\"'<>]*)")
MASK = "***"


def register(value) -> None:
    if value:
        _secrets.add(str(value))


def redact(text) -> str:
    text = str(text)
    for secret in sorted(_secrets, key=len, reverse=True):
        text = text.replace(secret, MASK)
    return _URL_QUERY.sub(r"\1", text)


class RedactingFormatter(logging.Formatter):
    def format(self, record) -> str:
        return redact(super().format(record))


def setup_logging(level: str = "info") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
