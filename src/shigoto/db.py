"""SQLite store: the authoritative job history.

`jobs` holds one row per deduplicated job; `job_sources` maps every (source, source_id)
we've seen to its job. Match compatible postings by employer requisition, or by substantial
matching text across boards. Keep the primary listing and verified employer details separately
so refreshing aggregator data cannot displace the better evidence.
`content_hash` tracks edits to every field used for job-fit review. Reviewer data is backed up before
each sheet rebuild; excluded jobs and their reviews remain here as history.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from shigoto.config import Config
from shigoto.employer import conflicts, employer_link, external_apply_url, requisition
from shigoto.identity import close_dates, compatible, matching_text
from shigoto.pay import description_salary
from shigoto.models import Job, Liveness, SourceLink, job_from_json, job_json
from shigoto.normalize import (RejectionReason, dedupe_key, norm_company, norm_title, part_time_only, title_excluded,
                               title_matches, title_relevant, too_far)
from shigoto.text import SHARE_BOX, clean, unverified_salary

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    primary_source TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    city TEXT NOT NULL,
    location TEXT NOT NULL,
    description TEXT NOT NULL,
    posted_date TEXT,
    salary TEXT NOT NULL,
    job_type TEXT NOT NULL,
    url TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    description_checked_at TEXT,
    description_attempted_at TEXT,
    ai_reviewed_at TEXT,
    closed_at TEXT,
    liveness_checked_at TEXT,
    excluded_at TEXT
);
CREATE TABLE IF NOT EXISTS job_sources (
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    url TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    raw TEXT,
    apply_url TEXT,
    gone_at TEXT,
    PRIMARY KEY (source, source_id)
);
CREATE INDEX IF NOT EXISTS job_sources_job ON job_sources(job_id);
CREATE TABLE IF NOT EXISTS source_details (
    source TEXT NOT NULL, source_id TEXT NOT NULL, description TEXT NOT NULL,
    salary TEXT NOT NULL, checked_at TEXT NOT NULL, PRIMARY KEY (source, source_id)
);
CREATE TABLE IF NOT EXISTS employer_details (
    posting TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL,
    checked_at TEXT NOT NULL, verified_at TEXT, status TEXT NOT NULL,
    description TEXT NOT NULL, salary TEXT NOT NULL, raw TEXT NOT NULL, req_id TEXT NOT NULL,
    PRIMARY KEY (posting, title)
);
CREATE TABLE IF NOT EXISTS rejected_postings (
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    raw TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('location', 'title', 'excluded_title', 'company', 'job_type')),
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    PRIMARY KEY (source, source_id)
);
CREATE TABLE IF NOT EXISTS reviews (
    job_id TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    stats TEXT
);
CREATE TABLE IF NOT EXISTS ai_results (
    job_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    policy TEXT NOT NULL,
    result TEXT NOT NULL,
    fields TEXT NOT NULL,
    written_at TEXT,
    error TEXT,
    PRIMARY KEY (job_id, fingerprint, policy)
);
"""

UpsertResult = Literal["new", "changed", "seen"]
FULL_LISTING_SOURCES = frozenset({
    "workday", "smartrecruiters", "greenhouse", "lever", "ashby", "successfactors",
})
# Their direct checks can't confirm removal (robots rules, generic error pages), so absence from
# the listing has to. Other full-listing sources answer directly and wait for a real answer.
LISTING_ONLY_SOURCES = frozenset({"smartrecruiters", "ashby", "successfactors"})
# Searches here are partial, so absence proves nothing, but each posting can be checked directly.
DIRECT_CHECK_SOURCES = frozenset({"indeed", "linkedin", "jobbank"})
UNCHECKABLE_SOURCES = frozenset({"zip_recruiter", "glassdoor"})
CLOSED_AFTER = timedelta(days=2)
UNCHECKABLE_CLOSED_AFTER = timedelta(days=30)
EMPLOYER_CLOSURE_RECHECK = timedelta(days=7)

@dataclass(frozen=True)
class StoredJob:
    """A job row plus its source links, as handed to the sheet sync."""

    job_id: str
    title: str
    company: str
    city: str
    location: str
    description: str
    posted_date: str
    salary: str
    job_type: str
    url: str
    sources: str
    first_seen: str
    updated_at: str
    content_hash: str
    status: Literal["", "Closed"]


@dataclass(frozen=True)
class DescriptionTarget:
    job_id: str
    source_id: str
    url: str
    attempted_at: str | None = None

@dataclass(frozen=True)
class LivenessTarget:
    """`sources` are the links to check; `apply_urls` covers every link, even uncheckable ones.
    `long_unseen` means no link has been seen for UNCHECKABLE_CLOSED_AFTER."""

    job_id: str
    sources: list[SourceLink]
    apply_urls: list[str]
    long_unseen: bool


def make_job_id(job: Job, distinct: bool = False) -> str:
    """Cross-source identity from the dedupe key. `distinct` adds the source id, for a
    second posting from the same source that happens to share company/title/city."""
    key = dedupe_key(job) + (f"|{job.source}|{job.source_id}" if distinct else "")
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def source_salary(source: str, value: str | None) -> str:
    """Old SmartRecruiters ranges came directly from employers. Single amounts lost their bound."""
    salary = clean(value)
    if source == "smartrecruiters" and re.match(r"^[\d,.]+ - [\d,.]+ (CAD|USD)\b", salary):
        return f"Employer: {salary}"
    return salary


_ZERO_PAY = re.compile(r"^(?:(?:Employer|Estimate): )?(?:from |up to )?0(?:\.0+)?(?: - 0(?:\.0+)?)? (?:CAD|USD|\(currency unknown\))(?: |$)")


def merge_salaries(*values: str) -> str:
    """Keep distinct employer amounts for review, preferring them over estimates."""
    amounts = [clean(part) for value in values if value for part in value.split(" | ")]
    amounts = [amount for amount in amounts if amount and not _ZERO_PAY.match(amount)]
    reliable = {amount for amount in amounts if not unverified_salary(amount)}
    return " | ".join(sorted(reliable)) or next(iter(amounts), "")


def content_hash(title: str, description: str, *, company: str = "", city: str = "",
                 location: str = "", salary: str = "", job_type: str = "") -> str:
    """Material changes to any review input advance Updated At."""
    return hashlib.sha1(json.dumps([title, description, company, city, location, salary, job_type]).encode()).hexdigest()


def source_requisitions(source: str, url: str, apply_url: str | None) -> set[str]:
    """Requisitions of one source link: its apply URL, plus its own URL on a full listing."""
    urls = [apply_url or "", url] if source in FULL_LISTING_SOURCES else [apply_url or ""]
    return {key for link in urls if (key := requisition(link))}


def application_rank(review: dict[str, str]) -> int:
    """Lower is more of the reviewer's work to keep when merging: Applied, an Applied At date,
    Skip, other edits, none."""
    status = review.get("Application Status", "").strip().casefold()
    if status == "applied":
        return 0
    if review.get("Applied At", "").strip():
        return 1
    if status == "skip":
        return 2
    edited = any(value.strip() for name, value in review.items()
                 if not name.startswith("AI ") and name != "Application Status")
    return 3 if edited else 4


def merge_reviews(keeper: dict[str, str], other: dict[str, str]) -> dict[str, str]:
    """The keeper's reviewer values, with blanks filled from the duplicate and both notes kept.
    AI values stay the keeper's: they judged its posting."""
    merged = dict(keeper)
    for name, value in other.items():
        mine = merged.get(name, "").strip()
        if name.startswith("AI ") or not value.strip() or mine == value.strip():
            continue
        if not mine or (name == "Application Status" and mine.casefold() == "not applied"):
            merged[name] = value
        elif name == "User Notes":
            merged[name] = f"{merged[name]}\n{value}"
    return merged


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _has_employer_check(apply_url: str | None) -> bool:
    return apply_url is not None and employer_link(apply_url) is not None


def current_reject(review: dict[str, str], updated_at: str) -> bool:
    """An AI rejection of the posting as it stands; a changed posting needs a new review."""
    if review.get("AI Decision") != "Reject":
        return False
    try:
        reviewed, updated = datetime.fromisoformat(review.get("AI Reviewed At", "")), datetime.fromisoformat(updated_at)
    except ValueError:
        return False  # A missing or invalid timestamp leaves the job unreviewed.
    return reviewed.tzinfo is not None and updated.tzinfo is not None and reviewed >= updated


def _unwanted(review: dict[str, str], updated_at: str) -> bool:
    status = review.get("Application Status", "").strip().casefold()
    applied = status == "applied" or bool(review.get("Applied At", "").strip())
    return status == "skip" or (current_reject(review, updated_at) and not applied)


def best_url(job_url: str, links: list[sqlite3.Row]) -> str:
    """The link to show: the employer's page, else a listing not known to be gone.

    Employer pages come first even when an aggregator is still live: applications end up
    there anyway, and a dead employer page is worth seeing right away.
    """
    live = sorted((link for link in links if link["gone_at"] is None),
                  key=lambda link: link["source"] in UNCHECKABLE_SOURCES)
    employer = [link["url"] for link in live if link["source"] in FULL_LISTING_SOURCES]
    employer += [link["apply_url"] for link in links if link["apply_url"]]
    if employer:
        return str(employer[0])
    urls = [str(link["url"]) for link in live]
    return job_url if job_url in urls or not urls else urls[0]


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Requisition key -> job IDs, built on first use and kept current by upsert.
        self._requisitions: dict[str, set[str]] | None = None
        self.conn = sqlite3.connect(path, timeout=60)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(jobs)")}
        for column in ("closed_at", "liveness_checked_at", "excluded_at", "description_attempted_at"):
            if column not in columns:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} TEXT")
        if "liveness_alive_streak" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN liveness_alive_streak INTEGER NOT NULL DEFAULT 0")
        if "closed_by_employer" not in columns:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN closed_by_employer INTEGER NOT NULL DEFAULT 0")
        rejected_sql = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='rejected_postings'").fetchone()["sql"]
        if "'job_type'" not in rejected_sql:
            # SQLite can't alter a CHECK constraint; rebuild the table with the current schema in one
            # transaction, so an interrupted copy can't leave an empty table that looks migrated.
            self.conn.executescript("BEGIN; ALTER TABLE rejected_postings RENAME TO rejected_postings_old;"
                                    + SCHEMA + """INSERT INTO rejected_postings SELECT * FROM rejected_postings_old;
                                    DROP TABLE rejected_postings_old; COMMIT;""")
        source_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(job_sources)")}
        for column in ("raw", "apply_url", "gone_at"):
            if column not in source_columns:
                self.conn.execute(f"ALTER TABLE job_sources ADD COLUMN {column} TEXT")
        self.conn.create_function("has_employer_check", 1, _has_employer_check, deterministic=True)
        version = self.conn.execute("SELECT value FROM meta WHERE key='content_hash_version'").fetchone()
        if version is None or version["value"] != "3":
            self.conn.executemany(
                "UPDATE jobs SET content_hash=? WHERE job_id=?",
                [(content_hash(row["title"], row["description"], company=row["company"], city=row["city"],
                               location=row["location"], salary=row["salary"], job_type=row["job_type"]), row["job_id"])
                 for row in self.conn.execute("SELECT * FROM jobs")],
            )
            self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('content_hash_version', '3')")
        if not self.get_meta("posting_pay_v2"):
            # Employer overlays can supply the only description containing pay.
            for record in self.conn.execute("SELECT job_id FROM jobs").fetchall():
                self.refresh_evidence(record["job_id"], now_iso())
            self.set_meta("posting_pay_v2", "1")
        if not self.get_meta("repost_cleanup_v1"):
            # Saved before these were recognized. Clearing the text drops the review that judged it.
            self.conn.execute("UPDATE job_sources SET apply_url=NULL WHERE apply_url LIKE 'https://%.whatjobs.com/%'")
            for record in self.conn.execute("SELECT job_id FROM jobs WHERE description=?", (SHARE_BOX,)).fetchall():
                self.conn.execute("UPDATE jobs SET description='' WHERE job_id=?", (record["job_id"],))
                self.refresh_evidence(record["job_id"], now_iso())
            self.set_meta("repost_cleanup_v1", "1")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def upsert(self, job: Job, now: str, *, raw: str | None = None, seen: bool = True,
               first_seen: str | None = None, last_seen: str | None = None) -> UpsertResult:
        """Merge a normalized job. `seen=False` replays raw data without changing recency or closure.

        Sightings reopen closed jobs for a recheck, except that aggregators keep listing postings
        employers removed: a job its employer closed only reopens on the employer's listing, or
        once a week so a requisition reopened at the same URL, or a wrong answer, can recover.
        """
        c = self.conn
        mapped = c.execute(
            "SELECT job_id, json_extract(raw, '$.salary') AS salary FROM job_sources WHERE source=? AND source_id=?",
            (job.source, job.source_id)).fetchone()
        posted = job.posted_date.isoformat() if job.posted_date else None
        keys = source_requisitions(job.source, job.url, job.apply_url)
        same_requisition = None if mapped else self._same_requisition(keys, job)
        job_id: str = mapped["job_id"] if mapped else same_requisition or make_job_id(job)
        if not mapped:
            rejected = c.execute("SELECT first_seen FROM rejected_postings WHERE source=? AND source_id=?",
                                 (job.source, job.source_id)).fetchone()
            if rejected and first_seen is None:
                first_seen = rejected["first_seen"]
        if not mapped and not same_requisition:
            other = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            text = matching_text(job.description)
            if other and (not text or text != matching_text(other["description"])
                          or not norm_company(job.company) or norm_company(job.company) != norm_company(other["company"])
                          or norm_title(job.title) != norm_title(other["title"]) or job.city != other["city"]
                          or other["closed_at"] or not close_dates(posted, other["posted_date"])
                          or not compatible(vars(job), other)
                          or conflicts(keys, self.job_requisitions(job_id))
                          or c.execute("SELECT 1 FROM job_sources WHERE job_id=? AND source=?",
                                       (job_id, job.source)).fetchone()):
                # Company, title and metro are candidates, never proof. Wait for detail.
                job_id = make_job_id(job, distinct=True)
        c.execute(
            """INSERT INTO job_sources (source, source_id, job_id, url, first_seen, last_seen, raw, apply_url)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (source, source_id) DO UPDATE SET
               last_seen=CASE WHEN ? THEN excluded.last_seen ELSE job_sources.last_seen END,
               url=excluded.url, raw=excluded.raw, apply_url=coalesce(excluded.apply_url, job_sources.apply_url),
               gone_at=CASE WHEN ? THEN NULL ELSE job_sources.gone_at END""",
            (job.source, job.source_id, job_id, job.url, first_seen or now, last_seen or now,
             raw if raw is not None else job_json(job), external_apply_url(job.apply_url) or None, seen,
             # A full listing proves the posting is live; aggregators' search results don't.
             seen and job.source in FULL_LISTING_SOURCES),
        )
        c.execute("DELETE FROM rejected_postings WHERE source=? AND source_id=?", (job.source, job.source_id))
        if self._requisitions is not None:
            for key in keys:
                self._requisitions[key].add(job_id)
        incoming = source_salary(job.source, job.salary)
        row = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            h = self._hash(job_id, job.title, job.description, company=job.company, city=job.city,
                             location=job.location, salary=incoming, job_type=job.job_type)
            c.execute(
                """INSERT INTO jobs (job_id, primary_source, title, company, city, location, description,
                   posted_date, salary, job_type, url, content_hash, first_seen, last_seen, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (job_id, job.source, job.title, job.company, job.city, job.location, job.description,
                 posted, incoming, job.job_type, job.url, h, first_seen or now, last_seen or now, now),
            )
            return "new"

        # One posting of the primary source supplies the fields, even when the source relists it
        # under new ids, so two listings can't keep overwriting each other's text.
        primary = job.source == row["primary_source"] and c.execute(
            "SELECT source_id FROM job_sources WHERE job_id=? AND source=? ORDER BY first_seen, source_id LIMIT 1",
            (job_id, job.source)).fetchone()["source_id"] == job.source_id
        salary = row["salary"]
        prior = clean(mapped["salary"]) if mapped else ""
        if incoming != prior or (incoming and incoming != salary):
            # Rebuild from current source values so a corrected figure removes the conflict.
            salaries = c.execute(
                """SELECT source, json_extract(raw, '$.salary') FROM job_sources
                   WHERE job_id=? AND raw IS NOT NULL ORDER BY first_seen, source, source_id""", (job_id,))
            # LinkedIn detail pay may only exist in the merged job, outside the search snapshots.
            replaced = {prior, source_salary(job.source, prior)}
            retained = [value for value in salary.split(" | ") if value not in replaced]
            salary = merge_salaries(*(source_salary(source, pay) for source, pay in salaries), *retained)
        merged: dict[str, str] = {
            "title": job.title if primary else row["title"],
            "company": (job.company or row["company"]) if primary else row["company"],
            "location": (job.location or row["location"]) if primary else row["location"],
            "description": job.description if (job.description and (primary or not row["description"]))
            else row["description"],
            "salary": salary,
            "job_type": (job.job_type or row["job_type"]) if primary else row["job_type"] or job.job_type,
            "city": job.city if primary else row["city"],
        }
        h = self._hash(job_id, **merged)
        changed = h != row["content_hash"]
        reopen = seen and (not row["closed_by_employer"] or job.source in FULL_LISTING_SOURCES
                           or datetime.fromisoformat(now) - datetime.fromisoformat(row["closed_at"])
                           >= EMPLOYER_CLOSURE_RECHECK)
        c.execute(
            """UPDATE jobs SET title=:title, company=:company, location=:location, description=:description,
               salary=:salary, job_type=:job_type, city=:city, posted_date=coalesce(posted_date, :posted),
               content_hash=:hash, closed_at=CASE WHEN :reopen THEN NULL ELSE closed_at END,
               closed_by_employer=CASE WHEN :reopen THEN 0 ELSE closed_by_employer END,
               liveness_checked_at=CASE WHEN :reopen AND closed_at IS NOT NULL THEN NULL
                                        ELSE liveness_checked_at END,
               last_seen=CASE WHEN :seen THEN :now ELSE last_seen END,
               updated_at=CASE WHEN :changed THEN :now ELSE updated_at END
               WHERE job_id=:job_id""",
            {**merged, "posted": posted, "hash": h, "now": now, "changed": changed, "seen": seen,
             "reopen": reopen, "job_id": job_id},
        )
        return "changed" if changed else "seen"

    def _verified_keys(self, keys: set[str], title: str) -> set[str]:
        resolved = set()
        for key in keys:
            if key.startswith("dayforce:"):
                row = self.conn.execute("SELECT req_id FROM employer_details WHERE posting=? AND title=?",
                                        (key, norm_title(title))).fetchone()
                if row and row["req_id"]:
                    key = key.split("|")[0] + "|req-" + row["req_id"]
            resolved.add(key)
        return resolved

    def _effective(self, job_id: str, title: str, description: str, salary: str) -> tuple[str, str]:
        """Keep search fields as fallback. The sheet, review and hash use the same evidence."""
        if _ZERO_PAY.match(salary) or " | " in salary:
            salary = merge_salaries(salary)
        keys = self.job_requisitions(job_id)
        if not conflicts(self._verified_keys(keys, title), set()):
            for key in sorted(keys):
                detail = self.conn.execute(
                    "SELECT description, salary FROM employer_details WHERE posting=? AND title=?",
                    (key, norm_title(title))).fetchone()
                if detail and (detail["description"] or detail["salary"]):
                    if description and detail["description"] and not compatible(
                            {"description": description, "job_type": "", "location": ""},
                            {"description": detail["description"], "job_type": "", "location": ""}):
                        continue
                    description = detail["description"] or description
                    if detail["salary"]:
                        salary = (merge_salaries(detail["salary"], salary)
                                  if salary.startswith("Employer:") else detail["salary"])
                    break
        if not salary or unverified_salary(salary):
            pay = description_salary(description, strict=True)
            if pay:
                salary = "Description: " + pay
            elif re.search(r"\d,\d{3} (?:CAD|USD) hourly$", salary):
                salary = ""  # implausible legacy extraction, retain the original text
        return description, salary

    def _hash(self, job_id: str, title: str, description: str, *, salary: str, **fields: str) -> str:
        description, salary = self._effective(job_id, title, description, salary)
        description = re.sub(r"(?m)^Posting expires: [^\n]+\n?", "", description).rstrip()
        return content_hash(title, description, salary=salary, **fields)

    def refresh_evidence(self, job_id: str, now: str) -> None:
        """A changed link or employer page can change the review without a new search."""
        row = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        h = self._hash(job_id, row["title"], row["description"], company=row["company"], city=row["city"],
                       location=row["location"], salary=row["salary"], job_type=row["job_type"])
        if h != row["content_hash"]:
            self.conn.execute("UPDATE jobs SET content_hash=?, updated_at=? WHERE job_id=?", (h, now, job_id))

    def commit(self) -> None:
        self.conn.commit()

    def job_requisitions(self, job_id: str) -> set[str]:
        """Requisitions of a stored job's current source links."""
        return {key for row in self.conn.execute("SELECT source, url, apply_url FROM job_sources WHERE job_id=?",
                                                 (job_id,))
                for key in source_requisitions(row["source"], row["url"], row["apply_url"])}

    def _requisition_index(self) -> dict[str, set[str]]:
        """Requisition -> job IDs, for finding candidates; links can change, so callers recheck them."""
        if self._requisitions is None:
            self._requisitions = defaultdict(set)
            for row in self.conn.execute("SELECT source, url, apply_url, job_id FROM job_sources"):
                for key in source_requisitions(row["source"], row["url"], row["apply_url"]):
                    self._requisitions[key].add(row["job_id"])
        return self._requisitions

    def _same_requisition(self, keys: set[str], job: Job) -> str | None:
        """The oldest stored job with one of these requisitions, the same title and city, and no
        other requisition in the same ATS tenant."""
        if not keys:
            return None
        index = self._requisition_index()
        ids = sorted(set().union(*(index.get(key, set()) for key in keys)))
        rows = self.conn.execute(f"SELECT * FROM jobs WHERE job_id IN ({','.join('?' * len(ids))})"
                                 " ORDER BY first_seen, job_id", ids).fetchall()
        for row in rows:
            if (norm_title(row["title"]), row["city"]) == (norm_title(job.title), job.city):
                current = self.job_requisitions(row["job_id"])
                if keys & current and not conflicts(keys, current) and compatible(vars(job), row):
                    return str(row["job_id"])
        return None

    def merge_duplicates(self, now: str) -> int:
        """Fold stored jobs with the same employer requisition, title and city into one; return merges.

        One requisition advertised in several cities stays one job per city, like any other posting,
        so each city keeps its own row and review. Jobs whose links name different requisitions in
        the same ATS tenant never merge, even through a third job.

        Runs during sheet sync, after the sheet's reviewer values are backed up and before the
        rebuild, so no sheet edit is lost. The keeper is the job with the most reviewer work
        (Applied, then an Applied At date, then Skip, then other edits), else the oldest. It takes
        every source link, blank fields and reviewer values the duplicate had; its own AI values stay.
        """
        self._requisitions = None
        jobs = {row["job_id"]: row for row in self.conn.execute("SELECT * FROM jobs")}
        keys: dict[str, set[str]] = defaultdict(set)
        for row in self.conn.execute("SELECT source, url, apply_url, job_id FROM job_sources"):
            keys[row["job_id"]] |= source_requisitions(row["source"], row["url"], row["apply_url"])
        parent = {job_id: job_id for job_id in jobs}

        def root(job_id: str) -> str:
            while parent[job_id] != job_id:
                job_id = parent[job_id]
            return job_id

        # A description often arrives after the search. Only identical text across
        # different sources can join rows without a shared employer identifier.
        texts: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
        sources: defaultdict[str, set[str]] = defaultdict(set)
        for link in self.conn.execute("SELECT source, job_id FROM job_sources"):
            sources[link["job_id"]].add(link["source"])
        for job_id, job in jobs.items():
            body = matching_text(job["description"])
            company = norm_company(job["company"])
            if body and company and not job["closed_at"] and not job["excluded_at"]:
                texts[company, body].add(job_id)
        # Different Dayforce posting numbers can publish the same underlying
        # requisition. Trust that association only after reading both postings.
        verified_ids: defaultdict[str, set[str]] = defaultdict(set)
        for job_id, postings in keys.items():
            keys[job_id] = self._verified_keys(postings, jobs[job_id]["title"])
            for posting in keys[job_id]:
                verified_ids[posting].add(job_id)
        candidates = [(ids, True) for ids in verified_ids.values() if len(ids) > 1]
        candidates.extend((ids, False) for ids in texts.values() if len(ids) > 1)
        for ids, verified in candidates:
            alike: defaultdict[tuple[str, str], list[str]] = defaultdict(list)
            for job_id in sorted(ids):
                alike[norm_title(jobs[job_id]["title"]), jobs[job_id]["city"]].append(job_id)
            for same in alike.values():
                for i, job_id in enumerate(same):
                    # Join the first compatible earlier job: a conflicting legacy row mustn't block the rest.
                    for earlier in same[:i]:
                        first, other = root(earlier), root(job_id)
                        if first == other:
                            break
                        if not verified and (sources[first] & sources[other] or not close_dates(
                                jobs[first]["posted_date"], jobs[other]["posted_date"])):
                            continue
                        if not conflicts(keys[first], keys[other]) and compatible(jobs[first], jobs[other]):
                            sources[first] |= sources[other]
                            parent[other] = first
                            keys[first] |= keys[other]
                            break
        groups: defaultdict[str, list[str]] = defaultdict(list)
        for job_id in jobs:
            groups[root(job_id)].append(job_id)
        reviews = self.reviews()
        merged = 0
        for members in groups.values():
            if len(members) < 2:
                continue
            members.sort(key=lambda i: (application_rank(reviews.get(i, {})), jobs[i]["first_seen"], i))
            keeper = members[0]
            for duplicate in members[1:]:
                log.info("merging job %s into %s: %s at %s (matching posting)", duplicate, keeper,
                         jobs[keeper]["title"], jobs[keeper]["company"])
                self._merge_job(jobs[keeper], jobs[duplicate], reviews, now)
                jobs[keeper] = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (keeper,)).fetchone()
                merged += 1
        self._requisitions = None
        self.conn.commit()
        return merged

    def _merge_job(self, keeper: sqlite3.Row, duplicate: sqlite3.Row, reviews: dict[str, dict[str, str]],
                   now: str) -> None:
        """Move `duplicate`'s links and reviewer values onto `keeper`, then delete it."""
        c, keep_id, drop_id = self.conn, keeper["job_id"], duplicate["job_id"]
        fields = {name: keeper[name] or duplicate[name] for name in ("description", "job_type")}
        fields["salary"] = merge_salaries(keeper["salary"], duplicate["salary"])
        c.execute("UPDATE job_sources SET job_id=? WHERE job_id=?", (keep_id, drop_id))
        h = self._hash(keep_id, keeper["title"], fields["description"], company=keeper["company"], city=keeper["city"],
                         location=keeper["location"], salary=fields["salary"], job_type=fields["job_type"])
        # Open while either posting is: a stale closure can't hide a live posting, and closure checks
        # (which now see both postings' links) settle the job again.
        closed = keeper["closed_at"] is not None and duplicate["closed_at"] is not None
        c.execute(
            """UPDATE jobs SET description=:description, salary=:salary, job_type=:job_type,
               posted_date=coalesce(posted_date, :posted), content_hash=:hash,
               updated_at=CASE WHEN content_hash != :hash THEN :now ELSE updated_at END,
               first_seen=CASE WHEN julianday(:first_seen) < julianday(first_seen) THEN :first_seen ELSE first_seen END,
               last_seen=CASE WHEN julianday(:last_seen) > julianday(last_seen) THEN :last_seen ELSE last_seen END,
               description_checked_at=coalesce(description_checked_at, :checked),
               closed_at=CASE WHEN :closed THEN closed_at END,
               closed_by_employer=CASE WHEN :closed THEN max(closed_by_employer, :by_employer) ELSE 0 END,
               liveness_checked_at=CASE WHEN :closed OR closed_at IS NULL THEN liveness_checked_at END,
               liveness_alive_streak=CASE WHEN :closed OR closed_at IS NULL THEN liveness_alive_streak ELSE 0 END
               WHERE job_id=:job_id""",
            {**fields, "posted": duplicate["posted_date"], "hash": h, "now": now,
             "first_seen": duplicate["first_seen"], "last_seen": duplicate["last_seen"],
             "checked": duplicate["description_checked_at"], "closed": closed,
             "by_employer": duplicate["closed_by_employer"], "job_id": keep_id},
        )
        if drop_id in reviews:
            reviews[keep_id] = merge_reviews(reviews.get(keep_id, {}), reviews.pop(drop_id))
            c.execute("""INSERT INTO reviews (job_id, data, updated_at) VALUES (?, ?, ?) ON CONFLICT (job_id)
                         DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at""",
                      (keep_id, json.dumps(reviews[keep_id]), now))
        # AI notes naming the deleted job as canonical now mean the kept one, which is that posting.
        stale = f"Duplicate of {drop_id}. "
        for job_id, review in reviews.items():
            if review.get("AI Notes", "").startswith(stale):
                prefix = "" if job_id == keep_id else f"Duplicate of {keep_id}. "
                review["AI Notes"] = prefix + review["AI Notes"].removeprefix(stale)
                c.execute("UPDATE reviews SET data=? WHERE job_id=?", (json.dumps(review), job_id))
        for table in ("reviews", "ai_results", "jobs"):
            c.execute(f"DELETE FROM {table} WHERE job_id=?", (drop_id,))

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def previous_posting(self, source: str, source_id: str) -> Job | None:
        """Recover only this listing's details, never pay merged from another board."""
        row = self.conn.execute(
            """SELECT raw FROM job_sources WHERE source=?1 AND source_id=?2
               UNION ALL SELECT raw FROM rejected_postings WHERE source=?1 AND source_id=?2""",
            (source, source_id)).fetchone()
        return job_from_json(row["raw"]) if row and row["raw"] else None

    def reject(self, job: Job, raw: str, reason: RejectionReason, now: str, *, seen: bool = True) -> None:
        self.conn.execute(
            """INSERT INTO rejected_postings (source, source_id, raw, reason, first_seen, last_seen)
               VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (source, source_id) DO UPDATE SET
               raw=excluded.raw, reason=excluded.reason,
               last_seen=CASE WHEN ? THEN excluded.last_seen ELSE rejected_postings.last_seen END""",
            (job.source, job.source_id, raw, reason, now, now, seen),
        )

    def prune_rejected(self, now: str) -> int:
        cutoff = (datetime.fromisoformat(now) - timedelta(days=60)).isoformat()
        return self.conn.execute("DELETE FROM rejected_postings WHERE julianday(last_seen) < julianday(?)",
                                 (cutoff,)).rowcount

    def missing_descriptions(self, source: str, limit: int | None = None) -> list[DescriptionTarget]:
        """Pending descriptions for `source`: untried newest first, then oldest failed attempts."""
        rows = self.conn.execute(
            """SELECT j.job_id, s.source_id, s.url, j.description_attempted_at
               FROM jobs j JOIN job_sources s ON s.job_id = j.job_id
               WHERE s.source=? AND j.description='' AND j.description_checked_at IS NULL
                   AND j.excluded_at IS NULL AND j.closed_at IS NULL
               GROUP BY j.job_id ORDER BY j.description_attempted_at IS NOT NULL,
                   j.description_attempted_at, j.first_seen DESC LIMIT ?""",
            (source, -1 if limit is None else limit),
        ).fetchall()
        return [DescriptionTarget(r["job_id"], r["source_id"], r["url"], r["description_attempted_at"])
                for r in rows]

    def described_urls(self, source: str) -> list[tuple[str, str, str]]:
        """(source URL, description, salary) for every described job seen on `source`."""
        rows = self.conn.execute(
            """SELECT s.url, j.description, j.salary FROM jobs j JOIN job_sources s ON s.job_id = j.job_id
               WHERE s.source=? AND j.description<>''""",
            (source,),
        ).fetchall()
        return [(r["url"], r["description"], r["salary"]) for r in rows]

    def record_description_attempt(self, job_id: str, now: str) -> None:
        """Move a failed fetch behind other pending descriptions without marking it checked."""
        self.conn.execute("UPDATE jobs SET description_attempted_at=? WHERE job_id=?", (now, job_id))
        self.conn.commit()

    def set_description(self, job_id: str, description: str, now: str, salary: str = "", *,
                        source: str = "", source_id: str = "") -> None:
        """Store a fetched description. Detail pay can fill missing or unverified pay."""
        row = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if source and description:
            self.conn.execute(
                """INSERT OR REPLACE INTO source_details(source,source_id,description,salary,checked_at)
                   VALUES (?,?,?,?,?)""", (source, source_id, description, salary, now))
        salary = merge_salaries(row["salary"], salary)
        h = self._hash(job_id, row["title"], description, company=row["company"], city=row["city"],
                         location=row["location"], salary=salary, job_type=row["job_type"])
        self.conn.execute(
            """UPDATE jobs SET description=?, salary=?, description_checked_at=?, content_hash=?,
               updated_at=CASE WHEN content_hash != ? THEN ? ELSE updated_at END WHERE job_id=?""",
            (description, salary, now, h, h, now, job_id),
        )
        self.conn.commit()

    def _liveness_reviews(self) -> dict[str, dict[str, str]]:
        reviews = self.reviews()
        # Published AI decisions can be newer than the last Sheet backup. Unpublished results
        # do not supersede it; a later backup also preserves manual decision edits and clears.
        for result in self.conn.execute(
            """SELECT a.job_id, a.fields FROM ai_results a LEFT JOIN reviews r ON r.job_id=a.job_id
               WHERE a.written_at IS NOT NULL
                   AND julianday(a.written_at) > coalesce(julianday(r.updated_at), 0)
               ORDER BY julianday(a.written_at), a.rowid"""
        ):
            fields = json.loads(result["fields"])
            reviews.setdefault(result["job_id"], {}).update({
                "AI Decision": fields["decision"], "AI Reviewed At": fields["reviewed_at"],
            })
        return reviews

    def indeed_controls(self, due: set[str], limit: int) -> list[str]:
        """Recent non-due links for checking that Indeed still returns live jobs in a small batch."""
        reviews = self._liveness_reviews()
        controls: list[str] = []
        for row in self.conn.execute(
            """SELECT s.source_id, j.job_id, j.updated_at FROM job_sources s JOIN jobs j USING(job_id)
               WHERE s.source='indeed' AND s.gone_at IS NULL AND j.closed_at IS NULL AND j.excluded_at IS NULL
               ORDER BY julianday(s.last_seen) DESC"""
        ):
            if row["source_id"] in due or _unwanted(reviews.get(row["job_id"], {}), row["updated_at"]):
                continue
            controls.append(row["source_id"])
            if len(controls) >= limit:
                break
        return controls

    def liveness_candidates(self, now: str, *, zip_recruiter: bool = False) -> list[LivenessTarget]:
        """Included open jobs due for closure checks, least recently checked first, then stalest.

        Excluded jobs, skipped jobs and current AI rejects spend no requests. Applied jobs remain
        eligible, and a changed posting resumes checks until it has a current review again.
        Uncheckable-only skips and rejects still close after 30 days unseen, since that needs no request.

        Indeed-only checks are due daily. For other jobs each consecutive "alive" answer beyond
        the first doubles the wait from one day up to four days to save requests. Ordering by
        staleness alone let stale jobs that keep answering "alive" use the budget and starve the rest.

        Full-listing sources must also be missing from their listings for CLOSED_AFTER;
        a recent sighting there already proves the job is open. Uncheckable links are
        omitted, but an apply URL we can check makes even an uncheckable-only job checkable.

        With `zip_recruiter` (a proxy is set), a wanted job with no other evidence also gets its
        ZipRecruiter link checked once no link has been seen for CLOSED_AFTER. Its 30-day rule
        still closes it on time without a request, whatever its backoff.
        """
        cutoff = (datetime.fromisoformat(now) - CLOSED_AFTER).isoformat()
        uncheckable_cutoff = (datetime.fromisoformat(now) - UNCHECKABLE_CLOSED_AFTER).isoformat()

        def names(sources: frozenset[str] | set[str]) -> str:  # code constants, safe to inline
            return ",".join(f"'{source}'" for source in sorted(sources))

        checkable = FULL_LISTING_SOURCES | DIRECT_CHECK_SOURCES
        rows = self.conn.execute(
            f"""SELECT j.job_id, j.updated_at, max(julianday(s.last_seen)) <= julianday(:uncheckable) AS long_unseen,
                    max(s.source IN ({names(checkable)}) OR has_employer_check(s.apply_url)) AS has_checkable_source,
                    :zip_recruiter AND max(s.source='zip_recruiter') AS has_zip_recruiter,
                    (j.liveness_checked_at IS NULL OR julianday(j.liveness_checked_at)
                        <= julianday(:now) - CASE WHEN max(s.source='indeed')
                           AND NOT max(s.source IN ({names(checkable - {"indeed"})}) OR has_employer_check(s.apply_url))
                           THEN 1 ELSE 1 << min(max(j.liveness_alive_streak - 1, 0), 2) END) AS due
                FROM jobs j JOIN job_sources s ON s.job_id=j.job_id
                WHERE j.excluded_at IS NULL AND j.closed_at IS NULL
                GROUP BY j.job_id
                HAVING min(s.source IN ({names(checkable | UNCHECKABLE_SOURCES)}))=1
                    AND CASE WHEN has_checkable_source
                        THEN due AND coalesce(max(CASE WHEN s.source IN ({names(FULL_LISTING_SOURCES)})
                                                  THEN julianday(s.last_seen) END), 0) < julianday(:cutoff)
                        WHEN has_zip_recruiter
                        THEN long_unseen OR (due AND max(julianday(s.last_seen)) < julianday(:cutoff))
                        ELSE long_unseen END
                ORDER BY coalesce(julianday(j.liveness_checked_at), 0), max(julianday(s.last_seen)), j.job_id""",
            {"uncheckable": uncheckable_cutoff, "now": now, "cutoff": cutoff, "zip_recruiter": zip_recruiter},
        ).fetchall()
        reviews = self._liveness_reviews()
        result = []
        for row in rows:
            unwanted = _unwanted(reviews.get(row["job_id"], {}), row["updated_at"])
            if row["has_checkable_source"] and unwanted:
                continue
            # A wanted ZipRecruiter-only job is checked there until the 30-day rule closes it.
            zip_recruiter_check = (bool(row["has_zip_recruiter"]) and not row["has_checkable_source"]
                                   and not row["long_unseen"])
            if zip_recruiter_check and unwanted:
                continue
            result.append(self.liveness_target(row["job_id"], bool(row["long_unseen"]), zip_recruiter_check))
        return result

    def liveness_target(self, job_id: str, long_unseen: bool, zip_recruiter_check: bool = False) -> LivenessTarget:
        links = self.conn.execute("SELECT source, source_id, url, apply_url FROM job_sources WHERE job_id=? "
                                  "ORDER BY first_seen, source_id", (job_id,)).fetchall()
        return LivenessTarget(
            job_id,
            [SourceLink(s["source"], s["source_id"], s["url"]) for s in links
             if s["source"] not in UNCHECKABLE_SOURCES
             or (zip_recruiter_check and s["source"] == "zip_recruiter")],
            [s["apply_url"] for s in links if s["apply_url"]],
            long_unseen,
        )

    def record_liveness(self, job_id: str, result: Liveness, now: str, *, by_employer: bool = False,
                        preferred_url: str = "") -> None:
        """Status changes leave material content and its update timestamp untouched."""
        self.conn.execute(
            """UPDATE jobs SET liveness_checked_at=:now,
               liveness_alive_streak=CASE :result WHEN 'alive' THEN liveness_alive_streak + 1
                                                  WHEN 'gone' THEN 0 ELSE liveness_alive_streak END,
               closed_by_employer=:by_employer,
               url=CASE WHEN primary_source='indeed' AND :url!='' THEN :url ELSE url END,
               closed_at=CASE WHEN :result='gone' THEN :now ELSE closed_at END WHERE job_id=:job_id""",
            {"now": now, "result": result, "job_id": job_id, "by_employer": by_employer, "url": preferred_url},
        )
        self.conn.commit()

    def record_link(self, link: SourceLink, result: Liveness, now: str) -> None:
        """Remember one link's answer, so the sheet can avoid a dead link while a job stays open.

        A sighting doesn't clear it: Indeed search can still list expired postings.
        """
        if result != "unknown":
            self.conn.execute("UPDATE job_sources SET gone_at=? WHERE source=? AND source_id=?",
                              (now if result == "gone" else None, link.source, link.source_id))

    def record_apply_url(self, source: str, source_id: str, apply_url: str) -> None:
        """Replace a link's apply URL; blank means applications no longer leave the aggregator."""
        row = self.conn.execute("SELECT job_id,apply_url FROM job_sources WHERE source=? AND source_id=?",
                                (source, source_id)).fetchone()
        if row and row["apply_url"] != (apply_url or None):
            self.conn.execute("UPDATE job_sources SET apply_url=? WHERE source=? AND source_id=?",
                              (apply_url or None, source, source_id))
            self._requisitions = None
            self.refresh_evidence(row["job_id"], now_iso())

    def dropped_from_listing(self, link: SourceLink, now: str) -> bool:
        """The link's board answered within CLOSED_AFTER without it, so absence proves removal.

        Requiring a recent sighting of another posting on the same board means a board that
        fails, or left the config, can't look like every posting closing. Should a partial
        failure hide one posting for that long, its next sighting reopens the job.
        Source IDs are `<board>:<posting>`.
        """
        if link.source not in LISTING_ONLY_SOURCES:
            return False
        board = link.source_id.rpartition(":")[0] + ":"
        cutoff = (datetime.fromisoformat(now) - CLOSED_AFTER).isoformat()
        return self.conn.execute(
            """SELECT 1 FROM job_sources mine JOIN job_sources other
                   ON other.source=mine.source AND substr(other.source_id, 1, ?)=?
               WHERE mine.source=? AND mine.source_id=? AND julianday(mine.last_seen) < julianday(?)
                   AND julianday(other.last_seen) >= julianday(?) LIMIT 1""",
            (len(board), board, link.source, link.source_id, cutoff, cutoff),
        ).fetchone() is not None

    def visible_jobs(self) -> list[StoredJob]:
        """All currently included jobs, with a stable order for the sheet rebuild."""
        rows = self.conn.execute(
            """SELECT j.*, (SELECT group_concat(source || ' ' || url, char(10)) FROM job_sources s
                            WHERE s.job_id = j.job_id) AS sources
               FROM jobs j WHERE excluded_at IS NULL
               ORDER BY first_seen, job_id"""
        ).fetchall()
        links: dict[str, list[sqlite3.Row]] = {}
        for link in self.conn.execute(
                "SELECT job_id, source, url, apply_url, gone_at FROM job_sources ORDER BY first_seen, source"):
            links.setdefault(link["job_id"], []).append(link)
        return [
            StoredJob(
                job_id=r["job_id"], title=r["title"], company=r["company"], city=r["city"],
                location=r["location"], description=description, posted_date=r["posted_date"] or "",
                salary=salary, job_type=r["job_type"], url=best_url(r["url"], links.get(r["job_id"], [])),
                sources=r["sources"] or "",
                first_seen=r["first_seen"], updated_at=r["updated_at"], content_hash=r["content_hash"],
                status="Closed" if r["closed_at"] is not None else "",
            )
            for r in rows
            for description, salary in [self._effective(r["job_id"], r["title"], r["description"], r["salary"])]
        ]

    def reevaluate_exclusions(self, config: Config, now: str) -> int:
        """Hide jobs outside current filters, retaining their history and reviews. Undated jobs stay eligible."""
        cities = {city.name for city in config.cities}
        cutoff = ((datetime.fromisoformat(now).date() - timedelta(days=config.max_posting_age_days)).isoformat()
                  if config.max_posting_age_days is not None else None)
        excluded = 0
        rows = self.conn.execute(
            "SELECT job_id, city, location, title, description, company, job_type, posted_date FROM jobs")
        for row in rows.fetchall():
            passes = (row["city"] in cities and not too_far(row["location"], config.too_far_locations)
                      and title_relevant(row["title"], row["description"], config.title_keywords)
                      and not title_excluded(row["title"], config.exclude_title_keywords,
                                             config.exclude_title_exceptions)
                      and not title_matches(row["company"], config.exclude_companies)
                      and not part_time_only(row["job_type"])
                      and (cutoff is None or not row["posted_date"] or row["posted_date"] >= cutoff))
            excluded += not passes
            self.conn.execute(
                "UPDATE jobs SET excluded_at=CASE WHEN ? THEN NULL ELSE coalesce(excluded_at, ?) END WHERE job_id=?",
                (passes, now, row["job_id"]),
            )
        self.conn.commit()
        return excluded

    def reviewer_columns(self) -> list[str] | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key='reviewer_columns'").fetchone()
        return json.loads(row["value"]) if row else None

    def reviews(self) -> dict[str, dict[str, str]]:
        return {row["job_id"]: json.loads(row["data"]) for row in self.conn.execute("SELECT job_id, data FROM reviews")}

    def sheet_rebuild_pending(self) -> bool:
        return self.conn.execute("SELECT 1 FROM meta WHERE key='sheet_rebuild_pending'").fetchone() is not None

    def finish_sheet_rebuild(self) -> None:
        self.conn.execute("DELETE FROM meta WHERE key='sheet_rebuild_pending'")
        self.conn.commit()

    def backup_reviews(self, columns: list[str], reviews: dict[str, dict[str, str]], now: str) -> int:
        """Commit reviewer values and header order before any sheet writes. Return unknown job count."""
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('reviewer_columns', ?) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
            (json.dumps(columns),),
        )
        self.conn.executemany(
            """INSERT INTO reviews (job_id, data, updated_at) VALUES (?, ?, ?)
               ON CONFLICT (job_id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at""",
            [(job_id, json.dumps(data), now) for job_id, data in reviews.items()],
        )
        if "AI Reviewed At" in columns:
            self.conn.executemany("UPDATE jobs SET ai_reviewed_at=? WHERE job_id=?",
                                  [(data["AI Reviewed At"] or None, job_id) for job_id, data in reviews.items()])
        known = {row["job_id"] for row in self.conn.execute("SELECT job_id FROM jobs")}
        # A failed rebuild can temporarily pair new IDs with old reviewer cells.
        self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('sheet_rebuild_pending', '1')")
        self.conn.commit()
        return len(reviews.keys() - known)

    def start_run(self, now: str) -> int:
        cur = self.conn.execute("INSERT INTO runs (started_at) VALUES (?)", (now,))
        self.conn.commit()
        return cur.lastrowid or 0

    def finish_run(self, run_id: int, now: str, stats: dict[str, object]) -> None:
        self.conn.execute("UPDATE runs SET finished_at=?, stats=? WHERE id=?", (now, json.dumps(stats), run_id))
        self.conn.commit()

    def last_finished_run(self) -> str | None:
        row = self.conn.execute("SELECT max(started_at) AS t FROM runs WHERE finished_at IS NOT NULL").fetchone()
        return row["t"] if row else None
