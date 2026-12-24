from pathlib import Path

import pytest
from pydantic import ValidationError

from shigoto.config import Config, SheetConfig, load_config
from shigoto.normalize import title_matches


def test_shipped_config_uses_six_month_posting_limit() -> None:
    assert load_config(Path("config.yaml")).max_posting_age_days == 180


def test_aseptic_filling_search_is_specific_to_linkedin() -> None:
    config = load_config(Path("config.yaml"))
    linkedin = next(site for site in config.jobspy if site.site == "linkedin")
    assert linkedin.query_groups and any("aseptic filling" in group for group in linkedin.query_groups)
    assert "aseptic filling" not in config.search_terms


def test_targeted_discovery_terms_also_pass_the_title_gate() -> None:
    config = load_config(Path("config.yaml"))
    linkedin = next(site for site in config.jobspy if site.site == "linkedin")
    terms = set(config.search_terms) | {term for group in linkedin.query_groups or [] for term in group}
    targets = {"IPQA", "traceability", "product trials", "media prep", "sanitation verification", "product release",
               "shelf life", "technicien de laboratoire", "contrôle qualité", "microbiologie"}
    assert targets <= terms
    assert all(title_matches(term, config.title_keywords) for term in targets)


@pytest.mark.parametrize("limit", [0, -1])
def test_posting_age_must_be_positive(limit: int) -> None:
    with pytest.raises(ValidationError, match="max_posting_age_days"):
        Config(search_terms=[], cities=[], title_keywords=[], sheet=SheetConfig(), max_posting_age_days=limit)


def test_omitted_posting_age_has_no_limit() -> None:
    assert Config(search_terms=[], cities=[], title_keywords=[], sheet=SheetConfig()).max_posting_age_days is None


def test_title_exceptions_must_name_an_exclusion() -> None:
    with pytest.raises(ValidationError, match="seniour"):
        Config(search_terms=[], cities=[], title_keywords=[], sheet=SheetConfig(),
               exclude_title_keywords=["senior"], exclude_title_exceptions={"seniour": ["technician"]})
