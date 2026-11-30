"""Normalization: clean fields, assign a target city, drop irrelevant jobs, build dedupe keys."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Literal

from shigoto.config import City
from shigoto.models import Job
from shigoto.text import clean, clean_description

# "CA" is deliberately absent: Indeed-style locations use it for Canada ("Toronto, ON, CA").
US_STATES = (
    "AL AK AZ AR CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
    "NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).split()
_FOREIGN_WORDS = re.compile(r"\b(united states|usa|united kingdom|england)\b")
_US_STATE_CODE = re.compile(rf",\s*({'|'.join(US_STATES)})\b")  # case-sensitive: "Vancouver, WA"
# Indeed switched from "Toronto, ON, CA" to "Toronto, ON, Canada" in Oct 2026; one spelling keeps
# re-sightings from looking like edits that queue another AI review.
_PROVINCE_CA = re.compile(r"(,\s*(?:AB|BC|MB|NB|NL|NS|NT|NU|ON|PE|QC|SK|YT)),\s*CA$")


def fold(text: str) -> str:
    """Lowercase and strip accents so 'Montréal' matches 'montreal'."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


class CityMatcher:
    """Maps free-form location text to one of the configured target cities."""

    def __init__(self, cities: list[City]) -> None:
        self._patterns = [
            (city.name, re.compile(r"\b(" + "|".join(re.escape(fold(n)) for n in city.match_names()) + r")\b"))
            for city in cities
        ]

    def match(self, location: str) -> str | None:
        components = []
        for component in re.split(r";|\|| / |\n", location):
            folded = fold(component)
            foreign = _FOREIGN_WORDS.search(folded) or _US_STATE_CODE.search(component)
            if foreign and "canada" not in folded:
                continue
            components.append(folded)
        for name, pattern in self._patterns:
            if any(pattern.search(component) for component in components):
                return name
        return None


def title_matches(title: str, keywords: list[str]) -> bool:
    """Case/accent-insensitive whole-word match ("lab" doesn't match "Labourer"); a
    trailing `*` makes it a prefix ("microbiolog*" matches "Microbiologist")."""
    folded = fold(title)
    return any(
        re.search(r"\b" + re.escape(fold(k.removesuffix("*"))) + ("" if k.endswith("*") else r"\b"), folded)
        for k in keywords
    )


# Bare bench titles ("Technologist", "Technician II") are too vague for title_keywords: Codex rejected
# nearly every bare technologist. They pass when the description reads like lab/QA bench work, which
# caught Sanofi's QC micro "Technologist" (Nov 2026 audit). Over 60 days of title-rejected postings
# it let in 4, 3 of them fits. Board sources pre-filter titles before fetching descriptions, and
# LinkedIn search results have none, so in practice this applies to Indeed listings.
_BENCH_TITLE = re.compile(r"\b(technologists?|technicians?|tech)\b")
# Bench work only: compliance words every plant job carries (GMP, HACCP, food safety) don't count.
_BENCH_TERMS = [re.compile(t) for t in (
    r"microbiolog", r"aseptic", r"\bplating\b", r"\bcolon(y|ies)\b", r"media prep", r"autoclav", r"\blims\b",
    r"\blaborator(y|ies)\b", r"sterility", r"environmental monitoring", r"\bpathogens?\b", r"titration",
    r"sample prep",
)]
BENCH_MIN_TERMS = 4


def title_relevant(title: str, description: str, keywords: list[str]) -> bool:
    """True if the title has a keyword, or is a bare bench title whose description names at least
    BENCH_MIN_TERMS different lab terms."""
    if title_matches(title, keywords):
        return True
    if not _BENCH_TITLE.search(fold(title)):
        return False
    folded = fold(description)
    return sum(bool(term.search(folded)) for term in _BENCH_TERMS) >= BENCH_MIN_TERMS


def title_excluded(title: str, exclude: list[str], exceptions: Mapping[str, list[str]] | None = None) -> bool:
    """True if the title contains an excluded keyword whose own exceptions don't also match."""
    exceptions = exceptions or {}
    return any(title_matches(title, [k]) and not title_matches(title, exceptions.get(k, [])) for k in exclude)


def too_far(location: str, far_places: list[str]) -> bool:
    """True when every place in the location text is a too-far town: "Guelph, ON, Canada",
    "Guelph (ON)" or "Guelph, ON; Cambridge, ON", but not "Guelph, ON; Toronto, ON" or Job Bank's
    "Guelph (ON) Mississauga (ON)"."""
    far = {fold(place) for place in far_places}
    places = [fold(re.split(r",|\(", part)[0]).strip() for part in re.split(r";|\|| / |\n|\)\s+", location)]
    places = [place for place in places if place]
    return bool(far and places) and all(place in far for place in places)


def normalize(job: Job, matcher: CityMatcher, title_keywords: list[str],
              exclude_title_keywords: list[str], exclude_companies: list[str],
              exclude_title_exceptions: Mapping[str, list[str]] | None = None,
              too_far_locations: list[str] | None = None) -> Job | None:
    """Clean a job in place and return it, or None if it's outside our cities or its title
    doesn't look relevant, or its company is excluded."""
    job.title = clean(job.title)
    job.company = clean(job.company)
    if not job.city:
        job.city = matcher.match(job.location) or ""
    job.location = _PROVINCE_CA.sub(r"\1, Canada", clean(job.location))
    job.salary = clean(job.salary)
    job.job_type = clean(job.job_type)
    job.description = clean_description(job.description)
    reason = rejection_reason(job, title_keywords, exclude_title_keywords, exclude_companies,
                              exclude_title_exceptions, too_far_locations)
    return job if reason is None else None


def part_time_only(job_type: str) -> bool:
    """Part-time without a full-time option ("parttime", "Part-time, Contract"): always a Casual Role."""
    compact = re.sub(r"[^a-z]", "", fold(job_type))
    return "parttime" in compact and "fulltime" not in compact


RejectionReason = Literal["location", "title", "excluded_title", "company", "job_type"]


def rejection_reason(job: Job, title_keywords: list[str], exclude_title_keywords: list[str],
                     exclude_companies: list[str],
                     exclude_title_exceptions: Mapping[str, list[str]] | None = None,
                     too_far_locations: list[str] | None = None) -> RejectionReason | None:
    """Explain a rejection after normalize() has cleaned fields and assigned the city."""
    if not job.city or too_far(job.location, too_far_locations or []):
        return "location"
    if not job.title or not title_relevant(job.title, job.description, title_keywords):
        return "title"
    if title_excluded(job.title, exclude_title_keywords, exclude_title_exceptions):
        return "excluded_title"
    if title_matches(job.company, exclude_companies):
        return "company"
    if part_time_only(job.job_type):
        return "job_type"
    return None


_COMPANY_SUFFIXES = re.compile(
    r"\b(inc|incorporated|ltd|limited|ltee|llc|corp|corporation|co|company|plc|ulc|lp|canada|the)\b"
)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def norm_company(company: str) -> str:
    return " ".join(_COMPANY_SUFFIXES.sub(" ", _NON_ALNUM.sub(" ", fold(company))).split())


def norm_title(title: str) -> str:
    return " ".join(_NON_ALNUM.sub(" ", fold(title)).split())


def dedupe_key(job: Job) -> str:
    """Cross-source identity: same employer, same title, same target city."""
    return f"{norm_company(job.company)}|{norm_title(job.title)}|{job.city.lower()}"
