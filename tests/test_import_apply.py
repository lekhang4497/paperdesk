"""An import finds its paper and submission, adds what is new, and leaves everything else alone."""
from __future__ import annotations

import copy
import json

import pytest
from test_import_notes import FOLDER, VENUES, sample, value

from paperdesk import importers, store
from paperdesk.errors import ActionError
from paperdesk.web.imports import _set_score


@pytest.fixture
def heard(ws):
    """What the listeners (sync) were told."""
    out: list[str] = []
    ws.listeners.append(out.append)
    return out


def files(ws) -> dict:
    """Every file of the data folder that syncs, with its content and time stamp."""
    return {path.relative_to(ws.root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in ws.root.rglob("*") if path.is_file() and ".local" not in path.parts}


def bring_in(ws, imported: dict, slug: str | None) -> dict:
    """Plan and apply, and check what must hold for every import: the plan told the truth, the record has nothing to complain
    about, and the same data again changes nothing. Returns the paper."""
    before = files(ws)
    plan = importers.plan(ws, imported, slug)
    assert files(ws) == before, "a plan writes nothing"
    done = importers.apply(ws, imported, slug)
    paper = store.load(ws, done)
    assert store.validate(paper, strict=True) == []
    assert plan["new_paper"] == (slug is None)
    if plan["submission_id"]:
        assert store.find_submission(paper, plan["submission_id"])
    after = files(ws)
    assert importers.match_paper(ws, imported) in (done, None)
    assert importers.plan(ws, imported, done)["changes"] == []
    assert importers.apply(ws, imported, done) == done
    assert files(ws) == after, "the same data twice changes nothing"
    return paper


def texts(paper: dict) -> list[str]:
    return [entry["text"] for entry in paper["log"]]


def read(ws, rel: str) -> str:
    return (ws.root / rel).read_text(encoding="utf-8")


def until_reviews(found: list) -> None:
    """The sample as it was before the authors answered: submission and reviews."""
    del found[4:]


# ---------------------------------------------------------------- a new paper
@pytest.mark.parametrize("name", VENUES)
def test_a_new_paper_from_every_venue(ws, name):
    imported = sample(name)
    paper = bring_in(ws, imported, None)
    sub = paper["submissions"][0]
    assert paper["title"] == imported["title"] and len(paper["submissions"]) == 1
    assert (sub["venue"], sub["edition"], sub["number"], sub["url"]) == (
        imported["venue"], imported["edition"], imported["number"], imported["url"])
    assert [(r["reviewer"], r["scores"], r["id"]) for r in sub["reviews"]] == [
        (r["reviewer"], {k: r["scores"][k] for k in r["scores"]}, r["id"]) for r in imported["reviews"]]
    assert store.form_of(sub)["primary"] in sub["reviews"][0]["scores"]


def test_the_steps_are_dated_with_the_notes(ws):
    paper = bring_in(ws, sample("arr"), None)
    assert paper["name"] == "Lantern" and paper["slug"] == "lantern" and paper["status"] == "awaiting"
    sub = paper["submissions"][0]
    assert sub["submitted"] == "2026-10-11" and sub["reviews_received"] == "2026-11-19"
    assert sub["rebuttal"]["sent"] == "2026-11-28" and sub["form"] == "arr" and "form_fields" not in sub
    assert (sub["meta"]["date"], sub["meta"]["score"], sub["meta"]["id"]) == ("2026-12-15", 3.5, "mEtaArr001")
    assert [(e["date"], e["text"]) for e in paper["log"][1:]] == [
        ("2026-10-11", "Submitted to ARR October 2026 (#1234)"), ("2026-11-19", "Reviews received from ARR October 2026"),
        ("2026-11-28", "Rebuttal sent"), ("2026-12-15", "Meta-review received: 3.5")]


def test_texts_are_kept_beside_the_record(ws):
    paper = bring_in(ws, sample("arr"), None)
    sub = paper["submissions"][0]
    folder = f"reviews/lantern/{sub['id']}"
    review = next(r for r in sub["reviews"] if r["reviewer"] == "aB3d")
    assert review["file"] == f"{folder}/aB3d.md"
    text = read(ws, review["file"])
    assert text.startswith("# Review by aB3d\n\nARR October 2026 #1234 · Nov 17, 2026 · changed on Nov 25, 2026\n\nOverall: 3 = ")
    assert "## Summary Of Weaknesses\n\n## Major" in text
    assert store.parse_review_text(text)["overall"] == 3                    # the folder import understands the file as well
    assert "Recommendation: 3.5 = Borderline Conference" in read(ws, f"{folder}/meta-review.md")
    talk = read(ws, f"{folder}/discussion.md")
    assert "## Authors to aB3d · Nov 28, 2026" in talk and "## Reviewer aB3d to Authors · Dec 1, 2026" in talk
    kept = json.loads(read(ws, f"{folder}/import.json"))
    assert kept["forum"] == "LanTern001" and len(kept["reviews"]) == 3


def test_name_and_areas(ws):
    slug = importers.apply(ws, sample("iclr"), None, name="Rock pools", areas=["ml", "nonsense"])
    paper = store.load(ws, slug)
    assert (slug, paper["name"], paper["areas"]) == ("rock-pools", "Rock pools", ["ml"])


def test_an_unknown_form_travels_with_the_submission(ws):
    sub = bring_in(ws, sample("unknown"), None)["submissions"][0]
    assert sub["form"] == "generic" and store.form_of(sub)["primary"] == "overall_merit"
    assert store.primary_scores(sub) == [3, 2]


def test_listeners_hear_of_an_import(ws, heard):
    slug = importers.apply(ws, sample("arr"), None)
    assert heard == ["Lantern: Paper added", "Lantern: Imported from OpenReview"]
    importers.apply(ws, sample("arr"), slug)
    assert len(heard) == 2
    importers.apply(ws, sample("arr", lambda n: value(n[1], "summary_of_strengths", "- It is short.")), slug)
    assert heard[2:] == ["Lantern: Review texts imported from OpenReview"]          # only a text changed, not the record


def test_nothing_is_left_behind_when_an_import_fails(ws, monkeypatch):
    wrong = {**sample("arr"), "submitted": "0026-10-11"}
    with pytest.raises(ActionError, match="Check the year"):
        importers.apply(ws, wrong, None)
    monkeypatch.setattr(store, "write_review", lambda *a: (_ for _ in ()).throw(ActionError("disk full")))
    with pytest.raises(ActionError, match="disk full"):
        importers.apply(ws, sample("arr"), None)
    assert store.load_all(ws) == []


# ---------------------------------------------------------------- a paper that is there already
def test_a_paper_without_submissions(ws, paper_at):
    paper_at("preparing", "lantern")
    imported = sample("arr")
    assert importers.match_paper(ws, imported) is None                       # another title: the user chooses
    paper = bring_in(ws, imported, "lantern")
    assert paper["status"] == "awaiting" and paper["title"] == "Lantern: an invented paper about small lights"
    assert store.exists(ws, "lantern") and len(store.load_all(ws)) == 1


def test_a_paper_without_submissions_is_found_by_title(ws):
    store.create(ws, "tide", "Tide", "Tidepool:  learning from small pools of DATA")
    assert importers.match_paper(ws, sample("iclr")) == "tide"
    assert bring_in(ws, sample("iclr"), "tide")["slug"] == "tide"


def test_the_pdf_of_today_is_not_called_the_submitted_one(ws, pdf_file):
    store.create(ws, "lantern", "Lantern")
    with store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"pdf": str(pdf_file)})
    importers.plan(ws, sample("arr"), "lantern")
    assert not list(ws.versions_dir.rglob("*.pdf"))
    version = bring_in(ws, sample("arr"), "lantern")["submissions"][0]["version"]
    assert version["pdf_copy"] and "may differ from what was submitted on Oct 11, 2026" in version["note"]


def test_no_copy_for_a_submission_that_was_turned_down(ws, pdf_file):
    store.create(ws, "tide", "Tide")
    with store.edit(ws, "tide") as paper:
        store.update_details(paper, {"pdf": str(pdf_file)})
    paper = bring_in(ws, sample("icml"), "tide")
    assert paper["status"] == "preparing" and paper["round"] == 2 and not list(ws.versions_dir.rglob("*.pdf"))


@pytest.fixture
def typed(ws):
    """A paper whose ARR submission and reviews the user typed in: typed({"R1": {...}}, status="reviews") -> submission id"""
    def make(reviews: dict[str, dict], venue="ARR", edition="Oct 2026", form="arr", number="", submitted="2026-10-12") -> str:
        store.create(ws, "lantern", "Lantern")
        with store.edit(ws, "lantern") as paper:
            sub = store.submit(ws, paper, venue, edition, form, number, date=submitted)
            for name, scores in reviews.items():
                store.add_review(paper, name, scores)
        return sub["id"]
    return make


def test_reviews_typed_in_under_the_reviewers_names(ws, typed):
    sub_id = typed({"Reviewer aB3d": {"overall": 3, "confidence": 4}, "xy9z": {"overall": 4}})
    paper = bring_in(ws, sample("arr", until_reviews), "lantern")
    sub = paper["submissions"][0]
    assert sub["id"] == sub_id and len(paper["submissions"]) == 1
    assert {r["reviewer"]: r["id"] for r in sub["reviews"]} == {"aB3d": "rEv1aB3d01", "xY9z": "rEv2xY9z02", "Qw7e": "rEv3Qw7e03"}
    assert (sub["number"], sub["url"], sub["submitted"]) == ("1234", "https://openreview.net/forum?id=LanTern001", "2026-10-12")
    assert sub["reviews"][0]["scores"]["soundness"] == 3                    # what was missing is filled in


def test_reviews_typed_in_as_r1_r2_r3(ws, typed):
    """The order on the page depends on the sorting, so the scores decide, also when a reviewer changed one since."""
    typed({"R1": {"overall": 2.5, "confidence": 4}, "R2": {"overall": 3, "confidence": 4},
           "Reviewer 3": {"overall": 3.5, "confidence": 3}})
    plan = importers.plan(ws, sample("arr", until_reviews), "lantern")
    assert "R1 is reviewer Qw7e on OpenReview and gets that name" in plan["changes"]
    assert "xY9z changed Overall from 3.5 to 4" in plan["changes"]
    paper = bring_in(ws, sample("arr", until_reviews), "lantern")
    assert [(r["reviewer"], r["scores"]["overall"]) for r in paper["submissions"][0]["reviews"]] == [
        ("Qw7e", 2.5), ("aB3d", 3), ("xY9z", 4)]
    assert "R1 is reviewer Qw7e on OpenReview" in texts(paper) and "xY9z changed Overall from 3.5 to 4" in texts(paper)


def test_a_review_that_openreview_does_not_have_stays(ws, typed):
    typed({"My advisor": {"overall": 5}})
    plan = importers.plan(ws, sample("arr", until_reviews), "lantern")
    assert plan["warnings"] == ["Not on OpenReview and left as it is: My advisor"]
    assert len(bring_in(ws, sample("arr", until_reviews), "lantern")["submissions"][0]["reviews"]) == 4


def test_scores_typed_into_the_general_form(ws, typed):
    typed({"aB3d": {"score": 3, "confidence": 4}}, form="generic")
    sub = bring_in(ws, sample("arr", until_reviews), "lantern")["submissions"][0]
    assert sub["form"] == "arr" and next(r for r in sub["reviews"] if r["reviewer"] == "aB3d")["scores"]["overall"] == 3
    assert not any("score" in r["scores"] for r in sub["reviews"])


def test_a_general_score_becomes_the_venues_own(ws, typed):
    typed({"R1": {"score": 3, "confidence": 2}}, venue="KITE", edition="2027", form="generic")
    sub = bring_in(ws, sample("unknown"), "lantern")["submissions"][0]
    assert [(r["reviewer"], r["scores"].get("overall_merit")) for r in sub["reviews"]] == [("One1", 3), ("Two2", 2)]
    assert "score" not in [f["key"] for f in store.form_of(sub)["fields"]]


@pytest.mark.parametrize(("venue", "edition", "number"), [
    ("ARR", "October 2026", "1234"), ("ACL ARR 2026 October", "", "#1234"), ("ARR", "", ""),
    ("ACL Rolling Review", "Oct 2026", ""), ("ACL 2027", "", "")])
def test_the_submission_is_found_however_it_was_written(ws, typed, venue, edition, number):
    typed({}, venue=venue, edition=edition, number=number)
    assert importers.plan(ws, sample("arr"), "lantern")["new_submission"] is False


@pytest.mark.parametrize(("venue", "edition", "number"), [
    ("ARR", "August 2026", ""), ("ARR", "October 2025", ""), ("ARR", "October 2026", "77"), ("ICLR", "2027", "")])
def test_another_submission_is_not_mistaken_for_it(ws, typed, venue, edition, number):
    typed({}, venue=venue, edition=edition, number=number, form="arr" if venue == "ARR" else "iclr", submitted="2026-08-01")
    assert importers.plan(ws, sample("arr"), "lantern")["new_submission"] is True


def test_matching_by_venue_edition_and_number(ws, typed):
    typed({}, number="1234")
    assert importers.match_paper(ws, sample("arr")) == "lantern"
    with store.edit(ws, "lantern") as paper:
        paper["submissions"][0]["url"] = "https://openreview.net/forum?id=SomeOther1"
    assert importers.match_paper(ws, sample("arr")) is None


def test_a_paper_that_has_only_its_name_is_found_by_it(ws):
    """Most people add the paper as "Lantern" long before they submit it."""
    store.create(ws, "lantern", "Lantern", "A quite different title")
    assert importers.match_paper(ws, sample("arr")) is None and "called Lantern" in importers.namesake(ws, sample("arr")["title"])
    slug = store.create(ws, None, "lantern")["slug"]
    assert importers.match_paper(ws, sample("arr")) == slug == "lantern-2"
    assert bring_in(ws, sample("arr"), slug)["title"] == sample("arr")["title"]
    assert importers.namesake(ws, "Mosaic: Small Pictures") == ""


def test_a_paper_without_a_title_that_was_submitted_there(ws):
    """Recorded by hand on the day of the submission: name, venue and cycle, but no title."""
    for slug, venue, edition in (("other", "ICML", "2027"), ("lantern", "ARR", "October 2026")):
        store.create(ws, slug, "Lantern")
        with store.edit(ws, slug) as paper:
            store.submit(ws, paper, venue, edition, "arr" if venue == "ARR" else "icml", date="2026-10-11")
        found = importers.match_paper(ws, sample("arr"))
        assert found == (None if slug == "other" else "lantern")
        if found is None:
            assert importers.namesake(ws, sample("arr")["title"]) == "You already have a paper called Lantern."
    assert bring_in(ws, sample("arr"), "lantern")["title"] == sample("arr")["title"]


def test_two_papers_with_the_same_title_are_not_guessed(ws):
    for slug in ("one", "two"):
        store.create(ws, slug, slug, sample("arr")["title"])
    assert importers.match_paper(ws, sample("arr")) is None


# ---------------------------------------------------------------- the same submission again, later
def test_a_later_review_response_meta_review_and_decision(ws):
    """Four visits to the page of one paper."""
    slug = importers.apply(ws, sample("arr", lambda n: n.__delitem__(slice(3, None))), None)
    paper = store.load(ws, slug)
    assert paper["status"] == "reviews" and len(paper["submissions"][0]["reviews"]) == 2

    plan = importers.plan(ws, sample("arr", until_reviews), slug)
    assert plan["changes"] == ["New review by Qw7e: Overall 2.5, Confidence 4"]
    assert bring_in(ws, sample("arr", until_reviews), slug)["status"] == "reviews"

    paper = bring_in(ws, sample("arr", lambda n: n.pop()), slug)
    assert paper["status"] == "awaiting" and paper["submissions"][0]["rebuttal"]["sent"] == "2026-11-28"

    plan = importers.plan(ws, sample("arr"), slug)
    assert plan["changes"] == ["Meta-review: 3.5"]
    paper = bring_in(ws, sample("arr"), slug)
    assert paper["submissions"][0]["meta"]["score"] == 3.5 and len(paper["submissions"]) == 1

    commitment = sample("commitment")
    assert importers.match_paper(ws, commitment) == slug
    paper = bring_in(ws, commitment, slug)
    sub = paper["submissions"][0]
    assert paper["status"] == "accepted" and len(paper["submissions"]) == 1 and sub["venue"] == "ARR"
    assert (sub["commitment"]["venue"], sub["commitment"]["date"]) == ("ACL 2027", "2026-12-20")
    assert (sub["decision"]["result"], sub["decision"]["track"], sub["decision"]["date"]) == (
        "accepted", "Main Conference", "2027-02-18")
    assert len(sub["reviews"]) == 3 and "Decision: Main Conference" in read(ws, f"reviews/{slug}/{sub['id']}/discussion.md")
    assert bring_in(ws, sample("arr"), slug)["status"] == "accepted"         # ARR's page alone takes nothing back


def test_a_score_that_changed_after_the_response(ws):
    slug = importers.apply(ws, sample("iclr", until_reviews), None)

    def change(found):
        value(found[2], "rating", 6)
        found[2]["mdate"] = found[2]["tmdate"] = found[4]["cdate"] + 5 * 86_400_000
    plan = importers.plan(ws, sample("iclr", change), slug)
    assert "nOp2 changed Rating from 5 to 6" in plan["changes"]
    paper = bring_in(ws, sample("iclr", change), slug)
    assert paper["submissions"][0]["reviews"][1]["scores"]["rating"] == 6
    assert {"date": "2026-11-25", "text": "nOp2 changed Rating from 5 to 6"} in paper["log"]
    assert "Rating: 6\n" in read(ws, paper["submissions"][0]["reviews"][1]["file"])


def test_a_score_corrected_by_hand_stays(ws):
    slug = importers.apply(ws, sample("iclr"), None)
    with store.edit(ws, slug) as paper:
        paper["submissions"][0]["reviews"][0]["scores"]["rating"] = 8
    assert bring_in(ws, sample("iclr"), slug)["submissions"][0]["reviews"][0]["scores"]["rating"] == 8
    paper = bring_in(ws, sample("iclr", lambda n: value(n[1], "rating", 7)), slug)      # until the reviewer changes it
    assert paper["submissions"][0]["reviews"][0]["scores"]["rating"] == 7


def corrected(imported: dict, reviewer: str, key: str, new) -> dict:
    """What the preview hands over after the user typed another score there."""
    out = copy.deepcopy(imported)
    _set_score(next(r for r in out["reviews"] if r["reviewer"] == reviewer), key, new)
    return out


def rating(paper: dict, key: str = "rating"):
    return paper["submissions"][0]["reviews"][0]["scores"].get(key)


def test_a_hand_correction_outlives_one_from_the_preview(ws):
    """The JSON says 6, the user types 4 in the preview and later 5 into the record. A print of the same page is no news."""
    slug = importers.apply(ws, corrected(sample("iclr"), "kLm1", "rating", 4), None)
    with store.edit(ws, slug) as paper:
        paper["submissions"][0]["reviews"][0]["scores"]["rating"] = 5
    for page in (from_pdf("iclr"), sample("iclr")):
        assert "kLm1: Rating stays at 5, as you left it. OpenReview says 6" in importers.plan(ws, page, slug)["warnings"]
        paper = bring_in(ws, page, slug)
        assert rating(paper) == 5 and not any("changed Rating" in text for text in texts(paper))
    with store.edit(ws, slug) as paper:                         # back to what OpenReview says: there is nothing to warn about
        paper["submissions"][0]["reviews"][0]["scores"]["rating"] = 6
    assert importers.plan(ws, sample("iclr"), slug)["warnings"] == []


def test_a_score_typed_into_the_preview_counts_whatever_came_before(ws):
    slug = importers.apply(ws, sample("iclr"), None)
    plan = importers.plan(ws, corrected(from_pdf("iclr"), "kLm1", "rating", 8), slug)
    assert "kLm1: Rating as you typed it" in plan["changes"]
    paper = bring_in(ws, corrected(from_pdf("iclr"), "kLm1", "rating", 8), slug)
    assert rating(paper) == 8 and not any("changed Rating" in text for text in texts(paper))
    paper = bring_in(ws, corrected(sample("iclr"), "kLm1", "confidence", None), slug)
    assert rating(paper) == 8 and rating(paper, "confidence") is None
    assert rating(bring_in(ws, sample("iclr"), slug), "confidence") is None


def test_the_score_of_the_meta_review_follows_the_same_rules(ws):
    def typed(imported: dict, new) -> dict:
        imported["meta"].update(found={"score": imported["meta"]["score"]}, score=new)
        return imported
    slug = importers.apply(ws, typed(sample("arr"), 3), None)
    with store.edit(ws, slug) as paper:
        paper["submissions"][0]["meta"]["score"] = 2.5
    warning = "The score of the meta-review stays at 2.5, as you left it. OpenReview says 3.5"
    assert warning in importers.plan(ws, from_pdf("arr"), slug)["warnings"]
    assert bring_in(ws, from_pdf("arr"), slug)["submissions"][0]["meta"]["score"] == 2.5
    assert bring_in(ws, typed(from_pdf("arr"), 4), slug)["submissions"][0]["meta"]["score"] == 4
    assert "score" not in bring_in(ws, typed(sample("arr"), None), slug)["submissions"][0]["meta"]


def test_a_print_that_may_be_newer_is_mentioned(ws):
    """The dates of a print are in local time, so one day later can be the same moment. The user has to decide then."""
    def a_day_later(found):
        value(found[1], "rating", 8)
        found[1]["mdate"] = found[1]["tmdate"] = found[1]["mdate"] + days * 86_400_000
    slug = importers.apply(ws, sample("iclr"), None)
    days = 1
    page = {**sample("iclr", a_day_later), "source": "openreview-pdf"}
    plan = importers.plan(ws, page, slug)
    assert plan["changes"] == [] and "this page says Rating 8, and the record says 6" in plan["warnings"][0]
    assert rating(bring_in(ws, page, slug)) == 6
    days = 2
    page = {**sample("iclr", a_day_later), "source": "openreview-pdf"}
    assert "kLm1 changed Rating from 6 to 8" in importers.plan(ws, page, slug)["changes"]
    days = -5
    page = {**sample("iclr", a_day_later), "source": "openreview-pdf"}
    assert importers.plan(ws, page, slug)["warnings"] == []             # an old print is simply old


def test_no_message_is_lost_to_an_older_copy_or_to_the_other_page(ws):
    slug = importers.apply(ws, sample("arr"), None)
    talk = f"reviews/{slug}/{store.load(ws, slug)['submissions'][0]['id']}/discussion.md"
    whole = read(ws, talk)
    assert whole.count("\n## ") == 3
    earlier = sample("arr", lambda n: n.__delitem__(slice(5, 7)))
    assert len(earlier["thread"]) == 1
    assert "New messages in the discussion" not in importers.plan(ws, earlier, slug)["changes"]
    bring_in(ws, earlier, slug)
    assert read(ws, talk) == whole

    def chair_asks(found):
        note = copy.deepcopy(found[-1])
        note.update(id="LanChair01", invitations=[note["invitations"][0].replace("Decision", "Official_Comment")],
                    content={"comment": {"value": "Please add the ethics statement."}}, details={})
        found.append(note)
    pages = sample("arr"), sample("commitment", chair_asks)
    bring_in(ws, pages[1], slug)
    both = read(ws, talk)
    assert "Decision: Main Conference" in both and "ethics statement" in both and both.count("\n## ") == 5
    for page in pages:
        assert importers.plan(ws, page, slug)["changes"] == [], "two pages that did not change are no news"
        bring_in(ws, page, slug)
    assert read(ws, talk) == both


def test_a_text_changed_by_hand_is_kept(ws):
    slug = importers.apply(ws, sample("iclr"), None)
    review = store.load(ws, slug)["submissions"][0]["reviews"][0]
    path = ws.root / review["file"]
    path.write_text(path.read_text(encoding="utf-8") + "\nMy plan: run the budget experiment.\n", encoding="utf-8")
    newer = sample("iclr", lambda n: value(n[1], "questions_for_authors", "None any more."))
    assert "kLm1.md was changed by hand. That version is kept as kLm1-edited.md" in importers.plan(ws, newer, slug)["warnings"]
    importers.apply(ws, newer, slug)
    assert "None any more." in path.read_text(encoding="utf-8")
    assert "My plan" in path.with_name("kLm1-edited.md").read_text(encoding="utf-8")


# ---------------------------------------------------------------- the printed page and the API, in any order
def from_pdf(name: str) -> dict:
    return importers.load_file(f"{name}.pdf", (FOLDER / f"{name}.pdf").read_bytes())


def test_pdf_first_then_the_api(ws):
    page = from_pdf("arr")
    for review in page["reviews"]:
        review["id"] = None                                     # as in a print of reviews that were never edited
    slug = importers.apply(ws, page, None)
    before = store.load(ws, slug)
    assert all("id" not in r for r in before["submissions"][0]["reviews"])
    assert importers.match_paper(ws, sample("arr")) == slug
    assert "3 reviews linked to OpenReview" in importers.plan(ws, sample("arr"), slug)["changes"]
    paper = bring_in(ws, sample("arr"), slug)
    sub = paper["submissions"][0]
    assert len(paper["submissions"]) == 1 and [r["reviewer"] for r in sub["reviews"]] == ["xY9z", "aB3d", "Qw7e"]
    assert [r["id"] for r in sub["reviews"]] == ["rEv2xY9z02", "rEv1aB3d01", "rEv3Qw7e03"]
    assert "$O(n^2)$" in read(ws, next(r["file"] for r in sub["reviews"] if r["reviewer"] == "aB3d"))   # the original text
    assert paper["log"] == before["log"] and paper["status"] == before["status"]


def test_the_api_first_then_a_pdf(ws):
    """A printed page neither takes ids away nor replaces the original texts, but it can bring news."""
    slug = importers.apply(ws, sample("arr", until_reviews), None)
    text = read(ws, store.load(ws, slug)["submissions"][0]["reviews"][1]["file"])
    paper = bring_in(ws, from_pdf("arr"), slug)
    sub = paper["submissions"][0]
    assert [r["id"] for r in sub["reviews"]] == ["rEv2xY9z02", "rEv1aB3d01", "rEv3Qw7e03"]
    assert read(ws, sub["reviews"][1]["file"]) == text and "$O(n^2)$" in text
    assert paper["status"] == "awaiting" and sub["meta"]["score"] == 3.5
    after = files(ws)
    importers.apply(ws, from_pdf("arr"), slug)
    assert files(ws) == after


def test_an_old_print_does_not_bring_old_scores_back(ws):
    def later(found):
        value(found[1], "overall_assessment", 4)
        found[1]["mdate"] = found[1]["tmdate"] = found[1]["mdate"] + 10 * 86_400_000
    slug = importers.apply(ws, sample("arr", later), None)
    paper = bring_in(ws, from_pdf("arr"), slug)
    assert next(r for r in paper["submissions"][0]["reviews"] if r["reviewer"] == "aB3d")["scores"]["overall"] == 4


def test_ids_decide_before_names(ws):
    slug = importers.apply(ws, sample("arr", until_reviews), None)
    with store.edit(ws, slug) as paper:                         # the user gave the reviewer a name
        paper["submissions"][0]["reviews"][1]["reviewer"] = "The strict one"
    paper = bring_in(ws, sample("arr"), slug)
    assert [r["reviewer"] for r in paper["submissions"][0]["reviews"]] == ["xY9z", "The strict one", "Qw7e"]


# ---------------------------------------------------------------- papers that are further on
@pytest.mark.parametrize("status", ["submitted", "reviews", "rebuttal", "awaiting", "accepted", "published"])
def test_an_import_never_moves_a_paper_back(ws, paper_at, status):
    before = paper_at(status)
    with store.edit(ws, "lantern") as paper:
        paper["submissions"][0].update(reviews=[], number="", url="")
    order = list(store.STATUSES)
    paper = bring_in(ws, sample("arr", until_reviews), "lantern")
    assert order.index(paper["status"]) >= order.index(status)
    assert paper["status"] == ("reviews" if status == "submitted" else status)
    sub = paper["submissions"][0]
    assert len(paper["submissions"]) == 1 and len(sub["reviews"]) == 3 and all(r["file"] and r["id"] for r in sub["reviews"])
    assert sub["decision"] == before["submissions"][0]["decision"]


def test_a_decided_submission_gets_its_texts(ws, paper_at):
    """The user recorded the outcome and went on to round 2; the reviews come afterwards."""
    paper_at("awaiting", "tide", "ICML", "2026", "icml")
    with store.edit(ws, "tide") as paper:
        paper["submissions"][0].update(reviews=[], number="", url="", submitted="2026-01-28")
        store.decide(ws, paper, "rejected", date="2026-05-03")
    paper = bring_in(ws, sample("icml"), "tide")
    sub = paper["submissions"][0]
    assert paper["status"] == "preparing" and paper["round"] == 2 and len(sub["reviews"]) == 2
    assert sub["decision"] == {"result": "rejected", "date": "2026-05-03", "track": "", "note": ""}
    assert sum("Rejected" in text for text in texts(paper)) == 1


def test_openreview_does_not_overrule_a_recorded_outcome(ws, paper_at):
    paper_at("accepted", "tide", "ICML", "2026", "icml")
    with store.edit(ws, "tide") as paper:
        paper["submissions"][0].update(number="", url="")
    plan = importers.plan(ws, sample("icml"), "tide")
    assert any("OpenReview says “Rejected”, but the outcome recorded here is “Accepted”" in w for w in plan["warnings"])
    assert bring_in(ws, sample("icml"), "tide")["status"] == "accepted"


def test_the_track_is_added_to_a_recorded_outcome(ws, paper_at):
    paper_at("awaiting", "mosaic", "NeurIPS", "2026", "neurips")
    with store.edit(ws, "mosaic") as paper:
        paper["submissions"][0].update(number="", url="", reviews=[])
        store.decide(ws, paper, "accepted")
    assert bring_in(ws, sample("neurips"), "mosaic")["submissions"][0]["decision"]["track"] == "Poster"


# ---------------------------------------------------------------- several submissions of one paper
def test_a_resubmission_is_a_new_round(ws):
    def august(found):
        for note in found:
            for key in ("cdate", "tcdate", "mdate", "tmdate"):
                note[key] -= 61 * 86_400_000
            note["id"] = "LanTern000" if note is found[0] else note["id"].replace("rEv", "oLd")
            note["forum"] = "LanTern000"
            note["domain"] = note["domain"].replace("October", "August")
            note["invitations"] = [i.replace("October", "August") for i in note["invitations"]]
        value(found[0], "previous_URL", "")
        value(found[0], "title", "Lamp: An Earlier Title")
        until_reviews(found)
    slug = importers.apply(ws, sample("arr", august), None)
    imported = sample("arr")
    assert importers.match_paper(ws, imported) == slug              # it names the earlier submission
    plan = importers.plan(ws, imported, slug)
    closed = "ARR August 2026 is closed as “Revise and resubmit” (assumed), because this submission is newer"
    assert plan["new_submission"] and closed in plan["changes"]
    paper = bring_in(ws, imported, slug)
    first, second = paper["submissions"]
    assert (first["edition"], first["round"], first["decision"]["result"]) == ("August 2026", 1, "resubmit")
    assert (second["edition"], second["round"], second["decision"]) == ("October 2026", 2, {})
    assert paper["round"] == 2 and paper["status"] == "awaiting"
    assert bring_in(ws, sample("arr", august), slug)["submissions"][1]["reviews"] == second["reviews"]


def test_two_venues_in_the_order_they_happened(ws):
    slug = importers.apply(ws, sample("icml"), None)
    assert store.load(ws, slug)["status"] == "preparing"
    paper = bring_in(ws, sample("iclr"), importers.match_paper(ws, sample("iclr")))
    assert [(s["venue"], s["round"], s["decision"].get("result")) for s in paper["submissions"]] == [
        ("ICML", 1, "rejected"), ("ICLR", 2, None)]
    assert paper["slug"] == slug and paper["status"] == "awaiting" and paper["round"] == 2


def test_an_earlier_submission_joins_the_history(ws):
    """The other way round: the current submission does not change, and its round moves up."""
    slug = importers.apply(ws, sample("iclr"), None)
    now = store.load(ws, slug)["submissions"][0]
    paper = bring_in(ws, sample("icml"), slug)
    assert [(s["venue"], s["round"], s["decision"].get("result")) for s in paper["submissions"]] == [
        ("ICML", 1, "rejected"), ("ICLR", 2, None)]
    assert {**paper["submissions"][1], "round": 1} == now
    assert paper["status"] == "awaiting" and paper["round"] == 2 and "version" not in paper["submissions"][0]
    assert "Rejected: ICML 2026. Back to preparing (round 2)" in texts(paper)


def test_a_newer_submission_ends_the_open_one_until_the_outcome_is_known(ws):
    open_icml = sample("icml", lambda n: (n.pop(), value(n[0], "venueid", "ICML.cc/2026/Conference/Submission")))
    slug = importers.apply(ws, open_icml, None)
    paper = bring_in(ws, sample("iclr"), slug)
    assert paper["submissions"][0]["decision"]["result"] == "resubmit" and paper["submissions"][0]["decision"]["assumed"]
    paper = bring_in(ws, sample("icml"), slug)                   # now OpenReview tells it
    assert paper["submissions"][0]["decision"] == {"result": "rejected", "date": "2026-05-01", "track": "", "note": ""}
    assert paper["status"] == "awaiting" and paper["round"] == 2


def test_an_older_submission_without_an_outcome_is_closed_openly(ws):
    slug = importers.apply(ws, sample("iclr"), None)
    open_icml = sample("icml", lambda n: (n.pop(), value(n[0], "venueid", "ICML.cc/2026/Conference/Submission")))
    closed = "ICML 2026 is closed as “Revise and resubmit” (assumed), because ICLR 2027 is newer"
    assert closed in importers.plan(ws, open_icml, slug)["changes"]
    paper = bring_in(ws, open_icml, slug)
    assert paper["submissions"][0]["decision"]["assumed"] and paper["round"] == 2
    assert "Revise and resubmit (assumed): ICML 2026. Back to preparing (round 2)" in texts(paper)


def test_an_accepted_paper_takes_no_newer_submission(ws, paper_at):
    paper_at("accepted", "tide", "ICML", "2026", "icml")
    with store.edit(ws, "tide") as paper:
        paper["submissions"][0]["submitted"] = "2026-01-28"
    before = files(ws)
    for action in (importers.plan, importers.apply):
        with pytest.raises(ActionError, match="accepted at ICML 2026, and this submission is newer. Import it as a new paper"):
            action(ws, sample("iclr"), "tide")
    assert files(ws) == before


# ---------------------------------------------------------------- ARR and the venue it was committed to
def test_the_page_of_the_commitment_comes_first(ws):
    paper = bring_in(ws, sample("commitment"), None)
    sub = paper["submissions"][0]
    assert paper["status"] == "accepted" and store.venue_label(sub) == "ACL 2027" and sub["commitment"]["venue"] == "ACL 2027"
    assert importers.match_paper(ws, sample("arr")) == paper["slug"]
    paper = bring_in(ws, sample("arr"), paper["slug"])
    sub = paper["submissions"][0]
    assert len(paper["submissions"]) == 1 and paper["status"] == "accepted" and len(sub["reviews"]) == 3
    assert (store.venue_label(sub), sub["number"], sub["submitted"]) == ("ARR October 2026", "1234", "2026-10-11")
    assert importers.forums_of(sub) == {"LanTern001", "LanCommit1"}


def test_a_commitment_that_was_recorded_by_hand(ws, typed):
    typed({"aB3d": {"overall": 3}})
    with store.edit(ws, "lantern") as paper:
        store.commit(paper, "ACL 2027", "2026-12-19")
        paper["submissions"][0]["url"] = ""
    paper = bring_in(ws, sample("commitment"), "lantern")
    sub = paper["submissions"][0]
    assert len(paper["submissions"]) == 1 and sub["commitment"]["date"] == "2026-12-19" and paper["status"] == "accepted"


# ---------------------------------------------------------------- what the preview lets the user change
def test_corrections_in_the_preview_count(ws):
    imported = copy.deepcopy(sample("unknown"))
    imported.update(title="  Mosaic\nfor kites ", venue="KITE", edition="2027 Demo Track", number="20", submitted="2026-10-02")
    imported["reviews"][0]["scores"]["overall_merit"] = 9        # outside the scale that was guessed
    sub = bring_in(ws, imported, None)["submissions"][0]
    assert (sub["edition"], sub["number"], sub["submitted"]) == ("2027 Demo Track", "20", "2026-10-02")
    assert store.form_of(sub)["fields"][0]["max"] == 10 and store.primary_scores(sub) == [9, 2]


def test_a_corrected_score_loses_the_words_of_the_old_one(ws):
    imported = sample("arr")
    review = imported["reviews"][0]
    review["scores"]["overall"], review["score_text"]["overall"] = 4, "4.5 = Borderline award: ..."
    bring_in(ws, imported, None)
    sub = store.load(ws, "lantern")["submissions"][0]
    text = read(ws, sub["reviews"][0]["file"])
    assert "Overall: 4\n" in text and "Borderline award" not in text


def test_an_import_with_only_the_necessary_keys(ws):
    """The dict may come from another program or an older preview."""
    small = {"venue": "SMOL", "edition": "2026", "title": "Mosaic", "reviews": [{"reviewer": "R1", "scores": {"score": 7}}]}
    slug = importers.apply(ws, small, importers.match_paper(ws, small))
    paper = store.load(ws, slug)
    assert paper["status"] == "reviews" and store.primary_scores(paper["submissions"][0]) == [7]
    assert importers.plan(ws, small, slug)["changes"] == []


def test_plans_for_papers_that_are_gone(ws):
    with pytest.raises(ActionError, match="no longer in Paperdesk"):
        importers.plan(ws, sample("arr"), "gone")
