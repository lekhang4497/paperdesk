"""Fit the ARR acceptance model to published statistics. For maintainers; the app only reads the result.

    uv run python scripts/calibrate.py arr_stats.yaml paperdesk/data/calibration.yaml

The input is not in the repository. It is a YAML file with two lists that you put together from public pages:

    arr_score_distributions:            two entries per ARR cycle, one of each kind
      - cycle: 2026-05
        kind: paper_mean_overall        or meta_review
        submissions: 17087              everything submitted to the cycle, also what was never scored
        counts: {"2.5": 5224, "3": 4358, ...}       score: number of papers with it
        source: https://stats.aclrollingreview.org/iterations/2026/may/review_scores.csv
    venue_acceptance:                   one entry per venue edition (the three counts here are made up)
      - venue: EMNLP 2026
        main_arr_cycle: May 2026        the cycle most of its papers came from
        main_accepted: 2000             papers in the main conference
        findings_accepted: 1800         papers in Findings
        denominator: 13000              the number of submissions the venue divides these by
        source: https://aclanthology.org/2026.emnlp-main.0.pdf

Where to download it: every cycle has a page https://stats.aclrollingreview.org/iterations/<year>/<month>/ with two files.
review_scores.csv has the counts (type `review` is paper_mean_overall, type `meta` is meta_review) and dashboard_stats.json
has `submissions`. The acceptance counts are in the preface of the proceedings, volume 0 of each venue in the ACL Anthology.
Leave out a venue edition whose counts are not published.

The ACL conferences do not publish outcomes by score. What is published:
  * ARR, per cycle: how many papers had each mean reviewer score, and how many had each meta-review score
    (stats.aclrollingreview.org), and
  * each venue: how many papers it took for the main conference and for Findings, out of how many ARR submissions.

The model built from these, per venue edition:
  1. The area chair's judgment of a paper is its mean reviewer score plus noise. The noise (mean `mu`, spread `sigma`)
     is fitted so that the mean-score histogram, blurred by it, reproduces the meta-review histogram of the cycle.
  2. Papers are accepted in order of that judgment. The cut-offs `t_main` and `t_any` are the judgment values above
     which the venue's published share of ARR submissions lies (main; main plus Findings).
  3. A paper with mean score s reaches the main conference with probability P(s + noise >= t_main).
Step 2 is an assumption that cannot be checked against real decisions, so the estimate stays labelled as a model.
The fitted spread is also a lower bound on how much real decisions vary, so estimate.py uses the widest spread
found in any cycle rather than each cycle's own.
"""
from __future__ import annotations

import datetime as dt
import math
import re
import sys
from pathlib import Path

import yaml

BINS = [1 + 0.5 * i for i in range(9)]          # the ARR scale: 1, 1.5, ..., 5
STEPS = 5                                       # sub-points used to spread a rounded mean over its half-point bin
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]

HEADER = """\
# The model behind the acceptance estimates for ARR papers. Made by scripts/calibrate.py from the public pages named under
# `sources`; do not edit it by hand. A calibration.yaml in the data folder replaces what it sets.
#   mu, sigma            how the area chair's judgment differs from the mean reviewer score: shift and spread
#   main_rate, t_main    share of ARR submissions in the main conference, and the judgment above which that share lies
#   findings_rate        share of ARR submissions in Findings
#   t_any                the same limit for the main conference and Findings together
#   latest_cycle         mean overall scores of all papers in the newest cycle, to place a paper among them
"""


def phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def _points(mean_counts: dict[float, int]) -> list[tuple[float, float]]:
    """(score, weight) points: each rounded mean is spread evenly over the half point it stands for."""
    total = sum(mean_counts.values())
    return [(score - 0.25 + (j + 0.5) * 0.5 / STEPS, count / total / STEPS)
            for score, count in mean_counts.items() for j in range(STEPS)]


def blurred(points, mu: float, sigma: float) -> list[float]:
    """Share of papers in each meta-review bin when the points are shifted by mu and blurred by sigma."""
    out = []
    for i, centre in enumerate(BINS):
        lo = -math.inf if i == 0 else centre - 0.25
        hi = math.inf if i == len(BINS) - 1 else centre + 0.25
        out.append(sum(w * (phi((hi - u - mu) / sigma) - phi((lo - u - mu) / sigma)) for u, w in points))
    return out


def fit_noise(mean_counts: dict[float, int], meta_counts: dict[float, int]) -> tuple[float, float, float]:
    """(mu, sigma, error): the noise that best turns the mean-score histogram into the meta-review histogram.

    error is the total variation distance between the two histograms after the fit (0 = identical, 1 = disjoint).
    """
    points = _points(mean_counts)
    total = sum(meta_counts.values())
    observed = [meta_counts.get(b, 0) / total for b in BINS]

    def loss(mu, sigma):
        return 0.5 * sum(abs(p - o) for p, o in zip(blurred(points, mu, sigma), observed, strict=True))

    best = min((loss(m / 100, s / 100), m / 100, s / 100) for m in range(-30, 61, 5) for s in range(15, 101, 5))
    _, mu0, sigma0 = best
    best = min((loss(mu0 + m / 100, sigma0 + s / 100), mu0 + m / 100, sigma0 + s / 100)
                for m in range(-5, 6) for s in range(-5, 6) if sigma0 + s / 100 > 0.05)
    return round(best[1], 2), round(best[2], 2), round(best[0], 3)


def cutoff(points, mu: float, sigma: float, scored_share: float, target: float) -> float:
    """The judgment value above which `target` of all submissions lie (unscored submissions count as below)."""
    def above(t):
        return scored_share * sum(w * (1 - phi((t - u - mu) / sigma)) for u, w in points)
    lo, hi = 0.0, 6.0
    for _ in range(50):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if above(mid) > target else (lo, mid)
    return round((lo + hi) / 2, 3)


def _cycle_key(text: str) -> str | None:
    match = re.search(r"([A-Za-z]+)\s+(\d{4})", text or "")
    if not match or match.group(1).lower() not in MONTHS:
        return None
    return f"{match.group(2)}-{MONTHS.index(match.group(1).lower()) + 1:02d}"


def _scores(counts: dict) -> dict[float, int]:
    return {float(k): int(v) for k, v in counts.items() if float(k) >= 1}   # "0" means "no score yet"


def build(source: Path, target: Path) -> dict:
    """Fit every venue edition that has a matching ARR cycle on the half-point meta-review scale; write `target`."""
    data = yaml.safe_load(source.read_text(encoding="utf-8"))
    cycles: dict[str, dict] = {}
    for entry in data["arr_score_distributions"]:
        slot = cycles.setdefault(entry["cycle"], {"submissions": entry.get("submissions")})
        slot[entry["kind"]] = _scores(entry["counts"])
        slot.setdefault("source", entry.get("source", ""))
    editions = []
    for venue in data["venue_acceptance"]:
        key = _cycle_key(venue.get("main_arr_cycle", ""))
        cycle = cycles.get(key or "")
        if not cycle or not venue.get("denominator") or "paper_mean_overall" not in cycle or "meta_review" not in cycle:
            continue
        meta = cycle["meta_review"]
        half_points = sum(c for s, c in meta.items() if s != int(s)) / sum(meta.values())
        if half_points < 0.05:      # older cycles gave whole-number meta-reviews: a different scale
            continue
        means = cycle["paper_mean_overall"]
        mu, sigma, error = fit_noise(means, meta)
        points = _points(means)
        scored_share = sum(means.values()) / cycle["submissions"]
        main = venue["main_accepted"] / venue["denominator"]
        findings = venue["findings_accepted"] / venue["denominator"]
        editions.append({
            "venue": venue["venue"], "cycle": key, "mu": mu, "sigma": sigma, "fit_error": error,
            "main_rate": round(main, 4), "findings_rate": round(findings, 4),
            "t_main": cutoff(points, mu, sigma, scored_share, main),
            "t_any": cutoff(points, mu, sigma, scored_share, main + findings),
            "sources": [s for s in (venue.get("source"), cycle.get("source")) if s],
        })
    latest = max(k for k, c in cycles.items() if "paper_mean_overall" in c)
    result = {"arr": {
        "built": dt.date.today().isoformat(),
        "basis": ("A model fitted to ARR's published score histograms and each venue's published acceptance counts. "
                  "It assumes papers are accepted in order of the area chair's judgment, and that this judgment "
                  "differs from the mean reviewer score by the spread seen between the two histograms. "
                  "The ACL conferences do not publish outcomes by score, so it cannot be checked against real decisions."),
        "editions": editions,
        "latest_cycle": {"cycle": latest, "submissions": cycles[latest]["submissions"],
                         "counts": {f"{k:g}": v for k, v in sorted(cycles[latest]["paper_mean_overall"].items())},
                         "source": cycles[latest].get("source", "")},
    }}
    text = yaml.safe_dump(result, sort_keys=False, allow_unicode=True, width=110)
    target.write_text(HEADER + text, encoding="utf-8", newline="\n")
    return result["arr"]


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: calibrate.py SOURCE.yaml TARGET.yaml")
    for e in build(Path(sys.argv[1]), Path(sys.argv[2]))["editions"]:
        print(f"{e['venue']:<11} cycle {e['cycle']}  noise {e['mu']:+.2f} ± {e['sigma']:.2f}  fit error {e['fit_error']:.1%}  "
              f"cut-offs {e['t_main']:.2f} / {e['t_any']:.2f}")
