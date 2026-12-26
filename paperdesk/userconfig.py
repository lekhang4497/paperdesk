"""config.yaml: what this computer remembers. It is never synced.

It lives in `$PAPERDESK_CONFIG` or the usual config folder of the system and holds where the data folder is, how sync is
set up, the OpenReview account name, extra host names and two random keys. Tokens are not here: see vault.py.

    cfg = UserConfig.load()
    cfg.data["sync"]["mode"]        # every key below always exists
    cfg.data["data_dir"] = "/some/folder"; cfg.save()
"""
from __future__ import annotations

import contextlib
import copy
import os
import secrets
from pathlib import Path

import platformdirs
import yaml

from .errors import ActionError
from .workspace import write_text_atomic

DEFAULTS: dict = {
    "data_dir": None,
    "sync": {"mode": "off", "remote": "", "login": ""},                 # mode: off|github|git, login: gh|token|git
    "openreview": {"name": "", "profile": "", "usernames": [], "emails": [], "expires": None},
    "overleaf": {},
    "hosts": [],                                                        # extra names this app may be opened under
    "import_key": "",                                                   # the bookmarklet proves itself with this one
    "secret_key": "",                                                   # signs the session cookie
}


def config_dir() -> Path:
    """The folder of config.yaml. Not created here."""
    env = os.environ.get("PAPERDESK_CONFIG")
    if env:
        return Path(env).expanduser().absolute()
    return Path(platformdirs.user_config_dir("paperdesk", appauthor=False))


def _with_defaults(loaded: dict) -> dict:
    """`loaded` with every missing key filled in; a value of the wrong kind is replaced. Unknown keys are kept."""
    data = {**loaded}
    for key, default in DEFAULTS.items():
        value = data.get(key)
        if isinstance(default, dict):
            data[key] = {**copy.deepcopy(default), **value} if isinstance(value, dict) else copy.deepcopy(default)
        elif isinstance(default, list):
            data[key] = [str(v) for v in value] if isinstance(value, list) else []
        elif value is None or not isinstance(value, str):
            data[key] = copy.deepcopy(default)
    return data


class UserConfig:
    """The parsed file. `data` is a plain dict: change it and call `save()`."""

    def __init__(self, path: Path, data: dict):
        self.path = path
        self.data = data

    @classmethod
    def load(cls) -> UserConfig:
        """Read the file, or start a new one. The two keys are made on the first load and saved at once, because the
        bookmarklet and open browser tabs must keep working after a restart."""
        path = config_dir() / "config.yaml"
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            loaded = {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise ActionError(f"{path} cannot be read. Repair it, or delete it to set Paperdesk up again "
                              "(your papers are in the data folder and stay as they are).") from exc
        if not isinstance(loaded, dict):
            raise ActionError(f"{path} is not a list of settings. Repair it, or delete it to set Paperdesk up again.")
        with contextlib.suppress(OSError):              # copied or restored without its permissions; see vault.py
            if os.name == "posix" and path.stat().st_mode & 0o077:
                path.chmod(0o600)
        config = cls(path, _with_defaults(loaded))
        missing = [key for key in ("import_key", "secret_key") if len(config.data[key]) < 24]
        for key in missing:
            config.data[key] = secrets.token_urlsafe(32)
        if missing:
            config.save()
        return config

    def save(self) -> None:
        """Write the file so that only this user can read it."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            text = yaml.safe_dump(self.data, sort_keys=False, allow_unicode=True, default_flow_style=False)
            write_text_atomic(self.path, text, mode=0o600)
        except OSError as exc:
            raise ActionError(f"The settings could not be saved in {self.path.parent}: {exc.strerror or exc}") from exc


def default_data_dir() -> Path:
    """What setup proposes. Not under Documents, which is often inside OneDrive or iCloud: a bad mix with git."""
    return Path.home() / "Paperdesk"


def resolve_data_dir(flag: str | None, cfg: UserConfig) -> Path | None:
    """The data folder: `--data`, then $PAPERDESK_HOME, then config.yaml. None means that setup has to ask."""
    chosen = flag or os.environ.get("PAPERDESK_HOME") or cfg.data.get("data_dir")
    return Path(chosen).expanduser().absolute() if chosen else None
