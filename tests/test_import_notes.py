"""OpenReview's JSON becomes the normalised import. The samples in fixtures/openreview are invented; `sample` loads them and is
used by the other import tests too."""
from __future__ import annotations

import copy
import json
import random
from pathlib import Path

import pytest

from paperdesk import config, importers, store
from paperdesk.importers import ImportProblem, base, notes, places

FOLDER = Path(__file__).parent / "fixtures" / "openreview"
VENUES = ("arr", "iclr", "neurips", "icml", "aaai", "unknown", "api1")


def answer(name: str) -> dict:
    """A saved answer of the API: {"notes": [...]}, or a venue group with the name "arr.group"."""
    return json.loads((FOLDER / f"{name}.json").read_text(encoding="utf-8"))


def sample(name: str, change=None) -> dict:
    """The normalised import of a sample. `change(notes)` edits the notes first; they are a list with the submission at 0."""
    found = answer(name)["notes"]
    if change:
        change(found)
    group = answer(f"{name}.group") if (FOLDER / f"{name}.group.json").exists() else None
    return notes.from_notes(found, group, 1 if name == "api1" else 2)


def value(note: dict, field: str, new) -> None:
    """Set a field as a reviewer would by editing the note."""
    note["content"][field] = {"value": new}
    for shown in note.get("details", {}).get("presentation", []):
        if shown["name"] == field:
            shown["description"] = None


# ---------------------------------------------------------------- one venue after the other
def test_arr():
    found = sample("arr")
    assert (found["venue"], found["edition"], found["form"], found["number"]) == ("ARR", "October 2026", "arr", "1234")
    assert found["title"] == "Lantern: Small Lights for Reading Long Documents"
    assert found["authors"] == ["Ada Example", "Ben Sample"] and found["keywords"][0] == "long documents"
    assert found["url"] == "https://openreview.net/forum?id=LanTern001" and found["submitted"] == "2026-10-11"
    assert found["previous"] == "LanTern000" and found["form_fields"] == []
    assert [r["reviewer"] for r in found["reviews"]] == ["xY9z", "aB3d", "Qw7e"]         # oldest first
    review = found["reviews"][1]
    assert review["id"] == "rEv1aB3d01" and (review["date"], review["modified"]) == ("2026-11-17", "2026-11-25")
    assert review["scores"] == {"overall": 3, "soundness": 3, "excitement": 3, "confidence": 4, "reproducibility": 3}
    assert review["score_text"]["overall"].startswith("3 = Findings:")
    texts = {s["label"]: s["text"] for s in review["sections"]}
    assert "**Novelty:**" in texts["Summary Of Weaknesses"] and texts["Datasets"].startswith("3 = Potentially useful")
    assert "Publication Ethics Policy Compliance" not in texts
    assert found["meta"]["score"] == 3.5 and found["meta"]["recommendation"] == "3.5 = Borderline Conference"
    assert found["decision"] is None
    assert [(m["kind"], m["author"]) for m in found["thread"]] == [
        ("rebuttal", "Authors"), ("rebuttal", "Authors"), ("comment", "Reviewer aB3d")]


def test_iclr_has_a_field_that_the_form_lacks():
    found = sample("iclr")
    assert (found["venue"], found["edition"], found["form"]) == ("ICLR", "2027", "iclr")
    assert found["authors"] == ["Ada Example", "Chi Placeholder"]               # stored as records, not as names
    assert [r["scores"]["rating"] for r in found["reviews"]] == [6, 5, 3]
    fields = {f["key"]: f for f in found["form_fields"]}
    assert fields["informativeness"] == {"key": "informativeness", "label": "Informativeness", "min": 1, "max": 4, "step": 1}
    assert found["form_fields"][0]["key"] == found["form_primary"] == "rating"
    assert found["thread"][1]["author"] == "Dana Reader" and found["thread"][1]["kind"] == "comment"


def test_neurips():
    found = sample("neurips")
    assert (found["venue"], found["edition"], found["form"], found["form_fields"]) == ("NeurIPS", "2026", "neurips", [])
    assert found["reviews"][0]["scores"] == {"overall": 5, "confidence": 4, "quality": 3, "clarity": 3, "significance": 3,
                                             "originality": 2}
    assert found["meta"]["score"] is None and found["meta"]["recommendation"] == "Accept (poster)"
    assert (found["decision"]["result"], found["decision"]["track"], found["decision"]["date"]) == ("accepted", "Poster",
                                                                                                    "2026-09-18")
    assert found["thread"][0]["kind"] == "rebuttal" and found["thread"][0]["replyto"] == "nRev1aAa01"


def test_icml():
    found = sample("icml")
    assert (found["venue"], found["edition"], found["form"]) == ("ICML", "2026", "icml")
    assert [r["scores"]["overall"] for r in found["reviews"]] == [3, 2]         # the field is called overall_recommendation
    assert found["decision"]["result"] == "rejected"


def test_aaai_names_its_reviewers_otherwise():
    found = sample("aaai")
    assert (found["venue"], found["edition"], found["form"]) == ("AAAI", "2027", "aaai")
    assert [r["reviewer"] for r in found["reviews"]] == ["tTt1", "uUu2"]         # Program_Committee_tTt1
    assert found["reviews"][1]["scores"] == {"rating": 4, "confidence": 4}
    assert found["meta"]["recommendation"] == "2: Reject" and found["meta"]["score"] is None    # not on the reviewers' scale
    assert (found["decision"]["result"], found["decision"]["date"]) == ("withdrawn", "2026-11-08")
    assert [m["author"] for m in found["thread"]] == ["AI Reviewer"]            # no review: it has no scores


def test_unknown_venue_brings_its_own_form():
    found = sample("unknown")
    assert (found["venue"], found["edition"], found["form"]) == ("KITE", "2027", "generic")
    assert found["form_primary"] == "overall_merit"
    assert [(f["key"], f["label"], f["min"], f["max"], f["step"]) for f in found["form_fields"]] == [
        ("overall_merit", "Overall Merit", 1, 5, 1), ("novelty", "Novelty", 1, 5, 0.5), ("confidence", "Confidence", 1, 5, 1)]
    assert found["reviews"][0]["scores"] == {"overall_merit": 3, "novelty": 4, "confidence": 2}
    texts = {s["label"]: s["text"] for s in found["reviews"][0]["sections"]}
    assert texts["Comments For Authors"].startswith("3 typos") and texts["Hours Spent"] == "6"


def test_api_1():
    found = sample("api1")
    assert (found["venue"], found["edition"], found["form"], found["number"]) == ("ICLR", "2022", "iclr", "909")
    assert [r["scores"]["rating"] for r in found["reviews"]] == [6, 8]           # "6: marginally above ..."
    assert found["reviews"][0]["scores"]["correctness"] == 4
    assert found["decision"]["result"] == "accepted" and found["decision"]["track"] == "Poster"


def test_commitment_page_points_to_the_arr_paper():
    found = sample("commitment")
    assert found["reviewed_in"] == "LanTern001"
    assert found["commitment"] == {"venue": "ACL 2027", "date": "2026-12-20", "forum": "LanCommit1"}
    assert (found["decision"]["result"], found["decision"]["track"]) == ("accepted", "Main Conference")
    joined = notes.join(sample("arr"), found)
    assert joined["forum"] == "LanTern001" and len(joined["reviews"]) == 3 and joined["decision"]["result"] == "accepted"


@pytest.mark.parametrize("name", VENUES)
def test_the_venue_group_only_helps(name):
    """An uploaded file comes without the group. The usual names must do then."""
    alone, helped = notes.from_notes(answer(name)["notes"]), sample(name)
    if name == "unknown":           # nobody can guess that a "Referee Report" is a review, but the text is not lost
        assert alone["reviews"] == [] and [m["author"] for m in alone["thread"]] == ["Referee One1", "Referee Two2"]
        assert alone["thread"][0]["text"].startswith("Referee Report\n\nPaper Summary: Kites.")
        return
    for key in ("reviews", "decision", "thread", "meta", "venue", "edition", "form_fields", "form_primary"):
        assert alone[key] == helped[key], key


def test_a_review_by_another_name_is_guessed():
    """A venue's "Paper Review" is a review when it has a main score. An "AI Review" without one is a comment."""
    def change(found):
        for note in found[1:]:
            note["invitations"] = [i.replace("Referee_Report", "Paper_Review") for i in note["invitations"]]
        found[2]["content"].pop("Overall_Merit")
    found = notes.from_notes(change(raw := answer("unknown")["notes"]) or raw)
    assert [(r["reviewer"], r["scores"]["overall_merit"]) for r in found["reviews"]] == [("One1", 3)]
    assert found["form_primary"] == "overall_merit" and len(found["thread"]) == 1


@pytest.mark.parametrize("name", VENUES)
def test_every_import_is_plain_json(name):
    found = sample(name)
    assert json.loads(json.dumps(found)) == found


# ---------------------------------------------------------------- details
def test_deleted_notes_and_forms_of_the_authors_are_left_out():
    def change(found):
        found[1]["ddate"] = found[1]["cdate"]
        form, paper = copy.deepcopy(found[-2]), "aclweb.org/ACL/ARR/2026/October/Submission1234"
        form |= {"id": "cHeckList1", "invitations": [f"{paper}/-/Responsible_NLP_Checklist"], "signatures": [f"{paper}/Authors"],
                 "content": {"limitations": {"value": "Yes, in Section 6."}}, "details": {}}
        found.append(form)
    found = sample("arr", change)
    assert [r["reviewer"] for r in found["reviews"]] == ["xY9z", "Qw7e"]
    assert not any("Section 6" in m["text"] for m in found["thread"])


def test_an_author_comment_before_the_reviews_is_no_response():
    def change(found):
        for note in found:
            if note["signatures"][0].endswith("/Authors") and note is not found[0]:
                note["cdate"] = found[0]["cdate"] + 1000
    assert {m["kind"] for m in sample("arr", change)["thread"]} == {"comment"}


def test_a_confidential_comment_is_no_response():
    def change(found):
        for note in found[4:6]:
            note["invitations"] = [note["invitations"][0].replace("Official_Comment", "Author-Editor_Confidential_Comment")]
    assert {m["kind"] for m in sample("arr", change)["thread"]} == {"comment"}


def test_two_reviews_by_one_name_stay_two():
    def change(found):
        found[2]["signatures"] = found[1]["signatures"]
    assert [r["reviewer"] for r in sample("arr", change)["reviews"]] == ["aB3d", "aB3d (2)", "Qw7e"]


def test_older_editions_had_a_longer_scale():
    def change(found):
        for note in found:
            note["domain"] = "NeurIPS.cc/2023/Conference"
            note["invitations"] = [i.replace("2026", "2023") for i in note["invitations"]]
    found = sample("neurips", change)
    assert found["edition"] == "2023" and found["form_fields"][0] == {"key": "overall", "label": "Overall", "min": 1, "max": 10,
                                                                      "step": 1}


@pytest.mark.parametrize(("raw", "number"), [
    (8, 8), (4.5, 4.5), ("8: accept, good paper", 8), ("3.5 = Borderline Conference", 3.5), ("3 good", 3), ("3. Weak accept", 3),
    ("4/5", 4), ("2 =  Weak", 2), ("5", 5), ("4.5 ", 4.5), ("-1: weak reject", -1), ("Accept (Poster)", None), (True, None),
    (None, None), ("7 papers were cited here and more, see text", None), ("9 would need more evidence.", None), ("", None),
    (float("nan"), None), ("3 issues with the writing", None)])
def test_numbers(raw, number):
    assert base.number(raw) == number


@pytest.mark.parametrize(("text", "options", "expected"), [
    ("Accept (Poster)", [], ("accepted", "Poster")), ("Accept", [], ("accepted", "")), ("Reject", [], ("rejected", "")),
    ("Main Conference", ["Accept (Oral)"], ("accepted", "Main Conference")), ("Findings", [], ("accepted", "Findings")),
    ("Oral", ["Oral", "Poster"], ("accepted", "Oral")), ("Desk Reject", [], ("desk-rejected", "")),
    ("Not accepted", [], ("rejected", "")), ("Invite to resubmit", [], ("resubmit", "")),
    ("Accept with minor revision", [], ("accepted", "")), ("Conditional Accept (Oral)", [], ("accepted", "Oral")),
    ("To be discussed at the next meeting", [], (None, ""))])
def test_decisions(text, options, expected):
    assert base.read_decision(text, {"accept_decision_options": options}) == expected
    assert expected[0] is None or expected[0] in config.RESULTS


def test_a_decision_nobody_understands_is_a_warning():
    found = sample("icml", lambda n: value(n[-1], "decision", "Moved to the journal track of next year, see the letter"))
    assert found["decision"]["result"] == "rejected"                    # the venue id says so
    found = sample("neurips", lambda n: (value(n[-1], "decision", "See the letter"), value(n[0], "venueid", "x")))
    assert found["decision"]["result"] is None and "not understood" in found["warnings"][0]


@pytest.mark.parametrize(("end", "result"), [("/Desk_Rejected_Submission", "desk-rejected"), ("/Rejected_Submission", "rejected"),
                                             ("/Withdrawn_Submission", "withdrawn"), ("", "accepted"), ("/Submission", None)])
def test_the_venue_id_tells_the_outcome(end, result):
    found = sample("iclr", lambda n: value(n[0], "venueid", f"ICLR.cc/2027/Conference{end}"))
    assert (found["decision"] or {}).get("result") == result


@pytest.mark.parametrize(("who", "name"), [
    ("Reviewer aB3d", "aB3d"), ("Program Committee x1Yz", "x1Yz"), ("AnonReviewer3", "R3"), ("Referee q7Rs", "q7Rs"),
    ("Dana Reed", "Dana Reed"), ("Reviewer", "Reviewer")])
def test_names_of_reviewers(who, name):
    assert base.reviewer_name(who, {}) == name


def test_text_is_cleaned():
    assert base.clean("of\ufb01ce \ue105x\u0085y\u200bz\r\n\r\n\r\n\r\nend \n") == "office x\nyz\n\nend"
    assert base.clean("10\u00b2 = 100, \u00bd, \uff21\u00a0B\u2122") == "10\u00b2 = 100, \u00bd, A B\u2122"     # 10² is not 102
    assert base.clean(None) == "" and base.clean("a\0b\x07") == "ab"


@pytest.mark.parametrize(("domain", "expected"), [
    ("aclweb.org/ACL/ARR/2026/October", ("ARR", "October 2026", "arr")),
    ("ICLR.cc/2027/Conference", ("ICLR", "2027", "iclr")),
    ("NeurIPS.cc/2025/Datasets_and_Benchmarks_Track", ("NeurIPS", "2025 Datasets and Benchmarks Track", "neurips")),
    ("ICML.cc/2026/Conference", ("ICML", "2026", "icml")), ("AAAI.org/2027/Conference", ("AAAI", "2027", "aaai")),
    ("colmweb.org/COLM/2026/Conference", ("COLM", "2026", "colm")), ("EMNLP/2026/Conference", ("EMNLP", "2026", "arr")),
    ("EMNLP/2023/Conference", ("EMNLP", "2023", "generic")), ("TMLR", ("TMLR", "", "generic")),
    ("ICLR.cc/2026/Workshop/Tiny_Lamps", ("ICLR Workshop Tiny Lamps", "2026", "generic")),
    ("thecvf.com/CVPR/2026/Conference", ("CVPR", "2026", "generic"))])
def test_places_from_the_venue_id(domain, expected):
    assert tuple(places.from_domain(domain)) == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("ACL ARR 2026 October Submission", ("ARR", "October 2026", "arr")), ("AAAI-27", ("AAAI", "2027", "aaai")),
    ("Submitted to ICLR 2026", ("ICLR", "2026", "iclr")), ("NeurIPS 2025 poster", ("NeurIPS", "2025", "neurips")),
    ("ICLR 2026 Conference Withdrawn Submission", ("ICLR", "2026", "iclr")), ("Program Chairs, Authors", None)])
def test_places_from_the_text_of_the_page(text, expected):
    found = places.from_text(text)
    assert (tuple(found) if found else None) == expected


# ---------------------------------------------------------------- files
def test_load_file_goes_by_content(tmp_path):
    data = (FOLDER / "iclr.json").read_bytes()
    for name, content in (("iclr.json", data), ("notes.pdf", data), ("bom.txt", b"\xef\xbb\xbf" + data),
                          ("windows.json", data.decode("utf-8").encode("utf-16"))):
        found = importers.load_file(name, content)
        assert found["source"] == "openreview-json" and len(found["reviews"]) == 3
    assert importers.load_file("iclr.json", (FOLDER / "iclr.pdf").read_bytes())["source"] == "openreview-pdf"


def test_a_file_with_only_the_first_notes_of_a_page():
    found = importers.load_file("x.json", json.dumps({**answer("iclr"), "count": 1500}).encode())
    assert not found["complete"] and "6 of 1500 notes" in found["warnings"][0]


def test_a_note_with_its_replies_inside():
    found = answer("iclr")["notes"]
    found[0]["details"] = {"replies": found[1:]}
    assert len(importers.load_file("x.json", json.dumps(found[0]).encode())["reviews"]) == 3


@pytest.mark.parametrize(("data", "words"), [
    (b"", "empty"), (b"  \n", "empty"), (b"PK\x03\x04zip", "cannot read"), (b"<!DOCTYPE html><html>", "Print the page"),
    (b'{"notes": [', "not complete"), (b'{"notes": [], "count": 0}', "no notes"), (b"[]", "no notes"),
    (b'{"name": "ChallengeRequiredError", "status": 403}', "not signed in"), (b'{"hello": 1}', "does not come from"),
    (b'{"notes": [{"id": "b", "forum": "a"}]}', "submission itself"), (b"[1, 2]", "no notes"), (b'{"notes": "x"}', "no notes"),
    (b'{"notes": [{"id": "a", "forum": "a"}, {"id": "b", "forum": "b"}]}', "several papers")])
def test_files_that_cannot_be_imported(data, words):
    with pytest.raises(ImportProblem, match=words):
        importers.load_file("file", data)


def test_odd_values_do_not_break_the_import():
    """A note can hold anything, and OpenReview adds new things without telling: an import or a clear refusal, no crash."""
    odd = [None, 5, "", [], {}, {"value": {"a": 1}}, {"value": [1, None, {"b": 2}]}, float("nan"), 10**30, True, "x" * 5000]
    chance = random.Random(7)
    for _ in range(300):
        name = chance.choice(VENUES)
        found = answer(name)["notes"]
        for _ in range(4):
            note = chance.choice(found)
            box = chance.choice([note, note["content"] if isinstance(note["content"], dict) else note])
            box[chance.choice(list(box))] = copy.deepcopy(chance.choice(odd))
            note.setdefault("content", {})
        try:
            result = notes.from_notes(found)
        except ImportProblem:
            continue
        assert json.dumps(result) and store.form_of(result)["fields"]
