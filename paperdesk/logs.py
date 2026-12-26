"""The log file. Everything that looks like a secret is removed before a line is written.

Tokens and passwords are never logged on purpose. This filter is the second line of defence: a library may put a URL with
a login, or a header, into an exception text.
"""
from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_SECRETS = [
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{8,}"), r"\1 [removed]"),
    (re.compile(r"(?i)(\w+://)[^\s/@:]+(:[^\s/@]*)?@"), r"\1[removed]@"),
    (re.compile(r"\b(gh[pousr]_|github_pat_|olp_)\w{8,}"), r"\1[removed]"),
    (re.compile(r"\beyJ[\w-]{8,}\.[\w-]+\.[\w-]*"), "[removed token]"),
    (re.compile(r"""(?i)(["']?\b[\w-]*(?:password|passwd|token|secret|otp|import_key|csrf)\b["']?\s*[:=]\s*["']?)[^\s"',&;}]+"""),
     r"\1[removed]"),
]


def redact(text: str) -> str:
    """`text` without tokens, passwords and logins inside URLs."""
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


class RedactingFormatter(logging.Formatter):
    """Redacts the finished line, so that arguments and tracebacks are covered too."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class _LogFile(RotatingFileHandler):
    """Its own class, so that `start` can find the one it added before."""


def start(path: Path, level: int = logging.INFO) -> Path:
    """Write the logs of Paperdesk and its libraries to `path` (three files of 500 kB at most) from now on, instead of to
    the file of an earlier call. Returns `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = _LogFile(path, maxBytes=500_000, backupCount=2, encoding="utf-8", delay=True)
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    for old in [h for h in root.handlers if isinstance(h, _LogFile)]:
        root.removeHandler(old)
        old.close()
    root.addHandler(handler)
    root.setLevel(level)
    return path
