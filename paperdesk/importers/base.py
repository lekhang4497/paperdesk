"""What every importer shares: clean text, scores, review forms, and `build`, which puts the normalised import together.

notes.py (JSON) and printed.py (PDF) only find out who wrote what: they give `build` a `Page` with one `Reply` per review,
meta-review, decision or comment. Everything that decides what a reply means is here, so both ways in give the same result.

The normalised import is a plain dict, ready for JSON:

    source, fetched, forum, url, number, title, abstract, keywords, authors, domain, venue, edition, form, submitted,
    form_fields, form_primary       the review form, only when config.FORMS has none that fits
    reviews    [{id, reviewer, date, modified, scores: {key: number}, score_text: {key: "3 = Findings: ..."},
                 sections: [{label, text}]}]
                found: {key: number or None} is added to a review or the meta-review by the preview when the user
                corrected a score there. It keeps what OpenReview said.
    meta       {id, date, modified, score, scores, recommendation, sections} or None
    decision   {id, result, text, track, date, comment} or None       result: a key of config.RESULTS, None when not understood
    thread     [{id, replyto, kind: "rebuttal" | "comment", author, date, text}]
    warnings   [str]        complete   bool: every reply of the page is in here
    reviewed_in  forum id of the ARR paper that a commitment (ACL, EMNLP, ...) belongs to, else None
    commitment   {venue, date, forum} for a paper that was reviewed at ARR and committed, else None
    previous     forum id of the earlier submission that an ARR resubmission names, else None
"""
from __future__ import annotations

import copy
import datetime as dt
import math
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from .. import config
from ..errors import ActionError
from .places import Place

SITE = "https://openreview.net"
FORUM_LINK = re.compile(r"forum\?(?:[^\s\"]*&)?id=([A-Za-z0-9_-]{1,64})")
NOTE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

# Titles the site makes itself, such as "Official Review of Paper9 by Reviewer aB3d". They say nothing new.
MADE_TITLE = re.compile(r"(?:Official |Meta |Paper )?(?:Review|Comment|Decision|Rebuttal)\b.*(?:Paper|Submission|by )|"
                        r"Paper Decision$")


class ImportProblem(ActionError):
    """The file or answer cannot be imported. The message is written for the user."""


# ---------------------------------------------------------------- text
# NFKC turns "10²" into "102" and "½" into "1/2" with an odd slash. Those characters mean something, so they stay.
_KEEP = "".join(chr(c) for c in range(0xA0, 0x2190)
                if unicodedata.decomposition(chr(c)).startswith(("<super>", "<sub>", "<fraction>")) or c == 0x2122)
_PIECES = re.compile(f"([{re.escape(_KEEP)}]+)")


def clean(value: Any) -> str:
    """Text as Paperdesk stores it: joined letters taken apart ('ﬁ'), icon characters and invisible ones removed, Unix line
    ends, no spaces at line ends and at most one empty line in a row."""
    text = str("" if value is None else value).replace("\r\n", "\n")
    text = re.sub("[\r\u0085\u2028\u2029]", "\n", text)
    text = "".join(part if i % 2 else unicodedata.normalize("NFKC", part) for i, part in enumerate(_PIECES.split(text)))
    # Co: private use, where icon fonts live. Cf: zero-width characters and soft hyphens. Cs: halves of characters.
    text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Co", "Cf", "Cc", "Cs"))
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def line(value: Any) -> str:
    return " ".join(clean(value).split())


def pretty(name: str) -> str:
    """'summary_of_strengths' as the page shows it: 'Summary Of Strengths'."""
    return " ".join(word[:1].upper() + word[1:] for word in name.replace("_", " ").split())


def key_of(label: str) -> str:
    """'Overall Assessment' and 'overall_assessment' are the same field."""
    return re.sub(r"\W+", "_", label.strip()).strip("_").lower()[:60]


def day(value: Any) -> str | None:
    """'2026-11-20' for a date or datetime with a plausible year, else None."""
    if isinstance(value, dt.date) and config.FIRST_YEAR <= value.year <= config.LAST_YEAR:
        return value.isoformat()[:10]
    return None


def now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def forum_url(forum: str | None) -> str | None:
    return f"{SITE}/forum?id={forum}" if forum else None


def forum_in(text: Any) -> str | None:
    """The forum id in a link such as https://openreview.net/forum?id=AbC123xYz."""
    found = FORUM_LINK.search(re.sub(r"\s+", "", str(text or "")))
    return found.group(1) if found else None


# ---------------------------------------------------------------- what the importers hand over
@dataclass
class Field:
    """One line of a form: 'Rating: 6: marginally above the threshold'. `raw` is a number when OpenReview stores one."""

    key: str
    label: str
    text: str
    raw: Any = None


@dataclass
class Reply:
    """A note below the submission. `type` is what the page calls it ("Official Review"), `who` who signed ("Reviewer aB3d")."""

    type: str
    who: str
    fields: list[Field] = field(default_factory=list)
    id: str | None = None
    replyto: str | None = None
    date: str | None = None
    modified: str | None = None
    title: str = ""


@dataclass
class Page:
    """A submission with everything below it."""

    source: str
    place: Place
    title: str
    fields: list[Field]
    replies: list[Reply]
    names: dict = field(default_factory=dict)       # the venue group's settings, {} when unknown
    authors: list[str] = field(default_factory=list)
    signers: list[str] = field(default_factory=list)            # other names the authors sign with
    forum: str | None = None
    domain: str | None = None
    number: str = ""
    submitted: str | None = None
    state: dict | None = None                       # the outcome that the venue id or line tells: {result, track, date}
    warnings: list[str] = field(default_factory=list)
    complete: bool = True

    def text(self, *keys: str) -> str:
        return next((f.text for key in keys for f in self.fields if f.key == key and f.text), "")


# ---------------------------------------------------------------- who and what
KINDS = {
    "official review": "review", "review": "review", "program committee review": "review",
    "meta review": "meta", "metareview": "meta", "decision": "decision", "acceptance decision": "decision",
    "rebuttal": "rebuttal", "author rebuttal": "rebuttal", "author response": "rebuttal", "response": "rebuttal",
    "official comment": "comment", "public comment": "comment", "comment": "comment",
    "withdrawal": "withdrawal", "withdrawn submission": "withdrawal",
    "desk rejection": "desk-rejection", "desk rejected submission": "desk-rejection",
}
_NAMED = (("review_name", "review"), ("meta_review_name", "meta"), ("decision_name", "decision"), ("rebuttal_name", "rebuttal"),
          ("withdrawal_name", "withdrawal"), ("desk_rejection_name", "desk-rejection"))
_MESSAGE = re.compile(r"comment|response|report|rebuttal|discussion", re.I)


def plain(name: str) -> str:
    return " ".join(name.replace("_", " ").lower().split())


def kind_of(reply: Reply, names: dict) -> str:
    """review, meta, decision, rebuttal, comment, withdrawal, desk-rejection or other."""
    table = dict(KINDS)
    more = names.get("review_names")
    table.update({plain(name): "review" for name in more if isinstance(name, str)} if isinstance(more, list) else {})
    table.update({plain(names[key]): kind for key, kind in _NAMED if isinstance(names.get(key), str) and names[key]})
    name = plain(reply.type)
    if name in table:
        return table[name]
    # A venue with its own word for it, such as "Paper Review". Without a main score it is no review of the paper: "AI Review".
    scored = any(f.key in PRIMARY and score_of(f) is not None for f in reply.fields)
    return "review" if scored and name.endswith("review") and not re.search(r"meta|ethic", name) else "other"


def reviewer_name(who: str, names: dict) -> str:
    """'aB3d' for 'Reviewer aB3d' and for AAAI's 'Program Committee aB3d'; 'R3' for the older 'AnonReviewer3'."""
    prefix = line(str(names.get("reviewers_anon_name") or "").replace("_", " "))
    for start in filter(None, (prefix, "Reviewer", "Program Committee")):
        if who.lower().startswith(f"{start.lower()} ") and who[len(start):].strip():
            return who[len(start):].strip()
    old = re.fullmatch(r"AnonReviewer(\d+)", who)
    code = re.fullmatch(r"\D+ (?=\w*(?:\d|\B[A-Z]))(\w{4})", who)          # "Referee x1Yz": the four random characters
    return f"R{old.group(1)}" if old else code.group(1) if code else who


def is_author(who: str, page: Page) -> bool:
    return who == "Authors" or who in page.authors or who in page.signers


# ---------------------------------------------------------------- scores
_NUMBER = re.compile(r"(-?\d+(?:\.\d+)?)\s*(?:$|[:=]|/\s*\d+\b|[.\-–)]\s+\D|[a-z]{3,12}(?: [a-z]{3,12})?$)")
_SCORED = re.compile(r"rating|recommendation|assessment|confidence|soundness|presentation|contribution|excitement|reproducib|"
                     r"significance|originality|quality|clarity|informative|novelty|dataset|software|correctness|score|merit|"
                     r"impact|relevance|expertise|familiar|evaluation|interest")
_WORDS = re.compile(r"justif|comment|explan|reason|summary|strength|weak|question|suggest|limitation|elaborat|flag|respons|text$")
_COUNTED = re.compile(r"(?:^|_)(?:time|hours|year|number|pages?|count|id|version)(?:_|$)")
_NOISE = re.compile(r"acknowledg|code_of_conduct|certification|policy_compliance|responsible_review")   # promises, not opinions
# The main score, in the order of trust, for a venue that does not say which field it is.
PRIMARY = ("overall_assessment", "overall_recommendation", "overall_rating", "overall_score", "overall_evaluation",
           "overall_merit", "rating", "recommendation", "overall", "score", "final_rating", "evaluation")
CONFIDENCE = ("confidence", "reviewer_confidence", "confidence_score", "review_confidence", "confidence_level")
# Editions whose main score had another scale than the form of today: before 2025 both went from 1 to 10.
OLD_SCALES = {"neurips": (2025, 10), "icml": (2025, 10)}


def number(raw: Any) -> float | int | None:
    """8 -> 8, '8: accept, good paper' -> 8, '3.5 = Borderline' -> 3.5, '3 good' -> 3, '3. Weak accept' -> 3, 'Accept' -> None."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, str):
        found = _NUMBER.match(raw.strip())
        raw = float(found.group(1)) if found else math.nan
    if not isinstance(raw, (int, float)) or not math.isfinite(raw) or abs(raw) > 1000:
        return None
    return int(raw) if raw == int(raw) else float(raw)


def score_of(item: Field) -> float | int | None:
    """The number of a score field. A stored number always counts, unless it counts hours or pages; a text only when the field
    is named like a score, so that '3 typos: ...' under Comments is none."""
    if _WORDS.search(item.key) or _COUNTED.search(item.key):
        return None
    if isinstance(item.raw, (int, float)):
        return number(item.raw)
    return number(item.text) if _SCORED.search(item.key) else None


def _main_field(names: dict, setting: str, fields: list[Field], fallback: tuple[str, ...]) -> str | None:
    """The key of the field a venue names in `setting`; else the first of the usual names that has a value."""
    have = {f.key for f in fields if score_of(f) is not None or (setting.startswith("meta") and f.text)}
    named = key_of(str(names.get(setting) or ""))
    return named if named in have else next((key for key in fallback if key in have), None)


def _scores(item: Reply, page: Page, main: str) -> tuple[dict, dict, list[dict]]:
    """(scores by form key, what the reviewer chose in words, the rest as text). `main` is the form's key for the main score."""
    known = {f["key"] for f in config.FORMS[page.place.form]["fields"]}
    marked = bool(config.FORMS[page.place.form]["marks"])
    primary = _main_field(page.names, "review_rating", item.fields, PRIMARY)
    confidence = _main_field(page.names, "review_confidence", item.fields, CONFIDENCE)
    scores, words, sections = {}, {}, []
    for entry in item.fields:
        value = score_of(entry)
        key = {primary: main, confidence: "confidence"}.get(entry.key, entry.key)
        # ARR's scale has names for its points; extra fields would replace that form, so they stay text there.
        if value is None or key in scores or (marked and key not in known):
            if entry.text and not _NOISE.search(entry.key):
                sections.append({"label": entry.label, "text": entry.text})
            continue
        scores[key] = value
        if entry.text != f"{value:g}":
            words[key] = line(entry.text)
    return scores, words, sections


# ---------------------------------------------------------------- review forms
def _scale(low: float, high: float, step: float, values: list[float]) -> dict:
    """The smallest usual scale that has the given one and all values inside."""
    if values and max(values) > high:
        high = next((top for top in (5, 10, 100, 1000) if top >= max(values)), max(values))
    if values and min(values) < low:
        low = 0 if min(values) >= 0 else -next(top for top in (3, 5, 10, 100, 1000) if top >= -min(values))
    if any(round(v / step, 6) % 1 for v in values):
        step = 0.5 if all(round(v * 2, 6) % 1 == 0 for v in values) else 0.1
    return {"min": low, "max": high, "step": step}


def form_for(form: str, edition: str, scores: list[dict], primary: str | None = None,
             own: list[dict] | None = None) -> tuple[list[dict], str | None]:
    """(form_fields, form_primary) of a submission so that all `scores` fit, or ([], None) when config.FORMS[form] fits as it is.

    An unknown venue ("generic") gets the fields its reviews have. A known form is widened when an edition has more fields or a
    longer scale. `own` are the fields a submission already has, `primary` is the key of its main score.
    """
    standard = [{k: v for k, v in f.items() if k != "extra"} for f in config.FORMS[form]["fields"]]
    values: dict[str, list[float]] = {}
    for key, value in ((k, v) for box in scores for k, v in box.items()):
        values.setdefault(key, []).append(value)
    fields = [dict(f) for f in own or standard]
    if form == "generic" and not own and not set(values) <= {f["key"] for f in standard}:
        fields = []
    since, top = OLD_SCALES.get(form, (0, 0))
    year = re.search(r"\b(?:19|20)\d\d\b", edition or "")
    if not own and year and int(year.group()) < since:
        fields[0]["max"] = top                      # the first field of every form is its main score
    have = [f["key"] for f in fields]
    like = fields[-1] if fields else {"min": 1, "max": 5}       # a new field usually has the scale of the form's last one
    fields += [{"key": k, "label": pretty(k), "min": like["min"], "max": like["max"], "step": 1} for k in values if k not in have]
    for entry in fields:
        entry.update(_scale(entry["min"], entry["max"], entry["step"], values.get(entry["key"], [])))
    if not own and fields == standard:
        return [], None
    keys = [f["key"] for f in fields]
    usual = [primary, config.FORMS[form]["primary"], *(k for k in keys if k != "confidence"), *keys]
    first = next(k for k in usual if k in keys)
    return sorted(fields, key=lambda f: f["key"] != first), first


# ---------------------------------------------------------------- decisions
_TRACK = re.compile(r"\(([^()]{1,60})\)|\b(oral|spotlight|poster|main conference|main|findings|highlight|regular)\b", re.I)


def read_decision(text: str, names: dict) -> tuple[str | None, str]:
    """(key of config.RESULTS or None, track) for what the program chairs chose: "Accept (Poster)" is ("accepted", "Poster").

    The venue's own list of accepting options is not enough: ACL uses "Main Conference" and "Findings", and some venues leave
    the default list in place although they write something else.
    """
    text, lower = line(text), line(text).lower()
    given = names.get("accept_decision_options")
    options = [str(option).lower() for option in given] if isinstance(given, list) else []
    track = _TRACK.search(text)
    track_text = next((g for g in track.groups() if g), "").strip() if track else ""
    if lower not in options:
        if "withdr" in lower:
            return "withdrawn", ""
        if "desk" in lower and "reject" in lower:
            return "desk-rejected", ""
        if "reject" in lower or re.search(r"\bnot\b.*\baccept", lower) or "decline" in lower:
            return "rejected", ""
        if "accept" not in lower and re.search(r"resubmi|\brevis", lower):
            return "resubmit", ""
        if "accept" not in lower and not (track and len(lower) <= 40):
            return None, ""
    return "accepted", track_text[:1].upper() + track_text[1:]


# ---------------------------------------------------------------- putting it together
def _body(item: Reply) -> str:
    """The text of a comment. A single field needs no label; several do."""
    fields = [f for f in item.fields if f.text and not _NOISE.search(f.key)]
    if len(fields) == 1:
        return fields[0].text
    return "\n\n".join(f"{f.label}:{' ' if len(f.text) < 100 else chr(10)}{f.text}" for f in fields)


def _review(item: Reply, page: Page, main: str) -> dict:
    scores, words, sections = _scores(item, page, main)
    return {"id": item.id, "reviewer": reviewer_name(item.who, page.names), "date": item.date, "modified": item.modified,
            "scores": scores, "score_text": words, "sections": sections}


def _meta(item: Reply, page: Page, rating: set[str]) -> dict:
    """`rating` are the names of the reviews' main score. Only a chair who fills in the same field uses the same scale, as at
    ARR; elsewhere "2: Reject" is a recommendation in words, not a 2 out of 10."""
    main = _main_field(page.names, "meta_review_recommendation", item.fields, PRIMARY)
    chosen = next((f for f in item.fields if f.key == main), None)
    scores = {f.key: value for f in item.fields if (value := score_of(f)) is not None}
    return {"id": item.id, "date": item.date, "modified": item.modified, "score": scores.get(main) if main in rating else None,
            "scores": scores, "recommendation": line(chosen.text) if chosen else "",
            "sections": [{"label": f.label, "text": f.text} for f in item.fields
                         if f.text and f is not chosen and f.key not in scores and not _NOISE.search(f.key)]}


def _decision(item: Reply, page: Page) -> dict:
    named = key_of(str(page.names.get("decision_field_name") or "decision"))
    chosen = next((f for key in (named, "decision", "recommendation", "final_decision", "verdict")
                   for f in item.fields if f.key == key and f.text), None)
    text = line(chosen.text) if chosen else ""
    result, track = read_decision(text, page.names) if text else (None, "")
    rest = Reply(item.type, item.who, [f for f in item.fields if f is not chosen])
    return {"id": item.id, "result": result, "text": text, "track": track, "date": item.date, "comment": _body(rest)}


def _latest(items: list[Reply]) -> Reply | None:
    return max(items, key=lambda r: r.date or "") if items else None


def build(page: Page) -> dict:
    """The normalised import of a page."""
    kinds = [(item, kind_of(item, page.names)) for item in page.replies]
    of = lambda kind: [item for item, k in kinds if k == kind]          # noqa: E731
    main = config.FORMS[page.place.form]["primary"]
    rating = [key for r in of("review") if (key := _main_field(page.names, "review_rating", r.fields, PRIMARY))]
    if page.place.form == "generic" and rating:         # an unknown venue keeps its own word for the main score
        main = rating[0]
    reviews = _own_names([_review(item, page, main) for item in of("review")])
    meta_note, decision_note = _latest(of("meta")), _latest(of("decision"))
    decision = _decision(decision_note, page) if decision_note else None
    if page.state and (decision is None or decision["result"] is None or page.state["result"] in ("withdrawn", "desk-rejected")):
        left = _latest(of("withdrawal") + of("desk-rejection"))
        decision = {"id": None, "text": "", "track": "", "comment": "", **(decision or {}), **page.state,
                    "date": (left.date if left else None) or (decision or {}).get("date") or page.state.get("date")}
    used = [meta_note, decision_note]
    out = {
        "source": page.source, "fetched": now(), "forum": page.forum, "url": forum_url(page.forum), "number": page.number,
        "title": line(page.title), "abstract": page.text("abstract"),
        "keywords": [k for k in map(line, re.split(r"[,;\n]", page.text("keywords"))) if k], "authors": page.authors,
        "domain": page.domain, "venue": page.place.venue, "edition": page.place.edition, "form": page.place.form,
        "form_fields": [], "form_primary": None, "submitted": page.submitted,
        "reviews": reviews, "decision": decision,
        "meta": _meta(meta_note, page, {*rating, "overall_assessment"}) if meta_note else None,
        "thread": _thread([(i, k) for i, k in kinds if k != "review" and i not in used], reviews, page),
        "warnings": list(dict.fromkeys(page.warnings)), "complete": page.complete,
        "reviewed_in": forum_in(page.text("paper_link")), "commitment": None, "previous": forum_in(page.text("previous_url")),
    }
    if out["reviewed_in"]:
        out["commitment"] = {"venue": f"{out['venue']} {out['edition']}".strip(), "date": out["submitted"], "forum": out["forum"]}
    if decision and decision["result"] is None and decision["text"]:
        out["warnings"].append(f"The decision “{decision['text'][:80]}” was not understood. Record the outcome yourself.")
    _set_form(out, main)
    return out


def _own_names(reviews: list[dict]) -> list[dict]:
    """Oldest first, every review with its own name: the later one of two by the same reviewer becomes 'aB3d (2)'."""
    reviews.sort(key=lambda r: r["date"] or "9999")
    taken: set[str] = set()
    for index, review in enumerate(reviews, start=1):
        name, count = review["reviewer"] or f"R{index}", 2
        while name in taken:
            name, count = f"{review['reviewer']} ({count})", count + 1
        review["reviewer"] = name
        taken.add(name)
    return reviews


def _thread(items: list[tuple[Reply, str]], reviews: list[dict], page: Page) -> list[dict]:
    """The discussion, oldest first. Whatever the authors write after the first review came is their response."""
    first = min((r["date"] or "" for r in reviews), default=None)
    out = []
    for item, kind in items:
        text = _body(item)
        if not text or kind in ("withdrawal", "desk-rejection") or (kind == "other" and is_author(item.who, page)
                                                                    and not _MESSAGE.search(item.type)):
            continue            # forms that the authors fill in, such as a checklist, are no part of the discussion
        answer = kind in ("rebuttal", "comment") and is_author(item.who, page) and "confidential" not in plain(item.type)
        response = answer and first is not None and (not item.date or item.date >= first)
        headings = ["" if kind in ("rebuttal", "comment") else item.type, "" if item.title == item.type else item.title]
        out.append({"id": item.id, "replyto": item.replyto, "kind": "rebuttal" if response else "comment", "author": item.who,
                    "date": item.date, "text": "\n\n".join(filter(None, [*headings, text]))})
    return sorted(out, key=lambda t: t["date"] or "")


def _set_form(imported: dict, main: str) -> None:
    """The review form that fits the scores. The meta-review's score only counts when it is on the scale of the reviews, because
    chairs of some venues choose on another one; for an unknown venue it helps to find the scale."""
    meta, scores = imported["meta"] or {}, [r["scores"] for r in imported["reviews"]]
    if imported["form"] == "generic" and meta.get("score") is not None:
        scores.append({main: meta["score"]})
    imported["form_fields"], imported["form_primary"] = form_for(imported["form"], imported["edition"], scores, main)
    fields = imported["form_fields"] or config.FORMS[imported["form"]]["fields"]
    scale = next(f for f in fields if f["key"] == (imported["form_primary"] or config.FORMS[imported["form"]]["primary"]))
    if meta.get("score") is not None and not scale["min"] <= meta["score"] <= scale["max"]:
        meta["score"] = None


def complete(imported: dict) -> dict:
    """A copy with every key that is described above."""
    texts = dict.fromkeys(("number", "title", "abstract", "venue", "edition"), "")
    lists = {key: [] for key in ("keywords", "authors", "form_fields", "reviews", "thread", "warnings")}
    nothing = dict.fromkeys(("forum", "url", "domain", "form_primary", "submitted", "meta", "decision", "reviewed_in",
                             "commitment", "previous"))
    out = {"source": "openreview-json", "fetched": now(), **texts, **lists, **nothing, "form": "generic", "complete": True,
           **copy.deepcopy(imported)}
    dated = {"id": None, "date": None}
    blank = {**dated, "reviewer": "", "scores": {}, "score_text": {}, "sections": []}
    out["reviews"] = [{**blank, "modified": r.get("date"), **r} for r in out["reviews"]]
    out["thread"] = [{**dated, "replyto": None, "kind": "comment", "author": "", "text": "", **m} for m in out["thread"]]
    if out["meta"]:
        out["meta"] = {**dated, "modified": out["meta"].get("date"), "score": None, "scores": {}, "recommendation": "",
                       "sections": [], **out["meta"]}
    if out["decision"]:
        out["decision"] = {**dated, "result": None, "text": "", "track": "", "comment": "", **out["decision"]}
    return out
