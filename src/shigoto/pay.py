"""Explicit base pay in posting text, shared by searches and detail pages."""

import re
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

MIN_PLAUSIBLE_ANNUAL = 15000
_UNIT = r"hourly|hours?|hrs?|yearly|years?|yrs?|annum|annually|annual|monthly|months?|weekly|weeks?|daily|days?"
# A space can separate Canadian thousands, but not a benefit like "$25 100% paid".
_AMOUNT = (r"(?:\d{1,3}(?:[^\S\r\n]\d{3})+(?![kK]|\s*%|\([kK]\))(?:,\d{2})?"
           r"|\d+(?:,\d{3})*(?:\.\d{1,2})?[kK]?)(?!\d|[.,]\d)")
_CURRENCY = r"CAD[^\S\r\n]*\$?|USD[^\S\r\n]*\$?|CA\$|C\$|US\$|\$"
_PER = r"(?:/|per[^\S\r\n]+|an?[^\S\r\n]+)?"
_DESCRIPTION_PAY = re.compile(
    rf"(?P<currency>{_CURRENCY})[^\S\r\n]*(?P<lo>{_AMOUNT})"
    # Across lines or after a period, require a second currency marker.
    # Otherwise "$25/hr - 40 hours" or a new bullet could become a pay range.
    rf"(?:[^\S\r\n]*(?:(?P<first_currency>CAD|USD)|\$)?"
    rf"(?:(?:{_PER}(?P<first_unit>{_UNIT}))?\s*(?:[-–—]|to)\s*(?:{_CURRENCY})|[^\S\r\n]*(?:[-–—]|to))"
    rf"[^\S\r\n]*(?P<hi>{_AMOUNT}))?"
    r"[^\S\r\n]*(?P<suffix_currency>CAD|USD)?[^\S\r\n]*"
    rf"(?:{_PER}(?P<unit>{_UNIT})\b)?"
    r"[^\S\r\n]*(?P<end_currency>CAD|USD)?",
    re.IGNORECASE,
)
# Pay labels before an amount, including "hourly rate for the role is".
_PAY_LABEL = re.compile(
    rf"\b(?:(?P<unit>{_UNIT})[^\S\r\n]+)?(?:base[^\S\r\n]+)?(?P<label>pay|salary|compensation|wages?|rate)(?:[^\S\r\n]+(?:rate|range))?"
    r"(?:[^\S\r\n]+for[^\S\r\n]+(?:the|this)[^\S\r\n]+(?:role|position|job))?"
    r"[^\S\r\n]*(?::|\bof|\bis:?|\b(?:starts?|starting)[^\S\r\n]+(?:at|from))?[^\S\r\n]*$",
    re.IGNORECASE,
)
# Extras like "Afternoon Shift Premium $2.00/hour" in the same clause as the amount are not base pay.
_NOT_BASE_PAY = re.compile(r"\b(?:premiums?|bonus(?:es)?|differentials?|allowances?|stipends?)\b", re.IGNORECASE)


class Pay(BaseModel, extra="forbid", strict=True):
    minimum: float | None = Field(ge=0, allow_inf_nan=False)
    maximum: float | None = Field(ge=0, allow_inf_nan=False)
    scheduled_raise_to: float | None = Field(gt=0, allow_inf_nan=False)
    currency: str | None
    unit: Literal["hourly", "weekly", "biweekly", "semimonthly", "monthly", "annual", "unknown"]
    weekly_hours: float | None = Field(gt=0, le=168, allow_inf_nan=False)
    max_weekly_hours: float | None = Field(gt=0, le=168, allow_inf_nan=False)
    negotiable: bool

    @model_validator(mode="after")
    def valid_range(self) -> Self:
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("Pay minimum exceeds maximum")
        if self.weekly_hours is not None and self.max_weekly_hours is not None and self.weekly_hours > self.max_weekly_hours:
            raise ValueError("Invalid weekly hours range")
        return self

    @property
    def screen_hours(self) -> float:
        return self.max_weekly_hours or self.weekly_hours or 40

    @property
    def ranking_hours(self) -> float:
        return self.weekly_hours or min(37.5, self.screen_hours)


def _format_pay(amounts: list[float], currency: str, interval: str) -> str:
    nums = [f"{value:,.2f}".rstrip("0").rstrip(".") for value in amounts]
    return f"{' - '.join(dict.fromkeys(nums))} {currency}{f' {interval}' if interval else ''}"


def _interval(unit: str) -> str:
    return {"h": "hourly", "y": "yearly", "a": "yearly", "m": "monthly",
            "w": "weekly", "d": "daily"}.get(unit[:1].lower(), "")


def description_salary(description: str, default_currency: str = "CAD", *, strict: bool = False) -> str:
    """Read explicit money amounts with a pay period or an adjacent salary label.

    Unlabelled amounts without a period may be bonuses or benefits, so skip them, as are
    amounts in the same clause as a premium, bonus, differential, allowance or stipend.
    A labelled amount without a period stays unspecified rather than guessing one.
    """
    text = re.sub(r"[*_]", "", description)
    for match in _DESCRIPTION_PAY.finditer(text):
        prefix = text[:match.start()]
        # Workday can put the amount in the next paragraph. Only bridge
        # whitespace after a complete pay label, never before a unit or heading.
        label = _PAY_LABEL.search(prefix.rstrip())
        if label:
            prefix = prefix.rstrip()
        if _NOT_BASE_PAY.search(re.split(r"[.;!?](?:\s|$)|\n", prefix)[-1]):
            continue
        unit = (match["unit"] or (label and label["unit"]) or "").lower()
        if label and label["label"].lower() == "compensation" and re.search(r"\btotal\s+$", prefix[:label.start()], re.I):
            continue
        if not unit and match["hi"] is None and re.match(r"(?:[-–—]|to)\s*(?:\$|\d)", text[match.end():], re.I):
            continue  # Never turn a malformed range into a single lower amount.
        if not match["unit"] and not label:
            continue
        if label and label["label"].lower() == "rate" and not unit:
            continue  # An unspecified rate can describe an expense rather than pay.
        amounts = []
        for raw in (match["lo"], match["hi"]):
            if raw:
                if re.search(r"\s", raw):  # French Canadian thousands and decimal separators.
                    raw = re.sub(r"\s", "", raw).replace(",", ".")
                amounts.append(float(raw.rstrip("kK").replace(",", "")) * (1000 if raw[-1].lower() == "k" else 1))
        if any(value <= 0 for value in amounts) or (len(amounts) == 2 and amounts[0] > amounts[1]):
            continue
        currency_text = (match["suffix_currency"] or match["end_currency"] or match["first_currency"] or match["currency"]).upper()
        if match["first_currency"] and match["first_currency"].upper() != currency_text:
            continue
        currency = "USD" if currency_text.startswith("US") else "CAD" if currency_text.startswith("C") else default_currency
        interval = _interval(unit)
        if match["first_unit"] and _interval(match["first_unit"]) != interval:
            continue
        if not interval and (period := re.match(r"\((hourly|yearly)\)", text[match.end():], re.I)):
            interval = period[1].lower()
        if interval == "hourly" and amounts[-1] > 1000:
            continue  # e.g. a malformed "$44.500 to $56,110 per hour"
        if strict:
            clause = re.split(r"[.;!?](?:\s|$)|\n", prefix)[-1]
            if (re.search(r"\b(estimated?|benefit|tuition|reimbursement|wellness|pension|rrsp|expense)s?\b",
                          clause, re.I) or re.match(r"\s*(?:signing |retention |shift )?(?:bonus|premium|allowance|gift card)",
                                                    text[match.end():], re.I)):
                continue
            if (interval == "yearly" and amounts[0] < MIN_PLAUSIBLE_ANNUAL) or (interval == "hourly" and amounts[0] < 10):
                continue
            if len(amounts) == 1 and re.search(r"\b(up to|from|starting at|starts at)\s*$", prefix, re.I):
                # The description itself preserves which end is open.
                continue
        return _format_pay(amounts, currency, interval)
    return ""
