"""Downloading and reading the venue data. The shapes are those of the real files; names of invented venues, dates and numbers
are made up."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import urllib.request
from pathlib import Path

import pytest

from paperdesk import config, venues
from paperdesk.workspace import Workspace

ARR_PAGE = r"""---
title: "Dates and Venues"
permalink: /dates
---
Some text about [10-week cycles](https://example.org/), and a | in a sentence.

| Cycle | Submission | Reviewer registration | Reviews due | Author Response | Meta-reviews release date | Cycle End |
| :---: | :--------: | :-------------------: | :---------: | :-------------: | :-------------: | :--------: |
| August 2026 | August 3 | August 5 | September 7 | September 14-September 24\* | October 8 | October 11 |
| October 2026 | October 12 | October 14 | November 16 |  November 24-November 30 | December 17 | January 3 |
| January 2027 | December 28 | January 6 | February 6 |  February 14–18 | March 9 | February 30 |
| to be announced | | | | | | |
{: .review-cycle-table}

<!-- | March 2020 | March 1 | | | | | | -->

| Venue | Final ARR Submission Date | Commitment Date |
| :---: | :-----------------------: | :-------------: |
| [NAACL 2027](https://example.org/naacl) | October 12, 2026 | December 23, 2026 |
| [ACL 2027](https://example.org/acl) | January 4, 2027 | 	March 15, 2027  |
| [AACL 2027](https://example.org/aacl) | to be announced | TBD |
{: .participating-venues-table}

{% comment %}
| Venue | Final ARR Submission Date | Commitment Date |
| :---: | :-----------------------: | :-------------: |
| [OLDCONF 2019](https://example.org/) | May 1, 2019 | June 1, 2019 |
{% endcomment %}
"""


def conference(title: str, sub: str = "AI", timezone: str = "AoE", **more) -> dict:
    return {"title": title, "description": f"The {title} conference", "sub": sub, "rank": {"ccf": "A", "core": "A*"},
            "dblp": title.lower(), "conference_key": f"{sub}/{title.lower()}", "confs": [
                {"year": 2027, "id": "x27", "link": "https://example.org/", "timezone": timezone, "date": "May 1-5, 2027",
                 "place": "Reykjavik", "opening": "2027-05-01 08:00:00", "opening_is_derived": True, "timeline": [
                     {"abstract_deadline": "2027-01-10 23:59:59", "deadline": "2027-01-17 23:59:59", "comment": "Round 1",
                      "decision_deadline": "2027-04-01 23:59:59"}, {"deadline": "TBD"}]}], **more}


def rates(title: str, sub: str, *pairs: tuple[int, float]) -> dict:
    return {"title": title, "conference_key": f"{sub}/{title.lower()}", "accept_rates": [
        {"year": year, "submitted": 1000, "accepted": round(1000 * rate), "str": "", "rate": rate, "source": "https://example.org"}
        for year, rate in pairs]}


@pytest.fixture
def online(monkeypatch):
    """Answers of the three sources, to be changed by a test: online["allconf.json"] = b"..."; an exception is raised."""
    answers = {
        "allconf.json": json.dumps([conference("ACL"), conference("FSE", "SC"), conference("FSE", "SE", "PT")]).encode(),
        "allacc.json": json.dumps([rates("ACL", "AI", (2026, 0.2), (2025, 0.25)), rates("FSE", "SC", (2026, 0.28)),
                                   rates("FSE", "SE", (2026, 0.26)), rates("Gone", "AI", (2020, 0.5))]).encode(),
        "arr_dates.md": ARR_PAGE.encode(),
    }

    def download(url: str) -> bytes:
        answer = answers[next(name for name, source in venues.SOURCES.items() if source == url)]
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(venues, "_download", download)
    return answers


# ---------------------------------------------------------------- the catalogue
def test_a_refresh_builds_the_catalogue(ws, online):
    result = venues.refresh(ws)
    assert result["errors"] == [] and result["venues"] == 3 and result["arr_cycles"] == 3
    acl = venues.catalog(ws)["venues"]["ACL"]
    assert acl["description"] == "The ACL conference" and venues.tier(acl) == 1
    assert acl["editions"][0]["timeline"][0] == {"abstract_deadline": "2027-01-10 23:59:59", "deadline": "2027-01-17 23:59:59",
                                                 "decision_deadline": "2027-04-01 23:59:59", "comment": "Round 1"}
    assert [r["year"] for r in acl["accept_rates"]] == [2025, 2026] and venues.latest_rate(acl)["rate"] == 0.2
    events = venues.venue_events(acl)
    assert [(e["kind"], e["when"].isoformat()) for e in events] == [
        ("abstract", "2027-01-11T11:59:59+00:00"), ("paper", "2027-01-18T11:59:59+00:00")]      # "TBD" is no date


def test_what_is_next_for_a_paper_under_review(ws, paper_at):
    """The response and the decision of the round it went to, and of no other one."""
    rounds = [{"deadline": f"2027-0{m}-10 23:59:59", "rebuttal_deadline": f"2027-0{m + 2}-10 23:59:59",
               "decision_deadline": f"2027-0{m + 3}-10 23:59:59", "comment": f"Round {m}"} for m in (4, 1)]
    known = {"SIGKDD": {"key": "SIGKDD", "editions": [{"year": 2027, "timezone": "UTC-12", "timeline": rounds}]}}
    paper = paper_at("submitted", venue="SIGKDD", edition="2027", form="generic")

    def dates(submitted: str, **rebuttal) -> list[tuple]:
        paper["submissions"][0].update(submitted=submitted, rebuttal=rebuttal)
        return [(e["kind"], e["when"].date().isoformat()) for e in venues.round_events(known, [paper])]
    second = [("notification", "2027-07-11"), ("response", "2027-06-11")]
    assert dates("2027-01-08") == dates("2027-01-11") == [("notification", "2027-04-11"), ("response", "2027-03-11")]
    assert dates("2027-01-20") == dates("2027-04-10") == dates("2027-08-01") == second
    assert dates("2027-04-10", sent="2027-06-01") == second[:1]
    for change in ({"edition": "2026"}, {"venue": "Tiny Workshop"}, {"form": "arr"}):
        other = {**paper, "submissions": [{**paper["submissions"][0], **change}]}
        assert venues.round_events(known, [other]) == []
    assert venues.round_events(known, [{**paper, "status": "preparing"}, {**paper, "submissions": []}]) == []


def test_two_conferences_with_the_same_abbreviation(ws, online):
    """FSE is software engineering and also fast software encryption: both are there, each with its own rates."""
    venues.refresh(ws)
    known = venues.catalog(ws)["venues"]
    assert known["FSE"]["sub"] == "SC" and venues.latest_rate(known["FSE"])["rate"] == 0.28
    assert known["FSE (SE)"]["sub"] == "SE" and venues.latest_rate(known["FSE (SE)"])["rate"] == 0.26
    assert venues.venue_key("FSE (SE) 2027", known) == "FSE (SE)" and venues.venue_key("FSE 2027", known) == "FSE"


@pytest.mark.parametrize("name,summer,winter", [("PT", 7, 8), ("ET", 4, 5), ("PST", 8, 8), ("UTC-7", 7, 7), ("AoE", 12, 12),
                                                ("UTC+5:30", -5.5, -5.5), ("UTC", 0, 0), ("nonsense", 0, 0)])
def test_time_zones_of_the_catalogue(name, summer, winter):
    for month, hours in ((7, summer), (1, winter)):
        assert venues._moment(f"2026-{month:02d}-10 12:00:00", venues.parse_tz(name)) == dt.datetime(
            2026, month, 10, 12, tzinfo=venues.UTC) + dt.timedelta(hours=hours)


def test_seasonal_zones_without_a_time_zone_database(monkeypatch):
    monkeypatch.setattr(venues, "is_zone", lambda name: False)
    assert venues.parse_tz("PT").utcoffset(None) == dt.timedelta(hours=-8)


def test_odd_entries_do_not_cost_the_others(ws, online):
    entries = json.loads(online["allconf.json"])
    odd = {"title": "Odd", "confs": [5, {"timeline": "x", "year": "x"}], "rank": "A"}
    online["allconf.json"] = json.dumps([7, {"title": ""}, {"title": "Bare"}, odd, *entries]).encode()
    online["allacc.json"] = json.dumps([{"title": "ACL"}, rates("Bare", "AI", (2026, 0.3)),
                                        {"title": "Odd", "accept_rates": [3, {"year": "x", "rate": 1}]}]).encode()
    assert venues.refresh(ws)["errors"] == []
    known = venues.catalog(ws)["venues"]
    assert len(known) == 5 and known["Bare"]["editions"] == [] and known["Odd"]["accept_rates"] == []
    assert venues.latest_rate(known["Bare"])["rate"] == 0.3 and venues.venue_events(known["Odd"]) == []


# ---------------------------------------------------------------- the ARR page
def test_the_arr_page():
    arr = venues.parse_arr(ARR_PAGE)
    assert arr["cycles"] == [
        {"cycle": "August 2026", "submission": "2026-08-03", "reviews_due": "2026-09-07", "response_start": "2026-09-14",
         "response_end": "2026-09-24", "meta_release": "2026-10-08", "cycle_end": "2026-10-11"},
        {"cycle": "October 2026", "submission": "2026-10-12", "reviews_due": "2026-11-16", "response_start": "2026-11-24",
         "response_end": "2026-11-30", "meta_release": "2026-12-17", "cycle_end": "2027-01-03"},
        {"cycle": "January 2027", "submission": "2026-12-28", "reviews_due": "2027-02-06", "response_start": "2027-02-14",
         "response_end": "2027-02-18", "meta_release": "2027-03-09", "cycle_end": None}]       # there is no February 30
    assert arr["venues"] == [
        {"venue": "NAACL 2027", "final_submission": "2026-10-12", "final_submission_text": "October 12, 2026",
         "commitment": "2026-12-23"},
        {"venue": "ACL 2027", "final_submission": "2027-01-04", "final_submission_text": "January 4, 2027",
         "commitment": "2027-03-15"},
        {"venue": "AACL 2027", "final_submission": None, "final_submission_text": "to be announced", "commitment": None}]


def test_a_new_column_moves_no_date():
    page = ARR_PAGE.replace("| Reviewer registration |", "| Desk rejects | Reviewer registration |")
    page = "\n".join(line.replace("October 12 |", "October 12 | October 20 |") if line.startswith("| October 2026") else line
                     for line in page.splitlines())
    october = venues.parse_arr(page)["cycles"][1]
    assert october["submission"] == "2026-10-12" and october["reviews_due"] == "2026-11-16"


@pytest.mark.parametrize("text,days", [
    ("April 28-May 4", ("2027-04-28", "2027-05-04")), ("May 1-5", ("2027-05-01", "2027-05-05")),
    ("Sept. 14 – 20", ("2027-09-14", "2027-09-20")), ("June 3", ("2027-06-03", "2027-06-03")), ("TBD", (None, None)),
    ("Someday 3", (None, None))])
def test_spans_of_days(text, days):
    assert venues._span(dt.date(2027, 5, 1), text) == days


# ---------------------------------------------------------------- when something goes wrong
@pytest.mark.parametrize("name,answer,reason", [
    ("allconf.json", b"\n<!doctype html><html>Please log in to the hotel network</html>", "web page instead of data"),
    ("allconf.json", b'[{"title": "ACL", "confs": [', "damaged"),
    ("allconf.json", b"\xff\xfe\x00", "damaged"),
    ("allconf.json", b"[]", "format has changed"),
    ("allconf.json", b'{"message": "Not Found"}', "format has changed"),
    ("allacc.json", b'["ACL"]', "format has changed"),
    ("arr_dates.md", b"<html>Please log in to the hotel network</html>", "no review cycles"),
    ("arr_dates.md", b"# Dates\n\nThis page has moved.\n", "no review cycles"),
    ("allconf.json", OSError("timed out"), "timed out"),
])
def test_a_bad_answer_keeps_the_last_good_copy(ws, online, name, answer, reason):
    venues.refresh(ws)
    before, kept = venues.catalog(ws), (ws.cache_dir / name).read_bytes()
    online[name] = answer
    error, = venues.refresh(ws)["errors"]
    assert reason in error and venues.SOURCES[name] in error
    assert (ws.cache_dir / name).read_bytes() == kept
    after = venues.catalog(ws)
    assert after["venues"] == before["venues"] and after["arr"] == before["arr"]


def test_a_copy_that_got_damaged_on_disk_counts_as_missing(ws, online):
    venues.refresh(ws)
    (ws.cache_dir / "allacc.json").write_text("[{")
    online["allacc.json"] = OSError("offline")
    venues.refresh(ws)
    assert venues.catalog(ws)["venues"]["ACL"]["accept_rates"] == [] and venues.catalog(ws)["arr"]["cycles"]


def test_the_sources_are_plain_https_files():
    for url in venues.SOURCES.values():
        assert url.startswith("https://raw.githubusercontent.com/")


class Answer:
    def __init__(self, url: str, data: bytes):
        self.url, self.data = url, data

    def read(self, size: int) -> bytes:
        return self.data[:size]

    def __enter__(self) -> Answer:
        return self

    def __exit__(self, *_) -> None:
        pass


def test_downloads_are_guarded(monkeypatch):
    asked = []

    def answer(url: str, data: bytes = b"[]"):
        monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: asked.append(request) or Answer(url, data))
    answer("https://example.org/x")
    assert venues._download("https://example.org/x") == b"[]"
    assert asked[0].get_method() == "GET" and asked[0].data is None
    answer("http://example.org/x")
    with pytest.raises(ValueError, match="without https"):
        venues._download("https://example.org/x")
    monkeypatch.setattr(venues, "MAX_DOWNLOAD", 10)
    answer("https://example.org/x", b"0123456789ab")
    with pytest.raises(ValueError, match="larger"):
        venues._download("https://example.org/x")


def test_a_folder_that_goes_away_during_the_download_is_not_made_again(tmp_path, online, monkeypatch):
    ws = Workspace.create(tmp_path / "stick")
    download = venues._download

    def unplug(url: str) -> bytes:
        if ws.root.exists():
            ws.root.rename(tmp_path / "gone")
        return download(url)
    monkeypatch.setattr(venues, "_download", unplug)
    result = venues.refresh(ws)
    assert len(result["errors"]) == 3 and "gone" in result["errors"][0] and not ws.root.exists()


# ---------------------------------------------------------------- what ships with Paperdesk
def test_every_field_has_a_usable_list():
    assert set(config.PRESETS) == {"nlp", "ml", "cv", "ai", "dm", "robotics", "hci", "systems", "security", "speech"}
    seen: dict[str, dict] = {}
    for name, preset in config.PRESETS.items():
        areas = {area for info in preset["watch"].values() for area in info["areas"]}
        assert len(preset["watch"]) >= 4 and set(preset["areas"]) <= areas, name
        for key, info in preset["watch"].items():
            assert seen.setdefault(key, info) == info, f"{key} differs between presets"
            assert bool(info.get("arr")) == (info["form"] == "arr"), key
    assert "SIGKDD" in seen and "KDD" not in seen and "InterSpeech" in seen     # spelled as in the catalogue


def test_the_packaged_dates_name_their_source(ws):
    data = venues.extras(ws)
    assert data["dates"] and all(item["source"].startswith("https://") for item in data["dates"])
    editions = {item["venue"] for item in data["dates"]}
    assert set(data["notes"]) <= editions and all(venues.venue_key(name, config.PRESETS["nlp"]["watch"]) in
                                                  config.PRESETS["nlp"]["watch"] for name in editions)


def test_the_check_for_maintainers(ws, online):
    path = Path(__file__).parent.parent / "scripts" / "check_venues.py"
    spec = importlib.util.spec_from_file_location("check_venues", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    venues.refresh(ws)
    extras = {"dates": [{"venue": "ACL 2020", "kind": "camera", "date": dt.date(2020, 5, 1)}]}
    found = script.findings(venues.catalog(ws)["venues"], extras, dt.date(2027, 1, 1))
    assert "config.py, cv: the catalogue has no venue called CVPR" in found
    assert not [line for line in found if line.startswith("config.py") and line.endswith(" ACL")]
    assert found[-1] == "extras.yaml: ACL 2020, camera on 2020-05-01 has passed"
    later = script.findings(venues.catalog(ws)["venues"], {}, dt.date(2030, 1, 1))
    assert "config.py, nlp: ACL has no recent edition" in later
