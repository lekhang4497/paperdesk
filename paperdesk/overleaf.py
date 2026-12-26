"""Overleaf: when a project was last edited, a copy of the submitted source, and what changed since.

    status(cfg)                             {"token": bool, "where": "keyring" | "file" | "environment" | ""}
    project_id(url)                         the 24 characters that name a project, or None
    check(ws, cfg, paper)                   {"edited", "author", "commit"} of the last edit
    freeze_source(ws, cfg, slug, sub_id)    keeps the source as versions/<slug>/<sub>-source.zip
    changes_since(ws, cfg, paper, sub)      a short text: which files changed since that copy

This uses Overleaf's Git access, which needs a token from the user's account settings (vault name "overleaf") and a paid plan
of the project's owner. It only reads: nothing is ever pushed, because a push can lose tracked changes and comments. Overleaf
limits how often it may be asked, so this runs on a click or when a submission is recorded, one request at a time, and pauses
for an hour when Overleaf says so. Git access gives the source, not the compiled PDF.

Every function that uses the network can take up to three minutes, because Overleaf first brings its Git copy up to date.
Never call one while holding ws.lock(). Problems are ActionErrors.

The downloaded copies are in .local/overleaf/, one bare repository for each project; they can be deleted at any time.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import logging
import re
import secrets
import threading
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import gitcmd, store, vault
from .errors import ActionError
from .gitcmd import Git, GitError
from .userconfig import UserConfig
from .workspace import Workspace

log = logging.getLogger(__name__)

HOST = "https://git.overleaf.com"
TOKEN_PAGE = "https://www.overleaf.com/user/settings"
HELP_PAGE = ("https://docs.overleaf.com/integrations-and-add-ons/git-integration-and-github-synchronization/git-integration/"
             "git-integration-authentication-tokens")
TIMEOUT = 180.0                     # seconds; Overleaf's own limit for updating its copy
PAUSE = 3600.0                      # after "too many requests"
LATEST = "refs/paperdesk/latest"
MAX_ZIP = store.MAX_PDF             # GitHub refuses bigger files, and the data folder may be synced there
MAX_UNPACKED = 500_000_000
MAX_LINES = 40                      # files listed by changes_since
PROJECT = re.compile(r"[0-9a-f]{24}")
_one_at_a_time = threading.Lock()
_paused_until = 0.0


def status(cfg: UserConfig) -> dict[str, Any]:
    """Whether there is a token, and where. Asks nobody."""
    place = vault.where("overleaf")
    return {"token": place is not None, "where": place or ""}


def project_id(url: str) -> str | None:
    """From the address of an open project (overleaf.com/project/...) or of its Git copy. None for anything else, also for
    a sharing link: Overleaf's Git access does not take those."""
    try:
        parts = urlsplit(str(url or "").strip())
        host, steps = (parts.hostname or "").lower(), [step for step in parts.path.split("/") if step]
    except ValueError:
        return None
    if host in ("overleaf.com", "www.overleaf.com") and steps[:1] == ["project"]:
        steps = steps[1:]
    elif host != "git.overleaf.com":
        return None
    found = steps[0].removesuffix(".git") if steps else ""
    return found if PROJECT.fullmatch(found) else None


# ---------------------------------------------------------------- what the pages use
def check(ws: Workspace, cfg: UserConfig, paper: dict) -> dict[str, str]:
    """The last edit of the paper's project: {"edited": ISO time, "author", "commit"}. The time is Overleaf's own."""
    return _last_edit(_fetch(ws, _project_of(paper)))


def freeze_source(ws: Workspace, cfg: UserConfig, slug: str, sub_id: str) -> dict[str, Any]:
    """Keep the project's source as it is right now with a submission.

    The path goes into sub["version"]["source_copy"]; an earlier copy that differs stays in the folder. Returns {"file",
    "edited", "author", "commit", "late"}; `late` is True when the project was edited after the day of the submission, so
    that the page can say that this may not be the version that was submitted.
    """
    paper = _load(ws, slug)
    sub = _submission(paper, sub_id)
    git = _fetch(ws, _project_of(paper, sub))
    edit = _last_edit(git)
    data = _zip(ws, git, edit["commit"])
    with store.edit(ws, slug, "Overleaf source kept") as paper:
        sub = _submission(paper, sub_id)                    # as it is now; the download took a while
        path = _free_path(ws, slug, sub_id, data)
        if not sub.get("version"):
            sub["version"] = {"kept": store.today(), "overleaf": paper["paper"]["overleaf"]}
        version = sub["version"]
        version["source_copy"] = store.write_data_file(ws, path, data)
        version["source_edited"], version["source_commit"] = edit["edited"], edit["commit"]
    return {"file": version["source_copy"], **edit, "late": bool(sub.get("submitted")) and edit["edited"][:10] > sub["submitted"]}


def changes_since(ws: Workspace, cfg: UserConfig, paper: dict, sub: dict) -> str:
    """Which files differ between the copy kept with a submission and the project as it is now, one line for each."""
    kept = (sub.get("version") or {}).get("source_copy")
    if not kept:
        raise ActionError("There is no copy of the source for this submission. Keep one first, then changes can be shown.")
    data = store.open_data_file(ws, kept, {".zip"}).read_bytes()
    git = _fetch(ws, _project_of(paper, sub))
    edit = _last_edit(git)
    before = _import_zip(git, data)
    counts, states = (git.run("diff", what, "--no-renames", "-z", before, edit["commit"]).names
                      for what in ("--numstat", "--name-status"))
    state = dict(zip(states[1::2], states[::2], strict=True))
    lines = []
    for entry in counts:
        added, removed, name = entry.split("\t", 2)
        if state.get(name) in ("A", "D"):
            lines.append(f"{name}: {'new' if state[name] == 'A' else 'removed'}")
        elif added == "-":
            lines.append(f"{name}: changed")
        elif (added, removed) != ("0", "0"):
            lines.append(f"{name}: {added} lines added, {removed} removed")
    if not lines:
        return "Nothing changed since the source was kept."
    total = f"{len(lines)} file{'' if len(lines) == 1 else 's'} changed since the source was kept. "
    more = [f"and {len(lines) - MAX_LINES} more"] if len(lines) > MAX_LINES else []
    return "\n".join([f"{total}Last edit: {store.nice(edit['edited'][:10])} by {edit['author']}", *lines[:MAX_LINES], *more])


# ---------------------------------------------------------------- the paper
def _load(ws: Workspace, slug: str) -> dict:
    try:
        return store.load(ws, slug)
    except KeyError:
        raise ActionError("This paper is not there any more") from None


def _submission(paper: dict, sub_id: str) -> dict:
    sub = store.find_submission(paper, sub_id)
    if sub is None:
        raise ActionError("This submission is not there any more")
    return sub


def _project_of(paper: dict, sub: dict | None = None) -> str:
    """The project of a submission: a kept version remembers its own link, because the paper may have moved on."""
    url = ((sub or {}).get("version") or {}).get("overleaf") or paper["paper"].get("overleaf") or ""
    found = project_id(url)
    if found:
        return found
    if not url:
        raise ActionError("This paper has no Overleaf link yet. Add it under Details.")
    raise ActionError("This link does not name an Overleaf project. Open the project in Overleaf and copy the address from the "
                      "browser; it has /project/ in it. A sharing link does not work here.")


# ---------------------------------------------------------------- git
def _fetch(ws: Workspace, project: str) -> Git:
    """Bring this computer's copy of a project up to date and return it; the newest version is at LATEST."""
    global _paused_until
    token = vault.get("overleaf")
    if not token:
        raise ActionError("Paperdesk has no Overleaf token yet. Create one in your Overleaf account settings, under Git "
                          "integration, and enter it in Settings.")
    if time.time() < _paused_until:
        until = dt.datetime.fromtimestamp(_paused_until)
        raise ActionError(f"Overleaf got too many requests and asked to wait. Try again after {until:%H:%M}.")
    if gitcmd.git_path() is None:
        raise ActionError("Git is not installed, and Overleaf's source is read with it. Get it at git-scm.com.")
    if not _one_at_a_time.acquire(timeout=5):
        raise ActionError("Another request to Overleaf is running. Try again in a moment.")
    try:
        git = Git(ws.local / "overleaf" / f"{project}.git", bare=True)
        if not (git.dir / "HEAD").is_file():
            git.dir.mkdir(parents=True, exist_ok=True)
            git.run("init", "-q", "--template=")
        login = gitcmd.token_login(HOST, "git", token)
        _download(git, f"{HOST}/{project}", login)
        return git
    except GitError as exc:
        log.warning("Overleaf: %s (%s)", exc.kind, exc.detail)
        if _wants_a_pause(exc):
            _paused_until = time.time() + PAUSE
        raise ActionError(_explain(exc)) from exc
    except OSError as exc:
        raise ActionError(f"The copy of the project could not be saved in {ws.local}: {exc.strerror or exc}.") from exc
    finally:
        _one_at_a_time.release()


def _download(git: Git, url: str, login: gitcmd.Login) -> None:
    """Fetch the newest version only. Projects have one branch, called main or, in older ones, master; HEAD is it."""
    def fetch(what: str, *extra: str) -> None:
        git.run("fetch", "--no-tags", *extra, url, f"+{what}:{LATEST}", login=login, timeout=TIMEOUT,
                options=[f"http.lowSpeedTime={TIMEOUT:.0f}"])
    try:
        fetch("HEAD", "--depth=1")
    except GitError as exc:
        if "remote ref HEAD" in exc.detail:                 # HEAD names a branch that does not exist
            heads = git.text("ls-remote", "--heads", url, login=login, timeout=TIMEOUT).splitlines()
            names = [line.partition("\t")[2] for line in heads]
            if not names:
                raise GitError("empty", "no branches") from exc
            fetch(next((n for n in ("refs/heads/main", "refs/heads/master") if n in names), names[0]), "--depth=1")
        elif exc.kind == "unknown":                         # a server that cannot give a part of the history
            fetch("HEAD")
        else:
            raise


def _wants_a_pause(exc: GitError) -> bool:
    """Too many requests, and no other trouble. The address in the message holds the project's id, which can have a 429 in it."""
    return exc.kind == "busy" and re.search("returned error: 429|rate limit", exc.detail, re.I) is not None


def _explain(exc: GitError) -> str:
    """What went wrong, for the user. Overleaf's own words are in `detail`."""
    said = exc.detail.lower()
    if "expired" in said:
        return "Your Overleaf token has expired; they last one year. Create a new one in your Overleaf account settings and " \
               "enter it in Settings."
    if _wants_a_pause(exc):
        return "Overleaf got too many requests and asked to wait. Try again in an hour."
    if exc.kind == "auth":
        return "Overleaf does not accept the token, or the project does not belong to your account. Create a new token in your " \
               "Overleaf account settings and enter it in Settings."
    if exc.kind in ("missing", "read-only") or "no git access" in said:
        return "Overleaf gives no Git access to this project. Its owner needs a paid Overleaf plan, and you must be a member " \
               "of the project. Without that, download the source in Overleaf yourself."
    if exc.kind == "empty":
        return "Overleaf sent nothing for this project. It may be empty, or this network wants you to sign in first."
    if exc.kind == "offline":
        return "Overleaf could not be reached. Check your internet connection and try again."
    if exc.kind == "busy":
        return "Overleaf did not answer properly. Try again later."
    return f"The project could not be read from Overleaf. Git said: {exc.reason[:200]}"


def _last_edit(git: Git) -> dict[str, str]:
    """Overleaf puts the time of the edit into the author date; the commit date is when its Git copy was updated."""
    commit, edited, author = git.text("log", "-1", "--format=%H%n%aI%n%an", LATEST).split("\n", 2)
    return {"edited": edited, "author": author, "commit": commit}


# ---------------------------------------------------------------- the kept copy
def _zip(ws: Workspace, git: Git, commit: str) -> bytes:
    target = ws.local / "overleaf" / f"{secrets.token_hex(6)}.zip"
    try:
        git.run("archive", "--format=zip", "-o", str(target), commit, timeout=120)
        size = target.stat().st_size
        if size > MAX_ZIP:
            raise ActionError(f"The source is {size // 1_000_000} MB, and Paperdesk keeps at most {MAX_ZIP // 1_000_000} MB. "
                              "Download it in Overleaf and keep it elsewhere.")
        return target.read_bytes()
    except GitError as exc:
        raise ActionError(f"The source could not be packed: {exc.reason[:200]}") from exc
    finally:
        target.unlink(missing_ok=True)


def _free_path(ws: Workspace, slug: str, sub_id: str, data: bytes) -> Path:
    """versions/<slug>/<sub>-source.zip, or the next free name: a kept copy is never overwritten by a different one."""
    path, number = ws.versions_dir / slug / f"{sub_id}-source.zip", 2
    while path.is_symlink() or (path.exists() and path.read_bytes() != data):
        path, number = path.with_name(f"{sub_id}-source-{number}.zip"), number + 1
    return path


def _import_zip(git: Git, data: bytes) -> str:
    """Put the files of a kept copy into the repository, to compare them there; returns the name of the version. The copy is
    the reference and not a commit remembered here, so this also works on the user's other computers."""
    ref = f"refs/paperdesk/kept-{hashlib.sha256(data).hexdigest()[:16]}"
    if git.run("rev-parse", "-q", "--verify", ref, check=False).code == 0:
        return ref
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            files = [entry for entry in archive.infolist() if not entry.is_dir()]
            if sum(entry.file_size for entry in files) > MAX_UNPACKED:
                raise ValueError("a small archive that unpacks to a huge one")
            stream = [f"commit {ref}\ncommitter Paperdesk <paperdesk@localhost> 0 +0000\ndata 0\n".encode()]
            for entry in files:
                content = archive.read(entry)
                stream += [f"M 100644 inline {_quoted(entry.filename)}\ndata {len(content)}\n".encode(), content, b"\n"]
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError, ValueError) as exc:
        raise ActionError("The kept copy of the source is damaged. Keep a new one.") from exc
    try:
        git.run("fast-import", "--quiet", "--done", data=b"".join([*stream, b"done\n"]), timeout=120)
    except GitError as exc:
        raise ActionError("The kept copy of the source could not be compared") from exc
    return ref


def _quoted(name: str) -> str:
    """A file name in the notation of fast-import."""
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
