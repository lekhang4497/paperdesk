"""The acceptance model: what ships, what it says, and the script that makes it."""
from __future__ import annotations

import datetime as dt
import importlib.util
import math
from pathlib import Path

import pytest
import yaml

from paperdesk import config, estimate, venues

ROOT = Path(__file__).parent.parent


def submission(*overall: float, meta: float | None = None, form: str = "arr", venue: str = "ARR") -> dict:
    primary = config.FORMS[form]["primary"]
    return {"id": "s1", "venue": venue, "form": form, "commitment": {}, "meta": {} if meta is None else {"score": meta},
            "reviews": [{"reviewer": f"R{i}", "scores": {primary: value}} for i, value in enumerate(overall, start=1)]}


def packaged() -> dict:
    return yaml.safe_load((venues.PACKAGED / "calibration.yaml").read_text(encoding="utf-8"))


def test_the_packaged_model_is_used_and_calls_itself_a_model(ws):
    guess = estimate.estimate(ws, submission(3, 3.5, 3))
    assert guess["level"] == "fitted" and guess["editions"] and guess["basis"].startswith("A model")
    chances = [row["p"] for row in guess["rows"]]
    assert all(0 <= p <= 1 for p in chances) and math.isclose(sum(chances), 1)
    assert guess["place"]["cycle"] == packaged()["arr"]["latest_cycle"]["cycle"]


@pytest.mark.parametrize("p,text", [(0, "<5%"), (0.049, "<5%"), (0.05, "5%"), (0.634, "63%"), (0.95, "95%"), (1, ">95%")])
def test_a_model_is_never_certain(p, text):
    assert estimate.chance(p) == text and estimate.chances((p, p)) == text
    assert estimate.chances((0.2, 0.35)) == "20% to 35%"


def test_the_packaged_model_can_be_checked():
    """Every number names a public page, and nothing else is in the file."""
    arr = packaged()["arr"]
    assert set(arr) == {"built", "basis", "editions", "latest_cycle"} and estimate.check_calibration({"arr": arr}) == []
    for edition in arr["editions"]:
        assert len(edition["sources"]) == 2 and all(s.startswith("https://") for s in edition["sources"])
        assert edition["t_any"] < edition["t_main"] and edition["fit_error"] < 0.2
    assert arr["latest_cycle"]["source"].startswith("https://stats.aclrollingreview.org/")


@pytest.mark.parametrize("scores,meta", [((mean,) * 3, meta) for mean in (1, 2, 2.5, 3, 3.5, 4, 5) for meta in (None, 2.5, 4)])
def test_no_verdict_reads_like_a_decision(ws, scores, meta):
    """Pages show the verdict alone, so it must say by itself where it comes from."""
    assert estimate.estimate(ws, submission(*scores, meta=meta))["verdict"].startswith("The model puts these scores ")
    (ws.root / "calibration.yaml").write_text("arr: {main: {mid: 3.6}}\n")
    assert estimate.estimate(ws, submission(*scores, meta=meta))["verdict"].startswith("Rule of thumb: ")


def test_better_scores_never_look_worse(ws):
    order = [estimate.estimate(ws, submission(mean))["rows"] for mean in (1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5)]
    for index, sign in ((0, 1), (2, -1)):
        values = [sign * rows[index]["p"] for rows in order]
        assert values == sorted(values)
    assert "above the usual cut-off for the main" in estimate.estimate(ws, submission(4.5))["verdict"]
    assert "below the usual cut-off for Findings" in estimate.estimate(ws, submission(1.5))["verdict"]


def test_a_venue_without_findings_gets_no_chance_for_them(ws):
    """COLING 2027 takes papers with ARR reviews for the main conference only."""
    scores = submission(3, 3.5, 3)
    usual, coling = (estimate.estimate(ws, {**scores, "commitment": {"venue": name}}) for name in ("ACL 2027", "coling  2027"))
    assert [row["label"] for row in usual["rows"]] == ["Main conference", "Findings", "Not accepted"]
    assert [row["label"] for row in coling["rows"]] == ["Main conference", "Not accepted"]
    assert coling["rows"][0] == usual["rows"][0] and coling["p_accept"] == coling["rows"][0]["p"]
    assert math.isclose(sum(row["p"] for row in coling["rows"]), 1) and coling["cuts"]["any"] is None
    for mean in (1.5, 2.5, 3, 3.1, 4):
        for model in ("", "arr: {main: {mid: 3.6}}\n"):
            (ws.root / "calibration.yaml").write_text(model)
            guess = estimate.estimate(ws, {**submission(mean), "target": "COLING 2027"})
            assert "Findings" not in guess["verdict"] and len(guess["rows"]) == 2
    (ws.root / "calibration.yaml").unlink()
    (ws.root / "extras.yaml").write_text("no_findings: [Lanternconf 2030]\n")
    assert len(estimate.estimate(ws, {**scores, "target": "Lanternconf 2030"})["rows"]) == 2
    assert venues.check_extras({"no_findings": "COLING 2027"}) and not venues.check_extras({"no_findings": ["COLING 2027"]})


def test_a_meta_review_clear_of_the_cut_offs_gets_words_and_no_percentages(ws):
    """The model has no doubt left there and would say >95%, which is more than anybody knows."""
    for meta, words in ((3.5, "above the usual cut-off for the main"), (4, "above"), (2, "below the usual cut-off for Findings")):
        guess = estimate.estimate(ws, submission(3, 3.5, meta=meta))
        assert guess["rows"] == [] and words in guess["verdict"]
    assert len(estimate.estimate(ws, submission(3, 3.5, meta=3))["rows"]) == 3


def test_while_a_paper_is_under_review_only_later_deadlines_are_suggested(ws, paper_at, catalogue):
    """In the sample the meta-reviews of ARR October come in 25 days, ICML closes in 20 and ACL in 40."""
    def names(paper: dict) -> list[str]:
        return [option["key"] for option in estimate.suggest(ws, paper, ws.settings())["options"]]
    assert "ICML" in names(paper_at("preparing", "mosaic"))
    paper = paper_at("submitted")
    assert "ICML" not in names(paper) and "ACL" in names(paper)
    paper["submissions"][0].update(edition="January 2027")                  # its own deadline is in 40 days
    assert "ACL" not in names(paper) and "EMNLP" in names(paper)
    paper["submissions"][0].update(edition="May 2031")                      # nobody knows when that is decided
    assert "ICML" in names(paper)
    year = (dt.date.today() + dt.timedelta(days=200)).year
    late = (dt.date.today() + dt.timedelta(days=70)).isoformat()
    (ws.root / "extras.yaml").write_text(f"dates: [{{venue: NeurIPS {year}, kind: notification, date: {late}}}]\n")
    other = paper_at("submitted", "tidepool", venue="NeurIPS", edition=str(year), form="neurips")
    assert "ICLR" not in names(other) and "EMNLP" in names(other)


def test_other_venues_get_their_acceptance_rate_and_no_model(ws, catalogue):
    guess = estimate.estimate(ws, submission(6, 7, form="iclr", venue="ICLR 2027"))
    assert guess["level"] == "base" and guess["rows"] == [] and "accepted 25.0% of submissions" in guess["verdict"]
    assert estimate.estimate(ws, submission(6, form="generic", venue="Tiny Workshop")) is None


# ---------------------------------------------------------------- scripts/calibrate.py
def calibrate():
    spec = importlib.util.spec_from_file_location("calibrate", ROOT / "scripts" / "calibrate.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


STATISTICS = {          # the documented input, with invented numbers
    "arr_score_distributions": [
        {"cycle": "2030-05", "kind": "paper_mean_overall", "submissions": 1000, "source": "https://example.org/may",
         "counts": {"0": 5, "1.5": 50, "2": 200, "2.5": 300, "3": 250, "3.5": 80, "4": 20}},
        {"cycle": "2030-05", "kind": "meta_review", "submissions": 1000, "source": "https://example.org/may",
         "counts": {"1.5": 70, "2": 210, "2.5": 230, "3": 250, "3.5": 100, "4": 40}},
        {"cycle": "2030-08", "kind": "paper_mean_overall", "submissions": 400, "source": "https://example.org/aug",
         "counts": {"2": 100, "3": 200}},
        {"cycle": "2025-01", "kind": "paper_mean_overall", "submissions": 100, "counts": {"2": 50, "3": 50}},
        {"cycle": "2025-01", "kind": "meta_review", "submissions": 100, "counts": {"2": 50, "3": 50}}],
    "venue_acceptance": [
        {"venue": "Lanternconf 2030", "main_arr_cycle": "May 2030", "main_accepted": 200, "findings_accepted": 150,
         "denominator": 1000, "source": "https://example.org/preface"},
        {"venue": "Whole numbers 2025", "main_arr_cycle": "January 2025", "main_accepted": 20, "findings_accepted": 10,
         "denominator": 100},
        {"venue": "Unknown cycle 2031", "main_arr_cycle": "", "main_accepted": 1, "findings_accepted": 1, "denominator": 9}],
}


def test_the_script_fits_a_model_the_app_can_use(ws, tmp_path):
    source, target = tmp_path / "arr_stats.yaml", ws.root / "calibration.yaml"
    source.write_text(yaml.safe_dump(STATISTICS))
    calibrate().build(source, target)
    text = target.read_text(encoding="utf-8")
    assert text.startswith("# The model behind") and estimate.check_calibration(yaml.safe_load(text)) == []
    edition, = yaml.safe_load(text)["arr"]["editions"]          # the other two cannot be fitted
    assert edition["venue"] == "Lanternconf 2030" and edition["main_rate"] == 0.2 and 2 < edition["t_any"] < edition["t_main"] < 4
    guess = estimate.estimate(ws, submission(3.5, 4))
    assert guess["editions"] == ["Lanternconf 2030"] and guess["place"]["cycle"] == "2030-08"


def test_the_cut_off_leaves_the_accepted_share_above_it():
    script = calibrate()
    points = script._points({2.0: 50, 3.0: 50})
    high, low = (script.cutoff(points, 0.0, 0.2, 1.0, share) for share in (0.1, 0.5))
    assert low == pytest.approx(2.5, abs=0.05) and high > 3
    assert script.cutoff(points, 0.0, 0.2, 0.5, 0.1) < high         # unscored papers count as below: fewer are left above
