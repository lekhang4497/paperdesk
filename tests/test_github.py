"""GitHub, with a fake `gh` and a small web server in the place of api.github.com. Nothing leaves this computer."""
from __future__ import annotations

import http.server
import json
import os
import threading
from pathlib import Path

import pytest
from test_sync_git import posix, program, server  # noqa: F401  (`server` is a fixture)

from paperdesk import gitcmd, github, vault
from paperdesk.errors import ActionError
from paperdesk.github import GithubError

TOKEN = "dummy-token-1"
USER = {"login": "jane", "id": 4711}
REPO = {"full_name": "jane/paperdesk-data", "private": True, "visibility": "private", "archived": False,
        "permissions": {"push": True}, "owner": {"type": "User"}}


# ---------------------------------------------------------------- addresses
@pytest.mark.parametrize(("text", "expected"), [
    ("paperdesk-data", (None, "paperdesk-data")),
    ("jane/paperdesk-data", ("jane", "paperdesk-data")),
    (" https://github.com/jane/my.papers.git ", ("jane", "my.papers")),
    ("https://www.github.com/jane/papers/", ("jane", "papers")),
    ("git@github.com:jane/papers.git", ("jane", "papers")),
])
def test_parse_repo(text, expected):
    assert github.parse_repo(text) == expected


@pytest.mark.parametrize("text", ["", "a/b/c", "jane/..", "jane/x y", "-x/y", "jane/", "https://gitlab.com/a/b", "a;b", "x\ny"])
def test_parse_repo_refuses(text):
    with pytest.raises(ActionError, match="owner/name"):
        github.parse_repo(text)


@pytest.mark.parametrize(("url", "expected"), [
    ("https://github.com/jane/papers.git", "https://github.com/jane/papers"),
    ("https://me:secret@example.org/x.git", "https://example.org/x"),
    ("http://127.0.0.1:3000/me/x", "http://127.0.0.1:3000/me/x"),
    ("git@example.org:me/x.git", "https://example.org/me/x"),
    ("ssh://git@example.org:2222/me/x.git", "https://example.org/me/x"),
    ("/srv/papers.git", None), ("file:///srv/x.git", None), ("D:\\papers.git", None), ("", None),
])
def test_web_address(url, expected):
    assert github.web_address(url) == expected


def test_the_prefilled_pages_ask_for_a_private_repository_and_little_else():
    assert "visibility=private" in github.NEW_REPO_PAGE and "name=paperdesk-data" in github.NEW_REPO_PAGE
    assert "contents=write" in github.NEW_TOKEN_PAGE and "administration" not in github.NEW_TOKEN_PAGE


# ---------------------------------------------------------------- the gh command
@pytest.fixture
def gh(tmp_path, monkeypatch):
    """gh(answers) puts a fake gh on PATH: {words of the command: (exit code, output)}. It notes how it was called."""
    calls = tmp_path / "gh-calls.txt"

    def make(answers: dict[str, tuple[int, str]]) -> Path:
        cases = "\n".join(f'"{words}"*) cat <<\'END\' {">&2" if code else ""}\n{text}\nEND\nexit {code};;'
                          for words, (code, text) in answers.items())
        note = f'echo "$* prompt=$GH_PROMPT_DISABLED" >> "{calls}"'
        program(tmp_path / "bin", "gh", f'{note}\ncase "$*" in\n{cases}\n*) exit 99;;\nesac')
        return calls
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    return make


@posix
def test_who_is_signed_in(gh):
    calls = gh({"api --hostname github.com user": (0, json.dumps(USER))})
    assert github.gh_status() == {"installed": True, "login": "jane", "id": 4711, "error": None}
    assert "prompt=1" in calls.read_text()


@posix
def test_not_signed_in_is_not_an_error(gh):
    gh({"api": (4, "To get started with GitHub CLI, please run:  gh auth login")})
    assert github.gh_status() == {"installed": True, "login": None, "id": None, "error": None}
    with pytest.raises(GithubError, match="gh auth login --hostname") as caught:
        github.whoami("gh")
    assert caught.value.kind == "auth"


@posix
def test_gh_without_a_network(gh):
    gh({"api": (1, "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com")})
    status = github.gh_status()
    assert status["login"] is None and "could not be reached" in status["error"]


def test_gh_is_not_installed(monkeypatch):
    monkeypatch.setattr(gitcmd, "find", lambda name: None)
    assert github.gh_status() == {"installed": False, "login": None, "id": None, "error": None}


@posix
def test_create_a_private_repository(gh):
    calls = gh({"repo create": (0, "https://github.com/jane/paperdesk-data")})
    assert github.create_repo("jane/paperdesk-data") == "jane/paperdesk-data"
    said = calls.read_text()
    assert "--private" in said and "--public" not in said and "--source" not in said


@posix
def test_a_name_that_is_taken(gh):
    gh({"repo create": (1, "GraphQL: Name already exists on this account (createRepository)")})
    with pytest.raises(GithubError) as caught:
        github.create_repo("paperdesk-data")
    assert caught.value.kind == "exists"


@posix
@pytest.mark.parametrize(("change", "expected"), [
    ({}, {"private": True, "archived": False, "push": True, "visibility": "private"}),
    ({"private": False, "visibility": "public"}, {"private": False, "visibility": "public"}),
    ({"private": True, "visibility": "internal"}, {"private": False, "visibility": "internal"}),
    ({"private": False, "visibility": None}, {"private": False, "visibility": "public"}),
    ({"archived": True}, {"archived": True}),
    ({"permissions": {"push": False}}, {"push": False}),
    ({"permissions": None}, {"push": False}),
])
def test_repo_info(gh, change, expected):
    gh({"api --hostname github.com repos/jane/paperdesk-data": (0, json.dumps({**REPO, **change}))})
    assert github.repo_info("jane", "paperdesk-data", "gh").items() >= expected.items()


@posix
def test_repo_that_is_not_there(gh):
    gh({"api": (1, 'gh: Not Found (HTTP 404)')})
    with pytest.raises(GithubError) as caught:
        github.repo_info("jane", "nothing", "gh")
    assert caught.value.kind == "missing"


# ---------------------------------------------------------------- with a token
class Api:
    """answers: {"GET /user": (status, object)}; seen: [(line, Authorization header, body)]"""

    def __init__(self):
        self.answers: dict[str, tuple[int, object]] = {}
        self.seen: list[tuple[str, str | None, bytes]] = []
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                line = f"{self.command} {self.path}"
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                api.seen.append((line, self.headers.get("Authorization"), body))
                status, data = api.answers.get(line, (404, {"message": "Not Found"}))
                self.send_response(status)
                if status in (301, 302, 307):
                    self.send_header("Location", str(data))
                payload = json.dumps(data).encode()
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            do_POST = do_GET
        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}"

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def api(monkeypatch):
    running = Api()
    monkeypatch.setattr(github, "API", running.url)
    monkeypatch.setenv("PAPERDESK_GITHUB_TOKEN", TOKEN)
    yield running
    running.close()


def test_the_same_answers_with_a_token(api):
    api.answers = {"GET /user": (200, USER), "GET /repos/jane/paperdesk-data": (200, REPO),
                   "POST /user/repos": (201, REPO)}
    assert github.whoami("token") == USER
    assert github.repo_info("jane", "paperdesk-data", "token")["private"] is True
    assert github.create_repo("jane/paperdesk-data", "token") == "jane/paperdesk-data"
    assert {auth for _, auth, _ in api.seen} == {f"Bearer {TOKEN}"}
    assert json.loads(api.seen[-1][2])["private"] is True


@pytest.mark.parametrize(("status", "kind", "text"), [
    (401, "auth", "does not accept the token"), (404, "missing", "no access to it"), (403, "error", "lack the permission"),
    (429, "error", "too many"), (503, "offline", "error 503"),
])
def test_refusals(api, status, kind, text):
    api.answers = {"GET /repos/jane/x": (status, {"message": TOKEN})}
    with pytest.raises(GithubError, match=text) as caught:
        github.repo_info("jane", "x", "token")
    assert caught.value.kind == kind and TOKEN not in str(caught.value)


def test_a_token_that_may_not_create_repositories(api):
    api.answers = {"POST /user/repos": (403, {"message": "Resource not accessible by personal access token"})}
    with pytest.raises(GithubError, match="Make a private repository on github.com yourself"):
        github.create_repo("paperdesk-data", "token")
    api.answers = {"POST /user/repos": (422, {"errors": [{"message": "name already exists on this account"}]})}
    with pytest.raises(GithubError) as caught:
        github.create_repo("paperdesk-data", "token")
    assert caught.value.kind == "exists"


def test_a_renamed_repository_is_followed_with_the_token(api):
    api.answers = {"GET /repos/jane/old": (301, f"{api.url}/repositories/1"), "GET /repositories/1": (200, REPO)}
    assert github.repo_info("jane", "old", "token")["full_name"] == "jane/paperdesk-data"
    assert api.seen[-1][1] == f"Bearer {TOKEN}"


def test_the_token_does_not_follow_a_redirect_to_another_server(api):
    other = Api()
    try:
        other.answers = {"GET /user": (200, USER)}
        api.answers = {"GET /user": (302, f"{other.url}/user")}
        with pytest.raises(GithubError):
            github.whoami("token")
        assert other.seen == []
    finally:
        other.close()


def test_no_token_and_no_network(api, monkeypatch):
    monkeypatch.setattr(github, "API", "http://127.0.0.1:9")
    with pytest.raises(GithubError) as caught:
        github.whoami("token")
    assert caught.value.kind == "offline"
    monkeypatch.delenv("PAPERDESK_GITHUB_TOKEN")
    with pytest.raises(GithubError, match="no GitHub token"):
        github.whoami("token")
    assert vault.where("github") is None


# ---------------------------------------------------------------- can a stranger read it?
def test_is_public(server, tmp_path):  # noqa: F811
    server.repo("papers.git")
    assert github.is_public(f"{server.url}/papers.git") is True
    server.token = "dummy"
    assert github.is_public(f"{server.url}/papers") is False
    server.token, server.refuse = None, (404, "not found")
    assert github.is_public(f"{server.url}/papers") is False
    server.refuse = (500, "broken")
    assert github.is_public(f"{server.url}/papers") is None
    server.refuse = (200, "<html>Sign in</html>")           # a page that asks for a login
    assert github.is_public(f"{server.url}/papers") is False


@pytest.mark.parametrize("url", ["http://127.0.0.1:9/x.git", "/srv/x.git", "https://no-such-host.invalid/x", "http://[bad/x"])
def test_is_public_cannot_tell(url):
    assert github.is_public(url) is None
