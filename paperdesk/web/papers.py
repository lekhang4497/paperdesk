"""Papers, one paper with every step of its life cycle, its files, and the Deadlines page.

Endpoints (all blueprint-qualified, e.g. url_for("papers.page", slug="lantern")):
    index /                                         create  POST /papers
    page  /papers/<slug>                            details, submit, submission_edit, review_save, review_remove,
    deadlines /deadlines                            reviews_import, reviews_adopt, rebuttal, meta, commit, decision, outcome,
                                                    published, reopen, deadline, log, delete      POST /papers/<slug>/...
    pdf            /papers/<slug>/pdf                                  the paper's own PDF
    review         /papers/<slug>/reviews/<sub_id>?by=<reviewer>       the text of one review
    review_extra   /papers/<slug>/reviews/<sub_id>/meta-review         also /discussion; written by an import
    version_pdf    /papers/<slug>/versions/<sub_id>.pdf                also /<n>.pdf for version["extra"][n]
    version_source /papers/<slug>/versions/<sub_id>.zip                version["source_copy"], a path in versions/
    version_upload POST /papers/<slug>/versions/<sub_id>               the PDF that was submitted, field "pdf"
    overleaf_check POST /papers/<slug>/overleaf/check                  when the project was last edited, and what changed since
    overleaf_freeze POST /papers/<slug>/overleaf/freeze                keep the source with the submission in the field "sub"

A reviewer is a query parameter, not part of the path, because names like 'R/1' and '..' do not survive in a path. The
submission is part of the address, because the same reviewer name can appear in two rounds.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any

from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, send_file, url_for

from .. import config, estimate, overleaf, store, venues
from ..errors import ActionError
from ..importers import openreview
from . import imports
from .common import back, cfg, demo, edit_paper, get_paper, papers, settings, sync, sync_state, ws

bp = Blueprint("papers", __name__)
REVIEW_EXTRAS = {"meta-review": "Meta-review", "discussion": "Discussion"}
TEXT_FIELDS = ("name", "title", "notes", "github", "overleaf", "latex_dir", "main_tex", "pdf")


# ---------------------------------------------------------------- what the pages show
def relevant_events(shown: list[dict], events: list[dict]) -> list[dict]:
    """Deadlines that concern the papers themselves: their own, their ARR cycle's, and open commitments."""
    cycles, wants_commit, places = set(), False, set()
    for paper in shown:
        sub = store.current(paper)
        if not sub:
            continue
        # where the paper is being decided: decision and camera-ready dates of that edition concern it
        places.update(n for n in (store.venue_label(sub), sub.get("target"), sub["commitment"].get("venue")) if n)
        if sub.get("form") == "arr" and paper["status"] not in ("accepted", "published"):
            cycles.add((sub.get("edition") or "").lower())
            wants_commit = wants_commit or not sub["commitment"].get("venue")
    out = []
    for event in events:
        if event["paper"]:
            out.append(event)
        elif event["source"] == "extras" or event["kind"] in ("response", "notification") and event["source"] == "ccfddl":
            if event["venue"] in places:
                out.append(event)
        elif event["key"] == "ARR" and event.get("cycle", "").lower() in cycles and event["kind"] in ("response", "meta"):
            out.append(event)
        elif event["kind"] == "commitment" and wants_commit:
            out.append(event)
    return out


def _guess(paper: dict, sub: dict | None) -> dict | None:
    """The acceptance estimate while the outcome is open, unless the user switched estimates off."""
    wanted = settings()["show_estimates"] and paper["status"] not in ("accepted", "published", "preparing")
    return estimate.estimate(ws(), sub) if wanted and sub and sub["reviews"] else None


def _card(paper: dict) -> dict:
    """What the Papers page shows for one paper."""
    sub = store.current(paper) or store.last_submission(paper)
    scores = store.primary_scores(sub) if sub else []
    return {"paper": paper, "sub": sub, "scores": scores, "status": config.STATUSES[paper["status"]],
            "estimate": _guess(paper, sub) if scores else None, "decision": sub["decision"] if sub else {}}


def _venue_choices() -> dict:
    """Venues offered in the submit dialog, with the review form and the edition each one defaults to."""
    data = venues.catalog(ws())
    watch = settings()["watch"]
    now = dt.datetime.now(venues.UTC)
    cycles = [c["cycle"] for c in data["arr"]["cycles"]]
    for key in (k for k, info in watch.items() if info.get("arr") and k in data["venues"]):
        for event in venues.venue_events(data["venues"][key]):  # announced through a venue but not yet on the ARR page
            name = event["when"].astimezone(venues.AOE).strftime("%B %Y")
            if event["kind"] == "arr" and event["when"] > now and name not in cycles:
                cycles.append(name)
    choices = []
    for key, info in watch.items():
        if info.get("arr") or key not in data["venues"]:
            continue
        upcoming = venues.next_deadline(data["venues"][key], now)
        years = [e["year"] for e in data["venues"][key]["editions"] if e.get("year")]
        choices.append({"key": key, "label": key, "form": info["form"],
                        "edition": str(upcoming["year"] if upcoming else max(years) if years else "")})
    arr = {"key": "ARR", "label": "ARR (ACL Rolling Review)", "form": "arr", "edition": cycles[-1] if cycles else ""}
    choices = [arr, *choices] if venues.uses_arr(settings(), papers()) else [*choices, arr]
    return {"choices": choices, "cycles": cycles, "targets": [f["venue"] for f in data["arr"]["venues"]]}


def _ahead(cycle: dict | None, step: str) -> bool:
    """Whether a date of an ARR cycle is known and has not passed. Dates that are over are not announced any more."""
    day = venues.end_of_day((cycle or {}).get(step))
    return day is not None and day > dt.datetime.now(venues.UTC)


def _aoe_example() -> str:
    """What 23:59 AoE is on the user's clock, for the note under the deadlines."""
    moment = dt.datetime.now(venues.AOE).replace(hour=23, minute=59)
    event = venues.localise([{"when": moment}], settings())[0]
    later = (event["local"].date() - moment.date()).days
    return f"{event['local']:%H:%M}" + (" the next day" if later == 1 else " two days later" if later == 2 else " the same day")


# ---------------------------------------------------------------- Overleaf
def _has_overleaf(paper: dict) -> bool:
    """True when Paperdesk can read the paper's Overleaf project: it is one, and the user saved a token."""
    return not demo() and bool(overleaf.project_id(paper["paper"]["overleaf"])) and overleaf.status(cfg())["token"]


def _overleaf_checks() -> dict[str, dict]:
    """What the last checks found, by paper: {"edited", "author", "changes", "checked"}. Kept in memory only; it is old news
    after a restart."""
    return current_app.extensions["paperdesk"].setdefault("overleaf_checks", {})


# ---------------------------------------------------------------- pages
@bp.get("/")
def index() -> str:
    group = request.args.get("show", "all")
    counts = {key: sum(p["status"] in g["statuses"] for p in papers()) for key, g in config.STATUS_GROUPS.items()}
    chosen = config.STATUS_GROUPS.get(group)
    shown = [p for p in papers() if not chosen or p["status"] in chosen["statuses"]]
    events = venues.upcoming(ws(), settings(), papers(), days=45)
    return render_template("papers.html", cards=[_card(p) for p in shown], group=group if chosen else "all", counts=counts,
                           total=len(papers()), coming=relevant_events(papers(), events)[:5], groups=config.STATUS_GROUPS)


@bp.get("/papers/<slug>")
def page(slug: str) -> str:
    paper = get_paper(slug)
    sub = store.current(paper)
    fields = estimate.field_stats(sub) if sub else []
    events = venues.upcoming(ws(), settings(), [paper], days=200)
    pdf = paper["paper"]["pdf"]
    extras = {s["id"]: _review_extras(slug, s["id"]) for s in paper["submissions"]}
    return render_template(
        "paper.html", paper=paper, sub=sub, status=config.STATUSES[paper["status"]], fields=fields,
        form=store.form_of(sub) if sub else None, due=next((e for e in events if e["kind"] == "rebuttal"), None),
        guess=_guess(paper, sub), notes=estimate.insights(sub) if sub else [],
        plan=estimate.suggest(ws(), paper, settings()), coming=relevant_events([paper], events)[:6],
        past=[s for s in paper["submissions"] if s is not sub], choices=_venue_choices(),
        pdf_problem=store.pdf_problem(pdf) if pdf else None,
        cycle=venues.arr_cycle(ws(), sub.get("edition", "")) if sub else None, ahead=_ahead,
        venue_notes=venues.extras(ws())["notes"], review_extras=extras,
        overleaf_ready=_has_overleaf(paper), overleaf_check=_overleaf_checks().get(slug),
        clash=bool(sync_state()["conflicts"]) and any(c["slug"] == slug for c in sync().conflicts()),
        can_check=bool(sub and not demo() and openreview.forum_to_check(sub) and imports.openreview_connected()),
        can_reopen=store.can_reopen(paper), has_venues=bool(venues.catalog(ws())["venues"]), watching=bool(settings()["watch"]),
        was=json.dumps(_details_now(paper)))


def _review_extras(slug: str, sub_id: str) -> dict[str, str]:
    """The texts besides the reviews that an import wrote for a submission: {"meta-review": "Meta-review", ...}."""
    folder = store.review_dir(ws(), slug, sub_id)
    return {name: label for name, label in REVIEW_EXTRAS.items() if (folder / f"{name}.md").is_file()}


@bp.get("/deadlines")
def deadlines() -> str:
    watch = settings()["watch"]
    scope = request.args.get("show", "all")
    events = venues.upcoming(ws(), settings(), papers(), days=420)
    mine = relevant_events(papers(), events)
    if scope == "mine":
        events = mine
    elif scope in config.AREAS:
        arr_areas = {a for info in watch.values() if info.get("arr") for a in info["areas"]}
        events = [e for e in events if scope in (arr_areas if e["key"] == "ARR" else watch.get(e["key"], {}).get("areas", []))]
    else:
        scope = "all"
    months: dict[str, list] = {}
    for event in events:
        months.setdefault(f"{event['local']:%B %Y}", []).append(event)
    used = {a for info in watch.values() for a in info["areas"]}
    return render_template("deadlines.html", months=months, scope=scope, areas=[a for a in config.AREAS if a in used],
                           mine_count=len(mine), zone=settings()["timezone"], aoe_example=_aoe_example(), watching=bool(watch))


# ---------------------------------------------------------------- add, change, remove
@bp.post("/papers")
def create() -> Response:
    name = request.form.get("name", "").strip()
    wanted = request.form.get("slug", "").strip()
    try:
        if not name:
            raise ActionError("Give the paper a short name")
        slug = store.slugify(wanted) if wanted else None
        slug = store.create(ws(), slug, name, request.form.get("title", ""), request.form.getlist("areas"))["slug"]
    except ActionError as exc:
        flash(str(exc), "error")
        return redirect(url_for("papers.index"))
    return redirect(url_for("papers.page", slug=slug))


def _details_now(paper: dict) -> dict:
    """The values the "Edit details" dialog starts with."""
    project, links = paper["project"], paper["paper"]
    return {**{key: paper[key] for key in ("name", "title", "notes")}, "github": project["github"],
            **{key: links[key] for key in ("overleaf", "latex_dir", "main_tex", "pdf")},
            "areas": sorted(a for a in paper["areas"] if a in config.AREAS), "dirs": project["dirs"]}


def _touched(fields: dict[str, Any], was: str) -> dict[str, Any]:
    """Only the fields the user changed in the dialog. `was` holds its starting values: a title that a sync or another tab
    changed in the meantime is not put back to the old one."""
    try:
        before = json.loads(was or "{}")
    except ValueError:
        before = {}
    return {k: v for k, v in fields.items() if not isinstance(before, dict) or k not in before or before[k] != v}


@bp.post("/papers/<slug>/details")
def details(slug: str) -> Response:
    form = request.form
    fields: dict[str, Any] = {key: store.clean_text(form[key]) for key in TEXT_FIELDS if key in form}
    fields["areas"] = sorted(a for a in form.getlist("areas") if a in config.AREAS)
    if "dirs" in form:
        fields["dirs"] = [d.strip() for d in form["dirs"].splitlines() if d.strip()]
    changed = _touched(fields, form.get("was", ""))
    return edit_paper(slug, lambda p: store.update_details(p, changed), "Details saved", "Details saved")


@bp.post("/papers/<slug>/delete")
def delete(slug: str) -> Response:
    name = get_paper(slug)["name"]
    store.delete(ws(), slug)
    flash(f"Removed {name} from Paperdesk. Its own folders were not touched, and its record is kept in .local/trash.", "ok")
    return redirect(url_for("papers.index"))


# ---------------------------------------------------------------- the life cycle
@bp.post("/papers/<slug>/submit")
def submit(slug: str) -> Response:
    form = request.form
    venue = form.get("venue_other", "") if form.get("venue") == "__other" else form.get("venue", "")
    made = ""

    def action(paper: dict) -> None:
        nonlocal made
        sub = store.submit(ws(), paper, venue, form.get("edition", ""), form.get("form", "generic"), form.get("number", ""),
                           form.get("url", ""), form.get("date"), form.get("target", ""))
        pdf = paper["paper"]["pdf"]
        if pdf and not sub["version"].get("pdf_copy"):
            flash(f"No copy of the PDF was kept: {store.pdf_problem(pdf)}. Add the submitted PDF on this page.", "error")
        made = sub["id"]
    answer = edit_paper(slug, action, "Submission recorded")
    if form.get("keep_source") and made:
        paper = get_paper(slug)
        if store.find_submission(paper, made) and _has_overleaf(paper):
            _keep_source(slug, made, "The submission is recorded, but its Overleaf source was not kept: ")
    return answer


@bp.post("/papers/<slug>/submission")
def submission_edit(slug: str) -> Response:
    """Correct the submission in progress: a venue chosen by mistake, or a number that arrives later."""
    form = request.form
    return edit_paper(slug, lambda p: store.edit_submission(
        p, form.get("venue", ""), form.get("edition", ""), form.get("number", ""), form.get("url", ""), form.get("date"),
        form.get("target", ""), form.get("form")), "Submission saved")


@bp.post("/papers/<slug>/review")
def review_save(slug: str) -> Response:
    form = request.form
    scores = {key[6:]: value for key, value in form.items() if key.startswith("score_")}
    text = store.clean_text(form.get("text"))

    def action(paper: dict) -> None:
        review = store.add_review(paper, form.get("reviewer", ""), scores, date=form.get("date"))
        if text:
            review["file"] = store.write_review(ws(), paper, store.current(paper), review["reviewer"], text)
    return edit_paper(slug, action, "Review saved", "Review saved")


@bp.post("/papers/<slug>/review/remove")
def review_remove(slug: str) -> Response:
    reviewer = request.form.get("reviewer", "")
    return edit_paper(slug, lambda p: store.remove_review(p, reviewer), "Review removed", "Review removed")


@bp.post("/papers/<slug>/reviews/import")
def reviews_import(slug: str) -> Response:
    form = request.form
    return edit_paper(slug, lambda p: store.import_reviews(ws(), p, form.get("folder", ""), form.get("date")),
                      "Imported {result} reviews", "Reviews imported")


@bp.post("/papers/<slug>/reviews/adopt")
def reviews_adopt(slug: str) -> Response:
    return edit_paper(slug, lambda p: store.adopt_reviews(ws(), p), "Copied {result} review texts into the data folder",
                      "Review texts added")


@bp.post("/papers/<slug>/rebuttal")
def rebuttal(slug: str) -> Response:
    form = request.form
    if form.get("step") == "start":
        tz = "aoe" if form.get("aoe") else "local"
        return edit_paper(slug, lambda p: store.start_rebuttal(p, form.get("due"), form.get("folder", ""), tz),
                          "Rebuttal saved" if get_paper(slug)["status"] == "rebuttal" else "Rebuttal started")
    if form.get("step") == "sent":
        return edit_paper(slug, lambda p: store.rebuttal_sent(p, form.get("date")), "Rebuttal marked as sent")
    return edit_paper(slug, store.skip_rebuttal, "Moved to awaiting decision")


@bp.post("/papers/<slug>/meta")
def meta(slug: str) -> Response:
    form = request.form
    return edit_paper(slug, lambda p: store.record_meta(p, form.get("score"), form.get("date"), form.get("note", "")),
                      "Meta-review saved")


@bp.post("/papers/<slug>/commit")
def commit(slug: str) -> Response:
    form = request.form
    return edit_paper(slug, lambda p: store.commit(p, form.get("venue", ""), form.get("date")), "Commitment recorded")


@bp.post("/papers/<slug>/decision")
def decision(slug: str) -> Response:
    form = request.form
    return edit_paper(slug, lambda p: store.decide(ws(), p, form.get("result", ""), form.get("date"), form.get("track", ""),
                                                   form.get("note", "")), "Outcome recorded")


@bp.post("/papers/<slug>/outcome")
def outcome(slug: str) -> Response:
    """Correct the outcome of an earlier submission."""
    form = request.form
    return edit_paper(slug, lambda p: store.correct_outcome(p, form.get("sub", ""), form.get("result", ""), form.get("date"),
                                                            form.get("track", ""), form.get("note", "")), "Outcome corrected")


@bp.post("/papers/<slug>/published")
def published(slug: str) -> Response:
    return edit_paper(slug, lambda p: store.mark_published(p, request.form.get("date")), "Marked as published")


@bp.post("/papers/<slug>/reopen")
def reopen(slug: str) -> Response:
    was = get_paper(slug)["status"]
    return edit_paper(slug, store.reopen, "Back to accepted" if was == "published" else "Outcome removed")


@bp.post("/papers/<slug>/deadline")
def deadline(slug: str) -> Response:
    form = request.form
    if form.get("op") in ("toggle", "remove"):
        index, label = form.get("index", -1, type=int), form.get("label")
        if form["op"] == "toggle":
            return edit_paper(slug, lambda p: store.toggle_deadline(p, index, label), None, "Deadline updated")
        return edit_paper(slug, lambda p: store.remove_deadline(p, index, label), "Deadline removed", "Deadline removed")
    tz = "aoe" if form.get("aoe") else "local"
    return edit_paper(slug, lambda p: store.add_deadline(p, form.get("label", ""), form.get("date", ""), tz),
                      "Deadline added", "Deadline added")


@bp.post("/papers/<slug>/log")
def log(slug: str) -> Response:
    text = store.clean_text(request.form.get("text"))
    if not text:
        return back("papers.page", slug=slug)
    return edit_paper(slug, lambda p: store.add_log(p, text, store.clean_date(request.form.get("date"), store.today())),
                      "Note added")


# ---------------------------------------------------------------- files
def _send(rel: str | None, suffix: str, name: str) -> Response:
    """A file of the data folder, or the 404 page. store.open_data_file decides what may leave the folder."""
    try:
        path = store.open_data_file(ws(), rel or "", {suffix})
    except ActionError:
        abort(404)
    if suffix == ".pdf":
        return send_file(path, mimetype="application/pdf", download_name=name)
    return send_file(path, mimetype="application/zip", download_name=name, as_attachment=True)


def _submission(paper: dict, sub_id: str) -> dict:
    sub = store.find_submission(paper, sub_id)
    if sub is None:
        abort(404)
    return sub


@bp.get("/papers/<slug>/pdf")
def pdf(slug: str) -> Response:
    """The paper's own PDF, wherever the user said it is on this computer. The only file served from outside the data
    folder, and only when it really is a PDF."""
    path = store.local_path(get_paper(slug)["paper"]["pdf"])
    if not store.is_pdf(path):
        abort(404)
    return send_file(path.absolute(), mimetype="application/pdf", download_name=f"{slug}.pdf")


@bp.get("/papers/<slug>/versions/<sub_id>.pdf")
@bp.get("/papers/<slug>/versions/<sub_id>/<int:extra>.pdf")
def version_pdf(slug: str, sub_id: str, extra: int | None = None) -> Response:
    version = _submission(get_paper(slug), sub_id).get("version") or {}
    if extra is None:
        return _send(version.get("pdf_copy"), ".pdf", f"{slug}-{sub_id}.pdf")
    extras = version.get("extra") or []
    return _send(extras[extra].get("file") if extra < len(extras) else None, ".pdf", f"{slug}-{sub_id}-{extra + 2}.pdf")


@bp.get("/papers/<slug>/versions/<sub_id>.zip")
def version_source(slug: str, sub_id: str) -> Response:
    version = _submission(get_paper(slug), sub_id).get("version") or {}
    return _send(version.get("source_copy"), ".zip", f"{slug}-{sub_id}-source.zip")


@bp.post("/papers/<slug>/versions/<sub_id>")
def version_upload(slug: str, sub_id: str) -> Response:
    upload = request.files.get("pdf")
    data = upload.read() if upload else b""

    def action(paper: dict) -> None:
        if not data:
            raise ActionError("Choose the PDF file first")
        store.keep_pdf(ws(), paper, _submission(paper, sub_id), data)
    return edit_paper(slug, action, "PDF kept with this submission", "Submitted PDF added")


def _keep_source(slug: str, sub_id: str, problem: str = "") -> None:
    """Put the Overleaf source into versions/. It uses the network, so it runs after the change it belongs to is saved."""
    try:
        kept = overleaf.freeze_source(ws(), cfg(), slug, sub_id)
        if kept["late"]:
            flash("Kept a copy of the Overleaf source. The project was edited after the day of the submission, so this may "
                  "not be exactly what you submitted.", "error")
        else:
            flash("Kept a copy of the Overleaf source", "ok")
    except ActionError as exc:
        flash(f"{problem}{exc}", "error")


@bp.post("/papers/<slug>/overleaf/freeze")
def overleaf_freeze(slug: str) -> Response:
    sub = _submission(get_paper(slug), request.form.get("sub", ""))
    _keep_source(slug, sub["id"])
    return redirect(url_for("papers.page", slug=slug))


@bp.post("/papers/<slug>/overleaf/check")
def overleaf_check(slug: str) -> Response:
    paper = get_paper(slug)
    sub = store.current(paper) or store.last_submission(paper)
    try:
        found = overleaf.check(ws(), cfg(), paper)
        kept = sub and (sub.get("version") or {}).get("source_copy")
        changes = overleaf.changes_since(ws(), cfg(), paper, sub) if kept else ""
        _overleaf_checks()[slug] = {**found, "changes": changes, "checked": dt.datetime.now(dt.UTC)}
    except ActionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("papers.page", slug=slug))


def _parts(text: str, title: str) -> list[tuple[int, str]]:
    """A review text for the page: [(level of a heading or 0 for plain text, text)]. Only headings are taken from the
    Markdown; the rest stays as it was written, because reviewers use its signs loosely. A first heading that repeats the
    page's own is left out."""
    parts: list[tuple[int, str]] = []
    code = False
    for line in text.strip().splitlines():
        found = None if code else re.fullmatch(r"(#{1,6})\s+(\S.*)", line)
        code ^= line.lstrip().startswith("```")
        if found:
            parts.append((len(found.group(1)), found.group(2).strip()))
        elif parts and parts[-1][0] == 0:
            parts[-1] = 0, f"{parts[-1][1]}\n{line}"
        else:
            parts.append((0, line))
    parts = [(level, part.strip("\n")) for level, part in parts if part.strip()]
    return parts[1:] if parts and parts[0][0] and parts[0][1] == title else parts


def _text_page(paper: dict, sub: dict, title: str, text: str | None, outside: str | None = None) -> str:
    return render_template("review.html", paper=paper, sub=sub, heading=title, outside=outside,
                           parts=None if text is None else _parts(text, title))


@bp.get("/papers/<slug>/reviews/<sub_id>")
def review(slug: str, sub_id: str) -> str:
    paper = get_paper(slug)
    sub = _submission(paper, sub_id)
    reviewer = request.args.get("by", "")
    found = next((r for r in sub["reviews"] if r["reviewer"] == reviewer), None)
    if not found or not found.get("file"):
        abort(404)
    text, outside = None, found["file"] if store.is_machine_path(found["file"]) else None
    if not outside:
        try:
            path = store.open_data_file(ws(), found["file"], (".md", ".txt", ".markdown"))
            text = path.read_text(encoding="utf-8", errors="replace")
        except (ActionError, OSError):
            text = None
    return _text_page(paper, sub, f"Review by {reviewer}", text, outside)


@bp.get("/papers/<slug>/reviews/<sub_id>/<any('meta-review', 'discussion'):name>")
def review_extra(slug: str, sub_id: str, name: str) -> str:
    paper = get_paper(slug)
    sub = _submission(paper, sub_id)
    path = store.review_dir(ws(), slug, sub_id) / f"{name}.md"
    try:
        text = store.open_data_file(ws(), store.rel_file(ws(), path), (".md",)).read_text(encoding="utf-8", errors="replace")
    except (ActionError, OSError):
        abort(404)
    return _text_page(paper, sub, REVIEW_EXTRAS[name], text)
