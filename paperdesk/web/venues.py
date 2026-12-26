"""Venues: the list, one venue, watching, and fetching the venue data.

Endpoints: index /venues, page /venues/<key>, watch POST /venues/<key>/watch, refresh POST /refresh. A key can contain a slash
('IEEE/ACM CGO'), hence the path converter.
"""
from __future__ import annotations

import datetime as dt
import re

from flask import Blueprint, Response, abort, flash, render_template, request

from .. import config, venues
from ..errors import ActionError
from .common import back, papers, settings, ws

bp = Blueprint("venues", __name__)


def _search(known: dict, query: str) -> dict[str, int]:
    """The conferences with every word of the query in their key or description, as {key: 0 when all are in the key, else 1}.
    A year does not count, because people write "CVPR 2027"."""
    words = [word for word in query.lower().split() if not re.fullmatch(r"(19|20)\d\d", word)] or query.lower().split()
    found = {}
    for key, venue in known.items():
        if all(word in key.lower() for word in words):
            found[key] = 0
        elif all(word in f"{key} {venue.get('description', '')}".lower() for word in words):
            found[key] = 1
    return dict(sorted(found.items(), key=lambda item: item[1])[:60])


@bp.get("/venues")
def index() -> str:
    watch = settings()["watch"]
    data = venues.catalog(ws())
    query = request.args.get("q", "").strip()
    now = dt.datetime.now(venues.UTC)
    keys = _search(data["venues"], query) if query else dict.fromkeys((k for k in watch if k in data["venues"]), 0)
    rows = []
    for key in keys:
        venue = data["venues"][key]
        step = venues.next_step(venue, now)
        if step:
            venues.localise([step], settings(), now)
        rows.append({"venue": venue, "tier": venues.tier(venue), "rate": venues.latest_rate(venue), "next": step,
                     "watched": key in watch, "areas": watch.get(key, {}).get("areas", [])})
    rows.sort(key=lambda r: (keys[r["venue"]["key"]], r["tier"], r["venue"]["key"].lower()))
    missing = [k for k in watch if k not in data["venues"]] if data["venues"] and not query else []
    arr = data["arr"] if venues.uses_arr(settings(), papers()) else None
    return render_template("venues.html", rows=rows, query=query, arr=arr,
                           empty=not data["venues"], missing=missing)


def _editions(item: dict, now: dt.datetime) -> list[dict]:
    """The last three editions with their events and notes. New dicts: the catalogue is shared between requests."""
    key, notes = item["key"], venues.extras(ws())["notes"]
    events = venues.localise(venues.venue_events(item), settings(), now)
    added = venues.localise(venues.extra_events(ws()), settings(), now)
    out = []
    for edition in sorted(item["editions"], key=lambda e: e.get("year") or 0, reverse=True)[:3]:
        label = f"{key} {edition.get('year')}"
        own = [e for e in events if e.get("year") == edition.get("year")] + [e for e in added if e["venue"] == label]
        out.append({**edition, "events": sorted(own, key=lambda e: e["when"]), "note": notes.get(label, "")})
    return out


@bp.get("/venues/<path:key>")
def page(key: str) -> str:
    known = venues.catalog(ws())["venues"]
    item = known.get(key)
    if not item:
        abort(404)

    def is_here(paper: dict) -> bool:
        names = [n for s in paper["submissions"] for n in (s.get("venue"), s.get("target"), s["commitment"].get("venue"))]
        return any(venues.venue_key(n, known) == key for n in names if n)

    watch = settings()["watch"]
    preset = config.watch_for(list(config.PRESETS)).get(key)
    editions = _editions(item, dt.datetime.now(venues.UTC))
    return render_template("venue.html", venue=item, tier=venues.tier(item), editions=editions,
                           papers=[p for p in papers() if is_here(p)], watched=key in watch, info=watch.get(key, {}),
                           rates=item.get("accept_rates") or [], ask_areas=preset is None)


@bp.post("/venues/<path:key>/watch")
def watch(key: str) -> Response:
    """Watch or stop watching. A venue that is part of a preset gets that entry back (areas, form, ARR), so switching it off
    and on again loses nothing; for any other one the page asks for the areas."""
    try:
        with ws().lock():               # two quick clicks must not lose one of the changes
            chosen = ws().settings()["watch"]
            if key in chosen:
                del chosen[key]
                done = f"Stopped watching {key}"
            elif key in venues.catalog(ws())["venues"]:
                preset = config.watch_for(list(config.PRESETS)).get(key)
                areas = [a for a in request.form.getlist("areas") if a in config.AREAS]
                form = request.form.get("form", "generic")
                chosen[key] = preset or {"areas": areas, "form": form if form in config.FORMS else "generic"}
                done = f"Watching {key}"
            else:
                abort(404)
            ws().save_settings({"watch": chosen})       # only this: a wrong time zone in the file is not touched
        flash(done, "ok")
    except ActionError as exc:
        flash(str(exc), "error")
    return back("venues.page", key=key)


@bp.post("/refresh")
def refresh() -> Response:
    result = venues.refresh(ws())
    if len(result["errors"]) >= len(venues.SOURCES):
        flash(f"The venue data could not be fetched. Check your internet connection. ({result['errors'][0]})", "error")
    elif result["errors"]:
        flash("Some sources could not be fetched, so their older data stays: " + "; ".join(result["errors"]), "error")
    else:
        flash(f"Updated: {result['venues']} venues, {result['arr_cycles']} ARR cycles", "ok")
    return back("venues.index")
