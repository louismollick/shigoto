from datetime import date
from pathlib import Path

import pytest

from shigoto.config import City, load_config
from shigoto.models import Job
from shigoto.normalize import (CityMatcher, dedupe_key, normalize, rejection_reason, title_excluded, title_matches,
                               too_far)

CITIES = [
    City(name="Toronto", jobspy_location="Toronto, ON", aliases=["Mississauga"]),
    City(name="Montreal", jobspy_location="Montreal, QC", aliases=["Saint-Laurent"]),
    City(name="Vancouver", jobspy_location="Vancouver, BC", aliases=["Burnaby"]),
    City(name="Ottawa", jobspy_location="Ottawa, ON"),
]
matcher = CityMatcher(CITIES)


def job(**kw: object) -> Job:
    base: dict[str, object] = dict(source="indeed", source_id="1", url="u", title="QA Technician",
                                   company="Acme Inc.", location="Toronto, ON")
    base.update(kw)
    return Job(**base)  # type: ignore[arg-type]


def test_city_matching() -> None:
    assert matcher.match("Montréal, Québec, Canada") == "Montreal"
    assert matcher.match("Saint-Laurent (QC)") == "Montreal"
    assert matcher.match("Mississauga, Ontario") == "Toronto"
    assert matcher.match("Remote, Belgium; Burnaby, British Columbia, Canada") == "Vancouver"
    assert matcher.match("Vancouver, WA") is None
    assert matcher.match("Ottawa, IL, United States") is None
    assert matcher.match("Toronto, ON, CA") == "Toronto"
    assert matcher.match("Calgary, AB") is None
    assert matcher.match("Ville de Montréal") == "Montreal"


def test_title_keywords_whole_word_or_prefix() -> None:
    assert title_matches("Microbiologist II", ["microbiolog*"])
    assert title_matches("Sr. QA/QC Specialist", ["QA"])
    assert title_matches("Contrôle qualité", ["qualite"])
    assert title_matches("Lab Operations Support", ["lab"])
    assert not title_matches("AQUA engineer", ["QA"])
    assert not title_matches("Labourer", ["lab"])
    assert title_matches("Line Cook", ["cook"])
    assert not title_matches("QA Technician - Cookies", ["cook"])


def test_normalize_sets_city_and_drops() -> None:
    kw = ["QA", "food safety"]
    j = normalize(job(source="workday", location="Burnaby, BC"), matcher, kw, [], [])
    assert j is not None and j.city == "Vancouver"
    assert normalize(job(location="Calgary, AB"), matcher, kw, [], []) is None
    assert normalize(job(title="Software QA Engineer"), matcher, kw, ["software"], []) is None
    assert normalize(job(title="Line Cook"), matcher, kw, [], []) is None
    preset = normalize(job(location="Guelph, ON", city="Toronto"), matcher, kw, [], [])
    assert preset is not None and preset.city == "Toronto"


def test_dedupe_key_ignores_company_suffix_and_punctuation() -> None:
    a = job(company="Maple Leaf Foods Inc.", title="Quality Assurance Technician (Nights)", city="Toronto")
    b = job(company="maple leaf foods", title="Quality Assurance Technician - Nights", city="Toronto",
            posted_date=date(2026, 1, 1))
    assert dedupe_key(a) == dedupe_key(b)


def test_company_exclusion_uses_word_and_prefix_matching() -> None:
    assert normalize(job(company="MERIEUX NutriSciences"), matcher, ["QA"], [], ["Mérieux"]) is None
    assert normalize(job(company="MérieuxCanada"), matcher, ["QA"], [], ["merieux*"]) is None
    assert normalize(job(company="MérieuxCanada"), matcher, ["QA"], [], ["Mérieux"]) is not None
    assert normalize(job(company="Acme"), matcher, ["QA"], [], ["Mérieux"]) is not None


@pytest.mark.parametrize("separator", [";", "|", " / ", "\n"])
@pytest.mark.parametrize("reverse", [False, True])
def test_multi_location_foreign_component_does_not_veto(separator: str, reverse: bool) -> None:
    parts = ["Toronto, ON", "Boston, MA, United States"]
    if reverse:
        parts.reverse()
    location = separator.join(parts)
    assert matcher.match(location) == "Toronto"
    normalized = normalize(job(location=location, city="Toronto"), matcher, ["QA"], [], [])
    assert normalized is not None and normalized.city == "Toronto"
    assert matcher.match(separator.join(["Vancouver, WA", "Ottawa, IL"])) is None


@pytest.mark.parametrize("separator", [";", "|", " / ", "\n"])
@pytest.mark.parametrize("reverse", [False, True])
def test_multi_location_uses_configured_city_priority(separator: str, reverse: bool) -> None:
    parts = ["Toronto, ON", "Vancouver, BC"]
    if reverse:
        parts.reverse()
    location = separator.join(parts)
    assert matcher.match(location) == matcher.match("Vancouver, BC, Toronto, ON") == "Toronto"
    reversed_matcher = CityMatcher(list(reversed(CITIES)))
    assert reversed_matcher.match(location) == "Vancouver"


@pytest.mark.parametrize("location", ["Toronto, ON; Boston, MA", "Boston, MA; Toronto, ON",
                                     "Toronto, England; Vancouver, BC", "Vancouver, BC; Toronto, England"])
def test_multi_location_drops_foreign_components(location: str) -> None:
    assert matcher.match(location) == ("Vancouver" if "England" in location else "Toronto")


@pytest.mark.parametrize("location,city", [
    ("Rocky View County, AB", "Calgary"), ("Cloverdale, BC", "Vancouver"), ("Mission, BC", "Vancouver"),
    ("Bowmanville, ON", "Toronto"), ("Bradford, ON", "Toronto"), ("Bradford West Gwillimbury, ON", "Toronto"),
    ("Acme (AB)", "Calgary"), ("Balzac, AB", "Calgary"),
    ("Winchester, Ontario", "Ottawa"), ("Winchester (ON)", "Ottawa"), ("Gatineau, Québec", "Ottawa"),
    ("Waterdown, ON", "Toronto"), ("Rexdale, ON", "Toronto"), ("Aldergrove, BC", "Vancouver"),
    ("Milton, ON, CA", "Toronto"), ("Richmond BC", "Vancouver"), ("Vancouver (On-site)", "Vancouver"),
    ("Milton Keynes, UK; Richmond, BC", "Vancouver"), ("Richmond VIC, Australia | Milton, ON", "Toronto"),
    ("Cochrane, Ontario; Gatineau (QC)", "Ottawa"), ("16 Delta Drive, Toronto, ON", "Toronto"),
])
def test_new_config_aliases(location: str, city: str) -> None:
    config = load_config(Path("config.yaml"))
    assert CityMatcher(config.cities).match(location) == city


@pytest.mark.parametrize("location", [
    "Milton Keynes, UK", "Milton Keynes", "Richmond VIC, Australia", "Richmond, VIC", "Winchester, VA",
])
def test_foreign_locations_rejected_even_with_searched_city(location: str) -> None:
    cities = CityMatcher(load_config(Path("config.yaml")).cities)
    assert cities.match(location) is None
    assert normalize(job(location=location, city="Toronto"), cities, ["QA"], [], []) is None


@pytest.mark.parametrize("location", [
    "PHV - 16 Delta Drive", "Richmond (QC)", "Cochrane, ON, Canada", "Winchester, BC", "Gatineau, Ontario",
])
def test_street_or_wrong_province_cannot_establish_city(location: str) -> None:
    assert CityMatcher(load_config(Path("config.yaml")).cities).match(location) is None


@pytest.mark.parametrize("title", ["Bioanalytical Technician", "Chemical Technologist", "Food Inspector",
                                   "Food Inspection Officer", "Preparation Technician", "Diet Technician"])
def test_recall_title_additions(title: str) -> None:
    config = load_config(Path("config.yaml"))
    assert normalize(job(title=title), CityMatcher(config.cities), config.title_keywords,
                     config.exclude_title_keywords, config.exclude_companies) is not None


@pytest.mark.parametrize("title", [
    "Manufacturing Technologist, Clean Room", "Cleanroom Technician", "Aseptic Processing Operator",
    "Aseptic Process Technician", "Aseptic Filling Technician I", "Sanitation Compliance Coordinator",
    "Regulatory Affairs Associate", "Food Regulatory Affairs Specialist", "Deviation/CAPA Specialist",
    "Coordinator, QAIP (QS5)", "Contamination Control Specialist", "Bioburden Technician", "Batch Release Officer",
    "Senior Food Safety Systems Analyst", "Sr. HACCP Systems Analyst", "Senior FSQA Systems Analyst",
    "Quality Systems Analyst I", "Sr. Analyst, QC Microbiology", "Senior Quality Control Microbiologist",
    "Document Management & QA Support Coordinator", "QA Support Analyst", "QC Support Analyst",
    "QA supporting manufacturing", "Laboratory Quality Support", "FSQA Process Leader",
    "Quality Specialist - Manufacturing", "QA/QC Inspector - Textiles",
    "IPQA Inspector", "Media Prep Assistant", "Media Preparation Associate", "Primary Pkging Traceability Coord",
    "Technicien de laboratoire conventionnel", "Technicienne en contrôle de la qualité", "Contrôle qualité",
    "Technicien en microbiologie", "Product Trials Coordinator", "Product Release Specialist",
    "Sanitation Verification Technician", "Pilot Plant Technician", "Shelf-Life Coordinator",
    "Deviation Investigator", "Sensory Evaluation Technician", "Packaging Trials Coordinator",
])
def test_discovery_passes_board_filter_and_normalization(title: str) -> None:
    config = load_config(Path("config.yaml"))
    assert title_matches(title, config.title_keywords)  # Boards check before fetching a description.
    posting = job(title=title, source="workday")
    assert normalize(posting, CityMatcher(config.cities), config.title_keywords, config.exclude_title_keywords,
                     config.exclude_companies, config.exclude_title_exceptions, config.too_far_locations) is posting


@pytest.mark.parametrize("title", [
    "Senior Food Safety Manager", "Director, Quality Systems Analyst", "Sr. FSQA Supervisor",
    "Senior HACCP Team Lead", "Head of Food Safety", "VP, Quality", "Sr. QC Microbiology Engineer",
    "Senior Quality Systems Analyst", "Food Safety Business Systems Analyst", "Systems Analyst, Quality Reporting",
    "Data Quality Systems Analyst", "Software Quality Systems Analyst", "IT Systems Analyst - Food Safety",
    "QA Automation Analyst", "QA Technical Support Specialist", "Customer Support Analyst - Quality",
    "Customer Service Representative - Product Testing", "Sales Quality Assurance Specialist",
    "Account Management Analyst", "Account Executive - Laboratory Services", "Account Manager - Quality",
    "Application Support Analyst", "Technical Support Analyst, QA", "Production Supervisor, Aseptic Filling",
    "IPQA Supervisor", "Software Product Release Coordinator", "Media Prep Manager",
    "Technicien de laboratoire bilingue", "Technicien de laboratoire - temps partiel",
    "Superviseur, contrôle qualité", "Technologue de laboratoire médical", "Adjointe administrative au laboratoire",
])
def test_discovery_exceptions_do_not_override_other_exclusions(title: str) -> None:
    config = load_config(Path("config.yaml"))
    assert rejection_reason(job(title=title, city="Toronto"), config.title_keywords, config.exclude_title_keywords,
                            config.exclude_companies, config.exclude_title_exceptions) == "excluded_title"


@pytest.mark.parametrize(("title", "excluded"), [
    ("Senior Quality Lab Technician", False), ("Sr. QA Technician", False), ("Senior Food Technologist", False),
    ("Sr Laboratory Analyst", False), ("Senior QA Specialist", True), ("Senior Lab Manager", True),
    ("Senior Scientist", True),
])
def test_senior_bench_titles_are_kept(title: str, excluded: bool) -> None:
    config = load_config(Path("config.yaml"))
    reason = rejection_reason(job(title=title, city="Toronto"), config.title_keywords + ["specialist", "scientist"],
                              config.exclude_title_keywords, config.exclude_companies,
                              config.exclude_title_exceptions)
    assert (reason == "excluded_title") is excluded


def test_title_exception_applies_only_to_its_keyword() -> None:
    exceptions = {"senior": ["technician"]}
    assert not title_excluded("Senior Technician", ["senior"], exceptions)
    assert title_excluded("Senior Technician Supervisor", ["senior", "supervisor"], exceptions)
    assert title_excluded("Senior Technician", ["senior"])


@pytest.mark.parametrize("location,expected", [
    ("Toronto, ON, CA", "Toronto, ON, Canada"), ("Toronto, ON, Canada", "Toronto, ON, Canada"),
    ("San Diego, CA", "San Diego, CA"), ("Mississauga, ON, CA, L5N", "Mississauga, ON, CA, L5N"),
])
def test_indeed_country_suffix_has_one_spelling(location: str, expected: str) -> None:
    normalized = normalize(job(location=location, city="Toronto"), matcher, ["QA"], [], [])
    assert normalized is not None and normalized.location == expected


@pytest.mark.parametrize("job_type,dropped", [
    ("parttime", True), ("Part-time, Contract", True), ("temporary, parttime", True),
    ("parttime, fulltime", False), ("Full-time", False), ("", False), ("contract", False),
])
def test_part_time_only_job_type_is_rejected(job_type: str, dropped: bool) -> None:
    posting = job(job_type=job_type)
    assert (normalize(posting, matcher, ["QA"], [], []) is None) == dropped
    assert rejection_reason(posting, ["QA"], [], []) == ("job_type" if dropped else None)


@pytest.mark.parametrize(("location", "far"), [
    ("Guelph, ON, Canada", True), ("Guelph (ON)", True), ("st. catharines, Ontario, Canada", True),
    ("Guelph, ON; Cambridge, ON", True), ("Guelph, ON; Toronto, ON", False), ("Toronto, ON, Canada", False),
    ("Guelph Line, Burlington, ON", False), ("", False), ("Guelph (ON) Mississauga (ON)", False),
    ("Cambridge (ON) Guelph (ON)", True),
])
def test_too_far_needs_every_place_far(location: str, far: bool) -> None:
    assert too_far(location, ["Guelph", "Cambridge", "St. Catharines"]) is far


def test_too_far_location_rejected_even_with_the_searched_city() -> None:
    # JobSpy labels a Guelph posting found by the Toronto search with city Toronto.
    posting = job(location="Guelph, ON", city="Toronto")
    assert rejection_reason(posting, ["QA"], [], [], None, ["Guelph"]) == "location"
    assert rejection_reason(job(location="Guelph, ON", city="Toronto"), ["QA"], [], []) is None


@pytest.mark.parametrize("location", ["Guelph, ON, Canada", "Nanaimo, BC, Canada", "Barrie (ON)"])
def test_config_too_far_towns(location: str) -> None:
    config = load_config(Path("config.yaml"))
    assert rejection_reason(job(location=location, city="Toronto"), config.title_keywords, config.exclude_title_keywords,
                            config.exclude_companies, config.exclude_title_exceptions,
                            config.too_far_locations) == "location"


def test_too_far_towns_are_not_aliases() -> None:
    config = load_config(Path("config.yaml"))
    aliases = {fold for city in config.cities for fold in map(str.casefold, city.match_names())}
    assert not aliases & {place.casefold() for place in config.too_far_locations}


@pytest.mark.parametrize(("title", "excluded"), [
    ("Medical Lab Technologist (OPSEU LAB), Microbiology", True), ("Lab Assistant - Accessioning", True),
    ("Laboratory Technician - Pathology", True), ("QA/QC Inspector, Rail Transit", True),
    ("Remote Chemistry Expert", True), ("Teacher of Chemistry", True),
    ("Quality Assurance Associate Consultant - Pharmaceutical", False),
    ("medical laboratory technologist", False), ("Junior Construction Materials Lab Technician", False),
    ("Clinical Laboratory Assistant", False), ("Quality Control Technician", False),
])
def test_audited_title_exclusions(title: str, excluded: bool) -> None:
    config = load_config(Path("config.yaml"))
    reason = rejection_reason(job(title=title, city="Toronto"), config.title_keywords, config.exclude_title_keywords,
                              config.exclude_companies, config.exclude_title_exceptions)
    assert (reason == "excluded_title") is excluded


SANOFI_QC_MICRO = ("Perform microbiology testing of samples using aseptic technique, identify colonies, "
                   "record results in LIMS and support laboratory investigations.")


@pytest.mark.parametrize(("title", "description", "kept"), [
    ("Technologist", SANOFI_QC_MICRO, True),
    ("Micro Tech", "", True),  # keyword
    ("FSQR Technician (1st and 2nd shift)", "", True),  # keyword
    ("Bioassay Technologist", "", True),  # keyword
    ("Technologist", "Run microbiology tests in the laboratory.", False),  # only two lab terms
    ("Electronics Technician", "Solder circuit boards and test them on the bench.", False),
    ("Senior Technologist", SANOFI_QC_MICRO, True),  # senior bench titles are an exception
    ("Production Associate", SANOFI_QC_MICRO, False),  # not a bench title
    ("Micro Market Attendant", "", False),
    ("Media Coordinator", "", False), ("Clinical Trial Associate", "", False),
    ("Sanitation Technician", "", False), ("Specifications Writer", "", False),
    ("Packaging Technician", "Follow GMP, HACCP and food safety rules; support quality control.", False),
])
def test_bench_titles_pass_on_lab_descriptions(title: str, description: str, kept: bool) -> None:
    config = load_config(Path("config.yaml"))
    reason = rejection_reason(job(title=title, description=description, city="Toronto"), config.title_keywords,
                              config.exclude_title_keywords, config.exclude_companies,
                              config.exclude_title_exceptions)
    assert reason == (None if kept else "title")
