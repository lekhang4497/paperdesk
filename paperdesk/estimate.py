"""Reading review scores: summary statistics, a chance-of-acceptance estimate and venue suggestions.

The ACL conferences do not publish which scores were accepted, so an estimate is a model's guess and its words say so:
`verdict` can stand alone on a page and never reads like a decision. Every estimate also carries its `level`:
  * "fitted"  a model fitted to ARR's published score histograms and the venues' acceptance counts
              (built by scripts/calibrate.py into data/calibration.yaml; its assumptions are stated there)
  * "rule"    a rule of thumb from the meaning of the score scale, used when no fitted model exists
  * "base"    just the venue's historical acceptance rate; the scores are not used
"""
from __future__ import annotations

import copy
import datetime as dt
import math
import re
import statistics
from typing import Any

from . import venues
from .store import form_of, primary_scores
from .workspace import Workspace

# Rule of thumb for ARR-reviewed papers. On the ARR overall scale 4 means "conference" and 3 means "Findings",
# so the chance of the main conference is taken to cross 50% a little below 4, and of Findings-or-better a little
# below 3. The packaged calibration.yaml, or one in the data folder, replaces it.
DEFAULT_CALIBRATION = {
    "arr": {
        "main": {"mid": 3.6, "width": 0.28},
        "any": {"mid": 2.9, "width": 0.28},
        "basis": "Rule of thumb from the ARR scale (4 = conference, 3 = Findings). Not fitted to outcome data.",
    }
}


def _number(value: Any, above: float = -math.inf) -> bool:
    """True for a number that can be calculated with: not nan or inf, and not so large that it overflows."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) <= 1e6 and value > above


def _usable(name: str, value: Any) -> tuple[Any, str]:
    """(what can be used of one entry of `arr`, what is wrong with it). (None, reason) when nothing can be used."""
    if name in ("main", "any"):
        if not isinstance(value, dict):
            return None, "should be a group with mid and width"
        good = {k: v for k, v in value.items() if (k == "mid" and _number(v)) or (k == "width" and _number(v, 0))}
        return good, "" if len(good) == len(value) else "may only hold the numbers mid and width, and width must be above 0"
    if name == "editions":
        fine = isinstance(value, list) and all(
            isinstance(e, dict) and e.get("venue") and _number(e.get("sigma"), 0) and all(map(_number, (
                e.get("mu"), e.get("t_main"), e.get("t_any")))) for e in value)
        return (value, "") if fine else (None, "every entry needs venue and the numbers mu, sigma (above 0), t_main and t_any")
    if name == "latest_cycle":
        counts = value.get("counts") if isinstance(value, dict) else None
        fine = isinstance(counts, dict) and all(re.fullmatch(r"\d(\.\d+)?", str(k)) and _number(v, -1)
                                                for k, v in counts.items()) and sum(counts.values()) > 0 and value.get("cycle")
        return (value, "") if fine else (None, "needs cycle and counts, a group of score: number of papers")
    if name == "basis" and not isinstance(value, str):
        return None, "should be text"
    return value, ""


def check_calibration(data: dict) -> list[str]:
    """What cannot be used in a calibration.yaml, in words for the user."""
    arr = data.get("arr") or {}
    if not isinstance(arr, dict):
        return ["arr should be a group, such as {main: {mid: 3.6, width: 0.3}}"]
    problems = ((name, _usable(name, value)[1]) for name, value in arr.items())
    return [f"arr: {name}: {problem}" for name, problem in problems if problem]


def calibration(ws: Workspace) -> dict:
    """The rule of thumb, replaced by the packaged calibration.yaml, replaced by the user's own in the data folder.

    A file may set only a part, such as {arr: {main: {mid: 3.4}}}. A value that cannot be used is passed over
    (`store.broken` reports it). `main` or `any` without `editions` asks for the rule of thumb, also when Paperdesk ships a
    fitted model.
    """
    arr = copy.deepcopy(DEFAULT_CALIBRATION["arr"])
    for path in (venues.PACKAGED / "calibration.yaml", ws.root / "calibration.yaml"):
        given = ws.optional_yaml(path)[0].get("arr")
        usable = {k: _usable(k, v)[0] for k, v in given.items()} if isinstance(given, dict) else {}
        if usable.get("editions"):
            arr["basis"] = ""
        elif usable.get("editions") == [] or ("editions" not in usable and (usable.get("main") or usable.get("any"))):
            arr.update(editions=[], basis=DEFAULT_CALIBRATION["arr"]["basis"])
        for name, value in usable.items():
            if value is not None:
                arr[name] = {**arr[name], **value} if name in ("main", "any") else value
    return {"arr": arr}


def stats(values: list[float]) -> dict | None:
    if not values:
        return None
    return {
        "n": len(values),
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "min": min(values),
        "max": max(values),
        "spread": max(values) - min(values),
        "sd": statistics.pstdev(values) if len(values) > 1 else 0.0,
    }


def field_stats(sub: dict) -> list[dict]:
    """One entry per score field of the review form, with the reviewers' values and their statistics."""
    out = []
    for field in form_of(sub)["fields"]:
        points = [(r["reviewer"], float(r["scores"][field["key"]])) for r in sub.get("reviews", [])
                  if r.get("scores", {}).get(field["key"]) is not None]
        if points:
            out.append({**field, "points": points, "stats": stats([v for _, v in points])})
    return out


def _logistic(x: float) -> float:
    return 1 / (1 + math.exp(-max(-500.0, min(500.0, x))))      # beyond that it is 0 or 1, and exp overflows


def _phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def _place(gap_main: float, gap_any: float | None) -> str:
    """Where a score lies, from its distance to the two cut-offs. `gap_any` is None for a venue without Findings."""
    near = 0.15
    if gap_main >= near:
        return "above the usual cut-off for the main conference"
    if gap_main >= 0:
        return "just above the usual cut-off for the main conference"
    if gap_any is None:
        return f"{'just ' if gap_main > -near else ''}below the usual cut-off for the main conference"
    if gap_main > -near:
        return "just below the usual cut-off for the main conference and above the one for Findings"
    if gap_any >= near:
        return "above the usual cut-off for Findings and below the one for the main conference"
    if gap_any >= 0:
        return "just above the usual cut-off for Findings"
    return f"{'just ' if gap_any > -near else ''}below the usual cut-off for Findings"


def _rows(p_main: float, p_any: float, findings: bool) -> list[dict]:
    if not findings:
        return [{"label": "Main conference", "p": p_main}, {"label": "Not accepted", "p": 1 - p_main}]
    return [{"label": "Main conference", "p": p_main}, {"label": "Findings", "p": p_any - p_main},
            {"label": "Not accepted", "p": 1 - p_any}]


def _arr_fitted(calib: dict, used: float, is_meta: bool, mean: float, findings: bool) -> dict:
    """The fitted ARR model (see calibrate.py), evaluated on every fitted venue edition.

    The headline numbers are the medians over the editions; the range over them is reported next to it.
    With a meta-review score the paper's place is known up to the half point the score stands for. When that lies clear of the
    cut-offs there are no `rows`: the model would say "100%", and all it knows is on which side the score is.
    `findings` is False for a venue that only has a main conference.
    """
    editions = calib["editions"]
    # The fitted spread is a lower bound on how much decisions vary (it sees only what the two histograms show),
    # and it differs between cycles. The widest one found is used for every edition.
    sigma = max(e["sigma"] for e in editions)
    mains, anys = [], []
    for e in editions:
        if is_meta:
            p_main = _clamp((used + 0.25 - e["t_main"]) / 0.5)
            p_any = _clamp((used + 0.25 - e["t_any"]) / 0.5)
        else:
            p_main = 1 - _phi((e["t_main"] - used - e["mu"]) / sigma)
            p_any = 1 - _phi((e["t_any"] - used - e["mu"]) / sigma)
        mains.append(p_main)
        anys.append(max(p_main, p_any) if findings else p_main)
    p_main, p_any = statistics.median(mains), statistics.median(anys)
    # The cut-offs in the units of the score used: meta-review scores as they are, mean scores shifted by the bias.
    cut_main = statistics.median(e["t_main"] - (0 if is_meta else e["mu"]) for e in editions)
    cut_any = statistics.median(e["t_any"] - (0 if is_meta else e["mu"]) for e in editions) if findings else None
    clear = is_meta and (p_main > 0.95 or p_any < 0.05)
    latest = calib.get("latest_cycle") or {}
    place = None
    if latest.get("counts"):
        counts = {float(k): v for k, v in latest["counts"].items()}
        total = sum(counts.values())
        own = round(mean * 2) / 2
        place = {"cycle": latest["cycle"], "higher": sum(v for k, v in counts.items() if k > own) / total,
                 "same": counts.get(own, 0) / total, "bin": own}
    return {
        "kind": "arr", "level": "fitted",
        "verdict": f"The model puts these scores {_place(used - cut_main, None if cut_any is None else used - cut_any)}",
        "rows": [] if clear else _rows(p_main, p_any, findings), "findings": findings,
        "p_accept": p_any, "used": used,
        "used_label": "meta-review score" if is_meta else "mean overall score",
        "basis": calib["basis"],
        "cuts": {"main": cut_main, "any": cut_any},
        "range": {"main": (min(mains), max(mains)), "any": (min(anys), max(anys))},
        "editions": [e["venue"] for e in editions], "place": place,
    }


def chance(p: float) -> str:
    """'63%', and '<5%' or '>95%' at the ends: the model is too sure of itself there, see docs/estimates.md."""
    return "<5%" if p < 0.05 else ">95%" if p > 0.95 else f"{p:.0%}"


def chances(span: tuple[float, float]) -> str:
    """The lowest and the highest of several chances: '20% to 35%', or one number when they are the same."""
    low, high = map(chance, span)
    return low if low == high else f"{low} to {high}"


def estimate(ws: Workspace, sub: dict) -> dict | None:
    """Chance of acceptance for a submission that has reviews. None when there is nothing to go on."""
    summary = stats(primary_scores(sub))
    # The venue that will decide: the one committed to, else the intended target, else where it was submitted.
    where = (sub.get("commitment") or {}).get("venue") or sub.get("target") or sub.get("venue") or ""
    known = venues.catalog(ws)["venues"]
    venue = known.get(venues.venue_key(where, known))
    rate = venues.latest_rate(venue) if venue else None

    if sub.get("form") == "arr" and summary:
        calib = calibration(ws)["arr"]
        meta = (sub.get("meta") or {}).get("score")
        used = float(meta) if meta is not None else summary["mean"]
        findings = venues.has_findings(ws, where)
        if calib.get("editions"):
            return {**_arr_fitted(calib, used, meta is not None, summary["mean"], findings), "rate": rate}
        p_main = _logistic((used - calib["main"]["mid"]) / calib["main"]["width"])
        p_any = max(p_main, _logistic((used - calib["any"]["mid"]) / calib["any"]["width"]))
        if p_main >= 0.6:
            verdict = "the main conference looks likely"
        elif not findings:
            verdict = "borderline for the main conference" if p_main >= 0.3 else "acceptance is unlikely with these scores"
        elif p_any >= 0.6 and p_main >= 0.25:
            verdict = "Findings looks likely; the main conference is possible"
        elif p_any >= 0.6:
            verdict = "Findings looks likely; the main conference is unlikely"
        elif p_any >= 0.3:
            verdict = "borderline for Findings"
        else:
            verdict = "acceptance is unlikely with these scores"
        return {
            "kind": "arr",
            "level": "rule",
            "verdict": f"Rule of thumb: {verdict}",
            "rows": _rows(p_main, p_any, findings),
            "findings": findings,
            "p_accept": p_any if findings else p_main,
            "used": used,
            "used_label": "meta-review score" if meta is not None else "mean overall score",
            "basis": calib["basis"],
            "rate": rate,
        }
    if rate:
        return {
            "kind": "base",
            "level": "base",
            "verdict": f"{venue['key']} accepted {rate['rate']:.1%} of submissions in {rate['year']}",
            "rows": [],
            "p_accept": rate["rate"],
            "used": summary["mean"] if summary else None,
            "used_label": "mean score",
            "basis": "This is the venue's past acceptance rate. There is no model for its scores, so they are not used.",
            "rate": rate,
        }
    return None


def insights(sub: dict) -> list[str]:
    """Plain-language notes on how the scores are distributed."""
    form = form_of(sub)
    fields = {f["key"]: f for f in field_stats(sub)}
    primary = fields.get(form["primary"])
    if not primary:
        return []
    notes = []
    summary = primary["stats"]
    step = next(f["step"] for f in form["fields"] if f["key"] == form["primary"])
    if summary["n"] > 1:
        if summary["spread"] >= 2 * step and summary["spread"] >= 1:
            notes.append(f"Reviewers disagree: {primary['label'].lower()} scores run from {summary['min']:g} to "
                         f"{summary['max']:g}.")
        elif summary["spread"] == 0:
            notes.append(f"All {summary['n']} reviewers gave the same {primary['label'].lower()} score "
                         f"({summary['min']:g}).")
        else:
            notes.append(f"Reviewers are close: {primary['label'].lower()} scores are within {summary['spread']:g} "
                         "of each other.")
        low_value = summary["min"]
        lowest = [name for name, value in primary["points"] if value == low_value]
        if low_value < summary["max"]:
            if len(lowest) == 1:
                conf = next((r["scores"].get("confidence") for r in sub["reviews"] if r["reviewer"] == lowest[0]), None)
                notes.append(f"Lowest score: {low_value:g} from {lowest[0]}"
                             + (f" (confidence {conf:g})." if conf is not None else "."))
            else:
                names = ", ".join(lowest[:-1]) + " and " + lowest[-1]
                notes.append(f"Lowest score: {low_value:g}, from {names}.")
    sound, excite = fields.get("soundness"), fields.get("excitement")
    if sound and excite:
        gap = sound["stats"]["mean"] - excite["stats"]["mean"]
        if gap >= 0.4:
            notes.append(f"Soundness ({sound['stats']['mean']:.2f}) is ahead of excitement ({excite['stats']['mean']:.2f}): "
                         "the doubts are about impact and novelty more than correctness.")
        elif gap <= -0.4:
            notes.append(f"Excitement ({excite['stats']['mean']:.2f}) is ahead of soundness ({sound['stats']['mean']:.2f}): "
                         "the idea lands, and the doubts are about evidence.")
    return notes


# ---------------------------------------------------------------- where to send a paper
def suggest(ws: Workspace, paper: dict, settings: dict, now: dt.datetime | None = None, horizon_days: int = 330) -> dict:
    """Venue options for a paper: where its ARR reviews can be committed, and upcoming deadlines that fit it. While it is under
    review these are the deadlines after the decision, when its date is known; `after` is that date."""
    now = now or dt.datetime.now(venues.UTC)
    data = venues.catalog(ws)
    watch = settings.get("watch") or {}
    areas = set(paper.get("areas") or [])
    subs = paper.get("submissions") or []
    last = subs[-1] if subs else None
    open_arr = bool(last and last.get("form") == "arr" and last.get("reviews") and not (last.get("decision") or {}).get("result"))

    commits = []
    if open_arr:
        guess = estimate(ws, last) if settings.get("show_estimates") is not False else None
        for event in venues.localise(venues.arr_events(data["arr"]) + [
                e for key in watch if watch[key].get("arr") and key in data["venues"]
                for e in venues.venue_events(data["venues"][key])], settings, now):
            if event["kind"] != "commitment" or event["past"]:
                continue
            key = venues.venue_key(event["venue"], data["venues"])
            if any(c["venue"] == event["venue"] for c in commits):
                continue
            venue = data["venues"].get(key)
            commits.append({"venue": event["venue"], "key": key, "event": event, "days": event["days"],
                            "rate": venues.latest_rate(venue) if venue else None,
                            "tier": venues.tier(venue) if venue else 3, "estimate": guess})
        commits.sort(key=lambda c: (c["tier"], c["event"]["when"]))

    options, after = [], venues.decision_date(ws, paper)
    after = after if after and after > now else None
    for key, info in watch.items():
        venue = data["venues"].get(key)
        if not venue:
            continue
        event = venues.next_deadline(venue, after or now)
        if not event:
            continue
        venues.localise([event], settings, now)
        if event["days"] > horizon_days:
            continue
        shared = sorted(areas & set(info.get("areas") or []))
        options.append({
            "venue": event["venue"], "key": key, "event": event, "days": event["days"],
            "rate": venues.latest_rate(venue), "tier": venues.tier(venue), "arr": bool(info.get("arr")),
            "fit": shared, "fits": bool(shared) or not areas, "tight": event["days"] < 14,
            "place": event.get("place", ""), "dates": event.get("dates", ""),
        })
    # Venues that match the paper's areas first, then the better tier, then the nearer deadline.
    options.sort(key=lambda o: (not o["fits"], o["tier"], o["event"]["when"]))
    return {"commits": commits, "options": options, "open_arr": open_arr, "has_areas": bool(areas), "after": after}
