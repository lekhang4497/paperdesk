"""settings.yaml, extras.yaml and calibration.yaml are written by hand: a value that makes no sense is passed over, reported in
the banner, and breaks no page."""
from __future__ import annotations

import datetime as dt
import math

import pytest
import yaml

from paperdesk import estimate, store, venues

PAGES = ("/", "/deadlines", "/papers/lantern", "/venues", "/venues/ACL")
WRONG = {
    "settings.yaml": [
        "watch: {ACL: {form: [arr]}}", "watch: {ACL: {form: cvpr}}", "watch: {ACL: {areas: [[a]]}}", "watch: {ACL: 7}",
        "watch: 5", "watch: [[a]]", "fields: {nlp: 1}", "fields: [[nlp]]", "fields: [npl]", "timezone: 5", "timezone: Asia",
        "show_estimates: maybe",
    ],
    "extras.yaml": [
        "dates: [{kind: [a], venue: ACL 2027, date: 2027-01-01}]", "dates: [{kind: party, venue: ACL 2027, date: 2027-01-01}]",
        "dates: [{kind: camera, venue: ACL 2027, date: 9999-12-31}]", "dates: [{kind: camera, venue: X, date: 0001-01-01}]",
        "dates: [{kind: camera, venue: ACL 2027}]", "dates: [{venue: {a: 1}, date: 2027-01-01}]", "dates: [7]", "dates: 5",
        "notes: [a]",
    ],
    "calibration.yaml": [
        "arr: 5", "arr: {main: 5}", "arr: {main: {mid: '3.4', width: 0.3}}", "arr: {main: {mid: 3.4, width: 0}}",
        "arr: {any: {mid: .nan}}", "arr: {any: {width: -1}}", f"arr: {{main: {{mid: {'9' * 400}}}}}", "arr: {main: {middle: 3}}",
        "arr: {editions: [1]}", "arr: {editions: [{venue: ACL 2026, mu: 0, sigma: 0, t_main: 3.5, t_any: 3}]}",
        "arr: {basis: [a]}",
        "arr: {editions: [{venue: ACL 2026, mu: .nan, sigma: 0.2, t_main: 3.5, t_any: 3}]}", "arr: {latest_cycle: x}",
        "arr: {latest_cycle: {cycle: 2026-05, counts: {3: 0}}}", "arr: {latest_cycle: {cycle: 2026-05, counts: 5}}",
    ],
}


@pytest.mark.parametrize("file,text", [(file, text) for file, texts in WRONG.items() for text in texts], ids=lambda v: v[:60])
def test_a_wrong_value_breaks_no_page_and_is_reported(ws, client, paper_at, catalogue, file, text):
    paper_at("awaiting")
    (ws.root / file).write_text(text + "\n")
    for url in PAGES:
        page = client.get(url)
        assert page.status_code == 200 and file in page.text, url
    problem, = store.broken(ws)
    assert problem["file"] == file and len(problem["error"]) > 10
    assert client.post("/venues/ICML/watch").status_code == 302


@pytest.mark.parametrize("file,text", [
    ("settings.yaml", "watch: {ACL: false, CVPR: , ICML: {areas: ml, form: icml}}"), ("settings.yaml", "watch: [ACL, CVPR]"),
    ("settings.yaml", "fields:\nwatch:\n"), ("extras.yaml", "dates:\nnotes:\n"),
    ("extras.yaml", "dates: [{venue: ACL 2027, kind: camera, date: 2027-03-01, label: x, note: y, source: 'https://example.org'}]"),
    ("calibration.yaml", "arr:\n"), ("calibration.yaml", "arr: {any: {mid: 3.1}, built: 2026-12-01}"),
])
def test_a_file_as_documented_is_not_reported(ws, file, text):
    (ws.root / file).write_text(text + "\n")
    assert store.broken(ws) == []


def test_the_packaged_files_are_fine():
    for name, check in (("extras.yaml", venues.check_extras), ("calibration.yaml", estimate.check_calibration)):
        path = venues.PACKAGED / name
        assert not path.exists() or check(yaml.safe_load(path.read_text(encoding="utf-8"))) == []


# ---------------------------------------------------------------- calibration
def test_a_part_of_the_calibration_can_be_set(ws):
    (ws.root / "calibration.yaml").write_text("arr: {main: {mid: 3.4}}\n")
    arr, default = estimate.calibration(ws)["arr"], estimate.DEFAULT_CALIBRATION["arr"]
    assert arr["main"] == {"mid": 3.4, "width": default["main"]["width"]} and arr["any"] == default["any"]
    (ws.root / "calibration.yaml").write_text("arr: {main: {mid: 3.4, width: 0}, any: {mid: 3}}\n")
    arr = estimate.calibration(ws)["arr"]
    assert arr["main"] == {"mid": 3.4, "width": default["main"]["width"]} and arr["any"]["mid"] == 3
    assert estimate.DEFAULT_CALIBRATION["arr"]["main"]["mid"] == 3.6        # the default itself never changes


FITTED = ("arr:\n  level: fitted\n  basis: fitted to something\n  editions:\n"
          "  - {venue: ACL 2026, mu: 0.1, sigma: 0.3, t_main: 3.6, t_any: 3.0}\n"
          "  latest_cycle: {cycle: 2026-05, counts: {'3': 10, '3.5': 4}}\n")


def test_the_users_thresholds_win_over_a_packaged_model(ws, paper_at, tmp_path, monkeypatch):
    sub = paper_at("awaiting")["submissions"][0]
    monkeypatch.setattr(venues, "PACKAGED", tmp_path)
    (tmp_path / "calibration.yaml").write_text(FITTED)
    guess = estimate.estimate(ws, sub)
    assert guess["level"] == "fitted" and guess["place"]["cycle"] == "2026-05" and guess["basis"] == "fitted to something"
    (ws.root / "calibration.yaml").write_text("arr: {main: {mid: 1.2}}\n")
    guess = estimate.estimate(ws, sub)
    assert guess["level"] == "rule" and "Rule of thumb" in guess["basis"] and guess["rows"][0]["p"] > 0.9
    (ws.root / "calibration.yaml").write_text("arr: {editions: [1]}\n")     # useless, so the packaged model stays
    assert estimate.estimate(ws, sub)["level"] == "fitted"


@pytest.mark.parametrize("width", [0.001, 1e-300, 1e6])
def test_extreme_widths_give_a_probability(ws, paper_at, width):
    sub = paper_at("awaiting")["submissions"][0]
    arr = {"main": {"mid": 5, "width": width}, "any": {"width": width}}
    (ws.root / "calibration.yaml").write_text(yaml.safe_dump({"arr": arr}))
    chances = [row["p"] for row in estimate.estimate(ws, sub)["rows"]]
    assert all(0 <= p <= 1 for p in chances) and math.isclose(sum(chances), 1)


def test_estimates_that_are_switched_off_are_not_made(ws, paper_at, catalogue):
    paper = paper_at("awaiting")
    assert estimate.suggest(ws, paper, ws.settings())["commits"][0]["estimate"]
    assert all(c["estimate"] is None for c in estimate.suggest(ws, paper, {**ws.settings(), "show_estimates": False})["commits"])


# ---------------------------------------------------------------- dates
def test_events_outside_the_calendar_are_left_out(ws, catalogue):
    odd = {"key": "ACL", "editions": [{"year": 2027, "timezone": zone, "timeline": [
        {"deadline": "9999-12-31 23:59:59"}, {"deadline": "0001-01-01 00:00:00"}, {"deadline": "2027-01-01 23:59:59"}]}
        for zone in ("AoE", "UTC+14", "UTC+99", "nonsense")]}
    assert len(venues.venue_events(odd)) == 4
    arr = {"cycles": [{"cycle": "May 2026", "submission": "9999-12-31", "meta_release": "soon", "response_end": "2026-07-01"}],
           "venues": [{"venue": "ACL 2027", "commitment": "9999-12-31"}]}
    assert [e["kind"] for e in venues.arr_events(arr)] == ["response"]
    papers = [{"slug": "a", "name": "A", "status": "rebuttal", "deadlines": [{"label": "x", "date": "9999-12-31"}],
               "submissions": [{"rebuttal": {"due": "0001-01-01", "tz": "local"}}]}]
    assert venues.paper_events(papers, {"timezone": "Asia/Tokyo"}) == []
    late = dt.datetime.max.replace(tzinfo=venues.UTC)
    event, = venues.localise([{"when": late}, {"when": venues.end_of_day("2027-01-01")}], {"timezone": "Asia/Tokyo"})
    assert event["local"].year == 2027
