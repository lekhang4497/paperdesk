"""The OpenReview client against a small copy of the API on this computer. No test reaches the real site."""
from __future__ import annotations

import base64
import copy
import datetime as dt
import email.utils
import json
import logging
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_import_notes import answer, sample

from paperdesk import vault
from paperdesk.errors import ActionError
from paperdesk.importers import openreview as api

PASSWORD, CODE = "correct horse battery", "123456"
PROFILE = {"id": "~Ada_Example1", "fullname": "Ada Example", "preferredEmail": "ada@example.org", "emails": ["ada@example.org"],
           "usernames": ["~Ada_Example1", "~Ada_Sample1"]}
WEEK = 7 * 86400


def jwt(seconds: float = WEEK, mark: str = "one") -> str:
    """A token as OpenReview gives it: its middle part says when it ends."""
    until = dt.datetime.now(dt.UTC).timestamp() + seconds
    middle = base64.urlsafe_b64encode(json.dumps({"exp": until, "mark": mark}).encode()).decode().rstrip("=")
    return f"head.{middle}.signature-of-{mark}"


class Site:
    """The two versions of the API and, as `other`, a host that must never hear anything.

    `asked` lists every request as (server, method, path, query or body, authorization). `script` holds answers to give first:
    (status, body, headers), each once.
    """

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str, dict, str | None]] = []
        self.script: list[tuple[int, object, dict]] = []
        self.forums = {2: {}, 1: {}}
        self.groups: dict[str, dict] = {}
        self.token, self.mfa = jwt(), False
        self.page = 1000
        self.servers = {name: self._serve(name) for name in ("v2", "v1", "other")}
        self.v2, self.v1, self.other = (f"http://127.0.0.1:{self.servers[n].server_port}" for n in ("v2", "v1", "other"))

    def add(self, name: str, version: int = 2) -> str:
        """Publish a sample; returns its forum id."""
        found = answer(name)["notes"]
        self.forums[version][found[0]["id"]] = found
        if name != "api1":
            self.groups[found[0]["domain"]] = answer(f"{name}.group")
        return found[0]["id"]

    def client(self, token: str | None = None, **more) -> api.Client:
        self.slept: list[float] = []
        user = {"profile": "~Ada_Example1", "usernames": ["~Ada_Example1", "~Ada_Sample1"], "emails": ["ada@example.org"]}
        return api.Client(token or self.token, user, v2=self.v2, v1=self.v1, sleep=self.slept.append, **more)

    def paths(self) -> list[str]:
        return [path for _, _, path, _, _ in self.asked]

    def close(self) -> None:
        for server in self.servers.values():
            server.shutdown()
            server.server_close()

    # ---- the server's side
    def _serve(self, name: str) -> ThreadingHTTPServer:
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:           # noqa: N802
                parts = urllib.parse.urlsplit(self.path)
                self.reply("GET", parts.path, dict(urllib.parse.parse_qsl(parts.query)))

            def do_POST(self) -> None:          # noqa: N802
                self.reply("POST", self.path, json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}"))

            def reply(self, method: str, path: str, asked: dict) -> None:
                site.asked.append((name, method, path, asked, self.headers.get("Authorization")))
                scripted = site.script.pop(0) if site.script else None
                status, body, headers = scripted or site.answer(name, method, path, asked, self.headers)
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        return server

    def answer(self, name: str, method: str, path: str, asked: dict, headers) -> tuple[int, object, dict]:
        def error(status: int, kind: str) -> tuple[int, object, dict]:
            return status, {"name": kind, "message": f"{kind}: you sent {json.dumps(asked)}", "status": status}, {}
        signed_in = {"token": self.token, "user": {"id": "ada@example.org", "profile": PROFILE}}
        if path == "/login":
            if asked["password"] != PASSWORD:
                return error(400, "Error")
            pending = {"mfaPending": True, "mfaPendingToken": "PENDING", "mfaMethods": ["totp", "emailOtp", "passkey"],
                       "preferredMethod": "emailOtp"}
            return 200, pending if self.mfa else signed_in, {}
        if path == "/mfa/challenge":
            return (200, {}, {}) if asked["mfaPendingToken"] == "PENDING" else error(400, "Error")
        if path == "/mfa/verify":
            return (200, signed_in, {}) if (asked["mfaPendingToken"], asked["code"]) == ("PENDING", CODE) else error(400, "Error")
        if path == "/groups":                                       # open to everybody
            return 200, self.groups.get(asked["id"], {"groups": []}), {}
        given = headers.get("Authorization")
        if not given:
            return error(403, "ChallengeRequiredError")
        if given != f"Bearer {self.token}":
            return error(401, "TokenExpiredError")
        if path == "/logout":
            return 200, {}, {}
        assert path == "/notes", path
        forums = self.forums[2 if name == "v2" else 1]
        if "forum" in asked:
            found = forums.get(asked["forum"])
            if found is None:
                return error(404, "NotFoundError")
        else:
            found = [notes[0] for notes in forums.values() if self._asks_for(notes[0], asked)]
        start = int(asked.get("offset") or 0)
        return 200, {"notes": found[start:start + self.page], "count": len(found)}, {}

    @staticmethod
    def _asks_for(note: dict, asked: dict) -> bool:
        content = note["content"]
        ids = content.get("authorids", [])
        ids = ids.get("value", []) if isinstance(ids, dict) else ids
        authors = content.get("authors", {})
        authors = authors.get("value", []) if isinstance(authors, dict) else []
        return asked.get("content.authorids") in ids or any(
            isinstance(a, dict) and a["username"] == asked.get("content.authors.username") for a in authors)


@pytest.fixture
def site():
    out = Site()
    yield out
    out.close()


# ---------------------------------------------------------------- signing in
def test_login(site):
    client = site.client()
    client.token, client.user = None, {}
    client.login(" ada@example.org ", PASSWORD)
    assert client.token == site.token
    assert client.user == {"profile": "~Ada_Example1", "name": "Ada Example", "usernames": ["~Ada_Example1", "~Ada_Sample1"],
                           "emails": ["ada@example.org"]}
    until = dt.datetime.fromisoformat(client.expires) - dt.datetime.now(dt.UTC)
    assert abs(until.total_seconds() - WEEK) < 60
    assert site.asked[0][2:4] == ("/login", {"id": "ada@example.org", "password": PASSWORD, "expiresIn": WEEK})


def test_a_shorter_sign_in(site):
    site.token = "not-a-jwt-token"                              # then the time that was asked for counts
    client = api.Client(v2=site.v2, v1=site.v1)
    client.login("ada@example.org", PASSWORD, days=1)
    assert site.asked[0][3]["expiresIn"] == 86400
    assert abs((dt.datetime.fromisoformat(client.expires) - dt.datetime.now(dt.UTC)).total_seconds() - 86400) < 60
    client.login("ada@example.org", PASSWORD, days=90)
    assert site.asked[1][3]["expiresIn"] == WEEK


def test_a_wrong_password_is_tried_once_and_not_repeated_in_the_message(site, caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(api.OpenReviewError, match="did not accept this e-mail address and password") as caught:
        api.Client(v2=site.v2, v1=site.v1).login("ada@example.org", "wrong-secret")
    assert len(site.asked) == 1 and not isinstance(caught.value, api.NotSignedIn)
    assert "wrong-secret" not in caplog.text + repr(caught.value) and caught.value.__cause__ is None


@pytest.mark.parametrize("status", [429, 503])
def test_a_login_is_never_repeated(site, status):
    site.script = [(status, {}, {"Retry-After": "1"})]
    client = site.client()
    with pytest.raises(api.OpenReviewError, match="busy|problem of its own"):
        client.login("ada@example.org", PASSWORD)
    assert len(site.asked) == 1 and site.slept == []


def test_two_factor_with_an_authenticator(site):
    site.mfa = True
    client = api.Client(v2=site.v2, v1=site.v1)
    with pytest.raises(api.MfaRequired) as step:
        client.login("ada@example.org", PASSWORD)
    assert (step.value.pending, step.value.methods, step.value.preferred) == ("PENDING", ["totp", "emailOtp", "recovery"],
                                                                              "emailOtp")
    assert client.token is None and "PENDING" not in str(step.value)
    with pytest.raises(api.OpenReviewError, match="did not accept this code") as caught:
        client.verify_mfa("PENDING", "totp", "999999")
    assert "999999" not in str(caught.value) and site.paths().count("/mfa/verify") == 1
    client.verify_mfa("PENDING", "totp", f" {CODE} ")
    assert client.token == site.token and client.user["name"] == "Ada Example"
    assert site.asked[-1][3] == {"mfaPendingToken": "PENDING", "method": "totp", "code": CODE}


def test_two_factor_with_a_code_by_e_mail(site):
    client = api.Client(v2=site.v2, v1=site.v1)
    client.request_email_code("PENDING")
    assert site.asked[-1][2:4] == ("/mfa/challenge", {"mfaPendingToken": "PENDING", "method": "emailOtp"})
    client.verify_mfa("PENDING", "emailOtp", CODE)
    assert client.token == site.token
    with pytest.raises(api.OpenReviewError, match="start again with your password"):
        client.request_email_code("TOO-OLD")


def test_an_account_with_only_a_passkey_can_use_a_recovery_code(site):
    pending = {"mfaPending": True, "mfaPendingToken": "P", "mfaMethods": ["passkey"], "preferredMethod": "passkey"}
    site.script = [(200, pending, {})]
    with pytest.raises(api.MfaRequired) as step:
        site.client().login("ada@example.org", PASSWORD)
    assert (step.value.methods, step.value.preferred) == (["recovery"], "recovery")


@pytest.mark.parametrize("body", [{}, {"token": "abc"}, {"token": 5, "user": {}}, {"token": "abc", "user": {"profile": None}}])
def test_an_answer_that_is_no_sign_in(site, body):
    site.script = [(200, body, {})]
    with pytest.raises(api.OpenReviewError, match="could not be understood"):
        site.client().login("ada@example.org", PASSWORD)


# ---------------------------------------------------------------- reading
def test_fetch(site):
    forum = site.add("arr")
    found = site.client().fetch(forum)
    assert {**found, "fetched": ""} == {**sample("arr"), "fetched": ""}
    assert [(server, path) for server, _, path, _, _ in site.asked] == [("v2", "/notes"), ("v2", "/groups")]
    assert site.asked[0][3] == {"forum": forum, "details": "presentation", "limit": "1000"}


def test_a_token_that_has_ended(site):
    forum = site.add("arr")
    for action in (lambda c: c.fetch(forum), lambda c: c.my_submissions()):
        with pytest.raises(api.NotSignedIn, match="has ended. Connect your account again"):
            action(site.client(token="old-token"))


def test_the_check_for_visitors_means_not_signed_in(site):
    client = site.client()
    client.token = None
    with pytest.raises(api.NotSignedIn, match="You are not signed in") as caught:
        client.fetch(site.add("arr"))
    assert caught.value.name == "ChallengeRequiredError" and len(site.asked) == 1       # nothing to retry or to solve


def test_a_busy_server_is_asked_again_when_it_says(site):
    forum = site.add("iclr")
    in_three = email.utils.format_datetime(dt.datetime.now(dt.UTC) + dt.timedelta(seconds=3), usegmt=True)
    site.script = [(429, {"name": "RateLimitError"}, {"Retry-After": "7"}), (429, {}, {"Retry-After": in_three}), (503, b"", {})]
    client = site.client()
    assert len(client.fetch(forum)["reviews"]) == 3
    assert site.slept[0] == 7 and 1 < site.slept[1] <= 3 and site.slept[2] == 4


def test_nobody_waits_for_ever(site):
    forum = site.add("iclr")
    site.script = [(429, {}, {"Retry-After": "600"})]
    client = site.client()
    with pytest.raises(api.OpenReviewError, match="busy and asks to wait. Try again in 10 minutes"):
        client.fetch(forum)
    assert site.slept == [] and len(site.asked) == 1
    site.script = [(500, b"oops", {})] * 9
    with pytest.raises(api.OpenReviewError, match="problem of its own"):
        client.forum(forum)
    assert len(site.asked) == 5                                 # the first try and three more


def test_a_redirect_to_another_host_is_refused(site):
    """Otherwise the token would go along."""
    site.script = [(302, b"", {"Location": f"{site.other}/notes?forum=x"})]
    with pytest.raises(api.OpenReviewError, match="another address, which it does not follow"):
        site.client().forum("LanTern001")
    site.script = [(307, b"", {"Location": f"{site.other}/login"})]
    with pytest.raises(api.OpenReviewError, match="another address"):
        site.client().login("ada@example.org", PASSWORD)
    assert not [entry for entry in site.asked if entry[0] == "other"]


def test_a_redirect_on_the_same_host_is_followed(site):
    forum = site.add("arr")
    site.script = [(302, b"", {"Location": f"{site.v2}/notes?forum={forum}"})]
    found, version = site.client().forum(forum)
    assert len(found) == 8 and version == 2 and site.asked[1][4] == f"Bearer {site.token}"


def test_long_discussions_come_in_pages(site, monkeypatch):
    monkeypatch.setattr(api, "PAGE", 3)
    site.page = 3
    found, _ = site.client().forum(site.add("arr"))
    assert [n["id"] for n in found] == [n["id"] for n in answer("arr")["notes"]]
    assert [entry[3].get("offset") for entry in site.asked] == [None, "3", "6"]


def test_a_server_that_ignores_the_offset_does_not_loop(site, monkeypatch):
    monkeypatch.setattr(api, "PAGE", 3)
    first = {"notes": answer("arr")["notes"][:3]}
    site.script = [(200, first, {})] * 5
    assert len(site.client().forum("LanTern001")[0]) == 3 and len(site.asked) == 2


def test_old_venues_are_on_api_1(site):
    forum = site.add("api1", 1)
    found = site.client().fetch(forum)
    assert found["venue"] == "ICLR" and found["edition"] == "2022" and len(found["reviews"]) == 2
    assert [entry[0] for entry in site.asked] == ["v2", "v1", "v2"]             # 404, the notes, the venue
    assert site.asked[1][4] == f"Bearer {site.token}"                           # the same token serves both


def test_a_paper_that_is_nowhere(site):
    with pytest.raises(api.OpenReviewError, match="not found on OpenReview, or your account may not see it"):
        site.client().fetch("NoSuch0001")
    with pytest.raises(api.OpenReviewError, match="not the id of a paper"):
        site.client().fetch("../groups")
    assert len(site.asked) == 2


def test_a_commitment_is_joined_with_its_arr_paper(site):
    site.add("arr")
    found = site.client().fetch(site.add("commitment"))
    assert found["forum"] == "LanTern001" and len(found["reviews"]) == 3
    assert found["commitment"]["venue"] == "ACL 2027" and found["decision"]["track"] == "Main Conference"


def test_a_commitment_whose_arr_paper_cannot_be_read(site):
    found = site.client().fetch(site.add("commitment"))
    assert found["forum"] == "LanCommit1" and "reviews at ARR could not be fetched" in found["warnings"][0]


def test_my_submissions(site):
    """Asked for by every name and address of the user, on both versions, without what is no submission of the user."""
    for name in ("arr", "iclr", "neurips"):
        site.add(name)
    site.add("api1", 1)
    record = copy.deepcopy(answer("arr")["notes"][0]) | {"id": "dBlp000001", "forum": "dBlp000001"}
    record["invitations"] = ["DBLP.org/-/Record"]
    deleted = copy.deepcopy(answer("arr")["notes"][0]) | {"id": "dEleted001", "forum": "dEleted001", "ddate": 5}
    site.forums[2] |= {"dBlp000001": [record], "dEleted001": [deleted]}
    found = site.client().my_submissions()
    assert [p["forum"] for p in found] == ["LanTern001", "TiDePool07", "MoSaicNips", "TiDeOld022"]              # newest first
    assert found[0] == {"forum": "LanTern001", "title": "Lantern: Small Lights for Reading Long Documents", "venue": "ARR",
                        "edition": "October 2026", "number": "1234", "submitted": "2026-10-11",
                        "url": "https://openreview.net/forum?id=LanTern001"}
    asked = [tuple(sorted(entry[3])) for entry in site.asked]
    assert not any("tauthor" in keys for keys in asked)


def test_papers_of_other_people_are_dropped(site):
    """An API that does not know a question may answer with everything."""
    others = [note for name in ("iclr", "unknown") for note in answer(name)["notes"]]
    site.script = [(200, {"notes": others}, {})] * 8
    assert [p["forum"] for p in site.client().my_submissions()] == ["TiDePool07"]


def test_the_list_survives_an_api_that_refuses(site):
    site.add("arr")
    client = site.client()
    site.script = [(400, {"name": "Error"}, {})] * 3            # the first questions, on version 2
    site.forums[2]["LanTern001"][0]["content"]["authors"] = {"value": [{"fullname": "Ada", "username": "~Ada_Example1"}]}
    assert [p["forum"] for p in client.my_submissions()] == ["LanTern001"]
    site.script = [(400, {"name": "Error"}, {})] * 30           # more than there are questions: a lost connection is retried
    with pytest.raises(api.OpenReviewError, match="refused the request"):
        client.my_submissions()


def test_api_1_names_the_anonymous_copy(site):
    """Reviews are below the copy without names, so that is the page to import."""
    forum = site.add("api1", 1)
    original = copy.deepcopy(site.forums[1].pop(forum)[0])
    original |= {"id": "oRiginal01", "forum": "oRiginal01", "details": {"overwriting": [{"id": forum}]}}
    site.forums[1]["oRiginal01"] = [original]
    assert [p["forum"] for p in site.client().my_submissions()] == [forum]


@pytest.mark.parametrize("body", [b"<html>", b"[1]", b'{"notes": 5}', b'{"notes": [1, {"id": null}]}'])
def test_answers_that_make_no_sense(site, body):
    site.script = [(200, body, {})] * 2
    with pytest.raises(api.OpenReviewError):
        site.client().fetch("LanTern001")


def test_no_network(site):
    client = site.client()
    site.close()
    with pytest.raises(api.OpenReviewError, match="could not be reached. Check your internet connection"):
        client.fetch("LanTern001")
    site.servers = {}


# ---------------------------------------------------------------- the connection
def at_site(site, monkeypatch) -> None:
    monkeypatch.setattr(api.Client, "__init__", _with_bases(api.Client.__init__, site))


def _with_bases(init, site):
    def patched(self, token=None, user=None, **more):
        init(self, token, user, **{"v2": site.v2, "v1": site.v1, **more})
    return patched


def test_connect_and_disconnect(site, cfg, monkeypatch):
    at_site(site, monkeypatch)
    assert not api.status(cfg)["connected"]
    with pytest.raises(api.NotSignedIn, match="not signed in"):
        api.client(cfg)
    client = api.Client()
    client.login("ada@example.org", PASSWORD)
    assert api.connect(cfg, client) == "file"
    cfg = type(cfg).load()                                      # after a restart
    assert api.status(cfg)["connected"]
    now = api.status(cfg)
    assert (now["connected"], now["expired"], now["name"], now["profile"], now["where"]) == (
        True, False, "Ada Example", "~Ada_Example1", "file")
    site.add("arr")
    assert [p["forum"] for p in api.client(cfg).my_submissions()] == ["LanTern001"]
    assert site.token not in cfg.path.read_text(encoding="utf-8") and PASSWORD not in "".join(
        path.read_text(encoding="utf-8") for path in cfg.path.parent.iterdir() if path.is_file())

    api.disconnect(cfg)
    assert site.paths()[-1] == "/logout" and site.asked[-1][4] == f"Bearer {site.token}"
    assert vault.get("openreview") is None and not api.status(type(cfg).load())["connected"]
    assert cfg.data["openreview"]["name"] == ""
    api.disconnect(cfg)                                         # twice does no harm


def test_disconnect_without_a_network(site, cfg, monkeypatch):
    at_site(site, monkeypatch)
    client = api.Client()
    client.login("ada@example.org", PASSWORD)
    api.connect(cfg, client)
    site.close()
    site.servers = {}
    api.disconnect(cfg)
    assert vault.get("openreview") is None and not api.status(cfg)["connected"]


def test_an_expired_connection_is_not_used(site, cfg, monkeypatch):
    at_site(site, monkeypatch)
    site.token = jwt(seconds=-60)
    client = api.Client()
    client.login("ada@example.org", PASSWORD)
    api.connect(cfg, client)
    now = api.status(cfg)
    assert (now["connected"], now["expired"], now["name"]) == (False, True, "Ada Example")
    with pytest.raises(api.NotSignedIn, match="has ended"):
        api.client(cfg)
    asked = len(site.asked)
    api.disconnect(cfg)
    assert len(site.asked) == asked                             # nothing to sign out from


def test_a_token_from_the_environment(site, cfg, monkeypatch):
    at_site(site, monkeypatch)
    monkeypatch.setenv("PAPERDESK_OPENREVIEW_TOKEN", site.token)
    assert api.status(cfg)["where"] == "environment" and api.status(cfg)["connected"]
    assert len(api.client(cfg).fetch(site.add("iclr"))["reviews"]) == 3
    with pytest.raises(ActionError, match="does not know who you are"):
        api.client(cfg).my_submissions()


def test_secrets_stay_out_of_logs_and_messages(site, cfg, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    at_site(site, monkeypatch)
    site.mfa = True
    said, actions = [], (lambda: api.Client().login("ada@example.org", PASSWORD),
                         lambda: api.Client().login("ada@example.org", "wrong-secret"),
                         lambda: api.Client().verify_mfa("PENDING", "totp", "999999"),
                         lambda: api.Client("sEcretToken").fetch("LanTern001"))
    for action in actions:
        with pytest.raises((ActionError, api.MfaRequired)) as caught:
            action()
        said.append(repr(caught.value) + str(caught.value))
    text = caplog.text + "".join(said)
    assert not [secret for secret in (PASSWORD, "wrong-secret", "PENDING", "999999", "sEcretToken") if secret in text]


def test_the_page_with_the_news(site):
    sub = {"url": "https://openreview.net/forum?id=LanTern001", "commitment": {}}
    assert api.forum_to_check(sub) == "LanTern001"
    sub["commitment"] = {"venue": "ACL 2027", "url": "https://openreview.net/forum?id=LanCommit1"}
    assert api.forum_to_check(sub) == "LanCommit1"
    assert api.forum_to_check({"url": "https://example.org/paper", "commitment": {}}) is None
