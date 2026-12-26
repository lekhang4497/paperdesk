"""The Papers pages: every status, every action, and what happens with old, broken and missing data."""
from __future__ import annotations

import datetime as dt
import io
import json
import re
import threading

import pytest

from paperdesk import config, store, venues
from paperdesk.web import common

PDF = b"%PDF-1.4 small"
BROKEN = ["name: [unclosed\n", "name: a\n<<<<<<< HEAD\nstatus: reviews\n=======\nstatus: rebuttal\n>>>>>>> x\n", "- a\n",
          "project: foo\n", "status: submitted\n", "deadlines:\n- {label: x, date: soon}\n", "round: .inf\n", "a: &a [*a]\n",
          "deadlines:\n- {label: x, date: 9999-12-31}\n", f"round: {'9' * 400}\n"]


@pytest.mark.parametrize("with_data", [False, True], ids=["no venue data", "venue data"])
@pytest.mark.parametrize("status", list(config.STATUSES))
def test_every_status_has_a_page(client, paper_at, status, with_data, request):
    if with_data:
        request.getfixturevalue("catalogue")
    paper_at(status)
    for url in ("/", "/papers/lantern", "/deadlines", "/deadlines?show=mine", "/venues", "/?show=review", "/?show=nonsense"):
        page = client.get(url)
        assert page.status_code == 200, url
    assert config.STATUSES[status]["label"] in client.get("/papers/lantern").text


@pytest.mark.parametrize("form", list(config.FORMS))
def test_every_review_form_has_a_page(client, ws, catalogue, form):
    client.post("/papers", data={"name": "Mosaic", "areas": ["ml"]})
    client.post("/papers/mosaic/submit", data={"venue": "ICLR", "edition": "2028", "form": form})
    fields = config.FORMS[form]["fields"]
    client.post("/papers/mosaic/review", data={"reviewer": "R1", **{f"score_{f['key']}": f["max"] for f in fields}})
    page = client.get("/papers/mosaic").text
    assert all(f"<th class=\"r\">{f['label']}</th>" in page for f in fields)
    client.post("/papers/mosaic/review", data={"reviewer": "R1", f"score_{config.FORMS[form]['primary']}": 3})
    assert client.get("/papers/mosaic").status_code == 200


def test_an_assumed_outcome_is_named_as_such_and_can_be_corrected(client, ws, paper_at):
    paper_at("submitted")
    with store.edit(ws, "lantern") as paper:
        store.decide(ws, paper, "resubmit", date="2026-05-01")
        first = paper["submissions"][0]
        first["decision"]["assumed"] = True
        store.submit(ws, paper, "ICLR", "2028", "iclr")
    folder = store.review_dir(ws, "lantern", first["id"])
    store.write_data_file(ws, folder / "meta-review.md", "# Meta-review")
    page = client.get("/papers/lantern").text
    assert "It assumed this one" in page and "Record the real outcome" in page
    assert f"/papers/lantern/reviews/{first['id']}/meta-review" in page         # also after the round is over
    client.post("/papers/lantern/outcome",
                data={"sub": first["id"], "result": "accepted", "track": "Poster", "date": "2026-05-03"})
    paper, page = store.load(ws, "lantern"), client.get("/papers/lantern").text
    assert paper["submissions"][0]["decision"] == {"result": "accepted", "date": "2026-05-03", "track": "Poster", "note": ""}
    assert (paper["status"], paper["round"]) == ("submitted", 2) and "It assumed this one" not in page


def test_a_field_without_values_is_not_shown(client, paper_at):
    paper_at("reviews")
    page = client.get("/papers/lantern").text
    assert '<th class="r">Confidence</th>' in page and '<th class="r">Soundness</th>' not in page


def test_a_whole_life_through_the_forms(client, ws, catalogue):
    client.post("/papers", data={"name": "Lantern", "title": "Small lights", "areas": ["nlp"]})
    url = "/papers/lantern"
    submission = {"venue": "__other", "venue_other": "Tiny Workshop", "form": "arr", "number": "7", "date": "2026-10-01"}
    for path, data in [("submit", submission),
                       ("review", {"reviewer": "R/1", "score_overall": "3.5", "date": "2026-11-01"}),
                       ("rebuttal", {"step": "start", "due": "2030-01-20", "aoe": "1"}),
                       ("rebuttal", {"step": "sent", "date": "2026-11-10"}), ("meta", {"score": "3", "note": "fine"}),
                       ("commit", {"venue": "ACL 2027"}), ("decision", {"result": "accepted", "track": "Findings"}),
                       ("published", {}), ("reopen", {}), ("reopen", {}), ("decision", {"result": "rejected"}),
                       ("log", {"text": "on we go"})]:
        page = client.post(f"{url}/{path}", data=data, follow_redirects=True)
        assert page.status_code == 200 and 'class="toast error"' not in page.text, path
    paper = store.load(ws, "lantern")
    assert paper["status"] == "preparing" and paper["round"] == 2 and paper["submissions"][0]["rebuttal"]["tz"] == "aoe"
    assert "Rejected" in client.get(url).text


def test_problems_are_shown_and_nothing_is_saved(client, ws, paper_at):
    paper_at("reviews")
    before = (ws.papers_dir / "lantern.yaml").read_text()
    for path, data in [("submit", {"venue": "ICLR"}), ("review", {"score_overall": "9"}), ("meta", {"score": "nan"}),
                       ("decision", {"result": "won"}), ("deadline", {"label": "x", "date": "soon"}),
                       ("log", {"text": "x", "date": "x"}), ("deadline", {"op": "toggle", "index": "x"}),
                       ("deadline", {"op": "remove", "index": "7"}), ("deadline", {"op": "remove"}),
                       ("reviews/import", {"folder": "/nowhere"}), ("reviews/import", {"folder": ""})]:
        page = client.post(f"/papers/lantern/{path}", data=data, follow_redirects=True)
        assert page.status_code == 200 and 'class="toast error"' in page.text, path
    assert (ws.papers_dir / "lantern.yaml").read_text() == before


@pytest.mark.parametrize("zone", ["America/Los_Angeles", "UTC", "Asia/Tokyo"])
@pytest.mark.parametrize("aoe", [{}, {"aoe": "1"}], ids=["local", "aoe"])
def test_a_date_at_the_end_of_the_calendar_is_refused(client, ws, paper_at, zone, aoe):
    paper_at("reviews")
    ws.save_settings({"timezone": zone})
    for path, data in (("deadline", {"label": "someday", "date": "9999-12-31"}),
                       ("deadline", {"label": "typo", "date": "0026-01-20"}),
                       ("rebuttal", {"step": "start", "due": "9999-12-31"})):
        page = client.post(f"/papers/lantern/{path}", data={**data, **aoe}, follow_redirects=True)
        assert page.status_code == 200 and "Check the year" in page.text, path
    assert store.load(ws, "lantern")["deadlines"] == [] and client.get("/deadlines").status_code == 200


def test_unknown_papers_are_404(client):
    for path in ("/papers/nobody", "/papers/..%2f..%2fetc", "/papers/nobody/pdf", "/papers/A", "/papers/nobody/reviews/s1?by=x"):
        assert client.get(path).status_code == 404
    assert client.post("/papers/nobody/log", data={"text": "x"}).status_code == 404
    assert client.post("/papers/nobody/delete").status_code == 404


def test_a_review_without_scores(client, ws, paper_at):
    """Journals and many workshops give none; the text is what counts."""
    paper_at("submitted", venue="Neurocomputing", edition="", form="generic")
    page = client.get("/papers/lantern").text
    dialog = page[page.index('id="dlg-review"'):page.index('id="dlg-version"')]
    assert "required" not in dialog and 'name="text"' in dialog
    client.post("/papers/lantern/review", data={"reviewer": "R1", "score_score": "", "text": "Major revision.\n\nToo short."})
    paper = store.load(ws, "lantern")
    review, = paper["submissions"][0]["reviews"]
    assert paper["status"] == "reviews" and review["scores"] == {}
    page = client.get("/papers/lantern").text
    assert "1 review." in page and client.get("/").status_code == 200
    assert "Too short." in client.get(f"/papers/lantern/reviews/{paper['submissions'][0]['id']}?by=R1").text
    client.post("/papers/lantern/review", data={"reviewer": "R1", "score_score": "3"})
    review, = store.load(ws, "lantern")["submissions"][0]["reviews"]
    assert review["scores"] == {"score": 3} and review["file"]


def test_a_recorded_submission_can_be_corrected(client, ws, paper_at):
    paper_at("submitted")
    page = client.get("/papers/lantern").text
    assert 'data-open="dlg-submission"' in page and 'id="e-form"' in page
    page = client.post("/papers/lantern/submission", follow_redirects=True, data={
        "venue": "ICLR", "edition": "2028", "number": "9", "date": "2026-10-02", "form": "iclr", "url": "", "target": ""}).text
    sub = store.load(ws, "lantern")["submissions"][0]
    assert (store.venue_label(sub), sub["number"], sub["form"], sub["url"]) == ("ICLR 2028", "9", "iclr", "")
    assert "Under review at ICLR 2028" in page and "Submission saved" in page
    client.post("/papers/lantern/review", data={"reviewer": "R1", "score_rating": "6"})
    assert 'id="e-form"' not in client.get("/papers/lantern").text              # the scores belong to the form


def test_the_due_date_of_a_rebuttal_can_be_changed(client, ws, paper_at, catalogue):
    due = paper_at("rebuttal")["submissions"][0]["rebuttal"]["due"]
    page = client.get("/papers/lantern").text
    assert "Change the due date" in page and f'id="rb-due" name="due" type="date" value="{due}"' in page
    answer = client.post("/papers/lantern/rebuttal", data={"step": "start", "due": "2030-01-20", "aoe": "1"},
                         follow_redirects=True)
    assert "Rebuttal saved" in answer.text and "Rebuttal started" not in answer.text.split("<main")[0]
    paper = store.load(ws, "lantern")
    assert paper["status"] == "rebuttal" and paper["submissions"][0]["rebuttal"]["due"] == "2030-01-20"


def test_the_next_step_after_the_meta_review_is_the_commitment(client, ws, paper_at, catalogue):
    paper_at("awaiting")

    def primary() -> str:
        page = client.get("/papers/lantern").text
        return re.search(r'<button class="btn btn-primary" data-open="([\w-]+)">', page).group(1)
    assert primary() == "dlg-decision"
    client.post("/papers/lantern/meta", data={"score": "3.5", "note": "Asks for one more baseline."})
    assert primary() == "dlg-commit" and "Asks for one more baseline." in client.get("/papers/lantern").text
    client.post("/papers/lantern/commit", data={"venue": "ACL 2027"})
    assert primary() == "dlg-decision"


def test_the_venue_that_decided_is_named_everywhere(client, ws, paper_at):
    paper_at("awaiting")
    client.post("/papers/lantern/commit", data={"venue": "COLING 2027"})
    client.post("/papers/lantern/decision", data={"result": "accepted", "track": "Main", "note": "With a kind letter."})
    assert "COLING 2027" in client.get("/").text and "ARR October 2026" not in client.get("/").text
    assert "With a kind letter." in client.get("/papers/lantern").text
    client.post("/papers/lantern/reopen")
    client.post("/papers/lantern/decision", data={"result": "rejected"})
    assert "Rejected at COLING 2027" in client.get("/").text and "Rejected at COLING 2027" in client.get("/papers/lantern").text
    history = client.get("/papers/lantern").text
    assert re.search(r'<a class="link" href="https://openreview.net/forum\?id=abc123"[^>]*>ARR October 2026</a>', history)


def test_dates_that_have_passed_are_not_announced(client, ws, paper_at, catalogue):
    """The sample cycle: reviews were due 20 days ago, the response runs in some days."""
    paper_at("submitted")
    page = client.get("/papers/lantern").text
    assert "Reviews are due" not in page and "author response runs" in page and "(AoE)" in page
    cycle = catalogue["arr"]["cycles"][0]
    cycle.update(response_start="2020-01-01", response_end="2020-01-05", meta_release="2020-01-20")
    venues.catalog_file(ws).write_text(json.dumps(catalogue), encoding="utf-8")
    assert "author response" not in client.get("/papers/lantern").text
    client.post("/papers/lantern/review", data={"reviewer": "R1", "score_overall": "3"})
    page = client.get("/papers/lantern").text
    assert "author response closes" not in page and 'id="rb-due" name="due" type="date" value=""' in page


def test_venues_that_fit_come_first_and_the_others_after_them(client, ws, catalogue):
    client.post("/papers", data={"name": "Lantern", "areas": ["nlp"]})
    page = client.get("/papers/lantern").text
    page = page[page.index("Where to send it"):page.index("History")]
    assert 0 < page.index(">ACL ") < page.index(">ICML ")


# ---------------------------------------------------------------- broken records
@pytest.mark.parametrize("text", BROKEN)
def test_one_broken_record_breaks_no_page(client, ws, paper_at, catalogue, text):
    paper_at("reviews")
    (ws.papers_dir / "bad.yaml").write_text(text)
    for url, status in (("/", 200), ("/papers/lantern", 200), ("/deadlines", 200), ("/venues", 200), ("/venues/ACL", 200),
                        ("/nope", 404), ("/papers/bad", 422), ("/settings", 200)):
        page = client.get(url)
        assert page.status_code == status, url
        assert "papers/bad.yaml" in page.text and "cannot be read" in page.text
    assert client.post("/papers/lantern/log", data={"text": "still works"}).status_code == 302
    assert client.post("/papers/bad/log", data={"text": "x"}, follow_redirects=True).status_code == 422
    assert (ws.papers_dir / "bad.yaml").read_text() == text


@pytest.mark.parametrize("text", [
    "name: 2027\nareas: [astrology]\nstatus: submitted\nsubmissions:\n"
    "- {venue: ICML, edition: 2027, form: icml, submitted: soon}\n",
    "status: reviews\nsubmissions:\n- {id: s1, venue: ' ', form: icml, reviews: [{scores: {overall: 3}}]}\n",
    "status: reviews\nsubmissions:\n- {id: s1, venue: X, form: cvpr, reviews: [{reviewer: R1, scores: {score: 3}}]}\n",
    "submissions:\n- {id: s1, venue: X, form: cvpr, decision: {result: desk-reject}, version: {kept: }}\n",
    "status: awaiting\nsubmissions:\n- {id: s1, venue: ARR, form: arr, commitment: , meta: , rebuttal: }\n",
    "submissions:\n- {venue: X, edition: 1, reviews: [{scores: }]}\n",
    "status: awaiting\nsubmissions:\n- {id: s1, venue: X, form_fields: [{key: a}], reviews: [{scores: {a: 1}}]}\n",
    "status: awaiting\nsubmissions:\n- {id: s1, venue: X, meta: {score: .nan}, reviews: [{scores: {score: 3}}, {}]}\n",
    "log:\n- {text: one}\n- {text: two, date: 2026-01-01}\n- three\ndeadlines: []\n",
])
def test_odd_records_have_working_pages(client, ws, catalogue, text):
    (ws.papers_dir / "odd.yaml").write_text(text)
    assert store.broken(ws) == []
    for url in ("/", "/papers/odd", "/deadlines", "/venues/ICML"):
        assert client.get(url).status_code == 200, url


def test_broken_settings_and_cache_files_break_no_page(client, ws, paper_at):
    paper_at("awaiting")
    ws.settings_file.write_text("timezone: Tokyo\nwatch: {CVPR: {areas: [astrology]}, ACL: }\n")
    (ws.root / "extras.yaml").write_text("dates:\n- {venue: 2027, date: 2027-01-01, kind: camera}\n- {date: soon}\n- 7\n")
    (ws.root / "calibration.yaml").write_text("arr: {editions: [{venue: X}]}\n")
    for text in ('{"venues": {"AC', "[]", "{}", "null", '{"venues": [], "arr": 3}'):
        venues.catalog_file(ws).write_text(text)
        for url in ("/", "/papers/lantern", "/deadlines", "/venues"):
            assert client.get(url).status_code == 200, (text, url)


def test_old_records_have_working_pages(make_app, old_folder):
    client = make_app(ws=old_folder).test_client()
    for url in ("/", "/papers/tidepool", "/papers/lantern", "/papers/mosaic", "/deadlines", "/papers/tidepool/pdf",
                "/papers/tidepool/versions/s1.pdf", "/papers/tidepool/versions/s1/0.pdf"):
        assert client.get(url).status_code == 200, url
    page = client.get("/papers/tidepool/reviews/s1?by=aB3d")
    assert "outside the data folder" in page.text and "FIRST ROUND" not in page.text
    client.post("/papers/tidepool/reviews/adopt")
    assert "FIRST ROUND" in client.get("/papers/tidepool/reviews/s1?by=aB3d").text
    assert "SECOND ROUND" in client.get("/papers/tidepool/reviews/s2?by=aB3d").text      # same name, other round


# ---------------------------------------------------------------- concurrent changes
def test_no_note_is_lost_when_many_tabs_write(app, ws, paper_at):
    paper_at("preparing")
    answers = []

    def work(worker):
        client = app.test_client()
        for i in range(5):
            answers.append(client.post("/papers/lantern/log", data={"text": f"n{worker}-{i}"}).status_code)
    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert answers == [302] * 40
    assert len([e for e in store.load(ws, "lantern")["log"] if re.match(r"n\d-\d", e["text"])]) == 40


def test_the_details_form_changes_only_what_the_user_changed(client, ws, paper_at):
    paper_at("preparing")
    page = client.get("/papers/lantern").text
    was = json.loads(re.search(r'name="was" value="([^"]*)"', page).group(1).replace("&#34;", '"').replace("&#39;", "'"))
    with store.edit(ws, "lantern") as paper:                    # meanwhile, a sync or another tab
        store.update_details(paper, {"title": "The new title", "areas": ["ml"]})
    form = {**{k: was[k] for k in ("title", "github", "overleaf", "latex_dir", "main_tex", "pdf")}, "name": "Lantern",
            "areas": was["areas"], "dirs": "", "notes": "my note\r\nline two", "was": json.dumps(was)}
    client.post("/papers/lantern/details", data=form)
    paper = store.load(ws, "lantern")
    assert paper["title"] == "The new title" and paper["areas"] == ["ml"] and paper["notes"] == "my note\nline two"


def test_a_stale_deadline_button_does_not_hit_the_wrong_one(client, ws, paper_at):
    paper_at("preparing")
    for label, date in (("Poster", "2030-01-02"), ("Slides", "2030-01-03")):
        client.post("/papers/lantern/deadline", data={"label": label, "date": date})
    client.post("/papers/lantern/deadline", data={"op": "remove", "index": "0", "label": "Poster"})
    client.post("/papers/lantern/deadline", data={"op": "remove", "index": "0", "label": "Poster"})
    assert [d["label"] for d in store.load(ws, "lantern")["deadlines"]] == ["Slides"]


# ---------------------------------------------------------------- names, files, reviews
def test_names_in_any_script_can_be_used(client, ws):
    for name in ("论文", "研究", "Ünïcode", "Ünïcode"):
        client.post("/papers", data={"name": name})
    assert {p["slug"]: p["name"] for p in store.load_all(ws)} == {"paper": "论文", "paper-2": "研究", "unicode": "Ünïcode",
                                                                   "unicode-2": "Ünïcode"}
    page = client.post("/papers", data={"name": "x", "slug": "paper"}, follow_redirects=True)
    assert "already exists" in page.text


def test_the_submitted_pdf_can_be_uploaded_and_opened(client, ws, paper_at):
    sub_id = paper_at("submitted")["submissions"][0]["id"]
    url = f"/papers/lantern/versions/{sub_id}"
    for data in (b"", b"<html>not a pdf"):
        page = client.post(url, data={"pdf": (io.BytesIO(data), "x.pdf")}, follow_redirects=True)
        assert 'class="toast error"' in page.text
    client.post(url, data={"pdf": (io.BytesIO(PDF), "x.pdf")})
    answer = client.get(url + ".pdf")
    assert answer.data == PDF and answer.mimetype == "application/pdf"
    assert client.post("/papers/lantern/versions/other", data={"pdf": (io.BytesIO(PDF), "x.pdf")}).status_code == 404


def test_review_texts_with_odd_reviewer_names(client, ws, paper_at):
    paper = paper_at("submitted")
    sub_id = paper["submissions"][0]["id"]
    with store.edit(ws, "lantern") as paper:
        for name in ("R/1", "..", "a?b&c", "评审"):
            review = store.add_review(paper, name, {"overall": 3})
            review["file"] = store.write_review(ws, paper, store.current(paper), name, f"by {name}!")
        folder = store.review_dir(ws, "lantern", sub_id)
        (folder / "meta-review.md").write_text("the meta text")
    page = client.get("/papers/lantern").text
    links = [link.replace("&amp;", "&") for link in re.findall(r'href="(/papers/lantern/reviews/[^"]+)"', page)]
    texts = "".join(client.get(link).text for link in links).replace("&amp;", "&")
    assert len(links) == 5 and all(f"by {name}!" in texts for name in ("R/1", "..", "a?b&c", "评审")) and "the meta text" in texts
    assert client.get(f"/papers/lantern/reviews/{sub_id}/discussion").status_code == 404
    assert client.get(f"/papers/lantern/reviews/{sub_id}/import.json").status_code == 404


def test_the_headings_of_a_review_text(client, ws, paper_at):
    paper_at("reviews")
    with store.edit(ws, "lantern") as paper:
        sub = store.current(paper)
        text = ("# Review by R2\n\nOverall: 3\nConfidence: 4\n\n## Weaknesses\n\n<b>none</b>\n```\n# a comment\n```\n#hashtag\n"
                "### Minor\n")
        next(r for r in sub["reviews"] if r["reviewer"] == "R2")["file"] = store.write_review(ws, paper, sub, "R2", text)
    page = client.get(f"/papers/lantern/reviews/{sub['id']}?by=R2").text
    shown = page[page.index('class="review-text"'):]
    assert ("<p>Overall: 3\nConfidence: 4</p><h2>Weaknesses</h2><p>&lt;b&gt;none&lt;/b&gt;\n```\n# a comment\n```\n#hashtag</p>"
            "<h3>Minor</h3>") in shown
    assert "Review by R2" not in shown                  # the page has that heading already


def test_deleting_a_paper(client, ws, paper_at):
    paper_at("submitted")
    page = client.post("/papers/lantern/delete", follow_redirects=True)
    assert "Removed Lantern" in page.text and store.load_all(ws) == [] and list((ws.local / "trash").iterdir())


def test_estimates_can_be_switched_off(client, ws, paper_at, catalogue):
    paper_at("reviews")
    guesses = ("Chance of acceptance", "The alternative is to revise", "The model puts these scores")
    page = client.get("/papers/lantern").text
    assert all(guess in page for guess in guesses)
    ws.save_settings({**ws.settings(), "show_estimates": False})
    for url in ("/papers/lantern", "/"):
        page = client.get(url).text
        assert not [guess for guess in guesses if guess in page]


def test_no_estimate_once_the_outcome_is_known(client, paper_at):
    paper_at("accepted")
    assert "Chance of acceptance" not in client.get("/papers/lantern").text


def test_a_rebuttal_that_is_due_anywhere_on_earth_is_also_shown_in_the_users_time(client, ws, paper_at):
    paper_at("reviews")
    ws.save_settings({"timezone": "Asia/Tokyo"})
    client.post("/papers/lantern/rebuttal", data={"step": "start", "due": "2090-01-20", "aoe": "1"})
    with store.edit(ws, "lantern") as paper:            # near enough to be on the page
        paper["submissions"][-1]["rebuttal"]["due"] = due = (dt.date.today() + dt.timedelta(days=9)).isoformat()
    page = client.get("/papers/lantern").text
    assert f"{common.fmt_day(due)} (AoE), which is" in page and "20:59 for you" in page


def test_a_form_of_an_import_cannot_confuse_the_page(client, ws, paper_at):
    """Keys that repeat, or that are also names of other inputs, and limits that overflow."""
    paper_at("preparing")
    fields = [{"key": key, "label": key, "min": 1, "max": 5} for key in ("name", "date", "name", "score")]
    with store.edit(ws, "lantern") as paper:
        store.submit(ws, paper, "Tiny Workshop", form_fields=[*fields, {"key": "wide", "min": -1e308, "max": 1e308}])
        store.add_review(paper, "R1", {"name": 1, "score": 5, "wide": 0})
        store.add_review(paper, "R2", {"name": 5})
    page = client.get("/papers/lantern")
    ids = re.findall(r'\sid="([^"]+)"', page.text)
    assert page.status_code == 200 and len(ids) == len(set(ids)) and "score_wide" not in page.text


def test_files_that_cannot_be_written_are_explained(client, ws, paper_at, tmp_path):
    sub_id = paper_at("submitted")["submissions"][0]["id"]
    (tmp_path / "r1.md").write_text("Overall: 3\n")
    for folder in (ws.versions_dir, ws.reviews_dir):
        folder.rmdir()
        folder.write_text("in the way")
    for path, data in ((f"versions/{sub_id}", {"pdf": (io.BytesIO(PDF), "x.pdf")}),
                       ("reviews/import", {"folder": str(tmp_path)})):
        page = client.post(f"/papers/lantern/{path}", data=data, follow_redirects=True)
        assert page.status_code == 200 and re.search(r'class="toast error".*could not be', page.text), path


def test_a_folder_that_goes_away_is_not_an_empty_one(client, ws, paper_at):
    paper_at("reviews")
    ws.root.rename(ws.root.with_name("unplugged"))
    for answer in (client.get("/"), client.get("/papers/lantern"), client.get("/deadlines"), client.get("/nope"),
                   client.post("/papers", data={"name": "New"}), client.post("/refresh")):
        assert answer.status_code == 503 and "does not exist" in answer.text and "No papers yet" not in answer.text
    assert client.get("/static/css/app.css").status_code == 200 and not ws.root.exists()
    ws.root.with_name("unplugged").rename(ws.root)
    assert "Lantern" in client.get("/").text


# ---------------------------------------------------------------- deadlines
@pytest.mark.parametrize("zone", ["Asia/Tokyo", "UTC", "America/Los_Angeles", "Pacific/Kiritimati"])
def test_a_personal_deadline_shows_the_day_that_was_entered(client, ws, paper_at, zone):
    paper_at("reviews")
    ws.save_settings({**ws.settings(), "timezone": zone})
    day = dt.date.today() + dt.timedelta(days=30)
    client.post("/papers/lantern/deadline", data={"label": "Poster", "date": day.isoformat()})
    client.post("/papers/lantern/rebuttal", data={"step": "start", "due": day.isoformat()})
    page = client.get("/papers/lantern").text
    assert page.count(f"{common.fmt_day(day, False)} · in ") == 2
    rows = re.findall(r'class="when">\w+ (\d+)<', client.get("/deadlines?show=mine").text)
    assert rows == [str(day.day)] * 2


def test_an_aoe_deadline_is_shown_in_the_users_zone(client, ws, paper_at):
    paper_at("preparing")
    ws.save_settings({**ws.settings(), "timezone": "Asia/Tokyo"})
    day = dt.date.today() + dt.timedelta(days=30)
    client.post("/papers/lantern/deadline", data={"label": "Camera-ready", "date": day.isoformat(), "aoe": "1"})
    assert store.load(ws, "lantern")["deadlines"][0]["tz"] == "aoe"
    page = client.get("/deadlines").text
    next_day = day + dt.timedelta(days=1)
    assert "20:59 the next day" in page and f'class="when">{next_day:%a} {next_day.day}<' in page


def test_conference_deadlines_have_a_time(client, ws, paper_at, catalogue):
    """23:59 AoE is 06:59 of the next day in New York: the bare day would be read as one evening too much."""
    ws.save_settings({**ws.settings(), "timezone": "America/New_York"})
    client.post("/papers", data={"name": "Lantern", "areas": ["nlp"]})
    day = dt.date.today() + dt.timedelta(days=21)                                   # ICML in the sample
    shown = re.compile(rf"{day:%b} {day.day}(, {day.year})?, 0[67]:59")             # 07:59 in summer
    for url in ("/papers/lantern", "/venues", "/venues/ICML"):
        assert shown.search(client.get(url).text), url
    paper_at("submitted", "mosaic")
    assert re.search(r'class="when">\w+ \d+, 0[67]:59<', client.get("/").text)
    page = client.get("/deadlines").text
    assert "06:59 · AoE" in page or "07:59 · AoE" in page
    assert "not-mobile" not in page.replace("only-mobile", "") and "Venue data from" in page


def test_what_was_missed_stays_until_it_is_done(client, ws, paper_at):
    paper_at("rebuttal")
    late, ago = dt.date.today() - dt.timedelta(days=5), re.compile(r"[456] days ago")       # it is another day in some zones
    client.post("/papers/lantern/rebuttal", data={"step": "start", "due": late.isoformat()})
    client.post("/papers/lantern/deadline", data={"label": "Send the draft", "date": late.isoformat()})
    page = client.get("/papers/lantern").text
    assert page.count(">overdue<") == 2 and re.search(ago.pattern + "</span>", page)
    for url in ("/", "/deadlines", "/deadlines?show=mine"):
        assert "Send the draft" in client.get(url).text and ago.search(client.get(url).text), url
    client.post("/papers/lantern/deadline", data={"op": "toggle", "index": 0, "label": "Send the draft"})
    client.post("/papers/lantern/rebuttal", data={"step": "sent"})
    assert not ago.search(client.get("/deadlines").text)


def test_redirects_stay_inside_the_app(app):
    with app.test_request_context("/", method="POST", data={"next": "/venues?q=x"}):
        assert common.back("papers.index").location == "/venues?q=x"
    for bad in ("//evil.example", "https://evil.example", "/\\evil.example", "javascript:alert(1)", "", "/x\nSet-Cookie: a=b"):
        with app.test_request_context("/", method="POST", data={"next": bad}):
            assert common.back("papers.index").location == "/"
