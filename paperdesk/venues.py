"""Conference data: deadlines and acceptance rates from the public ccfddl catalogue, and ARR cycle dates.

`refresh(ws)` downloads three public files into .local/cache/ and distils them into catalog.json:
  * allconf.json    deadlines of about 400 computer science conferences (community-maintained, ccfddl)
  * allacc.json     their acceptance rates by year
  * arr_dates.md    the source of aclrollingreview.org/dates: ARR cycles and the venues each cycle feeds
Nothing about the papers is sent anywhere: these are plain GET requests to raw.githubusercontent.com. A file is checked
before it replaces the last good copy, so a changed format or the login page of a hotel network costs nothing.

catalog.json, as `catalog(ws)` returns it. The object is shared between requests, so nobody may change it:
    {"fetched": iso time | None, "errors": [str],
     "venues": {key: {"key", "description", "sub", "rank": {"ccf", "core", ...},
                      "editions": [{"year", "link", "timezone", "date", "place", "timeline": [{"abstract_deadline",
                                    "deadline", "rebuttal_deadline", "decision_deadline", "comment"}]}],
                      "accept_rates": [{"year", "submitted", "accepted", "rate", "source"}]}},      oldest year first
     "arr": {"cycles": [{"cycle": "October 2026", "submission", "reviews_due", "response_start", "response_end",
                         "meta_release", "cycle_end"}],                                             ISO dates or None
             "venues": [{"venue": "ACL 2027", "final_submission", "final_submission_text", "commitment"}]}}

An event is a dict: when (UTC datetime), kind (key of KIND_LABEL), label, venue ("ACL 2027"), key ("ACL"), comment, tz (how
the source states it), paper (slug or None), source; `localise` adds local, days and past.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import urllib.request
from collections.abc import Callable
from pathlib import Path

from . import config
from .timezones import AOE, UTC, is_zone, zone
from .workspace import Workspace, write_bytes_atomic, write_text_atomic

log = logging.getLogger(__name__)
# The raw files, not the project pages: ccfddl.github.io redirects through plain http.
SOURCES = {
    "allconf.json": "https://raw.githubusercontent.com/ccfddl/ccfddl.github.io/page/conference/allconf.json",
    "allacc.json": "https://raw.githubusercontent.com/ccfddl/ccfddl.github.io/page/conference/allacc.json",
    "arr_dates.md": "https://raw.githubusercontent.com/acl-org/aclrollingreview/main/dates.md",
}
MAX_DOWNLOAD = 20_000_000                               # bytes; the largest file has less than one million
EMPTY = {"fetched": None, "venues": {}, "arr": {"cycles": [], "venues": []}, "errors": []}
PACKAGED = Path(__file__).parent / "data"               # extras.yaml and calibration.yaml that ship with Paperdesk
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1)}
TZ_ABBR = {"PST": -8, "PDT": -7, "EST": -5, "EDT": -4, "CET": 1, "CEST": 2, "BST": 1, "JST": 9, "KST": 9, "GMT": 0}
TZ_SEASONAL = {"PT": ("America/Los_Angeles", "PST"), "ET": ("America/New_York", "EST")}     # summer or winter, by the date

KIND_LABEL = {
    "abstract": "Abstract deadline",
    "paper": "Paper deadline",
    "arr": "ARR submission deadline",
    "commitment": "Commitment deadline",
    "response": "Author response",
    "meta": "Meta-reviews released",
    "reviews": "Reviews due",
    "personal": "Your deadline",
    "rebuttal": "Rebuttal due",
    "notification": "Decisions announced",
    "camera": "Camera-ready deadline",
    "other": "Date",
}


_STEP = ("abstract_deadline", "deadline", "rebuttal_deadline", "decision_deadline", "comment")     # what is kept of a round


# ---------------------------------------------------------------- download and distil
def _download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "paperdesk (deadline tracker)"})
    with urllib.request.urlopen(request, timeout=40) as response:
        if not response.url.startswith("https://"):
            raise ValueError("was sent on to an address without https")
        data = response.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise ValueError("the file is far larger than expected")
    return data


def _json_list(data: bytes) -> list[dict]:
    """The entries of a ccfddl file. ValueError when it is something else or holds none; a single odd entry is left out."""
    try:
        entries = json.loads(data.decode("utf-8"))
    except ValueError as exc:
        if data.lstrip()[:1] == b"<":
            raise ValueError("got a web page instead of data (perhaps the login page of this network)") from exc
        raise ValueError("the file is damaged or only half there") from exc
    good = [e for e in entries if isinstance(e, dict) and str(e.get("title") or "").strip()] if isinstance(entries, list) else []
    if not good:
        raise ValueError("the format has changed; a newer version of Paperdesk may know it")
    return good


def refresh(ws: Workspace) -> dict:
    """Fetch the sources and rebuild catalog.json. A source that fails keeps its previous copy, and when nothing at all
    could be fetched the old catalogue keeps its old date. No lock is held: every file is replaced in one step."""
    if not ws.root.is_dir():            # an unplugged disk: writing would make a new, empty folder in its place
        data = catalog(ws)
        return {"venues": 0, "arr_cycles": 0, "errors": [ws.problem() or "the data folder is gone"], "fetched": data["fetched"]}
    errors, fetched = [], 0
    for name, url in SOURCES.items():
        try:
            data = _download(url)
            _READERS[name](data)                # raises when this is not the expected file; the last good copy then stays
            if not ws.root.is_dir():
                raise ValueError("the data folder is gone")
            write_bytes_atomic(ws.cache_dir / name, data)
            fetched += 1
        except Exception as exc:  # noqa: BLE001  (network errors of any kind)
            errors.append(f"{url}: {exc}")
    data = catalog(ws)
    if fetched:
        try:
            data = {**build_catalog(ws), "errors": errors}
            write_text_atomic(catalog_file(ws), json.dumps(data, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001  (a full disk, or a copy that something else damaged)
            errors.append(f"the downloaded venue data could not be read ({type(exc).__name__})")
            data = catalog(ws)
    return {"venues": len(data["venues"]), "arr_cycles": len(data["arr"]["cycles"]), "errors": errors, "fetched": data["fetched"]}


_running: set[Path] = set()                 # data folders with a refresh in the background
_running_lock = threading.Lock()


def refreshing(ws: Workspace) -> bool:
    """True while `refresh_in_background` works for this folder; the pages then say "Fetching deadlines..."."""
    return ws.root in _running


def refresh_in_background(ws: Workspace) -> bool:
    """Start a refresh without waiting for it. False when one is already running."""
    with _running_lock:
        if ws.root in _running:
            return False
        _running.add(ws.root)

    def run() -> None:
        try:
            for error in refresh(ws)["errors"]:
                log.warning("Venue data: %s", error)
        except Exception:  # noqa: BLE001  (no page depends on it; the old data stays)
            log.exception("Venue data could not be refreshed")
        finally:
            with _running_lock:
                _running.discard(ws.root)

    threading.Thread(target=run, name="paperdesk-venues", daemon=True).start()
    return True


def _number(value: object) -> float | int | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def build_catalog(ws: Workspace) -> dict:
    """catalog.json from the downloaded files. One that was never fetched, or cannot be used, counts as empty."""
    def read(name: str, empty: list | dict) -> list | dict:
        try:
            return _READERS[name]((ws.cache_dir / name).read_bytes())
        except FileNotFoundError:
            return empty
        except ValueError as exc:
            log.warning("%s: %s", name, exc)
            return empty

    venues, by_id = _venues(read("allconf.json", []))
    for entry in read("allacc.json", []):
        key = by_id.get(str(entry.get("conference_key") or "")) or str(entry["title"]).strip()
        if key in venues:
            venues[key]["accept_rates"] = _rates(entry)
    return {"fetched": dt.datetime.now(UTC).isoformat(timespec="seconds"), "venues": venues,
            "arr": read("arr_dates.md", {"cycles": [], "venues": []})}


def _dicts(value: object) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _venues(entries: list[dict]) -> tuple[dict[str, dict], dict[str, str]]:
    """(venues by their key, that key by ccfddl's own id). The key is the title; when two conferences share one (FSE is both
    software engineering and encryption), the later one gets its category added: 'FSE (SE)'."""
    venues: dict[str, dict] = {}
    by_id: dict[str, str] = {}
    for entry in entries:
        key = str(entry["title"]).strip()
        if key in venues:
            key = f"{key} ({entry.get('sub')})"
        if key in venues:
            continue
        by_id[str(entry.get("conference_key") or key)] = key
        venues[key] = {
            "key": key,
            "description": str(entry.get("description") or ""),
            "sub": str(entry.get("sub") or ""),
            "rank": entry["rank"] if isinstance(entry.get("rank"), dict) else {},
            "editions": [
                {
                    "year": _number(conf.get("year")),
                    "link": str(conf.get("link") or ""),
                    "timezone": str(conf.get("timezone") or "UTC"),
                    "date": str(conf.get("date") or ""),
                    "place": str(conf.get("place") or ""),
                    "timeline": [{k: str(step[k]) for k in _STEP if step.get(k)} for step in _dicts(conf.get("timeline"))],
                }
                for conf in _dicts(entry.get("confs"))
            ],
            "accept_rates": [],
        }
    return venues, by_id


def _rates(entry: dict) -> list[dict]:
    return sorted(({"year": r["year"], "submitted": _number(r.get("submitted")), "accepted": _number(r.get("accepted")),
                    "rate": r["rate"], "source": str(r.get("source") or "")}
                   for r in _dicts(entry.get("accept_rates"))
                   if _number(r.get("rate")) is not None and _number(r.get("year")) is not None), key=lambda r: r["year"])


# ---------------------------------------------------------------- the ARR dates page
_DAY = r"([A-Za-z]+)\.?\s+(\d{1,2})\b"
# What a column of the cycles table is called -> the field(s) of a cycle. By name, so that a new column moves nothing.
_ARR_COLUMNS = {"submission": "submission", "reviews due": "reviews_due", "author response": "response",
                "meta-review": "meta_release", "cycle end": "cycle_end"}


def _date(year: int, month_name: str, day: str) -> dt.date | None:
    """A date from the page, or None when there is no such day: a typing mistake there must not cost all other dates."""
    try:
        return dt.date(year, MONTHS[month_name[:3].lower()], int(day))
    except (KeyError, ValueError):
        return None


def _near(start: dt.date, month_name: str, day: str) -> dt.date | None:
    """A day written without a year, in the year that brings it closest to the start of its cycle."""
    dates = [d for year in (start.year - 1, start.year, start.year + 1) if (d := _date(year, month_name, day))]
    return min(dates, key=lambda d: abs(d - start), default=None)


def _span(start: dt.date, text: str) -> tuple[str | None, str | None]:
    """First and last day of 'April 28-May 4' or 'February 14-18', as ISO dates; a single day is both."""
    days = re.findall(_DAY, text)
    if not days:
        return None, None
    end = re.search(rf"{_DAY}\s*[-–—]\s*(\d{{1,2}})\b", text)
    last = (end.group(1), end.group(3)) if end else days[-1]
    first_day, last_day = _near(start, *days[0]), _near(start, *last)
    return first_day.isoformat() if first_day else None, last_day.isoformat() if last_day else None


def _tables(page: str) -> list[list[list[str]]]:
    """The tables of a markdown page, as rows of plain cells. Text that the site does not show (comments) is left out."""
    page = re.sub(r"\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}|<!--.*?-->", "", page, flags=re.S)
    tables: list[list[list[str]]] = []
    inside = False
    for line in page.splitlines():
        if not line.lstrip().startswith("|"):
            inside = False
            continue
        cells = [re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", cell) for cell in line.strip().strip("|").split("|")]
        cells = [re.sub(r"[\\*_`]|<[^>]+>", "", cell).strip() for cell in cells]
        if not inside:
            tables.append([])
        inside = True
        if not all(re.fullmatch(r":?-*:?", cell) for cell in cells):       # the line under the header
            tables[-1].append(cells)
    return tables


def parse_arr(page: str) -> dict:
    """The two tables of the ARR dates page: the cycles, and which venue takes which cycle."""
    cycles, feeds = [], []
    for table in filter(None, _tables(page)):
        header = [cell.lower() for cell in table[0]]
        for row in table[1:]:
            values = dict(zip(header, row, strict=False))
            if "cycle" in values and "submission" in values:
                cycle = _cycle(values)
                if cycle:
                    cycles.append(cycle)
            elif re.search(r"\d{4}$", values.get("venue", "")):
                final = next((v for k, v in values.items() if "submission" in k), "")
                commit = next((v for k, v in values.items() if "commitment" in k), "")
                feeds.append({"venue": values["venue"], "final_submission": _full(final), "final_submission_text": final,
                              "commitment": _full(commit)})
    return {"cycles": cycles, "venues": feeds}


def _cycle(values: dict[str, str]) -> dict | None:
    """One row of the cycles table, or None for a row that names no cycle."""
    match = re.fullmatch(r"([A-Za-z]+)\s+(\d{4})", values["cycle"])
    start = _date(int(match.group(2)), match.group(1), "1") if match else None
    if start is None:
        return None
    out: dict[str, str | None] = {"cycle": values["cycle"], **dict.fromkeys(
        ("submission", "reviews_due", "response_start", "response_end", "meta_release", "cycle_end"))}
    for name, text in values.items():
        field = next((f for column, f in _ARR_COLUMNS.items() if name.startswith(column)), None)
        first, last = _span(start, text)
        if field == "response":
            out["response_start"], out["response_end"] = first, last
        elif field:
            out[field] = first
    return out


def _full(text: str) -> str | None:
    """'December 23, 2026' as an ISO date."""
    match = re.search(rf"{_DAY},?\s*(\d{{4}})", text)
    day = _date(int(match.group(3)), match.group(1), match.group(2)) if match else None
    return day.isoformat() if day else None


def _arr_page(data: bytes) -> dict:
    """The parsed page. ValueError when it has no cycle with a submission date, because then it is not the page we know."""
    arr = parse_arr(data.decode("utf-8", "replace"))
    if not any(cycle["submission"] for cycle in arr["cycles"]):
        raise ValueError("no review cycles were found on it; a newer version of Paperdesk may know the new format")
    return arr


# How each downloaded file is read. A reader raises ValueError with a reason for the user when the file cannot be used.
_READERS: dict[str, Callable[[bytes], list | dict]] = {
    "allconf.json": _json_list, "allacc.json": _json_list, "arr_dates.md": _arr_page}


# ---------------------------------------------------------------- reading the catalogue
def catalog_file(ws: Workspace) -> Path:
    return ws.cache_dir / "catalog.json"


def _read_catalog(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("venues"), dict) or not isinstance(data.get("arr"), dict):
        raise ValueError("not a venue catalogue")
    return {**EMPTY, **data, "arr": {**EMPTY["arr"], **data["arr"]}}


def is_old(ws: Workspace) -> bool:
    """True when there is no list yet, or one from more than a week ago: conferences announce their dates all the time."""
    try:
        return dt.datetime.now(UTC) - dt.datetime.fromisoformat(catalog(ws)["fetched"]) > dt.timedelta(days=7)
    except (TypeError, ValueError):         # none, or a date without a zone
        return True


def catalog(ws: Workspace) -> dict:
    """catalog.json, re-read only when it changes on disk. Shared and read-only: copy what you want to change.

    Empty when nothing was fetched yet, or when the file is damaged: the next refresh repairs it.
    """
    try:
        return ws.cached(catalog_file(ws), _read_catalog)
    except (OSError, ValueError):
        return EMPTY


def venue_key(name: str | None, known: dict) -> str:
    """The catalogue key in a label such as 'ACL 2027' or 'IEEE/ACM CGO 2027'; the first word when none matches."""
    words = str(name or "").split()
    for end in range(len(words), 0, -1):
        if " ".join(words[:end]) in known:
            return " ".join(words[:end])
    return words[0] if words else ""


def tier(venue: dict) -> int:
    """1 = top tier (CORE A* or CCF A), 2 = strong (CORE A or CCF B), 3 = other."""
    rank = venue.get("rank") or {}
    if rank.get("core") == "A*" or rank.get("ccf") == "A":
        return 1
    if rank.get("core") == "A" or rank.get("ccf") == "B":
        return 2
    return 3


def latest_rate(venue: dict) -> dict | None:
    rates = venue.get("accept_rates") or []
    return rates[-1] if rates else None


def parse_tz(text: str | None) -> dt.tzinfo:
    name = (text or "UTC").strip().upper()
    if name in ("AOE", "UTC-12"):
        return AOE
    match = re.match(r"(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", name)
    if match and int(match.group(2)) < 24:
        hours = int(match.group(2)) + int(match.group(3) or 0) / 60
        return dt.timezone(dt.timedelta(hours=hours if match.group(1) == "+" else -hours), name)
    if name in TZ_SEASONAL:
        place, winter = TZ_SEASONAL[name]
        if is_zone(place):
            return zone(place)
        name = winter
    if name in TZ_ABBR:
        return dt.timezone(dt.timedelta(hours=TZ_ABBR[name]), name)
    return UTC


def _utc(local: dt.datetime, tz: dt.tzinfo) -> dt.datetime | None:
    """The moment in UTC. None for a year that is a typing mistake: such a date is no event, and near the years 1 and 9999
    even changing the zone fails."""
    if not config.FIRST_YEAR <= local.year <= config.LAST_YEAR:
        return None
    return local.replace(tzinfo=tz).astimezone(UTC)


def _moment(text: str, tz: dt.tzinfo) -> dt.datetime | None:
    try:
        return _utc(dt.datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S"), tz)
    except ValueError:
        return None


def end_of_day(date: str | None, tz: dt.tzinfo = AOE) -> dt.datetime | None:
    """23:59:59 of an ISO date, or None when there is no such date."""
    try:
        return _utc(dt.datetime.fromisoformat(f"{date}T23:59:59"), tz)
    except ValueError:
        return None


def _own_deadline(date: str, tz: str | None, settings: dict) -> tuple[dt.datetime | None, str]:
    """(moment, label) of a date the user entered: the end of that day in the user's zone, or anywhere on Earth. Records
    from before the choice existed have no `tz` and mean AoE."""
    if tz == "local":
        return end_of_day(date, zone(settings.get("timezone"))), "your time"
    return end_of_day(date), "AoE"


def _event(when: dt.datetime, kind: str, venue: str, **extra) -> dict:
    return {"when": when, "kind": kind, "label": KIND_LABEL[kind], "venue": venue, "key": extra.pop("key", ""),
            "comment": "", "tz": "AoE", "paper": None, "source": "", **extra}


def venue_events(venue: dict) -> list[dict]:
    """Every dated step of every edition of one venue."""
    events = []
    for edition in venue.get("editions", []):
        tz = parse_tz(edition.get("timezone"))
        tz_label = "AoE" if tz is AOE else edition.get("timezone", "UTC")
        name = f"{venue['key']} {edition.get('year', '')}".strip()
        for step in edition.get("timeline", []):
            comment = step.get("comment", "")
            lowered = comment.lower()
            kind = "commitment" if "commit" in lowered else "arr" if "arr" in lowered else "paper"
            common = {"key": venue["key"], "year": edition.get("year"), "comment": comment, "tz": tz_label,
                      "source": "ccfddl", "link": edition.get("link", ""), "place": edition.get("place", ""),
                      "dates": edition.get("date", "")}
            for field, event_kind in (("abstract_deadline", "abstract"), ("deadline", kind)):
                when = _moment(step.get(field, ""), tz)
                if when:
                    events.append(_event(when, event_kind, name, **common))
    return events


def round_events(known: dict, papers: list[dict]) -> list[dict]:
    """Author response and decision of the rounds in which papers are under review. Only of these: for every venue on the watch
    list the dates would be noise. ARR has its own dates, see `arr_events`."""
    events = []
    for paper in papers:
        sub = paper["submissions"][-1] if paper["submissions"] else {}
        if sub.get("form") == "arr" or paper["status"] not in ("submitted", "reviews", "rebuttal", "awaiting"):
            continue
        name = f"{sub.get('venue', '')} {sub.get('edition', '')}".strip()
        key = venue_key(name, known)
        for edition in known.get(key, {}).get("editions", []):
            if not edition.get("year") or str(edition["year"]) not in sub.get("edition", ""):
                continue
            tz, step = parse_tz(edition.get("timezone")), _round_of(edition, str(sub.get("submitted") or ""))
            answered = sub["rebuttal"].get("sent") or sub["rebuttal"].get("due")        # its own due date is shown instead
            for field, kind in (("decision_deadline", "notification"), ("rebuttal_deadline", "response")):
                when = _moment(step.get(field, ""), tz)
                if when and not (answered and kind == "response"):
                    events.append(_event(when, kind, name, key=key, source="ccfddl", comment=step.get("comment", ""),
                                         tz="AoE" if tz is AOE else edition.get("timezone", "UTC")))
    return events


def _round_of(edition: dict, submitted: str) -> dict:
    """The round of an edition that a paper went to: the first one that closed on the day of the submission or later. Two days
    of grace, because the day depends on the time zone and many people note it afterwards."""
    rounds = sorted((step for step in edition["timeline"] if step.get("deadline")), key=lambda step: step["deadline"])
    try:
        day = (dt.date.fromisoformat(submitted) - dt.timedelta(days=2)).isoformat()
    except ValueError:
        day = ""
    return next((step for step in rounds if step["deadline"][:10] >= day), rounds[-1] if rounds else {})


def arr_events(arr: dict) -> list[dict]:
    events = []
    for cycle in arr.get("cycles", []):
        name = f"ARR {cycle['cycle']}"
        steps = (("submission", "arr"), ("reviews_due", "reviews"), ("response_end", "response"), ("meta_release", "meta"))
        for field, kind in steps:
            when = end_of_day(cycle.get(field))
            if when:
                comment = ""
                opens = end_of_day(cycle.get("response_start")) if kind == "response" else None
                if opens:
                    first = opens.astimezone(AOE)
                    comment = f"Window opens {first:%b} {first.day}"
                events.append(_event(when, kind, name, key="ARR", cycle=cycle["cycle"],
                                     comment=comment, source="aclrollingreview.org"))
    for feed in arr.get("venues", []):
        when = end_of_day(feed.get("commitment"))
        if when:
            events.append(_event(when, "commitment", feed["venue"],
                                 key=venue_key(feed["venue"], {}), comment="For papers with ARR reviews and a meta-review",
                                 source="aclrollingreview.org"))
    return events


def paper_events(papers: list[dict], settings: dict) -> list[dict]:
    """The papers' own open deadlines and rebuttal due dates."""
    events = []
    for paper in papers:
        for deadline in paper.get("deadlines", []):
            when, tz = _own_deadline(deadline["date"], deadline.get("tz"), settings)
            if when and not deadline.get("done"):
                events.append(_event(when, "personal", paper["name"], paper=paper["slug"], tz=tz,
                                     label=deadline["label"], source="you"))
        subs = paper.get("submissions") or []
        rebuttal = (subs[-1].get("rebuttal") or {}) if subs else {}
        when, tz = _own_deadline(rebuttal.get("due"), rebuttal.get("tz"), settings)
        if when and paper["status"] == "rebuttal":
            events.append(_event(when, "rebuttal", paper["name"], paper=paper["slug"], tz=tz, source="you"))
    return events


def extras(ws: Workspace) -> dict:
    """Dates the catalogue lacks (notifications, camera-ready) and notes on venue editions: the file that ships with
    Paperdesk, plus the user's own extras.yaml. Returns {"dates": [...], "notes": {"ACL 2027": str}, "no_findings": [str]}."""
    dates, notes, no_findings = [], {}, []
    for path in (PACKAGED / "extras.yaml", ws.root / "extras.yaml"):
        data, _ = ws.optional_yaml(path)
        if isinstance(data.get("dates"), list):
            dates.extend(item for item in data["dates"] if isinstance(item, dict))
        if isinstance(data.get("notes"), dict):
            notes.update({str(k): str(v) for k, v in data["notes"].items()})
        if isinstance(data.get("no_findings"), list):
            no_findings.extend(map(str, data["no_findings"]))
    return {"dates": dates, "notes": notes, "no_findings": no_findings}


def has_findings(ws: Workspace, name: str) -> bool:
    """Whether a paper can end up in Findings at a venue such as "COLING 2027". ARR venues do unless extras.yaml says no."""
    wanted = " ".join(name.split()).casefold()
    editions = [" ".join(edition.split()).casefold() for edition in extras(ws)["no_findings"]]
    return not any(wanted in (edition, edition.rpartition(" ")[0]) for edition in editions)


def _date_problem(item: object) -> str | None:
    """Why an entry of `dates` in extras.yaml cannot be shown, or None."""
    if not isinstance(item, dict):
        return "it should be a group with venue, kind and date"
    kind, venue = item.get("kind", "other"), item.get("venue")
    if not isinstance(kind, str) or kind not in KIND_LABEL:
        return f"kind should be one of {', '.join(KIND_LABEL)}"
    if not isinstance(venue, (str, int)) or not str(venue).strip():
        return "venue should be a name such as ACL 2027"
    if end_of_day(str(item.get("date"))[:10]) is None:
        return f"date should be a day between {config.FIRST_YEAR} and {config.LAST_YEAR}, such as 2027-04-20"
    return None


def check_extras(data: dict) -> list[str]:
    """What cannot be used in an extras.yaml, in words for the user."""
    dates, notes = data.get("dates") or [], data.get("notes") or {}
    out = [] if isinstance(notes, dict) else ["notes should be a group: a venue edition and a sentence"]
    if not isinstance(data.get("no_findings") or [], list):
        out.append("no_findings should be a list of venue editions, such as [COLING 2027]")
    if not isinstance(dates, list):
        return [*out, "dates should be a list"]
    found = ((number, _date_problem(item)) for number, item in enumerate(dates, start=1))
    return out + [f"entry {number} of dates: {problem}" for number, problem in found if problem]


def extra_events(ws: Workspace) -> list[dict]:
    """The entries of extras.yaml that can be shown; `store.broken` reports the others."""
    known, events = catalog(ws)["venues"], []
    for item in extras(ws)["dates"]:
        if _date_problem(item):
            continue
        kind, venue = item.get("kind", "other"), str(item["venue"])
        events.append(_event(end_of_day(str(item["date"])[:10]), kind, venue, key=venue_key(venue, known),
                             label=str(item.get("label") or KIND_LABEL[kind]), comment=str(item.get("note") or ""),
                             source="extras", link=str(item.get("source") or "")))
    return events


def uses_arr(settings: dict, papers: list[dict] | None = None) -> bool:
    """True when ACL Rolling Review matters to this user: an ARR venue is watched, or a paper is under review there."""
    watched = any(info.get("arr") for info in (settings.get("watch") or {}).values())
    return watched or any(p["submissions"] and p["submissions"][-1].get("form") == "arr" for p in papers or [])


def all_events(ws: Workspace, settings: dict, papers: list[dict] | None = None, only_watched: bool = True) -> list[dict]:
    """Deadlines of the watched venues, the ARR cycles, what is next for papers under review and the papers' own deadlines,
    oldest first.

    The ARR site and ccfddl both list commitment dates; the duplicate (same venue, kind and day) is dropped.
    """
    data = catalog(ws)
    watch = settings.get("watch") or {}
    events = []
    for key, venue in data["venues"].items():
        if only_watched and key not in watch:
            continue
        events.extend(venue_events(venue))
    if not only_watched or uses_arr(settings, papers):
        events.extend(arr_events(data["arr"]))
    events.extend(e for e in extra_events(ws) if not only_watched or e["key"] in watch)
    events.extend(round_events(data["venues"], papers or []))
    events.extend(paper_events(papers or [], settings))
    seen, unique = set(), []
    for event in sorted(events, key=lambda e: (e["when"], e["source"] != "ccfddl")):
        marker = (event["venue"], event["kind"], event["when"].date(), event["paper"], event["label"])
        if marker not in seen:
            seen.add(marker)
            unique.append(event)
    return unique


def localise(events: list[dict], settings: dict, now: dt.datetime | None = None) -> list[dict]:
    """Add the local time and the days left to each event (in place) and return the list. An event at the very end of the
    calendar, which has no local time, is left out."""
    here = zone(settings.get("timezone"))
    now = now or dt.datetime.now(UTC)
    out = []
    for event in events:
        try:
            local = event["when"].astimezone(here)
        except OverflowError:
            continue
        event["local"] = local
        event["days"] = (local.date() - now.astimezone(here).date()).days
        event["past"] = event["when"] < now
        out.append(event)
    return out


def upcoming(ws: Workspace, settings: dict, papers: list[dict] | None = None, days: int = 400,
             now: dt.datetime | None = None) -> list[dict]:
    """The events of the next days, oldest first. What the user planned for a paper stays when its date has passed, until it
    is ticked, sent or removed: the one that was missed is the last that should disappear."""
    now = now or dt.datetime.now(UTC)
    events = localise(all_events(ws, settings, papers), settings, now)
    return [e for e in events if (not e["past"] or e["paper"]) and e["days"] <= days]


def next_deadline(venue: dict, now: dt.datetime | None = None) -> dict | None:
    """The next submission deadline (paper or ARR) of a venue, if one is announced."""
    now = now or dt.datetime.now(UTC)
    future = [e for e in venue_events(venue) if e["when"] > now and e["kind"] in ("paper", "arr")]
    return min(future, key=lambda e: e["when"]) if future else None


def next_step(venue: dict, now: dt.datetime | None = None) -> dict | None:
    """The next dated step of a venue, whatever it is (abstract, paper, ARR or commitment deadline)."""
    now = now or dt.datetime.now(UTC)
    future = [e for e in venue_events(venue) if e["when"] > now]
    return min(future, key=lambda e: e["when"]) if future else None


def decision_date(ws: Workspace, paper: dict) -> dt.datetime | None:
    """When the submission in progress is decided, or its meta-review released if it can be committed then. None when nothing
    is under review or the date is not known."""
    sub = paper["submissions"][-1] if paper["submissions"] else None
    if sub is None or paper["status"] not in ("submitted", "reviews", "rebuttal", "awaiting"):
        return None
    if sub.get("form") == "arr" and not sub["commitment"].get("venue"):
        return end_of_day((arr_cycle(ws, sub.get("edition", "")) or {}).get("meta_release"))
    place = (sub["commitment"].get("venue") or f"{sub.get('venue', '')} {sub.get('edition', '')}").strip()
    events = [*round_events(catalog(ws)["venues"], [paper]), *extra_events(ws)]
    return min((e["when"] for e in events if e["kind"] == "notification" and e["venue"] == place), default=None)


def arr_cycle(ws: Workspace, name: str) -> dict | None:
    """The ARR cycle called e.g. 'October 2026'."""
    for cycle in catalog(ws)["arr"]["cycles"]:
        if cycle["cycle"].lower() == (name or "").strip().lower():
            return cycle
    return None
