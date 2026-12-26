"""gitcmd: running git safely. Also `GitServer`, a small git server on this computer that the other sync tests use."""
from __future__ import annotations

import base64
import http.server
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from paperdesk import gitcmd
from paperdesk.gitcmd import Git, GitError

BACKEND = shutil.which("git-http-backend",               # with .exe on Windows
                       path=subprocess.run(["git", "--exec-path"], capture_output=True, text=True).stdout.strip())
posix = pytest.mark.skipif(os.name != "posix", reason="uses shell scripts")


class GitServer:
    """Serves the bare repositories in a folder over http, the way GitHub and Overleaf do.

    token       the password that is asked for; None lets everybody read and write
    public      reading needs no login
    refuse      (status, text) for every request, or for a push only with refuse_push
    redirect    an address that every request is sent on to
    hang        never answer
    logins      every (user, password) that was sent
    """

    def __init__(self, folder: Path, token: str | None = None):
        if BACKEND is None:
            pytest.skip("this git has no http server")
        self.folder = folder
        self.token = token
        self.public = False
        self.refuse: tuple[int, str] | None = None
        self.refuse_push: tuple[int, str] | None = None
        self.redirect = ""
        self.hang = threading.Event()
        self.logins: list[tuple[str, str]] = []
        self.paths: list[str] = []
        self._http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._http.daemon_threads = True
        self._thread = threading.Thread(target=self._http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._http.server_port}"

    def close(self) -> None:
        self.hang.clear()
        self._http.shutdown()
        self._http.server_close()
        self._thread.join(5)

    def repo(self, name: str, branch: str = "main") -> Path:
        path = self.folder / name
        subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "symbolic-ref", "HEAD", f"refs/heads/{branch}"], check=True)
        return path

    def _handler(server) -> type:  # noqa: N805  (`self` is the request inside)
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def answer(self, status: int, text: str, **headers: str) -> None:
                self.send_response(status)
                for name, value in {"Content-Type": "text/plain", **headers}.items():
                    self.send_header(name.replace("_", "-"), value)
                self.send_header("Content-Length", str(len(text)))
                self.end_headers()
                self.wfile.write(text.encode())

            def handle_any(self) -> None:
                parts = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                server.paths.append(self.path)
                while server.hang.is_set():
                    time.sleep(0.02)
                user = password = None
                header = self.headers.get("Authorization", "")
                if header.startswith("Basic "):
                    user, _, password = base64.b64decode(header[6:]).decode().partition(":")
                    server.logins.append((user, password))
                push = "git-receive-pack" in self.path
                if server.redirect:
                    return self.answer(302, "", Location=server.redirect + self.path)
                refusal = server.refuse or (server.refuse_push if push else None)
                if server.token is not None and not (server.public and not push) and password != server.token:
                    text = refusal[1] if refusal and refusal[0] == 401 else "Authentication needed"
                    return self.answer(401, text, WWW_Authenticate='Basic realm="git"')
                if refusal:
                    return self.answer(*refusal)
                env = {**os.environ, "GIT_PROJECT_ROOT": str(server.folder), "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": parts.path,
                       "QUERY_STRING": parts.query, "REQUEST_METHOD": self.command, "REMOTE_USER": user or "somebody",
                       "CONTENT_TYPE": self.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(body)),
                       "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                       "HTTP_GIT_PROTOCOL": self.headers.get("Git-Protocol", "")}
                out = subprocess.run([BACKEND], input=body, capture_output=True, env=env).stdout
                head, _, content = out.partition(b"\r\n\r\n")
                headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n") if ": " in line)
                self.send_response(int(headers.pop("Status", "200").split()[0]))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def do_GET(self) -> None:
                try:
                    self.handle_any()
                except (BrokenPipeError, ConnectionResetError):
                    pass            # the client gave up, as in the tests for time limits
            do_POST = do_GET
        return Handler


@pytest.fixture
def server(tmp_path: Path):
    (tmp_path / "served").mkdir()
    running = GitServer(tmp_path / "served")
    yield running
    running.close()


def program(folder: Path, name: str, script: str) -> Path:
    """An executable with this name in `folder`; the tests put the folder on PATH."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)
    return path


def repo_with_file(folder: Path, name: str = "a.txt", text: str = "one\n") -> Git:
    folder.mkdir(parents=True, exist_ok=True)
    git = Git(folder)
    git.run("init", "-q")
    (folder / name).write_text(text)
    git.run("add", "--", name)
    git.run("commit", "-q", "-m", "first", options=["user.name=x", "user.email=x@localhost"])
    return git


# ---------------------------------------------------------------- tokens
def test_a_token_reaches_its_host(server, tmp_path):
    server.repo("p.git")
    server.token = "dummy-token-1"
    git = repo_with_file(tmp_path / "work")
    login = gitcmd.token_login(server.url, "git", "dummy-token-1")
    git.run("push", f"{server.url}/p.git", "HEAD:refs/heads/main", login=login)
    assert set(server.logins) == {("git", "dummy-token-1")}
    assert "refs/heads/main" in git.text("ls-remote", f"{server.url}/p.git", login=login)


def test_a_token_never_reaches_another_host(server, tmp_path):
    other = GitServer(tmp_path / "served", token="something else")
    git = repo_with_file(tmp_path / "work")
    login = gitcmd.token_login(server.url, "git", "dummy-token-1")
    try:
        server.redirect = other.url                         # the right server sends git elsewhere
        with pytest.raises(GitError) as first:
            git.run("ls-remote", f"{server.url}/p.git", login=login)
        with pytest.raises(GitError):                       # the address was changed
            git.run("ls-remote", f"{other.url}/p.git", login=login)
        assert other.paths and other.logins == []
        assert first.value.kind == "auth"
    finally:
        other.close()


@posix
def test_a_token_is_not_on_the_command_line_or_in_an_error(server, tmp_path, monkeypatch):
    """`ps` shows the command lines of all users. A wrapper notes what git is started with."""
    real, notes = gitcmd.git_path(), tmp_path / "args.txt"
    program(tmp_path / "bin", "git", f'printf "%s\\n" "$@" >> "{notes}"\nexec {real} "$@"')
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    server.token = "something else"
    git = Git(tmp_path / "x", bare=True)
    git.dir.mkdir()
    git.run("init", "-q")
    with pytest.raises(GitError) as caught:
        git.run("ls-remote", f"{server.url}/p.git", login=gitcmd.token_login(server.url, "git", "dummy-token-1"))
    assert ("git", "dummy-token-1") in server.logins        # it was used
    assert "dummy-token-1" not in notes.read_text() + str(caught.value) + (git.dir / "config").read_text()
    assert "PAPERDESK_GIT_TOKEN" not in gitcmd.environment()
    assert "dummy-token-1" not in repr(gitcmd.token_login("https://x", "git", "dummy-token-1"))


@posix
def test_error_texts_are_redacted(tmp_path, monkeypatch):
    said = "fatal: no access to https://me:pass1234@example.org with $PAPERDESK_GIT_TOKEN"
    program(tmp_path / "bin", "git", f'echo "{said}" >&2\nexit 1')
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(GitError) as caught:
        Git(tmp_path).run("status", login=gitcmd.token_login("https://x", "git", "dummy-token-1"))
    assert "pass1234" not in str(caught.value) and "dummy-token-1" not in str(caught.value)


# ---------------------------------------------------------------- the environment
def test_an_outer_git_or_a_debug_setting_has_no_effect(tmp_path, monkeypatch):
    git = repo_with_file(tmp_path / "work")
    for name, value in {"GIT_DIR": "/nowhere", "GIT_INDEX_FILE": "/nowhere", "GIT_TRACE": "1", "GIT_TRACE_CURL": "1",
                        "GIT_AUTHOR_NAME": "Somebody", "GIT_CONFIG_PARAMETERS": "'user.name=x'"}.items():
        monkeypatch.setenv(name, value)
    result = git.run("log", "-1", "--format=%s")
    assert (result.text, result.err) == ("first", "")
    assert "GIT_AUTHOR_NAME" not in gitcmd.environment()


@posix
def test_the_users_hooks_and_ignore_file_do_not_apply(tmp_path):
    hook = program(tmp_path / "hooks", "pre-commit", f"touch {tmp_path / 'ran'}; exit 1")
    ignore = tmp_path / "ignore"
    ignore.write_text("build.yaml\n")
    Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text(f"[core]\n hooksPath = {hook.parent}\n excludesFile = {ignore}\n")
    git = repo_with_file(tmp_path / "work", "build.yaml")
    assert not (tmp_path / "ran").exists()
    assert git.text("ls-files") == "build.yaml"


def test_the_repository_is_always_named(tmp_path):
    """A folder without a repository inside a larger one: git must not fall back to the outer one."""
    repo_with_file(tmp_path / "outer")
    (tmp_path / "outer" / "inner").mkdir()
    with pytest.raises(GitError) as caught:
        Git(tmp_path / "outer" / "inner").run("status")
    assert caught.value.kind == "missing"


@posix
def test_the_users_own_ssh_command_is_kept(tmp_path, monkeypatch):
    seen = tmp_path / "ssh.txt"
    program(tmp_path / "bin", "ssh", f'echo "$@" >> {seen}; exit 1')
    program(tmp_path / "bin", "my-ssh", f'echo mine >> {seen}; exit 1')
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    git = repo_with_file(tmp_path / "work")
    git.run("ls-remote", "git@example.org:x.git", check=False)
    assert "BatchMode=yes" in seen.read_text() and "mine" not in seen.read_text()
    git.run("config", "core.sshCommand", "my-ssh")
    git.run("ls-remote", "git@example.org:x.git", check=False)
    assert "mine" in seen.read_text()


# ---------------------------------------------------------------- time limits
@posix
def test_after_the_time_limit_nothing_is_left_running(tmp_path):
    child = tmp_path / "child"
    script = program(tmp_path / "bin", "slow", f"sleep 60 &\necho $! > {child}\nwait")
    begin = time.monotonic()
    with pytest.raises(GitError) as caught:
        gitcmd.execute([str(script)], env=dict(os.environ), timeout=0.4)
    assert caught.value.kind == "offline" and time.monotonic() - begin < 4
    assert _gone(int(child.read_text()))


@posix
def test_a_running_command_can_be_cancelled(tmp_path):
    script, cancel = program(tmp_path / "bin", "slow", "sleep 60"), threading.Event()
    threading.Timer(0.2, cancel.set).start()
    begin = time.monotonic()
    with pytest.raises(GitError) as caught:
        gitcmd.execute([str(script)], env=dict(os.environ), timeout=60, cancel=cancel)
    assert caught.value.kind == "cancelled" and time.monotonic() - begin < 4


def _gone(pid: int) -> bool:
    for _ in range(100):
        try:
            os.kill(pid, 0)
            stat = Path(f"/proc/{pid}/stat")
            if stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True         # ended; nobody has collected it yet
        except (ProcessLookupError, FileNotFoundError):
            return True
        time.sleep(0.02)
    return False


def test_large_input_and_output(tmp_path):
    data = os.urandom(300_000) * 3
    git = repo_with_file(tmp_path / "work")
    blob = git.text("hash-object", "-w", "--stdin", data=data)
    assert git.run("cat-file", "blob", blob).out == data


def test_git_that_is_not_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(gitcmd, "find", lambda name: None)
    with pytest.raises(GitError) as caught:
        Git(tmp_path).run("status")
    assert caught.value.kind == "no-git"


def test_a_program_in_the_current_folder_is_not_run_on_windows(tmp_path, monkeypatch):
    """shutil.which looks there first on Windows, and the folder can be the one with the downloads."""
    monkeypatch.setattr(gitcmd, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.chdir(tmp_path)
    for path, found in ((tmp_path / "git.exe", None), (Path("git.exe"), None), (tmp_path / "bin" / "git.exe", True)):
        monkeypatch.setattr(gitcmd.shutil, "which", lambda name, path=path: str(path))
        assert gitcmd.find("git") == (str(path) if found else None)


def test_a_new_mac_without_git(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(gitcmd, "find", lambda name: "/usr/bin/git")
    monkeypatch.setattr(gitcmd, "_apple_tools", lambda: False)
    assert gitcmd.git_path() is None


# ---------------------------------------------------------------- what went wrong
@pytest.mark.parametrize(("text", "kind"), [
    ("fatal: unable to access 'https://x/': Could not resolve host: x", "offline"),
    ("ssh: connect to host x port 22: Connection refused\nfatal: Could not read from remote repository.", "offline"),
    ("error: RPC failed; curl 56 Recv failure: Connection reset by peer", "offline"),
    ("fatal: could not read Username for 'https://github.com': terminal prompts disabled", "auth"),
    ("remote: Invalid username or token. Password authentication is not supported for Git operations.\n"
     "fatal: Authentication failed for 'https://github.com/a/b.git/'", "auth"),
    ("git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.", "auth"),
    ("remote: Permission to a/b.git denied to c.\nfatal: unable to access: The requested URL returned error: 403", "read-only"),
    ("remote: Write access to repository not granted.\nfatal: ... The requested URL returned error: 403", "read-only"),
    ("remote: Repository not found.\nfatal: repository 'https://github.com/a/b.git/' not found", "missing"),
    ("Host key verification failed.\nfatal: Could not read from remote repository.", "host-key"),
    ("! [rejected]        main -> main (fetch first)", "rejected"),
    ("!\tHEAD:refs/heads/main\t[remote rejected] (cannot lock ref 'refs/heads/main': is at 1 but expected 2)", "rejected"),
    ("remote: error: GH007: Your push would publish a private email address.\n ! [remote rejected] main -> main", "email"),
    ("remote: error: GH001: Large files detected.\n ! [remote rejected] main -> main (pre-receive hook declined)", "large"),
    ("fatal: Unable to create '/x/.git/index.lock': File exists.", "locked"),
    ("fatal: cannot lock ref 'refs/heads/main': Unable to create '/x/.git/refs/heads/main.lock': File exists.", "locked"),
    ("error: object file .git/objects/ab/cd is empty\nfatal: loose object abcd (stored in ...) is corrupt", "damaged"),
    ("fatal: detected dubious ownership in repository at '/x'", "ownership"),
    ("fatal: unable to access 'x': The requested URL returned error: 429", "busy"),
    ("fatal: unable to access 'x': The requested URL returned error: 503", "busy"),
    ("fatal: something nobody has seen before", "unknown"),
])
def test_classify(text, kind):
    assert gitcmd.classify(text) == kind


def test_the_reason_is_the_line_that_says_why():
    said = "From https://example.org/x\n * branch HEAD -> FETCH_HEAD\nfatal: the reason\nmore"
    assert GitError("unknown", said).reason == "fatal: the reason"
    assert GitError("unknown", "just this").reason == "just this"
    assert GitError("unknown").reason == ""


def test_every_kind_has_a_pattern_that_compiles():
    assert all(re.compile(pattern) for _, pattern in gitcmd.KINDS)
