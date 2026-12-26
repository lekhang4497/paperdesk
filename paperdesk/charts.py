"""Small SVG charts, drawn on the server. One hue (the series colour), text in the text tokens.

Every mark that carries a value has `data-tip` (the value) and `data-tip-label` (what it is); app.js shows them
in a tooltip on hover and on keyboard focus. The same values are always in a table next to the chart.
"""
from __future__ import annotations

import math

from markupsafe import Markup, escape


def _fmt(value: float) -> str:
    return f"{value:g}"


def score_strip(field: dict, marks: dict | None = None, width: int = 300) -> Markup:
    """Reviewers' scores for one field as dots on the field's scale. The vertical line is the mean. `width` is about what the
    page gives it, so that the labels keep their size."""
    lo, hi = float(field["min"]), float(field["max"])
    marks = marks or {}
    tallest = max(sum(1 for _, v in field["points"] if v == value) for _, value in field["points"])
    pad, axis_y = 16, 22 + max(1, tallest - 1) * 13
    height = axis_y + (40 if marks else 24)

    def x(value: float) -> float:
        return pad + (value - lo) / (hi - lo) * (width - 2 * pad)

    out = [f'<svg class="chart strip" viewBox="0 0 {width} {height}" role="img" '
           f'aria-label="{escape(field["label"])} scores: {escape(", ".join(_fmt(v) for _, v in field["points"]))}">']
    out.append(f'<line class="axis" x1="{pad}" y1="{axis_y}" x2="{width - pad}" y2="{axis_y}"/>')
    tick, every = lo, max(1, math.ceil((hi - lo) / 10))     # a 0-100 scale gets a label every 10 points
    while tick <= hi + 1e-9:
        if abs(tick - round(tick)) < 1e-9:
            out.append(f'<line class="axis" x1="{x(tick):.1f}" y1="{axis_y}" x2="{x(tick):.1f}" y2="{axis_y + 4}"/>')
            out.append(f'<text class="tick" x="{x(tick):.1f}" y="{axis_y + 17}" text-anchor="middle">{_fmt(tick)}</text>')
            name = marks.get(int(tick)) or marks.get(tick)
            if name:
                out.append(f'<text class="tick" x="{x(tick):.1f}" y="{axis_y + 31}" text-anchor="middle">'
                           f'{escape(name)}</text>')
        tick += every
    mean = field["stats"]["mean"]
    out.append(f'<line class="mean" x1="{x(mean):.1f}" y1="4" x2="{x(mean):.1f}" y2="{axis_y}">'
               f'<title>mean {mean:.2f}</title></line>')
    stacked: dict[float, int] = {}
    for reviewer, value in sorted(field["points"], key=lambda p: p[1]):
        level = stacked.get(value, 0)
        stacked[value] = level + 1
        cy = axis_y - 9 - level * 13
        out.append(
            f'<g class="pt" tabindex="0" data-tip="{_fmt(value)}" data-tip-label="{escape(reviewer)} · {escape(field["label"])}">'
            # hit area: 24px wide, and one stacking step tall so that stacked dots don't cover each other
            f'<rect x="{x(value) - 12:.1f}" y="{cy - 6.5}" width="24" height="13" fill="transparent"/>'
            f'<circle class="dot" cx="{x(value):.1f}" cy="{cy}" r="5"/></g>')
    out.append("</svg>")
    return Markup("".join(out))


def rate_columns(rates: list[dict], width: int = 560, height: int = 190) -> Markup:
    """Acceptance rate by year as columns. Only the latest year is labelled; the rest are in the table and tooltips."""
    if not rates:
        return Markup("")
    left, right, top, bottom = 34, 10, 18, 24
    plot_w, plot_h = width - left - right, height - top - bottom
    top_value = max(r["rate"] for r in rates) * 100
    y_max = max(10, int(-(-top_value // 10)) * 10)
    if y_max - top_value < 3:  # leave room for the label on the tallest column
        y_max += 10
    band = plot_w / len(rates)
    bar = min(24, band * 0.6)

    def y(value: float) -> float:
        return top + plot_h - value / y_max * plot_h

    out = [f'<svg class="chart cols" viewBox="0 0 {width} {height}" role="img" aria-label="Acceptance rate by year">']
    for tick in range(0, y_max + 1, 10):
        out.append(f'<line class="grid" x1="{left}" y1="{y(tick):.1f}" x2="{width - right}" y2="{y(tick):.1f}"/>')
        out.append(f'<text class="tick" x="{left - 6}" y="{y(tick) + 4:.1f}" text-anchor="end">{tick}%</text>')
    every = 1 if len(rates) <= 9 else 2
    for i, rate in enumerate(rates):
        value = rate["rate"] * 100
        cx = left + band * (i + 0.5)
        x0, y0, base = cx - bar / 2, y(value), top + plot_h
        r = min(4, (base - y0) / 2)
        path = (f"M{x0:.1f},{base:.1f} V{y0 + r:.1f} Q{x0:.1f},{y0:.1f} {x0 + r:.1f},{y0:.1f} H{x0 + bar - r:.1f} "
                f"Q{x0 + bar:.1f},{y0:.1f} {x0 + bar:.1f},{y0 + r:.1f} V{base:.1f} Z")
        counts = ""
        if rate.get("accepted") and rate.get("submitted"):
            counts = f" ({rate['accepted']:,} of {rate['submitted']:,})"
        out.append(f'<g class="col" tabindex="0" data-tip="{value:.1f}%" data-tip-label="{escape(rate["year"])}{counts}">'
                   f'<rect x="{left + band * i:.1f}" y="{top}" width="{band:.1f}" height="{plot_h}" fill="transparent"/>'
                   f'<path class="bar" d="{path}"/></g>')
        if i % every == (len(rates) - 1) % every:
            out.append(f'<text class="tick" x="{cx:.1f}" y="{height - 7}" text-anchor="middle">{escape(rate["year"])}</text>')
        if i == len(rates) - 1:
            out.append(f'<text class="value" x="{cx:.1f}" y="{y0 - 6:.1f}" text-anchor="middle">{value:.1f}%</text>')
    out.append("</svg>")
    return Markup("".join(out))


def sparkline(rates: list[dict], width: int = 64, height: int = 22) -> Markup:
    """The trend of the last few acceptance rates: a quiet line with the latest point marked."""
    values = [r["rate"] for r in rates[-6:]]
    if len(values) < 2:
        return Markup("")
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1
    pad = 5
    points = [(pad + i * (width - 2 * pad) / (len(values) - 1), pad + (hi - v) / span * (height - 2 * pad))
              for i, v in enumerate(values)]
    line = " ".join(f"{px:.1f},{py:.1f}" for px, py in points)
    return Markup(f'<svg class="chart spark" viewBox="0 0 {width} {height}" width="{width}" height="{height}" aria-hidden="true">'
                  f'<polyline class="spark-line" points="{line}"/>'
                  f'<circle class="dot" cx="{points[-1][0]:.1f}" cy="{points[-1][1]:.1f}" r="4"/></svg>')
