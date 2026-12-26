"""Put a normalised import into a paper's record: add what is new, update what OpenReview changed, leave the rest alone.

- Every step uses the action of store.py that a button uses, dated with the note's date. Nothing moves a paper back.
- A score changes only when OpenReview changed it since the last import, or when none was imported before. So a correction
  that the user made by hand stays. For one made in the preview, `found` says what OpenReview had.
- The same data twice changes nothing. import.json, next to the review texts, remembers what came in last.
- An older copy of a review (a page printed last week) does not replace a newer one, and text from a PDF not the original.

A submission that has an outcome already, or that is older than the current one, is worked on in a stand-in: a paper that has
only this submission. The same actions do the same things to it, and the status of the real paper cannot move.

`Merge.run` changes the paper dict it is given. With `write` False it writes no file; that is the plan the preview shows.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

from .. import config, store
from ..errors import ActionError
from ..workspace import Workspace
from . import match, render
from .base import complete, form_for, forum_url

LIVE = ("submitted", "reviews", "rebuttal", "awaiting")         # a submission is in progress and has no outcome yet
SUPERSEDED = "Set by an import, because a newer submission followed."


# ---------------------------------------------------------------- the last import
def previous_import(ws: Workspace, slug: str, sub_id: str) -> dict | None:
    """What came in last for a submission, or None."""
    try:
        path = store.open_data_file(ws, store.rel_file(ws, store.review_dir(ws, slug, sub_id) / "import.json"), (".json",))
        return complete(json.loads(path.read_text(encoding="utf-8")))       # an older version may have written fewer keys
    except (ActionError, OSError, AttributeError, KeyError, TypeError, ValueError):
        return None


def _rank(data: dict) -> int:
    """A PDF has the text as drawn, the others have the original."""
    return 0 if data.get("source") == "openreview-pdf" else 1


def _is_newer(new: dict, old: dict, better: bool) -> bool:
    """Whether to take `new`. The two dates come from different clocks, so within a day the better source decides."""
    apart = match.days_apart(new.get("modified") or new.get("date"), old.get("modified") or old.get("date")) or 0
    return apart > 1 or (apart >= -1 and better)


def _same_message(one: dict, two: dict) -> bool:
    if one["id"] and two["id"]:
        return one["id"] == two["id"]
    return (one["author"] == two["author"] and abs(match.days_apart(one["date"], two["date"]) or 0) <= 1
            and match.fold(one["text"])[:40] == match.fold(two["text"])[:40])


def _put(scores: dict, key: str, value: float | None) -> None:
    """Set a score, or clear it with None. A new one goes to its place at the end."""
    scores.pop(key, None)
    if value is not None:
        scores[key] = value


def _lay_typed(kept: dict, new: dict) -> dict:
    """An older copy that stays, with the scores that the user typed into the preview of the new one."""
    if not new.get("found"):
        return kept
    kept["found"] = {**(kept.get("found") or {}), **new["found"]}
    for key in new["found"]:
        if "score" in new:                                      # the meta-review has a single one
            kept["score"] = new["score"]
        else:
            _put(kept["scores"], key, new["scores"].get(key))
    return kept


def combine(old: dict | None, new: dict) -> dict:
    """The new import, with what the old one knows better: ids, newer or original texts, and replies that are missing now."""
    if not old:
        return new
    better = _rank(new) >= _rank(old)
    out = {**copy.deepcopy(new if better else old), "fetched": new["fetched"]}
    rest, out["reviews"] = list(old["reviews"]), []
    for review in new["reviews"]:
        known = match.same_review(review, rest)
        rest = [r for r in rest if r is not known]
        best = review if known is None or _is_newer(review, known, better) else known
        identity = {"id": review["id"] or (known or {}).get("id"), "reviewer": review["reviewer"]}
        kept = {**copy.deepcopy(best), **identity}
        out["reviews"].append(_lay_typed(kept, review) if best is known else kept)
    out["reviews"] += copy.deepcopy(rest)
    for part in ("meta", "decision"):
        mine, theirs = new[part], old.get(part)
        if mine and theirs:
            best = mine if _is_newer(mine, theirs, better) else theirs
            kept = {**copy.deepcopy(best), "id": mine["id"] or theirs.get("id")}
            out[part] = _lay_typed(kept, mine) if best is theirs else kept
        else:
            out[part] = copy.deepcopy(mine or theirs)
    if not better or not new["complete"] or _rank(new) == _rank(old):       # an older copy, or a page that lacks some of them
        first, second = (new, old) if better else (old, new)
        extra = [m for m in second["thread"] if not any(_same_message(m, known) for known in first["thread"])]
        out["thread"] = sorted(copy.deepcopy(first["thread"] + extra), key=lambda m: m["date"] or "")
    out["commitment"] = new["commitment"] or old.get("commitment")
    return out


# ---------------------------------------------------------------- the merge
class Merge:
    """One import on its way into one paper. `changes` tells the user what was done, `warnings` what was left alone."""

    def __init__(self, ws: Workspace, paper: dict, imported: dict, write: bool):
        self.ws, self.paper, self.imported, self.write = ws, paper, imported, write
        self.changes: list[str] = []
        self.warnings: list[str] = []
        self.new_submission = self.wrote = False
        self.sub: dict = {}             # the submission this is about
        self.at = paper                 # the paper to run the actions on: the real one or a stand-in
        self.old: dict | None = None    # the last import of this submission

    def run(self) -> None:
        was = self.paper["status"]
        if not self.paper["title"] and self.imported["title"]:
            self.paper["title"] = self.imported["title"]
            self.changes.append("Title filled in")
        found = match.find_submission(self.paper, self.imported)
        if found is not None:
            self._update(found)
        else:
            self._add()
        if was != self.paper["status"]:
            before, after = (config.STATUSES[s]["label"] for s in (was, self.paper["status"]))
            self.changes.append(f"The paper moves from “{before}” to “{after}”")

    # ---- a submission that is in the record
    def _update(self, sub: dict) -> None:
        self.sub = sub
        self.old = previous_import(self.ws, self.paper["slug"], sub["id"])
        data = combine(self.old, self._of_this_page())
        self._details()
        if sub is store.current(self.paper) and self.paper["status"] in LIVE:
            self._fill(data, {})
            return
        decided, kept_version = sub["decision"], "version" in sub
        sub["decision"] = {}
        self.at = self._stand_in([sub], "awaiting", sub.get("round") or 1)
        self._fill(data, decided)
        if not sub["decision"]:
            sub["decision"] = decided
        if not kept_version:
            sub.pop("version", None)
        self.paper["log"] += self.at["log"]

    def _of_this_page(self) -> dict:
        """The import as news about this submission. The page of a commitment has no reviews: it adds the venue, the messages
        there and the decision to what ARR's page told."""
        new, old = self.imported, self.old
        if not new["reviewed_in"] or old is None:
            return new
        news = [m for m in new["thread"] if not any(_same_message(m, known) for known in old["thread"])]
        return {**old, "fetched": new["fetched"], "commitment": new["commitment"], "decision": new["decision"],
                "thread": sorted(old["thread"] + news, key=lambda m: m["date"] or ""), "complete": True}

    def _stand_in(self, submissions: list[dict], status: str, number: int) -> dict:
        """A paper with only these submissions, and without files: its PDF of today is not what was submitted back then."""
        blank = {"overleaf": "", "latex_dir": "", "main_tex": "", "pdf": ""}
        return {**copy.deepcopy(self.paper), "submissions": submissions, "status": status, "round": number, "log": [],
                "paper": blank, "project": {"dirs": [], "github": ""}}

    def _details(self) -> None:
        """Fill in what the user left out. What is there stays."""
        label = store.venue_label(self.sub)
        if self.imported["venue"] == "ARR" != self.sub["venue"] and label == self.sub["commitment"].get("venue"):
            for key in ("venue", "edition", "number", "submitted"):         # the page of the commitment came first
                self.sub[key] = self.imported[key] or self.sub[key]
            self.changes.append(f"{label} becomes {store.venue_label(self.sub)}, committed to {label}")
        filled = [] if self.imported["reviewed_in"] else [
            key for key in ("url", "number", "edition") if self.imported[key] and not self.sub[key]]
        for key in filled:
            self.sub[key] = self.imported[key]
        if filled:
            names = " and ".join({"url": "the page on OpenReview"}.get(key, f"the {key}") for key in filled)
            self.changes.append(f"{store.venue_label(self.sub)}: {names} filled in")

    # ---- a submission that is not
    def _add(self) -> None:
        paper, date = self.paper, self.imported["submitted"]
        later = next((s for s in paper["submissions"] if date and str(s.get("submitted") or "") > date), None)
        if later is not None:
            self._add_before(later)
            return
        if paper["status"] in ("accepted", "published"):
            where = store.venue_label(store.current(paper) or {})
            raise ActionError(f"{paper['name']} is accepted at {where}, and this submission is newer. Import it as a new paper, "
                              "or undo the outcome first.")
        if paper["status"] != "preparing":
            self._close(store.current(paper))
        self._submit(paper)
        self._fill(self.imported, {})
        version = self.sub.get("version") or {}
        if date and version.get("pdf_copy") and (match.days_apart(store.today(), date) or 0) > 2:
            version["note"] = (f"Copied on {store.nice(store.today())}, when the submission was imported. It may differ from "
                               f"what was submitted on {store.nice(date)}.")

    def _submit(self, paper: dict) -> None:
        data = self.imported
        turned_down = (data["decision"] or {}).get("result") not in (None, "accepted")
        with self._without_copy(paper, not self.write or turned_down):
            self.sub = store.submit(
                self.ws, paper, data["venue"], data["edition"], data["form"], data["number"], data["url"] or "",
                date=data["submitted"], form_fields=data["form_fields"] or None, form_primary=data["form_primary"])
        if data["reviewed_in"]:                 # only the page of the commitment came: ARR's page will add the reviews
            self.sub["url"] = forum_url(data["reviewed_in"])
        self.at, self.new_submission = paper, True
        number, when = f" (#{self.sub['number']})" if self.sub["number"] else "", store.nice(self.sub["submitted"])
        self.changes.append(f"New submission: {store.venue_label(self.sub)}{number}, submitted on {when}")

    @contextlib.contextmanager
    def _without_copy(self, paper: dict, hide: bool = True) -> Iterator[None]:
        """store.submit and store.decide keep a copy of the paper's PDF. Not in a plan, and not for a submission that was
        turned down before it was imported: the file of today belongs to a later version."""
        links = paper["paper"]
        if hide:
            paper["paper"] = {**links, "latex_dir": "", "pdf": ""}
        try:
            yield
        finally:
            paper["paper"] = links

    def _close(self, sub: dict) -> None:
        """A paper is at one venue at a time, so a newer submission means that the one before has ended. The real outcome
        replaces this one when it is imported."""
        with self._without_copy(self.paper, not self.write):
            store.decide(self.ws, self.paper, "resubmit", date=self.imported["submitted"], note=SUPERSEDED, assumed=True)
        self._say_closed(sub, "this submission is newer")

    def _say_closed(self, sub: dict, why: str) -> None:
        label = config.RESULTS["resubmit"]["label"]
        self.changes.append(f"{store.venue_label(sub)} is closed as “{label}” (assumed), because {why}")

    def _add_before(self, later: dict) -> None:
        """An earlier submission joins the history. It goes through its steps on a stand-in first."""
        subs = self.paper["submissions"]
        index = next(i for i, s in enumerate(subs) if s is later)
        number = int(later.get("round") or index + 1)
        past = self._stand_in([], "preparing", number)
        self._submit(past)
        self._fill(self.imported, {})
        if not self.sub["decision"].get("result"):
            store.decide(self.ws, past, "resubmit", date=later.get("submitted"), note=SUPERSEDED, assumed=True)
            self._say_closed(self.sub, f"{store.venue_label(later)} is newer")
        self.sub.pop("version", None)
        for sub in subs[index:]:
            sub["round"] = int(sub.get("round") or 1) + 1
        self.paper["round"] += 1
        subs.insert(index, self.sub)
        self.paper["log"] += past["log"]

    # ---- the steps of a submission
    def _fill(self, data: dict, decided: dict) -> None:
        """`decided` is the outcome that the record has."""
        self._form(data)
        self._reviews(data)
        self._response(data)
        self._meta(data)
        self._commitment(data)
        self._decision(data["decision"] or {}, decided)
        self._files(data)

    def _main(self) -> dict:
        form = store.form_of(self.sub)
        return next(f for f in form["fields"] if f["key"] == form["primary"])

    def _form(self, data: dict) -> None:
        """Give the submission a review form that every imported score fits. Scores that the user typed into the general form
        become scores of the venue's own."""
        sub = self.sub
        if not sub.get("form_fields"):
            old, new = self._main()["key"], data["form_primary"] or config.FORMS[data["form"]]["primary"]
            if sub["form"] != data["form"]:
                sub["form"] = data["form"]
                self.changes.append(f"Review form: {config.FORMS[data['form']]['label']}")
            for review in sub["reviews"] if old != new else ():
                if old in review["scores"] and new not in review["scores"]:
                    review["scores"][new] = review["scores"].pop(old)
        scores = [r["scores"] for r in [*data["reviews"], *sub["reviews"]]]
        own, primary = sub.get("form_fields") or data["form_fields"], sub.get("form_primary") or data["form_primary"]
        fields, primary = form_for(sub["form"], sub["edition"], scores, primary, own)
        if fields:
            sub["form_fields"], sub["form_primary"] = fields, primary

    def _reviews(self, data: dict) -> None:
        fields, main = {f["key"]: f for f in store.form_of(self.sub)["fields"]}, self._main()["key"]
        arrived = max((r["date"] for r in data["reviews"] if r["date"]), default=None)
        seen, linked = [], 0
        for review, known in match.pair_reviews(data["reviews"], self.sub["reviews"]):
            scores = {k: v for k, v in review["scores"].items() if k in fields}
            renamed = False
            if known is None:
                known = store.add_review(self.at, self._free_name(review["reviewer"]), scores, date=arrived)
                given = ", ".join(f"{fields[k]['label']} {scores[k]:g}" for k in (main, "confidence") if k in scores)
                self.changes.append(f"New review by {known['reviewer']}" + (f": {given}" if given else ""))
            else:
                linked += bool(review["id"] and not known.get("id"))
                renamed = self._rename(known, review["reviewer"])
                self._scores(known, review, scores, fields)
            if review["id"]:
                known["id"] = review["id"]
            self._text(known, render.review(review, self.sub, fields, known), renamed)
            seen.append(known)
        if linked:
            self.changes.append(f"{linked} {'review' if linked == 1 else 'reviews'} linked to OpenReview")
        if data["reviews"] and not self.sub.get("reviews_received"):
            self.sub["reviews_received"] = arrived or store.today()
        left = [r["reviewer"] for r in self.sub["reviews"] if not any(r is known for known in seen)]
        if seen and left:
            self.warnings.append(f"Not on OpenReview and left as it is: {', '.join(left)}")

    def _free_name(self, name: str) -> str:
        taken, free, number = {r["reviewer"] for r in self.sub["reviews"]}, name, 2
        while free in taken:
            free, number = f"{name} ({number})", number + 1
        return free

    def _rename(self, known: dict, name: str) -> bool:
        """Call a review that the user typed in by the reviewer's name on OpenReview, once: later the name is the user's."""
        was = known["reviewer"]
        if was == name or known.get("id") or any(r["reviewer"] == name for r in self.sub["reviews"]):
            return False
        known["reviewer"] = name
        self.changes.append(f"{was} is reviewer {name} on OpenReview and gets that name")
        store.add_log(self.at, f"{was} is reviewer {name} on OpenReview")
        return True

    def _scores(self, known: dict, review: dict, scores: dict, fields: dict) -> None:
        before = match.same_review(review, (self.old or {}).get("reviews") or []) or {}
        page = match.same_review(review, self.imported["reviews"]) or {}
        last, said = before.get("scores") or {}, before.get("found") or {}
        for key in page.get("found") or {}:                 # typed into the preview just now, so it counts in any case
            if key in fields and scores.get(key) != known["scores"].get(key):
                self.changes.append(f"{known['reviewer']}: {fields[key]['label']} as you typed it")
                _put(known["scores"], key, scores.get(key))
        self._passed_over(known, review, page, fields)
        changed, added = [], []
        for key, value in scores.items():
            have, label = known["scores"].get(key), fields[key]["label"]
            theirs = (review.get("found") or {}).get(key, value)        # `value` can be what the user typed at an earlier import
            if have in (value, theirs):
                continue
            if value in (last.get(key), said.get(key)):     # no news from OpenReview, so the difference is the user's
                ours = f"stays at {have:g}" if have is not None else "stays empty"
                says = f"OpenReview says {theirs:g}" if theirs is not None else "OpenReview has none"
                self.warnings.append(f"{known['reviewer']}: {label} {ours}, as you left it. {says}")
                continue
            known["scores"][key] = value
            if have is None:
                added.append(f"{label} {value:g}")
            else:
                changed.append(f"{label} from {have:g} to {value:g}")
        if changed:
            text = f"{known['reviewer']} changed {', '.join(changed)}"
            self.changes.append(text)
            store.add_log(self.at, text, review["modified"])
        if added:
            self.changes.append(f"{known['reviewer']}: {', '.join(added)} filled in")

    def _passed_over(self, known: dict, review: dict, page: dict, fields: dict) -> None:
        """Say so when `combine` kept the last import although this page has another score and may be the newer one: the clocks
        of a print and of OpenReview's data can be a day apart."""
        if abs(match.days_apart(page.get("modified"), review.get("modified")) or 0) > 1:
            return
        for key, value in (page.get("scores") or {}).items():
            if key in fields and value not in (review["scores"].get(key), (review.get("found") or {}).get(key)):
                have = known["scores"].get(key)
                self.warnings.append(f"{known['reviewer']}: this page says {fields[key]['label']} {value:g}, and the record "
                                     f"{f'says {have:g}' if have is not None else 'has none'}. It was left as it is, because the "
                                     "page may be older. If it is newer, correct the score")

    def _response(self, data: dict) -> None:
        """What the authors wrote after the reviews came is the rebuttal; the first message says when it was sent."""
        dates = [m["date"] for m in data["thread"] if m["kind"] == "rebuttal"]
        if dates and not self.sub["rebuttal"].get("sent") and self.at["status"] in ("reviews", "rebuttal", "awaiting"):
            store.rebuttal_sent(self.at, min(filter(None, dates), default=None))
            self.changes.append(f"Author response sent on {store.nice(self.sub['rebuttal']['sent'])}")

    def _past_reviews(self) -> None:
        """A meta-review or commitment without a review that we can see: the reviews were in, so the paper is past them."""
        if self.at["status"] == "submitted":
            self.at["status"] = "reviews"

    def _meta(self, data: dict) -> None:
        meta, known, scale = data["meta"], self.sub["meta"], self._main()
        if not meta:
            return
        score = meta["score"]
        if score is not None and not scale["min"] <= score <= scale["max"]:
            score = None
        before, have = (self.old or {}).get("meta") or {}, known.get("score")
        theirs = (meta.get("found") or {}).get("score", score)          # `score` can be what the user typed at an earlier import
        typed = "score" in ((self.imported["meta"] or {}).get("found") or {})       # into the preview, just now
        news = score != have if typed else score not in (
            None, have, before.get("score"), (before.get("found") or {}).get("score"))
        if known and not news and theirs is not None and have not in (score, theirs):
            ours = f"stays at {have:g}" if have is not None else "stays empty"
            self.warnings.append(f"The score of the meta-review {ours}, as you left it. OpenReview says {theirs:g}")
        if not known or news:
            self._past_reviews()
            note = known.get("note") or ("" if score is not None else meta["recommendation"][:300])
            store.record_meta(self.at, score, known.get("date") or meta["date"], note)
            what = f"{score:g}" if score is not None else note
            self.changes.append("Meta-review" + (f": {what}" if what else ""))
        if meta["id"]:
            self.sub["meta"]["id"] = meta["id"]

    def _commitment(self, data: dict) -> None:
        made = data["commitment"]
        if not made:
            return
        if not self.sub["commitment"].get("venue"):
            self._past_reviews()
            store.commit(self.at, made["venue"], made["date"])
            self.changes.append(f"Committed to {made['venue']}")
        if made["forum"] and not self.sub["commitment"].get("url"):
            self.sub["commitment"]["url"] = forum_url(made["forum"])

    def _decision(self, found: dict, decided: dict) -> None:
        result = found.get("result")
        if result not in config.RESULTS:
            return
        if decided.get("result") and not decided.get("assumed"):
            self._compare(found, decided)
            return
        note = found["comment"] if len(found["comment"]) <= 300 else ""             # a long one is in discussion.md
        with self._without_copy(self.at, not self.write):
            store.decide(self.ws, self.at, result, date=found["date"], track=found["track"], note=note)
        label = config.RESULTS[result]["label"] + (f" ({found['track']})" if found["track"] else "")
        self.changes.append(f"Outcome: {label}, {store.nice(self.sub['decision']['date'])}")

    def _compare(self, found: dict, decided: dict) -> None:
        """The user recorded an outcome. OpenReview may add the track, but not overrule it."""
        if decided["result"] != found["result"]:
            theirs, ours = (config.RESULTS[found["result"]]["label"], store.result_info(decided["result"])["label"])
            self.warnings.append(f"OpenReview says “{theirs}”, but the outcome recorded here is “{ours}”. It was left as it is.")
        elif found["track"] and not decided.get("track"):
            decided["track"] = store.clean_text(found["track"])
            self.changes.append(f"Track: {decided['track']}")

    # ---- files
    def _folder(self) -> Path:
        return store.review_dir(self.ws, self.paper["slug"], self.sub["id"])

    def _read(self, rel: str | None) -> str | None:
        try:
            path = store.open_data_file(self.ws, rel or "", (".md", ".txt", ".markdown"))
            return path.read_text(encoding="utf-8", errors="replace")
        except (ActionError, OSError):
            return None

    def _text(self, known: dict, text: str, renamed: bool) -> None:
        """Keep the text of a review. The file of a renamed one stays where it is, so nothing is lost there."""
        now, rel = self._read(known.get("file")), known.get("file") or ""
        if now is not None and now.strip() == text.strip():
            return
        if now is not None:
            self.changes.append(f"{known['reviewer']}: new review text")
            if not renamed:
                self._keep_edited(rel, now)
        if self.write:
            known["file"] = store.write_review(self.ws, self.paper, self.sub, known["reviewer"], text)
            self.wrote = True

    def _keep_edited(self, rel: str, text: str) -> None:
        """Before a file is replaced: if it is not what the last import wrote, somebody worked on it. Keep that beside it."""
        name = Path(rel).name
        if ((self.old or {}).get("written") or {}).get(name) == _checksum(text):
            return
        path, number = self._folder() / f"{Path(rel).stem}-edited.md", 2
        while path.exists() and path.read_text(encoding="utf-8", errors="replace") != text:
            path, number = path.with_name(f"{Path(rel).stem}-edited-{number}.md"), number + 1
        self.warnings.append(f"{name} was changed by hand. That version is kept as {path.name}")
        if self.write and not path.exists():
            store.write_data_file(self.ws, path, text)

    def _files(self, data: dict) -> None:
        """meta-review.md and discussion.md, which the paper's page links to, and import.json."""
        for name, text, news in (("meta-review.md", render.meta(data), "New text of the meta-review"),
                                 ("discussion.md", render.discussion(data), "New messages in the discussion")):
            rel = store.rel_file(self.ws, self._folder() / name)
            now = self._read(rel)
            if not text or (now is not None and now.strip() == text.strip()):
                continue
            if now is not None or name == "discussion.md":
                self.changes.append(news)
            if now is not None:
                self._keep_edited(rel, now)
            if self.write:
                store.write_data_file(self.ws, self._folder() / name, text + "\n")
                self.wrote = True
        if self.write:
            self._remember(data)

    def _remember(self, data: dict) -> None:
        files = sorted(self._folder().glob("*.md"))
        written = {path.name: _checksum(path.read_text(encoding="utf-8", errors="replace")) for path in files
                   if "-edited" not in path.name}
        keep = {**{key: value for key, value in data.items() if key != "warnings"}, "written": written}
        if self.old is None or {**self.old, "fetched": ""} != {**keep, "fetched": "", "warnings": []}:
            text = json.dumps(keep, ensure_ascii=False, indent=1) + "\n"
            store.write_data_file(self.ws, self._folder() / "import.json", text.encode("utf-8", "replace"))
            self.wrote = True


def _checksum(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]
