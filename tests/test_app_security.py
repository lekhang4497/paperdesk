"""What other web pages, other computers and prepared records cannot do."""
from __future__ import annotations

import logging
import mimetypes
import re
from base64 import b64encode
from pathlib import Path

import pytest

import paperdesk
from paperdesk import logs, store
from paperdesk.web import security
from paperdesk.web.security import is_local_address
from paperdesk.workspace import Workspace

PAGES = ["/", "/deadlines", "/venues", "/papers/lantern", "/settings", "/import"]
TEMPLATES = sorted((Path(paperdesk.__file__).parent / "templates").rglob("*.html"))


# ---------------------------------------------------------------- hosts
@pytest.mark.parametrize("host", ["evil.example:8730", "evil.example", "127.0.0.1.evil.example", "[::1]:8730", "0.0.0.0:8730"])
def test_a_foreign_host_name_gets_nothing(client, ws, paper_at, host):
    """DNS rebinding: evil.example points at 127.0.0.1, so host and origin agree. Only the name gives it away."""
    paper_at("reviews")
    for path in ("/", "/papers/lantern", "/static/css/app.css"):
        answer = client.get(path, base_url=f"http://{host}")
        assert answer.status_code == 400 and b"Lantern" not in answer.data and b"evil" not in answer.data
    answer = client.post("/papers", data={"name": "Evil"}, base_url=f"http://{host}", headers={"Origin": f"http://{host}"})
    assert answer.status_code == 400 and not store.exists(ws, "evil")


def test_foreign_hosts_are_refused_before_the_password_and_setup(make_app):
    assert make_app(ws=None).test_client().get("/", base_url="http://evil.example").status_code == 400
    assert make_app(password="x").test_client().get("/", base_url="http://evil.example").status_code == 400


def test_only_real_loopback_addresses_are_this_computer():
    assert all(map(is_local_address, ("localhost", "127.0.0.1", "127.8.9.10")))
    assert not any(map(is_local_address, ("127.evil.example", "127.0.0.1.evil.example", "128.0.0.1", "", "0.0.0.0")))


def test_more_names_can_be_allowed(make_app, cfg):
    cfg.data["hosts"] = ["my-desktop.lan"]
    app = make_app(hosts=["lab-pc", "0.0.0.0", ""])
    client = app.test_client()
    for host in ("127.0.0.1:9999", "localhost", "my-desktop.lan:8730", "LAB-PC"):
        assert client.get("/", base_url=f"http://{host}").status_code == 200
    assert client.get("/", base_url="http://0.0.0.0:8730").status_code == 400
    assert client.get("/", base_url="http://late.lan").status_code == 400
    security.trust(app, "late.lan")
    assert client.get("/", base_url="http://late.lan").status_code == 200


# ---------------------------------------------------------------- CSRF
def test_a_post_needs_the_token_of_the_session(client, ws):
    client.get("/")
    for headers, data in (({}, {}), ({"Origin": "http://localhost"}, {}), ({"X-CSRF-Token": "wrong"}, {}),
                          ({}, {"_csrf": "wrong"}), ({"X-CSRF-Token": "ü"}, {}), ({"Origin": "null"}, {}),
                          ({"Origin": "https://evil.example"}, {})):
        answer = client.post("/papers", data={"name": "Evil", **data}, headers=headers, csrf=False)
        assert answer.status_code == 400 and b"reload the page" in answer.data
    assert store.load_all(ws) == []


def test_a_form_of_the_app_works_without_origin_and_referer(client, ws):
    token = re.search(r'name="_csrf" value="([^"]+)"', client.get("/").text).group(1)
    answer = client.post("/papers", data={"name": "Lantern", "_csrf": token}, headers={"Origin": "null"}, csrf=False)
    assert answer.status_code == 302 and store.exists(ws, "lantern")


def test_the_browsers_own_cross_site_mark_is_respected(client, ws):
    for site, status in (("cross-site", 400), ("same-site", 400), ("same-origin", 302), ("none", 302)):
        assert client.post("/papers", data={"name": site}, headers={"Sec-Fetch-Site": site}).status_code == status


def test_every_post_route_but_one_checks_the_token(app, client, paper_at):
    paper_at("reviews")
    checked = 0
    for rule in app.url_map.iter_rules():
        if "POST" not in rule.methods:
            continue
        values = {"slug": "lantern", "sub_id": "s1", "key": "ACL", "token": "x", "conflict_id": "x",
                  "name": "overleaf"}
        url = rule.build({k: v for k, v in values.items() if k in rule.arguments})[1]
        status = client.post(url, csrf=False).status_code
        if rule.endpoint in security.CSRF_EXEMPT:
            assert status != 400
        else:
            assert status == 400, rule
            checked += 1
    assert security.CSRF_EXEMPT == {"imports.openreview"} and checked > 20


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_templates_keep_the_rules(path):
    """Every POST form sends the token; nothing needs an inline script, which the content security policy would block."""
    text = path.read_text(encoding="utf-8")
    for match in re.finditer(r'<form\b[^>]*method="post"', text, re.I):
        form = text[match.start(): text.index("</form>", match.start())]
        assert "csrf_field()" in form, form[:120]
    assert not re.search(r"<script(?![^>]*\bsrc=)", text) and not re.search(r"""\son\w+\s*=\s*["']""", text)
    assert "|safe }}" not in text and "|safe}}" not in text


# ---------------------------------------------------------------- password
def test_password(make_app):
    client = make_app(password="pässwörd 1").test_client()

    def auth(text: str) -> dict:
        return {"Authorization": "Basic " + b64encode(f"anyone:{text}".encode()).decode()}
    for path in ("/", "/static/css/app.css", "/papers/lantern", "/nope"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers=auth("wrong")).status_code == 401
        assert client.get(path, headers=auth("")).status_code == 401
    assert client.get("/", headers=auth("pässwörd 1")).status_code == 200
    assert client.get("/", headers={"Authorization": "Basic %%%"}).status_code == 401
    assert client.get("/", headers={"Authorization": "Bearer pässwörd 1".encode().decode("latin-1")}).status_code == 401


# ---------------------------------------------------------------- headers and cookies
def test_headers_on_every_answer(client, paper_at):
    paper_at("reviews")
    for path in [*PAGES, "/nope", "/static/js/app.js"]:
        headers = client.get(path).headers
        policy = headers["Content-Security-Policy"]
        assert "default-src 'self'" in policy and "frame-ancestors 'none'" in policy and "script-src" not in policy
        assert headers["X-Content-Type-Options"] == "nosniff" and headers["Referrer-Policy"] == "no-referrer"
        assert headers["X-Frame-Options"] == "DENY"


def test_scripts_run_whatever_the_system_thinks_they_are(make_app):
    """On Windows the registry decides what Python believes .js is, often text/plain. With "nosniff" no script would run."""
    known = {suffix: mimetypes.guess_type("x" + suffix)[0] for suffix in (".js", ".css", ".woff2")}
    try:
        for suffix in known:
            mimetypes.add_type("text/plain", suffix)
        client = make_app().test_client()
        for path, kind in (("js/app.js", "text/javascript"), ("js/theme.js", "text/javascript"), ("css/app.css", "text/css"),
                           ("fonts/inter-latin-opsz-normal.woff2", "font/woff2")):
            answer = client.get(f"/static/{path}")
            assert answer.status_code == 200 and answer.mimetype == kind, path
        assert client.get("/static/js/nope.js").mimetype == "text/html"
    finally:
        for suffix, kind in known.items():
            mimetypes.add_type(kind or "application/octet-stream", suffix)


def test_the_session_cookie(make_app, cfg):
    cookie = make_app().test_client().get("/").headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert cfg.data["secret_key"] not in cookie
    first = make_app().config["SESSION_COOKIE_NAME"]
    cfg.data["secret_key"] = "another key for another copy of the app"
    assert make_app().config["SESSION_COOKIE_NAME"] != first


def test_uploads_are_limited(client, paper_at):
    paper = paper_at("submitted")
    url = f"/papers/lantern/versions/{paper['submissions'][0]['id']}"
    answer = client.post(url, data=b"x" * (security.MAX_UPLOAD + 1), content_type="multipart/form-data; boundary=x")
    assert answer.status_code == 413 and "32 MB" in answer.text


# ---------------------------------------------------------------- files
def test_no_file_can_be_read_through_the_pdf_field(client, ws, tmp_path):
    secret = tmp_path / "secret.pdf"
    secret.write_text("TOP-SECRET-CANARY")
    client.post("/papers", data={"name": "Leak"})
    for path in (str(secret), "/etc/hostname"):
        client.post("/papers/leak/details", data={"name": "Leak", "pdf": path})
        assert client.get("/papers/leak/pdf").status_code == 404
    page = client.post("/papers/leak/submit", data={"venue": "ICLR", "form": "iclr"}, follow_redirects=True)
    assert "No copy of the PDF was kept" in page.text
    sub = store.current(store.load(ws, "leak"))
    assert client.get(f"/papers/leak/versions/{sub['id']}.pdf").status_code == 404
    assert not list(ws.versions_dir.rglob("*.pdf"))


@pytest.mark.parametrize("name", ["../secret.pdf", "/etc/passwd", ".local/paths.yaml", "papers/leak.yaml", "..\\secret.pdf",
                                  "versions/../../secret.pdf"])
def test_a_prepared_record_cannot_name_other_files(client, ws, tmp_path, name):
    (tmp_path / "secret.pdf").write_bytes(b"%PDF-CANARY")
    (tmp_path / "secret.md").write_text("CANARY")
    text = name.replace(".pdf", ".md")
    (ws.papers_dir / "leak.yaml").write_text(
        f"status: reviews\nsubmissions:\n- id: s1\n  venue: X\n  version: {{pdf_copy: '{name}', source_copy: '{name}', "
        f"extra: [{{file: '{name}'}}]}}\n  reviews: [{{reviewer: R1, scores: {{score: 3}}, file: '{text}'}}]\n")
    for url in ("/papers/leak/versions/s1.pdf", "/papers/leak/versions/s1/0.pdf", "/papers/leak/versions/s1/7.pdf",
                "/papers/leak/versions/s1.zip"):
        assert client.get(url).status_code == 404
    page = client.get("/papers/leak/reviews/s1?by=R1")
    assert page.status_code == 200 and "CANARY" not in page.text and "root:" not in page.text


def test_an_unsafe_submission_id_writes_nothing(client, ws, tmp_path, pdf_file):
    (ws.papers_dir / "trav.yaml").write_text(
        f"status: reviews\npaper: {{pdf: '{pdf_file.as_posix()}'}}\nsubmissions:\n"
        "- {id: ../../../ESCAPED, venue: V, form: arr}\n")
    client.post("/papers/trav/decision", data={"result": "rejected"})
    assert not list(tmp_path.rglob("*ESCAPED*"))
    page = client.get("/papers/trav")
    assert page.status_code == 422 and "its id may only have letters" in page.text


# ---------------------------------------------------------------- links and markup
def test_script_links_never_become_links(client, ws, catalogue):
    client.post("/papers", data={"name": "Js"})
    page = client.post("/papers/js/details", data={"name": "Js", "github": "javascript:alert(1)"}, follow_redirects=True)
    assert "must be a web address" in page.text and store.load(ws, "js")["project"]["github"] == ""
    (ws.papers_dir / "js.yaml").write_text(
        "project: {github: 'javascript:alert(1)'}\npaper: {overleaf: ' javascript:alert(2)'}\nstatus: accepted\nsubmissions:\n"
        "- {id: s0, venue: X, decision: {result: rejected}, version: {overleaf: 'javascript:alert(3)'}}\n"
        "- {id: s1, venue: X, url: 'javascript:alert(4)', decision: {result: accepted}}\n")
    page = client.get("/papers/js")
    assert page.status_code == 200 and not re.search(r'href="\s*javascript:', page.text, re.I)


def test_text_is_escaped_everywhere(client, ws, catalogue):
    nasty = '"><img src=x onerror=alert(1)>'
    client.post("/papers", data={"name": nasty, "slug": "xss", "title": nasty})
    client.post("/papers/xss/details", data={"name": nasty, "title": nasty, "notes": nasty, "dirs": nasty, "latex_dir": nasty,
                                             "main_tex": nasty, "pdf": nasty})
    client.post("/papers/xss/submit", data={"venue": "ARR", "form": "arr", "edition": nasty, "number": nasty, "target": nasty})
    for i, score in enumerate(("3", "4")):
        client.post("/papers/xss/review", data={"reviewer": f"{nasty}{i}", "score_overall": score})
    client.post("/papers/xss/deadline", data={"label": nasty, "date": "2030-01-01"})
    client.post("/papers/xss/log", data={"text": nasty})
    assert len(store.current(store.load(ws, "xss"))["reviews"]) == 2
    for url in ("/", "/papers/xss", "/deadlines", "/venues", "/deadlines?show=mine", "/venues?q=" + nasty):
        page = client.get(url)
        assert page.status_code == 200 and "<img src=x" not in page.text


# ---------------------------------------------------------------- errors and logs
def test_the_error_page_names_the_log_and_no_details(make_app, monkeypatch, tmp_path):
    app = make_app(log_file=tmp_path / "paperdesk.log")
    monkeypatch.setattr(store, "load_all", lambda ws: 1 / 0)
    page = app.test_client().get("/")
    assert page.status_code == 500 and "paperdesk.log" in page.text
    assert "ZeroDivision" not in page.text and "Traceback" not in page.text


def test_secrets_do_not_reach_the_log(tmp_path):
    path = logs.start(tmp_path / "x" / "paperdesk.log")
    log = logging.getLogger("paperdesk.test")
    secrets = ["ghp_" + "a1" * 12, "olp_" + "b2" * 12, "hunter2hunter2", "eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl", "s3cr3tvalue"]
    try:
        log.warning("clone https://git:%s@git.overleaf.com/1 failed", secrets[1])
        log.warning("remote said %s", secrets[0])
        log.warning('{"id": "ada", "password": "%s"}', secrets[2])
        log.warning("Authorization: Bearer %s", secrets[3])
        try:
            raise ValueError(f"bad token={secrets[4]}")
        except ValueError:
            log.exception("failed")
    finally:
        handler = logging.getLogger().handlers[-1]
        logging.getLogger().removeHandler(handler)
        handler.close()
    text = path.read_text()
    assert text.count("[removed") >= 5 and not [s for s in secrets if s in text]


def test_setup_mode_leads_every_page_to_setup(make_app, tmp_path):
    app = make_app(ws=None)
    client = app.test_client()
    for path in ("/", "/papers/lantern", "/deadlines", "/venues", "/settings", "/nope"):
        answer = client.get(path)
        assert answer.status_code == 302 and answer.location == "/setup"
    assert client.get("/setup").status_code == 200 and client.get("/static/css/app.css").status_code == 200
    with app.app_context():
        from paperdesk.web import common
        common.use_workspace(Workspace.create(tmp_path / "chosen"))
    assert client.get("/").status_code == 200
