"""The venue pages and the watch list."""
from __future__ import annotations

import copy
import json
import re
import threading
import urllib.parse

import pytest

from paperdesk import venues
from paperdesk.workspace import read_yaml


def test_the_venue_page_does_not_change_the_shared_catalogue(client, ws, catalogue, paper_at):
    (ws.root / "extras.yaml").write_text("notes: {}\ndates: []\n")
    before = copy.deepcopy(venues.catalog(ws))
    first = client.get("/venues/ACL").text
    assert client.get("/venues/ACL").text == first
    client.get("/venues")
    client.get("/deadlines")
    assert venues.catalog(ws) == before


def test_every_venue_has_a_page_also_with_a_slash(client, catalogue):
    for key in catalogue["venues"]:
        assert client.get("/venues/" + urllib.parse.quote(key)).status_code == 200, key
    assert client.get("/venues/Nope").status_code == 404
    page = client.get("/venues?q=CGO").text
    assert 'href="/venues/IEEE/ACM%20CGO"' in page


def test_the_search_understands_how_people_write_conferences(client, ws, catalogue):
    catalogue["venues"]["WWW"] = {**catalogue["venues"]["ICML"], "key": "WWW", "description": "The ACM Web Conference"}
    catalogue["venues"]["ACML"] = {**catalogue["venues"]["ECAI"], "key": "ACML"}
    venues.catalog_file(ws).write_text(json.dumps(catalogue), encoding="utf-8")

    def found(query: str) -> list[str]:
        return re.findall(r'href="/venues/([^"]+)">[^<]+</a>', client.get("/venues", query_string={"q": query}).text)
    assert found("cvpr 2027") == ["CVPR"] and found("the web conference") == ["WWW"]
    assert found("acm") == ["ACML", "IEEE/ACM%20CGO", "WWW"]                    # those with the word in the name come first
    assert found("2027") == [] and "journals are not" in client.get("/venues?q=TPAMI").text


def test_venues_without_a_page_are_not_linked(client, catalogue):
    page = client.get("/deadlines").text
    assert "AACL" in page and 'href="/venues/AACL"' not in page and 'href="/venues/ACL"' in page


def test_watching_again_brings_the_preset_back(client, ws, catalogue):
    client.post("/venues/ACL/watch")
    assert "ACL" not in ws.settings()["watch"] and read_yaml(ws.settings_file)["watch"] == {"ACL": False}
    client.post("/venues/ACL/watch")
    assert ws.settings()["watch"]["ACL"] == {"areas": ["nlp"], "form": "arr", "arr": True}
    assert read_yaml(ws.settings_file)["watch"] == {}


def test_watching_does_not_overwrite_a_broken_settings_file(client, ws, catalogue):
    text = "timezone: Europe/Paris\n<<<<<<< HEAD\nfields: [cv]\n=======\nfields: [ml]\n>>>>>>> x\nmy_note: keep me\n"
    ws.settings_file.write_text(text)
    page = client.post("/venues/ICML/watch", follow_redirects=True)
    assert page.status_code == 200 and 'class="toast error"' in page.text and "settings.yaml cannot be read" in page.text
    assert ws.settings_file.read_text() == text


def test_watching_keeps_a_wrong_time_zone_for_the_user_to_repair(client, ws, catalogue):
    ws.settings_file.write_text("timezone: Tokyo\nfields: [ml]\n")
    client.post("/venues/CVPR/watch")
    assert read_yaml(ws.settings_file)["timezone"] == "Tokyo" and "CVPR" in ws.settings()["watch"]


def test_a_new_venue_gets_the_areas_the_user_chose(client, ws, catalogue):
    assert "dlg-watch" in client.get("/venues/IEEE/ACM CGO").text
    client.post("/venues/IEEE/ACM CGO/watch", data={"areas": ["systems", "astrology"], "form": "nope"})
    assert ws.settings()["watch"]["IEEE/ACM CGO"] == {"areas": ["systems"], "form": "generic"}
    assert client.post("/venues/Nope/watch").status_code == 404


def test_arr_is_only_shown_to_those_who_need_it(client, ws, catalogue, paper_at):
    assert "ACL Rolling Review cycles" in client.get("/venues").text and "ARR October" in client.get("/deadlines").text
    ws.save_settings({**ws.settings(), "fields": ["dm"]})
    assert "ACL Rolling Review cycles" not in client.get("/venues").text and "ARR October" not in client.get("/deadlines").text
    paper_at("submitted")
    assert "ARR October 2026" in client.get("/deadlines?show=mine").text


def test_empty_pages_say_what_to_do(client, ws):
    for url in ("/deadlines", "/venues"):
        assert "Fetch venue data" in client.get(url).text


def test_bad_downloaded_data_cannot_inject_or_break(client, ws, catalogue):
    data = copy.deepcopy(catalogue)
    acl = data["venues"]["ACL"]
    acl["editions"][0]["link"] = "javascript:alert(1)"
    acl["description"] = "<script>alert(1)</script>"
    acl["accept_rates"] = [{"year": "<b>x</b>", "submitted": "many", "accepted": None, "rate": 0.2, "source": ""}]
    venues.catalog_file(ws).write_text(json.dumps(data))
    page = client.get("/venues/ACL").text
    assert "javascript:" not in page and "<b>x" not in page and "<script>alert" not in page
    assert client.get("/venues").status_code == 200


def test_refresh_without_network_keeps_the_old_data_and_its_date(client, ws, catalogue):
    fetched = venues.catalog(ws)["fetched"]
    page = client.post("/refresh", data={"next": "/deadlines"}, follow_redirects=True)
    assert page.request.path == "/deadlines" and "could not be fetched" in page.text
    assert venues.catalog(ws)["fetched"] == fetched and venues.catalog(ws)["venues"]


def test_refresh_without_network_on_the_first_run_is_not_taken_for_data(client, ws):
    client.post("/refresh")
    assert not venues.catalog_file(ws).exists() and "No venue data yet" in client.get("/deadlines").text


@pytest.mark.parametrize("name,key", [("ACL 2027", "ACL"), ("IEEE/ACM CGO 2027", "IEEE/ACM CGO"),
                                      ("IEEE/ACM CGO", "IEEE/ACM CGO"), ("Tiny Workshop", "Tiny"), (" ", ""),
                                      (None, ""), ("", "")])
def test_venue_keys_in_labels(catalogue, name, key):
    assert venues.venue_key(name, catalogue["venues"]) == key


def test_background_refresh_runs_once_and_ends(ws, monkeypatch):
    gate, calls = threading.Event(), []

    def slow(url):
        calls.append(url)
        gate.wait(10)
        raise OSError("offline")
    monkeypatch.setattr(venues, "_download", slow)
    assert venues.refresh_in_background(ws) and venues.refreshing(ws) and not venues.refresh_in_background(ws)
    gate.set()
    for thread in threading.enumerate():
        if thread.name == "paperdesk-venues":
            thread.join(10)
    assert not venues.refreshing(ws) and len(calls) == len(venues.SOURCES)
