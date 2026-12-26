"""A data folder of an older version opens unchanged and moves to the new layout with the next save of each paper."""
from __future__ import annotations

import yaml

from paperdesk import estimate, store, venues
from paperdesk.workspace import Workspace


def raw(ws: Workspace, slug: str) -> dict:
    return yaml.safe_load((ws.papers_dir / f"{slug}.yaml").read_text(encoding="utf-8"))


def test_old_records_load_unchanged_and_reading_writes_nothing(old_folder):
    files = {p: p.read_bytes() for p in old_folder.root.rglob("*") if p.is_file()}
    papers = {p["slug"]: p for p in store.load_all(old_folder)}
    assert old_folder.is_valid() and store.broken(old_folder) == [] and set(papers) == {"tidepool", "lantern", "mosaic"}
    old = raw(old_folder, "tidepool")
    assert papers["tidepool"] == old                                    # every key and value, in the same shape
    assert [s["id"] for s in papers["tidepool"]["submissions"]] == ["s1", "s2"]
    assert {p: p.read_bytes() for p in old_folder.root.rglob("*") if p.is_file()} == files


def test_a_record_with_many_missing_keys_is_filled_in(old_folder):
    paper = store.load(old_folder, "lantern")
    sub = store.current(paper)
    assert store.venue_label(sub) == "ICLR 2027" and sub["submitted"] == "2026-09-24" and paper["round"] == 1
    assert [r["reviewer"] for r in sub["reviews"]] == ["R1", "R2"] and store.primary_scores(sub) == [6, 8]
    assert sub["rebuttal"] == {} and sub["meta"] == {} and paper["deadlines"] == [] and paper["project"]["dirs"] == []
    assert store.load(old_folder, "mosaic")["status"] == "preparing"
    for sub in store.load(old_folder, "tidepool")["submissions"]:
        assert estimate.field_stats(sub) and estimate.insights(sub) is not None


def test_the_next_save_moves_the_paths_out_of_the_record(old_folder, tmp_path):
    before = store.load(old_folder, "tidepool")
    with store.edit(old_folder, "tidepool") as paper:
        store.add_log(paper, "One more note", "2026-12-01")
    text = (old_folder.papers_dir / "tidepool.yaml").read_text(encoding="utf-8")
    assert str(tmp_path) not in text and "backup: tidepool" in text
    after = store.load(old_folder, "tidepool")
    assert after["log"].pop() == {"date": "2026-12-01", "text": "One more note"}
    assert after == before
    assert store.validate(after) == []


def test_old_deadlines_keep_their_meaning(old_folder):
    """Without `tz` a date ends at 23:59 AoE, which is the next day in Tokyo. That is what the old version showed."""
    events = venues.paper_events([store.load(old_folder, "tidepool")], {"timezone": "Asia/Tokyo"})
    event, = venues.localise(events, {"timezone": "Asia/Tokyo"})
    assert event["tz"] == "AoE" and event["local"].strftime("%Y-%m-%d %H:%M") == "2027-01-21 20:59"


def test_review_texts_elsewhere_can_be_brought_in(old_folder):
    with store.edit(old_folder, "tidepool") as paper:
        assert len(store.outside_reviews(paper)) == 3 and store.adopt_reviews(old_folder, paper) == 3
    paper = store.load(old_folder, "tidepool")
    assert store.outside_reviews(paper) == []
    first, second = (store.open_data_file(old_folder, s["reviews"][0]["file"], {".md"}).read_text() for s in paper["submissions"])
    assert "FIRST ROUND" in first and "SECOND ROUND" in second


def test_the_next_round_works_on_an_old_record(old_folder):
    with store.edit(old_folder, "tidepool") as paper:
        store.decide(old_folder, paper, "rejected", "2026-12-20")
        store.submit(old_folder, paper, "ICLR", "2028", "iclr")
    paper = store.load(old_folder, "tidepool")
    assert paper["round"] == 3 and paper["submissions"][1]["version"]["pdf_copy"].startswith("versions/tidepool/s2-arr-october")
    assert len({s["id"] for s in paper["submissions"]}) == 3
