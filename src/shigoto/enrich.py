"""Fill in missing descriptions one detail page at a time, capped per run.

LinkedIn, ZipRecruiter and Job Bank search results carry no description. Retry missing
descriptions, capped per source. LinkedIn fetches stop at the first sign of blocking. ZipRecruiter
requires a Cloudflare clearance and skips failed jobs for later retry. It lists one posting under
several search keys, so its jobs are grouped by posting and each posting is fetched once.
"""

from __future__ import annotations

import logging
import random
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta

import requests

from shigoto import employer_detail
from shigoto.config import Config
from shigoto.employer import requisition, url_host
from shigoto.normalize import norm_title
from shigoto.text import unverified_salary
from shigoto.db import FULL_LISTING_SOURCES, DescriptionTarget, Store, now_iso
from shigoto.http import RateLimited, RobotsDisallowed
from shigoto.sources import cloudflare, jobbank, linkedin_detail, ziprecruiter_detail

log = logging.getLogger(__name__)


def enrich_descriptions(store: Store, config: Config) -> dict[str, int]:
    d = config.descriptions
    return {
        "described_linkedin": _enrich(
            store, "linkedin", d.linkedin_max_per_run, lambda t: linkedin_detail.fetch_description(
                t.source_id, lambda url: store.record_apply_url("linkedin", t.source_id, url)),
            delay=0,  # linkedin_detail's session keeps requests 30s apart
        ),
        "described_jobbank": _enrich(
            store, "jobbank", d.jobbank_max_per_run, lambda t: (jobbank.fetch_description(t.url), ""), delay=0,
        ),
        "described_zip_recruiter": _enrich(
            store, "zip_recruiter", d.ziprecruiter_max_per_run,
            lambda t: ziprecruiter_detail.fetch_description(t.url, delay=d.ziprecruiter_delay_seconds),
            delay=d.ziprecruiter_delay_seconds, stop_on_failure=False,
            posting_key=ziprecruiter_detail.posting_key,
            # Fetches use the clearance this run's searches left; once it's gone they all would fail.
            available=lambda: cloudflare.current() is not None,
        ),
    }


def _enrich(store: Store, source: str, limit: int, fetch: Callable[[DescriptionTarget], tuple[str, str]],
            delay: float, stop_on_failure: bool = True, posting_key: Callable[[str], str] | None = None,
            available: Callable[[], bool] = lambda: True) -> int:
    """`fetch` returns (description, salary). Failed jobs stay unchecked and rotate behind other pending jobs.

    With `posting_key`, jobs whose URLs share a key are one posting: a blank job first copies an
    already described sibling's text, then each remaining posting costs one fetch and fills every
    pending job in its group. `limit` caps postings, not jobs. Fetching stops once `available` is
    false; copies from described siblings don't need it. Returns the number of jobs described.
    """
    done = 0
    attempted = 0
    groups: dict[str, list[DescriptionTarget]] = {}
    if posting_key:
        known = {posting_key(url): (text, salary) for url, text, salary in store.described_urls(source)}
        for target in store.missing_descriptions(source):
            key = posting_key(target.url)
            if key in known:
                text, salary = known[key]
                store.set_description(target.job_id, text, now_iso(), salary, source=source, source_id=target.source_id)
                done += 1
            else:
                groups.setdefault(key, []).append(target)
    else:
        groups = {t.job_id: [t] for t in store.missing_descriptions(source, limit)}
    # A posting rotates by its latest attempt, so a fresh duplicate listing cannot jump a failed
    # posting ahead of untried ones. The stable sort keeps newest-first order among untried postings.
    ordered = sorted(groups.values(), key=lambda g: max((t.attempted_at or "" for t in g), default=""))
    for group in ordered[:limit]:
        if not available():
            log.warning("%s descriptions unavailable; stopping for this run", source)
            break
        target = group[0]
        # Pace the next job after every outcome, including blocked or unrecognized pages.
        if attempted and delay:
            time.sleep(delay + random.uniform(0, delay / 2))
        attempted += 1
        salary = ""
        try:
            description, salary = fetch(target)
        except RateLimited:
            _record_attempt(store, group)
            log.warning("%s rate-limited a description fetch%s", source,
                        "; stopping for this run" if stop_on_failure else "")
            if stop_on_failure:
                break
            continue
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else 0
            if status not in (404, 410):
                _record_attempt(store, group)
                log.warning("%s job %s description fetch got HTTP %s%s", source, target.job_id, status,
                            "; stopping for this run" if stop_on_failure else "")
                if stop_on_failure:
                    break
                continue
            description = ""  # posting gone: mark checked so we don't retry
        except requests.RequestException:
            _record_attempt(store, group)
            log.exception("%s description fetch failed", source)
            if stop_on_failure:
                break
            continue
        except RobotsDisallowed:
            _record_attempt(store, group)
            log.exception("%s description fetch disallowed", source)
            break
        except ValueError:
            _record_attempt(store, group)
            # An unrecognized successful response is retryable, not a checked empty posting.
            log.exception("%s description parse failed", source)
            continue
        for job in group:
            store.set_description(job.job_id, description, now_iso(), salary, source=source, source_id=job.source_id)
        done += len(group)
    log.info("%s: completed %d description jobs from %d fetches", source, done, attempted)
    return done


def _record_attempt(store: Store, group: list[DescriptionTarget]) -> None:
    now = now_iso()
    for job in group:
        store.record_description_attempt(job.job_id, now)


def enrich_employers(store: Store, limit: int = 40) -> dict[str, int]:
    """Refresh active linked postings independently of the missing-description queue."""
    now = datetime.fromisoformat(now_iso())
    stats: Counter[str] = Counter()
    targets: defaultdict[tuple[str, str], list[str]] = defaultdict(list)
    candidates: list[tuple[int, str, str, str, str]] = []
    unsupported: Counter[str] = Counter()
    reviews = store.reviews()
    # Keep the raw evidence for inspection. After two weeks without verification,
    # fall back to the listing until the employer answers again.
    expired = store.conn.execute(
        """UPDATE employer_details SET description='', salary='', verified_at=NULL
           WHERE status!='ok' AND julianday(verified_at)<julianday(?)-14
           RETURNING posting""", (now.isoformat(),)).fetchall()
    expired_keys = {r[0] for r in expired}
    if expired_keys:
        for record in store.conn.execute("SELECT job_id FROM jobs").fetchall():
            if store.job_requisitions(record["job_id"]) & expired_keys:
                store.refresh_evidence(record["job_id"], now.isoformat())
    store.commit()
    for row in store.conn.execute(
            """SELECT j.job_id,j.title,j.salary,j.description='' AS missing,s.source,s.url,s.apply_url
               FROM jobs j JOIN job_sources s USING(job_id)
               WHERE j.closed_at IS NULL AND j.excluded_at IS NULL ORDER BY j.first_seen DESC"""):
        review = reviews.get(row["job_id"], {})
        if review.get("Application Status", "").strip().casefold() == "skip":
            continue
        url = row["apply_url"] or (row["url"] if row["source"] in FULL_LISTING_SOURCES else "")
        if not url:
            continue
        posting = requisition(url)
        if not posting or not employer_detail.supported(url):
            unsupported[url_host(url)] += 1
            continue
        key = posting, norm_title(row["title"])
        targets[key].append(row["job_id"])
        if len(targets[key]) > 1:
            continue
        previous = store.conn.execute(
            "SELECT status,checked_at FROM employer_details WHERE posting=? AND title=?", key).fetchone()
        if previous:
            delay = {"retry": 6, "ok": 168, "miss": 168, "blocked": 720}[previous["status"]]
            if now - datetime.fromisoformat(previous["checked_at"]) < timedelta(hours=delay):
                continue
        priority = (0 if row["missing"] else 1 if review.get("AI Decision") in ("Recommend", "Maybe")
                    else 3 if review.get("AI Decision") == "Reject" else 2)
        if row["salary"] and not unverified_salary(row["salary"]):
            priority += 2
        candidates.append((priority, previous["checked_at"] if previous else "", posting, row["title"], url))
    if unsupported:
        log.info("Unparsed employer links by host: %s", unsupported.most_common(15))
        stats["employer_unsupported"] = unsupported.total()
    paused: set[str] = set()
    for _, _, posting, title, url in sorted(candidates, key=lambda x: x[:2]):
        if limit <= 0:
            break
        if url_host(url) in paused:
            continue
        try:
            detail = employer_detail.fetch(url, title)
        except Exception:
            log.exception("Employer detail failed for %s", posting)
            detail = employer_detail.Detail("retry")
        limit -= 1
        stats["employer_" + detail.status] += 1
        if detail.status == "retry":
            paused.add(url_host(url))
        save_employer_detail(store, posting, title, url, detail, targets[posting, norm_title(title)])
    return dict(stats)


def save_employer_detail(store: Store, posting: str, title: str, url: str, detail: employer_detail.Detail,
                         job_ids: list[str]) -> None:
    """Persist the latest attempt and refresh all jobs sharing this verified posting."""
    if requisition(url) != posting:
        raise ValueError("Employer posting ID does not match URL")
    key = posting, norm_title(title)
    stamp = now_iso()
    # A failed check records its retry state without erasing verified fields.
    store.conn.execute(
        """INSERT INTO employer_details(posting,title,url,checked_at,status,description,salary,raw,req_id,verified_at)
           VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(posting,title) DO UPDATE SET
           url=excluded.url, checked_at=excluded.checked_at,status=excluded.status,
           verified_at=coalesce(excluded.verified_at, verified_at),
           description=CASE WHEN excluded.status='ok' THEN excluded.description ELSE description END,
           salary=CASE WHEN excluded.status='ok' THEN excluded.salary ELSE salary END,
           raw=CASE WHEN excluded.status='ok' THEN excluded.raw ELSE raw END,
           req_id=CASE WHEN excluded.status='ok' THEN excluded.req_id ELSE req_id END""",
        (*key, url, stamp, detail.status, detail.description, detail.salary, detail.raw, detail.req_id,
         stamp if detail.status == "ok" else None))
    for job_id in job_ids:
        store.refresh_evidence(job_id, stamp)
    store.commit()
