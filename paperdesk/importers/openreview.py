"""Talk to OpenReview as the user: sign in, list the user's papers, fetch the notes of one paper.

    client = Client()
    client.login(email, password)           # or MfaRequired: ask for a code, then client.verify_mfa(...)
    connect(cfg, client)                    # the token goes into the vault, names and expiry into config.yaml

    client(cfg).my_submissions()            # later, until the token ends (7 days at most)
    client(cfg).fetch(forum_id)             # the normalised import of one paper

Rules that must stay:

- Password and code are sent once and kept nowhere. An attempt that failed is never repeated: OpenReview locks an account
  after five wrong codes.
- The token can do whatever the user can do on OpenReview. It is sent to OpenReview's own two addresses only: a redirect to
  another host is refused, and the header is one that urllib does not take along.
- No text of an exception contains a password, a code or the token.
- Only papers of which the user is an author. OpenReview may answer a question that it does not understand with other notes,
  so every note is checked. `tauthor` is never used: it would also return the reviews that the user wrote.
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import email.utils
import http.client
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .. import vault
from ..errors import ActionError
from ..userconfig import UserConfig
from . import notes, places
from .base import NOTE_ID, ImportProblem, forum_in, forum_url, line

log = logging.getLogger(__name__)
V2, V1 = "https://api2.openreview.net", "https://api.openreview.net"
MAX_DAYS = 7                        # OpenReview's own limit for a token
MAX_ANSWER = 64_000_000             # bytes
PAGE = 1000                         # notes per request, the most OpenReview gives
RETRIES = 3
PATIENCE = 45.0                     # seconds a page may wait for a busy server before the user is told
FIRST_STEP = "Connect your account on the Import page."
# Publications that somebody added to a profile. They are no submissions.
RECORDS = ("dblp.org/", "arxiv.org/", "orcid.org/", "openreview.net/archive/", "openreview.net/public_article/")


class OpenReviewError(ActionError):
    """OpenReview refused or did not answer. `status` is the HTTP status, 0 for no answer; `name` is OpenReview's own name for
    the error, such as "NotFoundError"."""

    def __init__(self, message: str, status: int = 0, name: str = ""):
        super().__init__(message)
        self.status, self.name = status, name


class NotSignedIn(OpenReviewError):
    """There is no token, or OpenReview does not accept it any more: the user has to connect again."""


class MfaRequired(Exception):
    """The account has two-factor sign-in. Keep `pending` in memory only, ask for a code, then call `Client.verify_mfa`.

    `methods` holds "totp" (authenticator app) and "emailOtp" when the account has them, and always "recovery" (one of the
    recovery codes). A passkey works only on OpenReview's own page.
    """

    def __init__(self, pending: str, methods: list[str], preferred: str | None):
        super().__init__("A two-factor code is needed")
        self.pending, self.methods, self.preferred = pending, methods, preferred


class _SameHost(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only on the same host, so that nothing the user sent ends up somewhere else."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):        # noqa: ANN001, ANN201
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (old.scheme, old.netloc) != (new.scheme, new.netloc) or req.get_method() != "GET":
            raise OpenReviewError("OpenReview sent Paperdesk to another address, which it does not follow. Try again later.",
                                  code, "Redirect")
        out = super().redirect_request(req, fp, code, msg, headers, newurl)
        if out is not None and req.has_header("Authorization"):
            out.add_unredirected_header("Authorization", req.get_header("Authorization"))
        return out


class Client:
    """One user at OpenReview. The token stays in memory; `connect` stores it.

    user        {"profile": "~Ada_Example1", "name": "Ada Example", "usernames": [...], "emails": [...]}, {} before the login
    expires     when the token ends, ISO time in UTC, or None
    """

    def __init__(self, token: str | None = None, user: dict | None = None, *, v2: str = V2, v1: str = V1,
                 sleep: Callable[[float], None] = time.sleep):
        self.token, self.user = token, dict(user or {})
        self.expires: str | None = None
        self._bases, self._sleep = {2: v2, 1: v1}, sleep
        self._open = urllib.request.build_opener(_SameHost()).open

    # ---- requests
    def _call(self, method: str, path: str, params: dict | None = None, body: dict | None = None, api: int = 2) -> dict:
        """One request. Only reading is repeated, and only when the server says that it is busy."""
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        url = f"{self._bases[api]}{path}" + (f"?{query}" if query else "")
        waited = 0.0
        for attempt in range(RETRIES + 1):
            try:
                return self._once(method, url, body)
            except urllib.error.HTTPError as error:
                with error:
                    wait = _wait(error, attempt)
                    if method != "GET" or wait is None or attempt == RETRIES or waited + wait > PATIENCE:
                        raise _explain(error, wait) from None
            waited += wait
            self._sleep(wait)
        raise AssertionError("not reached")

    def _once(self, method: str, url: str, body: dict | None) -> dict:
        request = urllib.request.Request(url, method=method, headers={"Accept": "application/json", "User-Agent": "paperdesk"})
        if body is not None:
            request.data = json.dumps(body).encode()
            request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with self._open(request, timeout=60) as answer:
                raw = answer.read(MAX_ANSWER + 1)
        except urllib.error.HTTPError:
            raise
        except (OSError, http.client.HTTPException) as exc:         # URLError and time-outs are OSErrors
            log.info("OpenReview could not be reached: %s", type(exc).__name__)
            secure = "certificate" in str(exc).lower()
            raise OpenReviewError("A secure connection to OpenReview was not possible. Check the date of this computer and its "
                                  "network." if secure else "OpenReview could not be reached. Check your internet connection and "
                                  "try again.") from None
        if len(raw) > MAX_ANSWER:
            raise OpenReviewError("OpenReview's answer is too large for Paperdesk.")
        try:
            found = json.loads(raw)
        except ValueError:
            found = None
        if not isinstance(found, dict):
            raise OpenReviewError("OpenReview's answer could not be understood. Try again later.", 200, "NotJson")
        return found

    # ---- signing in and out
    def login(self, email: str, password: str, days: float = MAX_DAYS) -> None:
        """Exchange the password for a token. MfaRequired when the account wants a second step."""
        seconds = int(max(0.05, min(days, MAX_DAYS)) * 86400)
        try:
            answer = self._call("POST", "/login", body={"id": email.strip(), "password": password, "expiresIn": seconds})
        except OpenReviewError as exc:
            if exc.name == "ChallengeRequiredError":
                raise OpenReviewError("OpenReview asks for a check that works only on its own page. Import with a PDF or from "
                                      "your browser instead.", exc.status, exc.name) from None
            if exc.status in (400, 401, 403, 404):
                raise OpenReviewError("OpenReview did not accept this e-mail address and password. Check both, or reset the "
                                      "password on openreview.net.", exc.status, exc.name) from None
            raise
        if answer.get("mfaPending"):
            offered = [m for m in answer.get("mfaMethods") or [] if m in ("totp", "emailOtp")]
            preferred = answer.get("preferredMethod")
            raise MfaRequired(str(answer.get("mfaPendingToken") or ""), [*offered, "recovery"],
                              preferred if preferred in offered else next(iter(offered), "recovery"))
        self._signed_in(answer, seconds)

    def request_email_code(self, pending: str) -> None:
        """Have OpenReview send a code by e-mail."""
        try:
            self._call("POST", "/mfa/challenge", body={"mfaPendingToken": pending, "method": "emailOtp"})
        except OpenReviewError as exc:
            if exc.status in (400, 401, 403):
                raise OpenReviewError("OpenReview did not send a code. The sign-in may have taken too long: start again with "
                                      "your password.", exc.status, exc.name) from None
            raise

    def verify_mfa(self, pending: str, method: str, code: str) -> None:
        """Finish the login with a code. `method` is one of MfaRequired.methods."""
        try:
            answer = self._call("POST", "/mfa/verify", body={"mfaPendingToken": pending, "method": method, "code": code.strip()})
        except OpenReviewError as exc:
            if exc.status in (400, 401, 403):
                raise OpenReviewError("OpenReview did not accept this code. Codes change every 30 seconds and work once. After "
                                      "five wrong ones OpenReview blocks new tries for 15 minutes.",
                                      exc.status, exc.name) from None
            raise
        self._signed_in(answer, MAX_DAYS * 86400)

    def _signed_in(self, answer: dict, seconds: int) -> None:
        token, user = answer.get("token"), answer.get("user")
        profile = user.get("profile") if isinstance(user, dict) else None
        if not isinstance(token, str) or not token or not isinstance(profile, dict) or not profile.get("id"):
            raise OpenReviewError("OpenReview's answer to the sign-in could not be understood. Import with a PDF or from your "
                                  "browser instead.", 200, "NoToken")
        names = [str(profile["id"]), str(profile.get("preferredId") or ""), *map(str, profile.get("usernames") or [])]
        mails = [str(user.get("id") or ""), str(profile.get("preferredEmail") or ""), *map(str, profile.get("emails") or [])]
        full = line(profile.get("fullname") or " ".join(str(profile.get(k) or "") for k in ("first", "middle", "last")))
        self.token = token
        self.user = {"profile": names[0], "name": full or notes.person(names[0]), "usernames": _unique(names, "~"),
                     "emails": _unique(mails, "@")}
        self.expires = _expiry(token) or (dt.datetime.now(dt.UTC) + dt.timedelta(seconds=seconds)).isoformat(timespec="seconds")

    def logout(self) -> None:
        """Ask OpenReview to end the token. The local copy is forgotten in any case."""
        try:
            if self.token:
                self._call("POST", "/logout", body={})
        finally:
            self.token = None

    # ---- reading
    def _notes(self, api: int = 2, **params: Any) -> list[dict]:
        """All notes for a question, page after page."""
        found: dict[str, dict] = {}
        for offset in range(0, 20 * PAGE, PAGE):
            page = self._call("GET", "/notes", {**params, "limit": PAGE, "offset": offset or None}, api=api).get("notes")
            page = [n for n in page if isinstance(n, dict) and n.get("id")] if isinstance(page, list) else []
            fresh = [n for n in page if n["id"] not in found]
            found.update((n["id"], n) for n in fresh)
            if len(page) < PAGE or not fresh:
                break
        return list(found.values())

    def my_submissions(self) -> list[dict]:
        """The papers this user is an author of, newest first, on both versions of the API:
        [{"forum", "title", "venue", "edition", "number", "submitted", "url"}]

        A venue stores its authors as ids, e-mail addresses or records with a user name, so every one is asked for. A question
        that OpenReview does not know, or an old API that is gone, only costs the papers that nothing else finds.
        """
        names, mails = self.user.get("usernames") or [], self.user.get("emails") or []
        if not names and not mails:             # a token from the environment does not say whose it is
            raise OpenReviewError("Paperdesk does not know who you are on OpenReview. Connect your account, or import a paper by "
                                  "the link of its page.", 0, "NoProfile")
        questions = [(2, "content.authorids", me) for me in (*names, *mails)]
        questions += [(2, "content.authors.username", me) for me in names]
        questions += [(1, "content.authorids", me) for me in (*names, *mails)]
        found: dict[str, dict] = {}
        answered, problem = False, None
        for api, key, me in questions:
            try:
                extra = {"details": "overwriting"} if api == 1 else {}
                page = self._notes(api, **{key: me}, **extra)
                answered = True
            except NotSignedIn:
                raise
            except OpenReviewError as exc:
                log.info("OpenReview refused a list of papers (API %s): %s %s", api, exc.status, exc.name)
                problem = exc
                continue
            for note in page:
                paper = _summary(note, {*names, *mails})
                if paper:
                    found.setdefault(paper["forum"], paper)
        if not answered and problem is not None:
            raise problem
        return sorted(found.values(), key=lambda p: p["submitted"] or "", reverse=True)

    def forum(self, forum_id: str) -> tuple[list[dict], int]:
        """(notes, version of the API) of one paper: the submission and every reply that the user may read."""
        if not NOTE_ID.fullmatch(forum_id):
            raise OpenReviewError("That is not the id of a paper on OpenReview.", 400, "BadId")
        missing = None
        for api, params in ((2, {"details": "presentation"}), (1, {})):         # venues before 2024 are only on API 1
            try:
                found = self._notes(api, forum=forum_id, **params)
            except NotSignedIn:
                raise
            except OpenReviewError as exc:
                if exc.status not in (400, 403, 404):
                    raise
                missing = exc
                continue
            if found:
                return found, api
        raise OpenReviewError("This paper was not found on OpenReview, or your account may not see it. Check the link, and that "
                              "you are connected with the account that submitted it.", missing.status if missing else 404,
                              "NotFoundError")

    def venue(self, domain: str) -> dict:
        """A venue's own names for its stages and fields, {} when it has none or they cannot be read: the usual names do then."""
        if not domain:
            return {}
        try:
            return notes.settings_of(self._call("GET", "/groups", {"id": domain}))
        except NotSignedIn:
            raise
        except OpenReviewError as exc:
            log.info("The settings of a venue could not be read: %s %s", exc.status, exc.name)
            return {}

    def fetch(self, forum_id: str) -> dict:
        """The normalised import of one paper. For a paper that was committed to a venue after ARR it has both pages: the
        reviews from ARR, the decision from the venue."""
        found = self._import(forum_id)
        if found["reviewed_in"]:
            try:
                return notes.join(self._import(found["reviewed_in"]), found)
            except NotSignedIn:
                raise
            except ActionError as exc:
                found["warnings"].append(f"The reviews at ARR could not be fetched: {exc}")
        return found

    def _import(self, forum_id: str) -> dict:
        found, api = self.forum(forum_id)
        root = next((n for n in found if n["id"] == n.get("forum")), None)
        if root is None:
            raise ImportProblem("OpenReview does not show you the submission itself, only replies to it.")
        domain = str(root.get("domain") or str(root.get("invitation") or "").split("/-/")[0])
        return notes.from_notes(found, self.venue(domain), api)


# ---------------------------------------------------------------- answers
def _unique(values: list[str], mark: str) -> list[str]:
    return list(dict.fromkeys(v for v in values if mark in v))


def _expiry(token: str) -> str | None:
    """When a token ends, read from the token itself (a JWT: its middle part is JSON)."""
    try:
        middle = token.split(".")[1]
        until = json.loads(base64.urlsafe_b64decode(middle + "=" * (-len(middle) % 4)))["exp"]
        return dt.datetime.fromtimestamp(float(until), dt.UTC).isoformat(timespec="seconds")
    except (IndexError, KeyError, TypeError, ValueError, OverflowError, OSError, binascii.Error):
        return None


def _wait(error: urllib.error.HTTPError, attempt: int) -> float | None:
    """Seconds to wait before the next try, None when another try makes no sense."""
    if error.code not in (429, 500, 502, 503, 504):
        return None
    given = (error.headers.get("Retry-After") or "").strip()
    if given.isdigit():
        return float(given)
    try:
        until = email.utils.parsedate_to_datetime(given)
        return max(0.0, (until - dt.datetime.now(dt.UTC)).total_seconds())
    except (TypeError, ValueError):
        return 2.0 ** attempt


def _explain(error: urllib.error.HTTPError, wait: float | None) -> OpenReviewError:
    """What went wrong, in words for the user. OpenReview's own message is not repeated: it can quote what was sent."""
    try:
        answer = json.loads(error.read(100_000))
        name = str(answer.get("name") or "")
    except (OSError, ValueError, AttributeError):
        name = ""
    name = name if re.fullmatch(r"\w{1,60}", name) else ""
    log.info("OpenReview answered %s %s", error.code, name)
    if name == "ChallengeRequiredError":
        return NotSignedIn(f"You are not signed in to OpenReview. {FIRST_STEP}", error.code, name)
    if name in ("TokenExpiredError", "InvalidTokenError", "UnauthorizedError") or error.code == 401:
        return NotSignedIn("Your sign-in at OpenReview has ended. Connect your account again.", error.code, name)
    if error.code == 429:
        minutes = max(1, round((wait or 60) / 60))
        return OpenReviewError(f"OpenReview is busy and asks to wait. Try again in {minutes} minute{'s' if minutes > 1 else ''}.",
                               429, name)
    if error.code >= 500:
        return OpenReviewError("OpenReview has a problem of its own at the moment. Try again later.", error.code, name)
    if error.code in (403, 404):
        return OpenReviewError("OpenReview does not show this to your account.", error.code, name)
    return OpenReviewError(f"OpenReview refused the request (error {error.code}).", error.code, name)


def _summary(note: dict, me: set[str]) -> dict | None:
    """A paper for the list, or None for something that is no submission of this user."""
    try:
        full = notes.as_v2(note) if "invitations" not in note else note
        invitation = str(full["invitations"][0])
        content = {k: v.get("value") for k, v in full["content"].items() if isinstance(v, dict)}
        authors = {str(a) for a in content.get("authorids") or []}
        authors |= {str(a.get("username")) for a in content.get("authors") or [] if isinstance(a, dict)}
        if note.get("ddate") or note["id"] != note.get("forum") or not me & authors or invitation.lower().startswith(RECORDS):
            return None
        shown = (note.get("details") or {}).get("overwriting") or []        # API 1: reviews are at the anonymous copy
        forum = str(shown[0].get("id") or note["id"]) if shown and isinstance(shown[0], dict) else str(note["id"])
        domain, text = str(note.get("domain") or invitation.split("/-/")[0]), line(content.get("venue"))
        place = places.from_domain(domain, None, text)
        return {"forum": forum, "title": line(content.get("title")) or "(no title)", "venue": place.venue,
                "edition": place.edition, "number": str(note.get("number") or ""),
                "submitted": notes.day_of(note, "cdate", "tcdate"), "url": forum_url(forum)}
    except (AttributeError, IndexError, KeyError, TypeError):
        return None


# ---------------------------------------------------------------- the connection, kept between runs
def connect(cfg: UserConfig, client: Client) -> str:
    """Keep a client that has just signed in. Returns where the token is now: "keyring" or "file"."""
    if not client.token:
        raise NotSignedIn(f"You are not signed in to OpenReview. {FIRST_STEP}")
    place = vault.put("openreview", client.token)
    cfg.data["openreview"] = {**client.user, "expires": client.expires}
    cfg.save()
    return place


def disconnect(cfg: UserConfig) -> None:
    """End the token at OpenReview and forget it here. Without a connection it is only forgotten; it ends by itself."""
    try:
        token = vault.get("openreview")
        if token and not _has_ended(cfg):
            Client(token).logout()
    except ActionError as exc:
        log.info("Signing out at OpenReview did not work: %s", type(exc).__name__)
    vault.remove("openreview")
    cfg.data["openreview"] = {"name": "", "profile": "", "usernames": [], "emails": [], "expires": None}
    cfg.save()


def _has_ended(cfg: UserConfig) -> bool:
    try:
        until = dt.datetime.fromisoformat(str(cfg.data["openreview"].get("expires") or ""))
        return until <= dt.datetime.now(until.tzinfo)
    except ValueError:
        return False


def status(cfg: UserConfig) -> dict:
    """For the pages: {"connected", "expired", "name", "profile", "expires", "where"}. Does not open the keyring."""
    where, data = vault.where("openreview"), cfg.data["openreview"]
    ended = where != "environment" and _has_ended(cfg)
    return {"connected": bool(where) and not ended, "expired": bool(where) and ended, "name": data.get("name") or "",
            "profile": data.get("profile") or "", "expires": data.get("expires"), "where": where or ""}


def client(cfg: UserConfig) -> Client:
    """The connected user. NotSignedIn when there is none or the token has ended."""
    now = status(cfg)
    token = vault.get("openreview") if now["connected"] else None
    if not token:
        raise NotSignedIn("Your sign-in at OpenReview has ended. Connect your account again." if now["expired"] else
                          f"You are not signed in to OpenReview. {FIRST_STEP}")
    out = Client(token, {k: cfg.data["openreview"].get(k) for k in ("profile", "name", "usernames", "emails")})
    out.expires = now["expires"]
    return out


def forum_to_check(sub: dict) -> str | None:
    """The page that has the news about a submission: after a commitment that of the venue, which `fetch` joins with ARR's."""
    return forum_in((sub.get("commitment") or {}).get("url")) or forum_in(sub.get("url"))
