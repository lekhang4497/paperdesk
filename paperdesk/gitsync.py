"""Sync: the data folder as a git repository with a copy elsewhere, usually a private repository on GitHub.

    sync = Sync(ws, cfg)                    # cheap; does nothing while sync is off
    ws.listeners.append(sync.on_change)     # done by web/common.use_workspace; every change is committed
    sync.start() ... sync.stop()            # the background thread: fetches at start and every 10 minutes, pushes 20 s
                                            # after the last change and once more when it stops
    sync.now()                              # one full round, for the button and the command line; returns state()
    sync.state()                            # for every page: reads memory and one folder, never runs git

    sync.setup_github("paperdesk-data", create=True, login="gh")        # or login="token", with the token in the vault
    sync.setup_remote("git@example.org:me/papers.git")                  # any other server or folder, with the user's login
    sync.turn_off()
    sync.conflicts(); sync.resolve(conflict_id, "mine" or "theirs")

One round is: commit what changed here, check that the repository is still private, fetch, merge, push. The network is only
used outside the data folder's lock. A merge is worked out completely before any file changes: its files are written as git
objects, checked, committed, and only then does git update the folder. A crash at any point leaves either the old state or
the new one, and both histories. Files that git could not finish, on a full disk for example, are put back before the next
commit: see `_repair`.

Merging. If only one computer changed a file, its version is taken. If both changed a paper:
  * name, title, notes, areas, links and deadlines are merged one by one. When the same one was changed twice the newer
    value stays and the log gets a line with the other one, so nothing is lost silently;
  * the log keeps the entries of both;
  * the life cycle (status, round and submissions) is one unit, because half of one and half of the other makes no sense.
    If both changed it, this computer's stays in use and the other goes to conflicts/ until the user picks one;
  * a paper that was removed on one computer and changed on the other stays;
  * two different papers that got the same id on two computers both stay, the one of this computer under a new id.
Other files that both changed: settings are merged by name, text that only grew is taken, for the rest the other version goes
to conflicts/ too.

conflicts/<id>/ holds info.json (kind, path, found, changed) and the other version of the file. It is synced, so the user
can decide on any computer.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import math
import os
import re
import secrets
import shutil
import stat
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any

import filelock
import yaml

from . import gitcmd, github, store, vault
from .errors import ActionError
from .gitcmd import Git, GitError
from .gitmerge import LIFE_CYCLE, MERGE_INDEX, TreeMerge, differences, now_iso, read_record, read_settings, slug_of, to_json
from .timezones import ago
from .userconfig import UserConfig
from .workspace import Workspace, write_text_atomic

log = logging.getLogger(__name__)

# What is synced. Anything else that lies in the data folder stays on this computer, unless the user added it with git.
SYNCED = ("papers", "reviews", "versions", "conflicts", "paperdesk.yaml", "settings.yaml", "extras.yaml", "calibration.yaml",
          ".gitignore", ".gitattributes")
MAX_FILE = 50_000_000               # bytes; GitHub warns above it and refuses 100 MB, which would block every later push
BRANCH = "main"                     # for an empty repository; otherwise the one it has
REMOTE = "refs/remotes/origin/"
UNMERGED = ("DD", "AU", "UD", "UA", "DU", "AA", "UU")       # codes of `git status` for a file in the middle of a merge
THREAD = "paperdesk-sync"

COMMIT_DELAY, COMMIT_LATEST = 2.0, 10.0     # seconds after the last change / after the first one: quick edits go together
PUSH_DELAY, PUSH_LATEST = 20.0, 120.0
INTERVAL = 600.0                    # between two rounds when nothing changes here
RETRY = (60.0, 300.0, 900.0)        # after the first, second and later rounds without a connection
DAILY, HOURLY = 86_400.0, 3_600.0
STOP_LIMIT = 10.0                   # for the last push when the app ends
FIRST_TIMEOUT = 900.0               # for all papers at once, over a slow line
MANY_OBJECTS = 5000                 # small files in .git; every change adds three
OLD_LOCK = 600.0                    # a lock file of git that is older than this was left by a crash


# ---------------------------------------------------------------- problems, in words for the user
class Problem(GitError):
    """A reason to stop that Paperdesk itself found. `status` is one of Sync.state, `message` is for the user."""

    def __init__(self, kind: str, status: str, message: str):
        super().__init__(kind, message)
        self.status = status
        self.message = message


# kind of a GitError: (status, message). {where} is the repository, {detail} what git said.
MESSAGES = {
    "offline": ("offline", ""),
    "busy": ("offline", "{where} did not answer properly. Trying again later."),
    "host-key": ("auth", "This computer does not know the server of {where} yet. Connect to it once with ssh in a terminal and "
                         "confirm its key, then sync again."),
    "missing": ("error", "{where} was not found, or your account has no access to it. If it was renamed or moved, connect it "
                         "again in Settings."),
    "read-only": ("error", "You may not write to {where}. Ask its owner for write access, or connect another repository in "
                           "Settings."),
    "rejected": ("pending", "Other computers are syncing at the same moment. Trying again soon."),
    "checked-out": ("error", "{where} is a folder that somebody works in, and git cannot push there. Make an empty "
                             "repository for this with: git init --bare FOLDER"),
    "email": ("error", "GitHub refused the changes, because they would show your private e-mail address. Allow it at "
                       "github.com/settings/emails, or connect again in Settings with your GitHub login or a token."),
    "large": ("error", "{where} refused a file because it is too large. Move large files out of the data folder."),
    "locked": ("pending", "Another git command is working in the data folder. Trying again soon."),
    "in-the-way": ("error", "A file from another computer cannot be written, because another file is in its place: {detail} "
                            "Move yours out of the data folder, then sync again."),
    "damaged": ("error", "The sync history in the data folder is damaged. Your papers are fine. Connect the repository again in "
                         "Settings to repair it."),
    "no-git": ("no-git", "Git is not installed, so your changes stay on this computer. Get it at git-scm.com."),
    "cancelled": ("pending", ""),
    "unknown": ("error", "Sync did not work. Git said: {detail}"),
}
SIGN_IN_AGAIN = {
    "gh": f"GitHub does not accept your login any more. Run this in a terminal, then sync again: {github.SIGN_IN_COMMAND}",
    "token": "GitHub does not accept the token any more. It may have expired: make a new one and enter it in Settings.",
    "git": "{where} did not accept your login. Run git fetch in the data folder in a terminal and sign in, then sync again.",
}


def clean_remote(text: str) -> str:
    """The address of a repository as it can be given to git, stored and shown. ActionError when it cannot be used.

    A password or token inside the address is refused: it would end up in .git/config, in config.yaml and on the screen.
    """
    url = str(text or "").strip()
    if not url:
        raise ActionError("Enter the address of the repository.")
    if url.startswith("-") or "::" in url or not url.isprintable():
        raise ActionError("This is not the address of a git repository.")
    web = re.match(r"(?:https?|ssh)://([^/@]*)@", url, re.I)
    if web and (":" in web.group(1) or len(web.group(1)) > 39 or re.match(r"gh[pousr]_|github_pat_|glpat-|olp_", web.group(1))):
        raise ActionError("Leave the password or token out of the address, because the address is stored and shown. Sign in once "
                          "with git in a terminal, for example with: git ls-remote ADDRESS. Git then remembers your login.")
    if re.match(r"(?:https?|ssh|file)://[^\s]+$", url, re.I) or re.fullmatch(r"[^@/:\s]+@[\w.-]+:[^\s]+", url):
        return url
    if store.is_machine_path(url):
        return str(store.local_path(url))
    raise ActionError("Write the address as https://server/name.git, as git@server:name.git, or as the full path of a folder.")


def _files_in_the_way(detail: str) -> str:
    """The names in git's "would be overwritten" message."""
    names = [line.strip() for line in detail.splitlines() if line.startswith(("\t", "        "))]
    return ", ".join(names[:3]) + "." if names else ""


# ---------------------------------------------------------------- the messages of the commits
def commit_message(changes: list[str]) -> str:
    """One change is the message itself; several get a summary such as "Lantern: 5 changes", with the list below it."""
    unique = list(dict.fromkeys(" ".join(change.split()) for change in changes if change.strip()))
    if not unique:
        return "Save changes"
    if len(unique) == 1:
        return unique[0]
    names = {change.partition(": ")[0] if ": " in change else "" for change in unique}
    name = names.pop() if len(names) == 1 else ""
    listed = [f"- {change}" for change in unique[:50]] + ([f"- and {len(unique) - 50} more"] if len(unique) > 50 else [])
    return "\n".join([f"{name}: {len(unique)} changes" if name else f"{len(unique)} changes", "", *listed])


# ---------------------------------------------------------------- the sync object
class Sync:
    """One data folder and its copy elsewhere. Every method may be called from any thread."""

    def __init__(self, ws: Workspace, cfg: UserConfig):
        self.ws = ws
        self.cfg = cfg
        self._work = threading.RLock()              # one git job at a time in this process
        self._info = threading.RLock()              # guards everything below; never held during a git command
        self._status, self._detail = "pending", ""
        self._ahead = 0                             # commits that the other side does not have
        self._last: str | None = None               # end of the last complete round
        self._synced = ("", "")                     # address and commit of that round, see _integrate
        self._private: bool | None = None           # None: cannot be told, e.g. for a folder or a server behind ssh
        self._checked_at = -math.inf
        self._author: list[str] | None = None       # what the user's git settings lack for a commit; None: not looked yet
        self._skipped: list[str] = []               # files that are too large
        self._unfinished = ws.local / "unfinished-merge.json"       # its commit and files, while git writes them
        self._messages: list[str] = []              # changes that are not committed yet
        self._syncing = False
        self._failures = 0
        self._wanted = False                        # between start() and stop()
        self._thread: threading.Thread | None = None
        self._ending, self._wake, self._cancel = threading.Event(), threading.Event(), threading.Event()
        self._commit_at = self._push_at = self._next_at = math.inf
        self._first_change = self._first_unsent = 0.0
        self._read_state()

    # ------------------------------------------------------------ what the pages show
    def state(self) -> dict[str, Any]:
        """Where things stand, for the line at the bottom of every page and for the settings.

            mode        off | github | git
            status      off | ok | pending | offline | auth | public | conflict | error | no-git
            message     one line in plain words, ready to show
            ahead       changes that only this computer has
            last        ISO time of the last complete round, or None
            remote      the address of the repository; `link` is its web page ("" if it has none), `name` a short form
            conflicts   how many wait for the user's choice
            private     True, False, or None when it cannot be told
            skipped     files that are not synced because they are larger than 50 MB
            syncing     a round is running right now
        """
        sync = self.cfg.data["sync"]
        with self._info:
            waiting = self._ahead + len(self._messages)
            out = {"mode": sync["mode"], "status": self._status, "message": self._detail, "ahead": waiting, "last": self._last,
                   "remote": sync["remote"], "link": github.web_address(sync["remote"]) or "", "name": self._name(),
                   "conflicts": len(self._conflict_folders()), "private": self._private, "skipped": list(self._skipped),
                   "syncing": self._syncing}
        if sync["mode"] == "off":
            return {**out, "status": "off", "message": "Saved on this computer", "ahead": 0, "last": None}
        if gitcmd.git_path() is None:
            return {**out, "status": "no-git", "message": MESSAGES["no-git"][1]}
        if out["status"] in ("ok", "pending", "offline") and out["conflicts"]:
            out["status"] = "conflict"
            out["message"] = "1 change from two computers waits for your choice" if out["conflicts"] == 1 \
                else f"{out['conflicts']} changes from two computers wait for your choice"
            return out
        if out["status"] == "ok" and waiting:
            out["status"] = "pending"
        out["message"] = out["message"] or self._line(out["status"], waiting, out["last"], sync["mode"])
        if out["skipped"]:
            more = f" and {len(out['skipped']) - 1} more" if len(out["skipped"]) > 1 else ""
            out["message"] += f", except {PurePosixPath(out['skipped'][0]).name}{more} (over 50 MB)"
        return out

    def _line(self, status: str, waiting: int, last: str | None, mode: str) -> str:
        changes = f"{waiting} change{'' if waiting == 1 else 's'} waiting"
        if self._syncing:
            return "Syncing…"
        if status == "offline":
            return f"Offline, {changes}" if waiting else "Offline"
        if status == "pending":
            return changes[0].upper() + changes[1:] if waiting else "Waiting to sync"
        return f"Synced{' with GitHub' if mode == 'github' else ''} {ago(last) or 'before'}"

    def _name(self) -> str:
        """The repository as people call it: owner/name for GitHub, else the address without its beginning."""
        remote = self.cfg.data["sync"]["remote"]
        if self.cfg.data["sync"]["mode"] == "github":
            return remote.removeprefix(f"{github.HOST}/").removesuffix(".git")
        return re.sub(r"^\w+://([^/@]*@)?", "", remote).removesuffix(".git") or "the repository"

    # ------------------------------------------------------------ background work
    def start(self) -> None:
        """Start the background thread, if sync is on. When it is set up later, the thread starts then."""
        with self._info:
            self._wanted = True
            if self.cfg.data["sync"]["mode"] == "off" or (self._thread and self._thread.is_alive()):
                return
            self._ending, self._wake, self._cancel = threading.Event(), threading.Event(), threading.Event()
            self._thread = threading.Thread(target=self._loop, args=(self._ending, self._wake), name=THREAD, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """End the thread. Changes that wait are sent first, for at most 10 seconds; what is left goes out next time."""
        with self._info:
            self._wanted = False
            thread, self._thread = self._thread, None
        if thread is None or thread is threading.current_thread():
            return
        self._ending.set()
        self._wake.set()
        thread.join(STOP_LIMIT)
        if thread.is_alive():
            self._cancel.set()
            thread.join(5)

    def now(self) -> dict[str, Any]:
        """One complete round in this thread, also after a problem that stopped the automatic ones. Returns `state()`."""
        if self.cfg.data["sync"]["mode"] != "off":
            with self._info:
                self._failures = 0
            self._run(self._round, wait=60.0)
        return self.state()

    def on_change(self, message: str) -> None:
        """Something changed in the data folder. With the background thread this only sets the clock: the change is committed
        2 seconds after the last one, so quick edits share a commit, and pushed after 20. Without it the change is
        committed here. Never raises: the change itself is safe on disk."""
        if self.cfg.data["sync"]["mode"] == "off":
            return
        now = time.monotonic()
        with self._info:
            if not self._messages:
                self._first_change = now
            self._messages.append(message)
            del self._messages[:-1000]
            running = self._thread is not None and self._thread.is_alive()
            if running:
                self._commit_at = min(now + COMMIT_DELAY, self._first_change + COMMIT_LATEST)
                self._schedule_push(now)
        if running:
            self._wake.set()
        else:
            self._run(self._commit_only)

    def _schedule_push(self, now: float) -> None:
        """Soon after a change, unless the last round failed: then its own schedule holds."""
        if self._status in ("ok", "pending"):
            if self._push_at == math.inf:
                self._first_unsent = now
            self._push_at = min(now + PUSH_DELAY, self._first_unsent + PUSH_LATEST)

    def _loop(self, ending: threading.Event, wake: threading.Event) -> None:
        """The background thread: a round at once, then whenever one of the three clocks says so."""
        self._run(self._round)
        while not ending.is_set():
            with self._info:
                due = min(self._commit_at, self._push_at, self._next_at) - time.monotonic()
            wake.wait(max(0.0, min(due, INTERVAL)))
            wake.clear()
            now = time.monotonic()
            with self._info:
                whole, part = min(self._push_at, self._next_at) <= now, self._commit_at <= now
            if ending.is_set():
                break
            if whole:
                self._run(self._round)
            elif part:
                self._run(self._commit_only)
        with self._info:
            unsent = self._ahead or self._messages
            possible = self._status in ("ok", "pending") and self.cfg.data["sync"]["mode"] != "off"
        if unsent and possible:
            self._run(self._round, wait=2.0)

    def _run(self, job: Callable[[float], None], wait: float = 5.0) -> None:
        """Run a job; keep what came of it for `state` and decide when to try again. Never raises."""
        whole = job == self._round
        with self._info:
            self._syncing = whole
            if whole:
                self._push_at = math.inf            # a change from now on sets it again
        try:
            job(wait)
        except GitError as exc:
            self._failed(exc, whole)
        except ActionError as exc:                  # the data folder is busy, or gone
            self._failed(Problem("folder", "pending" if self.ws.root.is_dir() else "error", str(exc)), whole)
        except OSError as exc:                      # the disk is full, for example
            log.exception("Sync failed")
            self._failed(Problem("disk", "error", f"Sync could not use the data folder: {exc.strerror or exc}."), whole)
        except Exception:  # noqa: BLE001  (the thread must live on)
            log.exception("Sync failed")
            self._failed(Problem("bug", "error", "Sync did not work. The log file has the details."), whole)
        else:
            if whole:
                with self._info:
                    self._status, self._detail, self._failures, self._last = "ok", "", 0, now_iso()
                    self._next_at = time.monotonic() + INTERVAL
                    if self._ahead or self._messages:           # a change came while the round was running
                        self._schedule_push(time.monotonic())
        finally:
            with self._info:
                self._syncing = False
            self._save_state()

    def _failed(self, exc: GitError, whole: bool) -> None:
        status, message = self._explain(exc)
        log.warning("Sync: %s (%s)", exc.kind, exc.detail)
        now = time.monotonic()
        with self._info:
            self._commit_at = now + 5 if self._messages and exc.kind == "locked" else math.inf
            if not whole and exc.kind == "locked":
                return                              # only the commit has to wait
            self._status, self._detail = status, message
            self._push_at = math.inf
            if status == "auth":
                self._next_at = math.inf            # asking again and again may lock the account
            elif status in ("offline", "pending"):
                self._next_at = now + RETRY[min(self._failures, len(RETRY) - 1)]
                self._failures += 1
            else:
                self._next_at = now + INTERVAL

    def _explain(self, exc: GitError) -> tuple[str, str]:
        """(status, message) of a failed git command."""
        if isinstance(exc, Problem):
            return exc.status, exc.message
        if exc.kind == "auth":
            status, text = "auth", SIGN_IN_AGAIN.get(self.cfg.data["sync"]["login"], SIGN_IN_AGAIN["git"])
        else:
            status, text = MESSAGES.get(exc.kind, MESSAGES["unknown"])
        detail = _files_in_the_way(exc.detail) if exc.kind == "in-the-way" else exc.reason[:200]
        return status, text.replace("{where}", self._name()).replace("{detail}", detail)

    # ------------------------------------------------------------ .local/sync.json: the state for the next start
    def _read_state(self) -> None:
        try:
            data = json.loads((self.ws.local / "sync.json").read_text(encoding="utf-8"))
            remote, commit = data["synced"]
            self._synced = (str(remote), str(commit))
            if data["remote"] != self.cfg.data["sync"]["remote"]:
                return
            self._status, self._detail = str(data["status"]), str(data["message"])
            self._last, self._ahead, self._private = data["last"], int(data["ahead"]), data["private"]
        except (OSError, ValueError, KeyError, TypeError):
            return

    def _save_state(self) -> None:
        with self._info:
            data = {"remote": self.cfg.data["sync"]["remote"], "status": self._status, "message": self._detail,
                    "last": self._last, "ahead": self._ahead, "private": self._private, "synced": self._synced}
        with contextlib.suppress(OSError):
            if self.ws.root.is_dir():
                write_text_atomic(self.ws.local / "sync.json", to_json(data))

    # ------------------------------------------------------------ one round
    def _commit_only(self, wait: float) -> None:
        with self._alone(wait) as git:
            self._commit(git)

    def _round(self, wait: float, timeout: float = 300.0) -> None:
        """Commit, check that the repository is private, fetch, merge, push. Raises GitError and ActionError."""
        with self._alone(wait) as git:
            self._commit(git)
            self._need_private()
            login = self._login()
            for attempt in range(3):
                self._git_remote(git, login, timeout, "fetch", "--prune", "--no-tags", None, f"+refs/heads/*:{REMOTE}*")
                if self._count(git):
                    with self.ws.lock():            # nothing else can change a file between this commit and the merge
                        self._commit(git)
                        self._integrate(git)
                if self._ahead == 0:
                    break
                head = git.text("rev-parse", "HEAD")
                try:
                    self._git_remote(git, login, timeout, "push", "--porcelain", None, f"{head}:refs/heads/{self._branch()}")
                except GitError as exc:             # another computer was faster: take its changes and try again
                    if exc.kind != "rejected" or attempt == 2:
                        raise
                    self._ending.wait(0.3 * (attempt + 1))
                    continue
                git.run("update-ref", self._upstream(), head)
                self._reached(head)
                break
            if self._synced[0] != self.cfg.data["sync"]["remote"]:      # the first round, and there was nothing to do
                self._reached(git.text("rev-parse", self._upstream()))
            self._tidy(git)

    def _reached(self, commit: str) -> None:
        """Both sides have this commit now."""
        with self._info:
            self._ahead = 0
            self._synced = (self.cfg.data["sync"]["remote"], commit)

    @contextlib.contextmanager
    def _alone(self, wait: float) -> Iterator[Git]:
        """The repository, after checking that it is the right one, with no other sync of this computer at work."""
        if not self.ws.root.is_dir():
            raise Problem("folder", "error", self.ws.problem() or "The data folder is gone")
        busy = Problem("locked", "pending", "Another sync is running")
        if not self._work.acquire(timeout=wait):
            raise busy
        try:
            self.ws.local.mkdir(exist_ok=True)
            with filelock.FileLock(str(self.ws.local / "sync.lock"), timeout=wait):
                git = Git(self.ws.root, cancel=self._cancel)
                self._need_connected(git)
                yield git
        except filelock.Timeout as exc:
            raise busy from exc
        finally:
            self._work.release()

    def _need_connected(self, git: Git) -> None:
        """The setting belongs to this computer, not to the folder: with --data another folder can be open, and its papers must
        not end up in the repository of the first one."""
        origin = git.run("config", "--get", "remote.origin.url", check=False)
        if git.dir.is_dir() and origin.code not in (0, 1):      # 1: there is no such setting
            raise GitError("damaged", origin.err)
        if not git.dir.is_dir() or origin.text != self.cfg.data["sync"]["remote"]:
            raise Problem("not-connected", "error", f"This data folder is not the one that is synced with {self._name()}. "
                                                    "To sync it, connect a repository in Settings.")

    def _need_private(self) -> None:
        """Unpublished papers and reviews must not go to a public repository. Checked at start, once a day, and in every round
        while it is public. When it cannot be told, e.g. offline, the last answer counts and the next try is in an hour."""
        now = time.monotonic()
        if self._private is not False and now - self._checked_at < DAILY:
            return
        sync, private = self.cfg.data["sync"], None
        if sync["mode"] == "github" and sync["login"] in ("gh", "token"):
            owner, name = github.parse_repo(sync["remote"].removeprefix(github.HOST).strip("/"))
            with contextlib.suppress(ActionError):      # offline or signed out: the fetch says so in better words
                private = github.repo_info(owner or "", name, sync["login"])["private"]
        public = github.is_public(sync["remote"])
        if public is not None and private is not False:
            private = not public
        with self._info:
            if private is not None:
                self._private, self._checked_at = private, now
            else:
                self._checked_at = now - DAILY + HOURLY
            if self._private is False:
                raise Problem("public", "public", f"Sync has stopped, because {self._name()} is public: anybody can read your "
                                                  "papers and reviews there. Make it private. Somebody may have a copy already.")

    def _login(self) -> gitcmd.Login | None:
        """How to sign in. None leaves it to the user's own git settings."""
        kind = self.cfg.data["sync"]["login"]
        if self.cfg.data["sync"]["mode"] != "github" or kind not in ("gh", "token"):
            return None
        if kind == "gh":
            program = gitcmd.find("gh")
            if program is None:
                raise Problem("auth", "auth", "The GitHub command line tool (gh) was not found. Install it again, or connect "
                                              "with a token in Settings.")
            return gitcmd.gh_login(github.HOST, program)
        try:
            token = vault.get("github")
        except ActionError as exc:
            raise Problem("auth", "auth", str(exc)) from exc
        if not token:
            raise Problem("auth", "auth", "The GitHub token is gone. Enter one in Settings.")
        return gitcmd.token_login(github.HOST, "x-access-token", token)

    def _git_remote(self, git: Git, login: gitcmd.Login | None, timeout: float, *args: str | None) -> gitcmd.Result:
        """A git command that uses the network. None in `args` stands for the address: the one from the settings, whose
        privacy was checked, and not a name that .git/config could lead elsewhere. Without -q, which hides the reasons that a
        server gives."""
        url = clean_remote(self.cfg.data["sync"]["remote"])
        # Many people have "insteadOf" rules that turn every GitHub address into an ssh one. The longest match wins.
        keep = [f"url.{url}.{key}={url}" for key in ("insteadOf", "pushInsteadOf")] if login else []
        return git.run(*[url if arg is None else arg for arg in args], login=login, timeout=timeout, options=keep)

    def _branch(self) -> str:
        return self.cfg.data["sync"].get("branch") or BRANCH

    def _upstream(self) -> str:
        return REMOTE + self._branch()

    def _count(self, git: Git) -> int:
        """Note how many commits the other side lacks, and return how many this side lacks."""
        counts = git.text("rev-list", "--count", "--left-right", f"HEAD...{self._upstream()}", check=False).split()
        if len(counts) != 2:                        # nothing was ever fetched: the repository is empty
            counts = [git.text("rev-list", "--count", "HEAD", check=False) or "0", "0"]
        with self._info:
            self._ahead = int(counts[0])
        return int(counts[1])

    def _tidy(self, git: Git) -> None:
        """Let git pack its small files when there are many. The number is estimated from one of the 256 folders they are in,
        as git itself does it."""
        folder = git.dir / "objects" / "17"
        if folder.is_dir() and len(os.listdir(folder)) * 256 > MANY_OBJECTS:
            with contextlib.suppress(GitError):
                git.run("gc", "-q", options=["gc.autoDetach=false"], timeout=120)

    # ------------------------------------------------------------ commit
    def _commit(self, git: Git) -> None:
        """Commit every change in the synced files, if there is one, under the messages that came with them."""
        with self.ws.lock():
            with self._info:
                messages = list(self._messages)
            self._remove_old_locks(git)
            self._need_no_other_job(git)
            changed = _changed_files(git)
            if self._repair(git, changed):
                changed = _changed_files(git)
            if (git.dir / "MERGE_HEAD").exists() or any(code in UNMERGED for code, _ in changed):
                self._drop_half_merge(git)
                changed = _changed_files(git)
            committed = self._commit_files(git, changed, messages)
        with self._info:
            self._ahead += committed
            del self._messages[:len(messages)]
            self._first_change = time.monotonic()
            self._commit_at = self._first_change + COMMIT_DELAY if self._messages else math.inf

    def _commit_files(self, git: Git, changed: list[tuple[str, str]], messages: list[str]) -> int:
        """The number of new commits: 0 or 1."""
        paths, skipped = [], []
        for code, path in changed:
            if code == "??" and path.split("/")[0] not in SYNCED or path.endswith("/"):     # "/": a repository in the folder
                continue
            with contextlib.suppress(OSError):              # a removed file has no size
                if (self.ws.root / path).lstat().st_size > MAX_FILE:
                    skipped.append(path)
                    continue
            paths.append(path)
        with self._info:
            self._skipped = skipped
        if not paths:
            return 0
        git.run("update-index", "--add", "--remove", "--replace", "-z", "--stdin", timeout=300,
                data=("\0".join(paths) + "\0").encode("utf-8", "surrogateescape"))
        try:
            git.run("commit", "-q", "--no-verify", "-F", "-", data=commit_message(messages).encode("utf-8", "replace"),
                    options=self._identity(git))
        except GitError:
            if git.run("diff", "--cached", "--quiet", check=False).code != 0:
                raise
            return 0                                # nothing to commit: only the line ends differ, for example
        return 1

    def _identity(self, git: Git) -> list[str]:
        """Who the commits are by. With a GitHub login that is the address GitHub makes for this purpose: it may refuse a push
        that shows the real one. Otherwise the user's own git settings count, if there are any."""
        sync = self.cfg.data["sync"]
        if sync.get("email"):
            return [f"user.name={sync.get('name') or 'Paperdesk'}", f"user.email={sync['email']}"]
        if self._author is None:
            known = git.text("config", "--get-regexp", r"^user\.(name|email)$", check=False)
            self._author = [f"{key}={value}" for key, value in (("user.name", "Paperdesk"), ("user.email", "paperdesk@localhost"))
                            if not re.search(rf"^{key} \S", known, re.M)]
        return self._author

    # ---- after a crash, or a git command of the user that stopped half way
    def _remove_old_locks(self, git: Git) -> None:
        for lock in [*git.dir.glob("*.lock"), *(git.dir / "refs").rglob("*.lock"), *git.dir.glob(f"{MERGE_INDEX}*")]:
            with contextlib.suppress(OSError):
                if time.time() - lock.stat().st_mtime > OLD_LOCK:
                    lock.unlink()
                    log.warning("Removed %s, which a crash had left", lock.name)

    def _need_no_other_job(self, git: Git) -> None:
        for name, what in (("rebase-merge", "rebase"), ("rebase-apply", "rebase"), ("CHERRY_PICK_HEAD", "cherry-pick"),
                           ("REVERT_HEAD", "revert")):
            if (git.dir / name).exists():
                raise Problem("unfinished", "error", f"A git {what} is unfinished in the data folder. Finish or cancel it in a "
                                                     "terminal, then sync again.")

    def _drop_half_merge(self, git: Git) -> None:
        """Forget a merge that git did not finish. The files stay as they are; only one with conflict marks in it goes back to
        this computer's version, because the app cannot read it. The other version comes again with the next merge."""
        log.warning("Cleaning up an unfinished merge in the data folder")
        for line in git.run("ls-files", "-u", "-z").names:
            head, _, path = line.partition("\t")
            _, blob, stage = head.split(" ")
            file = self.ws.root / path
            if stage == "2" and file.is_file() and re.search(rb"^(<{7}|>{7}) ", file.read_bytes(), re.M):
                store.write_data_file(self.ws, file, git.run("cat-file", "blob", blob).out)
                self.ws.forget(file)
        git.run("reset", "-q")                      # the index as in the last commit; no file is touched
        for name in ("MERGE_HEAD", "MERGE_MODE", "MERGE_MSG", "AUTO_MERGE"):
            (git.dir / name).unlink(missing_ok=True)

    def _repair(self, git: Git, changed: list[tuple[str, str]]) -> bool:
        """Put back what git was writing when the disk was full or it was killed: such a file is empty, cut off or gone, and
        committing it would send the damage to every computer. True when a file was changed.

        Every file that git had got to goes back to this side's version; the merge brings the new one again. An empty file is
        never one that Paperdesk wrote, so it goes back in any case."""
        target, paths = "", []
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):     # as a rule there is none
            data = json.loads(self._unfinished.read_text(encoding="utf-8"))
            target, paths = str(data["commit"]), [str(path) for path in data["files"]]
        empty = [path for code, path in changed if code[0] not in "?A" and _is_empty(self.ws.root / path)]
        done = False
        for path in dict.fromkeys([*paths, *empty]):
            file = self.ws.root / path
            now, before = file.read_bytes() if file.is_file() else None, self._blob(git, "HEAD", path)
            if now == before or (now and not (self._blob(git, target, path) or b"").startswith(now)):
                continue                            # git did not get to it, or somebody changed it since
            if before is None:
                file.unlink()                       # it is new
            else:
                store.write_data_file(self.ws, file, before)
            self.ws.forget(file)
            log.warning("Put back %s, which was not written completely", path)
            done = True
        self._unfinished.unlink(missing_ok=True)
        return done

    @staticmethod
    def _blob(git: Git, commit: str, path: str) -> bytes | None:
        """A file as it is in a commit, None when it is not there."""
        found = git.run("cat-file", "blob", f"{commit}:{path}", check=False)
        return found.out if found.code == 0 else None

    # ------------------------------------------------------------ merge
    def _integrate(self, git: Git) -> None:
        """Bring in the commits that this side lacks. The caller holds the lock and has just committed."""
        ours, theirs = git.text("rev-parse", "HEAD", self._upstream()).split()
        base = git.text("merge-base", ours, theirs, check=False).partition("\n")[0] or None
        remote, last = self._synced
        if base is None and remote == self.cfg.data["sync"]["remote"] \
                and git.run("merge-base", "--is-ancestor", last, theirs, check=False).code == 0:
            base = last                             # the history of this folder was lost, but it had come this far
        names = [name.lower() for name in git.run("ls-tree", "--name-only", "-z", theirs).names]
        if ".local" in names:                       # it would replace this computer's own files
            raise Problem("foreign", "error", f"{self._name()} holds a folder called .local, which is meant for one computer. "
                                              "Remove it from the repository, then sync again.")
        if base is None and "paperdesk.yaml" not in names:
            raise Problem("foreign", "error", f"{self._name()} does not hold Paperdesk papers any more. Connect the right "
                                              "repository in Settings.")
        merge = None
        if base != ours:
            merge = TreeMerge(git, base, ours, theirs, self._identity(git))
        target = merge.run() if merge else theirs
        changed = git.run("diff", "--name-only", "--no-renames", "-z", ours, target).names
        write_text_atomic(self._unfinished, json.dumps({"commit": target, "files": changed}))       # for _repair
        try:
            git.run("merge", "-q", "--ff-only", target, timeout=300)
            self._unfinished.unlink(missing_ok=True)
        except GitError:
            with contextlib.suppress(GitError, OSError):    # or before the next commit; nobody should edit half a paper
                self._repair(git, [])
            raise
        finally:
            for name in changed:
                self.ws.forget(self.ws.root / name)
        self._follow_papers(merge.renamed if merge else {}, changed)
        if merge:
            self._count(git)
        else:
            self._reached(theirs)

    def _follow_papers(self, renamed: dict[str, str], changed: list[str]) -> None:
        """The folders of this computer follow a paper to its new id. Those of a paper that the other computer removed are
        forgotten: a later paper may get the same id."""
        known, problem = self.ws.optional_yaml(self.ws.paths_file)
        gone = {slug_of(name) for name in changed if name.startswith("papers/") and not (self.ws.root / name).exists()}
        data = {new: paths for slug, paths in known.items() if (new := renamed.get(slug, slug)) not in gone}
        if data != known and not problem:
            write_text_atomic(self.ws.paths_file, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
            self.ws.forget(self.ws.paths_file)

    # ------------------------------------------------------------ setup
    def setup_github(self, repo: str, create: bool = False, login: str = "gh") -> dict[str, Any]:
        """Connect a private GitHub repository, or make it first. `repo` is "name", "owner/name" or an address; `login` is
        "gh", "token" (put it into the vault before) or "git" (the user's own git login). Returns `state()`; ActionError when
        the repository is public, archived, read-only, or holds something else."""
        if login not in ("gh", "token", "git"):
            raise ActionError("Choose how to sign in to GitHub: with gh, a token, or your own git settings.")
        self._need_usable_folder()
        owner, name = github.parse_repo(repo)
        user: dict[str, Any] = {}
        if login == "git":
            if create or owner is None:
                raise ActionError("Without gh or a token Paperdesk cannot make or look up repositories. Make a private one on "
                                  "github.com and write it as owner/name.")
        else:
            user = github.whoami(login)
            owner = owner or user["login"]
        if create:
            try:
                owner, name = github.parse_repo(github.create_repo(f"{owner}/{name}", login))
            except github.GithubError as exc:
                if exc.kind == "exists":
                    raise ActionError(f"You already have a repository called {name}. Connect that one, or choose another "
                                      "name.") from exc
                raise
        if login != "git":
            self._need_good_repo(github.repo_info(owner or "", name, login))
        email = f"{user['id']}+{user['login']}@users.noreply.github.com" if user.get("id") and user.get("login") else ""
        return self._connect({"mode": "github", "remote": f"{github.HOST}/{owner}/{name}.git", "login": login, "email": email,
                              "name": user.get("login") or ""})

    @staticmethod
    def _need_good_repo(info: dict[str, Any]) -> None:
        name = info["full_name"]
        if info["visibility"] == "internal":
            raise ActionError(f"Everybody in the organisation can read {name}. Choose a private repository.")
        if not info["private"]:
            raise ActionError(f"{name} is public: anybody could read your papers and reviews. Make it private on GitHub first, "
                              "or choose another repository.")
        if info["archived"]:
            raise ActionError(f"{name} is archived, so nothing can be saved there. Choose another repository.")
        if not info["push"]:
            raise ActionError(f"You may read {name} but not write to it. Choose a repository of your own.")

    def setup_remote(self, url: str) -> dict[str, Any]:
        """Connect any other git repository: an address, or a folder such as one on a network drive. git signs in with the
        user's own settings. Returns `state()`, where "private" is None when nobody can tell who reads it."""
        self._need_usable_folder()
        return self._connect({"mode": "git", "remote": clean_remote(url), "login": "git"})

    def turn_off(self) -> None:
        """Stop syncing. The papers, the history in .git and the repository stay; a GitHub token is deleted."""
        wanted = self._wanted
        self.stop()
        with self._info:
            self._wanted = wanted                   # so that connecting again starts the thread
            login = self.cfg.data["sync"]["login"]
            self.cfg.data["sync"] = {"mode": "off", "remote": "", "login": ""}
            self._messages.clear()
        self.cfg.save()
        self._save_state()
        if login == "token":
            vault.remove("github")

    def _need_usable_folder(self) -> None:
        if gitcmd.git_path() is None:
            raise ActionError("Git is not installed. Get it at git-scm.com, then try again.")
        problem = self.ws.problem()
        if problem:
            raise ActionError(problem)
        outer = outer_repository(self.ws.root)
        if outer:
            raise ActionError(f"This data folder is part of another git repository, {outer}. Paperdesk does not sync it, because "
                              "its commits would mix with yours. Everything else works. To sync, move the data folder to a "
                              "place of its own and choose it in Settings.")

    def _connect(self, sync: dict[str, Any]) -> dict[str, Any]:
        """Look at the repository first; only when it is fine, set up git in the data folder and run the first round. The
        setting is saved after that worked."""
        public = github.is_public(sync["remote"])
        if public:
            raise ActionError("This repository is public: anybody could read your papers and reviews. Make it private first, or "
                              "choose another one.")
        asked_github = sync["mode"] == "github" and sync["login"] != "git"
        private = True if asked_github or public is False else None
        with self._work:
            before = (self.cfg.data["sync"], self._private, self._checked_at)
            self.cfg.data["sync"] = sync
            try:
                with self._info:
                    self._private, self._checked_at = private, time.monotonic() if private else -math.inf
                branch = self._look_at_remote()
                sync["branch"] = branch or BRANCH
                self._prepare_folder()
                if branch is None:                  # nobody else uses it yet: no record should name a folder of any computer
                    store.split_all(self.ws, everything=True)
                with self._info:
                    self._messages = self._messages or ["Papers of this computer"]
                self._round(30.0, timeout=FIRST_TIMEOUT)
                self.cfg.save()
            except (GitError, ActionError, OSError) as exc:
                message = str(exc)
                if isinstance(exc, GitError):
                    message = self._explain(exc)[1] or "The repository could not be reached. Check your internet connection."
                self.cfg.data["sync"], self._private, self._checked_at = before
                if before[0]["mode"] != "off" and (self.ws.root / ".git").is_dir():     # the earlier repository stays in use
                    with contextlib.suppress(GitError):
                        self._name_remote(Git(self.ws.root))
                raise ActionError(message) from exc
            with self._info:
                self._status, self._detail, self._last, self._failures = "ok", "", now_iso(), 0
                self._next_at = time.monotonic() + INTERVAL
            self._save_state()
        if self._wanted:
            self.start()
            self._wake.set()
        return self.state()

    def _look_at_remote(self) -> str | None:
        """The branch with the papers, or None for an empty repository. ActionError when it holds something else, GitError
        when the user may not write there.

        This happens in a temporary repository in .local/, so that a wrong address leaves no trace in the data folder.
        """
        login, name = self._login(), self._name()
        folder = self.ws.local / f"connect-{secrets.token_hex(4)}"
        try:
            folder.mkdir(parents=True)
            git = Git(folder, bare=True, cancel=self._cancel)
            git.run("init", "-q", "--template=")
            lines = self._git_remote(git, login, 60.0, "ls-remote", "--symref", None, "HEAD", "refs/heads/*").text.splitlines()
            branches = [ref.removeprefix("refs/heads/") for _, _, ref in (line.partition("\t") for line in lines)
                        if ref.startswith("refs/heads/")]
            if not branches:
                nothing = git.text("hash-object", "-w", "-t", "tree", "--stdin", data=b"")
                commit = git.text("commit-tree", nothing, "-m", "x", options=["user.name=x", "user.email=x@localhost"])
                self._git_remote(git, login, 60.0, "push", "--dry-run", None, f"{commit}:refs/heads/{BRANCH}")
                return None
            default = next((m.group(1) for line in lines if (m := re.match(r"ref: refs/heads/(\S+)\tHEAD", line))), BRANCH)
            branch = next((b for b in (default, BRANCH) if b in branches), branches[0])
            self._git_remote(git, login, FIRST_TIMEOUT, "fetch", "--depth=1", "--no-tags", None,
                             f"refs/heads/{branch}:refs/heads/look")
            if "paperdesk.yaml" not in git.run("ls-tree", "--name-only", "-z", "refs/heads/look").names:
                raise ActionError(f"{name} is not empty and does not hold Paperdesk papers. Choose an empty repository, without "
                                  "a README file, or the one that your other computer uses.")
            self._git_remote(git, login, 60.0, "push", "--dry-run", None, f"refs/heads/look:refs/heads/{branch}")
            return branch
        finally:
            with contextlib.suppress(ActionError):  # in .local/, where it does no harm
                _remove_folder(folder)

    def _prepare_folder(self) -> None:
        """Make the data folder a repository, or use the one it already is."""
        git = Git(self.ws.root, cancel=self._cancel)
        with self.ws.lock():
            if git.dir.exists() and not self._history_is_good(git):
                aside = self.ws.local / f"damaged-git-{dt.datetime.now():%Y%m%d-%H%M%S}"
                os.replace(git.dir, aside)
                log.warning("The git history was damaged and is now in %s", aside)
            known = git.dir / "refs" / "remotes" / "origin"
            if known.is_dir():                      # it may be about another repository; the fetch brings it again
                _remove_folder(known)
            if not git.dir.exists():
                git.run("init", "-q", "--template=")
                git.run("symbolic-ref", "HEAD", f"refs/heads/{BRANCH}")     # `init -b` needs git 2.28
            self._name_remote(git)

    @staticmethod
    def _history_is_good(git: Git) -> bool:
        try:
            git.run("config", "--list")
            git.run("status", "--porcelain")
            if git.run("rev-parse", "-q", "--verify", "HEAD", check=False).code == 0:
                git.run("ls-tree", "-r", "HEAD")
                return True
            branch = git.text("symbolic-ref", "-q", "HEAD")
            return not (git.dir / branch).exists()      # no such file: nothing was committed yet
        except GitError as exc:
            if exc.kind in ("no-git", "cancelled", "offline"):      # offline: it took too long
                raise
            return False

    def _name_remote(self, git: Git) -> None:
        """Only for the user's own git commands and to recognise the folder; Paperdesk gives git the address every time."""
        git.run("config", "--replace-all", "remote.origin.url", self.cfg.data["sync"]["remote"])
        git.run("config", "--replace-all", "remote.origin.fetch", f"+refs/heads/*:{REMOTE}*")

    # ------------------------------------------------------------ conflicts
    def _conflict_folders(self) -> list[Path]:
        try:
            return sorted(p for p in self.ws.conflicts_dir.iterdir() if (p / "info.json").is_file())
        except OSError:
            return []

    def conflicts(self) -> list[dict[str, Any]]:
        """What waits for the user's choice, oldest first. "mine" is the version in use, on whichever computer this is asked;
        "theirs" is the one that was set aside.

            {"id", "kind": "record" | "file", "slug", "name", "path", "found", "changed",
             "differences": [{"label", "mine", "theirs"}]}

        `slug` and `name` are those of the paper ("" for a settings file); `changed` is when the version set aside was made.
        """
        return sorted(map(self._describe, self._conflict_folders()), key=lambda entry: str(entry["found"]))

    def _describe(self, folder: Path) -> dict[str, Any]:
        try:
            info, data = self._read_conflict(folder)
        except ActionError:                     # shown all the same, so that the user can get rid of it
            path = f"conflicts/{folder.name}"
            return {"id": folder.name, "kind": "file", "slug": "", "name": "", "path": path, "found": None, "changed": None,
                    "differences": [{"label": path, "mine": "is in use", "theirs": "cannot be read"}]}
        path, slug = info["path"], slug_of(info["path"]) or ""
        mine = self._record_in_use(slug) if slug else None
        if info["kind"] == "record":
            theirs = read_record(data, slug)
            rows = differences(mine, theirs)
            name = str((theirs or mine or {}).get("name") or slug)
        else:
            rows = [{"label": path, "mine": _size(self.ws.root / path), "theirs": f"{len(data):,} bytes"}]
            name = str((mine or {}).get("name") or slug)
        return {"id": folder.name, "kind": info["kind"], "slug": slug, "name": name, "path": path, "found": info.get("found"),
                "changed": info.get("changed"), "differences": rows}

    def _record_in_use(self, slug: str) -> dict | None:
        try:
            return read_record(store.path_for(self.ws, slug).read_bytes(), slug)
        except (OSError, ActionError):
            return None

    def _read_conflict(self, folder: Path) -> tuple[dict[str, Any], bytes]:
        """(info, the version set aside). The folder is synced, so nothing in it is trusted: the path must be one that is
        synced too, or resolving would write a file anywhere."""
        try:
            info = json.loads((folder / "info.json").read_text(encoding="utf-8"))
            path = str(info["path"])
            parts = path.split("/")
            good = info["kind"] in ("record", "file") and parts[0] in SYNCED and parts[0] != "conflicts" and path.isprintable() \
                and not any(part in ("", ".", "..") or "\\" in part or ":" in part for part in parts) \
                and (info["kind"] == "file" or (slug_of(path) and parts[0] == "papers"))
            if not good:
                raise ValueError("unusable path")
            return info, (folder / parts[-1]).read_bytes()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ActionError(f"The folder conflicts/{folder.name} cannot be read. If you do not need it, delete it.") from exc

    def resolve(self, conflict_id: str, keep: str) -> None:
        """The user's choice: "mine" keeps the version in use, "theirs" takes the one that was set aside. For a paper that is
        its life cycle; everything else in it was merged already. The conflict is removed, on the other computers too."""
        if keep not in ("mine", "theirs"):
            raise ActionError("Choose which version to keep")
        with self.ws.lock():
            folder = next((f for f in self._conflict_folders() if f.name == conflict_id), None)
            if folder is None:
                raise ActionError("This choice was already made. Reload the page.")
            info: dict[str, Any] = {"path": f"conflicts/{folder.name}"}
            if keep == "theirs":
                info, data = self._read_conflict(folder)
                self._take(info, data)
            else:
                with contextlib.suppress(ActionError):      # it goes away, whatever is in it
                    info, _ = self._read_conflict(folder)
            store.need_inside(self.ws, folder)
            _remove_folder(folder)
            with contextlib.suppress(OSError):
                self.ws.conflicts_dir.rmdir()       # only when it was the last one
            slug = slug_of(info["path"]) or ""
            name = str((self._record_in_use(slug) or {}).get("name") or slug or info["path"])
            message = f"{name}: {'Took over' if keep == 'theirs' else 'Decided against'} the version from another computer"
            self.ws.changed(message)
        if self.on_change not in self.ws.listeners:
            self.on_change(message)

    def _take(self, info: dict[str, Any], data: bytes) -> None:
        """Put the version that was set aside into use."""
        target = self.ws.root.joinpath(*info["path"].split("/"))
        slug = slug_of(info["path"]) or ""
        theirs = read_record(data, slug) if info["kind"] == "record" else read_settings(data) if target.suffix == ".yaml" else {}
        if theirs is None:
            raise ActionError(f"The version that was set aside cannot be read. Repair {target.name} in the folder conflicts, or "
                              "keep the one in use.")
        if info["kind"] == "record":
            mine = self._record_in_use(slug)
            record = {**mine, **{key: theirs[key] for key in LIFE_CYCLE}} if mine else theirs
            store.add_log(record, "Took over the version from another computer")
            data = store.dump_record(record).encode("utf-8")
        # Written as it is: the folders of this computer are in .local/paths.yaml and do not depend on the choice.
        store.write_data_file(self.ws, target, data)
        self.ws.forget(target)


# ---------------------------------------------------------------- small helpers
def outer_repository(root: Path) -> Path | None:
    """The larger git repository that a folder is part of, or None when it is on its own or has a repository itself."""
    if (root / ".git").is_dir():
        return None
    for folder in (root, *root.resolve().parents):          # `root` itself: a submodule or a linked worktree has a .git file
        if (folder / ".git").exists():
            return folder
    return None


def _changed_files(git: Git) -> list[tuple[str, str]]:
    """[(code, path)] of what differs from the last commit; "??" is a new file."""
    parts = iter(git.run("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=all").names)
    out = []
    for part in parts:
        out.append((part[:2], part[3:]))
        if part[0] in "RC":                                 # the old name follows; old versions of git look for renames
            out.append(("D ", next(parts, "")))
    return [(code, path) for code, path in out if path]


def _is_empty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size == 0


def _size(path: Path) -> str:
    try:
        return f"{path.stat().st_size:,} bytes"
    except OSError:
        return "removed"


def _remove_folder(folder: Path) -> None:
    """Delete a folder that Paperdesk made. git writes its objects read-only, and Windows does not delete such files."""
    try:
        for path in folder.rglob("*") if os.name == "nt" else ():
            path.chmod(stat.S_IWRITE | stat.S_IREAD)
        shutil.rmtree(folder)
    except OSError as exc:
        raise ActionError(f"The folder {folder} could not be removed: {exc.strerror or exc}.") from exc
