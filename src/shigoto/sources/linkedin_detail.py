"""Fetch a LinkedIn job description from the public guest endpoint.

JobSpy's search results don't include descriptions, and its `fetch_description` option
costs one request per result. We instead fetch descriptions only for new LinkedIn jobs
that no other source already described, capped per run and spaced out (see enrich.py).
"""

from __future__ import annotations

import json
from typing import Callable
from urllib.parse import parse_qs, urlsplit

import requests
from bs4 import BeautifulSoup

from shigoto.employer import external_apply_url, url_host
from shigoto.http import PoliteSession, RateLimited, proxy_url
from shigoto.models import Liveness
from shigoto.text import SHARE_BOX, html_to_text

# Every request shares one IP, proxied or not, so a 429 stops LinkedIn for this run instead of
# hammering it. Through the static proxy, 10s apart got 429 on a third of requests; 30s apart
# is the pace LinkedIn's search passed cleanly (see jobspy_source).
_session = PoliteSession(min_interval=30, retries=0)
if proxy := proxy_url():
    _session.session.proxies = {"http": proxy, "https": proxy}


def linkedin_job_id(source_id: str) -> str:
    return source_id.removeprefix("li-")


def posting_url(source_id: str) -> str:
    return f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{linkedin_job_id(source_id)}"


def application_link(soup: BeautifulSoup) -> str:
    """Read only the posting's apply target, never unrelated links in its body."""
    if code := soup.select_one("code#applyUrl"):
        try:
            url = json.loads(str(code.string))
        except ValueError:
            return ""
        if isinstance(url, str):
            if url_host(url) in {"www.linkedin.com", "linkedin.com"} and urlsplit(url).path == "/jobs/view/externalApply/":
                url = parse_qs(urlsplit(url).query).get("url", [""])[0]
            return external_apply_url(url)
    return ""


def fetch_description(source_id: str, on_link: Callable[[str], None] | None = None) -> tuple[str, str]:
    """Return (description, salary). Salary is LinkedIn's "Base pay range" box, which sits
    outside the description, e.g. "CA$20.55/hr - CA$26.00/hr"; empty when not shown.
    A posting that only holds SHARE_BOX has no description."""
    soup = BeautifulSoup(_session.get_text(posting_url(source_id)), "html.parser")
    if on_link and (link := application_link(soup)):
        on_link(link)
    block = soup.select_one(".show-more-less-html__markup")
    pay = soup.select_one(".compensation__salary")
    text = html_to_text(str(block)) if block else ""
    return ("" if text == SHARE_BOX else text, pay.get_text(" ", strip=True) if pay else "")


def check_liveness(url: str, source_id: str) -> Liveness:
    """A 404/410 or the "No longer accepting applications" banner proves the posting closed.

    Rate limits and other errors are unknown; the caller stops LinkedIn checks for the run.
    """
    try:
        page = _session.get_text(posting_url(source_id))
    except requests.HTTPError as exc:
        return "gone" if exc.response is not None and exc.response.status_code in (404, 410) else "unknown"
    except (requests.RequestException, RateLimited):
        return "unknown"
    soup = BeautifulSoup(page, "html.parser")
    if soup.select_one("figure.closed-job"):
        return "gone"
    return "alive" if soup.select_one(".top-card-layout__title") else "unknown"
