"""The review texts that an import writes: plain text that also reads well as Markdown."""
from __future__ import annotations

from .. import store
from .base import number


def _sections(sections: list[dict]) -> str:
    return "\n\n".join(f"## {s['label']}\n\n{s['text']}" for s in sections if s["text"])


def _choice(value: float, words: str) -> str:
    """'3 = Findings: ...' when the form has words for the number, else '3'. The words of an outdated number are left out."""
    return words if number(words) == value else f"{value:g}"


def review(item: dict, sub: dict, fields: dict, known: dict) -> str:
    """The text of a review. Name and scores are those of the record (`known`): the user may have changed them."""
    where = store.venue_label(sub) + (f" #{sub['number']}" if sub["number"] else "")
    dates = [store.nice(item["date"])] if item["date"] else []
    if item["modified"] and item["modified"] != item["date"]:
        dates.append(f"changed on {store.nice(item['modified'])}")
    lines = [f"{fields[key]['label']}: {_choice(value, item['score_text'].get(key, ''))}"
             for key, value in known["scores"].items() if key in fields]
    head = f"# Review by {known['reviewer']}\n\n{' · '.join([where, *dates])}"
    return "\n\n".join(filter(None, [head, "\n".join(lines), _sections(item["sections"])]))


def meta(data: dict) -> str:
    """meta-review.md, "" when there is none."""
    item = data["meta"]
    if not item:
        return ""
    head = "# Meta-review" + (f"\n\n{store.nice(item['date'])}" if item["date"] else "")
    chosen = f"Recommendation: {item['recommendation']}" if item["recommendation"] else ""
    return "\n\n".join(filter(None, [head, chosen, _sections(item["sections"])]))


def discussion(data: dict) -> str:
    """discussion.md: every message below the paper that is no review, oldest first, and the text of the decision."""
    names = {r["id"]: r["reviewer"] for r in data["reviews"] if r.get("id")}
    names |= {t["id"]: t["author"] for t in data["thread"] if t["id"]}
    out = []
    for message in data["thread"]:
        to = names.get(message["replyto"] or "")
        head = message["author"] + (f" to {to}" if to else "") + (f" · {store.nice(message['date'])}" if message["date"] else "")
        out.append(f"## {head}\n\n{message['text']}")
    decision = data["decision"] or {}
    if decision.get("comment"):
        when = f" · {store.nice(decision['date'])}" if decision.get("date") else ""
        out.append(f"## Decision: {decision['text'] or decision['result']}{when}\n\n{decision['comment']}")
    return "\n\n".join(["# Discussion", *out]) if out else ""
