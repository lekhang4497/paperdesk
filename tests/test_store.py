"""Records: life cycle, validation, files, paths of this computer, concurrent changes."""
from __future__ import annotations

import copy
import datetime as dt
import os
import subprocess
import sys
import threading
import time

import pytest
import yaml

from paperdesk import config, store
from paperdesk.errors import ActionError, RecordError
from paperdesk.workspace import Workspace, read_yaml

PDF = b"%PDF-1.4 small"


# ---------------------------------------------------------------- life cycle
def test_a_paper_walks_through_its_life(ws, paper_at):
    paper = paper_at("published")
    assert paper["status"] == "published" and paper["round"] == 1
    sub = store.current(paper)
    assert sub["decision"]["track"] == "Main" and store.primary_scores(sub) == [3, 4, 2.5]
    assert [e["text"] for e in paper["log"]][:3] == ["Paper added", "Submitted to ARR October 2026 (#123)",
                                                    "Reviews received from ARR October 2026"]


@pytest.mark.parametrize("result", ["rejected", "desk-rejected", "withdrawn", "resubmit"])
def test_any_other_outcome_starts_a_new_round_and_can_be_undone(ws, paper_at, result):
    paper_at("awaiting")
    with store.edit(ws, "lantern") as paper:
        store.decide(ws, paper, result, "2026-12-01")
    paper = store.load(ws, "lantern")
    assert (paper["status"], paper["round"]) == ("preparing", 2) and store.current(paper) is None
    with store.edit(ws, "lantern") as paper:
        store.reopen(paper)
    paper = store.load(ws, "lantern")
    assert (paper["status"], paper["round"]) == ("awaiting", 1) and not store.can_reopen(paper)


def test_correcting_an_outcome_moves_nothing(ws, paper_at):
    paper_at("awaiting")
    with store.edit(ws, "lantern") as paper:
        sub = paper["submissions"][0]["id"]
        with pytest.raises(ActionError, match="no recorded outcome"):
            store.correct_outcome(paper, sub, "rejected")
        store.decide(ws, paper, "resubmit", "2026-12-01")
        with pytest.raises(ActionError, match="Undo the last outcome"):         # the paper would have to move
            store.correct_outcome(paper, sub, "accepted")
        store.correct_outcome(paper, sub, "withdrawn")
    paper = store.load(ws, "lantern")
    assert paper["submissions"][0]["decision"] == {"result": "withdrawn", "date": "2026-12-01", "track": "", "note": ""}
    assert (paper["status"], paper["round"]) == ("preparing", 2) and paper["log"][-1]["text"].endswith("Withdrawn")


def test_steps_out_of_order_are_refused_and_change_nothing(ws, paper_at):
    paper_at("preparing")
    before = (ws.papers_dir / "lantern.yaml").read_text()
    for action in (store.rebuttal_sent, store.skip_rebuttal, store.mark_published, store.reopen, store.record_meta,
                   lambda p: store.commit(p, "ACL 2027"), lambda p: store.decide(ws, p, "accepted"),
                   lambda p: store.submit(ws, p, " "), lambda p: store.submit(ws, p, "ICLR", form="nope")):
        with pytest.raises(ActionError), store.edit(ws, "lantern") as paper:
            action(paper)
    assert (ws.papers_dir / "lantern.yaml").read_text() == before


def test_rebuttal_can_be_marked_as_sent_after_the_paper_moved_on(ws, paper_at):
    paper_at("rebuttal")
    with store.edit(ws, "lantern") as paper:
        store.record_meta(paper, 3)
        store.rebuttal_sent(paper, "2026-12-01")
    assert store.current(store.load(ws, "lantern"))["rebuttal"]["sent"] == "2026-12-01"


@pytest.mark.parametrize("score", ["99", "nan", "inf", "-1", "good"])
def test_scores_must_be_on_the_scale(ws, paper_at, score):
    paper_at("reviews")
    with pytest.raises(ActionError), store.edit(ws, "lantern") as paper:
        store.record_meta(paper, score)
    with pytest.raises(ActionError), store.edit(ws, "lantern") as paper:
        store.add_review(paper, "R9", {"overall": score})


def test_replacing_a_review_keeps_its_text_and_id(ws, paper_at):
    paper_at("submitted")
    with store.edit(ws, "lantern") as paper:
        store.add_review(paper, "aB3d", {"overall": 3}, file="reviews/lantern/x/aB3d.md")["id"] = "note1"
        store.add_review(paper, "aB3d", {"overall": 3.5})
    assert store.current(store.load(ws, "lantern"))["reviews"] == [
        {"reviewer": "aB3d", "scores": {"overall": 3.5}, "file": "reviews/lantern/x/aB3d.md", "id": "note1"}]


def test_one_corrected_score_leaves_the_others(ws, paper_at):
    """A reviewer raises the score after the rebuttal, and the user types in that one."""
    paper_at("reviews")
    with store.edit(ws, "lantern") as paper:
        store.add_review(paper, "aB3d", {"soundness": 3})
        store.add_review(paper, "aB3d", {"overall": 3.5, "soundness": ""})
    review = store.load(ws, "lantern")["submissions"][0]["reviews"][0]
    assert review["scores"] == {"overall": 3.5, "confidence": 4, "soundness": 3}


def test_a_recorded_submission_can_be_corrected(ws, paper_at):
    paper_at("submitted")
    with store.edit(ws, "lantern") as paper:
        store.edit_submission(paper, "ICLR", "2028", "77", "openreview.net/forum?id=abc", "2026-10-01", form="iclr")
    sub = store.load(ws, "lantern")["submissions"][0]
    assert (sub["venue"], sub["edition"], sub["number"], sub["submitted"], sub["form"], sub["target"]) == (
        "ICLR", "2028", "77", "2026-10-01", "iclr", "")
    assert sub["url"] == "https://openreview.net/forum?id=abc" and sub["version"]
    with store.edit(ws, "lantern") as paper:
        assert paper["log"][-1]["text"] == "Submission corrected: ARR October 2026 is ICLR 2028"
        store.add_review(paper, "R1", {"rating": 6})
        store.edit_submission(paper, "ICLR", "2028", target="", form="iclr")
        assert paper["submissions"][0]["submitted"] == "2026-10-01" and paper["log"][-1]["text"] == "Submission corrected"
        with pytest.raises(ActionError, match="reviews already"):
            store.edit_submission(paper, "ARR", "October 2026", form="arr")
        with pytest.raises(ActionError, match="Name the venue"):
            store.edit_submission(paper, " ")


def test_the_due_date_of_a_rebuttal_can_change(ws, paper_at):
    paper_at("rebuttal")
    with store.edit(ws, "lantern") as paper:
        store.start_rebuttal(paper, "2030-02-01", tz="aoe")
    paper = store.load(ws, "lantern")
    assert paper["status"] == "rebuttal" and paper["submissions"][0]["rebuttal"]["due"] == "2030-02-01"
    assert paper["log"][-1]["text"] == "Rebuttal changed (due Feb 1, 2030)"


def test_undo_takes_one_step_at_a_time(ws, paper_at):
    paper_at("published")
    with store.edit(ws, "lantern") as paper:
        decision = dict(paper["submissions"][0]["decision"])
        store.reopen(paper)
        assert paper["status"] == "accepted" and paper["submissions"][0]["decision"] == decision
        store.reopen(paper)
        assert paper["status"] == "awaiting" and paper["submissions"][0]["decision"] == {}


def test_a_review_without_a_name_replaces_no_other(ws, paper_at):
    paper = paper_at("submitted")
    store.add_review(paper, "R1", {"overall": 2})
    store.add_review(paper, "R2", {"overall": 3})
    store.remove_review(paper, "R1")
    assert store.add_review(paper, "", {"overall": 4})["reviewer"] == "R3"
    assert store.primary_scores(store.current(paper)) == [3, 4]


def test_areas_are_checked_everywhere(ws):
    paper = store.create(ws, "lantern", "Lantern", areas=["nlp", "astrology", "nlp"])
    assert paper["areas"] == ["nlp"]
    paper["areas"].append("from-a-newer-version")
    store.update_details(paper, {"areas": ["cv", "astrology"]})
    assert paper["areas"] == ["cv", "from-a-newer-version"]


# ---------------------------------------------------------------- ids and names
def test_submission_ids_are_random_and_old_ones_stay_valid(ws, paper_at):
    paper = paper_at("submitted")
    assert store.SUBMISSION_ID.fullmatch(paper["submissions"][0]["id"]) and len(paper["submissions"][0]["id"]) == 7
    assert store.new_submission_id(paper) != paper["submissions"][0]["id"]
    paper["submissions"][0]["id"] = "s1"
    assert store.validate(paper) == []


@pytest.mark.parametrize("bad", ["../../../ESCAPED", "a/b", "s1\n", "", "x" * 41, "s 1", ".."])
def test_unsafe_submission_ids_never_reach_the_disk(ws, paper_at, pdf_file, bad):
    paper = paper_at("reviews")
    paper["submissions"][0]["id"] = bad
    paper["submissions"][0].pop("version")
    paper["paper"]["pdf"] = str(pdf_file)
    assert store.validate(paper)
    with pytest.raises(ActionError):
        store.save(ws, paper)
    with pytest.raises(ActionError):
        store.freeze_version(ws, paper, paper["submissions"][0])
    with pytest.raises(ActionError):
        store.review_dir(ws, "lantern", bad)
    assert not [p for p in ws.root.parent.rglob("*ESCAPED*")]


def test_paper_ids(ws):
    assert store.slugify("Ünïcode Paper") == "unicode-paper"
    assert store.slugify("Đề tài nghiên cứu") == "de-tai-nghien-cuu"
    assert store.slugify("论文") == "paper" and store.slugify("con") == "con-paper"
    store.create(ws, store.unique_slug(ws, "论文"), "论文")
    assert store.unique_slug(ws, "研究") == "paper-2"
    for bad in ("abc\n", "../x", "ABC", "", "con", "-a"):
        with pytest.raises(ActionError):
            store.create(ws, bad, "x")
    with pytest.raises(ActionError, match="already exists"):
        store.create(ws, "paper", "x")


# ---------------------------------------------------------------- broken and odd records
BROKEN = {
    "an empty file": "",                # what a full disk or a power cut leaves behind; not a paper without a title
    "only a comment": "# later\n",
    "syntax error": "name: [unclosed\n",
    "merge markers": "name: a\n<<<<<<< HEAD\nstatus: reviews\n=======\nstatus: rebuttal\n>>>>>>> x\n",
    "a list": "- a\n- b\n",
    "a single word": "hello\n",
    "project is text": "name: a\nproject: foo\n",
    "submissions is text": "name: a\nsubmissions: foo\n",
    "unknown status": "name: a\nstatus: lost\n",
    "under review without a submission": "name: a\nstatus: submitted\n",
    "awaiting after a rejection": "status: awaiting\nsubmissions:\n- {id: s1, venue: X, decision: {result: rejected}}\n",
    "same submission id twice": "submissions:\n- {id: s1, venue: X, decision: {result: rejected}}\n- {id: s1, venue: Y}\n",
    "unsafe submission id": "status: reviews\nsubmissions:\n- {id: ../../../ESCAPED, venue: X}\n",
    "deadline that is no date": "name: a\ndeadlines:\n- {label: x, date: soon}\n",
    "deadline without a date": "name: a\ndeadlines:\n- {label: x}\n",
    "date that does not exist": "name: a\ndeadlines:\n- {label: x, date: 2026-02-31}\n",
    "score that is a word": "status: reviews\nsubmissions:\n- {id: s1, venue: X, reviews: [{scores: {score: high}}]}\n",
    "score with 400 digits": "submissions:\n- {id: s1, venue: X, reviews: [{scores: {score: " + "9" * 400 + "}}]}\n",
    "endless round": "round: .inf\n",
    "deadline at the end of the calendar": "deadlines:\n- {label: x, date: 9999-12-31}\n",
    "rebuttal due in the year 26": "status: rebuttal\nsubmissions:\n- {id: s1, venue: X, rebuttal: {due: 0026-01-20}}\n",
    "an alias that contains itself": "a: &a [*a]\n",
    "nested aliases": "a: &a [x, x, x]\nb: &b [*a, *a, *a]\nc: [*b, *b, *b]\n",
    "an anchor nobody uses": "name: &x Lantern\n",
    "very deep nesting": "future: " + "[" * 900 + "]" * 900 + "\n",
}


@pytest.mark.parametrize("text", BROKEN.values(), ids=BROKEN.keys())
def test_a_broken_record_is_left_out_and_reported(ws, paper_at, text):
    paper_at("reviews")
    (ws.papers_dir / "bad.yaml").write_text(text)
    assert [p["slug"] for p in store.load_all(ws)] == ["lantern"]
    problem, = store.broken(ws)
    assert problem["file"] == "papers/bad.yaml" and problem["error"]
    with pytest.raises(RecordError):
        store.load(ws, "bad")
    with pytest.raises(ActionError), store.edit(ws, "bad"):
        pass
    assert (ws.papers_dir / "bad.yaml").read_text() == text


def test_a_record_that_git_is_writing_right_now(ws, paper_at):
    """git makes the file and then fills it; a page that is loaded in between must not call it broken."""
    paper_at("reviews")
    path = ws.papers_dir / "lantern.yaml"
    data = path.read_bytes()
    path.write_bytes(b"")
    timer = threading.Timer(0.03, path.write_bytes, [data])
    timer.start()
    assert len(store.load(ws, "lantern")["submissions"]) == 1
    timer.join()


def test_the_reason_names_the_line_but_never_quotes_the_file(ws):
    (ws.papers_dir / "bad.yaml").write_text("name: a\ntitle: b\nsecret text: [\n")
    error = store.broken(ws)[0]["error"]
    assert "line" in error and "secret text" not in error
    (ws.papers_dir / "bad.yaml").write_text(BROKEN["merge markers"])
    assert "line 2" in store.broken(ws)[0]["error"]


ODD = {
    "numbers instead of text": ("name: 2027\nstatus: submitted\nsubmissions:\n- {id: s1, venue: ICML, edition: 2027}\n",
                                lambda p: p["name"] == "2027" and store.venue_label(p["submissions"][0]) == "ICML 2027"),
    "empty lists": ("name: a\nstatus: reviews\nareas:\ndeadlines:\nlog:\nsubmissions:\n- {id: s1, venue: ICML, reviews: }\n",
                    lambda p: p["submissions"][0]["reviews"] == [] and p["log"] == []),
    "review without a name": ("status: reviews\nsubmissions:\n- {id: s1, venue: X, reviews: [{scores: {score: 3}}]}\n",
                              lambda p: p["submissions"][0]["reviews"][0]["reviewer"] == "R1"),
    "submission without an id": ("status: reviews\nsubmissions:\n- {venue: X}\n", lambda p: p["submissions"][0]["id"] == "s1"),
    "unknown form and outcome": ("submissions:\n- {id: s1, venue: X, form: cvpr, decision: {result: desk-reject}}\n",
                                 lambda p: store.form_of(p["submissions"][0])["primary"] == "score"),
    "log without a date": ("log:\n- {text: hi, date: }\n- just text\n",
                           lambda p: p["log"][1] == {"date": "", "text": "just text"}),
    "scores an older version could save": (
        "status: reviews\nsubmissions:\n- {id: s1, venue: X, meta: {score: .nan, note: n}, reviews: [{scores: {score: .inf}}]}\n",
        lambda p: p["submissions"][0]["meta"] == {"note": "n"} and store.primary_scores(p["submissions"][0]) == []),
    "two reviews by the same reviewer": (
        "submissions:\n- {id: s1, venue: X, reviews: [{reviewer: R1}, {reviewer: R1}, {reviewer: R1 (2)}, {}]}\n",
        lambda p: [r["reviewer"] for r in p["submissions"][0]["reviews"]] == ["R1", "R1 (3)", "R1 (2)", "R4"]),
    "a review without a name before R1": (
        "status: reviews\nsubmissions:\n- {id: s1, venue: X, reviews: [{}, {reviewer: R1}]}\n",
        lambda p: [r["reviewer"] for r in p["submissions"][0]["reviews"]] == ["R2", "R1"]),
    "words with & and *": ("name: R&D *new*\nnotes: 'see &a and *b'\n", lambda p: p["name"] == "R&D *new*"),
    "a score in quotes": ("status: reviews\nsubmissions:\n- {id: s1, venue: X, reviews: [{scores: {score: '3.5'}}]}\n",
                          lambda p: store.primary_scores(p["submissions"][0]) == [3.5]),
}


@pytest.mark.parametrize("text,check", ODD.values(), ids=ODD.keys())
def test_harmless_slips_of_a_hand_edit_are_repaired(ws, text, check):
    (ws.papers_dir / "odd.yaml").write_text(text)
    assert check(store.load(ws, "odd")) and store.broken(ws) == []


def test_a_tiny_file_cannot_keep_the_app_busy(ws):
    """Every level of these aliases stands for nine times as many values; nine levels would be 400 million."""
    levels = [f"{b}: &{b} [{','.join([f'*{a}'] * 9)}]\n" for a, b in zip("abcdefgh", "bcdefghi", strict=True)]
    (ws.papers_dir / "bomb.yaml").write_text("a: &a [x,x,x,x,x,x,x,x,x]\n" + "".join(levels))
    began = time.monotonic()
    assert "line 1" in store.broken(ws)[0]["error"] and time.monotonic() - began < 2


WEIRD = [None, "", 0, -1, True, "x", [], [1], [[1]], {}, {"a": 1}, [None], [{}], "2026-13-45", "9999-12-31", 10**400, 1e300, b"x"]


def test_no_value_in_a_record_can_raise_anything_but_a_record_error(ws, paper_at):
    """Whatever stands in one place, the record is used or reported, and one that is used can be saved again. Each place gets
    every sixth of the values, to keep this quick."""
    paper_at("awaiting")
    with store.edit(ws, "lantern") as paper:
        store.record_meta(paper, 3)
        store.commit(paper, "ACL 2027")
        store.add_deadline(paper, "Poster", "2027-01-20")
        paper["submissions"][0]["form_fields"] = [{"key": "overall", "min": 1, "max": 5}]
    good = read_yaml(ws.papers_dir / "lantern.yaml")

    def places(node, before=()):
        for key in node if isinstance(node, dict) else range(len(node)) if isinstance(node, list) else ():
            yield (*before, key)
            yield from places(node[key], (*before, key))
    used = 0
    for number, place in enumerate(places(good)):
        for value in WEIRD[number % 6::6]:
            data = copy.deepcopy(good)
            box = data
            for key in place[:-1]:
                box = box[key]
            box[place[-1]] = value
            assert isinstance(store.validate(data, strict=True), list)
            try:
                paper = store.parse_record(yaml.safe_dump(data), "lantern")
            except RecordError as exc:
                assert exc.problems and exc.file == "papers/lantern.yaml"
                continue
            used += 1
            assert store.validate(paper) == [], (place, value)
            assert store.parse_record(store.dump_record(paper), "lantern")["submissions"] is not None
    assert used > 80


def test_a_strict_check_finds_what_a_program_should_not_write(ws, paper_at):
    paper = paper_at("published")
    assert store.validate(paper, strict=True) == []
    sub = paper["submissions"][0]
    sub["submitted"], sub["decision"]["date"], sub["rebuttal"]["sent"] = "soon", "2026-02-31", "0026-01-01"
    sub["version"]["kept"], sub["commitment"] = 7, {"venue": "ACL", "date": "x"}
    sub["meta"] = {"date": "x", "score": float("nan")}
    sub["reviews"][1]["reviewer"] = "aB3d"
    sub["form_fields"] = [{"key": "a", "min": 1, "max": 5}, {"key": "a", "min": 1, "max": 5}]
    paper["log"][0]["date"] = "yesterday"
    assert store.validate(paper) == []                      # a hand-written record like this is still shown
    paper["status"] = "lost"
    with pytest.raises(ActionError, match="status should be"):
        store.dump_record(paper)
    paper["status"] = "published"
    text = "\n".join(store.validate(paper, strict=True))
    for part in ("submitted: 'soon'", "decision: date", "Check the year of '0026-01-01'", "kept", "meta: date",
                 "score is not a finite", "commitment: date", "two reviews by aB3d", "form_fields", "log: date"):
        assert part in text, part


@pytest.mark.parametrize("date", ["9999-12-31", "0026-01-20", "1989-12-31", "2101-01-01"])
def test_dates_with_a_mistyped_year_are_refused(ws, paper_at, date):
    paper_at("reviews")
    for action in (lambda p: store.add_deadline(p, "x", date), lambda p: store.start_rebuttal(p, date, tz="aoe"),
                   lambda p: store.record_meta(p, 3, date)):
        with pytest.raises(ActionError, match="year"), store.edit(ws, "lantern") as paper:
            action(paper)
    assert store.clean_date("1990-01-01") == "1990-01-01" and store.clean_date(dt.datetime(2100, 12, 31, 9)) == "2100-12-31"


def test_a_record_that_could_not_be_read_again_is_not_saved(ws, paper_at, monkeypatch):
    monkeypatch.setattr(store, "MAX_RECORD", 1_000_000)
    paper_at("preparing")
    before = (ws.papers_dir / "lantern.yaml").read_bytes()
    with pytest.raises(ActionError, match="larger than 1 MB"), store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"notes": "é" * 510_000, "dirs": ["/tmp/x"]})       # bytes count, not letters
    assert (ws.papers_dir / "lantern.yaml").read_bytes() == before and store.load(ws, "lantern")["project"]["dirs"] == []


def test_files_that_would_be_ignored_are_reported(ws):
    for name in ("My Paper.yaml", "ok.yml", "lantern (conflicted copy).yaml"):
        (ws.papers_dir / name).write_text("name: hidden\n")
    (ws.papers_dir / ".lantern.yaml.1.tmp").write_text("x")
    assert store.load_all(ws) == [] and len(store.broken(ws)) == 3


def test_broken_settings_files_are_reported(ws):
    ws.settings_file.write_text("timezone: Tokyo\n")
    (ws.root / "extras.yaml").write_text("dates: [\n")
    (ws.root / "calibration.yaml").write_text("- a\n")
    assert [p["file"] for p in store.broken(ws)] == ["settings.yaml", "extras.yaml", "calibration.yaml"]


@pytest.mark.skipif(sys.platform == "win32", reason="links need special rights on Windows")
def test_a_linked_record_is_not_followed_out_of_the_folder(ws, tmp_path):
    (tmp_path / "private.yaml").write_text("name: private\n")
    (ws.papers_dir / "link.yaml").symlink_to(tmp_path / "private.yaml")
    assert store.load_all(ws) == [] and "link" in store.broken(ws)[0]["error"]


def test_unknown_keys_survive(ws):
    (ws.papers_dir / "lantern.yaml").write_text(
        "name: Lantern\nfuture: {a: [1, 2]}\npaper: {main_tex: a.tex, template: acl}\nstatus: reviews\n"
        "submissions:\n- {id: s1, venue: X, mood: good, reviews: [{reviewer: R1, stars: 5}]}\n")
    with store.edit(ws, "lantern") as paper:
        store.add_log(paper, "note")
    raw = read_yaml(ws.papers_dir / "lantern.yaml")
    assert raw["future"] == {"a": [1, 2]} and raw["paper"]["template"] == "acl"
    assert raw["submissions"][0]["mood"] == "good" and raw["submissions"][0]["reviews"][0]["stars"] == 5


@pytest.mark.parametrize("text", ["a\u0085b", "a\u2028b\u2029c", "line\n\nline\n  indented: yes\n", "tab\tend ", "\ufeffx",
                                  "- a: b #c", "'\"\\", "2026-01-01", "yes", "1e3", "\x07bell",
                                  "📄 é ﬁ", "x" * 300 + " y" * 200, "a\r\nb"])
def test_any_text_comes_back_as_it_was_saved(ws, text):
    paper = store.create(ws, "lantern", "Lantern")
    paper["notes"] = text
    paper["log"].append({"date": "2026-01-01", "text": text})
    store.save(ws, paper)
    again = store.load(ws, "lantern", fresh=True)
    assert again["notes"] == text and again["log"][-1]["text"] == text
    assert yaml.safe_load((ws.papers_dir / "lantern.yaml").read_bytes().decode("utf-8"))["notes"] == text


def test_half_characters_cannot_make_a_record_unreadable(ws):
    paper = store.create(ws, "lantern", "Lantern", title="broken \ud83d emoji")
    paper["notes"] = "\udc00"
    store.save(ws, paper)
    assert store.load(ws, "lantern")["notes"] == "\ufffd" and "\ufffd" in store.load(ws, "lantern")["title"]


def test_text_from_a_browser_is_stored_with_unix_line_ends(ws):
    paper = store.create(ws, "lantern", "Lantern")
    store.update_details(paper, {"notes": "one\r\ntwo\r\n"})
    assert paper["notes"] == "one\ntwo"
    store.save(ws, paper)
    assert b"\r" not in (ws.papers_dir / "lantern.yaml").read_bytes()


# ---------------------------------------------------------------- links
@pytest.mark.parametrize("given,kept", [
    ("https://github.com/example/lantern", "https://github.com/example/lantern"),
    ("github.com/example/lantern", "https://github.com/example/lantern"),
    ("git@github.com:example/lantern.git", "https://github.com/example/lantern"),
    ("https://git:olp_secret@git.overleaf.com/0123", "https://git.overleaf.com/0123"),
    ("https://example.org/@ada", "https://example.org/@ada"), ("", ""),
])
def test_web_addresses_are_completed_and_cleaned(given, kept):
    assert store.clean_url(given) == kept


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "JavaScript:alert(document.domain)//", "data:text/html,x", "file:///etc/passwd",
                                 " javascript:alert(1)", "https://", "java\nscript:alert(1)"])
def test_other_kinds_of_links_are_refused(ws, bad):
    paper = store.create(ws, "lantern", "Lantern")
    for key in ("github", "overleaf"):
        with pytest.raises(ActionError, match="https://"):
            store.update_details(paper, {key: bad, "title": "changed"})
    with pytest.raises(ActionError):
        store.submit(ws, paper, "ICLR", url=bad)
    assert not store.is_web_url(bad) and paper["title"] == "" and paper["submissions"] == []


# ---------------------------------------------------------------- paths of this computer
def test_machine_paths_stay_on_this_computer(ws, paper_at, pdf_file, tmp_path):
    paper_at("preparing")
    with store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"dirs": [str(tmp_path / "code")], "latex_dir": str(tmp_path / "tex"), "pdf": str(pdf_file)})
        store.submit(ws, paper, "ICLR", "2027", "iclr")
        store.add_review(paper, "R1", {"rating": 6}, file=str(tmp_path / "r1.md"))
        store.start_rebuttal(paper, "2027-01-20", str(tmp_path / "rebuttal"))
    text = (ws.papers_dir / "lantern.yaml").read_text()
    assert str(tmp_path) not in text
    paper = store.load(ws, "lantern")
    sub = store.current(paper)
    assert paper["project"]["dirs"] == [str(tmp_path / "code")] and paper["paper"]["pdf"] == str(pdf_file)
    assert sub["version"]["latex_dir"] == str(tmp_path / "tex") and sub["rebuttal"]["dir"] == str(tmp_path / "rebuttal")
    assert sub["reviews"][0]["file"] == str(tmp_path / "r1.md")
    assert not store.is_machine_path(sub["version"]["pdf_copy"])

    other = Workspace.create(tmp_path / "second-computer")          # the synced files without .local
    (other.papers_dir / "lantern.yaml").write_text(text)
    there = store.load(other, "lantern")
    assert there["project"]["dirs"] == [] and there["paper"]["pdf"] == "" and "file" not in store.current(there)["reviews"][0]
    assert there["status"] == "rebuttal"


def test_clearing_a_path_really_clears_it(ws, paper_at, pdf_file):
    paper_at("preparing")
    for value in (str(pdf_file), ""):
        with store.edit(ws, "lantern") as paper:
            store.update_details(paper, {"pdf": value})
        assert store.load(ws, "lantern")["paper"]["pdf"] == value
    assert read_yaml(ws.paths_file) == {}


def test_paths_of_other_systems_are_recognised():
    for path in ("/home/ada/x", "C:\\Users\\ada\\x", "\\\\server\\share\\x", "~/x"):
        assert store.is_machine_path(path)
    assert not store.is_machine_path("reviews/lantern/s1/aB3d.md")


def test_a_broken_paths_file_is_put_aside(ws, paper_at):
    paper_at("preparing")
    ws.paths_file.write_text("lantern: [\n")
    assert store.load(ws, "lantern")["project"]["dirs"] == []
    with store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"dirs": ["/tmp/x"]})
    assert store.load(ws, "lantern")["project"]["dirs"] == ["/tmp/x"]
    assert len(list(ws.local.glob("paths-broken-*.yaml"))) == 1


# ---------------------------------------------------------------- concurrent changes
def test_changes_from_many_threads_are_all_kept(ws):
    store.create(ws, "lantern", "Lantern")

    def work(worker):
        for i in range(5):
            with store.edit(ws, "lantern") as paper:
                store.add_log(paper, f"note {worker}-{i}")
    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len([e for e in store.load(ws, "lantern")["log"] if e["text"].startswith("note")]) == 40


def test_changes_from_two_processes_are_all_kept(ws):
    store.create(ws, "lantern", "Lantern")
    code = ("import sys; from paperdesk import store; from paperdesk.workspace import Workspace; ws = Workspace(sys.argv[1])\n"
            "for i in range(15):\n    with store.edit(ws, 'lantern') as p: store.add_log(p, f'note {sys.argv[2]}-{i}')")
    running = [subprocess.Popen([sys.executable, "-c", code, str(ws.root), name]) for name in ("a", "b")]
    assert [p.wait(timeout=60) for p in running] == [0, 0]
    assert len([e for e in store.load(ws, "lantern")["log"] if e["text"].startswith("note")]) == 30


def test_papers_of_the_same_name_can_be_added_at_the_same_moment(ws):
    failed = []

    def work():
        for _ in range(4):
            try:
                store.create(ws, None, "Same Name")
            except ActionError as exc:
                failed.append(exc)
    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failed and len(store.load_all(ws)) == 24 and store.exists(ws, "same-name-24")


def test_an_error_inside_an_edit_saves_nothing(ws, paper_at):
    paper_at("reviews")
    before = (ws.papers_dir / "lantern.yaml").read_text()
    with pytest.raises(ZeroDivisionError), store.edit(ws, "lantern") as paper:
        paper["title"] = "half done"
        1 / 0  # noqa: B018
    assert (ws.papers_dir / "lantern.yaml").read_text() == before and store.load(ws, "lantern")["title"] != "half done"


def test_a_loaded_paper_is_the_callers_own_copy(ws, paper_at):
    paper_at("reviews")
    store.load(ws, "lantern")["submissions"][0]["reviews"].clear()
    assert len(store.load(ws, "lantern")["submissions"][0]["reviews"]) == 3


# ---------------------------------------------------------------- versions
def test_the_submitted_pdf_is_kept_when_it_is_a_pdf(ws, paper_at, pdf_file):
    paper_at("preparing")
    with store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"pdf": str(pdf_file)})
        store.submit(ws, paper, "ICLR", "2027", "iclr")
    sub = store.current(store.load(ws, "lantern"))
    copy = sub["version"]["pdf_copy"]
    assert copy == f"versions/lantern/{sub['id']}-iclr-2027.pdf" and (ws.root / copy).read_bytes() == pdf_file.read_bytes()


def test_no_other_file_is_ever_copied(ws, paper_at, tmp_path):
    secret = tmp_path / "secret.pdf"
    secret.write_text("TOP SECRET")
    for i, path in enumerate((secret, "/etc/hostname", tmp_path, tmp_path / "gone.pdf")):
        paper_at("preparing", slug=f"p{i}")
        with store.edit(ws, f"p{i}") as paper:
            store.update_details(paper, {"pdf": str(path)})
            store.submit(ws, paper, "ICLR")
        assert "pdf_copy" not in store.current(store.load(ws, f"p{i}"))["version"]
    assert not list(ws.versions_dir.rglob("*.*"))


def test_a_kept_version_is_never_overwritten(ws, paper_at):
    paper_at("submitted")
    with store.edit(ws, "lantern") as paper:
        sub = store.current(paper)
        first = store.keep_pdf(ws, paper, sub, PDF)
        assert store.keep_pdf(ws, paper, sub, PDF) == first and "extra" not in sub["version"]
        second = store.keep_pdf(ws, paper, sub, PDF + b" v2")
    assert first != second and (ws.root / first).read_bytes() == PDF and (ws.root / second).read_bytes() == PDF + b" v2"
    assert store.current(store.load(ws, "lantern"))["version"]["extra"][0]["file"] == first
    with pytest.raises(ActionError, match="not a PDF"):
        store.keep_pdf(ws, paper, sub, b"<html>")


def test_a_deleted_paper_goes_to_the_trash_with_its_files(ws, paper_at):
    paper_at("submitted")
    with store.edit(ws, "lantern") as paper:
        store.keep_pdf(ws, paper, store.current(paper), PDF)
        store.write_review(ws, paper, store.current(paper), "R1", "text")
        store.update_details(paper, {"dirs": ["/tmp/x"]})
    trash = store.delete(ws, "lantern")
    assert sorted(p.name for p in trash.iterdir()) == ["lantern.yaml", "paths.yaml", "reviews", "versions"]
    assert not (ws.versions_dir / "lantern").exists() and not (ws.reviews_dir / "lantern").exists()
    again = store.create(ws, "lantern", "Another Lantern")
    assert again["project"]["dirs"] == [] and again["submissions"] == []
    assert store.delete(ws, "nobody") is None


def test_a_paper_that_cannot_be_removed_stays_whole(ws, paper_at, monkeypatch):
    """On Windows a PDF that is open in another program cannot be moved."""
    paper_at("reviews")
    with store.edit(ws, "lantern") as paper:
        sub = paper["submissions"][0]
        sub["reviews"][0]["file"] = store.write_review(ws, paper, sub, "aB3d", "Clear.")
        store.keep_pdf(ws, paper, sub, PDF)
        store.update_details(paper, {"dirs": ["/home/me/lantern"]})
    before, replace = files_of(ws), os.replace

    def busy(source, target):
        if source == ws.versions_dir / "lantern":
            raise PermissionError(13, "The file is open")
        replace(source, target)
    with monkeypatch.context() as patch, pytest.raises(ActionError, match="Close its files"):
        patch.setattr(os, "replace", busy)
        store.delete(ws, "lantern")
    assert files_of(ws) == before and not list((ws.local / "trash").iterdir())
    trash = store.delete(ws, "lantern")
    assert sorted(p.name for p in trash.iterdir()) == ["lantern.yaml", "paths.yaml", "reviews", "versions"]


def files_of(ws) -> dict:
    return {path.relative_to(ws.root).as_posix(): path.read_bytes() for path in ws.root.rglob("*") if path.is_file()}


def test_git_in_the_latex_folder_cannot_run_a_program(ws, tmp_path):
    """A repository can name its own signature program; `git log` would run it when log.showSignature is set."""
    repo, marker = tmp_path / "tex", tmp_path / "marker"
    repo.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "Ada", "GIT_AUTHOR_EMAIL": "ada@example.org", "GIT_COMMITTER_NAME": "Ada",
           "GIT_COMMITTER_EMAIL": "ada@example.org"}

    def git(*args, data=""):
        command = ["git", "-C", str(repo), *args]       # bytes, because text would get the line ends of Windows
        return subprocess.run(command, env=env, input=data.encode(), capture_output=True, check=True).stdout.decode()
    git("init", "-q")
    (repo / "main.tex").write_text("x")
    git("add", ".")
    git("commit", "-q", "-m", "first")
    head, body = git("cat-file", "commit", "HEAD").split("\n\n", 1)
    signature = "gpgsig -----BEGIN PGP SIGNATURE-----\n \n abc\n -----END PGP SIGNATURE-----"
    signed = git("hash-object", "-t", "commit", "-w", "--stdin", data=f"{head}\n{signature}\n\n{body}").strip()
    git("reset", "-q", "--soft", signed)
    if sys.platform != "win32":
        program = tmp_path / "gpg.sh"
        program.write_text(f"#!/bin/sh\necho ran >> '{marker}'\n")
        program.chmod(0o755)
        git("config", "log.showSignature", "true")
        git("config", "gpg.program", str(program))
        git("log", "-1")
        assert marker.exists(), "the trap itself must work, or this test proves nothing"
        marker.unlink()
    commit = store._git_head(str(repo))
    assert commit.startswith(git("rev-parse", "--short", "HEAD").strip()) and not marker.exists()
    assert store._git_head(str(tmp_path)) == "" and store._git_head("") == ""


# ---------------------------------------------------------------- files in the data folder
def test_only_files_inside_the_data_folder_are_opened(ws, tmp_path):
    inside = ws.reviews_dir / "lantern" / "a.md"
    inside.parent.mkdir()
    inside.write_text("ok")
    (tmp_path / "secret.md").write_text("secret")
    (ws.local / "note.md").write_text("private")
    (ws.versions_dir / "fake.pdf").write_text("not a pdf")
    assert store.open_data_file(ws, "reviews/lantern/a.md", {".md"}) == inside.resolve()
    assert store.open_data_file(ws, "reviews\\lantern\\a.md", {".md"}) == inside.resolve()
    assert store.rel_file(ws, inside) == "reviews/lantern/a.md"
    if sys.platform != "win32":
        (ws.reviews_dir / "link.md").symlink_to(tmp_path / "secret.md")
        (ws.reviews_dir / "folder").symlink_to(tmp_path)
    for bad in ("../secret.md", str(tmp_path / "secret.md"), "reviews/link.md", "reviews/folder/secret.md", ".local/note.md",
                "reviews/../.local/note.md", "reviews/lantern", "reviews/lantern/gone.md", "", None, "a\0b.md", "~/x.md",
                "papers/lantern.yaml"):
        with pytest.raises(ActionError):
            store.open_data_file(ws, bad, {".md"})
    with pytest.raises(ActionError):
        store.open_data_file(ws, "versions/fake.pdf", {".pdf"})
    with pytest.raises(ActionError):
        store.rel_file(ws, tmp_path / "secret.md")


@pytest.mark.skipif(sys.platform == "win32", reason="links need special rights on Windows")
@pytest.mark.parametrize("name", ["versions", "versions/lantern", "reviews", "reviews/lantern"])
def test_nothing_is_written_through_a_link_out_of_the_folder(ws, paper_at, pdf_file, tmp_path, name):
    paper_at("preparing")
    outside, link = tmp_path / "outside", ws.root / name
    outside.mkdir()
    if link.is_dir():
        link.rmdir()
    link.symlink_to(outside)

    def record(paper):
        sub = store.submit(ws, paper, "ICLR", "2027", "iclr")
        store.write_review(ws, paper, sub, "R1", "text")
    with pytest.raises(ActionError, match="is a link to a folder outside") as problem, store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"pdf": str(pdf_file)})
        record(paper)
    assert str(link) in str(problem.value) and not list(outside.rglob("*"))
    assert store.load(ws, "lantern")["status"] == "preparing"


@pytest.mark.skipif(sys.platform == "win32", reason="links need special rights on Windows")
def test_a_linked_data_folder_and_links_inside_it_work(tmp_path, pdf_file):
    Workspace.create(tmp_path / "disk")
    (tmp_path / "Paperdesk").symlink_to(tmp_path / "disk")
    ws = Workspace(tmp_path / "Paperdesk")
    (ws.root / "big").mkdir()
    ws.versions_dir.rmdir()
    ws.versions_dir.symlink_to(ws.root / "big")
    store.create(ws, "lantern", "Lantern")
    with store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"pdf": str(pdf_file)})
        sub = store.submit(ws, paper, "ICLR", "2027", "iclr")
    assert store.open_data_file(ws, sub["version"]["pdf_copy"], {".pdf"}).read_bytes() == pdf_file.read_bytes()


def test_a_folder_that_cannot_be_written_is_explained(ws, paper_at, tmp_path):
    """A file where the folder should be gives the same kind of error as missing rights or a full disk, on every system."""
    paper = paper_at("submitted")
    sub = store.current(paper)
    for folder in (ws.versions_dir, ws.reviews_dir):
        folder.rmdir()
        folder.write_text("not a folder")
    (tmp_path / "revs").mkdir()
    (tmp_path / "revs" / "r1.md").write_text("Overall: 3\n")
    for action in (lambda: store.keep_pdf(ws, paper, sub, PDF), lambda: store.write_review(ws, paper, sub, "R1", "text"),
                   lambda: store.import_reviews(ws, paper, str(tmp_path / "revs"))):
        with pytest.raises(ActionError, match="could not be"):
            action()


def test_review_files_have_safe_and_separate_names(ws, paper_at):
    paper = paper_at("submitted")
    sub = store.current(paper)
    names = ["aB3d", "R/1", "R-1", "..", "meta-review", "con", "评审", "../../x"]
    files = [store.write_review(ws, paper, sub, name, f"by {name}") for name in names]
    assert len(set(files)) == len(names) and files[0] == f"reviews/lantern/{sub['id']}/aB3d.md"
    for name, file in zip(names, files, strict=True):
        assert store.open_data_file(ws, file, {".md"}).read_text(encoding="utf-8") == f"by {name}\n"


# ---------------------------------------------------------------- import from a folder
def test_import_reads_common_forms_and_copies_the_text(ws, paper_at, tmp_path):
    folder = tmp_path / "revs"
    folder.mkdir()
    (folder / "reviewer_aB3d.md").write_text("**Overall Assessment:** 3.5 = good\nConfidence: 4\n")
    (folder / "report.md").write_text("Overall: 3\n")
    (folder / "r2.md").write_text("Rating: 2\n")
    (folder / "meta_review.md").write_text("Overall Assessment: 4\n")
    (folder / "notes.md").write_text("nothing here\n")
    paper_at("submitted")
    with store.edit(ws, "lantern") as paper:
        assert store.import_reviews(ws, paper, str(folder)) == 3
    reviews = {r["reviewer"]: r for r in store.current(store.load(ws, "lantern"))["reviews"]}
    assert set(reviews) == {"aB3d", "report", "2"} and reviews["aB3d"]["scores"] == {"overall": 3.5, "confidence": 4}
    assert store.open_data_file(ws, reviews["aB3d"]["file"], {".md"}).read_text().startswith("**Overall")


def test_import_passes_over_a_review_from_another_venue(ws, paper_at, tmp_path):
    folder = tmp_path / "revs"
    folder.mkdir()
    (folder / "reviewer_aB3d.md").write_text("Overall Assessment: 3.5\nSoundness: 3\n")
    (folder / "reviewer_old.md").write_text("Rating: 8\nConfidence: 4\n")
    (folder / "folder.md").mkdir()
    paper = paper_at("submitted")
    assert store.import_reviews(ws, paper, str(folder)) == 1
    assert [(r["reviewer"], r["scores"]) for r in store.current(paper)["reviews"]] == [("aB3d", {"overall": 3.5, "soundness": 3})]


def test_import_names_the_file_it_cannot_use_and_leaves_nothing_behind(ws, paper_at, tmp_path):
    folder = tmp_path / "revs"
    folder.mkdir()
    (folder / "reviewer_1.md").write_text("Overall: 3\n")
    (folder / "reviewer_2.md").write_text("Overall: 9\n")
    paper_at("submitted")
    with pytest.raises(ActionError, match="reviewer_2.md: Overall must be between 1 and 5"), store.edit(ws, "lantern") as paper:
        store.import_reviews(ws, paper, str(folder))
    assert not list(ws.reviews_dir.rglob("*.md")) and store.load(ws, "lantern")["status"] == "submitted"


def test_import_keeps_two_files_apart_that_give_the_same_name(ws, paper_at, tmp_path):
    (tmp_path / "r").mkdir()
    for name, score in (("reviewer_1", 3), ("review 1", 4), ("r1", 2)):
        (tmp_path / "r" / f"{name}.md").write_text(f"Overall: {score}\n")
    paper = paper_at("submitted")
    assert store.import_reviews(ws, paper, str(tmp_path / "r")) == 3
    assert sorted(store.primary_scores(store.current(paper))) == [2, 3, 4]


@pytest.mark.parametrize("form", [f for f in config.FORMS])
def test_a_rating_line_works_for_every_form(ws, paper_at, tmp_path, form):
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "r1.md").write_text("Rating: 3: Borderline accept\nConfidence: 4: sure\n")
    paper = paper_at("submitted", form=form, venue="X")
    assert store.import_reviews(ws, paper, str(tmp_path / "r")) == 1
    assert store.primary_scores(store.current(paper)) == [3]


def test_scores_below_zero(ws, paper_at, tmp_path):
    """EasyChair counts from -3 to 3."""
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "r1.md").write_text("Overall evaluation: -2\nConfidence: 4\n")
    paper = paper_at("submitted", form="easychair", venue="Tiny Workshop")
    assert store.import_reviews(ws, paper, str(tmp_path / "r")) == 1
    assert store.primary_scores(store.current(paper)) == [-2]


# ---------------------------------------------------------------- forms
def test_a_submission_can_bring_its_own_form(ws, paper_at):
    paper = paper_at("preparing")
    fields = [{"key": "confidence_level", "label": "Confidence", "min": 1, "max": 3, "step": 1},
              {"key": "impact", "label": "Impact", "min": 0, "max": 100, "step": 5}, {"key": "bad"}, "worse",
              {"key": "../x", "min": 1, "max": 2}, {"key": "empty", "min": 2, "max": 2}]
    sub = store.submit(ws, paper, "Tiny Workshop", "2027", form_fields=fields, form_primary="impact")
    form = store.form_of(sub)
    assert [f["key"] for f in form["fields"]] == ["confidence_level", "impact"] and form["primary"] == "impact"
    store.add_review(paper, "R1", {"impact": 85, "nonsense": 1})
    assert store.primary_scores(sub) == [85] and store.validate(paper) == []
    sub["form_primary"] = "gone"
    assert store.form_of(sub)["primary"] == "impact"
    limits = [("a", 1, 5), ("a", 0, 9), ("b", -1e308, 1e308), ("c", 0, 10**400), ("d", 0, float("nan"))]
    sub["form_fields"] = [{"key": key, "min": low, "max": high} for key, low, high in limits]
    assert [(f["key"], f["max"]) for f in store.form_of(sub)["fields"]] == [("a", 5)]


def test_every_form_is_complete():
    for name, form in config.FORMS.items():
        keys = [f["key"] for f in form["fields"]]
        assert form["primary"] in keys and len(set(keys)) == len(keys), name
    for name, preset in config.PRESETS.items():
        assert set(preset["areas"]) <= set(config.AREAS), name
        for info in preset["watch"].values():
            assert set(info["areas"]) <= set(config.AREAS) and info["form"] in config.FORMS


# ---------------------------------------------------------------- deadlines
def test_new_deadlines_say_which_midnight_they_mean(ws, paper_at):
    paper = paper_at("rebuttal")
    store.add_deadline(paper, "Poster", "2027-01-20")
    store.add_deadline(paper, "Camera-ready", "2027-01-10", "aoe")
    assert [(d["label"], d["tz"]) for d in paper["deadlines"]] == [("Camera-ready", "aoe"), ("Poster", "local")]
    assert store.current(paper)["rebuttal"]["tz"] == "local"
    for index in (5, -1):
        with pytest.raises(ActionError):
            store.remove_deadline(paper, index)
    with pytest.raises(ActionError, match="changed since"):
        store.remove_deadline(paper, 0, "Poster")
    store.remove_deadline(paper, 1, "Poster")
    assert len(paper["deadlines"]) == 1
    assert dt.date.fromisoformat(paper["deadlines"][0]["date"])
