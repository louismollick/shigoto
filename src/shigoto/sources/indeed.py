"""Batch-check Indeed postings through the mobile GraphQL API that JobSpy searches with.

Indeed's viewjob pages sit behind a bot challenge, but `jobData` reports an `expired`
flag and where applications go for up to 100 job keys per request. Keys Indeed omits from
the response stay unknown.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import requests
from jobspy.indeed.constant import headers as api_headers

from shigoto.employer import external_apply_url, url_host
from shigoto.http import PoliteSession, RateLimited
from shigoto.models import Liveness

log = logging.getLogger(__name__)

API_URL = "https://apis.indeed.com/graphql"
BATCH_SIZE = 100
_HEADERS = {**api_headers, "indeed-co": "CA", "indeed-locale": "en-CA"}
_session = PoliteSession(min_interval=1)


@dataclass(frozen=True)
class IndeedAnswer:
    """`hosted` means candidates apply on Indeed itself, so `expired` is the employer's own answer."""

    liveness: Liveness
    apply_url: str = ""
    hosted: bool = False


def check_liveness(source_ids: list[str]) -> dict[str, IndeedAnswer]:
    """Only a healthy omission gets 'unknown'. No entry means the check itself is inconclusive."""
    by_key = {source_id.removeprefix("in-"): source_id for source_id in source_ids}
    keys = list(by_key)
    results: dict[str, IndeedAnswer] = {}
    for start in range(0, len(keys), BATCH_SIZE):
        batch = keys[start:start + BATCH_SIZE]
        query = "query { jobData(jobKeys: %s) { results { job { key expired recruit { viewJobUrl } } } } }" % json.dumps(batch)
        try:
            data = _session.post_json(API_URL, {"query": query}, headers=_HEADERS)
            items = data["data"]["jobData"]["results"]
            if not isinstance(items, list):
                continue
            jobs = [result["job"] for result in items]
        except (requests.RequestException, RateLimited, ValueError, TypeError, KeyError):
            log.exception("indeed liveness batch failed")
            continue
        healthy = not data.get("errors")
        seen: set[str] = set()
        for job in jobs:
            if not isinstance(job, dict) or job.get("key") not in batch or not isinstance(job.get("expired"), bool):
                healthy = False
                continue
            source_id = by_key[job["key"]]
            if source_id in seen:
                healthy = False
                results.pop(source_id, None)  # conflicting duplicates must not settle a posting
                continue
            seen.add(source_id)
            recruit = job.get("recruit")
            view_url = recruit.get("viewJobUrl") if isinstance(recruit, dict) else ""
            view_url = view_url if isinstance(view_url, str) else ""
            results[source_id] = IndeedAnswer("gone" if job["expired"] else "alive",
                                              external_apply_url(view_url),
                                              f".{url_host(view_url)}".endswith(".indeed.com"))
        if healthy and any(results[s].liveness == "alive" for s in seen):
            for key in batch:
                results.setdefault(by_key[key], IndeedAnswer("unknown"))
    return results
