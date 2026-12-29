"""Public ATS board adapters (ported from Career Ops' providers/{greenhouse,lever,ashby,smartrecruiters}.mjs).

Greenhouse, Lever and Ashby return a company's whole board in one request.
SmartRecruiters supports server-side keyword + country search, so it runs per search
term like Workday. Titles are pre-filtered by `title_keywords` (normalize() checks it
again for every source) so we skip detail fetches for irrelevant postings.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator
from typing import Any

import requests

from shigoto.config import SlugBoard
from shigoto.db import Store
from shigoto.http import PoliteSession, RateLimited, RobotsDisallowed, posting_liveness
from shigoto.models import Job, Liveness
from shigoto.normalize import title_matches
from shigoto.sources.jobspy_source import format_salary
from shigoto.text import clean, html_to_text, parse_date

log = logging.getLogger(__name__)

_session = PoliteSession(min_interval=1.0)


class BoardSource:
    """Whole-board ATS (Greenhouse/Lever/Ashby): one request per company."""

    def __init__(self, name: str, boards: list[SlugBoard], title_keywords: list[str],
                 fetch_board: Callable[[SlugBoard], list[Job]]) -> None:
        self.name = name
        self.boards = boards
        self.title_keywords = title_keywords
        self.fetch_board = fetch_board

    def fetch(self) -> Iterator[Job]:
        for board in self.boards:
            try:
                jobs = self.fetch_board(board)
            except Exception:
                log.exception("%s board %s failed", self.name, board.slug)
                continue
            kept = [j for j in jobs if title_matches(j.title, self.title_keywords)]
            log.info("%s %s: %d jobs, %d title matches", self.name, board.slug, len(jobs), len(kept))
            yield from kept


def greenhouse_board(board: SlugBoard) -> list[Job]:
    data = _session.get_json(f"https://boards-api.greenhouse.io/v1/boards/{board.slug}/jobs?content=true")
    jobs = []
    for j in data.get("jobs", []):
        try:
            if not j["id"]:
                raise ValueError("missing posting ID")
            location = clean((j.get("location") or {}).get("name"))
            # Riverside lists its North York plant by street alone, including on QA roles.
            if board.slug == "riversidenaturalfoodsltd" and location.casefold() in {
                "2233 sheppard ave w", "2233 sheppard avenue west",
            }:
                location += ", Toronto, ON"
            jobs.append(Job(
                source="greenhouse",
                source_id=f"{board.slug}:{j['id']}",
                url=j.get("absolute_url") or "",
                title=clean(j.get("title")),
                company=board.name,
                location=location,
                description=html_to_text(j.get("content") or ""),
                posted_date=parse_date(j.get("first_published") or j.get("updated_at")),
            ))
        except Exception:
            log.exception("greenhouse %s malformed posting, skipping", board.slug)
    return jobs


def lever_board(board: SlugBoard) -> list[Job]:
    data: list[dict[str, Any]] = _session.get_json(f"https://api.lever.co/v0/postings/{board.slug}?mode=json")
    jobs = []
    for j in data:
        try:
            if not j["id"]:
                raise ValueError("missing posting ID")
            cats = j.get("categories") or {}
            locations = cats.get("allLocations") or [cats.get("location") or ""]
            lists = "\n\n".join(f"{x.get('text', '')}\n{html_to_text(x.get('content', ''))}" for x in j.get("lists", []))
            jobs.append(Job(
                source="lever",
                source_id=f"{board.slug}:{j['id']}",
                url=j.get("hostedUrl") or "",
                title=clean(j.get("text")),
                company=board.name,
                location="; ".join(clean(loc) for loc in locations if loc),
                description="\n\n".join(p for p in (j.get("descriptionPlain"), lists, j.get("additionalPlain")) if p),
                posted_date=parse_date(j.get("createdAt")),
                job_type=clean(cats.get("commitment")),
            ))
        except Exception:
            log.exception("lever %s malformed posting, skipping", board.slug)
    return jobs


def ashby_board(board: SlugBoard) -> list[Job]:
    data = _session.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{board.slug}")
    jobs = []
    for j in data.get("jobs", []):
        try:
            if not j["id"]:
                raise ValueError("missing posting ID")
            if j.get("isListed") is False:
                continue
            locations = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
            jobs.append(Job(
                source="ashby",
                source_id=f"{board.slug}:{j['id']}",
                url=j.get("jobUrl") or "",
                title=clean(j.get("title")),
                company=board.name,
                location="; ".join(clean(loc) for loc in locations if loc),
                description=j.get("descriptionPlain") or "",
                posted_date=parse_date(j.get("publishedAt")),
                job_type=clean(j.get("employmentType")),
            ))
        except Exception:
            log.exception("ashby %s malformed posting, skipping", board.slug)
    return jobs


class SmartRecruitersSource:
    """Keyword search restricted to Canada; descriptions come from one detail call per
    posting, made only for postings located in a target city."""

    name = "smartrecruiters"
    API = "https://api.smartrecruiters.com/v1/companies"
    MAX_PAGES = 3

    def __init__(self, boards: list[SlugBoard], terms: list[str], title_keywords: list[str],
                 in_target_city: Callable[[str], bool], store: Store) -> None:
        self.store = store
        self.boards = boards
        self.terms = terms
        self.title_keywords = title_keywords
        self.in_target_city = in_target_city

    def fetch(self) -> Iterator[Job]:
        for board in self.boards:
            seen: set[str] = set()
            for term in self.terms:
                try:
                    postings = self._search(board.slug, term)
                except Exception:
                    log.exception("smartrecruiters %s %r failed", board.slug, term)
                    continue
                for p in postings:
                    try:
                        if not p["id"]:
                            raise ValueError("missing posting ID")
                        location = clean((p.get("location") or {}).get("fullLocation"))
                        if (p["id"] in seen or not self.in_target_city(location)
                                or not title_matches(p.get("name", ""), self.title_keywords)):
                            continue
                        seen.add(p["id"])
                    except Exception:
                        log.exception("smartrecruiters %s malformed posting, skipping", board.slug)
                        continue
                    try:
                        yield self._detail(board, p, location)
                    except Exception:
                        log.exception("smartrecruiters detail %s failed", p["id"])
            log.info("smartrecruiters %s: %d jobs in target cities", board.slug, len(seen))

    def _search(self, company: str, term: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for _ in range(self.MAX_PAGES):
            data = _session.get_json(f"{self.API}/{company}/postings",
                                     params={"q": term, "country": "ca", "limit": 100, "offset": len(results)})
            content = data.get("content", [])
            results.extend(content)
            if len(results) >= data.get("totalFound", 0) or not content:
                break
        return results

    def _detail(self, board: SlugBoard, posting: dict[str, Any], location: str) -> Job:
        """A failed detail call still yields the posting: it's a sighting, and absence can close a job."""
        try:
            detail = _session.get_json(f"{self.API}/{board.slug}/postings/{posting['id']}")
        except (requests.RequestException, RateLimited, RobotsDisallowed, ValueError):
            log.exception("smartrecruiters detail %s failed", posting["id"])
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        source_id = f"{board.slug}:{posting['id']}"
        url = detail.get("postingUrl") or f"https://jobs.smartrecruiters.com/{board.slug}/{posting['id']}"
        compensation = detail.get("compensation") or {}
        salary = format_salary({
            "salary_source": "Employer",
            "min_amount": compensation.get("min"), "max_amount": compensation.get("max"),
            "currency": compensation.get("currency"), "interval": clean(compensation.get("period")).lower(),
        })
        sections = (detail.get("jobAd") or {}).get("sections") or {}
        description = "\n\n".join(
            f"{s.get('title', '')}\n{html_to_text(s.get('text', ''))}" for s in sections.values() if s.get("text")
        )
        # A search hit still confirms the job is live. An empty detail response
        # doesn't establish that the employer withdrew its advertised pay.
        if not description.strip() and not salary:
            if previous := self.store.previous_posting(self.name, source_id):
                description, salary, url = previous.description, previous.salary, previous.url
        return Job(
            source="smartrecruiters",
            source_id=source_id,
            url=url,
            title=clean(posting.get("name")),
            company=board.name,
            location=location,
            description=description,
            salary=salary,
            posted_date=parse_date(posting.get("releasedDate")),
            job_type=clean((posting.get("typeOfEmployment") or {}).get("label")),
        )


def ups_liveness(url: str, source_id: str) -> Liveness:
    # UPS returns 410 for filled jobs, sometimes with stale JobPosting metadata.
    def is_open(response: requests.Response) -> bool:
        page = response.text
        if not (match := re.search(r'"jobDetail"\s*:\s*(?=\{)', page)):
            return False
        detail, _ = json.JSONDecoder().raw_decode(page, match.end())
        job = detail["data"]["job"]
        if job["jobSeqNo"] != source_id:
            return False
        # Some live Canadian postings leave the status blank but still offer an application.
        status: str = job["postingStatus"]
        return status == "OPEN" or (status == "" and bool(job["applyUrl"]))

    return posting_liveness(_session, url, is_open, allow_redirects=False)


def jazzhr_liveness(url: str, source_id: str) -> Liveness:
    # Only the requested posting can settle the job. A redirect could land
    # on a different vacancy or an unrelated error page.
    code = source_id.partition(":")[2]
    return posting_liveness(
        _session, url,
        lambda r: f"job-{code}" in r.text and 'id="job-application-form-container"' in r.text,
        lambda r: r.status_code == 200 and '<p>This position is no longer available.</p>' in r.text,
        allow_redirects=False,
    )


def greenhouse_liveness(url: str, source_id: str) -> Liveness:
    slug, sep, posting_id = source_id.partition(":")
    if not sep or not posting_id.isdigit():
        return "unknown"
    api = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{posting_id}"
    return posting_liveness(_session, api, lambda r: posting_alive(r.json(), posting_id, "title"))


def lever_liveness(url: str, source_id: str) -> Liveness:
    slug, sep, posting_id = source_id.partition(":")
    if not sep or not posting_id:
        return "unknown"
    api = f"https://api.lever.co/v0/postings/{slug}/{posting_id}?mode=json"
    return posting_liveness(_session, api, lambda r: posting_alive(r.json(), posting_id, "text"))


def smartrecruiters_liveness(url: str, source_id: str) -> Liveness:
    slug, sep, posting_id = source_id.partition(":")
    if not sep or not posting_id:
        return "unknown"
    api = f"{SmartRecruitersSource.API}/{slug}/postings/{posting_id}"
    # The API keeps serving inactive postings, marked `active: false`.
    return posting_liveness(_session, api, lambda r: (posting_alive(r.json(), posting_id, "name")
                                                      and r.json().get("active") is not False))


def posting_alive(data: object, posting_id: str, title_field: str) -> bool:
    return isinstance(data, dict) and str(data.get("id", "")) == posting_id and bool(data.get(title_field))


def ashby_liveness(url: str, source_id: str) -> Liveness:
    slug, sep, posting_id = source_id.partition(":")
    if not sep or not posting_id:
        return "unknown"
    # A board failure, including 404, cannot prove a particular posting is gone.
    try:
        response = _session.request("GET", f"https://api.ashbyhq.com/posting-api/job-board/{slug}", respect_robots=True)
        return classify_ashby(response.json(), posting_id) if response.status_code == 200 else "unknown"
    except (requests.RequestException, RateLimited, RobotsDisallowed, ValueError):
        return "unknown"


def classify_ashby(data: object, posting_id: str) -> Liveness:
    """Absence is evidence only from a complete, recognizable board response."""
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        return "unknown"
    jobs = data["jobs"]
    if any(not isinstance(job, dict) or not isinstance(job.get("id"), str) or not job["id"]
           or not isinstance(job.get("title"), str) for job in jobs):
        return "unknown"
    return "alive" if any(job["id"] == posting_id for job in jobs) else "gone"
