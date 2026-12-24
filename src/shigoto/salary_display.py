"""Presentation only. Never feed these strings back into pay extraction or scoring."""

import re
from collections.abc import Sequence

from shigoto.pay import MIN_PLAUSIBLE_ANNUAL, Pay
from shigoto.text import unverified_salary

_PERIODS = {"hourly": "hr", "daily": "day", "weekly": "wk", "biweekly": "2 wks",
            "semimonthly": "half month", "monthly": "mo", "annual": "yr", "yearly": "yr"}
_MONEY = r"(?:CA?\$|US\$|\$|(?:CAD|USD)\s*\$?)"
_NUMBER = r"\d+(?:,\d{3})*(?:\.\d+)?"
_DOLLARS = re.compile(
    rf"({_MONEY})\s*({_NUMBER})(/hr|/yr)?"
    rf"(?:\s*(?:-|–|to)\s*({_MONEY})?\s*({_NUMBER}))?"
    r"\s*(/hr|/yr|hourly|annually|yearly|daily|weekly|bi-?weekly|semi-?monthly|monthly)?"
    r"(?: \(to be negotiated\))?", re.I,
)
_LISTING = re.compile(
    r"(?:(?:Description|Employer|Estimate): )?(from |up to )?([\d,]+(?:\.\d+)?)"
    r"(?: - ([\d,]+(?:\.\d+)?))? (CAD|USD|EUR|\(currency unknown\))(?: (\w+))?"
)


def _amount(value: float) -> str:
    return f"{value:,.2f}".removesuffix(".00")


def _range(low: float | None, high: float | None, currency: str | None, unit: str,
           hours: float | None = None, max_hours: float | None = None) -> str:
    low, high = low or None, high or None
    if low is None and high is None:
        return ""
    symbol = "€" if currency == "EUR" else "$"
    prefix = "from " if high is None else "up to " if low is None else ""
    amounts = dict.fromkeys(symbol + _amount(n) for n in (low, high) if n is not None)
    label = prefix + (currency or "currency unknown") + " " + "–".join(amounts)
    # Some feeds label an annual range as hourly. Never display that as a credible hourly rate.
    period = _PERIODS.get(unit)
    top = high or low or 0
    if not period or (period == "hr" and top > 1000) or (period == "yr" and top < MIN_PLAUSIBLE_ANNUAL):
        return label + " · period unknown"
    label += "/" + period
    if unit == "hourly":
        if hours is None and max_hours is None:
            return label + " · hours unknown"
        bounds = dict.fromkeys(f"{n:.2f}".rstrip("0").rstrip(".") for n in (hours, max_hours) if n is not None)
        label += " · " + ("up to " if hours is None else "") + "–".join(bounds) + " h/wk"
    return label


def _listing(raw: str) -> tuple[float | None, float | None, str, str] | None:
    """Only parse complete listing amounts. Leave unfamiliar formats intact."""
    if match := _LISTING.fullmatch(raw):
        bound, first, last, currency, unit = match.groups()
    elif match := _DOLLARS.fullmatch(raw):
        symbol, first, period, second, last, unit = match.groups()
        if (second and symbol != second) or (last and period and period != unit):
            return None
        bound = None
        currency = "USD" if symbol.upper().startswith("US") else "CAD"
        unit = (unit or period or "").lower().replace("-", "")
        unit = {"/hr": "hourly", "/yr": "yearly", "annually": "yearly"}.get(unit, unit)
    else:
        return None
    low = float(first.replace(",", ""))
    high = float(last.replace(",", "")) if last else low
    return None if bound == "up to " else low, None if bound == "from " else high, currency, unit or ""


def display_salary(raw: str, pay: Pay | None = None, conflicts: Sequence[Pay] = ()) -> str:
    listings = [(part, _listing(part)) for part in raw.split(" | ")]
    values: list[str] = []
    for p in ([pay, *conflicts] if pay else []):
        unit: str = p.unit
        # The reviewer can leave a period unknown for scoring (e.g. variable schedules).
        if unit == "unknown":
            periods = {q[3] for part, q in listings if q and q[3] and not unverified_salary(part)
                       and q[:3] == (p.minimum, p.maximum, p.currency)}
            if periods in ({"hourly"}, {"daily"}):
                unit = periods.pop()
        label = _range(p.minimum, p.maximum, p.currency, unit, p.weekly_hours, p.max_weekly_hours)
        if label and label not in values:
            values.append(label)
    if values:
        return ("Conflict · " if conflicts else "") + " | ".join(values)
    for part, quote in listings:
        if quote and not quote[3] and any(q and q[:3] == quote[:3] and q[3] in _PERIODS for _, q in listings):
            continue  # Another source supplied the missing period for this same amount.
        label = _range(*quote) if quote else part
        if label and label not in values:
            values.append(label)
    if not values:
        return ""
    label = ("Conflict · " if len(values) > 1 else "") + " | ".join(values)
    if raw.startswith("Estimate:"):
        return label + " · estimate"
    if pay is not None or unverified_salary(raw):
        return label + " · unverified"
    return label
