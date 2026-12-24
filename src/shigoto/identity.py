"""Conservative evidence for combining postings, independent of title and metro."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date

from shigoto.normalize import norm_title

_TERMS = (
    (r"part[ -]?time", r"full[ -]?time"),
    (r"permanent|regular full[ -]?time", r"(?:contract|temporary|seasonal) (?:role|position|job|full[ -]?time)"
     r"|(?:month|months|year|years|term) contract|maternity|parental leave|fixed[ -]term"),
    (r"weekends? only|weekend shift", r"weekdays? only|monday to friday"),
    (r"night shift|overnight", r"day shift|morning shift", r"evening shift|afternoon shift"),
)


def compatible(first: Mapping[str, str], second: Mapping[str, str]) -> bool:
    """One posting ID can advertise several sites and shifts. Veto explicit differences."""
    def site(row: Mapping[str, str]) -> str:
        name = norm_title(re.split(r"[,(]", row["location"])[0])
        return "" if name in {"canada", "greater toronto area", "gta", "metro vancouver"} else name

    if site(first) and site(second) and site(first) != site(second):
        return False
    a, b = (row["job_type"] + " position " + row["description"] for row in (first, second))
    for terms in _TERMS:
        left, right = ({term for term in terms if re.search(r"\b(?:" + term + r")\b", text, re.I)}
                       for text in (a, b))
        if left and right and left.isdisjoint(right):
            return False
    return True


def matching_text(value: str) -> str:
    """Ignore presentation differences, never ignore a changed number, shift or contract."""
    # Preserve decimal points and time separators (e.g. $25.50 vs $2550).
    body = norm_title(re.sub(r"(?<=\d)[.:](?=\d)", " decimal ", value))
    return body if len(body) >= 200 else ""


def close_dates(first: str | None, second: str | None) -> bool:
    """Different hiring rounds can reuse the same template for months."""
    return not first or not second or abs((date.fromisoformat(first) - date.fromisoformat(second)).days) <= 7
