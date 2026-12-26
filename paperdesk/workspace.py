"""The data folder: where everything is, its settings, the lock, change listeners and safe file writes.

    ws = Workspace.create(Path("~/Paperdesk").expanduser())     # makes the folders, keeps what is there
    ws = Workspace(path)                                        # touches nothing on disk

One Workspace object is passed around (always the first argument, called `ws`); there are no path constants.

    paperdesk.yaml  settings.yaml  extras.yaml  calibration.yaml
    papers/<slug>.yaml   reviews/<slug>/<sub>/   versions/<slug>/   conflicts/
    .local/    this computer only, never synced: paths.yaml, cache/, imports/, trash/, before-split/, overleaf/, lock,
               paperdesk.log

Rules for code that writes:
  * change records with `store.edit(ws, slug)`; it takes the lock, validates, saves and tells the listeners;
  * write files under reviews/ and versions/ with `store.write_data_file`; it follows no link out of the folder;
  * for anything else take `with ws.lock():`, write with `write_text_atomic` or `write_bytes_atomic`, and call
    `ws.changed("what happened")`. Inside a lock the message is held back until the lock is released;
  * never hold the lock during a network call.
"""
from __future__ import annotations

import contextlib
import copy
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar

import filelock
import yaml

from . import config
from .errors import ActionError
from .timezones import is_zone, system_zone

log = logging.getLogger(__name__)
T = TypeVar("T")

SCHEMA = 1                      # of the data folder; written to paperdesk.yaml
LOCK_TIMEOUT = 10.0             # seconds to wait for another tab, the command line or a sync that is writing
# A leading slash means "only at the top": without it a paper with the id `cache` would never be synced.
GITIGNORE = ["/.local/", "/cache/", ".*.tmp", "*.lock", ".DS_Store", "Thumbs.db"]
GITATTRIBUTES = ["* text=auto eol=lf", "*.pdf binary", "*.zip binary", "papers/*.yaml text eol=lf -merge"]

YamlLoader: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)     # the C loader is about six times faster


# ---------------------------------------------------------------- writing files
def write_bytes_atomic(path: Path, data: bytes, mode: int | None = None) -> None:
    """Replace `path` in one step, so that a crash or a full disk never leaves half a file.

    `mode` sets the permissions (0o600 for secrets); without it the user's default applies. On Windows a virus scanner or
    an editor can hold the old file for a moment, hence the short retry.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(tmp, flags, 0o666 if mode is None else mode), "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def write_text_atomic(path: Path, text: str, mode: int | None = None) -> None:
    """Like `write_bytes_atomic`, for text: UTF-8 with \\n line ends on every system, so synced files stay identical."""
    write_bytes_atomic(path, text.encode("utf-8"), mode)


def read_yaml(path: Path) -> Any:
    """The parsed file. Raises yaml.YAMLError, UnicodeDecodeError or OSError."""
    return yaml.load(path.read_text(encoding="utf-8"), Loader=YamlLoader)


def yaml_problem(exc: Exception) -> str:
    """Why a file could not be read, in one line and without quoting its content."""
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        return f"line {mark.line + 1} is not valid YAML"
    if isinstance(exc, UnicodeDecodeError):
        return "it is not a text file in UTF-8"
    if isinstance(exc, OSError):
        return exc.strerror or "it cannot be opened"
    return "it is not valid YAML"


# ---------------------------------------------------------------- the folder
class Workspace:
    """One data folder. Cheap to make; nothing is created or read until it is needed."""

    def __init__(self, root: Path):
        self.root = Path(root).expanduser().absolute()
        self.papers_dir = self.root / "papers"
        self.reviews_dir = self.root / "reviews"
        self.versions_dir = self.root / "versions"
        self.conflicts_dir = self.root / "conflicts"
        self.local = self.root / ".local"
        self.cache_dir = self.local / "cache"
        self.imports_dir = self.local / "imports"
        self.settings_file = self.root / "settings.yaml"
        self.paths_file = self.local / "paths.yaml"
        self.listeners: list[Callable[[str], None]] = []
        self._mutex = threading.RLock()
        self._file_lock = filelock.FileLock(str(self.local / "lock"), thread_local=False)
        self._depth = 0                         # how often the current holder has taken the lock
        self._owner: int | None = None          # the thread that holds it
        self._pending: list[str] = []           # messages waiting for the lock to be released
        self._cache: dict[tuple[Path, str], tuple[tuple, Any, Exception | None]] = {}

    def __repr__(self) -> str:
        return f"Workspace({str(self.root)!r})"

    # ------------------------------------------------------------ create and check
    @classmethod
    def create(cls, root: Path) -> Workspace:
        """Make the folder ready for use and return it. Existing files are kept; only missing lines are added to
        .gitignore, because .local/ must never be synced. Records of an older version give up the paths of this computer
        (store.split_all)."""
        from . import store  # it needs this module

        ws = cls(root)
        try:
            for folder in (ws.papers_dir, ws.reviews_dir, ws.versions_dir, ws.cache_dir, ws.imports_dir):
                folder.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                ws.local.chmod(0o700)
            marker = ws.root / "paperdesk.yaml"
            if not marker.exists():
                write_text_atomic(marker, f"schema: {SCHEMA}\n")
            _add_lines(ws.root / ".gitignore", GITIGNORE)
            _add_lines(ws.root / ".gitattributes", GITATTRIBUTES)
        except OSError as exc:
            raise ActionError(f"The folder {ws.root} cannot be used: {exc.strerror or exc}. Choose another one.") from exc
        try:
            store.split_all(ws)
        except ActionError as exc:              # e.g. another Paperdesk is writing; the next start tries again
            log.warning("Old records were not converted: %s", exc)
        return ws

    def is_valid(self) -> bool:
        """True for a Paperdesk folder, including one from before paperdesk.yaml existed."""
        return (self.root / "paperdesk.yaml").is_file() or self.papers_dir.is_dir()

    def problem(self) -> str | None:
        """Why this folder cannot be used (any more), or None. Setup and the command line ask before they open it, the web
        app before every page: a drive can be unplugged while it runs."""
        if not self.root.is_dir():
            if self.root.exists():
                return f"{self.root} is a file, not a folder."
            return f"The folder {self.root} does not exist. If it is on an external or network drive, connect it first."
        if not self.is_valid():
            return f"{self.root} is not a Paperdesk folder."
        try:
            schema = (self.cached(self.root / "paperdesk.yaml", read_yaml) or {}).get("schema", SCHEMA)
        except FileNotFoundError:
            return None
        except Exception as exc:  # noqa: BLE001
            return f"paperdesk.yaml in {self.root} cannot be read: {yaml_problem(exc)}."
        if isinstance(schema, int) and schema > SCHEMA:
            return f"{self.root} was made by a newer version of Paperdesk. Update Paperdesk on this computer."
        return None

    # ------------------------------------------------------------ lock and listeners
    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """Only one writer at a time: other threads wait, and so do other Paperdesk processes on this computer.

        The same thread may take it again. Raises ActionError when it is still taken after 10 seconds, or when the data
        folder is gone: making it again would look as if every paper was lost.
        """
        busy = "Another Paperdesk window or command is writing to the data folder. Try again in a moment."
        if not self._mutex.acquire(timeout=LOCK_TIMEOUT):
            raise ActionError(busy)
        messages: list[str] = []
        try:
            if self._depth == 0:
                if not self.root.is_dir():
                    raise ActionError(self.problem() or busy)
                try:
                    self.local.mkdir(exist_ok=True)
                    self._file_lock.acquire(timeout=LOCK_TIMEOUT)
                except filelock.Timeout as exc:
                    raise ActionError(busy) from exc
                except OSError as exc:
                    raise ActionError(f"The data folder {self.root} cannot be written: {exc.strerror or exc}.") from exc
                self._owner = threading.get_ident()
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0:
                    self._owner = None
                    self._file_lock.release()
                    messages, self._pending = self._pending, []
        finally:
            self._mutex.release()
            for message in messages:
                self._tell(message)

    def changed(self, message: str) -> None:
        """Tell the listeners that something is now on disk, e.g. "Lantern: Rebuttal sent". They run outside the lock: a
        message sent while this thread holds it waits until it is released. A listener that fails is logged and skipped."""
        if self._owner == threading.get_ident():
            self._pending.append(message)
        else:
            self._tell(message)

    def _tell(self, message: str) -> None:
        for listener in list(self.listeners):
            try:
                listener(message)
            except Exception:  # noqa: BLE001  (a sync problem must never undo or hide the user's change)
                log.exception("A change listener failed")

    # ------------------------------------------------------------ cached reading
    def cached(self, path: Path, parse: Callable[[Path], T]) -> T:
        """`parse(path)`, remembered until the file changes. A failed parse is remembered too; a missing or locked file is not.

        The value is shared between requests and threads: treat it as read-only and copy what you want to change.
        """
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        key = (path, f"{parse.__module__}.{parse.__qualname__}")
        known = self._cache.get(key)
        if known is None or known[0] != stamp:
            try:
                known = (stamp, parse(path), None)
            except OSError:
                raise                           # may work next time, so not remembered
            except Exception as exc:  # noqa: BLE001  (handed to the caller below)
                known = (stamp, None, exc)
            self._cache[key] = known
        if known[2] is not None:
            raise known[2].with_traceback(None)         # shared, so it must not collect tracebacks
        return known[1]

    def forget(self, path: Path) -> None:
        """Drop what `cached` remembers about a file. Call it after writing one that is read through the cache."""
        for key in [key for key in list(self._cache) if key[0] == path]:
            self._cache.pop(key, None)

    def optional_yaml(self, path: Path) -> tuple[dict, str | None]:
        """(content, problem) of a YAML file that may be missing or broken. The content is a shared dict: read-only."""
        try:
            data = self.cached(path, read_yaml)
        except FileNotFoundError:
            return {}, None
        except Exception as exc:  # noqa: BLE001
            return {}, yaml_problem(exc)
        if data is None:
            return {}, None
        if not isinstance(data, dict):
            return {}, "it should hold named settings, not a list or a single value"
        return data, None

    # ------------------------------------------------------------ settings
    def settings(self) -> dict:
        """The settings with every default filled in. Always usable: a broken value or file gives the default instead
        (`store.broken` reports it). Returns a new dict.

            timezone         name of a zone, by default this computer's
            fields           chosen presets, keys of config.PRESETS
            watch            {venue key: {"areas": [...], "form": str, "arr": bool}}: the presets with the user's changes
            show_estimates   bool

        A file from before `fields` existed holds the whole watch list, and is read that way.
        """
        data, _ = self.optional_yaml(self.settings_file)
        out = {**copy.deepcopy(data), **{k: v for k, v in config.default_settings().items() if k not in data}}
        if not is_zone(out["timezone"]):
            out["timezone"] = system_zone()
        out["fields"] = _known_fields(out["fields"])
        out["show_estimates"] = out["show_estimates"] is not False
        out["watch"] = _apply_watch(config.watch_for(out["fields"]), out["watch"])
        return out

    def save_settings(self, settings: dict) -> None:
        """Write the settings. Take `ws.settings()`, change it and pass it back, or pass only the keys that change: the others
        stay as they are in the file.

        Only what differs from the defaults and presets is written, so that a preset can improve in a later version. To
        change the field, change `fields` and leave `watch` alone: venues the user added or removed stay that way. A file
        that cannot be read is never replaced: it may hold settings that are worth repairing, e.g. after a merge.
        """
        with self.lock():
            stored, problem = self.optional_yaml(self.settings_file)
            if problem:
                raise ActionError(f"The settings were not saved, because settings.yaml cannot be read: {problem}. "
                                  f"Repair it in a text editor first. It is in {self.root}.")
            out = {**config.default_settings(), **stored, **settings}
            zone_name = settings.get("timezone")
            if zone_name and not is_zone(zone_name):
                raise ActionError(f"'{zone_name}' is not a time zone this computer knows. Use a name like Europe/Paris.")
            if "timezone" not in stored and (not zone_name or zone_name == system_zone()):
                del out["timezone"]             # follows the computer
            elif "timezone" in settings and not zone_name:
                del out["timezone"]
            if "show_estimates" in settings:
                out["show_estimates"] = settings["show_estimates"] is not False
            if "fields" in settings or "watch" in settings:
                self._set_watch(out, stored, settings)
            try:
                write_text_atomic(self.settings_file, yaml.safe_dump(out, sort_keys=False, allow_unicode=True))
            except OSError as exc:
                raise ActionError(f"The settings could not be saved in {self.root}: {exc.strerror or exc}.") from exc
            finally:
                self.forget(self.settings_file)
            self.changed("Settings saved")

    def _set_watch(self, out: dict, stored: dict, settings: dict) -> None:
        """Put the chosen fields and the user's changes to their watch list into `out`."""
        old = _known_fields(stored.get("fields"))
        fields = _known_fields(settings["fields"]) if "fields" in settings else old
        if "fields" in settings and isinstance(stored.get("fields"), list):     # what a newer version knows is not lost
            out["fields"] = fields + [f for f in stored["fields"] if isinstance(f, str) and f not in config.PRESETS]
        elif "fields" in settings:
            out["fields"] = fields
        before, after = config.watch_for(old), config.watch_for(fields)
        watch = _clean_watch(settings["watch"]) if "watch" in settings else self.settings()["watch"]
        # What the file already holds as the user's own choice stays, also while a preset says the same: that preset may go.
        own, removed = _clean_watch(stored.get("watch")), _removed(stored.get("watch"))
        out["watch"] = {
            **{k: v for k, v in watch.items() if v == own.get(k) or (v != before.get(k) and v != after.get(k))},
            **{k: False for k in [*before, *removed] if k not in watch and (k in after or k in removed)}}


def _known_fields(value: Any) -> list[str]:
    return [f for f in value if isinstance(f, str) and f in config.PRESETS] if isinstance(value, list) else []


def _clean_watch(value: Any) -> dict[str, dict]:
    """A watch list as {key: {"areas", "form", ...}}, whatever a hand-edited file holds. Removed venues are left out."""
    if isinstance(value, list):
        value = {key: {} for key in value if isinstance(key, (str, int))}
    out: dict[str, dict] = {}
    for key, info in (value if isinstance(value, dict) else {}).items():
        if info is False:
            continue
        info = dict(info) if isinstance(info, dict) else {}
        areas = info.get("areas")
        areas = [areas] if isinstance(areas, str) else areas if isinstance(areas, list) else []
        info["areas"] = [str(a) for a in areas]
        info["form"] = info["form"] if _known(info.get("form"), config.FORMS) else "generic"
        if "arr" in info and not info["arr"]:
            del info["arr"]
        out[str(key)] = info
    return out


def _known(value: Any, names: dict) -> bool:
    """`value in names`, also for a value from a hand-edited file that cannot be looked up, such as a list."""
    return isinstance(value, str) and value in names


def _removed(watch: Any) -> list[str]:
    """The venues of the presets that the user does not want to watch."""
    return [str(k) for k, v in watch.items() if v is False] if isinstance(watch, dict) else []


def _apply_watch(base: dict[str, dict], changes: Any) -> dict[str, dict]:
    removed = _removed(changes)
    return {k: v for k, v in {**base, **_clean_watch(changes)}.items() if k not in removed}


def check_settings(data: dict) -> list[str]:
    """What `Workspace.settings` cannot use in settings.yaml, in words for the user."""
    out = []
    if data.get("timezone") and not is_zone(data["timezone"]):
        out.append(f"'{data['timezone']}' is not a time zone. Use a name like Asia/Tokyo")
    if not isinstance(data.get("show_estimates", True), bool):
        out.append("show_estimates should be true or false")
    fields = data.get("fields") or []
    if not isinstance(fields, list):
        out.append("fields should be a list, such as [nlp, ml]")
        fields = []
    out.extend(f"fields: '{f}' is not a field this version of Paperdesk knows" for f in fields if not _known(f, config.PRESETS))
    watch = data.get("watch") or {}
    if not isinstance(watch, (dict, list)) or (isinstance(watch, list) and any(not isinstance(k, (str, int)) for k in watch)):
        out.append("watch should be a group of venues")
    for key, info in watch.items() if isinstance(watch, dict) else ():
        if info is None or info is False:
            continue
        if not isinstance(info, dict):
            out.append(f"watch: {key} should be a group with areas and form, or false")
            continue
        if info.get("form") is not None and not _known(info["form"], config.FORMS):
            out.append(f"watch: '{info['form']}' for {key} is not a review form this version of Paperdesk knows")
        areas = info.get("areas") or []
        if not isinstance(areas, (str, list)) or any(not isinstance(a, str) for a in areas):
            out.append(f"watch: the areas of {key} should be a list, such as [nlp, ml]")
    return out


def _add_lines(path: Path, lines: list[str]) -> None:
    """Make sure `path` has every line; keep whatever else the user has in it."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    have = {line.strip() for line in text.splitlines()}
    missing = [line for line in lines if line not in have]
    if missing:
        write_text_atomic(path, text + ("\n" if text and not text.endswith("\n") else "") + "\n".join(missing) + "\n")
