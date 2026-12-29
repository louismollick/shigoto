"""Confirm postings are gone before marking jobs closed.

The employer settles a job when it answers: its full listing (Workday, Greenhouse, ...), or the
page behind an aggregator's apply URL. A posting that dropped off a listing whose board still
answers counts as gone even when its direct check can't say. When the employer can't answer,
every checkable aggregator must agree, because a listing ending often doesn't mean the job did.
Indeed-hosted expiry is decisive. A healthy omission falls back to independent boards
when there is no employer link. Only after 30 days unseen can their removals close the job.

Indeed is checked in batches up front. Other sources cost one request per posting, capped by
`liveness_max_per_run`; LinkedIn checks stop for the run at the first inconclusive answer,
which is usually a rate limit. ZipRecruiter answers only for jobs with no other evidence, when a
proxy is set. Each posting there costs one unit of budget (up to four paced HTTP requests), is
asked once per run even when several jobs share its `jid`, and three inconclusive answers in a
row stop ZipRecruiter checks for the run.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from shigoto.config import Config
from shigoto.db import FULL_LISTING_SOURCES, LivenessTarget, Store, now_iso
from shigoto.employer import employer_link
from shigoto.models import Liveness, SourceLink
from shigoto.sources import ats, cloudflare, indeed, jobbank, linkedin_detail, oracle, successfactors, workday, ziprecruiter_detail

log = logging.getLogger(__name__)
_CHECKS: dict[str, Callable[[str, str], Liveness]] = {
    "workday": workday.check_liveness,
    "greenhouse": ats.greenhouse_liveness,
    "lever": ats.lever_liveness,
    "jazzhr": ats.jazzhr_liveness,
    "ups": ats.ups_liveness,
    "smartrecruiters": ats.smartrecruiters_liveness,
    "ashby": ats.ashby_liveness,
    "successfactors": successfactors.check_liveness,
    "oracle": oracle.check_liveness,
    "jobbank": jobbank.check_liveness,
    "linkedin": linkedin_detail.check_liveness,
    "zip_recruiter": ziprecruiter_detail.check_liveness,
}
ZIP_RECRUITER_MAX_UNKNOWN = 3  # consecutive inconclusive postings, usually a proxy or Cloudflare problem
EMPLOYER_SOURCES = FULL_LISTING_SOURCES | {"oracle", "jazzhr", "ups"}


def reset_robots() -> None:
    for module in (ats, jobbank, oracle, successfactors, workday):
        module._session.reset_robots()


def check_source(link: SourceLink) -> Liveness:
    try:
        check = _CHECKS.get(link.source)
        return check(link.url, link.source_id) if check else "unknown"
    except Exception:
        log.exception("%s liveness check failed for %s", link.source, link.source_id)
        return "unknown"


def employer_pages(target: LivenessTarget) -> list[SourceLink]:
    """Pages behind the job's apply URLs. A job on the employer's own listing already has its check."""
    if any(link.source in EMPLOYER_SOURCES for link in target.sources):
        return []
    return list({page.url: page for url in target.apply_urls if (page := employer_link(url))}.values())


def _can_fall_back(target: LivenessTarget) -> bool:
    sources = {link.source for link in target.sources}
    return (not target.apply_urls and not sources & EMPLOYER_SOURCES and "indeed" in sources
            and bool(sources & {"linkedin", "jobbank"}))


def check_liveness(store: Store, config: Config, budget: int | None = None) -> dict[str, int]:
    """Check due jobs with `budget` per-posting requests, default `liveness_max_per_run`."""
    now = now_iso()
    zip_recruiter = cloudflare.configured()
    targets = store.liveness_candidates(now, zip_recruiter=zip_recruiter)
    indeed_ids = [link.source_id for target in targets for link in target.sources if link.source == "indeed"]
    # A tick often has just one due key. Fill spare slots only, never process control answers.
    spare = -len(indeed_ids) % indeed.BATCH_SIZE
    controls = (store.indeed_controls(set(indeed_ids), min(3, spare))
                if spare and any(_can_fall_back(t) for t in targets) else [])
    answers = indeed.check_liveness(indeed_ids + controls) if indeed_ids else {}
    budget = config.liveness_max_per_run if budget is None else budget
    linkedin_blocked = False
    zip_answers: dict[str, Liveness] = {}  # by posting: separate jobs can share one jid
    zip_unknown = 0
    checked = closed = 0
    for target in targets:
        # Refresh the links, not the due date. A new employer page changes the next check interval.
        refresh = False
        for link in target.sources:
            found = answers.get(link.source_id) if link.source == "indeed" else None
            if found and (found.apply_url or found.hosted):
                store.record_apply_url("indeed", link.source_id, found.apply_url)
                refresh = True
        if refresh:
            target = store.liveness_target(target.job_id, target.long_unseen)
        # No links to check: all are uncheckable, so 30 days unseen is the only evidence.
        result: Liveness | None = "gone" if not target.sources and target.long_unseen else "unknown"
        by_employer = False
        spent = False
        preferred_url = ""
        omitted = incomplete = False
        links = sorted([*target.sources, *employer_pages(target)],
                       key=lambda link: (link.source not in EMPLOYER_SOURCES, link.source != "indeed",
                                         link.source == "linkedin"))
        for link in links:
            answer = answers.get(link.source_id) if link.source == "indeed" else None
            posting = ziprecruiter_detail.posting_key(link.url) if link.source == "zip_recruiter" else ""
            if link.source == "indeed":
                value: Liveness = answer.liveness if answer else "unknown"
                if answer and value == "unknown" and _can_fall_back(target):
                    omitted = True
                    continue
            elif posting in zip_answers:
                value = zip_answers[posting]
            elif (budget == 0 or (link.source == "linkedin" and linkedin_blocked)
                  or (posting and (zip_unknown >= ZIP_RECRUITER_MAX_UNKNOWN or cloudflare.current() is None))):
                result = None  # out of request budget
                break
            else:
                if posting and zip_answers:
                    time.sleep(config.descriptions.ziprecruiter_delay_seconds)
                budget -= 1
                spent = True
                value = check_source(link)
                linkedin_blocked |= link.source == "linkedin" and value == "unknown"
                if posting:
                    zip_answers[posting] = value
                    zip_unknown = zip_unknown + 1 if value == "unknown" else 0
                if (value == "unknown" and link in target.sources and link.source in FULL_LISTING_SOURCES
                        and store.dropped_from_listing(link, now)):
                    value = "gone"
            store.record_link(link, value, now)
            employer = link.source in EMPLOYER_SOURCES
            if employer and value == "unknown":
                continue  # fall back on the aggregators
            if omitted and value == "unknown" and link.source != "indeed":
                incomplete = True  # another board can supply a link, but cannot prove closure
                continue
            if value == "alive" and (omitted or link.source == "indeed"):
                preferred_url = link.url
            result = value
            if employer or value != "gone" or (answer and answer.hosted):
                by_employer = employer and value == "gone"
                break
        else:
            # Only a complete pass over the independent boards can close an omitted posting.
            if omitted and result == "gone":
                if target.long_unseen and not incomplete:
                    log.info("Closing %s after 30 days unseen, Indeed omission and board removal", target.job_id)
                else:
                    result = "unknown"
        if result is None and not spent:
            continue  # retry next run without spending today's check
        if result == "gone":
            preferred_url = next((link.url for link in target.sources if link.source == "indeed"), "")
        # A job that spent requests rotates back even when unsettled, or it would keep the
        # front of the queue and use up the budget of every run.
        store.record_liveness(target.job_id, result or "unknown", now, by_employer=by_employer,
                              preferred_url=preferred_url)
        checked += 1
        closed += result == "gone"
    store.commit()
    log.info("liveness: %d checked, %d confirmed closed", checked, closed)
    return {"liveness_checked": checked, "closed": closed}
