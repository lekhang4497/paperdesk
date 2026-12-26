"""GitHub: who is signed in, creating the private repository, and whether a repository is private.

There are two ways to sign in. "gh" uses GitHub's own command line tool, which keeps the login; Paperdesk never sees the
token. "token" uses an access token from the vault. Both answer through the same functions:

    gh_status()                     {"installed", "login", "id", "error"} of the gh command
    whoami(login)                   {"login", "id"} of the account that "gh" or "token" stands for
    create_repo(name, login)        "owner/name" of a new private repository
    repo_info(owner, repo, login)   {"full_name", "private", "visibility", "archived", "push", "url"}
    is_public(url)                  what a stranger sees, for a repository on any server: True, False or None (cannot tell)

Problems are GithubError, an ActionError with a `kind`: auth, missing, exists, offline or error.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlencode, urlsplit

from . import gitcmd, vault
from .errors import ActionError
from .logs import redact

HOST = "https://github.com"
API = "https://api.github.com"
DEFAULT_REPO = "paperdesk-data"
DESCRIPTION = "Paperdesk records (private)"
TIMEOUT = 20.0
MAX_ANSWER = 5_000_000

# Pages of GitHub with the form filled in, for users without gh. The token page cannot choose the repository itself.
NEW_REPO_PAGE = f"{HOST}/new?" + urlencode({"name": DEFAULT_REPO, "visibility": "private", "description": DESCRIPTION})
NEW_TOKEN_PAGE = f"{HOST}/settings/personal-access-tokens/new?" + urlencode(
    {"name": "Paperdesk", "description": f"Sync {DEFAULT_REPO}", "contents": "write", "expires_in": 366})
SIGN_IN_COMMAND = "gh auth login --hostname github.com --git-protocol https --web"


class GithubError(ActionError):
    """GitHub or gh said no. The message is for the user, `kind` is for the code."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def parse_repo(text: str) -> tuple[str | None, str]:
    """(owner, name) from "name", "owner/name" or an address of github.com. The owner is None when it is not given."""
    short = re.sub(r"^(https?://(www\.)?github\.com/|(ssh://)?git@github\.com[:/])", "", str(text or "").strip(), flags=re.I)
    parts = re.sub(r"^([^/]+/[^/]+?)(\.git)?/?$", r"\1", short).split("/")
    owner, name = (parts[0], parts[1]) if len(parts) > 1 else (None, parts[0])
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", name) or name in (".", "..") or len(parts) > 2 \
            or (owner is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner)):
        raise ActionError(f"Write the repository as owner/name, such as jane/{DEFAULT_REPO}.")
    return owner, name


# ---------------------------------------------------------------- the gh command
def gh_status() -> dict[str, Any]:
    """{"installed": bool, "login": str | None, "id": int | None, "error": str | None}. Asks GitHub, so it takes a moment.

    `gh auth status` is no good for this: it fails when any account on any server has a problem.
    """
    if gitcmd.find("gh") is None:
        return {"installed": False, "login": None, "id": None, "error": None}
    try:
        user = whoami("gh")
    except GithubError as exc:
        return {"installed": True, "login": None, "id": None, "error": None if exc.kind == "auth" else str(exc)}
    return {"installed": True, "login": user["login"], "id": user["id"], "error": None}


def whoami(login: str = "gh") -> dict[str, Any]:
    """{"login", "id"} of the account."""
    data = _ask(login, "user")
    return {"login": str(data.get("login") or ""), "id": data.get("id")}


def create_repo(name: str, login: str = "gh") -> str:
    """Make a new private repository and return "owner/name"."""
    owner, name = parse_repo(name)
    if login == "token":
        data = _api("POST", "user/repos", {"name": name, "private": True, "has_issues": False, "has_wiki": False,
                                           "description": DESCRIPTION})
        return str(data.get("full_name") or name)
    out = _gh("repo", "create", f"{owner}/{name}" if owner else name, "--private", "--disable-issues", "--disable-wiki",
              "--description", DESCRIPTION)
    found = re.search(r"github\.com/([\w.-]+/[\w.-]+)", out)
    if found is None:
        raise GithubError("error", "GitHub did not say where the new repository is. Look on github.com, then connect it.")
    return found.group(1)


def repo_info(owner: str, repo: str, login: str = "gh") -> dict[str, Any]:
    """What matters before papers are sent there. "push" says whether this account may write. A repository that is visible to
    a whole company is "internal", and not private either."""
    data = _ask(login, f"repos/{owner}/{repo}")
    visibility = str(data.get("visibility") or ("private" if data.get("private") is True else "public"))
    return {"full_name": str(data.get("full_name") or f"{owner}/{repo}"), "visibility": visibility,
            "private": data.get("private") is True and visibility == "private", "archived": bool(data.get("archived")),
            "push": bool((data.get("permissions") or {}).get("push")), "url": f"{HOST}/{owner}/{repo}"}


def _ask(login: str, path: str) -> dict[str, Any]:
    if login == "token":
        return _api("GET", path)
    answer = _gh("api", "--hostname", "github.com", path)
    try:
        return _object(json.loads(answer))
    except ValueError:
        raise GithubError("error", "GitHub gave an answer that Paperdesk does not understand. Update gh and try again.") from None


def _gh(*args: str) -> str:
    """The output of a gh command. It never prints a token, asks nothing and says nothing about new versions."""
    program = gitcmd.find("gh")
    if program is None:
        raise GithubError("auth", "The GitHub command line tool (gh) is not installed. Get it at cli.github.com, or use a token.")
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1"}
    env.pop("GH_DEBUG", None)
    try:
        result = gitcmd.execute([program, *args], env=env, timeout=TIMEOUT * 2)
    except gitcmd.GitError as exc:
        raise GithubError("offline" if exc.kind == "offline" else "error", f"gh did not work: {exc.detail}.") from exc
    if result.code == 0:
        return result.text
    said = result.err or redact(result.text)
    if result.code == 4 or "HTTP 401" in said:
        raise GithubError("auth", f"You are not signed in to GitHub. Run this in a terminal, then try again: {SIGN_IN_COMMAND}")
    if "already exists" in said:
        raise GithubError("exists", "You already have a repository with this name.")
    if "HTTP 404" in said:
        raise GithubError("missing", "GitHub does not know this repository, or your account has no access to it.")
    if gitcmd.classify(said) == "offline" or "error connecting to" in said:
        raise GithubError("offline", "GitHub could not be reached. Check your internet connection.")
    raise GithubError("error", f"GitHub refused: {said.splitlines()[0][:300] if said else 'no reason given'}")


# ---------------------------------------------------------------- the web interface of GitHub, with a token
class _SameServer(urllib.request.HTTPRedirectHandler):
    """Follows a redirect, e.g. of a renamed repository, only on the same server: the request carries a token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201  (as in the base class)
        if urlsplit(newurl)[:2] != urlsplit(req.full_url)[:2]:
            return None
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and req.has_header("Authorization"):
            new.add_unredirected_header("Authorization", req.get_header("Authorization"))
        return new


def _api(method: str, path: str, data: dict | None = None) -> dict[str, Any]:
    token = vault.get("github")
    if not token:
        raise GithubError("auth", "There is no GitHub token yet. Enter one first.")
    request = urllib.request.Request(f"{API}/{path}", method=method, data=json.dumps(data).encode() if data else None, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "paperdesk", "Content-Type": "application/json"})
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.build_opener(_SameServer).open(request, timeout=TIMEOUT) as answer:
            return _object(json.loads(answer.read(MAX_ANSWER)))
    except urllib.error.HTTPError as exc:
        with exc:
            raise _refusal(exc.code, exc.read(20_000), creating=method == "POST") from None
    except (OSError, http.client.HTTPException) as exc:
        secure = "certificate" in str(exc).lower()      # else "check your connection" would send the user the wrong way
        raise GithubError("offline", "A secure connection to GitHub was not possible, because its certificate could not be "
                                     "checked. Check the date of this computer and its network." if secure else
                          "GitHub could not be reached. Check your internet connection.") from None
    except ValueError:
        raise GithubError("error", "GitHub gave an answer that Paperdesk does not understand. Try again later.") from None


def _refusal(code: int, body: bytes, creating: bool) -> GithubError:
    if code == 401:
        return GithubError("auth", "GitHub does not accept the token. It may have expired: make a new one and enter it here.")
    if creating and code == 422 and b"already exists" in body:
        return GithubError("exists", "You already have a repository with this name.")
    if creating and code in (403, 404):
        return GithubError("error", "This token may not create repositories. Make a private repository on github.com yourself, "
                                    "give the token access to it, and connect it.")
    if code == 404:
        return GithubError("missing", "GitHub does not know this repository, or the token has no access to it. Choose the "
                                      "repository in the settings of the token.")
    if code in (403, 429):
        return GithubError("error", "GitHub refused the request. The token may lack the permission, or there were too many "
                                    "requests; try again in an hour.")
    return GithubError("offline" if code >= 500 else "error", f"GitHub did not answer properly (error {code}). Try again later.")


def _object(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


# ---------------------------------------------------------------- can a stranger read it?
def web_address(url: str) -> str | None:
    """The http address of a git remote, without any login in it. None for a folder, or anything else without one."""
    text = str(url or "").strip()
    if not re.match(r"https?://", text, re.I):
        ssh = re.fullmatch(r"ssh://(?:[^@/\s]+@)?([\w.-]+)(?::\d+)?/(\S+)", text, re.I) \
            or re.fullmatch(r"[^@/:\s]+@([\w.-]+):/?(\S+)", text)
        if ssh is None:
            return None
        text = f"https://{ssh.group(1)}/{ssh.group(2)}"
    text = re.sub(r"^(https?://)[^/@]*@", r"\1", text, flags=re.I).rstrip("/")
    return text.removesuffix(".git")


def is_public(url: str) -> bool | None:
    """Whether anybody can read this repository: asks like `git clone` would, without a login. None when that cannot be told,
    e.g. without a network or for a folder.

    git is not used for this, because it might add a stored login and make a private repository look public.
    """
    address = web_address(url)
    if address is None:
        return None
    try:
        request = urllib.request.Request(f"{address}.git/info/refs?service=git-upload-pack",
                                         headers={"User-Agent": "git/2.40 (paperdesk)"})
        with urllib.request.urlopen(request, timeout=TIMEOUT / 2) as answer:
            return "git-upload-pack" in answer.headers.get("Content-Type", "")      # else a page that asks for a login
    except urllib.error.HTTPError as exc:
        with exc:
            return False if exc.code in (401, 403, 404) else None
    except (OSError, http.client.HTTPException, ValueError):
        return None
