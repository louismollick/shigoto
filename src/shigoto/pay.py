"""Explicit base pay in posting text, shared by searches and detail pages."""

import re

_UNIT = r"hourly|hours?|hrs?|yearly|years?|yrs?|annum|annually|annual|monthly|months?|weekly|weeks?|daily|days?"
_AMOUNT = r"\d+(?:,\d{3})*(?:\.\d{1,2})?[kK]?"
_CURRENCY = r"CAD[^\S\r\n]*\$?|USD[^\S\r\n]*\$?|CA\$|C\$|US\$|\$"
_DESCRIPTION_PAY = re.compile(
    rf"(?P<currency>{_CURRENCY})[^\S\r\n]*(?P<lo>{_AMOUNT})(?!\d|[.,]\d)"
    rf"(?:[^\S\r\n]*(?:[-–—]|to)[^\S\r\n]*(?:{_CURRENCY})?[^\S\r\n]*(?P<hi>{_AMOUNT})(?!\d|[.,]\d))?"
    r"[^\S\r\n]*(?P<suffix_currency>CAD|USD)?[^\S\r\n]*"
    rf"(?:(?:/|per[^\S\r\n]+|an?[^\S\r\n]+)?(?P<unit>{_UNIT})\b)?"
    r"[^\S\r\n]*(?P<end_currency>CAD|USD)?",
    re.IGNORECASE,
)
# Pay labels before an amount, including "hourly rate for the role is".
_PAY_LABEL = re.compile(
    rf"\b(?:(?P<unit>{_UNIT})[^\S\r\n]+)?(?:base[^\S\r\n]+)?(?P<label>pay|salary|compensation|wages?|rate)(?:[^\S\r\n]+(?:rate|range))?"
    r"(?:[^\S\r\n]+for[^\S\r\n]+(?:the|this)[^\S\r\n]+(?:role|position|job))?"
    r"[^\S\r\n]*(?::|\bof|\bis|\b(?:starts?|starting)[^\S\r\n]+(?:at|from))?[^\S\r\n]*$",
    re.IGNORECASE,
)
# Extras like "Afternoon Shift Premium $2.00/hour" in the same clause as the amount are not base pay.
_NOT_BASE_PAY = re.compile(r"\b(?:premiums?|bonus(?:es)?|differentials?|allowances?|stipends?)\b", re.IGNORECASE)


def _format_pay(amounts: list[float], currency: str, interval: str) -> str:
    nums = [f"{value:,.2f}".rstrip("0").rstrip(".") for value in amounts]
    return f"{' - '.join(dict.fromkeys(nums))} {currency}{f' {interval}' if interval else ''}"


def description_salary(description: str, default_currency: str = "CAD", *, strict: bool = False) -> str:
    """Read explicit money amounts with a pay period or an adjacent salary label.

    Unlabelled amounts without a period may be bonuses or benefits, so skip them, as are
    amounts in the same clause as a premium, bonus, differential, allowance or stipend.
    A labelled amount without a period stays unspecified rather than guessing one.
    """
    text = re.sub(r"[*_]", "", description)
    for match in _DESCRIPTION_PAY.finditer(text):
        prefix = text[:match.start()]
        if _NOT_BASE_PAY.search(re.split(r"[.;!?](?:\s|$)|\n", prefix)[-1]):
            continue
        label = _PAY_LABEL.search(prefix)
        unit = (match["unit"] or (label and label["unit"]) or "").lower()
        if not match["unit"] and not label:
            continue
        if label and label["label"].lower() == "rate" and not unit:
            continue  # An unspecified rate can describe an expense rather than pay.
        amounts = []
        for raw in (match["lo"], match["hi"]):
            if raw:
                amounts.append(float(raw.rstrip("kK").replace(",", "")) * (1000 if raw[-1].lower() == "k" else 1))
        if any(value <= 0 for value in amounts) or (len(amounts) == 2 and amounts[0] > amounts[1]):
            continue
        currency_text = (match["suffix_currency"] or match["end_currency"] or match["currency"]).upper()
        currency = "USD" if currency_text.startswith("US") else "CAD" if currency_text.startswith("C") else default_currency
        interval = ""
        if unit:
            if unit.startswith("h"):
                interval = "hourly"
            elif unit.startswith(("y", "a")):
                interval = "yearly"
            elif unit.startswith("m"):
                interval = "monthly"
            elif unit.startswith("w"):
                interval = "weekly"
            else:
                interval = "daily"
        if interval == "hourly" and amounts[-1] > 1000:
            continue  # e.g. a malformed "$44.500 to $56,110 per hour"
        if strict:
            clause = re.split(r"[.;!?](?:\s|$)|\n", prefix)[-1]
            if (re.search(r"\b(estimated?|benefit|tuition|reimbursement|wellness|pension|rrsp|expense)s?\b",
                          clause, re.I) or re.match(r"\s*(?:signing |retention |shift )?(?:bonus|premium|allowance)",
                                                    text[match.end():], re.I)):
                continue
            if (interval == "yearly" and amounts[0] < 15000) or (interval == "hourly" and amounts[0] < 10):
                continue
            if len(amounts) == 1 and re.search(r"\b(up to|from|starting at|starts at)\s*$", prefix, re.I):
                # The description itself preserves which end is open.
                continue
        return _format_pay(amounts, currency, interval)
    return ""
