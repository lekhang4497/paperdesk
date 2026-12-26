"""The import pages: the three ways in, the preview, signing in, the list of papers and "Check OpenReview".

The importers are the real ones; only the network client is a fake (`account`). The notes are invented.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import unquote

import pytest

from paperdesk import store
from paperdesk.importers import openreview as api
from paperdesk.web import imports

OPENREVIEW = Path(__file__).parent / "fixtures" / "openreview"
DOMAIN = "aclweb.org/ACL/ARR/2026/October"
FORUM = "LntrnPg001"
PAGE = f"https://openreview.net/forum?id={FORUM}"
DAY = 86_400_000
START = 1_791_800_000_000                       # October 12, 2026, in milliseconds
LOCAL = "http://127.0.0.1:18765"
NETWORK = "http://lab-pc:18765"


def note(note_id: str, kind: str, who: str, day: int, **content) -> dict:
    """One note as the API gives it."""
    here = f"{DOMAIN}/Submission1234"
    return {"id": note_id, "forum": FORUM, "replyto": FORUM, "number": 1, "domain": DOMAIN, "cdate": START + day * DAY,
            "mdate": START + day * DAY, "invitations": [f"{here}/-/{kind}"], "signatures": [f"{here}/{who}"], "readers": [here],
            "content": {key: {"value": value} for key, value in content.items()}}


def review(name: str, overall: float, day: int = 40, text: str = "The study is small but careful.") -> dict:
    return note(f"Review{name}", "Official_Review", f"Reviewer_{name}", day, overall_assessment=overall, soundness=3,
                excitement=3, confidence=4, paper_summary=text)


def forum_notes(*replies: dict, forum: str = FORUM, title: str = "Lantern: Small Lights for Reading at Night") -> list[dict]:
    paper = note(forum, "Submission", "Authors", 0, title=title, abstract="We build small lights.", authors=["Ada Example"],
                 authorids=["~Ada_Example1"], venue="ACL ARR 2026 October Submission", venueid=f"{DOMAIN}/Submission")
    paper.update(replyto=None, number=1234, invitations=[f"{DOMAIN}/-/Submission"])
    return [{**item, "forum": forum} for item in (paper, *replies)]


TWO_REVIEWS = (review("aB3d", 3.5), review("xY9z", 2.5, 41))


def upload(client, notes: list[dict] | bytes | None = None, name: str = "notes.json", **fields):
    notes = forum_notes(*TWO_REVIEWS) if notes is None else notes
    data = notes if isinstance(notes, bytes) else json.dumps({"notes": notes}).encode()
    return client.post("/import/file", data={"file": (io.BytesIO(data), name), **fields}, content_type="multipart/form-data")


def values(page: str) -> dict[str, str]:
    """What a browser would send with the preview's form: its inputs, and the chosen option of its menu."""
    form = page[page.index('id="import-form"'): page.index("</form>", page.index('id="import-form"'))]
    out = {}
    for tag in re.findall(r"<input\b[^>]*>", form):
        name, value = re.search(r'name="([^"]+)"', tag), re.search(r'value="([^"]*)"', tag)
        if name and not ("checkbox" in tag and "checked" not in tag):
            out[name.group(1)] = value.group(1) if value else ""
    out["paper"] = re.search(r'<option value="([^"]+)" selected', form).group(1)
    return out


def drafts(ws) -> list:
    return list(ws.imports_dir.glob("*.json"))


def previewed(client, *args, **fields) -> tuple[str, str]:
    """(address, text) of the preview of an upload."""
    answer = upload(client, *args, **fields)
    assert answer.status_code == 303, answer.text
    return answer.location, client.get(answer.location).text


# ---------------------------------------------------------------- the start page
def test_the_start_page_offers_three_ways_in_order(client):
    text = client.get("/import", base_url=LOCAL).text
    places = [text.index(f">{title}</h2>") for title in ("Upload the page", "From your browser", "Connect your account")]
    assert places == sorted(places)
    assert text.count("What it sees") == text.count("What it cannot see") == 3


def test_the_upload_works_without_javascript(client):
    text = client.get("/import").text
    form = text[text.index('action="/import/file"') - 40:]
    form = form[: form.index("</form>")]
    assert 'enctype="multipart/form-data"' in form and 'type="file"' in form and "<button" in form and 'name="_csrf"' in form


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_the_bookmark_is_made_for_the_port_of_the_browser(client, cfg, host):
    text = client.get("/import", base_url=f"http://{host}:18765").text
    code = unquote(re.search(r'href="(javascript:[^"]+)"', text).group(1).replace("&#39;", "'"))
    assert '"http://127.0.0.1:18765/import/openreview"' in code          # OpenReview's page policy refuses localhost
    assert cfg.data["import_key"] in code
    assert "{{" not in code and "\n//" not in code


def test_no_bookmark_and_no_key_for_another_computer(make_app, cfg):
    client = make_app(hosts=["lab-pc"]).test_client()
    text = client.get("/import", base_url=NETWORK).text
    assert "javascript:" not in text and cfg.data["import_key"] not in text
    assert "not available at this address" in text and "127.0.0.1" in text


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_the_bookmark_is_valid_javascript(app, tmp_path):
    with app.test_request_context("/import", base_url=LOCAL):
        code = unquote(imports.bookmarklet().removeprefix("javascript:"))
    file = tmp_path / "bookmark.js"
    file.write_text(code, encoding="utf-8")
    done = subprocess.run(["node", "--check", str(file)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("link", [PAGE, f"openreview.net/forum?id={FORUM}&noteId=abc123", FORUM,
                                  f"https://api2.openreview.net/notes?forum={FORUM}"])
def test_copy_address_without_javascript(client, link):
    text = client.get("/import", query_string={"link": link}).text
    assert f'value="https://api2.openreview.net/notes?forum={FORUM}&amp;details=presentation&amp;limit=1000"' in text


def test_copy_address_explains_a_wrong_link(client):
    text = client.get("/import", query_string={"link": "https://example.org/forum?id=LntrnPg001"}).text
    assert "This is not the address of a paper&#39;s page" in text or "This is not the address of a paper's page" in text
    assert "api2.openreview.net/notes" not in text


def test_coming_from_a_paper(client, paper_at):
    paper_at("reviews")
    text = client.get("/import?paper=lantern").text
    assert 'name="paper" value="lantern"' in text and "forum=abc123" in text
    assert 'name="paper"' not in client.get("/import?paper=nope").text


@pytest.mark.parametrize("url, expected", [
    (PAGE, FORUM), (f"http://www.openreview.net/pdf?id={FORUM}#x", FORUM),
    (f"https://openreview.net/forum?a=1&id={FORUM}", FORUM),
    ("https://openreview.net/forum", None), ("https://openreview.net/forum?id=../x", None),
    ("https://openreview.net.evil.example/?id=abcde1", None), ("https://notopenreview.net/forum?id=abcde1", None),
    ("javascript:openreview.net?id=abcde1", None), ("https://[bad", None), ("", None), (None, None)])
def test_forum_id(url, expected):
    assert imports.forum_id(url) == expected


def test_a_broken_keyring_does_not_break_the_page(client, app, monkeypatch):
    def fail(_):
        raise RuntimeError("no keyring")
    monkeypatch.setattr(api, "status", fail)
    assert client.get("/import").status_code == 200
    with app.test_request_context("/"):
        assert imports.openreview_connected() is False


# ---------------------------------------------------------------- upload, preview, confirm
def test_upload_shows_a_preview_and_changes_nothing(client, ws):
    address, text = previewed(client)
    assert store.load_all(ws) == [] and len(drafts(ws)) == 1
    for found in ("Lantern: Small Lights for Reading at Night", "October 2026", "aB3d", "xY9z", "2 reviews", "No meta-review",
                  "The study is small but careful."):
        assert found in text
    sent = values(text)
    assert (sent["name"], sent["venue"], sent["number"], sent["submitted"], sent["score_0_overall"]) \
        == ("Lantern", "ARR", "1234", "2026-10-12", "3.5")


def test_confirm_writes_the_paper_once(client, ws):
    address, text = previewed(client)
    sent = {**values(text), "areas": ["nlp", "nonsense"]}
    answer = client.post(address, data=sent)
    assert answer.status_code == 302 and answer.location == "/papers/lantern"
    paper = store.load(ws, "lantern")
    sub = store.current(paper)
    assert paper["status"] == "reviews" and paper["areas"] == ["nlp"] and store.primary_scores(sub) == [3.5, 2.5]
    assert "Imported into Lantern" in client.get("/papers/lantern").text
    # A double click, and the Back button afterwards.
    for again in (client.post(address, data=sent), client.get(address)):
        assert again.location == "/papers/lantern"
    assert len(store.load_all(ws)) == 1
    assert "aB3d" not in drafts(ws)[0].read_text(encoding="utf-8")         # the reviews do not stay in the preview


def test_corrections_win(client, ws):
    address, text = previewed(client)
    client.post(address, data={
        **values(text), "name": "Night light", "venue": " EMNLP ", "edition": "2027", "number": "7", "submitted": "2026-10-13",
        "title": "Lantern,\nrevised", "score_0_overall": "4", "score_1_confidence": ""})
    paper = store.load(ws, "night-light")
    sub = paper["submissions"][0]
    assert (paper["title"], sub["venue"], sub["edition"], sub["number"], sub["submitted"]) \
        == ("Lantern, revised", "EMNLP", "2027", "7", "2026-10-13")
    first, second = sub["reviews"]
    assert first["scores"]["overall"] == 4 and "confidence" not in second["scores"]
    kept = json.loads((ws.reviews_dir / "night-light" / sub["id"] / "import.json").read_text(encoding="utf-8"))["reviews"]
    assert kept[0]["found"] == {"overall": 3.5} and kept[1]["found"] == {"confidence": 4}


def test_a_correction_stays_when_the_same_page_comes_again(client, connected, ws):
    """`found` keeps what OpenReview said, so the next import does not take its old value for news."""
    judged = [*TWO_REVIEWS, note("Meta000001", "Meta_Review", "Area_Chair_1", 50, overall_assessment=3, metareview="Careful.")]
    connected.notes[FORUM] = forum_notes(*judged)
    address, text = previewed(client, forum_notes(*judged))
    assert values(text)["meta_score"] == "3"
    client.post(address, data={**values(text), "score_0_overall": "4", "score_1_confidence": "", "meta_score": "2.5"})

    def scores() -> tuple:
        sub = store.load(ws, "lantern")["submissions"][0]
        return sub["reviews"][0]["scores"]["overall"], sub["reviews"][1]["scores"].get("confidence"), sub["meta"]["score"]
    assert scores() == (4, None, 2.5)
    for _ in range(3):
        address, text = previewed(client, forum_notes(*judged))
        assert "Everything here is already in Lantern" in text
        for left in ("aB3d: Overall stays at 4, as you left it. OpenReview says 3.5", "xY9z: Confidence stays empty",
                     "The score of the meta-review stays at 2.5, as you left it. OpenReview says 3"):
            assert left in text
        client.post(address, data=values(text))
        assert "Nothing new" in client.post("/openreview/papers", data={"forum": FORUM}).text       # without a preview
        assert scores() == (4, None, 2.5)
    judged[0] = review("aB3d", 2)                               # news from the reviewer counts again
    address, text = previewed(client, forum_notes(*judged))
    assert "aB3d changed Overall from 4 to 2" in text
    client.post(address, data=values(text))
    assert scores() == (2, None, 2.5)


@pytest.mark.parametrize("field, value, message", [
    ("score_0_overall", "9", "must be between 1 and 5"), ("score_0_overall", "good", "is not a number"),
    ("score_1_overall", "nan", "must be between"), ("submitted", "2026-13-45", "is not a date"),
    ("submitted", "0026-10-12", "Check the year"), ("venue", " ", "Name the venue")])
def test_a_wrong_correction_is_explained_and_nothing_is_lost(client, ws, field, value, message):
    address, text = previewed(client)
    answer = client.post(address, data={**values(text), "title": "Typed by hand", field: value})
    assert answer.status_code == 422 and message in answer.text and 'value="Typed by hand"' in answer.text
    assert f'value="{value}"' in answer.text
    assert store.load_all(ws) == []


def test_the_matching_paper_is_chosen(client, ws):
    address, text = previewed(client)
    client.post(address, data=values(text))
    more = forum_notes(*TWO_REVIEWS, review("Qk7m", 4, 42))
    address, text = previewed(client, more)
    assert values(text)["paper"] == "lantern" and "Lantern (this submission belongs here)" in text
    client.post(address, data=values(text))
    assert len(store.load_all(ws)) == 1
    assert [r["reviewer"] for r in store.load(ws, "lantern")["submissions"][0]["reviews"]] == ["aB3d", "xY9z", "Qk7m"]


def test_a_printed_page(client, ws):
    address, text = previewed(client, (OPENREVIEW / "iclr.pdf").read_bytes(), "printed.pdf")
    assert "Read from the PDF you uploaded." in text and "3 reviews" in text
    client.post(address, data=values(text))
    assert len(store.load_all(ws)[0]["submissions"][0]["reviews"]) == 3


def test_the_page_of_a_commitment_points_to_the_reviews(client):
    _, text = previewed(client, (OPENREVIEW / "commitment.json").read_bytes())
    assert "on its ARR page" in text and "https://openreview.net/forum?id=" in text


def test_nothing_new_is_said(client):
    address, text = previewed(client)
    client.post(address, data=values(text))
    address, text = previewed(client)
    assert "Everything here is already in Lantern" in text and "Nothing new to import." in text
    assert "Nothing new, so Lantern is as it was" in client.post(address, data=values(text), follow_redirects=True).text


def test_choosing_another_paper_shows_its_changes_and_keeps_corrections(client, ws):
    store.create(ws, "tidepool", "Tidepool")
    address, text = previewed(client)
    answer = client.post(address, data={**values(text), "paper": "tidepool", "score_0_overall": "4", "do": "refresh"})
    assert answer.location.startswith(address) and store.load(ws, "tidepool")["submissions"] == []
    text = client.get(address).text
    sent = values(text)
    assert sent["paper"] == "tidepool" and sent["score_0_overall"] == "4" and "name" not in sent and "Changes Tidepool." in text
    client.post(address, data=sent)
    assert [p["slug"] for p in store.load_all(ws)] == ["tidepool"]
    assert store.primary_scores(store.load(ws, "tidepool")["submissions"][0]) == [4, 2.5]


def test_a_paper_chosen_on_the_start_page(client, ws):
    store.create(ws, "tidepool", "Tidepool")
    _, text = previewed(client, paper="tidepool")
    assert values(text)["paper"] == "tidepool"
    _, text = previewed(client, paper="nope")
    assert values(text)["paper"] == "+"


def test_a_second_copy_is_warned_about(client):
    address, text = previewed(client)
    client.post(address, data=values(text))
    address, text = previewed(client)
    client.post(address, data={**values(text), "paper": "+", "do": "refresh"})
    assert "This submission is already in Lantern" in client.get(address).text


def test_two_papers_with_one_name(client, connected, ws):
    store.create(ws, "lantern", "Lantern", "A quite different title")
    _, text = previewed(client)
    assert values(text)["paper"] == "+" and "You already have a paper called Lantern, with another title." in text
    assert "You already have a paper called Lantern" in client.post("/openreview/papers", data={"forum": FORUM}).text
    assert "You already have a paper called" not in previewed(client)[1]           # now it matches


def test_the_changes_are_shown_again_when_they_became_others(client, ws):
    """The page said "a new paper"; before the click a sync or another tab added that paper."""
    first, text = previewed(client)
    second, other = previewed(client)
    client.post(second, data=values(other))
    answer = client.post(first, data=values(text) | {"paper": "gone"})
    assert answer.location == first
    page = client.get(first).text
    assert "Look at the changes again" in page and values(page)["paper"] == "lantern"
    assert len(store.load_all(ws)) == 1


def test_review_text_cannot_become_part_of_the_page(client):
    nasty = '<script>alert(1)</script><img src=x onerror="alert(2)">'
    _, text = previewed(client, forum_notes(review("aB3d", 3, text=nasty), title=nasty))
    assert "<script>alert" not in text and "<img src=x" not in text and "&lt;script&gt;" in text


@pytest.mark.parametrize("data, name", [(b"", "a.pdf"), (b"hello", "a.pdf"), (b"{}", "a.json"), (b"[1, 2]", "a.json"),
                                        (b"<html><body>Lantern</body></html>", "page.html"), (b"%PDF-1.4 broken", "a.pdf")])
def test_a_file_that_cannot_be_used(client, ws, data, name):
    answer = upload(client, data, name)
    assert answer.status_code == 422 and "This file was not imported" in answer.text
    assert drafts(ws) == []


def test_no_file_and_a_file_that_is_too_large(client, app):
    assert client.post("/import/file").status_code == 422
    app.config["MAX_CONTENT_LENGTH"] = 1000
    assert upload(client).status_code == 413


@pytest.mark.parametrize("token", ["short", "..%2F..%2Fpaperdesk.yaml", "a" * 24, "a" * 80, "x.json" * 4])
def test_a_preview_that_is_not_there(client, token):
    for answer in (client.get(f"/import/preview/{token}"), client.post(f"/import/preview/{token}")):
        assert answer.status_code == 404


def test_discard_and_expiry(client, ws):
    address, _ = previewed(client)
    assert client.post(f"{address}/discard").location == "/import"
    assert drafts(ws) == [] and client.get(address).status_code == 404 and store.load_all(ws) == []
    assert client.post(f"{address}/discard").status_code == 302

    address, _ = previewed(client)
    old = time.time() - imports.KEEP_PREVIEWS - 60
    os.utime(drafts(ws)[0], (old, old))
    gone = client.get(address)
    assert gone.status_code == 404 and "older than a day" in gone.text
    client.get("/import")
    assert drafts(ws) == []


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such permissions")
def test_previews_are_private(client, ws):
    previewed(client)
    assert drafts(ws)[0].stat().st_mode & 0o077 == 0


# ---------------------------------------------------------------- the bookmarklet
def from_browser(client, cfg, **fields):
    """A POST as it arrives from openreview.net: no cookie, no token, `Origin: null`."""
    data = {"key": cfg.data["import_key"], "api": "2", "notes": json.dumps(forum_notes(*TWO_REVIEWS)), "venue": "null", **fields}
    headers = {"Origin": "null", "Sec-Fetch-Site": "cross-site"}
    return client.post("/import/openreview", data=data, headers=headers, csrf=False, base_url=LOCAL)


def test_the_bookmark_leads_to_a_preview(client, cfg, ws):
    venue = {"groups": [{"id": DOMAIN, "content": {"title": {"value": "ACL ARR 2026 October"}, "odd": 3}}]}
    answer = from_browser(client, cfg, venue=json.dumps(venue))
    assert answer.status_code == 303 and "Set-Cookie" not in answer.headers
    text = client.get(answer.location).text
    assert "aB3d" in text and "2 reviews" in text and "Read from the data of the OpenReview page." in text
    assert store.load_all(ws) == []


def test_the_bookmark_knows_the_names_of_any_venue(client, cfg):
    """A file has no venue settings, so reviews with an unusual name look like comments. The bookmark sends the settings along."""
    raw = json.loads((OPENREVIEW / "unknown.json").read_text(encoding="utf-8"))["notes"]
    _, text = previewed(client, raw)
    assert "No reviews" in text and "this venue has its own name for them" in text
    venue = (OPENREVIEW / "unknown.group.json").read_text(encoding="utf-8")
    answer = from_browser(client, cfg, notes=json.dumps(raw), venue=venue)
    assert "2 reviews" in client.get(answer.location).text


@pytest.mark.parametrize("key", ["", "wrong", "ü"])
def test_the_bookmark_needs_its_key(client, cfg, ws, key):
    answer = from_browser(client, cfg, key=key)
    assert answer.status_code == 403 and "drag the button to your bookmarks again" in answer.text and drafts(ws) == []


@pytest.mark.parametrize("fields", [{"notes": ""}, {"notes": "[]"}, {"notes": "{"}, {"notes": '"text"'}, {"notes": '[1, "a"]'},
                                    {"notes": '[{"id": "x"}]'}, {"notes": "[" * 200_000}])
def test_what_the_bookmark_sends_is_checked(client, cfg, ws, fields):
    assert from_browser(client, cfg, **fields).status_code == 422 and drafts(ws) == []


@pytest.mark.parametrize("venue", ["", "{", "[]", '{"groups": []}', '{"groups": [{"content": 3}]}'])
def test_the_venue_settings_are_optional(client, cfg, venue):
    assert from_browser(client, cfg, venue=venue).status_code == (422 if venue == "{" else 303)


def test_a_long_page_from_the_bookmark(client, cfg):
    """Url-encoded forms have no limit of their own; only the 32 MB for every request count."""
    notes = json.dumps(forum_notes(review("aB3d", 3, text="long text " * 300_000)))
    assert from_browser(client, cfg, notes=notes).status_code == 303


# ---------------------------------------------------------------- signing in
class FakeClient(api.Client):
    """OpenReview without a network. Tests set the class attributes."""

    accepts = ("right", "with code")
    methods = ["totp", "emailOtp", "recovery"]
    notes: dict[str, list[dict]] = {}
    problem: Exception | None = None
    calls: list[tuple] = []

    def login(self, email, password, days=7):
        self.calls.append(("login", email, days))
        if password not in self.accepts:
            raise api.OpenReviewError("OpenReview does not accept this e-mail address and password.")
        if password == "with code":
            raise api.MfaRequired("PENDING-SECRET", self.methods, self.methods[0])
        self._enter()

    def _enter(self):
        self.token = "TOKEN-SECRET"
        self.user = {"profile": "~Ada_Example1", "name": "Ada Example", "usernames": ["~Ada_Example1"],
                     "emails": ["ada@example.org"]}
        self.expires = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 7 * 86400))

    def request_email_code(self, pending):
        assert pending == "PENDING-SECRET"
        self.calls.append(("mail",))

    def verify_mfa(self, pending, method, code):
        assert pending == "PENDING-SECRET"
        self.calls.append(("code", method, code))
        if code != "123456":
            raise api.OpenReviewError("This code is not right.")
        self._enter()

    def logout(self):
        self.calls.append(("logout",))

    def my_submissions(self):
        if self.problem:
            raise self.problem
        return [{"forum": forum, "title": notes[0]["content"]["title"]["value"], "venue": "ARR", "edition": "October 2026",
                 "number": "1234", "submitted": "2026-10-12", "url": f"https://openreview.net/forum?id={forum}"}
                for forum, notes in self.notes.items()]

    def fetch(self, forum_id):
        if self.problem:
            raise self.problem
        if forum_id not in self.notes:
            raise api.OpenReviewError("OpenReview does not show you this paper.")
        found = imports.notes.from_notes(self.notes[forum_id])
        return {**found, "source": "openreview-api"}


@pytest.fixture
def account(monkeypatch):
    """OpenReview as the pages see it: the class of the fake client, to be changed by the test."""
    class Fake(FakeClient):
        notes = {FORUM: forum_notes(*TWO_REVIEWS), "TidePl0002": forum_notes(forum="TidePl0002", title="Tidepool: Shallow Water")}
        calls: list[tuple] = []
    monkeypatch.setattr(api, "Client", Fake)
    return Fake


@pytest.fixture
def connected(client, account):
    client.post("/openreview/connect", data={"email": "ada@example.org", "password": "right"})
    return account


def test_connect_says_what_happens(client):
    text = client.get("/openreview/connect", base_url=LOCAL).text
    assert "used once and not stored" in text and "it can do everything you can do there" in text
    assert "Do not type your password" not in text


def test_no_password_over_an_open_network(make_app):
    text = make_app(hosts=["lab-pc"]).test_client().get("/openreview/connect", base_url=NETWORK).text
    assert "Do not type your password at this address" in text


def test_connect(client, account, cfg, ws, caplog):
    caplog.set_level(logging.DEBUG)
    answer = client.post("/openreview/connect", data={"email": "ada@example.org", "password": "right", "days": "1"})
    assert answer.location == "/openreview/papers" and account.calls == [("login", "ada@example.org", 1)]
    with client.application.test_request_context("/"):
        assert imports.openreview_connected()
    text = client.get("/openreview/papers").text + client.get("/import").text
    assert "Ada Example" in text and "TOKEN-SECRET" not in text + caplog.text + cfg.path.read_text(encoding="utf-8")
    assert all("TOKEN-SECRET" not in p.read_text(errors="replace") for p in ws.root.rglob("*") if p.is_file())


def test_a_wrong_password(client, account, caplog):
    caplog.set_level(logging.DEBUG)
    answer = client.post("/openreview/connect", data={"email": "ada@example.org", "password": "hunter-wrong"})
    assert answer.status_code == 422 and "does not accept this e-mail address" in answer.text
    assert 'value="ada@example.org"' in answer.text
    assert "hunter-wrong" not in answer.text + caplog.text
    assert client.post("/openreview/connect", data={"email": "ada@example.org"}).status_code == 422
    assert len(account.calls) == 1


def test_the_two_factor_steps(client, account, caplog):
    caplog.set_level(logging.DEBUG)
    start = {"email": "ada@example.org", "password": "with code"}
    answer = client.post("/openreview/connect", data=start)
    assert answer.location == "/openreview/connect"
    page = client.get("/openreview/connect").text
    assert all(label in page for label in ("Authenticator app", "E-mail", "Recovery code", "Send me a code"))
    with client.session_transaction() as session:
        assert "PENDING-SECRET" not in str(dict(session))

    assert client.post("/openreview/email-code").location == "/openreview/connect"
    page = client.get("/openreview/connect").text
    assert "Send another code" in page and re.search(r'value="emailOtp" required checked', page)

    # A redirect, so that reloading the page does not send the wrong code again.
    assert client.post("/openreview/code", data={"method": "emailOtp", "code": "000000"}).location == "/openreview/connect"
    wrong = client.get("/openreview/connect")
    assert "This code is not right." in wrong.text and 'id="c-code"' in wrong.text
    assert "This code is not right." not in client.get("/openreview/connect").text
    client.post("/openreview/code", data={"method": "passkey", "code": "1"})
    assert "Choose where the code comes from" in client.get("/openreview/connect").text
    done = client.post("/openreview/code", data={"method": "totp", "code": " 123 456 "})
    assert done.location == "/openreview/papers"
    assert account.calls[1:] == [("mail",), ("code", "emailOtp", "000000"), ("code", "totp", "123456")]
    assert "PENDING-SECRET" not in page + wrong.text + caplog.text
    assert 'id="c-code"' not in client.get("/openreview/connect").text


def test_an_account_with_only_a_passkey(client, account):
    account.methods = ["recovery"]
    client.post("/openreview/connect", data={"email": "ada@example.org", "password": "with code"})
    text = client.get("/openreview/connect").text
    assert "uses a passkey" in text and 'name="method" value="recovery"' in text and "Send me a code" not in text


def test_the_second_step_ends(client, account, monkeypatch):
    start = {"email": "ada@example.org", "password": "with code"}
    client.post("/openreview/connect", data=start)
    client.post("/openreview/connect", data={"do": "restart"})
    assert 'id="c-password"' in client.get("/openreview/connect").text
    client.post("/openreview/connect", data=start)
    now = time.monotonic()
    monkeypatch.setattr(imports.time, "monotonic", lambda: now + imports.SIGN_IN_TIME + 1)
    for path in ("/openreview/code", "/openreview/email-code"):
        client.post(path, data={"method": "totp", "code": "123456"})
        text = client.get("/openreview/connect").text
        assert "not finished in time" in text and 'id="c-password"' in text
    assert [call[0] for call in account.calls] == ["login", "login"]


def test_disconnect(client, connected):
    assert client.post("/openreview/disconnect").location == "/import"
    assert ("logout",) in connected.calls
    assert client.get("/openreview/papers").location == "/openreview/connect"
    assert client.post("/openreview/disconnect", data={"from": "settings"}).location == "/settings"


# ---------------------------------------------------------------- the list of papers
def test_the_list_marks_what_is_there(client, connected, paper_at, ws):
    paper_at("reviews", slug="tidepool")
    with store.edit(ws, "tidepool") as paper:
        paper["submissions"][0]["url"] = "https://openreview.net/forum?id=TidePl0002"
    text = client.get("/openreview/papers").text
    fresh, known = text.split("Already in Paperdesk")
    assert "Lantern: Small Lights" in fresh and f'value="{FORUM}"' in fresh
    assert "In Tidepool" in known and 'value="TidePl0002"' in known


def test_import_selected(client, connected, ws):
    text = client.post("/openreview/papers", data={"forum": [FORUM, "TidePl0002", "Unknown001", FORUM, "../bad"],
                                                   "title_Unknown001": "Mosaic: Small Pictures"}).text
    assert "2 of 3 imported" in text and "OpenReview does not show you this paper." in text and "Mosaic: Small Pictures" in text
    papers = {p["slug"]: p for p in store.load_all(ws)}
    assert set(papers) == {"lantern", "tidepool"} and papers["lantern"]["status"] == "reviews"
    text = client.post("/openreview/papers", data={"forum": FORUM}).text
    assert "Nothing new" in text and len(store.load_all(ws)) == 2


def test_import_selected_needs_a_selection(client, connected):
    answer = client.post("/openreview/papers")
    assert answer.status_code == 422 and "Select at least one paper." in answer.text and "Tidepool: Shallow Water" in answer.text


def test_a_lost_connection_stops_the_import(client, connected, ws):
    connected.problem = api.NotSignedIn("Your sign-in has ended. Connect again.")
    text = client.post("/openreview/papers", data={"forum": [FORUM, "TidePl0002"]}).text
    assert "0 of 2 imported" in text and text.count("Your sign-in has ended") == 2 and store.load_all(ws) == []
    assert client.get("/openreview/papers").location == "/openreview/connect"


def test_the_time_limit_leaves_the_rest(client, connected, ws, monkeypatch):
    monkeypatch.setattr(imports, "IMPORT_TIME", -1)
    text = client.post("/openreview/papers", data={"forum": [FORUM, "TidePl0002"]}).text
    assert "0 of 2 imported" in text and "Select it again" in text and store.load_all(ws) == []


def test_openreview_does_not_answer(client, connected):
    connected.problem = api.OpenReviewError("OpenReview did not answer. Check your connection and try again.")
    answer = client.get("/openreview/papers")
    assert answer.status_code == 422 and "OpenReview did not answer." in answer.text


def test_a_paper_by_its_link(client, connected, ws):
    answer = client.post("/openreview/papers", data={"link": f" {PAGE} "})
    assert answer.status_code == 303 and "Read from your OpenReview account." in client.get(answer.location).text
    assert store.load_all(ws) == []
    assert "It looks like" in client.post("/openreview/papers", data={"link": "https://example.org"}).text
    assert client.post("/openreview/papers", data={"link": "https://openreview.net/forum?id=Unknown001"}).status_code == 422


# ---------------------------------------------------------------- "Check OpenReview" on a paper
def test_resync(client, connected, ws):
    client.post("/openreview/papers", data={"forum": FORUM})
    assert client.post("/papers/lantern/openreview").location == "/papers/lantern"
    assert "Nothing new on OpenReview" in client.get("/papers/lantern").text and drafts(ws) == []

    connected.notes[FORUM].append(review("Qk7m", 4, 42))
    answer = client.post("/papers/lantern/openreview")
    text = client.get(answer.location).text
    assert answer.status_code == 303 and values(text)["paper"] == "lantern" and "Qk7m" in text
    assert len(store.load(ws, "lantern")["submissions"][0]["reviews"]) == 2


def test_resync_that_cannot_work(client, connected, ws, paper_at):
    assert client.post("/papers/nope/openreview").status_code == 404
    store.create(ws, "mosaic", "Mosaic")
    assert client.post("/papers/mosaic/openreview").location == "/papers/mosaic"
    assert "does not know this paper" in client.get("/papers/mosaic").text
    client.post("/openreview/papers", data={"forum": FORUM})
    connected.problem = api.OpenReviewError("OpenReview did not answer.")
    client.post("/papers/lantern/openreview")
    assert "OpenReview did not answer." in client.get("/papers/lantern").text
    client.post("/openreview/disconnect")
    assert client.post("/papers/lantern/openreview").location == "/openreview/connect"
