"""The invented papers of `paperdesk demo`."""
from __future__ import annotations

import datetime as dt
import io

import pypdf
import pytest

from paperdesk import config, demo, store, venues
from paperdesk.errors import ActionError
from paperdesk.workspace import Workspace


@pytest.fixture
def shown(tmp_path) -> Workspace:
    return demo.build(tmp_path / "demo" / "Paperdesk")


def test_five_papers_cover_the_life_cycle(shown):
    papers = {p["slug"]: p for p in store.load_all(shown)}
    assert {slug: p["status"] for slug, p in papers.items()} == {
        "lantern": "rebuttal", "tidepool": "preparing", "mosaic": "submitted", "harbor": "awaiting", "compass": "accepted"}
    assert store.broken(shown) == [] and [store.validate(p, strict=True) for p in papers.values()] == [[]] * 5
    assert all(p["title"] and p["areas"] and set(p["areas"]) <= set(config.AREAS) for p in papers.values())
    watched = {area for info in shown.settings()["watch"].values() for area in info["areas"]}
    assert all(watched & set(p["areas"]) for p in papers.values())


def test_a_finished_round_keeps_its_reviews_and_its_pdf(shown):
    paper = store.load(shown, "tidepool")
    past = store.last_submission(paper)
    assert paper["round"] == 2 and past["decision"]["result"] == "rejected" and store.current(paper) is None
    pdf = pypdf.PdfReader(store.open_data_file(shown, past["version"]["pdf_copy"], {".pdf"}))
    assert "Tidepool: Sharing GPU Memory" in pdf.pages[0].extract_text()
    assert past["version"]["kept"] == past["submitted"]
    for review in past["reviews"]:
        assert "## Weaknesses" in store.open_data_file(shown, review["file"], {".md"}).read_text(encoding="utf-8")
    assert (store.review_dir(shown, "tidepool", past["id"]) / "meta-review.md").is_file()


@pytest.mark.parametrize("today", ["2024-02-29", "2026-12-26", "2027-01-01", "2027-03-15", "2028-08-01"])
def test_dates_follow_the_day_it_is_opened(tmp_path, today):
    day = dt.date.fromisoformat(today)
    ws = demo.build(tmp_path / today, day)
    for paper in store.load_all(ws):
        dates = [entry["date"] for entry in paper["log"]]
        assert dates == sorted(dates) and dates[-1] <= today, paper["slug"]
        assert all(d["done"] or d["date"] > today for d in paper["deadlines"])
    rebuttal = store.load(ws, "lantern")["submissions"][0]["rebuttal"]
    assert 0 < (dt.date.fromisoformat(rebuttal["due"]) - day).days <= 7


def test_arr_cycles_have_names_that_exist():
    for offset in range(0, 800, 13):
        latest = dt.date(2026, 1, 1) + dt.timedelta(days=offset)
        name, before = demo._cycle(latest)
        assert name.split()[0] in ("January", "March", "May", "August", "October") and 0 <= before < 95


def test_every_page_works_on_the_demo(shown, make_app, catalogue):
    client = make_app(ws=shown).test_client()
    pages = ["/", "/deadlines", "/venues", "/deadlines?show=mine"]
    for paper in store.load_all(shown):
        pages += [f"/papers/{paper['slug']}", f"/papers/{paper['slug']}/pdf"]
        for sub in paper["submissions"]:
            pages.append(f"/papers/{paper['slug']}/versions/{sub['id']}.pdf")
            pages += [f"/papers/{paper['slug']}/reviews/{sub['id']}?by={r['reviewer']}" for r in sub["reviews"]]
    assert len(pages) > 25
    for url in pages:
        assert client.get(url).status_code == 200, url


def test_the_demo_never_goes_into_a_folder_with_papers(ws, paper_at):
    paper_at("reviews")
    with pytest.raises(ActionError, match="new or empty folder"):
        demo.build(ws.root)
    assert [p["slug"] for p in store.load_all(ws)] == ["lantern"]


def test_building_the_demo_uses_no_network(tmp_path, monkeypatch):
    monkeypatch.setattr(venues, "_download", lambda url: pytest.fail("the demo must not download"))
    assert venues.catalog(demo.build(tmp_path / "x"))["venues"] == {}


def test_the_small_pdf_is_valid():
    text = "Brackets (and \\ slashes) and umlauts: Zürich. Not in the font: 灯.\n\n" + "A long line of words. " * 30
    data = demo.tiny_pdf("A title", "Anonymous", text)
    reader = pypdf.PdfReader(io.BytesIO(data), strict=True)
    page, = reader.pages
    shown = page.extract_text()
    assert "Brackets (and \\ slashes) and umlauts: Zürich" in shown and "?" in shown and shown.count("A long line") == 30
    assert data.startswith(b"%PDF-") and int(data.rsplit(b"startxref\n", 1)[1].split()[0]) == data.index(b"xref\n0 ")
