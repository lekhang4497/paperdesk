"""Tokens: in the keyring of the system when there is one, else in a file that only this user can read.

    vault.put("overleaf", token)    -> "keyring" or "file"
    vault.get("overleaf")           -> the token, or None
    vault.where("overleaf")         -> "environment", "keyring", "file" or None; cheap, for pages
    vault.remove("overleaf")

The environment variables PAPERDESK_GITHUB_TOKEN, PAPERDESK_OVERLEAF_TOKEN and PAPERDESK_OPENREVIEW_TOKEN win over what is
stored. The file is secrets.json in the config folder. It also notes which tokens are in the keyring, so that a locked
keyring is reported as such and not as "no token", and so that a page does not have to open the keyring.

Values never appear in a log, an exception or the data folder.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import platformdirs

from .errors import ActionError
from .userconfig import config_dir
from .workspace import write_text_atomic

log = logging.getLogger(__name__)
NAMES = ("github", "overleaf", "openreview")
SERVICE = "paperdesk"
IN_KEYRING = {"in": "keyring"}          # what the file holds instead of a token that is in the keyring
KEYRING_TIMEOUT = 30.0                  # seconds; an unlock window may be waiting where nobody sees it
_lock = threading.RLock()


def get(name: str) -> str | None:
    """The token, or None when there is none. ActionError when it is in a keyring that does not open."""
    from_env = os.environ.get(_variable(name), "").strip()
    if from_env:
        return from_env
    entry = _read().get(name)
    if entry != IN_KEYRING:
        return entry if isinstance(entry, str) and entry else None
    try:
        return _call(lambda: _keyring().get_password(SERVICE, _account(name))) or None
    except Exception as exc:  # noqa: BLE001  (every backend has its own errors)
        log.warning("The keyring did not give the %s token: %s", name, type(exc).__name__)
        raise ActionError(f"The {name.capitalize()} token is in the keyring of this computer, which did not open. Unlock it and "
                          "try again, or enter the token again in Settings.") from None


def put(name: str, value: str) -> str:
    """Store a token and return where it is now: "keyring" or "file". ActionError when it cannot be a token."""
    _variable(name)
    value = str(value or "").strip()
    if not re.fullmatch(r"[!-~]{8,8000}", value):
        raise ActionError("This does not look like a token. Copy it again, without spaces or line breaks.")
    with _lock:
        place = "keyring" if _put_in_keyring(name, value) else "file"
        _write({**_read(), name: IN_KEYRING if place == "keyring" else value})
    return place


def remove(name: str) -> None:
    """Forget a token. ActionError when the keyring does not open, because then the token is still there."""
    _variable(name)
    with _lock:
        known = _read()
        if known.get(name) == IN_KEYRING:
            try:
                ring = _keyring()
                if _call(lambda: ring.get_password(SERVICE, _account(name))) is not None:
                    _call(lambda: ring.delete_password(SERVICE, _account(name)))
            except Exception as exc:  # noqa: BLE001
                log.warning("The keyring did not remove the %s token: %s", name, type(exc).__name__)
                raise ActionError(f"The {name.capitalize()} token was not removed, because the keyring of this computer did not "
                                  "open. Unlock it and try again.") from None
        if known.pop(name, None) is not None:
            _write(known)


def where(name: str) -> str | None:
    """Where the token is: "environment", "keyring", "file" or None. Does not open the keyring."""
    if os.environ.get(_variable(name), "").strip():
        return "environment"
    entry = _read().get(name)
    if entry == IN_KEYRING:
        return "keyring"
    return "file" if isinstance(entry, str) and entry else None


def _variable(name: str) -> str:
    if name not in NAMES:
        raise ValueError(f"unknown token name {name!r}")
    return f"PAPERDESK_{name.upper()}_TOKEN"


# ---------------------------------------------------------------- the file
def _file() -> Path:
    return config_dir() / "secrets.json"


def _read() -> dict[str, Any]:
    path = _file()
    try:
        if os.name == "posix" and path.stat().st_mode & 0o077:      # copied or restored without its permissions
            path.chmod(0o600)
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(data: dict[str, Any]) -> None:
    path = _file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_text_atomic(path, json.dumps(data, indent=1) + "\n", mode=0o600)
    except OSError as exc:
        raise ActionError(f"The token could not be saved in {path.parent}: {exc.strerror or exc}.") from exc


# ---------------------------------------------------------------- the keyring
def _account(name: str) -> str:
    """The user name of the entry. Another config folder (a second installation, a test) must not replace this one's token."""
    folder = config_dir()
    usual = Path(platformdirs.user_config_dir("paperdesk", appauthor=False))
    return name if folder == usual else f"{name} ({folder})"


def _keyring() -> Any:
    """The keyring in use. Raises when the package is missing or has no safe place: its last resort has priority 0, and
    plain files, which are no better than ours, are below 1."""
    import keyring

    found = _call(keyring.get_keyring)
    if found.priority < 1:
        raise RuntimeError("no usable keyring")
    return found


def _put_in_keyring(name: str, value: str) -> bool:
    """False when there is no keyring or it does not keep the value: Windows, for one, cuts off long ones."""
    try:
        ring = _keyring()
        _call(lambda: ring.set_password(SERVICE, _account(name), value))
        if _call(lambda: ring.get_password(SERVICE, _account(name))) == value:
            return True
        with contextlib.suppress(Exception):
            _call(lambda: ring.delete_password(SERVICE, _account(name)))
    except Exception as exc:  # noqa: BLE001
        log.info("No keyring is used: %s", type(exc).__name__)
    return False


def _call(action: Callable[[], Any]) -> Any:
    """`action()`, given up after KEYRING_TIMEOUT. It runs in a daemon thread, which cannot keep the app from ending."""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = action()
        except BaseException as exc:  # noqa: BLE001  (raised again below)
            box["error"] = exc
    thread = threading.Thread(target=run, name="paperdesk-keyring", daemon=True)
    thread.start()
    thread.join(KEYRING_TIMEOUT)
    if "error" in box:
        raise box["error"]
    if "value" not in box:
        raise TimeoutError("the keyring did not answer")
    return box["value"]
