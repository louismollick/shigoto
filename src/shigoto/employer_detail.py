"""Read one employer posting for enrichment. Failure never establishes closure."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import requests
from bs4 import BeautifulSoup

from shigoto.employer import _UUID, requisition, url_host
from shigoto.http import OffHostRedirect, PoliteSession, RateLimited, RobotsDisallowed
from shigoto.normalize import norm_title
from shigoto.text import html_to_text


@dataclass(frozen=True)
class Detail:
    status: Literal["ok", "miss", "blocked", "retry"]
    description: str = ""
    salary: str = ""
    raw: str = ""
    req_id: str = ""


_DAYFORCE = "jobs.dayforcehcm.com"
# requisition() also recognizes arbitrary employer sites for deduplication. Only fetch
# known public posting routes. CareerPlug embeds its JobPosting above the form.
_PATHS = {
    _DAYFORCE: r"/[a-zA-Z]{2}(?:-[a-zA-Z]{2})?/[-\w]+/[-\w]+/jobs/[0-9]+",
    "boards.greenhouse.io": r"/[-\w]+/jobs/[0-9]+",
    "job-boards.greenhouse.io": r"/[-\w]+/jobs/[0-9]+",
    "jobs.lever.co": r"/[-\w]+/[a-fA-F0-9-]{36}",
    "jobs.ashbyhq.com": r"/[-\w]+/[a-fA-F0-9-]{36}",
    "jobs.smartrecruiters.com": r"/[-\w]+/[0-9]+(?:-[-\w]+)?",
    "apply.workable.com": r"/(?:[-\w]+/)?j/\w+",
    "jobs.jobvite.com": r"/[-\w]+/job/\w+",
}
_MAX_BYTES = 2 * 1024 * 1024


def _posting_url(url: str) -> str:
    host = url_host(url)
    if not host or not url.isascii() or re.search(r"[\x00-\x20\x7f\\]", url):
        return ""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc.lower() != host:
        return ""
    pattern = _PATHS.get(host)
    if re.fullmatch(r"recruiting[0-9]*\.ultipro\.(?:com|ca)", host):
        ids = parse_qs(parts.query, keep_blank_values=True).get("opportunityId", [])
        if (len(ids) != 1 or not _UUID.fullmatch(ids[0]) or not re.fullmatch(
                rf"/[-\w]+/JobBoard/(?i:{_UUID.pattern})/OpportunityDetail", parts.path)):
            return ""
        page = f"https://{host}{parts.path}?opportunityId={ids[0]}"
        return page if requisition(page) == requisition(url) else ""
    if re.fullmatch(r"[a-z0-9][-a-z0-9]*\.careerplug\.com", host):
        pattern = r"/jobs/[0-9]+/apps/new"
    elif re.fullmatch(r"[a-z0-9][-a-z0-9]*\.icims\.com", host):
        pattern = r"/jobs/[0-9]+/(?:[-\w]+/)?job"
    elif re.fullmatch(r"[a-z0-9][-a-z0-9]*\.bamboohr\.com", host):
        pattern = r"/careers/[0-9]+"
    elif re.fullmatch(r"[-a-z0-9]+\.wd[0-9]+\.myworkdayjobs\.com", host):
        pattern = r"/(?:[a-z]{2}-[A-Z]{2}/)?[-\w]+/job/(?:[-\w]+/)?[-\w]+"
    elif re.fullmatch(r"[-a-z0-9]+\.fa\.[a-z0-9]+\.oraclecloud\.com", host):
        pattern = r"/hcmUI/CandidateExperience/[-\w]+/sites/[-\w]+/(?:job|jobs/preview|requisitions/preview)/[0-9]+"
    if not pattern or not re.fullmatch(pattern + "/?", parts.path):
        return ""
    page = f"https://{host}{parts.path}"
    key = requisition(page)
    return page if key and key == requisition(url) else ""


def supported(url: str) -> bool:
    return bool(_posting_url(url))


@lru_cache(maxsize=64)
def _session(host: str) -> PoliteSession:
    session = PoliteSession(min_interval=1, retries=0, timeout=10, respect_robots=True)
    session.session.max_redirects = 0  # Also prevent requests from following redirects on robots.txt.
    return session


def fetch(url: str, title: str) -> Detail:
    page = _posting_url(url)
    if not page:
        return Detail("blocked")
    session = _session(url_host(page))
    try:
        # Even same-host redirects can change protocol, port or requisition.
        with session.request("GET", page, same_host=True, allow_redirects=False, stream=True) as response:
            if response.url != page or 300 <= response.status_code < 400:
                return Detail("blocked")
            if response.status_code != 200:
                return Detail("miss")
            body = bytearray()
            for chunk in response.iter_content(65536):
                if len(body) + len(chunk) > _MAX_BYTES:
                    return Detail("miss")
                body.extend(chunk)
        return _parse(page, title, body.decode("utf-8-sig"))
    except (OffHostRedirect, requests.TooManyRedirects, requests.exceptions.SSLError):
        return Detail("blocked")
    except (RobotsDisallowed, requests.HTTPError) as error:
        cause = error.__cause__ if isinstance(error, RobotsDisallowed) else error
        if isinstance(cause, requests.HTTPError) and cause.response is not None:
            cause.response.close()
            status = cause.response.status_code
            if status in (408, 429) or 500 <= status < 600:
                session.reset_robots()
                return Detail("retry")
            if status in (404, 410):
                return Detail("miss")
        return Detail("blocked")
    except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError, RateLimited):
        session.reset_robots()
        return Detail("retry")
    except (requests.RequestException, ValueError, RecursionError):
        return Detail("miss")


def _title(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\bquality assurance\b", "qa", norm_title(value))


def _salary(currency: object, period: object, low: object, high: object, fixed: object = None) -> str:
    # Import here because the source adapters themselves depend on the store.
    from shigoto.sources.jobspy_source import format_salary

    intervals = {"year": "yearly", "month": "monthly", "week": "weekly", "day": "daily", "hour": "hourly"}
    if not isinstance(currency, str) or currency.upper() not in ("CAD", "USD"):
        return ""
    if not isinstance(period, str) or not (interval := intervals.get(period.lower())):
        return ""
    if fixed is not None:
        if low is not None or high is not None:
            return ""
        low = high = fixed
    amounts: list[float | None] = []
    for amount in (low, high):
        if amount is None:
            amounts.append(None)
        elif re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]+)?", str(amount)) and (value := float(str(amount))) >= 0.01:
            amounts.append(value)
        else:
            return ""
    lo, hi = amounts
    if not (lo or hi) or (lo and hi and lo > hi):
        return ""
    return format_salary({"salary_source": "Employer", "min_amount": lo, "max_amount": hi,
                          "currency": currency.upper(), "interval": interval})


def _detail(job: dict[str, object], description: object, salary: str,
            facts: list[tuple[str, object]], req_id: str = "") -> Detail:
    text = html_to_text(description) if isinstance(description, str) else ""
    if not text and not salary:
        return Detail("miss")
    if not text:
        return Detail("ok", "", salary, json.dumps(job, sort_keys=True), req_id)
    for label, value in facts:
        if isinstance(value, str) and value.strip() and value.casefold() not in text.casefold():
            text = f"{text}\n{label}: {value}".strip()
    return Detail("ok", text, salary, json.dumps(job, sort_keys=True), req_id)


def _dayforce(data: object, page: str, title: str) -> Detail:
    # jobData is the selected posting. The dehydrated query cache repeats it, and
    # jobReqId is an internal number distinct from the posting ID in the URL.
    _, _, tenant, site, _, number = urlsplit(page).path.rstrip("/").split("/")
    if not isinstance(data, dict):
        return Detail("miss")
    query, props = data.get("query"), data.get("props")
    if not isinstance(query, dict) or not isinstance(props, dict):
        return Detail("miss")
    if query.get("clientNamespace") != tenant or str(query.get("id")) != number:
        return Detail("miss")
    if query.get("careerSiteXRefCode") != site:
        return Detail("miss")
    info = props.get("pageProps")
    job = info.get("jobData") if isinstance(info, dict) else None
    canonical = f"https://{_DAYFORCE}/{tenant}/{site}/jobs/{number}"
    if isinstance(info, dict) and info.get("jobUrl") not in (None, page, canonical):
        return Detail("miss")
    if not isinstance(job, dict) or str(job.get("jobPostingId")) != number or _title(job.get("jobTitle")) != title:
        return Detail("miss")
    content = job.get("jobPostingContent")
    description = content.get("jobDescription") if isinstance(content, dict) else None
    attributes = job.get("jobPostingAttributes")
    rates: dict[str, object] = {}
    if isinstance(attributes, list):
        for attr in attributes:
            if not isinstance(attr, dict) or not isinstance(name := attr.get("name"), str):
                continue
            if name in rates:
                # Never turn a conflicting bound into a one-sided salary.
                rates[name] = "" if name.startswith("Hiring") else None
            else:
                rates[name] = attr.get("value")
    period = {"Salary": "year", "Hourly": "hour"}.get(str(rates.get("PayType")))
    salary = _salary(job.get("isoCurrencyRegion"), period, rates.get("HiringMinRate"),
                     rates.get("HiringMaxRate"), rates.get("HiringRate"))
    facts: list[tuple[str, object]] = [
        ("Employment", rates.get("EmploymentIndicator")),
        ("Position starts", rates.get("PositionEffectiveStartUTC")),
        ("Position ends", rates.get("PositionEffectiveEndUTC")),
        ("Posting expires", job.get("postingExpiryTimestampUTC")),
    ]
    if job.get("isInternal") is True:
        facts.append(("Eligibility", "Internal applicants only"))
    locations = job.get("postingLocations")
    if isinstance(locations, list):
        facts.extend(("Location", loc.get("formattedAddress")) for loc in locations if isinstance(loc, dict))
    req_id = str(job.get("jobReqId"))
    return _detail(job, description, salary, facts, req_id if req_id.isdecimal() else "")


def _ukg(page: str, title: str, body: str) -> Detail:
    # Parse the same public opportunity the page displays, without executing JS.
    marker = "new US.Opportunity.CandidateOpportunityDetail("
    if body.count(marker) != 1:
        return Detail("miss")
    job, _ = json.JSONDecoder().raw_decode(body.split(marker)[1].lstrip())
    parts = urlsplit(page)
    board = parts.path.split("/")[3]
    if (not isinstance(job, dict) or _title(job.get("Title")) != title
            or str(job.get("Id")).casefold() != parse_qs(parts.query)["opportunityId"][0].casefold()):
        return Detail("miss")
    boards = job.get("JobBoardMemberships")
    if not isinstance(boards, list) or not any(isinstance(b, dict) and str(b.get("JobBoardId")).casefold() == board.casefold()
                                              and b.get("PublishedExternal") is True for b in boards):
        return Detail("miss")
    # The unused hourly/annual range fields can be 0 or 1. Only use the
    # published fixed amount with an explicit pay period.
    amount = job.get("CompensationAmount")
    salaried = job.get("Salaried")
    salary = ""
    if isinstance(amount, dict) and isinstance(salaried, bool):
        salary = _salary(amount.get("Code"), "year" if salaried else "hour", None, None, amount.get("Value"))
    # UKG lists requirements separately from Description. Keep the complete
    # listing instead of replacing it with a partial job description.
    return _detail(job, "", salary, [])


def _postings(data: object) -> list[dict[str, object]]:
    if isinstance(data, list):
        return [post for item in data for post in _postings(item)]
    if not isinstance(data, dict):
        return []
    kind = data.get("@type")
    if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
        return [data]
    return _postings(data.get("@graph"))


def _parse(page: str, title: str, body: str) -> Detail:
    soup = BeautifulSoup(body, "html.parser")
    title = _title(title)
    if not title:
        return Detail("miss")
    if ".ultipro." in url_host(page):
        return _ukg(page, title, body)
    if url_host(page) == _DAYFORCE and (scripts := soup.select("script#__NEXT_DATA__")):
        if len(scripts) != 1:
            return Detail("miss")
        return _dayforce(json.loads(scripts[0].get_text()), page, title)

    posts = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            posts.extend(_postings(json.loads(script.get_text())))
        except ValueError:
            continue
    if len(posts) != 1 or _title(posts[0].get("title")) != title:
        return Detail("miss")
    post = posts[0]
    key = requisition(page)
    link = post.get("url", post.get("@id"))
    identifier = post.get("identifier")
    if isinstance(identifier, dict):
        identifier = identifier.get("value")
    if not key or (link is None and identifier is None):
        return Detail("miss")
    if link is not None and (not isinstance(link, str) or requisition(_posting_url(link)) != key):
        return Detail("miss")
    if identifier is not None:
        scope, number = key.split("|")
        if (str(identifier) if scope == "jobvite" else str(identifier).casefold()) != number:
            return Detail("miss")

    pay = post.get("baseSalary")
    value = pay.get("value") if isinstance(pay, dict) else None
    salary = ""
    if isinstance(pay, dict) and isinstance(value, dict):
        salary = _salary(pay.get("currency"), value.get("unitText"), value.get("minValue"),
                         value.get("maxValue"), value.get("value"))
    facts: list[tuple[str, object]] = [("Posting expires", post.get("validThrough"))]
    terms = post.get("employmentType")
    for term in terms if isinstance(terms, list) else [terms]:
        if isinstance(term, str):
            facts.append(("Employment", term.replace("_", " ")))
    locations = post.get("jobLocation")
    for location in locations if isinstance(locations, list) else [locations]:
        address = location.get("address") if isinstance(location, dict) else None
        if isinstance(address, dict):
            address = ", ".join(part for key in ("addressLocality", "addressRegion", "addressCountry")
                                if isinstance(part := address.get(key), str))
        facts.append(("Location", address))
    return _detail(post, post.get("description"), salary, facts)
