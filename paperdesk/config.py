"""Constants: the paper life cycle, the review forms, the research areas and the field presets.

Nothing here reads a file or a path. Where the data is: workspace.py. What this computer remembers: userconfig.py.
"""
from __future__ import annotations

import copy

from .timezones import system_zone

# Years a date may have. Anything else is a typing mistake (0026, 20277), and the calendar of Python ends with 9999.
FIRST_YEAR, LAST_YEAR = 1990, 2100

# ---------------------------------------------------------------- life cycle
# A paper is always in exactly one status. `step` places it on the five-step tracker shown on its page.
STATUSES: dict[str, dict] = {
    "preparing": {"label": "Preparing", "tone": "neutral", "step": 0},
    "submitted": {"label": "Under review", "tone": "accent", "step": 1},
    "reviews": {"label": "Reviews in", "tone": "warning", "step": 2},
    "rebuttal": {"label": "Rebuttal", "tone": "warning", "step": 3},
    "awaiting": {"label": "Awaiting decision", "tone": "accent", "step": 4},
    "accepted": {"label": "Accepted", "tone": "success", "step": 5},
    "published": {"label": "Published", "tone": "success", "step": 5},
}
STEPS = ["Preparing", "Submitted", "Reviews", "Rebuttal", "Decision"]

# Groups used by the tabs on the Papers page.
STATUS_GROUPS: dict[str, dict] = {
    "preparing": {"label": "Preparing", "statuses": ["preparing"]},
    "review": {"label": "Under review", "statuses": ["submitted", "reviews", "awaiting"]},
    "rebuttal": {"label": "Rebuttal", "statuses": ["rebuttal"]},
    "done": {"label": "Accepted", "statuses": ["accepted", "published"]},
}

# Outcomes of a submission. Every outcome except "accepted" sends the paper back to Preparing for a new round.
RESULTS: dict[str, dict] = {
    "accepted": {"label": "Accepted", "tone": "success"},
    "rejected": {"label": "Rejected", "tone": "danger"},
    "desk-rejected": {"label": "Desk rejected", "tone": "danger"},
    "withdrawn": {"label": "Withdrawn", "tone": "neutral"},
    "resubmit": {"label": "Revise and resubmit", "tone": "neutral"},
}


# ---------------------------------------------------------------- review forms
def _field(key: str, label: str, low: float, high: float, step: float = 1, extra: bool = False) -> dict:
    out = {"key": key, "label": label, "min": low, "max": high, "step": step}
    return {**out, "extra": True} if extra else out


# `primary` is the field acceptance mostly depends on. `marks` label points on that scale. A field with `extra` is not on
# every edition's form: it can be filled in, and like any field without values it is not shown while it is empty.
FORMS: dict[str, dict] = {
    "arr": {
        "label": "ACL Rolling Review",
        "primary": "overall",
        "fields": [
            _field("overall", "Overall", 1, 5, 0.5),
            _field("soundness", "Soundness", 1, 5, 0.5),
            _field("excitement", "Excitement", 1, 5, 0.5),
            _field("confidence", "Confidence", 1, 5),
            _field("reproducibility", "Reproducibility", 1, 5, extra=True),
        ],
        "marks": {2: "Resubmit", 3: "Findings", 4: "Conference"},
        "labels": {
            5: "Consider for award", 4.5: "Borderline award", 4: "Conference", 3.5: "Borderline conference",
            3: "Findings", 2.5: "Borderline Findings", 2: "Resubmit next cycle", 1.5: "Resubmit after next cycle",
            1: "Do not resubmit",
        },
    },
    "aaai": {
        "label": "AAAI",
        "primary": "rating",
        "fields": [
            _field("rating", "Rating", 1, 10),
            _field("confidence", "Confidence", 1, 5),
        ],
        "marks": {},
        "labels": {},
    },
    "neurips": {
        "label": "NeurIPS",
        "primary": "overall",
        "fields": [
            _field("overall", "Overall", 1, 6),            # since 2025; older editions bring their own form_fields
            _field("confidence", "Confidence", 1, 5),
            _field("quality", "Quality", 1, 4, extra=True),
            _field("clarity", "Clarity", 1, 4, extra=True),
            _field("significance", "Significance", 1, 4, extra=True),
            _field("originality", "Originality", 1, 4, extra=True),
            _field("soundness", "Soundness", 1, 4, extra=True),
            _field("presentation", "Presentation", 1, 4, extra=True),
            _field("contribution", "Contribution", 1, 4, extra=True),
        ],
        "marks": {},
        "labels": {},
    },
    "iclr": {
        "label": "ICLR",
        "primary": "rating",
        "fields": [
            _field("rating", "Rating", 0, 10),
            _field("confidence", "Confidence", 1, 5),
            _field("soundness", "Soundness", 1, 4, extra=True),
            _field("presentation", "Presentation", 1, 4, extra=True),
            _field("contribution", "Contribution", 1, 4, extra=True),
        ],
        "marks": {},
        "labels": {},
    },
    "icml": {
        "label": "ICML",
        "primary": "overall",
        "fields": [
            _field("overall", "Overall", 1, 6),
            _field("confidence", "Confidence", 1, 5),
            _field("soundness", "Soundness", 1, 4, extra=True),
            _field("presentation", "Presentation", 1, 4, extra=True),
            _field("significance", "Significance", 1, 4, extra=True),
            _field("originality", "Originality", 1, 4, extra=True),
        ],
        "marks": {},
        "labels": {},
    },
    "colm": {
        "label": "COLM",
        "primary": "rating",
        "fields": [
            _field("rating", "Rating", 1, 10),
            _field("confidence", "Confidence", 1, 5),
        ],
        "marks": {},
        "labels": {},
    },
    "easychair": {                                          # the default form of EasyChair, which many workshops use
        "label": "EasyChair (-3 to 3)",
        "primary": "score",
        "fields": [
            _field("score", "Overall evaluation", -3, 3),
            _field("confidence", "Confidence", 1, 5),
        ],
        "marks": {},
        "labels": {},
    },
    "generic": {
        "label": "Other (1 to 10)",
        "primary": "score",
        "fields": [
            _field("score", "Score", 1, 10, 0.5),
            _field("confidence", "Confidence", 1, 5),
        ],
        "marks": {},
        "labels": {},
    },
}

# ---------------------------------------------------------------- research areas and field presets
AREAS: dict[str, str] = {
    "nlp": "NLP",
    "ml": "Machine learning",
    "cv": "Computer vision",
    "ai": "AI (general)",
    "ir": "Retrieval",
    "dm": "Data mining",
    "robotics": "Robotics",
    "hci": "HCI",
    "systems": "Systems",
    "security": "Security",
    "speech": "Speech",
}


def _watch(areas: str, form: str = "generic", arr: bool = False) -> dict:
    out = {"areas": areas.split(), "form": form}
    return {**out, "arr": True} if arr else out


# What a user picks at setup. key of `watch` = the venue's title in the ccfddl catalogue, spelled exactly as there
# (scripts/check_venues.py compares them with the live catalogue); `form` is the review form used for its submissions, and
# "generic" (one score from 1 to 10) wherever the venue's own form is not in FORMS; `arr` marks venues that take ACL Rolling
# Review papers. The same venue has the same entry in every preset.
_ACL = {name: _watch("nlp", "arr", arr=True) for name in ("ACL", "EMNLP", "NAACL", "EACL", "IJCNLP", "COLING")}
_COLM = {"COLM": _watch("nlp ml", "colm")}
_ML = {"NeurIPS": _watch("ml", "neurips"), "ICML": _watch("ml", "icml"), "ICLR": _watch("ml", "iclr")}
_AI = {"AAAI": _watch("ai ml nlp cv", "aaai"), "IJCAI": _watch("ai ml nlp cv")}
_PKDD = {"ECML-PKDD": _watch("ml dm")}

PRESETS: dict[str, dict] = {
    "nlp": {"label": "NLP", "areas": ["nlp"], "watch": {**_ACL, "CoNLL": _watch("nlp"), **_COLM, **_ML, **_AI}},
    "ml": {"label": "Machine learning", "areas": ["ml"], "watch": {
        **_ML, **_COLM, **_AI, "AISTATS": _watch("ml"), "UAI": _watch("ml"), "MLSys": _watch("systems ml"),
        "COLT": _watch("ml"), **_PKDD}},
    "cv": {"label": "Computer vision", "areas": ["cv"], "watch": {
        "CVPR": _watch("cv"), "ICCV": _watch("cv"), "ECCV": _watch("cv"), "WACV": _watch("cv"), "BMVC": _watch("cv"),
        "ACCV": _watch("cv"), "3DV": _watch("cv"), "MICCAI": _watch("cv"), "ACM MM": _watch("cv"), **_ML, **_AI}},
    "ai": {"label": "AI (general)", "areas": ["ai"], "watch": {
        **_AI, "ECAI": _watch("ai"), "AAMAS": _watch("ai"), "UAI": _watch("ml"), "KR": _watch("ai"), "ICAPS": _watch("ai"),
        **_ML}},
    "dm": {"label": "Data mining and information retrieval", "areas": ["dm", "ir"], "watch": {
        "SIGKDD": _watch("dm ml"), "WWW": _watch("dm ir"), "SIGIR": _watch("ir"), "CIKM": _watch("ir dm"),
        "WSDM": _watch("ir dm"), "ICDM": _watch("dm"), "SDM": _watch("dm"), "PAKDD": _watch("dm"), **_PKDD,
        "ECIR": _watch("ir"), "RecSys": _watch("ir dm")}},
    "robotics": {"label": "Robotics", "areas": ["robotics"], "watch": {
        "ICRA": _watch("robotics"), "IROS": _watch("robotics"), "RSS": _watch("robotics"), "CoRL": _watch("robotics ml")}},
    "hci": {"label": "Human-computer interaction", "areas": ["hci"], "watch": {
        "CHI": _watch("hci"), "UIST": _watch("hci"), "CSCW": _watch("hci"), "UbiComp/ISWC": _watch("hci"), "IUI": _watch("hci"),
        "DIS": _watch("hci"), "ASSETS": _watch("hci"), "MobileHCI": _watch("hci")}},
    "systems": {"label": "Systems", "areas": ["systems"], "watch": {
        "OSDI": _watch("systems"), "SOSP": _watch("systems"), "NSDI": _watch("systems"), "ASPLOS": _watch("systems"),
        "EuroSys": _watch("systems"), "FAST": _watch("systems"), "SIGOPS ATC": _watch("systems"),
        "MLSys": _watch("systems ml"), "ISCA": _watch("systems"), "MICRO": _watch("systems"), "HPCA": _watch("systems"),
        "SC": _watch("systems")}},
    "security": {"label": "Security", "areas": ["security"], "watch": {
        "S&P": _watch("security"), "CCS": _watch("security"), "USENIX Security": _watch("security"), "NDSS": _watch("security"),
        "EuroS&P": _watch("security"), "ACSAC": _watch("security"), "ESORICS": _watch("security"),
        "AsiaCCS": _watch("security")}},
    "speech": {"label": "Speech", "areas": ["speech"], "watch": {
        "ICASSP": _watch("speech"), "InterSpeech": _watch("speech"), "SLT": _watch("speech"), **_ACL}},
}


def watch_for(fields: list[str]) -> dict[str, dict]:
    """The venues of the chosen presets together. A new dict every time, so callers may change it."""
    out: dict[str, dict] = {}
    for name in fields:
        out.update(copy.deepcopy(PRESETS.get(name, {}).get("watch", {})))
    return out


def default_settings() -> dict:
    """Settings of a new data folder. No field is chosen until setup asks, so nothing is watched yet."""
    return {"timezone": system_zone(), "fields": [], "watch": {}, "show_estimates": True}
