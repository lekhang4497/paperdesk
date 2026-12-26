"""The one place that starts git (and gh).

    git = Git(folder)                                 # the repository that lives in folder/.git
    git.run("fetch", "-q", url, login=token_login("https://github.com", "x-access-token", token))
    git.text("rev-parse", "HEAD")

What every call has in common:
  * the user's own git, never through a shell, with its messages in English so that `classify` can read them;
  * it asks nothing: no password prompt, no editor, no window. What it cannot do without asking, fails;
  * the repository is always named, so git never picks up a larger one around the folder by accident;
  * settings that could change or run something are switched off: hooks, signing, symbolic links, global ignore files;
  * a time limit, after which git and everything it started is stopped.

Tokens. `token_login` hands a token to git through the environment and a helper that answers for one host only. It is never
on the command line, where every user of the computer could read it, and never written to .git/config. A helper without a
host would also answer to a server that the first one redirects to. Error texts are redacted before anybody sees them.
"""
from __future__ import annotations

import contextlib
import functools
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .logs import redact

SAFE = [
    "core.symlinks=false",              # a shared repository must not plant links to files elsewhere
    "core.hooksPath=/dev/null",         # the user's global hooks are meant for code
    "core.fsmonitor=false",
    "core.excludesFile=",               # a global "ignore build" would hide the paper called build
    "core.attributesFile=",
    "core.autocrlf=false",
    "core.safecrlf=false",
    "core.quotepath=false",
    "core.fsync=reference",             # besides the default: a power cut must not leave an empty branch file
    "commit.gpgsign=false",
    "push.gpgSign=false",
    "log.showSignature=false",          # would run the program that a repository names in gpg.program
    "fetch.recurseSubmodules=false",
    "status.renames=false",
    "gc.auto=0",                        # nothing may keep running in the background; gitsync cleans up once a day
    "maintenance.auto=false",
    "merge.autoStash=false",
    "merge.verifySignatures=false",
    "http.lowSpeedLimit=100",
    "http.lowSpeedTime=60",
    # "Too many requests" must end the call at once; the caller waits and tells the user. With its default of 0 retries,
    # git 2.56.1 asks again without end or pause when such an answer follows a request to sign in.
    "http.maxRetries=1",
    "http.maxRetryTime=0",
]
# Set by an outer git, a terminal or a debugging session. They would point git at another repository or author, or make it
# print what it sends.
_UNWANTED = re.compile(r"GIT_(DIR|WORK_TREE|INDEX_FILE|PREFIX|COMMON_DIR|NAMESPACE|OBJECT_DIRECTORY|ALTERNATE_OBJECT_DIRECTORIES"
                       r"|CONFIG_PARAMETERS|TRACE\w*|CURL_VERBOSE|REDACT_COOKIES|(AUTHOR|COMMITTER)_\w+)")
_TOKEN_VARIABLE = "PAPERDESK_GIT_TOKEN"
_SSH_ADDRESS = re.compile(r"ssh://|[^/:@\s]+@[^/:\s]+:")

# The first pattern that is found in git's output names the problem.
KINDS = [
    ("locked", r"\.lock'?: File exists"),
    ("email", r"GH007"),
    ("large", r"GH001|exceeds .*file size limit"),
    ("host-key", r"host key verification failed"),
    ("in-the-way", r"would be overwritten by"),
    ("damaged", r"object file .* is empty|is corrupt|bad object|unable to read (tree|sha1)|invalid object|not a valid object"
                r"|unable to resolve reference|broken ref|appears to be broken|index file (corrupt|smaller)|bad signature 0x"),
    ("ownership", r"dubious ownership"),
    ("checked-out", r"branch is currently checked out"),
    ("rejected", r"\[rejected\]|non-fast-forward|fetch first|\[remote rejected\].*(cannot lock ref|failed to update ref)"),
    ("offline", r"could not resolve|failed to connect|couldn't connect|timed out|network is unreachable|no route to host"
                r"|connection (refused|reset)|too slow|unexpectedly closed|early EOF|hung up|SSL_(ERROR_SYSCALL|read)"),
    ("auth", r"authentication failed|could not read (username|password)|terminal prompts disabled|permission denied \("
             r"|invalid (username|credentials)|password authentication|please run 'gh auth login'|returned error: 401"),
    ("read-only", r"write access to repository not granted|permission to .* denied|\[remote rejected\]|protected branch"
                  r"|repository was archived|read-only|returned error: 403"),
    ("busy", r"returned error: (429|5\d\d)|rate limit"),
    ("missing", r"not found|does not appear to be a git repository|does not exist|could not be found|not a git repository"
                r"|no such file or directory"),
]


class GitError(RuntimeError):
    """git failed. `kind` is a key of KINDS, or "cancelled", "no-git" or "unknown"; `detail` is what git said, redacted.

    This is for code. What the user reads is written by the caller, who knows what they were doing.
    """

    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail

    @property
    def reason(self) -> str:
        """The line of `detail` that says why; git prints others before it."""
        lines = self.detail.splitlines() or [""]
        return next((line for line in lines if line.startswith(("remote: ", "fatal: ", "error: "))), lines[0]).strip()


def classify(text: str) -> str:
    return next((kind for kind, pattern in KINDS if re.search(pattern, text, re.I)), "unknown")


# ---------------------------------------------------------------- finding programs
def find(name: str) -> str | None:
    """The full path of a program. An app that was not started from a terminal has a short PATH, hence the usual folders."""
    if sys.platform == "win32":
        path = shutil.which(name)       # looks into the current folder too, where a download may lie that is called git.exe
        here = path and os.path.normcase(os.path.dirname(os.path.abspath(path))) == os.path.normcase(os.getcwd())
        return None if here else path
    return shutil.which(name) or shutil.which(name, path="/opt/homebrew/bin:/usr/local/bin:/home/linuxbrew/.linuxbrew/bin")


def git_path() -> str | None:
    """The git to use, or None when it is not installed."""
    path = find("git")
    if path == "/usr/bin/git" and sys.platform == "darwin" and not _apple_tools():
        return None
    return path


@functools.lru_cache(maxsize=1)
def _apple_tools() -> bool:
    """On a new Mac /usr/bin/git is a stand-in that opens an installer window when it is run; ask first."""
    try:
        return subprocess.run(["xcode-select", "-p"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ---------------------------------------------------------------- running a program
@dataclass
class Result:
    code: int
    out: bytes
    err: str                            # redacted

    @property
    def text(self) -> str:
        return self.out.decode("utf-8", "replace").strip()

    @property
    def names(self) -> list[str]:
        """The parts of -z output. File names that are not UTF-8 survive the way back to git."""
        return [part.decode("utf-8", "surrogateescape") for part in self.out.split(b"\0") if part]


def execute(command: Sequence[str], *, env: dict[str, str], timeout: float, data: bytes | None = None, cwd: Path | None = None,
            cancel: threading.Event | None = None, secret: str = "") -> Result:
    """Run a program to its end. It gets no terminal, and `data` or nothing to read.

    After `timeout` seconds, or when `cancel` is set, the program and its children are stopped: git-remote-https would
    otherwise live on and keep the pipe open. GitError "offline" or "cancelled" then. `secret` is cut out of the messages.
    """
    own_group: dict = {"start_new_session": True} if os.name == "posix" else {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=cwd, **own_group)
    except OSError as exc:
        raise GitError("no-git" if isinstance(exc, FileNotFoundError) and exc.filename == command[0] else "unknown",
                       exc.strerror or "it could not be started") from exc
    end = time.monotonic() + timeout
    while True:
        try:
            out, err = process.communicate(data, timeout=min(0.2, max(0.01, end - time.monotonic())))
            break
        except subprocess.TimeoutExpired:
            data = None                 # communicate keeps what is left of it
            cancelled = cancel is not None and cancel.is_set()
            if cancelled or time.monotonic() >= end:
                _stop(process)
                raise GitError("cancelled" if cancelled else "offline",
                               "stopped" if cancelled else f"no answer after {timeout:g} seconds (timed out)") from None
        except BaseException:           # Ctrl+C in the terminal
            _stop(process)
            raise
    message = err.decode("utf-8", "replace")
    if secret:
        message = message.replace(secret, "[removed]")
    return Result(process.returncode, out, redact(message).strip())


def _stop(process: subprocess.Popen) -> None:
    """End a program and its children: politely first, because git then removes its lock files."""
    if os.name == "posix":
        for sign, wait in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 5.0)):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, sign)
            with contextlib.suppress(subprocess.TimeoutExpired, ValueError):
                process.communicate(timeout=wait)
                return
    else:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, timeout=10)
        with contextlib.suppress(subprocess.TimeoutExpired, ValueError):
            process.communicate(timeout=5)


# ---------------------------------------------------------------- signing in
@dataclass(frozen=True)
class Login:
    """How git proves to one host who the user is. Made by `token_login` or `gh_login`."""

    host: str                           # with the scheme: "https://github.com"
    helper: str                         # the value of credential.<host>.helper
    secret: str = field(default="", repr=False)

    def options(self) -> list[str]:
        """The empty value first removes every helper of the user, so that none of them stores or offers another login."""
        return ["credential.helper=", f"credential.{self.host}.helper={self.helper}"]


def token_login(host: str, user: str, token: str) -> Login:
    """`user` is what the host expects next to a token: x-access-token for GitHub, git for Overleaf."""
    helper = f'!f() {{ test "$1" = get && printf "username=%s\\npassword=%s\\n" {shlex.quote(user)} "${_TOKEN_VARIABLE}"; }}; f'
    return Login(host, helper, token)


def gh_login(host: str, gh: str) -> Login:
    """Let the GitHub command line tool at the path `gh` answer. Paperdesk never sees the token."""
    return Login(host, f"!{shlex.quote(Path(gh).as_posix())} auth git-credential")


# ---------------------------------------------------------------- git
def environment(login: Login | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not _UNWANTED.fullmatch(k)}
    env |= {"LC_ALL": "C", "LANGUAGE": "C", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_EDITOR": "true",
            "GIT_ASKPASS": "", "SSH_ASKPASS": "", "SSH_ASKPASS_REQUIRE": "never", "GCM_INTERACTIVE": "false"}
    env.pop(_TOKEN_VARIABLE, None)
    if login is not None and login.secret:
        env[_TOKEN_VARIABLE] = login.secret
    return env


class Git:
    """One repository: `folder`/.git with `folder` as its files, or with `bare` the folder itself.

    Setting `cancel` stops a command that is still running, such as a slow download.
    """

    def __init__(self, folder: Path, *, bare: bool = False, cancel: threading.Event | None = None):
        self.folder = folder
        self.dir = folder if bare else folder / ".git"
        self.bare = bare
        self.cancel = cancel

    def run(self, *args: str, check: bool = True, timeout: float = 60, options: Sequence[str] = (), login: Login | None = None,
            data: bytes | None = None, index: Path | None = None) -> Result:
        """One git command. `options` are extra settings ("user.name=x"), `index` is another file for the list of files.

        GitError when it fails, unless `check` is off; a timeout, a cancel and a missing git always raise.
        """
        program = git_path()
        if program is None:
            raise GitError("no-git", "git is not installed")
        command = [program]
        for option in [*SAFE, *(login.options() if login else ()), *options]:
            command += ["-c", option]
        command.append(f"--git-dir={self.dir}")
        if not self.bare:
            command.append(f"--work-tree={self.folder}")
        env = environment(login)
        if index is not None:
            env["GIT_INDEX_FILE"] = str(index)
        if any(map(_SSH_ADDRESS.match, args)) and not {"GIT_SSH", "GIT_SSH_COMMAND"} & env.keys() \
                and self.run("config", "--get", "core.sshCommand", check=False).code != 0:      # the user's own choice wins
            env["GIT_SSH_COMMAND"] = "ssh -oBatchMode=yes -oConnectTimeout=10"
        result = execute([*command, *args], env=env, timeout=timeout, data=data, cwd=self.folder, cancel=self.cancel,
                         secret=login.secret if login else "")
        if check and result.code != 0:
            said = result.err or redact(result.text)
            raise GitError(classify(f"{result.err}\n{result.text}"), said[:600])
        return result

    def text(self, *args: str, **options) -> str:
        """The output of a command, without the line break at its end."""
        return self.run(*args, **options).text
