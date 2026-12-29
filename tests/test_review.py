import json
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from threading import Barrier
from typing import cast
from unittest.mock import patch

import gspread
import pytest
from gspread.exceptions import APIError
from gspread.utils import ValueInputOption, ValueRenderOption, a1_to_rowcol
from pydantic import ValidationError
from requests import Response

from shigoto.config import ReviewConfig
from shigoto.db import Store
from shigoto.models import Job
from shigoto.review import (
    PROMPT, Blocker, Judgment, Pay, ReviewerUnavailable, ReviewJob, ReviewReport, ReviewSheet, WITHHELD,
    job_data, finalize, review_reason, pay_adjustment, policy_hash, read_jobs, review_rows, rule_judgment,
    run_claude, run_codex, timestamp,
)
from shigoto.sheets import AI_COLUMNS

HEADERS = ["User Notes", "AI Score", "Title", "Job ID", "Company", "Location", "Salary", "Type",
           "Description", "Updated At", "Status", "AI Notes", "AI Reviewed At", "AI Category", "AI Decision"]


@pytest.fixture(autouse=True)
def skip_real_quota_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


def record(job_id: str = "one", **changes: str) -> dict[str, str]:
    values = {name: "" for name in HEADERS}
    values.update({"Job ID": job_id, "Title": "QA Technician", "Company": "Saputo",
                   "Location": "Toronto", "Salary": "$60,000 CAD/year", "Type": "Full-time",
                   "Description": "Test food samples and maintain QC records.",
                   "Updated At": "2026-10-08T10:00:00-05:00", "User Notes": "Never change this"})
    values.update(changes)
    return values


def annual(low: float | None, high: float | None, *, negotiable: bool = False) -> Pay:
    return Pay(minimum=low, maximum=high, currency="CAD", unit="annual", weekly_hours=None, max_weekly_hours=None,
               scheduled_raise_to=None, negotiable=negotiable)


def judgment(job_id: str = "one", **changes: object) -> Judgment:
    data: dict[str, object] = {"canonical_job_id": job_id, "duplicate_job_ids": [], "base_score": 89,
                              "blockers": [], "category": "Food QA",
                              "ceiling": 100, "term": "unknown", "schedule": None,
                              "career": {"value": "lateral", "evidence": "Same routine tests"},
                              "verification": None, "conflicting_pay": [],
                              "notes": "Food sampling and QC records fit her Saputo role.",
                              "pay": annual(58000, 58000)}
    data.update(changes)
    return Judgment.model_validate(data)


def api_error(code: int = 400) -> APIError:
    response = Response()
    response.status_code = code
    response._content = json.dumps({"error": {"code": code, "message": "write blocked", "status": "FAILED"}}).encode()
    return APIError(response)


class Worksheet:
    title = "Jobs to Review"

    def __init__(self, records: list[dict[str, str]], header: list[str] | None = None) -> None:
        self.rows = [header or HEADERS]
        self.rows += [[record.get(name, "") for name in self.rows[0]] for record in records]
        self.writes: list[list[dict[str, object]]] = []
        self.errors: list[Exception] = []

    def get_all_values(self) -> list[list[str]]:
        return [row.copy() for row in self.rows]

    def row_values(self, row: int, *, value_render_option: ValueRenderOption = ValueRenderOption.formatted) -> list[str]:
        return self.rows[row - 1].copy()

    def col_values(self, column: int) -> list[str]:
        return [row[column - 1] if column <= len(row) else "" for row in self.rows]

    def batch_update(self, data: list[dict[str, object]], *, value_input_option: ValueInputOption) -> None:
        assert value_input_option == ValueInputOption.raw
        self.writes.append(data)
        if self.errors:
            raise self.errors.pop(0)
        for update in data:
            row, column = a1_to_rowcol(str(update["range"]))
            value = cast(list[list[str | int]], update["values"])[0][0]
            self.rows[row - 1][column - 1] = str(value)


def run(store: Store, sheet: Worksheet, config: ReviewConfig | None = None, *, dry_run: bool = False,
        judge: Callable[[ReviewJob, list[ReviewJob], ReviewConfig], Judgment] = run_codex) -> ReviewReport:
    return review_rows(store, cast(gspread.Worksheet, sheet), config or ReviewConfig(), dry_run=dry_run, judge=judge)


def test_all_rows_newest_updated_first_with_offsets_and_closed_skipped(tmp_path: Path) -> None:
    sheet = Worksheet([record("older", **{"Updated At": "2026-10-08T16:00:00+02:00"}),
                       record("newer", **{"Updated At": "2026-10-08T10:00:00-05:00"}),
                       record("closed", Status="Closed", **{"Updated At": "not a timestamp"})])
    calls: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        calls.append(job.job_id)
        return judgment(job.job_id)

    report = run(Store(tmp_path / "t.db"), sheet, ReviewConfig(max_per_run=1), judge=judge)
    assert calls == ["newer", "newer"]
    assert report.reviewed == report.recommend == report.pending == 1
    assert len(sheet.writes) == 1 and len(sheet.writes[0]) == 5
    for update in sheet.writes[0]:
        row, column = a1_to_rowcol(str(update["range"]))
        assert row == 3 and HEADERS[column - 1] in AI_COLUMNS
    assert sheet.rows[2][0] == "Never change this" and sheet.rows[3][HEADERS.index("AI Score")] == ""


@pytest.mark.parametrize(("first", "second", "score"), [(85, 60, 62), (85, 95, 75), (83, None, 74)])
def test_only_recommendations_need_confirmation(tmp_path: Path, first: int, second: int | None, score: int) -> None:
    sheet = Worksheet([record()])
    calls: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        calls.append(job_data(job, group))
        if len(calls) == 1:
            return judgment(base_score=first, notes="First")
        assert second is not None and len(calls) == 2
        return judgment(base_score=second, notes="Second")

    report = run(Store(tmp_path / "t.db"), sheet, judge=judge)
    assert report.reviewed == 1 and sheet.rows[1][HEADERS.index("AI Score")] == str(score)
    assert calls == [calls[0]] * (1 if second is None else 2)
    assert sheet.rows[1][HEADERS.index("AI Notes")] == ("Second" if second == 60 else "First")


def test_failed_confirmation_leaves_no_cached_or_published_result(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    sheet = Worksheet([record()])
    with patch("shigoto.review.run_model", side_effect=[judgment(), ReviewerUnavailable("limit")]) as judge:
        report = run(store, sheet, judge=judge)
    assert report.pending == 1 and report.failures and not sheet.writes
    assert not store.conn.execute("SELECT 1 FROM ai_results").fetchone()
    assert run(store, sheet, judge=lambda *_: judgment(base_score=60)).maybe == 1


def test_new_job_precedes_newer_rescore_even_with_manual_limit(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    sheet = Worksheet([record()])
    run(store, sheet, judge=lambda *_: judgment())
    config = ReviewConfig(model="new")
    store.set_meta("rescore_policy", policy_hash(config))
    add_row(sheet, record("new", Company="Other", **{"Updated At": "2026-01-01T10:00:00-05:00"}))
    report = review_rows(store, cast(gspread.Worksheet, sheet), config, limit=1, dry_run=True,
                         judge=lambda job, *_: judgment(job.job_id))
    assert list(report.previews) == ["new"] and report.pending == 2
    store.set_meta("rescore_policy", "")
    report = review_rows(store, cast(gspread.Worksheet, sheet), config, limit=2, dry_run=True,
                         judge=lambda job, *_: judgment(job.job_id))
    assert list(report.previews) == ["new"] and report.pending == report.held == 1


def test_legacy_reviews_reset_once_per_policy_and_input(tmp_path: Path) -> None:
    sheet = Worksheet([record(**{"AI Reviewed At": "2026-10-09T10:00:00-05:00"})])
    store = Store(tmp_path / "t.db")
    calls: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        calls.append(config.model)
        return judgment()

    assert run(store, sheet, judge=judge).reviewed == 1
    assert run(store, sheet, judge=judge).reviewed == 0
    store.conn.execute("""UPDATE ai_results SET result='{"progression": null}'""")
    with patch("shigoto.review.PROMPT", PROMPT + "\nRevised evidence rules."):
        held = run(store, sheet, judge=judge)
        assert held.held == 1 and held.pending == held.reviewed == 0
        store.set_meta("rescore_policy", policy_hash(ReviewConfig()))
        assert run(store, sheet, judge=judge).reviewed == 1
        assert run(store, sheet, judge=judge).reviewed == 0
    assert run(store, sheet, ReviewConfig(model="other-model"), judge=judge).held == 1
    sheet.rows[1][HEADERS.index("Salary")] = "$65,000 CAD/year"
    sheet.rows[1][HEADERS.index("Updated At")] = "2099-01-01T00:00:00-05:00"
    assert run(store, sheet, ReviewConfig(model="other-model"), judge=judge).reviewed == 1
    assert len(calls) == 6


def test_published_rejection_immediately_stops_closure_requests(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(Job(source="linkedin", source_id="one", url="https://example.com/one",
                     title="QA Technician", company="Saputo", location="Toronto", city="Toronto",
                     description="Test food samples and maintain QC records."), "2026-10-08T10:00:00-05:00")
    store.commit()
    [stored] = store.visible_jobs()
    sheet = Worksheet([record(stored.job_id)])
    now = "2026-11-03T12:00:00+00:00"
    assert len(store.liveness_candidates(now)) == 1
    report = run(store, sheet, judge=lambda *args: judgment(stored.job_id, base_score=20))
    assert report.reviewed == report.reject == 1 and report.pending == 0
    # No Sheet backup runs between publication and closure selection.
    assert store.reviews() == {}
    assert store.liveness_candidates(now) == []
    store.close()


def test_stale_review_timestamp_requires_review_even_with_published_cache(tmp_path: Path) -> None:
    sheet = Worksheet([record()])
    store = Store(tmp_path / "t.db")
    run(store, sheet, judge=lambda *args: judgment())
    sheet.rows[1][HEADERS.index("AI Reviewed At")] = "2026-10-08T09:59:59-05:00"
    _, [job] = read_jobs(sheet.rows, ReviewReport())
    assert review_reason(store, job, policy_hash(ReviewConfig()))


@pytest.mark.parametrize("bad", ["", "2026-10-08T15:00:00", "broken"])
def test_bad_updated_timestamp_is_reported_and_never_written(tmp_path: Path, bad: str) -> None:
    sheet = Worksheet([record(**{"Updated At": bad})])
    report = run(Store(tmp_path / "t.db"), sheet, judge=lambda *args: pytest.fail("Must not judge invalid row"))
    assert report.reviewed == 0 and report.pending == 1 and len(report.failures) == 1 and not sheet.writes


@pytest.mark.parametrize("header", [HEADERS[:-1], HEADERS + ["AI Score"]])
def test_missing_or_duplicate_header_stops_before_judgments_and_writes(tmp_path: Path, header: list[str]) -> None:
    sheet = Worksheet([record()], header)
    with pytest.raises(RuntimeError, match="exactly one sheet header"):
        run(Store(tmp_path / "t.db"), sheet, judge=lambda *args: pytest.fail("No judgments"))
    assert not sheet.writes


def test_duplicate_job_ids_stop_without_writes(tmp_path: Path) -> None:
    sheet = Worksheet([record(), record()])
    with pytest.raises(RuntimeError, match="Duplicate sheet Job ID"):
        run(Store(tmp_path / "t.db"), sheet)
    assert not sheet.writes


@pytest.mark.parametrize(("score", "pay", "expected_score", "decision"), [
    (89, 60000, 78, "Recommend"), (79, 50000, 54, "Reject"), (57, 45000, 54, "Reject"),
    (50, 45000, 50, "Reject"), (75, 55000, 68, "Maybe"),
    # A confirmed below-floor ceiling stays below the floor, even within 5%.
    (96, 54080, 54, "Reject"), (96, 52250, 54, "Reject"), (96, 52249, 54, "Reject"),
])
def test_pay_floor(score: int, pay: int, expected_score: int, decision: str) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    result = judgment(base_score=score, pay=annual(pay, pay))
    fields = finalize(result, job, job)
    assert (fields.score, fields.decision) == (expected_score, decision)
    assert ("below the $55,000" in fields.notes) == (pay < 55000)


@pytest.mark.parametrize(("unit", "amount", "hours", "expected"), [
    ("hourly", 29, 36, 54), ("hourly", 29, 40, 78), ("hourly", 29, None, 76),
    ("hourly", 26, None, 65), ("hourly", 26, 40, 54), ("hourly", 19, None, 54),
    ("hourly", 37, None, 82), ("hourly", 2, None, 75), ("unknown", 23.25, None, 54), ("unknown", 26, None, 67),
    ("unknown", 30, None, 75), ("unknown", 23.25, 46, 75),
    ("biweekly", 2914, None, 82), ("semimonthly", 2500, None, 78),
    ("hourly", 25, 43, 75), ("weekly", 1000, None, 54), ("monthly", 3900, None, 54), ("monthly", 5000, None, 78),
])
def test_paid_hours_and_periods(unit: str, amount: float, hours: float | None, expected: int) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    pay = Pay.model_validate({"minimum": amount, "maximum": amount, "currency": "CAD", "unit": unit,
                              "weekly_hours": hours, "max_weekly_hours": None,
                              "scheduled_raise_to": None, "negotiable": False})
    fields = finalize(judgment(pay=pay), job, job)
    assert fields.score == expected
    if unit == "hourly" and hours is None and amount >= 26:
        assert "paid hours" in fields.notes


@pytest.mark.parametrize(("rate", "hours", "maximum", "cap"), [
    (30, 30, 40, 74), (30, 30, 35, 54), (38.04, 30, 40, 100), (37, 35, None, 100),
    (26.50, None, None, 74), (26.50, 40, None, 100), (26.50, 37.5, None, 54),
])
def test_hours_screen_at_the_high_end_but_rank_at_the_low_end(
    rate: float, hours: float | None, maximum: float | None, cap: int,
) -> None:
    pay = annual(rate, rate).model_copy(update={"unit": "hourly", "weekly_hours": hours,
                                               "max_weekly_hours": maximum})
    points, limit, note = pay_adjustment(pay, False)
    base = rate * (hours or 37.5) * 52
    assert points == pytest.approx(pay_adjustment(annual(base, base), False)[0])
    assert limit == cap
    if cap == 74:
        assert "verify paid hours" in note


def test_hours_require_an_ordered_range() -> None:
    with pytest.raises(ValidationError):
        Pay.model_validate({**annual(30, 30).model_dump(), "unit": "hourly",
                            "weekly_hours": 40, "max_weekly_hours": 35})


@pytest.mark.parametrize(("hours", "cap"), [(35, 54), (40, 74)])
def test_up_to_hours_are_a_ceiling_and_never_a_guarantee(hours: int, cap: int) -> None:
    pay = Pay.model_validate({**annual(30, 30).model_dump(), "unit": "hourly", "max_weekly_hours": hours})
    assert pay_adjustment(pay, False)[1] == cap


def test_midpoint_explains_the_hours_used() -> None:
    pay = annual(28, 31).model_copy(update={"unit": "hourly", "weekly_hours": 35, "max_weekly_hours": 40})
    _, cap, note = pay_adjustment(pay, False)
    assert cap == 74 and "at 35 h/week" in note


@pytest.mark.parametrize(("low", "high", "cap"), [
    (44800, 56000, 74), (35000, 59000, 74), (49999, 60000, 74), (50000, 60000, 100), (52438, 78657, 100),
])
def test_only_the_upper_part_of_the_range_clears_the_floor(low: int, high: int, cap: int) -> None:
    _, limit, note = pay_adjustment(annual(low, high), False)
    assert limit == cap and ("midpoint" in note) == (cap == 74)


@pytest.mark.parametrize(("low", "high", "expected"), [
    (59900, 59900, 77), (60000, 60000, 78), (60000, None, 78), (65000, 80000, 81),
    (50000, 80000, 78), (None, 80000, 75), (None, 54999, 54), (54000, None, 67),
    (52250, None, 66), (52249, None, 54), (55000, None, 75),
])
def test_bounds(low: float | None, high: float | None, expected: int) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    pay = annual(low, high)
    assert finalize(judgment(pay=pay), job, job).score == expected


@pytest.mark.parametrize(("low", "high", "points"), [
    (None, None, -2.5), (None, 95000, -2.5), (55000, 55000, -2.5), (59900, 59900, -0.05),
    (60000, 60000, 0), (60750, None, 0.25), (84000, None, 4), (95000, 95000, 4),
    (50000, 62000, -3), (50000, 64999, -2.5 - 1 / 6000),
    (50000, 65000, -2.5), (53000, 83000, 1), (53000, 125000, 1),
])
def test_pay_curve_never_caps_a_viable_range(low: float | None, high: float | None, points: float) -> None:
    adjustment, cap, _ = pay_adjustment(annual(low, high), False)
    assert adjustment == pytest.approx(points) and cap == 100


@pytest.mark.parametrize(("fit", "low", "high", "term", "growth", "expected"), [
    (88, 50000, 62000, "unknown", True, 82), (84, 60000, 60000, "unknown", False, 75),
    (83, 44800, 56000, "unknown", True, 69), (83, 60000, 60000, "unknown", False, 75),
    (83, 59999, 59999, "unknown", False, 74), (85, 60000, 60000, "unknown", True, 84),
    (85, 75000, 75000, "unknown", False, 80), (80, 85000, 85000, "permanent", False, 77),
    (95, 55000, 55000, "permanent", False, 78), (84, 60000, 60000, "short", False, 61),
    (100, 85000, 85000, "short", True, 74), (55, 35000, 59000, "short", False, 55),
    (54, 95000, 95000, "permanent", True, 54), (66, 95000, 95000, "permanent", True, 74),
    (67, 95000, 95000, "permanent", True, 75), (100, 95000, 95000, "permanent", True, 95),
])
def test_score_boundaries(fit: int, low: int, high: int, term: str, growth: bool, expected: int) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    result = judgment(base_score=fit, pay=annual(low, high), term=term,
                      career={"value": "step_up" if growth else "lateral", "evidence": "Corrective actions"})
    fields = finalize(result, job, job)
    assert fields.score == expected
    assert fields.decision == ("Recommend" if expected >= 75 else "Maybe" if expected >= 55 else "Reject")
    if low < 55000 <= high:
        assert "confirm at least $55,000" in fields.notes.lower()


def test_career_value_needs_evidence() -> None:
    with pytest.raises(ValidationError):
        judgment(career={"value": "step_up", "evidence": " "})


def test_career_value_orders_equal_fits_and_a_detour_is_never_recommended() -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    results = [finalize(judgment(career={"value": value, "evidence": "Main duties"}, pay=annual(90000, 90000)), job, job)
               for value in ("detour", "lateral", "useful", "step_up")]
    assert [(r.score, r.decision) for r in results] == [
        (74, "Maybe"), (82, "Recommend"), (85, "Recommend"), (90, "Recommend")]


def test_attainable_step_up_is_recommended_and_an_unqualified_one_is_not() -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    step_up = {"value": "step_up", "evidence": "Clean-room processing"}
    attainable = finalize(judgment(base_score=80, ceiling=84, career=step_up), job, job)
    unqualified = finalize(judgment(base_score=74, ceiling=74, career=step_up), job, job)
    assert attainable.decision == "Recommend" and unqualified.decision == "Maybe"
    # Career value can't make up for a job she isn't qualified for yet.
    lateral = finalize(judgment(base_score=74, ceiling=74), job, job)
    assert unqualified.score == lateral.score


def test_a_better_fit_never_scores_lower() -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    for value in ("detour", "lateral", "useful", "step_up"):
        scores = [finalize(judgment(base_score=fit, ceiling=74 if fit <= 74 else 84,
                                    career={"value": value, "evidence": "Main duties"}), job, job).score
                  for fit in range(55, 85)]
        assert scores == sorted(scores)


def test_schedule_is_noted_without_changing_the_score() -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    nights = finalize(judgment(schedule="12-hour rotating day and night shifts."), job, job)
    assert "12-hour rotating day and night shifts" in nights.notes
    assert nights.score == finalize(judgment(), job, job).score


@pytest.mark.parametrize("reason", [
    "Three years required, she has one", "Independent audit experience required but absent",
    "The employer lists both daytime and fixed overnight schedules",
])
def test_verification_limits_even_a_strong_match_and_explains_why(reason: str) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    result = judgment(base_score=98, pay=annual(90000, 90000), verification=reason)
    fields = finalize(result, job, job)
    assert fields.score == 74 and reason in fields.notes
    assert finalize(judgment(base_score=50, verification=reason), job, job).score == 50


def test_verification_requires_evidence() -> None:
    with pytest.raises(ValidationError):
        judgment(verification=" ")


def test_conflicting_hourly_ranges_both_fail_even_at_the_highest_rate() -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    lower = annual(17.60, 19).model_copy(update={"unit": "hourly"})
    higher = annual(19, 20).model_copy(update={"unit": "hourly"})
    for primary, other in [(lower, higher), (higher, lower)]:
        fields = finalize(judgment(pay=primary, conflicting_pay=[other]), job, job)
        assert fields.score == 54 and "$41,600/year at 40 h/week" in fields.notes


@pytest.mark.parametrize("alternative", [
    annual(64000, 64000).model_copy(update={"currency": None}),
    annual(55000, 55000), annual(53000, None), annual(48000, 48000).model_copy(update={"scheduled_raise_to": 56000}),
    annual(26, 26).model_copy(update={"unit": "hourly"}), annual(5000, 5000).model_copy(update={"unit": "monthly"}),
])
def test_viable_conflicting_offer_or_exception_requires_verification(alternative: Pay) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    result = judgment(pay=annual(54999, 54999), conflicting_pay=[alternative])
    fields = finalize(result, job, job)
    assert fields.score == 67 and "verify conflicting base pay" in fields.notes.lower()


def test_conflicting_high_salaries_cannot_promote_a_job() -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    for fit, expected in [(80, 63), (98, 72)]:
        result = judgment(base_score=fit, pay=annual(80000, 80000), conflicting_pay=[annual(95000, 95000)])
        assert finalize(result, job, job).score == expected


@pytest.mark.parametrize(("base", "ceiling", "expected"), [
    (90, 100, 88), (95, 100, 90), (81, 100, 83), (78, 79, 82), (90, 74, 72),
    (74, 100, 80), (72, 100, 79), (52, 100, 52), (92, 54, 54),
])
def test_preferences_use_fit_after_the_qualification_ceiling(base: int, ceiling: int, expected: int) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    result = judgment(base_score=base, ceiling=ceiling, term="permanent", pay=annual(65000, 65000),
                      career={"value": "step_up", "evidence": "Maintains the HACCP plan"})
    assert finalize(result, job, job).score == expected


@pytest.mark.parametrize(("raise_to", "score"), [(None, 54), (54000, 54), (56000, 64)])
def test_start_below_floor_needs_a_documented_raise(raise_to: float | None, score: int) -> None:
    _, [job] = read_jobs(Worksheet([record(Salary="Employer: from 49,000 CAD yearly")]).rows, ReviewReport())
    pay = Pay(minimum=49000, maximum=None, scheduled_raise_to=raise_to, currency="CAD",
              unit="annual", weekly_hours=None, max_weekly_hours=None, negotiable=True)
    fields = finalize(judgment(pay=pay), job, job)
    assert fields.score == score
    assert ("verify scheduled increase" in fields.notes) == (score >= 55)


def test_a_twelve_month_contract_ranks_like_a_permanent_job_and_a_short_one_does_not() -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    permanent, long, short = (finalize(judgment(term=term), job, job) for term in ("permanent", "long", "short"))
    assert permanent.score == long.score > 74 >= short.score


@pytest.mark.parametrize(("maximum", "expected"), [(1611.47, 75), (14999, 75), (15000, 54)])
def test_implausible_annual_pay_is_treated_as_unknown(maximum: float, expected: int) -> None:
    # Job Bank listed weekly pay ("$1,362.39 to $1,611.47 annually"); Codex reported it as annual.
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    pay = annual(1362.39, maximum)
    fields = finalize(judgment(pay=pay), job, job)
    assert fields.score == expected and ("below the $55,000" in fields.notes) == (expected == 54)


@pytest.mark.parametrize("currency", [None, "USD", "EUR"])
def test_only_cad_affects_ranking(currency: str | None) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    for amount in (49000, 65000):
        pay = annual(amount, amount).model_copy(update={"currency": currency})
        fields = finalize(judgment(pay=pay), job, job)
        assert fields.score == 75 and "Verify base pay" in fields.notes


def test_crossing_range_and_unknown_pay_require_confirmation_without_a_cap() -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    crossing = annual(50000, 60000)
    fields = finalize(judgment(pay=crossing), job, job)
    assert fields.score == 74 and "confirm at least" in fields.notes.lower()
    unknown = Pay(minimum=None, maximum=None, currency=None, unit="unknown", weekly_hours=None, max_weekly_hours=None,
                  scheduled_raise_to=None, negotiable=False)
    _, [full] = read_jobs(Worksheet([record(Description="Test food samples. " * 40)]).rows, ReviewReport())
    assert finalize(judgment(pay=unknown), full, full).score == 75


def test_short_summary_without_pay_is_maybe_and_updates_a_saved_recommendation(tmp_path: Path) -> None:
    summary = "Conduct produce inspections and relay findings to the sales team."
    unknown = Pay(minimum=None, maximum=None, currency=None, unit="unknown", weekly_hours=None, max_weekly_hours=None,
                  scheduled_raise_to=None, negotiable=False)
    sheet = Worksheet([record(Description=summary, Salary="")])
    store = Store(tmp_path / "t.db")
    calls: list[str] = []

    def judge(job: ReviewJob, *args: object) -> Judgment:
        calls.append(job.job_id)
        return judgment(pay=unknown)

    score = HEADERS.index("AI Score")
    with patch("shigoto.review.SUMMARY_CHARS", 0):  # saved before the rule existed
        assert run(store, sheet, judge=judge).recommend == 1
        assert sheet.rows[1][score] == "75"
    report = run(store, sheet, judge=judge)
    assert report.maybe == 1 and sheet.rows[1][score] == "67" and len(calls) == 2
    assert "Only a short summary was available" in sheet.rows[1][HEADERS.index("AI Notes")]
    assert run(store, sheet, judge=judge).reviewed == 0

    # Stated pay is enough evidence, and a rejection stays a rejection.
    _, [job] = read_jobs(Worksheet([record(Description=summary)]).rows, ReviewReport())
    assert finalize(judgment(), job, job).score > 74
    assert finalize(judgment(pay=unknown, base_score=25), job, job).score == 25


def test_hard_blocker_enforced_and_notes_timestamp_are_literal() -> None:
    _, [job] = read_jobs(Worksheet([record(Description="[truncated]")]).rows, ReviewReport())
    result = judgment(blockers=[Blocker(code="software_qa", evidence="Required software test automation")],
                      notes="=This is software testing.")
    fields = finalize(result, job, job)
    assert fields.score == 29 and fields.decision == "Reject" and fields.category == "Other"
    assert fields.notes.startswith("Required software test automation. =This is software testing.")
    assert "information was limited" in fields.notes
    assert timestamp(fields.reviewed_at).utcoffset() is not None and "T" in fields.reviewed_at


@pytest.mark.parametrize("description", ["", "Part of posting [truncated]"])
def test_limited_description_noted(description: str) -> None:
    _, [job] = read_jobs(Worksheet([record(Description=description)]).rows, ReviewReport())
    assert "information was limited" in finalize(judgment(), job, job).notes


def test_confirmed_duplicates_share_score_and_category_but_separate_openings_do_not(tmp_path: Path) -> None:
    sheet = Worksheet([record("short", Description="Test food."), record("complete"),
                       record("night", Description="Different plant, different shift.")])
    calls: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        assert {j.job_id for j in group} == {"short", "complete", "night"}
        calls.append(job.job_id)
        if job.job_id == "night":
            return judgment("night", base_score=78)
        return judgment("complete", duplicate_job_ids=["short"])

    report = run(Store(tmp_path / "t.db"), sheet, judge=judge)
    assert report.reviewed == 3 and len(calls) == 3
    assert sheet.rows[1][HEADERS.index("AI Notes")].startswith("Duplicate of complete.")
    assert sheet.rows[1][HEADERS.index("AI Score")] == sheet.rows[2][HEADERS.index("AI Score")] == "77"
    assert sheet.rows[3][HEADERS.index("AI Score")] == "71"


def test_unknown_duplicate_reference_stays_pending(tmp_path: Path) -> None:
    sheet = Worksheet([record()])
    report = run(Store(tmp_path / "t.db"), sheet, judge=lambda *args: judgment("missing"))
    assert report.pending == 1 and report.failures and not sheet.writes


def test_duplicate_canonical_outside_cap_reuses_the_same_judgment_next_run(tmp_path: Path) -> None:
    sheet = Worksheet([record("complete", **{"Updated At": "2026-10-08T09:00:00-05:00"}),
                       record("short", Description="Test food.")])
    store = Store(tmp_path / "t.db")
    config = ReviewConfig(max_per_run=1)
    first = run(store, sheet, config, judge=lambda *args: judgment("complete", duplicate_job_ids=["short"]))
    assert first.reviewed == 1 and first.pending == 1
    second = run(store, sheet, config, judge=lambda *args: pytest.fail("Canonical judgment was already made"))
    assert second.reviewed == 1 and second.pending == 0
    assert sheet.rows[1][HEADERS.index("AI Score")] == sheet.rows[2][HEADERS.index("AI Score")] == "77"


def test_sheet_reads_are_paced_and_quota_retries_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    delays: list[float] = []
    monkeypatch.setattr(time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(time, "sleep", delays.append)
    sheet = ReviewSheet(cast(gspread.Worksheet, Worksheet([record()])))
    sheet.row_values(1)
    sheet.row_values(2)
    assert delays == [1.2]
    calls = 0

    def blocked() -> list[str]:
        nonlocal calls
        calls += 1
        raise api_error(429)

    with pytest.raises(APIError):
        sheet.read(blocked)
    assert calls == 3 and delays.count(60) == 2


def test_conflicting_duplicate_overlap_publishes_focus_standalone(tmp_path: Path) -> None:
    sheet = Worksheet([record("a", Description="Test food.", **{"Updated At": "2026-10-08T12:00:00-05:00"}),
                       record("c", Description="Another plant.", **{"Updated At": "2026-10-08T11:00:00-05:00"}),
                       record("b")])
    store = Store(tmp_path / "t.db")

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        if job.job_id == "a":
            return judgment("b", duplicate_job_ids=["a"])
        assert job.job_id == "c"
        return judgment("c", duplicate_job_ids=["b"], base_score=79)

    report = run(store, sheet, judge=judge)
    assert report.reviewed == 3 and report.pending == 0 and not report.failures
    scores = {row[HEADERS.index("Job ID")]: row[HEADERS.index("AI Score")] for row in sheet.rows[1:]}
    assert scores == {"a": "77", "b": "77", "c": "72"}
    notes = {row[HEADERS.index("Job ID")]: row[HEADERS.index("AI Notes")] for row in sheet.rows[1:]}
    assert notes["a"].startswith("Duplicate of b.") and not notes["c"].startswith("Duplicate of")
    # The prior group keeps its saved result, and the standalone job is not re-judged.
    saved = {row["job_id"]: Judgment.model_validate_json(row["result"])
             for row in store.conn.execute("SELECT job_id, result FROM ai_results")}
    assert saved["a"].canonical_job_id == saved["b"].canonical_job_id == "b"
    assert saved["c"].canonical_job_id == "c" and saved["c"].duplicate_job_ids == []
    again = run(store, sheet, judge=lambda *args: pytest.fail("Standalone job was already reviewed"))
    assert again.reviewed == 0 and again.pending == 0


def test_score_verification_uses_unformatted_values(tmp_path: Path) -> None:
    class FormattedSheet(Worksheet):
        def row_values(self, row: int, *, value_render_option: ValueRenderOption = ValueRenderOption.formatted) -> list[str]:
            values = super().row_values(row, value_render_option=value_render_option)
            index = HEADERS.index("AI Score")
            if row > 1 and values[index]:
                decimals = 2 if value_render_option == ValueRenderOption.formatted else 1
                values[index] = f"{float(values[index]):.{decimals}f}"
            return values

    report = run(Store(tmp_path / "t.db"), FormattedSheet([record()]), judge=lambda *args: judgment())
    assert report.reviewed == 1 and report.pending == 0 and not report.failures


def test_resort_after_judgment_writes_to_current_job_id(tmp_path: Path) -> None:
    sheet = Worksheet([record("one"), record("two", Company="Other")])

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        sheet.rows[1:] = list(reversed(sheet.rows[1:]))
        return judgment(job.job_id, base_score=88 if job.job_id == "one" else 73)

    report = run(Store(tmp_path / "t.db"), sheet, judge=judge)
    assert report.reviewed == 2 and report.recommend == report.maybe == 1
    for row in sheet.rows[1:]:
        assert row[HEADERS.index("AI Score")] == ("76" if row[HEADERS.index("Job ID")] == "one" else "69")


def test_changed_inputs_are_not_published(tmp_path: Path) -> None:
    sheet = Worksheet([record()])

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        sheet.rows[1][HEADERS.index("Salary")] = "$90,000 CAD/year"
        return judgment()

    report = run(Store(tmp_path / "t.db"), sheet, judge=judge)
    assert report.reviewed == 0 and report.pending == 1 and report.failures and not sheet.writes


def test_blocked_write_retries_one_row_with_exact_fallback_and_records_original_error(tmp_path: Path) -> None:
    sheet = Worksheet([record()])
    error = api_error()
    sheet.errors = [error]
    report = run(Store(tmp_path / "t.db"), sheet, judge=lambda *args: judgment())
    assert report.reviewed == 1 and report.pending == 0 and len(sheet.writes) == 2
    [failure] = report.failures
    assert failure.error == str(error) and failure.original_notes == judgment().notes and failure.retry_succeeded is True
    assert sheet.rows[1][HEADERS.index("AI Notes")] == WITHHELD
    assert sheet.writes[0][:2] == sheet.writes[1][:2]


def test_failed_write_resumes_from_cache_after_restart_without_another_model_call(tmp_path: Path) -> None:
    sheet = Worksheet([record()])
    sheet.errors = [api_error(), api_error()]
    path = tmp_path / "t.db"
    store = Store(path)
    first = run(store, sheet, judge=lambda *args: judgment())
    assert first.reviewed == 0 and first.pending == 1 and first.failures[0].retry_succeeded is False
    assert first.failures[0].retry_error == str(api_error())
    store.close()
    store = Store(path)
    resumed = run(store, sheet, judge=lambda *args: pytest.fail("Cached judgment must be reused"))
    assert resumed.reviewed == 1 and resumed.pending == 0
    assert sheet.rows[1][HEADERS.index("AI Notes")] == judgment().notes


def test_transient_write_retry_keeps_notes(tmp_path: Path) -> None:
    sheet = Worksheet([record()])
    sheet.errors = [api_error(429)]
    report = run(Store(tmp_path / "t.db"), sheet, judge=lambda *args: judgment())
    assert report.reviewed == 1 and sheet.writes[0] == sheet.writes[1]


def test_codex_overlaps_five_groups_and_reuses_the_first_twin(tmp_path: Path) -> None:
    sheet = Worksheet([record("z"), record("y"), *(record(name, Company=name) for name in "abcd")])
    started = Barrier(5, timeout=5)
    calls: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        calls.append(job.job_id)
        started.wait()
        return judgment(job.job_id)

    report = run(Store(tmp_path / "t.db"), sheet, judge=judge)
    assert sorted(calls) == list("aabbccddzz")
    assert (report.reviewed, report.skipped, report.pending) == (6, 1, 0)
    assert [write[0]["range"] for write in sheet.writes] == ["M2", "M3", "M7", "M6", "M5", "M4"]


def test_outage_during_lookup_blocks_the_next_submission(tmp_path: Path) -> None:
    sheet = Worksheet([record("b"), record("a", Company="Another")])
    first: Future[Judgment] = Future()

    def lookup(job: ReviewJob) -> None:
        if job.job_id == "a":
            first.set_exception(ReviewerUnavailable("usage limit reached"))

    with patch("shigoto.review.rule_judgment", lookup), patch(
        "shigoto.review.ThreadPoolExecutor.submit", return_value=first
    ) as submit:
        report = run(Store(tmp_path / "t.db"), sheet)
    submit.assert_called_once()
    assert report.pending == 2 and [failure.job_id for failure in report.failures] == ["b"]


def test_usage_limit_drains_inflight_calls_without_starting_more(tmp_path: Path) -> None:
    sheet = Worksheet([record(name, Company="f" if name == "a" else name, Description=name)
                       for name in "abcdef"])
    started = Barrier(5, timeout=5)
    calls: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        calls.append(job.job_id)
        started.wait()
        if job.job_id == "f":
            raise ReviewerUnavailable("usage limit reached")
        return judgment(job.job_id, base_score=60)

    report = run(Store(tmp_path / "t.db"), sheet, judge=judge)
    assert sorted(calls) == list("bcdef")
    assert (report.reviewed, report.pending, len(report.failures)) == (4, 2, 1)


def test_reviewer_unavailable_stops_calls_but_publishes_prior_results(tmp_path: Path) -> None:
    sheet = Worksheet([record(name, Description=f"Opening {name}.") for name in ("three", "two", "one")])
    calls: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        calls.append(job.job_id)
        if job.job_id == "two":
            raise ReviewerUnavailable("usage limit reached")
        return judgment(job.job_id, base_score=60)

    report = run(Store(tmp_path / "t.db"), sheet, judge=judge)
    assert calls == ["two"] and report.reviewed == 0 and report.pending == 3
    # Make the first selected job succeed, then hit the limit on the next one.
    sheet.rows[1][HEADERS.index("Updated At")] = "2026-10-08T11:00:00-05:00"
    calls.clear()
    report = run(Store(tmp_path / "t.db"), sheet, judge=judge)
    assert calls == ["three", "two"] and report.reviewed == 1 and report.pending == 2


def test_dry_run_shows_results_without_writes_or_cache_changes(tmp_path: Path) -> None:
    sheet = Worksheet([record()])
    store = Store(tmp_path / "t.db")
    report = run(store, sheet, dry_run=True, judge=lambda *args: judgment())
    assert report.reviewed == 0 and report.pending == 1 and report.previews["one"].score == 77
    assert not sheet.writes and store.conn.execute("SELECT count(*) FROM ai_results").fetchone()[0] == 0


def test_interrupted_sheet_rebuild_blocks_review(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.backup_reviews([], {}, "now")
    with pytest.raises(RuntimeError, match="interrupted Sheet sync"):
        run(store, Worksheet([record()]))


LEAKS = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "HTTPS_PROXY", "SHIGOTO_PROXY",
         "GOOGLE_APPLICATION_CREDENTIALS", "T3_ACP_MCP_NODE"]


def test_claude_process_uses_subscription_token_schema_and_no_inherited_credentials(
        monkeypatch: pytest.MonkeyPatch) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    for name in LEAKS:
        monkeypatch.setenv(name, "must-not-inherit")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "subscription-token")

    def execute(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        env = cast(dict[str, str], kwargs["env"])
        assert not set(env) & set(LEAKS) and env["CLAUDE_CODE_OAUTH_TOKEN"] == "subscription-token"
        assert command[:2] == ["claude", "-p"] and "--bare" not in command
        assert command[command.index("--tools") + 1] == "" and "--strict-mcp-config" in command
        assert command[command.index("--setting-sources") + 1] == "" and "--no-session-persistence" in command
        assert command[command.index("--system-prompt") + 1] == PROMPT
        assert job.values["Description"] in str(kwargs["input"])
        schema = json.loads(command[command.index("--json-schema") + 1])
        assert schema["additionalProperties"] is False and set(schema["required"]) == set(schema["properties"])
        output = {"type": "result", "is_error": False, "structured_output": judgment().model_dump()}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(output), stderr="")

    monkeypatch.setattr(subprocess, "run", execute)
    assert run_claude(job, [job], ReviewConfig()).base_score == 89


@pytest.mark.parametrize("result", ["invalid", "absent", "error", "exit", "garbled", "timeout", "no_token"])
def test_claude_process_failures_never_become_judgments(monkeypatch: pytest.MonkeyPatch, result: str) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "" if result == "no_token" else "subscription-token")

    def execute(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if result == "timeout":
            raise subprocess.TimeoutExpired(command, 1)
        output = {"invalid": {"is_error": False, "structured_output": {"base_score": 999}},
                  "absent": {"is_error": False}, "error": {"is_error": True, "result": "usage limit reached"},
                  "exit": {"is_error": True, "result": "Not logged in"}}.get(result)
        stdout = "not json" if result == "garbled" else json.dumps(output)
        return subprocess.CompletedProcess(command, 1 if result == "exit" else 0, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", execute)
    with pytest.raises((ValueError, ReviewerUnavailable)):
        run_claude(job, [job], ReviewConfig())


def test_codex_process_uses_stdin_schema_chatgpt_and_no_inherited_credentials(tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    leaks = [*LEAKS, "OPENAI_API_KEY", "CODEX_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"]
    for name in leaks:
        monkeypatch.setenv(name, "must-not-inherit")

    def execute(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        env = cast(dict[str, str], kwargs["env"])
        assert not set(env) & set(leaks) and env["CODEX_HOME"] == str(tmp_path / "codex")
        assert command[:2] == ["codex", "exec"] and command[-1] == "-"
        assert "--ignore-user-config" in command and "--ephemeral" in command
        assert 'forced_login_method="chatgpt"' in command and "features.shell_tool=false" in command
        assert "features.unified_exec=false" in command and "--no-subagents" in command
        assert job.values["Description"] in str(kwargs["input"])
        schema = json.loads(Path(command[command.index("--output-schema") + 1]).read_text())
        assert schema["additionalProperties"] is False and set(schema["required"]) == set(schema["properties"])
        Path(command[command.index("-o") + 1]).write_text(judgment().model_dump_json())
        return subprocess.CompletedProcess(command, 0, stderr="")

    monkeypatch.setattr(subprocess, "run", execute)
    assert run_codex(job, [job], ReviewConfig(codex_home=tmp_path / "codex")).base_score == 89


@pytest.mark.parametrize("result", ["invalid", "absent", "exit", "timeout"])
def test_codex_process_failures_never_become_judgments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                       result: str) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())

    def execute(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if result == "timeout":
            raise subprocess.TimeoutExpired(command, 1)
        if result == "invalid":
            Path(command[command.index("-o") + 1]).write_text('{"base_score": 999}')
        return subprocess.CompletedProcess(command, 1 if result == "exit" else 0, stderr="needs login")

    monkeypatch.setattr(subprocess, "run", execute)
    with pytest.raises((ValueError, ReviewerUnavailable)):
        run_codex(job, [job], ReviewConfig(codex_home=tmp_path / "codex"))


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_review_runs_the_configured_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "subscription-token")
    commands: list[str] = []

    def execute(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command[0])
        if command[0] == "codex":
            Path(command[command.index("-o") + 1]).write_text(judgment().model_dump_json())
            return subprocess.CompletedProcess(command, 0, stderr="")
        output = {"is_error": False, "structured_output": judgment().model_dump()}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(output), stderr="")

    monkeypatch.setattr(subprocess, "run", execute)
    config = ReviewConfig.model_validate({"provider": provider, "codex_home": tmp_path / "codex"})
    report = review_rows(Store(tmp_path / "t.db"), cast(gspread.Worksheet, Worksheet([record()])), config)
    assert report.reviewed == 1 and commands == [provider, provider]


def test_codex_rejects_claude_only_effort() -> None:
    with pytest.raises(ValueError):
        ReviewConfig.model_validate({"provider": "codex", "reasoning_effort": "max"})
    ReviewConfig.model_validate({"provider": "claude", "model": "claude-sonnet-5-5", "reasoning_effort": "max"})


def test_strict_result_rejects_extra_fields_and_string_scores() -> None:
    data = judgment().model_dump()
    data["base_score"] = "89"
    with pytest.raises(ValidationError):
        Judgment.model_validate(data)
    with pytest.raises(ValidationError):
        judgment(unexpected="field")


@pytest.mark.parametrize(("score", "expected", "decision"), [(89, 67, "Maybe"), (60, 55, "Maybe"), (50, 50, "Reject")])
def test_negotiable_pay_caps_at_maybe(score: int, expected: int, decision: str) -> None:
    _, [job] = read_jobs(Worksheet([record(Description="Pay depends on experience.")]).rows, ReviewReport())
    pay = annual(54000, 54000, negotiable=True)
    fields = finalize(judgment(base_score=score, pay=pay), job, job)
    assert (fields.score, fields.decision) == (expected, decision)
    assert ("verify offer" in fields.notes) == (decision == "Maybe")


@pytest.mark.parametrize("code", ["too_far", "off_hours_shift", "casual_role", "internal_only"])
@pytest.mark.parametrize("negotiable", [False, True])
def test_new_blockers_cap_after_pay(code: str, negotiable: bool) -> None:
    _, [job] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    blocker = Blocker.model_validate({"code": code, "evidence": "Explicit condition in the posting"})
    pay = annual(50000, 50000, negotiable=negotiable)
    fields = finalize(judgment(blockers=[blocker], pay=pay), job, job)
    assert fields.score == 29 and fields.decision == "Reject"


@pytest.mark.parametrize("value", [None, "true", 1])
def test_negotiable_is_required_and_strict(value: object) -> None:
    data = judgment().pay.model_dump()
    if value is None:
        del data["negotiable"]
    else:
        data["negotiable"] = value
    with pytest.raises(ValidationError):
        Pay.model_validate(data)


@pytest.mark.parametrize(("limit", "expected"), [(None, 1), (45, 45), (1, 1)])
def test_explicit_limit_overrides_config(tmp_path: Path, limit: int | None, expected: int) -> None:
    sheet = Worksheet([record(str(i)) for i in range(45)])
    report = review_rows(Store(tmp_path / "t.db"), cast(gspread.Worksheet, sheet), ReviewConfig(max_per_run=1),
                         limit=limit, judge=lambda job, group, config: judgment(job.job_id))
    assert report.reviewed == expected and report.pending == 45 - expected


def test_review_config_allows_batches_above_forty() -> None:
    assert ReviewConfig(max_per_run=100).max_per_run == 100
    with pytest.raises(ValidationError):
        ReviewConfig(max_per_run=0)



def test_blank_description_is_never_reviewed(tmp_path: Path) -> None:
    sheet = Worksheet([record("blank", Description="  "), record("described")])
    judged: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        judged.append(job.job_id)
        return judgment(job.job_id)

    report = run(Store(tmp_path / "t.db"), sheet, judge=judge)
    assert judged == ["described", "described"] and report.pending == 0


def add_row(sheet: Worksheet, values: dict[str, str]) -> None:
    sheet.rows.append([values.get(name, "") for name in HEADERS])


def test_duplicate_changing_or_closing_leaves_reviewed_jobs_alone(tmp_path: Path) -> None:
    sheet = Worksheet([record("one", Description="Plant one."), record("two", Description="Plant two.")])
    store = Store(tmp_path / "t.db")
    judged: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        judged.append(job.job_id)
        return judgment(job.job_id)

    assert run(store, sheet, judge=judge).reviewed == 2
    judged.clear()
    # Dynacare's 27-posting group re-judged its unchanged members on each new posting and closure.
    add_row(sheet, record("three", Description="Plant three."))
    report = run(store, sheet, judge=judge)
    assert judged == ["three", "three"] and report.reviewed == 1 and report.pending == 0
    judged.clear()
    sheet.rows[3][HEADERS.index("Status")] = "Closed"
    report = run(store, sheet, judge=judge)
    assert not judged and report.reviewed == 0 and report.pending == 0


def test_unpublished_result_stays_pending_and_resumes_from_cache(tmp_path: Path) -> None:
    sheet = Worksheet([record()])
    store = Store(tmp_path / "t.db")
    sheet.errors = [api_error(), api_error()]
    calls: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        calls.append(job.job_id)
        return judgment()

    assert run(store, sheet, judge=judge).pending == 1
    assert run(store, sheet, judge=judge).reviewed == 1
    assert calls == ["one", "one"]


def test_result_published_before_the_latest_content_stays_pending(tmp_path: Path) -> None:
    # The run wrote the Sheet and died before SQLite: the older published result can't stand in for it.
    sheet = Worksheet([record()])
    store = Store(tmp_path / "t.db")
    run(store, sheet, judge=lambda *args: judgment())
    sheet.rows[1][HEADERS.index("Updated At")] = "2099-01-01T00:00:00-05:00"
    sheet.rows[1][HEADERS.index("AI Reviewed At")] = "2099-01-02T00:00:00-05:00"
    _, [job] = read_jobs(sheet.rows, ReviewReport())
    assert review_reason(store, job, policy_hash(ReviewConfig()))


def test_skip_resumed_from_cache_still_counts_as_skipped(tmp_path: Path) -> None:
    sheet = Worksheet([record(Description="Status: Casual", Type="")])
    store = Store(tmp_path / "t.db")
    sheet.errors = [api_error(), api_error()]
    assert run(store, sheet).skipped == 0
    report = run(store, sheet)
    assert (report.reviewed, report.skipped) == (1, 1)


def test_codex_negotiable_flag_needs_wording_in_the_posting() -> None:
    # ALS and Dynacare postings came back negotiable with nothing about pay being open.
    pay = annual(54000, 54000, negotiable=True)
    _, [plain] = read_jobs(Worksheet([record()]).rows, ReviewReport())
    fields = finalize(judgment(pay=pay), plain, plain)
    assert (fields.score, fields.decision) == (54, "Reject") and "negotiable" not in fields.notes
    _, [salary] = read_jobs(Worksheet([record(Salary="$54,000 yearly (to be negotiated)")]).rows, ReviewReport())
    assert finalize(judgment(pay=pay), salary, salary).score == 67
    assert finalize(judgment(pay=pay), salary, plain).score == 54
    _, [negotiation] = read_jobs(Worksheet([record(Description="Salary is open to negotiation.")]).rows, ReviewReport())
    assert finalize(judgment(pay=pay), negotiation, negotiation).score == 67
    _, [closed] = read_jobs(Worksheet([record(Description="Salary is not negotiable.")]).rows, ReviewReport())
    assert finalize(judgment(pay=pay), closed, closed).score == 54


@pytest.mark.parametrize("salary", ["Estimate: 48,000 CAD yearly", "21 CAD hourly", "50,000 - 53,000 CAD yearly"])
def test_estimated_or_legacy_pay_cannot_override_the_employer(salary: str) -> None:
    _, [job] = read_jobs(Worksheet([record(Salary=salary, Description="Salary is $62,000.")]).rows, ReviewReport())
    assert rule_judgment(job) is None
    data = json.loads(job_data(job, [job]))["jobs"][0]
    assert data["Salary"] == "" and data["Description"] == "Salary is $62,000."


def skip_for(**changes: str) -> Judgment | None:
    _, [job] = read_jobs(Worksheet([record(**changes)]).rows, ReviewReport())
    return rule_judgment(job)


@pytest.mark.parametrize("salary", [
    "Employer: 54,999 CAD yearly", "Employer: up to 54,000 CAD yearly", "Employer: 19 CAD hourly",
    "Employer: from 54,000 CAD yearly", "Employer: 54,000 yearly (currency unknown)",
])
def test_salary_alone_never_skips_review(salary: str) -> None:
    assert skip_for(Salary=salary) is None


@pytest.mark.parametrize(("description", "kind", "skipped"), [
    ("Status: Casual", "", True), ("Employment Type:** Casual", "", True), ("Status:\nPart Time", "", True),
    ("This is a casual position.", "", True), ("Position Type: Part Time", "", True),
    ("Part-time or full-time position.", "", False), ("Status: Casual", "fulltime", False),
    ("Status: Casual, moving to full time.", "", False), ("Casual dress code for this position.", "", False),
    ("No on-call duties for this position.", "", False),
    ("Status: On-call every fourth weekend in addition to 40 regular hours per week.", "", False),
    ("This position is not a part-time role.", "", False),
])
def test_casual_wording_skips_codex(description: str, kind: str, skipped: bool) -> None:
    result = skip_for(Description=description, Type=kind)
    assert (result is not None) == skipped
    if result:
        assert [blocker.code for blocker in result.blockers] == ["casual_role"]


def test_skipped_jobs_publish_a_reject_without_calling_codex(tmp_path: Path) -> None:
    sheet = Worksheet([record("casual", Title="Lab Assistant", Description="Status: Casual", Type=""),
                       record("fit", Title="Lab Technician")])
    store = Store(tmp_path / "t.db")
    judged: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        judged.append(job.job_id)
        return judgment(job.job_id)

    report = run(store, sheet, judge=judge)
    assert judged == ["fit", "fit"]
    assert (report.reviewed, report.skipped, report.reject, report.recommend, report.pending) == (2, 1, 1, 1, 0)
    assert report.stats()["ai_skipped"] == 1
    rows = {row[HEADERS.index("Job ID")]: row for row in sheet.rows[1:]}
    assert rows["casual"][HEADERS.index("AI Notes")] == 'Skipped AI review: the posting says "Status: Casual".'
    judged.clear()
    assert run(store, sheet, judge=judge).reviewed == 0 and not judged


def test_skip_and_codex_coexist_in_one_duplicate_group(tmp_path: Path) -> None:
    # The casual row is newest, so it is skipped before the full-time opening is judged.
    sheet = Worksheet([record("casual", Description="Status: Casual", Type="", **{"Updated At": "2026-10-09T10:00:00-05:00"}),
                       record("blank", Salary="")])
    store = Store(tmp_path / "t.db")
    report = run(store, sheet, judge=lambda job, *rest: judgment(job.job_id, duplicate_job_ids=["casual"]))
    assert (report.reviewed, report.skipped, report.failures) == (2, 1, [])


def test_dry_run_previews_a_skip_without_saving(tmp_path: Path) -> None:
    sheet = Worksheet([record(Description="Status: Casual", Type="")])
    store = Store(tmp_path / "t.db")
    report = run(store, sheet, dry_run=True)
    assert report.previews["one"].decision == "Reject" and not sheet.writes
    assert store.conn.execute("SELECT count(*) FROM ai_results").fetchone()[0] == 0


def test_identical_repost_reuses_its_twins_judgment_without_codex(tmp_path: Path) -> None:
    sheet = Worksheet([record("old")])
    store = Store(tmp_path / "t.db")
    judged: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        judged.append(job.job_id)
        return judgment(job.job_id, base_score=91)

    run(store, sheet, judge=judge)
    # A repost under a new ID joins the group and changes its fingerprint; the twin's result still stands.
    add_row(sheet, record("repost", **{"Updated At": "2026-10-09T10:00:00-05:00"}))
    report = run(store, sheet, judge=judge)
    assert judged == ["old", "old"] and (report.reviewed, report.skipped, report.pending) == (1, 1, 0)
    rows = {row[HEADERS.index("Job ID")]: row for row in sheet.rows[1:]}
    assert rows["repost"][HEADERS.index("AI Score")] == rows["old"][HEADERS.index("AI Score")] == "78"
    assert rows["repost"][HEADERS.index("AI Notes")] == rows["old"][HEADERS.index("AI Notes")]
    saved = Judgment.model_validate_json(store.conn.execute(
        "SELECT result FROM ai_results WHERE job_id='repost'").fetchone()["result"])
    assert (saved.canonical_job_id, saved.duplicate_job_ids) == ("repost", [])


def test_identical_new_postings_in_one_run_share_one_confirmed_recommendation(tmp_path: Path) -> None:
    sheet = Worksheet([record("one"), record("two")])
    judged: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        judged.append(job.job_id)
        return judgment(job.job_id)

    report = run(Store(tmp_path / "t.db"), sheet, judge=judge)
    assert len(judged) == 2 and (report.reviewed, report.skipped) == (2, 1)


@pytest.mark.parametrize("change", [{"Salary": "$70,000 CAD/year"}, {"Description": "Test dairy samples."},
                                    {"Location": "Mississauga"}])
def test_any_changed_field_still_goes_to_codex(tmp_path: Path, change: dict[str, str]) -> None:
    sheet = Worksheet([record("old")])
    store = Store(tmp_path / "t.db")
    judged: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        judged.append(job.job_id)
        return judgment(job.job_id)

    run(store, sheet, judge=judge)
    add_row(sheet, record("new", **change))
    run(store, sheet, judge=judge)
    assert judged == ["old", "old", "new", "new"]


def test_twin_judged_under_another_policy_is_not_reused(tmp_path: Path) -> None:
    sheet = Worksheet([record("old")])
    store = Store(tmp_path / "t.db")
    run(store, sheet, judge=lambda job, *rest: judgment(job.job_id))
    add_row(sheet, record("repost"))
    judged: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        judged.append(job.job_id)
        return judgment(job.job_id)

    run(store, sheet, ReviewConfig(reasoning_effort="high"), judge=judge)
    assert judged == ["repost", "repost"]


def test_twin_result_older_than_its_content_is_not_reused(tmp_path: Path) -> None:
    sheet = Worksheet([record("old")])
    store = Store(tmp_path / "t.db")
    run(store, sheet, judge=lambda job, *rest: judgment(job.job_id))
    # The twin's content changed after its review: its own result is stale, so the repost goes to Codex.
    sheet.rows[1][HEADERS.index("Updated At")] = "2099-01-01T00:00:00-05:00"
    add_row(sheet, record("repost", **{"Updated At": "2099-01-01T00:00:00-05:00"}))
    judged: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        judged.append(job.job_id)
        return judgment(job.job_id)

    run(store, sheet, ReviewConfig(max_per_run=1), judge=judge)
    assert len(judged) == 2


def test_twin_published_as_a_duplicate_is_not_reused(tmp_path: Path) -> None:
    # The twin's score came from its canonical's text, which a standalone copy can't see.
    sheet = Worksheet([record("twin", **{"Updated At": "2026-10-09T10:00:00-05:00"}),
                       record("complete", Description="Test food samples and maintain QC records. Pay negotiable.")])
    store = Store(tmp_path / "t.db")
    run(store, sheet, judge=lambda job, *rest: judgment("complete", duplicate_job_ids=["twin"]))
    add_row(sheet, record("repost", **{"Updated At": "2026-10-10T10:00:00-05:00"}))
    judged: list[str] = []

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        judged.append(job.job_id)
        return judgment("complete", duplicate_job_ids=["twin", "repost"])

    run(store, sheet, judge=judge)
    assert judged == ["repost", "repost"]


def test_bulk_publish_follows_resort_and_respects_new_skip(tmp_path: Path) -> None:
    sheet = Worksheet([record(str(i), Company=str(i)) for i in range(12)], HEADERS + ["Application Status"])
    store = Store(tmp_path / "t.db")

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        if job.job_id == "0" and sheet.rows[1][HEADERS.index("Job ID")] == "0":
            sheet.rows[1][-1] = "Skip"
            sheet.rows[1:] = reversed(sheet.rows[1:])
        return judgment(job.job_id, notes="For " + job.job_id)

    report = run(store, sheet, judge=judge)
    assert report.reviewed == 11 and report.pending == 0
    assert not sheet.rows[-1][sheet.rows[0].index("AI Notes")]
    for row in sheet.rows[1:-1]:
        assert row[sheet.rows[0].index("AI Notes")] == "For " + row[sheet.rows[0].index("Job ID")]


def test_bulk_publishes_only_ai_cells_and_resumes_after_uncertain_write(tmp_path: Path) -> None:
    sheet = Worksheet([record(str(i), Company=str(i)) for i in range(12)])
    store = Store(tmp_path / "t.db")
    sheet.errors.append(api_error(500))
    with pytest.raises(APIError):
        run(store, sheet, judge=lambda j, *_: judgment(j.job_id))
    report = run(store, sheet, judge=lambda *_: pytest.fail("lost saved results"))
    assert report.reviewed == 12 and report.pending == 0
    assert [len(write) for write in sheet.writes] == [60, 60]
    assert all(row[sheet.rows[0].index("User Notes")] == "Never change this" for row in sheet.rows[1:])


def test_review_full_sqlite_evidence_for_matching_sheet_revision(tmp_path: Path) -> None:
    from shigoto.sheets import HEADER, job_row

    store = Store(tmp_path / "t.db")
    for number in ("123", "124"):
        store.upsert(Job("indeed", number, "https://indeed.com/" + number, "QA Technician", "Acme", "Toronto",
                         description="Review lab samples. " * 30 + "Salary: $60,000 annually", city="Toronto",
                         apply_url="https://jobs.dayforcehcm.com/en-US/acme/portal/jobs/" + number),
                     "2026-10-08T10:00:00-05:00")
    rows = [dict(zip(HEADER, job_row(j, 50))) for j in store.visible_jobs()]
    sheet = Worksheet(rows, HEADER)

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        assert len(group) == 1 and not job.limited
        assert job.values["Description"].endswith("$60,000 annually")
        return judgment(job.job_id)

    assert run(store, sheet, judge=judge).reviewed == 2
    for row in rows:
        row["Updated At"] = "2026-10-02T10:00:00-05:00"
    assert run(store, Worksheet(rows, HEADER), judge=lambda *_: pytest.fail("stale revision")).reviewed == 0


def test_unlabelled_shift_rate_screens_and_rescores_from_saved_evidence(tmp_path: Path) -> None:
    sheet = Worksheet([record(Salary="Description: 19 - 20.51 CAD",
                              Description="The salary range for this role is $19.00-$20.51 plus shift premiums.")])
    store = Store(tmp_path / "t.db")
    pay = annual(19, 20.51).model_copy(update={"unit": "unknown"})
    with patch("shigoto.review.pay_adjustment", return_value=(-2.5, 100, "verify base pay")):
        assert run(store, sheet, judge=lambda *_: judgment(pay=pay)).recommend == 1
    assert run(store, sheet, judge=lambda *_: pytest.fail("lost saved evidence")).reject == 1
    assert sheet.rows[1][HEADERS.index("AI Score")] == "54"
    notes = sheet.rows[1][HEADERS.index("AI Notes")]
    assert "if hourly" in notes.lower() and "42,661" in notes and "40 h/week" in notes
    assert run(store, sheet, judge=lambda *_: pytest.fail("repeated review")).pending == 0


def test_omitted_bureau_veritas_amount_can_use_explicit_description_rate() -> None:
    _, [job] = read_jobs(Worksheet([record(Salary="Description: 20.51 CAD",
        Description="The salary range for this role is $20.51 plus shift premiums.")]).rows, ReviewReport())
    omitted = annual(None, None).model_copy(update={"unit": "unknown"})
    assert finalize(judgment(pay=omitted), job, job).score == 54


@pytest.mark.parametrize(("salary", "expected"), [
    ("40,000 CAD yearly", 67), ("18 - 21 CAD hourly", 67), ("Estimate: 40,000 CAD yearly", 75),
    ("40,000 - 62,000 CAD yearly", 75), ("Description: 19 - 20.51 CAD", 67),
    ("up to 40,000 CAD yearly", 67), ("3,000 CAD monthly", 67), ("from 40,000 CAD yearly", 75),
])
def test_only_screen_unverified_low_pay_when_employer_pay_missing(salary: str, expected: int) -> None:
    _, [job] = read_jobs(Worksheet([record(Salary=salary, Description="Test food samples. " * 40)]).rows, ReviewReport())
    omitted = annual(None, None).model_copy(update={"unit": "unknown", "currency": None})
    assert finalize(judgment(pay=omitted), job, job).score == expected
    assert finalize(judgment(pay=annual(60000, 60000)), job, job).score == 78



def test_recheck_duplicate_using_canonical_salary(tmp_path: Path) -> None:
    sheet = Worksheet([record("main", Salary="Description: 19 - 20.51 CAD"), record("copy", Salary="")])
    store = Store(tmp_path / "t.db")
    pay = annual(None, None)
    with patch("shigoto.review.resolve_pay", return_value=(-2.5, 100, "verify base pay")):
        assert run(store, sheet, judge=lambda *_: judgment("main", duplicate_job_ids=["copy"], pay=pay)).recommend == 2
    report = run(store, sheet, judge=lambda *_: pytest.fail("lost saved evidence"))
    assert report.maybe == 2 and report.pending == 0
    assert [row[HEADERS.index("AI Score")] for row in sheet.rows[1:]] == ["67", "67"]


def test_legacy_estimate_does_not_limit_score() -> None:
    _, [job] = read_jobs(Worksheet([record(Salary="40,000 CAD yearly",
        Description="Estimated salary: $40,000 per year. " + "Test food samples. " * 40)]).rows, ReviewReport())
    omitted = annual(None, None).model_copy(update={"unit": "unknown", "currency": None})
    assert finalize(judgment(pay=omitted), job, job).score == 75


def test_cached_copy_still_checks_reported_rate_when_canonical_closed(tmp_path: Path) -> None:
    sheet = Worksheet([record("main"), record("copy")])
    store = Store(tmp_path / "t.db")
    pay = annual(19, 20.51).model_copy(update={"unit": "unknown"})
    with patch("shigoto.review.resolve_pay", return_value=(-2.5, 100, "verify base pay")):
        assert run(store, sheet, judge=lambda *_: judgment("main", duplicate_job_ids=["copy"], pay=pay)).recommend == 2
    sheet.rows[1][HEADERS.index("Status")] = "Closed"
    assert run(store, sheet, judge=lambda *_: judgment("copy", pay=pay)).reject == 1


@pytest.mark.parametrize("count", [1, 12])
def test_displayed_salary_survives_review_and_sync_without_becoming_evidence(tmp_path: Path, count: int) -> None:
    from shigoto.sheets import HEADER, job_row, sheet_salaries

    store = Store(tmp_path / "jobs.db")
    raw = "$38.04 hourly"
    for i in range(count):
        store.upsert(Job("jobbank", str(i), f"https://jobbank/{i}", "QA Technician", f"Lab {i}", "Toronto",
                         description="30 to 40 hours per week", salary=raw, city="Toronto"),
                     "2026-10-08T10:00:00-05:00")
    jobs = store.visible_jobs()
    before = sheet_salaries(store, jobs)
    assert set(before.values()) == {"CAD $38.04/hr · hours unknown"}
    sheet = Worksheet([dict(zip(HEADER, job_row(j, 100, salary=before[j.job_id]))) for j in jobs], HEADER)

    def judge(job: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
        assert job.values["Salary"] == raw
        pay = annual(38.04, 38.04).model_copy(update={"unit": "hourly", "weekly_hours": 30, "max_weekly_hours": 40})
        return judgment(job.job_id, pay=pay)

    report = run(store, sheet, judge=judge)
    assert report.reviewed == count and report.pending == 0 and not report.failures
    label = "CAD $38.04/hr · 30–40 h/wk"
    assert all(row[HEADER.index("Salary")] == label for row in sheet.rows[1:])
    assert set(sheet_salaries(store, jobs).values()) == {label}
    assert all(j.salary == raw for j in store.visible_jobs())
    assert run(store, sheet, judge=lambda *_: pytest.fail("display changed review")).pending == 0
    store.set_description(jobs[0].job_id, "New posting", "2099-01-01T10:00:00-05:00")
    assert sheet_salaries(store, store.visible_jobs())[jobs[0].job_id] == before[jobs[0].job_id]


def test_skipped_model_review_keeps_the_employer_quote(tmp_path: Path) -> None:
    from shigoto.sheets import HEADER, job_row, sheet_salaries

    store = Store(tmp_path / "jobs.db")
    store.upsert(Job("indeed", "1", "https://indeed/1", "QA Technician", "Lab", "Toronto",
                     description="Job type: casual", salary="Employer: 32 CAD hourly", city="Toronto"),
                 "2026-10-08T10:00:00-05:00")
    jobs = store.visible_jobs()
    sheet = Worksheet([dict(zip(HEADER, job_row(jobs[0], 100)))], HEADER)
    assert run(store, sheet, judge=lambda *_: pytest.fail("casual")).skipped == 1
    assert sheet.rows[1][HEADER.index("Salary")] == "CAD $32/hr · hours unknown"
    assert sheet_salaries(store, jobs)[jobs[0].job_id] == sheet.rows[1][HEADER.index("Salary")]
