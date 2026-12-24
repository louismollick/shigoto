import json
import sqlite3
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from shigoto.config import City, Config, SheetConfig
from shigoto.db import DIRECT_CHECK_SOURCES, FULL_LISTING_SOURCES, Store
from shigoto.models import Job, Liveness, job_from_json, job_json
from shigoto.pipeline import reprocess


DESCRIPTION = ("Test food samples for microbial contamination, calibrate equipment and report results. "
               "Maintain quality records and support the food safety team. "
               "Conduct routine environmental swabs in the production area and follow up on failed results.")


def job(**kw: object) -> Job:
    base: dict[str, object] = dict(source="indeed", source_id="in-1", url="https://indeed/1",
                                   title="QA Technician", company="Acme", location="Toronto, ON",
                                   city="Toronto", description=DESCRIPTION)
    base.update(kw)
    return Job(**base)  # type: ignore[arg-type]


def test_cross_source_dedupe_and_change_detection(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    url = "https://jobs.dayforcehcm.com/en-US/acme/site/jobs/123"
    assert store.upsert(job(apply_url=url), "t1") == "new"
    assert store.upsert(job(apply_url=url), "t2") == "seen"
    # Same job on LinkedIn without a description: merges, doesn't blank the description.
    assert store.upsert(job(apply_url=url, source="linkedin", source_id="li-9", description="", company="Acme Inc."), "t2") == "seen"
    store.commit()
    [only] = store.visible_jobs()
    assert "linkedin" in only.sources and "indeed" in only.sources
    # Non-primary source can't overwrite; primary source edit is a material change.
    assert store.upsert(job(apply_url=url, source="linkedin", source_id="li-9", description="Different"), "t3") == "seen"
    assert store.upsert(job(description="Test food. Now with nights."), "t3") == "changed"
    store.commit()
    [changed] = store.visible_jobs()
    assert changed.updated_at == "t3" and changed.first_seen == "t1"


@pytest.mark.parametrize("estimate", ["Estimate: 48,000 CAD yearly", "21 CAD hourly"])
def test_secondary_employer_pay_replaces_estimate_and_stays_stable(tmp_path: Path, estimate: str) -> None:
    store = Store(tmp_path / "t.db")
    primary = job(salary=estimate)
    secondary = job(source="linkedin", source_id="li-1", salary="CA$62,000/yr")
    assert store.upsert(primary, "t1") == "new"
    assert store.upsert(secondary, "t2") == "changed"
    assert store.upsert(primary, "t3") == "seen"
    [saved] = store.visible_jobs()
    assert saved.salary == secondary.salary and saved.updated_at == "t2"


def test_conflicting_employer_pay_survives_until_corrected(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    first = job(salary="Employer: 54,000 CAD yearly")
    second = job(source="smartrecruiters", source_id="sr-2", salary="Employer: 62,000 CAD yearly")
    assert store.upsert(first, "t1") == "new"
    assert store.upsert(second, "t2") == "changed"
    assert store.upsert(first, "t3") == "seen"
    assert store.visible_jobs()[0].salary == f"{first.salary} | {second.salary}"
    assert store.upsert(replace(first, salary=second.salary), "t4") == "changed"
    assert store.visible_jobs()[0].salary == second.salary


def test_withdrawn_pay_clears_only_its_source_and_normalizes_raw_spacing(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    first = job(salary="Employer: 54,000 CAD yearly")
    other = job(source="jobbank", source_id="jb-2", salary="$62,000 annually")
    raw = job_json(replace(other, salary="  $62,000   annually "))
    store.upsert(first, "t1")
    store.upsert(other, "t2", raw=raw)
    assert store.visible_jobs()[0].salary == "$62,000 annually | Employer: 54,000 CAD yearly"
    assert store.upsert(replace(other, salary=""), "t3") == "changed"
    assert store.visible_jobs()[0].salary == first.salary
    assert store.upsert(replace(first, salary=""), "t4") == "changed"
    assert store.visible_jobs()[0].salary == ""


def test_detail_pay_survives_search_pay_changes(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source="linkedin", source_id="li-1", description=""), "t1")
    [saved] = store.visible_jobs()
    store.set_description(saved.job_id, DESCRIPTION, "t2", "CA$60,000/yr")
    store.upsert(job(salary="Employer: 65,000 CAD yearly"), "t3")
    assert store.visible_jobs()[0].salary == "CA$60,000/yr | Employer: 65,000 CAD yearly"
    store.upsert(job(salary=""), "t4")
    assert store.visible_jobs()[0].salary == "CA$60,000/yr"


def test_same_source_postings_stay_separate(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    t1, t2 = "2026-10-01T12:00:00+00:00", "2026-10-02T12:00:00+00:00"
    assert store.upsert(job(source="workday", source_id="a", description="Plant A"), t1) == "new"
    assert store.upsert(job(source="workday", source_id="b", description="Plant B"), t1) == "new"
    assert store.upsert(job(source="workday", source_id="a", description="Plant A"), t2) == "seen"
    assert store.upsert(job(source="workday", source_id="b", description="Plant B"), t2) == "seen"
    store.commit()
    assert len(store.visible_jobs()) == 2


def test_description_enrichment_targets(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source="linkedin", source_id="li-5", description=""), "t1")
    store.commit()
    [target] = store.missing_descriptions("linkedin", 10)
    assert target.source_id == "li-5"
    store.set_description(target.job_id, "Now described", "t2")
    assert store.missing_descriptions("linkedin", 10) == []
    assert store.visible_jobs()[0].description == "Now described"


def test_description_queue_skips_hidden_and_closed_jobs_without_using_the_limit(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    for source_id in ("open", "excluded", "closed"):
        store.upsert(job(source="zip_recruiter", source_id=source_id, description="", title=source_id), "t1")
    store.conn.execute("UPDATE jobs SET excluded_at='t2' WHERE title='excluded'")
    store.conn.execute("UPDATE jobs SET closed_at='t2' WHERE title='closed'")
    store.commit()
    assert [target.source_id for target in store.missing_descriptions("zip_recruiter", 1)] == ["open"]
    store.conn.execute("UPDATE jobs SET excluded_at=NULL, closed_at=NULL")
    store.commit()
    assert len(store.missing_descriptions("zip_recruiter", 3)) == 3


@pytest.mark.parametrize("source", ["linkedin", "workday", "zip_recruiter"])
def test_closure_checks_pause_for_excluded_jobs_and_resume_when_restored(tmp_path: Path, source: str) -> None:
    store = Store(tmp_path / "t.db")
    first = "2026-10-01T12:00:00+00:00"
    now = "2026-11-02T12:00:00+00:00"
    store.upsert(job(source=source), first)
    store.commit()
    [original] = store.visible_jobs()
    [candidate] = store.liveness_candidates(now)
    config = config_for(tmp_path / "t.db")
    config.exclude_title_keywords = ["Technician"]
    assert store.reevaluate_exclusions(config, now) == 1
    assert store.liveness_candidates(now) == []
    config.exclude_title_keywords = []
    assert store.reevaluate_exclusions(config, now) == 0
    assert store.liveness_candidates(now) == [candidate]
    assert store.visible_jobs() == [original]
    row = store.conn.execute("SELECT liveness_checked_at, closed_at FROM jobs").fetchone()
    assert row["liveness_checked_at"] is None and row["closed_at"] is None
    store.close()


@pytest.mark.parametrize("source", ["indeed", "linkedin", "workday", "zip_recruiter", "glassdoor"])
@pytest.mark.parametrize("decision,reviewed,application,eligible", [
    ("Reject", "2026-10-02T12:00:00+00:00", {}, False),
    ("Reject", "2026-10-01T07:00:00-05:00", {}, False),
    ("Recommend", "2026-10-02T12:00:00+00:00", {}, True),
    ("Maybe", "2026-10-02T12:00:00+00:00", {}, True),
    ("", "", {}, True),
    ("Reject", "", {}, True),
    ("Reject", "invalid", {}, True),
    ("Reject", "2026-10-02T12:00:00", {}, True),
    ("Reject", "2026-09-30T12:00:00+00:00", {}, True),
    ("Reject", "2026-10-02T12:00:00+00:00", {"Application Status": "Applied"}, True),
    ("Reject", "2026-10-02T12:00:00+00:00", {"Applied At": "2026-10-03"}, True),
    ("Reject", "2026-10-02T12:00:00+00:00", {"Application Status": "Not Applied"}, False),
    ("Reject", "2026-10-02T12:00:00+00:00", {"Application Status": "Skip"}, False),
    ("Recommend", "2026-10-02T12:00:00+00:00", {"Application Status": "Skip"}, False),
    ("", "", {"Application Status": " skip "}, False),
    ("", "", {"Application Status": "Skip", "Applied At": "2026-10-03"}, False),
])
def test_closure_checks_skip_current_rejects_unless_applied(
        tmp_path: Path, source: str, decision: str, reviewed: str, application: dict[str, str],
        eligible: bool) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source=source), "2026-10-01T12:00:00+00:00")
    store.commit()
    [original] = store.visible_jobs()
    data = {"AI Decision": decision, "AI Reviewed At": reviewed, **application}
    store.backup_reviews(list(data), {original.job_id: data}, "2026-10-04T12:00:00+00:00")
    store.finish_sheet_rebuild()
    # Uncheckable-only jobs still close automatically without spending any requests.
    assert bool(store.liveness_candidates("2026-11-02T12:00:00+00:00")) is (
        eligible or source in {"zip_recruiter", "glassdoor"})
    assert store.visible_jobs() == [original]
    store.close()


def test_closure_checks_follow_published_reviews_and_newer_sheet_edits(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source="linkedin"), "2026-10-01T12:00:00+00:00")
    store.commit()
    [original] = store.visible_jobs()
    columns = ["AI Decision", "AI Reviewed At", "Application Status"]
    now = "2026-11-02T12:00:00+00:00"

    def publish(decision: str, reviewed: str, *, written: bool = True) -> None:
        store.conn.execute(
            "INSERT INTO ai_results (job_id, fingerprint, policy, result, fields, written_at) "
            "VALUES (?, ?, 'policy', '{}', ?, ?)",
            (original.job_id, reviewed, json.dumps({"decision": decision, "reviewed_at": reviewed}),
             reviewed if written else None))
        store.commit()

    def backup(decision: str, at: str, application: str = "Not Applied") -> None:
        store.backup_reviews(columns, {original.job_id: {
            "AI Decision": decision, "AI Reviewed At": "2026-10-02T12:00:00+00:00",
            "Application Status": application,
        }}, at)
        store.finish_sheet_rebuild()

    backup("Recommend", "2026-10-03T12:00:00+00:00")
    publish("Reject", "2026-10-04T12:00:00+00:00")
    assert store.liveness_candidates(now) == []
    # A prepared but unpublished promotion does not replace the current rejection.
    publish("Maybe", "2026-10-05T07:00:00-05:00", written=False)
    assert store.liveness_candidates(now) == []
    store.conn.execute("UPDATE ai_results SET written_at=? WHERE written_at IS NULL",
                       ("2026-10-05T07:00:00-05:00",))
    store.commit()
    assert len(store.liveness_candidates(now)) == 1
    publish("Reject", "2026-10-05T13:00:00+00:00")
    assert store.liveness_candidates(now) == []
    # Later Sheet edits, including a cleared decision, take precedence over cached results.
    backup("Maybe", "2026-10-06T12:00:00+00:00")
    assert len(store.liveness_candidates(now)) == 1
    backup("", "2026-10-07T12:00:00+00:00")
    assert len(store.liveness_candidates(now)) == 1
    # Editing the posting makes its old rejection stale, without discarding the review.
    backup("Reject", "2026-10-08T12:00:00+00:00")
    assert store.liveness_candidates(now) == []
    assert store.upsert(job(source="linkedin", description="New duties"),
                        "2026-10-09T12:00:00+00:00") == "changed"
    store.commit()
    assert len(store.liveness_candidates(now)) == 1
    assert store.reviews()[original.job_id]["AI Decision"] == "Reject"
    backup("Reject", "2026-10-10T12:00:00+00:00", application="Applied")
    publish("Reject", "2026-10-11T12:00:00+00:00")
    assert len(store.liveness_candidates(now)) == 1
    store.close()


@pytest.mark.parametrize("source", sorted(FULL_LISTING_SOURCES))
def test_board_job_needs_confirmed_closure(tmp_path: Path, source: str) -> None:
    store = Store(tmp_path / "t.db")
    first_seen = "2026-10-01T12:00:00+00:00"
    now = "2026-10-04T12:00:00+00:00"
    store.upsert(job(source=source), first_seen)
    store.commit()
    [open_job] = store.visible_jobs()
    assert open_job.status == ""
    store.record_liveness(open_job.job_id, "gone", now)
    [closed] = store.visible_jobs()
    assert closed.status == "Closed"
    assert closed.updated_at == open_job.updated_at == first_seen
    assert closed.content_hash == open_job.content_hash
    assert store.liveness_candidates("2026-10-10T12:00:00+00:00") == []

@pytest.mark.parametrize("result", ["unknown", "alive"])
def test_inconclusive_or_alive_check_stays_open(tmp_path: Path, result: Liveness) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source="workday"), "2026-10-01T12:00:00+00:00")
    store.commit()
    [stored] = store.visible_jobs()
    now = "2026-10-04T12:00:00+00:00"
    store.record_liveness(stored.job_id, result, now)
    assert store.visible_jobs()[0].status == ""
    row = store.conn.execute("SELECT closed_at, liveness_checked_at FROM jobs").fetchone()
    assert row["closed_at"] is None and row["liveness_checked_at"] == now
    assert store.liveness_candidates("2026-10-05T11:59:59+00:00") == []
    assert len(store.liveness_candidates("2026-10-05T12:00:00+00:00")) == 1

@pytest.mark.parametrize("source", ["glassdoor", "zip_recruiter"])
def test_uncheckable_link_is_omitted_from_closure_candidate(tmp_path: Path, source: str) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source="workday"), "2026-10-01T12:00:00+00:00")
    store.upsert(job(source=source), "2026-10-01T12:00:00+00:00")
    store.commit()
    [candidate] = store.liveness_candidates("2026-10-10T12:00:00+00:00")
    assert [link.source for link in candidate.sources] == ["workday"]
    assert store.visible_jobs()[0].status == ""


@pytest.mark.parametrize("source", sorted(DIRECT_CHECK_SOURCES))
def test_direct_check_source_is_candidate_while_listed(tmp_path: Path, source: str) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source=source), "2026-10-04T12:00:00+00:00")
    store.commit()
    [candidate] = store.liveness_candidates("2026-10-04T12:00:00+00:00")
    assert [link.source for link in candidate.sources] == [source]


def test_recent_full_listing_sighting_prevents_closure_candidate(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source="indeed"), "2026-10-01T12:00:00+00:00")
    store.upsert(job(source="workday"), "2026-10-04T12:00:00+00:00")
    store.commit()
    assert store.liveness_candidates("2026-10-05T12:00:00+00:00") == []
    assert len(store.liveness_candidates("2026-10-06T12:00:01+00:00")) == 1


def test_reappearing_job_reopens(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    first_seen = "2026-10-01T12:00:00+00:00"
    now = "2026-10-04T12:00:00+00:00"
    store.upsert(job(source="greenhouse"), first_seen)
    store.commit()
    [stored] = store.visible_jobs()
    store.record_liveness(stored.job_id, "gone", now)
    [closed] = store.visible_jobs()
    assert store.upsert(job(source="greenhouse"), now) == "seen"
    store.commit()
    [reopened] = store.visible_jobs()
    assert reopened.status == ""
    assert reopened.updated_at == first_seen
    assert reopened.content_hash == closed.content_hash
    # Recheck right away: Indeed search can still list a posting its API reports expired.
    assert tuple(store.conn.execute("SELECT closed_at, liveness_checked_at FROM jobs").fetchone()) == (None, None)


def test_candidates_use_latest_source_instant_across_offsets(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source="greenhouse"), "2026-10-01T23:30:00+02:00")
    store.upsert(job(source="lever"), "2026-10-01T18:00:00-05:00")
    store.commit()
    assert store.liveness_candidates("2026-10-03T22:30:00+00:00") == []
    assert store.liveness_candidates("2026-10-03T23:00:00+00:00") == []
    [candidate] = store.liveness_candidates("2026-10-03T23:00:01+00:00")
    assert {link.source for link in candidate.sources} == {"greenhouse", "lever"}
    assert all(link.url == "https://indeed/1" for link in candidate.sources)


def test_candidates_oldest_first(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    for posting_id, seen in [("new", "2026-10-03"), ("middle", "2026-10-02"), ("old", "2026-10-01")]:
        store.upsert(job(source="workday", source_id=posting_id), f"{seen}T12:00:00+00:00")
    store.commit()
    now = "2026-10-05T12:00:00+00:00"
    old, middle = store.liveness_candidates(now)
    assert [old.sources[0].source_id, middle.sources[0].source_id] == ["old", "middle"]
    store.record_liveness(old.job_id, "unknown", now)
    assert store.liveness_candidates(now) == [middle]


def test_old_schema_migration_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    original = Store(path)
    original.upsert(job(), "2026-10-01T12:00:00+00:00")
    original.commit()
    [stored] = original.visible_jobs()
    original.close()
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE jobs DROP COLUMN closed_at")
        conn.execute("ALTER TABLE jobs DROP COLUMN liveness_checked_at")
        conn.execute("ALTER TABLE jobs DROP COLUMN excluded_at")
        conn.execute("ALTER TABLE jobs DROP COLUMN description_attempted_at")
        conn.execute("ALTER TABLE job_sources DROP COLUMN raw")
        conn.execute("ALTER TABLE jobs ADD COLUMN synced_hash TEXT")
        conn.execute("ALTER TABLE jobs ADD COLUMN synced_at TEXT")
        conn.execute("DELETE FROM meta WHERE key='content_hash_version'")
        conn.execute("UPDATE jobs SET content_hash='old-hash'")
    for _ in range(2):
        migrated = Store(path)
        columns = {row["name"] for row in migrated.conn.execute("PRAGMA table_info(jobs)")}
        assert {"closed_at", "liveness_checked_at", "excluded_at", "description_attempted_at", "synced_hash", "synced_at"} <= columns
        assert "raw" in {r["name"] for r in migrated.conn.execute("PRAGMA table_info(job_sources)")}
        row = migrated.conn.execute("SELECT * FROM jobs").fetchone()
        assert row["job_id"] == stored.job_id and row["closed_at"] is None
        assert row["description_attempted_at"] is None
        assert row["content_hash"] == stored.content_hash
        assert row["updated_at"] == "2026-10-01T12:00:00+00:00"
        assert migrated.upsert(job(), "2026-10-02T12:00:00+00:00") == "seen"
        assert migrated.visible_jobs()[0].updated_at == "2026-10-01T12:00:00+00:00"
        migrated.close()

@pytest.mark.parametrize("fields", [
    {"salary": "$60,000"}, {"company": "Acme Canada"}, {"location": "Toronto, Ontario"},
    {"job_type": "Full-time"},
])
def test_other_review_field_changes_bump_updated_at(tmp_path: Path, fields: dict[str, str]) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(), "t1")
    assert store.upsert(job(**fields), "t2") == "changed"
    row = store.conn.execute("SELECT * FROM jobs").fetchone()
    assert row["updated_at"] == "t2" and row["last_seen"] == "t2"
    for field, value in fields.items():
        assert row[field] == value

@pytest.mark.parametrize("fields", [{"title": "QA Specialist"}, {"description": "Test samples."}])
def test_review_field_changes_bump_updated_at(tmp_path: Path, fields: dict[str, str]) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(), "t1")
    assert store.upsert(job(**fields), "t2") == "changed"
    assert store.visible_jobs()[0].updated_at == "t2"


def test_enrichment_only_bumps_on_description_change(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(), "t1")
    [stored] = store.visible_jobs()
    store.set_description(stored.job_id, stored.description, "t2")
    assert store.visible_jobs()[0].updated_at == "t1"
    store.set_description(stored.job_id, "New description", "t3")
    assert store.visible_jobs()[0].updated_at == "t3"


def config_for(path: Path) -> Config:
    return Config(search_terms=[], cities=[City(name="Toronto", jobspy_location="Toronto")],
                  title_keywords=["QA"], sheet=SheetConfig(), db_path=path)

def test_bench_title_with_lab_description_stays_visible(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    lab = "Microbiology testing with aseptic technique; record colonies in LIMS in the laboratory."
    store.upsert(job(source_id="lab", title="Technologist", description=lab), "t1")
    store.upsert(job(source_id="plain", title="Technologist", company="Other", description="Shop floor work."), "t1")
    assert store.reevaluate_exclusions(config_for(tmp_path / "t.db"), "t2") == 1
    assert [j.description for j in store.visible_jobs()] == [lab]


@pytest.mark.parametrize("change", ["city", "far", "title", "exclude"])
def test_exclusions_toggle_without_changing_job_history(tmp_path: Path, change: str) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(), "t1")
    config = config_for(tmp_path / "t.db")
    if change == "city":
        config.cities = []
    elif change == "far":
        config.too_far_locations = ["Toronto"]
    elif change == "title":
        config.title_keywords = ["Microbiology"]
    else:
        config.exclude_title_keywords = ["Technician"]
    assert store.reevaluate_exclusions(config, "t2") == 1
    assert store.visible_jobs() == []
    assert store.reevaluate_exclusions(config, "t3") == 1
    row = store.conn.execute("SELECT * FROM jobs").fetchone()
    assert row["excluded_at"] == "t2" and row["updated_at"] == "t1"
    assert store.reevaluate_exclusions(config_for(tmp_path / "t.db"), "t4") == 0
    assert store.visible_jobs()[0].updated_at == "t1"
    assert store.conn.execute("SELECT excluded_at FROM jobs").fetchone()[0] is None


def test_raw_record_roundtrip_and_latest_upsert(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    posting = job(title="  QA Technician  ", posted_date=date(2026, 10, 1))
    raw = job_json(posting)
    assert job_from_json(raw) == posting
    assert json.loads(raw)["posted_date"] == "2026-10-01"
    store.upsert(replace(posting, title="QA Technician"), "t1", raw=raw)
    assert store.conn.execute("SELECT raw FROM job_sources").fetchone()[0] == raw
    latest = replace(posting, description="Now with nights.")
    store.upsert(latest, "t2", raw=job_json(latest))
    assert job_from_json(store.conn.execute("SELECT raw FROM job_sources").fetchone()[0]) == latest
    assert job_from_json(job_json(job())).posted_date is None


def test_reprocess_preserves_recency_closure_and_applies_current_filters(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    config = config_for(path)
    store = Store(path)
    first_seen = "2026-10-01T12:00:00+00:00"
    raw_job = job(description="  New description.  ", city="", source="workday")
    store.upsert(job(source="workday", description="Old description"), first_seen, raw=job_json(raw_job))
    [stored] = store.visible_jobs()
    store.record_liveness(stored.job_id, "gone", "2026-10-04T12:00:00+00:00")
    # Pre-existing sources without snapshots are left alone.
    store.upsert(job(source_id="legacy", title="QA Legacy"), first_seen)
    store.conn.execute("UPDATE job_sources SET raw=NULL WHERE source_id='legacy'")
    store.commit()
    store.close()

    stats = reprocess(config, sync_sheet=False)
    assert stats["reprocessed"] == 1 and stats["changed"] == 1
    store = Store(path)
    row = store.conn.execute("SELECT * FROM jobs WHERE job_id=?", (stored.job_id,)).fetchone()
    assert row["description"] == "New description."
    assert row["first_seen"] == row["last_seen"] == first_seen
    assert row["closed_at"] == "2026-10-04T12:00:00+00:00"
    source = store.conn.execute("SELECT * FROM job_sources WHERE job_id=?", (stored.job_id,)).fetchone()
    assert source["first_seen"] == source["last_seen"] == first_seen
    assert source["raw"] == job_json(raw_job)
    store.close()

    config.exclude_title_keywords = ["Technician"]
    assert reprocess(config, sync_sheet=False)["sheet_hidden"] == 1
    store = Store(path)
    assert [j.title for j in store.visible_jobs()] == ["QA Legacy"]
    assert store.conn.execute("SELECT last_seen FROM jobs WHERE job_id=?", (stored.job_id,)).fetchone()[0] == first_seen
    store.close()
    config.exclude_title_keywords = []
    assert reprocess(config, sync_sheet=False)["sheet_hidden"] == 0


def test_reprocess_updates_fields_even_when_new_normalization_excludes_job(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    config = config_for(path)
    config.exclude_title_keywords = ["Manager"]
    store = Store(path)
    original = job()
    store.upsert(original, "t1", raw=job_json(replace(original, title="QA Manager")))
    store.commit()
    store.close()
    stats = reprocess(config, sync_sheet=False)
    assert stats["dropped"] == stats["sheet_hidden"] == 1
    store = Store(path)
    assert store.visible_jobs() == []
    row = store.conn.execute("SELECT title, last_seen FROM jobs").fetchone()
    assert row["title"] == "QA Manager" and row["last_seen"] == "t1"


def test_company_exclusions_hide_and_restore_without_losing_reviews(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(company="MERIEUX NutriSciences"), "t1")
    store.commit()
    [saved] = store.visible_jobs()
    store.backup_reviews(["Notes"], {saved.job_id: {"Notes": "Keep this"}}, "t1")
    config = config_for(tmp_path / "t.db")
    config.exclude_companies = ["Mérieux"]
    assert store.reevaluate_exclusions(config, "t2") == 1
    assert store.visible_jobs() == []
    assert store.reevaluate_exclusions(config, "t3") == 1
    assert store.conn.execute("SELECT excluded_at FROM jobs").fetchone()[0] == "t2"
    config.exclude_companies = []
    assert store.reevaluate_exclusions(config, "t4") == 0
    assert store.visible_jobs()[0].updated_at == "t1"
    assert store.reviews()[saved.job_id] == {"Notes": "Keep this"}


def test_posting_age_boundary_and_rolling_cutoff(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    config = config_for(tmp_path / "t.db")
    config.max_posting_age_days = 180
    for source_id, posted in [("old", date(2023, 1, 1)), ("before", date(2026, 4, 16)),
                              ("boundary", date(2026, 4, 17)), ("new", date(2026, 10, 14)),
                              ("undated", None), ("future", date(2026, 10, 15))]:
        store.upsert(job(source_id=source_id, company=source_id, posted_date=posted), "t1")
    store.commit()
    assert store.reevaluate_exclusions(config, "2026-10-14T23:00:00-05:00") == 2
    assert {j.company for j in store.visible_jobs()} == {"boundary", "new", "undated", "future"}
    assert store.reevaluate_exclusions(config, "2026-10-15T00:00:00-05:00") == 3
    assert {j.company for j in store.visible_jobs()} == {"new", "undated", "future"}


@pytest.mark.parametrize("relaxed", [365, None])
def test_posting_age_restoration_preserves_history_and_reviews(tmp_path: Path, relaxed: int | None) -> None:
    store = Store(tmp_path / "t.db")
    posting = job(posted_date=date(2026, 1, 1))
    store.upsert(posting, "2026-10-01T12:00:00+00:00", raw=job_json(posting))
    store.commit()
    [saved] = store.visible_jobs()
    store.backup_reviews(["AI Score", "Notes"], {saved.job_id: {"AI Score": "80", "Notes": "Keep"}}, "t1")
    store.record_liveness(saved.job_id, "gone", "2026-10-04T12:00:00+00:00")
    before = dict(store.conn.execute("SELECT * FROM jobs").fetchone())
    sources = [tuple(row) for row in store.conn.execute("SELECT * FROM job_sources")]
    config = config_for(tmp_path / "t.db")
    config.max_posting_age_days = 180
    assert store.reevaluate_exclusions(config, "2026-10-14T12:00:00+00:00") == 1
    assert store.visible_jobs() == []
    assert store.reevaluate_exclusions(config, "2026-10-15T12:00:00+00:00") == 1
    assert store.conn.execute("SELECT excluded_at FROM jobs").fetchone()[0] == "2026-10-14T12:00:00+00:00"
    config.max_posting_age_days = relaxed
    assert store.reevaluate_exclusions(config, "2026-10-15T12:00:00+00:00") == 0
    assert dict(store.conn.execute("SELECT * FROM jobs").fetchone()) == before
    assert [tuple(row) for row in store.conn.execute("SELECT * FROM job_sources")] == sources
    assert store.reviews()[saved.job_id] == {"AI Score": "80", "Notes": "Keep"}
    [restored] = store.visible_jobs()
    assert restored.job_id == saved.job_id and restored.status == "Closed"


@pytest.mark.parametrize("reverse", [False, True])
def test_unrelated_employers_with_shared_words_stay_separate(tmp_path: Path, reverse: bool) -> None:
    store = Store(tmp_path / "t.db")
    companies = ["Metro", "Metro Supply Chain"]
    if reverse:
        companies.reverse()
    store.upsert(job(company=companies[0]), "t1")
    [original] = store.visible_jobs()
    store.backup_reviews(["Notes"], {original.job_id: {"Notes": "Keep"}}, "t1")
    assert store.upsert(job(company=companies[1], source="linkedin"), "t2") == "new"
    assert len(store.visible_jobs()) == 2
    assert {j.company for j in store.visible_jobs()} == set(companies)
    assert store.reviews()[original.job_id] == {"Notes": "Keep"}
    assert store.conn.execute("SELECT count(DISTINCT job_id) FROM job_sources").fetchone()[0] == 2


def test_existing_mappings_do_not_merge_retroactively(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(company="ALS"), "t1")
    store.upsert(job(company="Different", source="linkedin"), "t1")
    ids = [r[0] for r in store.conn.execute("SELECT job_id FROM job_sources ORDER BY source")]
    store.upsert(job(company="ALS Global", source="linkedin"), "t2")
    assert [r[0] for r in store.conn.execute("SELECT job_id FROM job_sources ORDER BY source")] == ids
    assert len(store.visible_jobs()) == 2


def test_rejected_prune_uses_last_sighting_and_offsets(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    raw = job_json(job())
    store.reject(job(), raw, "title", "2026-08-14T14:00:00+02:00")
    assert store.prune_rejected("2026-10-13T12:00:00+00:00") == 0
    assert store.prune_rejected("2026-10-13T12:00:01+00:00") == 1
    store.reject(job(), raw, "title", "2026-08-01T12:00:00+00:00")
    store.reject(job(), raw, "company", "2026-10-01T12:00:00+00:00")
    row = store.conn.execute("SELECT * FROM rejected_postings").fetchone()
    assert row["first_seen"] == "2026-08-01T12:00:00+00:00" and row["reason"] == "company"
    assert store.prune_rejected("2026-10-13T12:00:00+00:00") == 0


def test_alive_answers_back_off_up_to_four_days(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source="jobbank"), "2026-10-01T12:00:00+00:00")
    store.commit()
    [candidate] = store.liveness_candidates("2026-10-01T12:00:00+00:00")
    checked = "2026-10-02T12:00:00+00:00"
    for streak, wait_days in [(1, 1), (2, 2), (3, 4), (4, 4)]:
        store.record_liveness(candidate.job_id, "alive", checked)
        due = date.fromisoformat(checked[:10]).toordinal() + wait_days
        before, at = (date.fromordinal(due - 1).isoformat() + "T12:00:00+00:00",
                      date.fromordinal(due).isoformat() + "T12:00:00+00:00")
        assert store.liveness_candidates(before) == [], streak
        assert len(store.liveness_candidates(at)) == 1, streak
        checked = at
    store.record_liveness(candidate.job_id, "unknown", checked)  # inconclusive keeps the streak
    assert store.conn.execute("SELECT liveness_alive_streak FROM jobs").fetchone()[0] == 4


def test_part_time_job_type_is_excluded_and_rejected_table_migrates(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    old = sqlite3.connect(path)
    old.execute("""CREATE TABLE rejected_postings (source TEXT NOT NULL, source_id TEXT NOT NULL, raw TEXT NOT NULL,
        reason TEXT NOT NULL CHECK (reason IN ('location', 'title', 'excluded_title', 'company')),
        first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, PRIMARY KEY (source, source_id))""")
    old.execute("INSERT INTO rejected_postings VALUES ('indeed', '1', '{}', 'title', 'a', 'b')")
    old.commit()
    old.close()
    store = Store(path)
    store.reject(job(source_id="2"), "{}", "job_type", "2026-10-01T12:00:00+00:00")
    assert [r[0] for r in store.conn.execute("SELECT reason FROM rejected_postings ORDER BY source_id")] == \
        ["title", "job_type"]
    store.upsert(job(job_type="parttime"), "2026-10-01T12:00:00+00:00")
    store.commit()
    config = Config(search_terms=[], cities=[City(name="Toronto", jobspy_location="Toronto")],
                    title_keywords=["QA"], sheet=SheetConfig())
    assert store.reevaluate_exclusions(config, "2026-10-01T12:00:00+00:00") == 1


WORKDAY = "https://acme.wd3.myworkdayjobs.com/en-US/Careers/job/Toronto/QA-Technician_R100"


def test_same_requisition_merges_even_from_one_source(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(apply_url=WORKDAY), "t1")
    # ZipRecruiter-style relisting: same source, new id, another company spelling, same requisition.
    store.upsert(job(source_id="in-2", company="Acme Foods Ltd", apply_url=WORKDAY + "/apply"), "t2")
    # Same requisition but another title or city is a separate row, like any other posting.
    store.upsert(job(source_id="in-3", title="QA Lead", apply_url=WORKDAY), "t2")
    store.upsert(job(source_id="in-4", city="Ottawa", apply_url=WORKDAY), "t2")
    store.commit()
    jobs = store.conn.execute("SELECT job_id, count(*) AS n FROM job_sources GROUP BY job_id ORDER BY n DESC").fetchall()
    assert [row["n"] for row in jobs] == [2, 1, 1]


def test_merge_duplicates_keeps_reviewer_work_and_open_status(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(), "2026-10-01T00:00:00+00:00")
    store.upsert(job(source="zip_recruiter", source_id="zr-1", company="Acme Foods", description="",
                     salary="$60,000", apply_url=WORKDAY), "2026-10-02T00:00:00+00:00")
    store.commit()
    first, applied = (row["job_id"] for row in store.conn.execute("SELECT job_id FROM jobs ORDER BY first_seen"))
    store.conn.execute("UPDATE jobs SET closed_at='2026-10-03', liveness_checked_at='2026-10-03' WHERE job_id=?",
                       (first,))
    store.backup_reviews(["AI Score", "Application Status", "User Notes"], {
        first: {"AI Score": "70", "Application Status": "Not Applied", "User Notes": "Older note"},
        applied: {"AI Score": "90", "Application Status": "Applied", "User Notes": "Sent CV"}}, "t")
    store.conn.execute("INSERT INTO ai_results VALUES (?, 'f', 'p', '{}', '{}', NULL, NULL)", (first,))
    # Indeed's closure check backfills the apply URL that proves both rows are one requisition.
    store.conn.execute("UPDATE job_sources SET apply_url=? WHERE source='indeed'", (WORKDAY,))

    assert store.merge_duplicates("2026-10-04T00:00:00+00:00") == 1
    assert store.merge_duplicates("2026-10-04T00:00:00+00:00") == 0
    [kept] = store.visible_jobs()
    assert kept.job_id == applied and kept.status == "" and kept.first_seen == "2026-10-01T00:00:00+00:00"
    assert kept.description == DESCRIPTION and kept.salary == "$60,000" and "indeed" in kept.sources
    assert store.reviews() == {applied: {"AI Score": "90", "Application Status": "Applied",
                                         "User Notes": "Sent CV\nOlder note"}}
    assert store.conn.execute("SELECT count(*) FROM ai_results").fetchone()[0] == 0



def test_merged_job_stays_open_while_either_posting_is(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(apply_url=WORKDAY), "2026-10-01T00:00:00+00:00")
    store.upsert(job(source="linkedin", source_id="li-1", company="Other spelling"), "2026-10-01T00:00:00+00:00")
    store.commit()
    store.conn.execute("UPDATE jobs SET closed_at='2026-10-02', closed_by_employer=1, liveness_alive_streak=3 "
                       "WHERE company='Acme'")
    store.conn.execute("UPDATE job_sources SET apply_url=? WHERE source='linkedin'", (WORKDAY,))
    assert store.merge_duplicates("2026-10-03T00:00:00+00:00") == 1
    [kept] = store.visible_jobs()
    row = store.conn.execute("SELECT * FROM jobs").fetchone()
    assert kept.status == "" and row["closed_by_employer"] == 0 and row["liveness_alive_streak"] == 0


def test_different_requisitions_never_merge_on_company_title_city(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(apply_url=WORKDAY), "t1")
    store.upsert(job(source="zip_recruiter", source_id="zr-1", apply_url=WORKDAY.replace("R100", "R200")), "t1")
    # A third posting for R100 joins its own requisition, not the one that only shares a name.
    store.upsert(job(source="linkedin", source_id="li-1", apply_url=WORKDAY), "t1")
    store.commit()
    assert sorted(len(j.sources.splitlines()) for j in store.visible_jobs()) == [1, 2]
    assert store.merge_duplicates("t2") == 0


def test_changed_apply_url_stops_matching_its_old_requisition(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(apply_url=WORKDAY), "t1")
    store.upsert(job(apply_url=WORKDAY.replace("R100", "R200")), "t2")  # the listing now links elsewhere
    store.upsert(job(source="zip_recruiter", source_id="zr-1", company="Acme Two", apply_url=WORKDAY), "t3")
    store.commit()
    assert len(store.visible_jobs()) == 2


def test_relisted_posting_keeps_its_first_text(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source="zip_recruiter", source_id="zr-1", apply_url=WORKDAY, description="First"), "t1")
    store.upsert(job(source="zip_recruiter", source_id="zr-2", apply_url=WORKDAY, description="Second"), "t2")
    assert store.upsert(job(source="zip_recruiter", source_id="zr-2", apply_url=WORKDAY, description="Second"),
                        "t3") == "seen"
    store.commit()
    [only] = store.visible_jobs()
    assert only.description == "First" and only.updated_at == "t1"


def test_explicit_applied_beats_skip_with_a_date_and_notes_follow_the_keeper(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(), "2026-10-01T00:00:00+00:00")
    store.upsert(job(source="zip_recruiter", source_id="zr-1", company="Acme Two", apply_url=WORKDAY),
                 "2026-10-02T00:00:00+00:00")
    store.upsert(job(source="workday", source_id="w-1", company="Acme Three", url="https://x.example/other"),
                 "2026-10-02T00:00:00+00:00")
    store.commit()
    ids = {r["company"]: r["job_id"] for r in store.conn.execute("SELECT job_id, company FROM jobs")}
    skipped, applied, other = ids["Acme"], ids["Acme Two"], ids["Acme Three"]
    store.backup_reviews(["Application Status", "Applied At", "AI Notes"], {
        skipped: {"Application Status": "Skip", "Applied At": "2026-10-03", "AI Notes": "Fits."},
        applied: {"Application Status": "Applied", "Applied At": "", "AI Notes": f"Duplicate of {skipped}. Fits."},
        other: {"Application Status": "", "Applied At": "", "AI Notes": f"Duplicate of {skipped}. Fits."}}, "t")
    store.conn.execute("UPDATE job_sources SET apply_url=? WHERE source='indeed'", (WORKDAY,))
    assert store.merge_duplicates("2026-10-04T00:00:00+00:00") == 1
    reviews = store.reviews()
    assert reviews[applied] == {"Application Status": "Applied", "Applied At": "2026-10-03", "AI Notes": "Fits."}
    assert reviews[other]["AI Notes"] == f"Duplicate of {applied}. Fits."


def test_row_holding_two_requisitions_cannot_chain_two_openings(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    r2 = WORKDAY.replace("R100", "R200")
    store.upsert(job(apply_url=WORKDAY), "t1")
    store.upsert(job(source="indeed", source_id="in-2", company="Acme Two", apply_url=r2), "t1")
    store.upsert(job(source="indeed", source_id="in-3", company="Acme Three"), "t1")
    store.upsert(job(source="zip_recruiter", source_id="zr-1"), "t1")
    store.commit()
    # Legacy data: the old name match put ZipRecruiter's R200 posting on Indeed's R100 job, and
    # Acme Three's link to R100 arrived later. R100 and R200 must not chain into one row.
    store.conn.execute("UPDATE job_sources SET apply_url=? WHERE source='zip_recruiter'", (r2,))
    store.conn.execute("UPDATE job_sources SET apply_url=? WHERE source_id='in-3'", (WORKDAY,))
    assert store.merge_duplicates("t2") == 0
    assert len(store.visible_jobs()) == 3
    # It doesn't block two clean R200 rows from merging with each other either.
    store.upsert(job(source="indeed", source_id="in-4", company="Acme Four"), "t3")
    store.conn.execute("UPDATE job_sources SET apply_url=? WHERE source_id='in-4'", (r2,))
    assert store.merge_duplicates("t4") == 1
    assert len(store.visible_jobs()) == 3


def test_smartrecruiters_board_ids_do_not_split_one_opening(tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    store.upsert(job(source="smartrecruiters", source_id="SGS:149", url="https://jobs.smartrecruiters.com/SGS/149-qa"), "t1")
    store.upsert(job(source="zip_recruiter", source_id="zr-1",
                     apply_url="https://jobs.smartrecruiters.com/SGS/744000153263178-qa"), "t2")
    store.commit()
    assert len(store.visible_jobs()) == 1


def test_replay_recovers_only_unambiguous_smartrecruiters_ranges(tmp_path: Path) -> None:
    config = config_for(tmp_path / "jobs.db")
    store = Store(config.db_path)
    old = job(source="smartrecruiters", source_id="SGS:1", salary="48,000 - 50,000 CAD yearly")
    store.upsert(old, "t1")
    store.upsert(replace(old, source_id="SGS:2", title="QA Clerk", salary="50,000 CAD yearly"), "t1")
    store.upsert(job(title="QA Analyst", salary=old.salary), "t1")
    # Simulate the merged row before the source of pay was labelled.
    store.conn.execute("UPDATE jobs SET salary=? WHERE title=?", (old.salary, old.title))
    store.commit()
    store.close()
    reprocess(config, sync_sheet=False)
    assert reprocess(config, sync_sheet=False).get("changed", 0) == 0
    store = Store(config.db_path)
    assert {j.title: j.salary for j in store.visible_jobs()} == {
        old.title: "Employer: 48,000 - 50,000 CAD yearly", "QA Clerk": "50,000 CAD yearly",
        "QA Analyst": "48,000 - 50,000 CAD yearly",
    }
    store.upsert(replace(old, salary=""), "t2")
    assert next(j.salary for j in store.visible_jobs() if j.title == old.title) == ""


def test_defer_title_only_matches_until_both_descriptions_agree(tmp_path: Path) -> None:
    store = Store(tmp_path / "jobs.db")
    text = "Microbial testing and product release. " * 8
    first = job(description=text, salary="Employer: 62,000 CAD yearly")
    store.upsert(first, "t1")
    store.upsert(job(source="linkedin", source_id="li-1", description=""), "t2")
    old, new = store.visible_jobs()
    assert new.salary == "" and store.merge_duplicates("t2") == 0
    store.set_description(new.job_id, text + " Weekends only.", "t3")
    assert store.merge_duplicates("t3") == 0
    store.set_description(new.job_id, text.lower(), "t4")
    assert store.merge_duplicates("t4") == 1
    assert store.visible_jobs()[0].job_id == old.job_id


@pytest.mark.parametrize("difference", [
    {"location": "Mississauga, ON"}, {"job_type": "temporary"}, {"description": "Work the night shift"},
])
def test_same_requisition_cannot_override_site_term_or_shift(tmp_path: Path, difference: dict[str, str]) -> None:
    store = Store(tmp_path / "jobs.db")
    first = job(job_type="permanent", description="Work the day shift", apply_url=WORKDAY)
    store.upsert(first, "t1")
    store.upsert(replace(first, source_id="in-2", **difference), "t2")  # type: ignore[arg-type]
    assert store.merge_duplicates("t3") == 0
    assert len(store.visible_jobs()) == 2


def test_recover_pay_on_later_description_without_reusing_stale_pay(tmp_path: Path) -> None:
    store = Store(tmp_path / "jobs.db")
    store.upsert(job(description=""), "t1")
    [saved] = store.visible_jobs()
    store.set_description(saved.job_id, "Salary: $60,000 to $72,000 annually", "t2")
    [updated] = store.visible_jobs()
    assert updated.salary == "Description: 60,000 - 72,000 CAD yearly"
    store.upsert(job(description="$5,250 per year tuition assistance. Premium $2/hour."), "t3")
    assert not store.visible_jobs()[0].salary


def test_cross_board_markdown_and_province_spelling_match_but_rates_stay_distinct(tmp_path: Path) -> None:
    store = Store(tmp_path / "jobs.db")
    store.upsert(job(description=DESCRIPTION + " **Shift rate:** $25.50/hour"), "t1")
    store.upsert(job(source="jobbank", source_id="jb-1", location="Toronto (ON)",
                     description=DESCRIPTION + " Shift rate: $25.50/hour"), "t2")
    store.upsert(job(source="linkedin", source_id="li-1",
                     description=DESCRIPTION + " Shift rate: $2550/hour"), "t3")
    assert len(store.visible_jobs()) == 2
    assert len(store.visible_jobs()[0].sources.splitlines()) == 2


def test_reused_template_another_month_does_not_inherit_application(tmp_path: Path) -> None:
    store = Store(tmp_path / 'jobs.db')
    store.upsert(job(posted_date=date(2026, 10, 4)), 't1')
    [first] = store.visible_jobs()
    store.backup_reviews(['Application Status'], {first.job_id: {'Application Status': 'Applied'}}, 't1')
    store.upsert(job(source='linkedin', source_id='li-2', posted_date=date(2026, 12, 4)), 't2')
    assert store.merge_duplicates('t3') == 0
    assert len(store.visible_jobs()) == 2 and list(store.reviews()) == [first.job_id]


def test_ignore_legacy_pay_extracted_from_unrelated_hours_heading(tmp_path: Path) -> None:
    store = Store(tmp_path / "jobs.db")
    store.upsert(job(description="Salary: Payband 10, $92,900 to $109,265\n\nHOURS PER WEEK: 37.5 hours",
                     salary="92,900 - 109,265 CAD hourly"), "t1")
    assert store.visible_jobs()[0].salary == ""


@pytest.mark.parametrize("text,old,expected", [
    ("On-site: 5 days\nRate: $50,000/yr", "50,000 CAD daily", "Description: 50,000 CAD yearly"),
    ("Salary: $44.500 to $56,110 per hour", "56,110 CAD hourly", ""),
])
def test_correct_legacy_salary_units(tmp_path: Path, text: str, old: str, expected: str) -> None:
    store = Store(tmp_path / "jobs.db")
    store.upsert(job(description=text, salary=old), "t1")
    assert store.visible_jobs()[0].salary == expected


def test_backfill_recovers_pay_and_removes_zero_only_once(tmp_path: Path) -> None:
    path = tmp_path / "jobs.db"
    store = Store(path)
    store.upsert(job(), "t1")
    store.upsert(job(source_id="in-2", title="QA Clerk"), "t1")
    store.conn.execute("UPDATE jobs SET salary='0 CAD hourly', content_hash='old' WHERE title='QA Technician'")
    store.conn.execute("DELETE FROM meta WHERE key='posting_pay_v2'")
    store.commit()
    store.close()
    store = Store(path)
    jobs = {j.title: j for j in store.visible_jobs()}
    assert jobs["QA Technician"].salary == "" and jobs["QA Technician"].updated_at != "t1"
    assert jobs["QA Clerk"].updated_at == "t1"
    store.close()
    assert Store(path).visible_jobs() == list(jobs.values())
