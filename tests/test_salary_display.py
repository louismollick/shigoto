import pytest

from shigoto.pay import Pay
from shigoto.salary_display import display_salary


@pytest.mark.parametrize(("raw", "expected"), [
    ("Employer: 52,438 - 78,657 CAD yearly", "CAD $52,438–$78,657/yr"),
    ("CA$24.00/hr - CA$26.50/hr", "CAD $24–$26.50/hr · hours unknown"),
    ("$30.00 to $36.00 hourly (to be negotiated)", "CAD $30–$36/hr · hours unknown"),
    ("Description: 19 - 20.51 CAD", "CAD $19–$20.51 · period unknown"),
    ("Description: 60,000 CAD yearly", "CAD $60,000/yr"),
    ("Employer: up to 55,000 USD yearly", "up to USD $55,000/yr"),
    ("Employer: from 26.5 CAD hourly", "from CAD $26.50/hr · hours unknown"),
    ("Estimate: 61,000 CAD yearly", "CAD $61,000/yr · estimate"),
    ("52,000 CAD yearly", "CAD $52,000/yr · unverified"),
    ("Employer: 0 CAD hourly", ""), ("", ""),
])
def test_pre_review_display(raw: str, expected: str) -> None:
    assert display_salary(raw) == expected


def test_review_corrects_period_and_retains_bounds_and_conflicts() -> None:
    pay = Pay(minimum=57000, maximum=71500, currency="CAD", unit="annual", weekly_hours=None,
              max_weekly_hours=None, scheduled_raise_to=None, negotiable=False)
    assert display_salary("Employer: 57,000 - 71,500 CAD hourly", pay) == "CAD $57,000–$71,500/yr"
    hourly = pay.model_copy(update={"minimum": 30, "maximum": None, "unit": "hourly"})
    assert display_salary("", hourly) == "from CAD $30/hr · hours unknown"
    capped = hourly.model_copy(update={"minimum": None, "maximum": 33, "max_weekly_hours": 40})
    assert display_salary("", capped) == "up to CAD $33/hr · up to 40 h/wk"
    fixed = hourly.model_copy(update={"maximum": 30, "weekly_hours": 37.5})
    assert display_salary("", fixed, [pay]) == "Conflict · CAD $30/hr · 37.5 h/wk | CAD $57,000–$71,500/yr"
    assert display_salary("", pay.model_copy(update={"unit": "unknown"})) == "CAD $57,000–$71,500 · period unknown"


@pytest.mark.parametrize(("raw", "expected"), [
    ("$1,900.00 bi-weekly", "CAD $1,900/2 wks"),
    ("$2,500.00 semi-monthly", "CAD $2,500/half month"),
    ("US$60,000.00/yr - US$80,000.00/yr", "USD $60,000–$80,000/yr"),
    ("C$60,000/yr", "CAD $60,000/yr"), ("CAD 60,000 yearly", "CAD $60,000/yr"),
    ("$55,000 hourly", "CAD $55,000 · period unknown"),
    ("Employer: 30 - 35 CAD yearly", "CAD $30–$35 · period unknown"),
    ("Employer: 57,000 CAD yearly | Employer: 65,000 CAD yearly", "Conflict · CAD $57,000/yr | CAD $65,000/yr"),
    ("Employer: 57,000 CAD yearly | $57,000 annually", "CAD $57,000/yr"),
    ("$60,000 | Employer: 60,000 CAD yearly", "CAD $60,000/yr"),
])
def test_periods_and_unreviewed_conflicts(raw: str, expected: str) -> None:
    assert display_salary(raw) == expected


def test_variable_hours_retain_the_matching_quoted_period_only() -> None:
    pay = Pay(minimum=30, maximum=30, currency="CAD", unit="unknown", weekly_hours=None,
              max_weekly_hours=None, scheduled_raise_to=None, negotiable=False)
    assert display_salary("$30.00 hourly", pay) == "CAD $30/hr · hours unknown"
    assert display_salary("$30.00 hourly | Employer: 30 CAD hourly", pay) == "CAD $30/hr · hours unknown"
    assert display_salary("$30 hourly | $30 daily", pay) == "CAD $30 · period unknown"
    assert display_salary("Employer: 30 CAD daily", pay) == "CAD $30/day"
    for other in ("$29.00 hourly", "US$30 hourly", "Estimate: 30 CAD hourly", "30 CAD hourly"):
        assert display_salary(other, pay) == "CAD $30 · period unknown"
