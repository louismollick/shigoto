from __future__ import annotations

import json
from collections.abc import Iterator
from io import BytesIO

import pytest
import requests

from shigoto import employer_detail
from shigoto.employer import requisition
from shigoto.employer_detail import Detail, fetch, supported

DAYFORCE = "https://jobs.dayforcehcm.com/en-US/sofinafoods/CANDIDATEPORTAL/jobs/12983"
GREENHOUSE = "https://job-boards.greenhouse.io/acme/jobs/7890"
POST = {"@type": "JobPosting", "title": "QA Technician", "description": "<p>Perform tests.</p>"}
PAY = {"currency": "CAD", "value": {"unitText": "HOUR", "minValue": "20.50", "maxValue": 30}}


class Site:
    def __init__(self) -> None:
        self.body = ""
        self.status = 200
        self.robots = "User-agent: *\nAllow: /"
        self.calls: list[str] = []

    def request(self, method: str, url: str, **kwargs: object) -> requests.Response:
        self.calls.append(url)
        assert method == "GET" and kwargs["timeout"] == 10
        robots = url.endswith("/robots.txt")
        if not robots:
            assert kwargs["allow_redirects"] is False
        response = requests.Response()
        response.url = url
        response.status_code = 200 if robots else self.status
        if response.status_code == 302:
            response.headers["Location"] = "http://jobs.dayforcehcm.com:8000/admin"
        response.raw = BytesIO((self.robots if robots else self.body).encode())
        return response


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    site = Site()
    monkeypatch.setattr(requests.Session, "request", site.request)
    monkeypatch.setattr("shigoto.http.time.sleep", lambda _: None)
    employer_detail._session.cache_clear()
    yield site
    employer_detail._session.cache_clear()


def dayforce(tenant: str = "sofinafoods", **fields: object) -> str:
    job = {
        "jobPostingId": 12983, "jobReqId": 2517, "jobTitle": "Quality Assurance Technician",
        "jobPostingContent": {"jobDescription": "<p>Maternity Leave Coverage</p><p>Inspect samples.</p>"},
        "isoCurrencyRegion": "CAD", "postingLocations": [{"formattedAddress": "Mississauga, ON, Canada"}],
        "jobPostingAttributes": [
            {"name": "PayType", "value": "Salary", "type": "string"},
            {"name": "HiringMinRate", "value": 52438, "type": "currency"},
            {"name": "HiringMaxRate", "value": 78657, "type": "currency"},
        ],
        **fields,
    }
    data = {
        "query": {"clientNamespace": tenant, "careerSiteXRefCode": "CANDIDATEPORTAL", "id": "12983"},
        "props": {"pageProps": {"jobData": job, "jobUrl": DAYFORCE.replace("/en-US", ""),
                                "dehydratedState": {"queries": [{"state": {"data": job}}]}}},
    }
    return f'<script type="application/json" id="__NEXT_DATA__">{json.dumps(data)}</script>'


def ld(data: object) -> str:
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def test_sofina_verifies_posting_and_retains_separate_requisition(site: Site) -> None:
    site.body = dayforce()
    result = fetch(DAYFORCE + "?utm_source=indeed#apply", "QA Technician")
    assert result.status == "ok" and result.req_id == "2517"
    assert result.salary == "Employer: 52,438 - 78,657 CAD yearly"
    assert result.description == "Maternity Leave Coverage\nInspect samples.\nLocation: Mississauga, ON, Canada"
    assert json.loads(result.raw)["jobPostingId"] == 12983
    assert "dehydratedState" not in result.raw
    assert site.calls == ["https://jobs.dayforcehcm.com/robots.txt", DAYFORCE]


def test_dayforce_keeps_only_explicit_terms_and_pay(site: Site) -> None:
    site.body = dayforce(
        postingExpiryTimestampUTC="2026-12-30T05:00:00Z", isInternal=True,
        jobPostingAttributes=[{"name": "EmploymentIndicator", "value": "Part Time"},
                              {"name": "PositionEffectiveEndUTC", "value": "2027-10-31"},
                              {"name": "PayType", "value": "Hourly"}],
        jobPostingContent={"jobDescription": "<p>Part Time weekends</p>"},
    )
    result = fetch(DAYFORCE, "Quality Assurance Technician")
    assert result.status == "ok" and not result.salary
    assert result.description.count("Part Time") == 1
    assert "Internal applicants only" in result.description
    assert "Position ends: 2027-10-31" in result.description
    assert "Posting expires: 2026-12-30T05:00:00Z" in result.description


@pytest.mark.parametrize("body", [
    dayforce(jobPostingId=12821), dayforce(tenant="another"), dayforce(jobTitle="Lab Technician"),
    dayforce().replace("/jobs/12983", "/jobs/12821"), dayforce() * 2,
    '<script id="__NEXT_DATA__">{</script>', dayforce(jobPostingId=None),
])
def test_mismatched_or_ambiguous_dayforce_data_is_not_evidence(site: Site, body: str) -> None:
    site.body = body
    assert fetch(DAYFORCE, "QA Technician") == Detail("miss")


def test_ambiguous_dayforce_pay_preserves_verified_description(site: Site) -> None:
    site.body = dayforce(jobPostingAttributes=[
        {"name": "PayType", "value": "Hourly"}, {"name": "HiringMinRate", "value": 20},
        {"name": "HiringMinRate", "value": 25}, {"name": "HiringMaxRate", "value": 30},
    ])
    result = fetch(DAYFORCE, "QA Technician")
    assert result.status == "ok" and result.description and not result.salary


def test_one_posting_in_graph_with_verified_url_and_base_salary(site: Site) -> None:
    post = {**POST, "url": GREENHOUSE + "?gh_src=test", "baseSalary": PAY, "employmentType": ["FULL_TIME"],
            "validThrough": "2027-01-03", "jobLocation": {"address": {"addressLocality": "Calgary"}}}
    site.body = ld({"@graph": [{"@type": "Organization"}, post]})
    result = fetch(GREENHOUSE, "QA-Technician")
    assert result.status == "ok" and not result.req_id
    assert json.loads(result.raw) == post
    assert result.description == "Perform tests.\nPosting expires: 2027-01-03\nEmployment: FULL TIME\nLocation: Calgary"
    assert result.salary == "Employer: 20.5 - 30 CAD hourly"


@pytest.mark.parametrize("value,salary", [
    ({"value": 62000}, "Employer: 62,000 CAD yearly"),
    ({"minValue": 52000}, "Employer: from 52,000 CAD yearly"),
    ({"maxValue": 74000}, "Employer: up to 74,000 CAD yearly"),
    ({"minValue": 55000, "maxValue": 54000}, ""), ({"minValue": -20}, ""),
    ({"value": True}, ""), ({"value": "NaN"}, ""), ({"value": 1, "minValue": 20}, ""),
    ({"value": 30, "unitText": "UNKNOWN"}, ""), ({}, ""),
])
def test_verified_identifier_ignores_estimates_and_unclear_pay(site: Site, value: dict[str, object], salary: str) -> None:
    site.body = ld([{**POST, "identifier": {"value": 7890}, "estimatedSalary": PAY,
                     "baseSalary": {"currency": "CAD", "value": {"unitText": "YEAR", **value}}}])
    result = fetch(GREENHOUSE, "QA Technician")
    assert result.description == "Perform tests."
    assert result.salary == salary


@pytest.mark.parametrize("body", [
    ld(POST), ld({**POST, "identifier": "4567"}), ld({**POST, "url": GREENHOUSE, "identifier": "4567"}),
    ld({**POST, "url": GREENHOUSE, "title": "QA Supervisor"}),
    ld({**POST, "url": "https://example.org/job/7890", "identifier": "7890"}),
    ld([{**POST, "url": GREENHOUSE}, POST]), ld({**POST, "url": GREENHOUSE}) + ld(POST),
    ld({**POST, "identifier": "7890", "description": "", "estimatedSalary": PAY}),
    '<script type="application/ld+json">broken</script>', "<h1>QA Technician</h1>",
])
def test_unverified_or_empty_job_posting(site: Site, body: str) -> None:
    site.body = body
    assert fetch(GREENHOUSE, "QA Technician") == Detail("miss")


@pytest.mark.parametrize("url", [
    DAYFORCE, GREENHOUSE, "https://jobs.lever.co/acme/87a54373-296e-4a28-abb2-00a601414c38",
    "https://jobs.smartrecruiters.com/acme/744000153263178-qa-tech",
    "https://acme.bamboohr.com/careers/123", "https://careers-acme.icims.com/jobs/12345/qa-tech/job",
    "https://apply.workable.com/acme/j/D42B350581/",
    "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Toronto/QA-Technician_R1234",
    "https://acme.fa.ca3.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_4/job/123",
])
def test_supported_always_has_requisition(url: str) -> None:
    assert supported(url) and requisition(url)


@pytest.mark.parametrize("url", [
    "", "https://[broken", "https://example.org/job/12345", "https://example.org/?gh_jid=1234",
    DAYFORCE.replace("https:", "http:"), DAYFORCE.replace("https://", "https://user:pass@"),
    DAYFORCE.replace(".com", ".com.evil.test"), DAYFORCE.replace(".com", ".com:443"),
    DAYFORCE.replace(".com", ".com:"), DAYFORCE.replace("sofinafoods", ".."),
    DAYFORCE.replace("sofinafoods", "%2e%2e"), DAYFORCE.replace("sofinafoods", "so\nfina"),
    DAYFORCE + "/apply", DAYFORCE + "?gh_jid=123", DAYFORCE + "/../12821", DAYFORCE + "//",
    "https://careers.icims.com.evil.test/jobs/12345/job", GREENHOUSE + "?gh_jid=4567",
])
def test_unsafe_urls_never_requested(site: Site, url: str) -> None:
    assert not supported(url)
    assert fetch(url, "QA Technician") == Detail("blocked")
    assert not site.calls


@pytest.mark.parametrize("status,expected", [
    (302, "blocked"), (403, "blocked"), (404, "miss"), (410, "miss"), (429, "retry"), (503, "retry"),
])
def test_one_attempt_no_redirects_or_closure(site: Site, status: int, expected: str) -> None:
    site.status = status
    assert fetch(DAYFORCE, "QA Technician").status == expected
    assert site.calls == ["https://jobs.dayforcehcm.com/robots.txt", DAYFORCE]


def test_robots_and_pacing_are_per_host(site: Site) -> None:
    site.robots = "User-agent: *\nDisallow: /en-US/\nCrawl-delay: 5"
    assert fetch(DAYFORCE, "QA Technician") == Detail("blocked")
    assert fetch(DAYFORCE, "QA Technician") == Detail("blocked")
    assert site.calls == ["https://jobs.dayforcehcm.com/robots.txt"]
    session = employer_detail._session("jobs.dayforcehcm.com")
    assert session.min_interval == 5 and session.session.max_redirects == 0
    assert session is not employer_detail._session("job-boards.greenhouse.io")


def test_oversize_response_is_not_parsed(site: Site) -> None:
    site.body = dayforce() + " " * employer_detail._MAX_BYTES
    assert fetch(DAYFORCE, "QA Technician") == Detail("miss")


def test_temporary_robots_failure_can_recover(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    def timeout(self: requests.Session, method: str, url: str, **kwargs: object) -> requests.Response:
        assert url.endswith("/robots.txt")
        raise requests.Timeout()

    with monkeypatch.context() as patch:
        patch.setattr(requests.Session, "request", timeout)
        assert fetch(DAYFORCE, "QA Technician") == Detail("retry")
    site.body = dayforce()
    assert fetch(DAYFORCE, "QA Technician").status == "ok"

BOARD = "27b45f0d-c622-42cd-b871-538af60c2131"
OPPORTUNITY = "94d2a387-be4e-4000-8055-b23f439aebf2"
UKG = f"https://recruiting2.ultipro.com/TENANT/JobBoard/{BOARD}/OpportunityDetail?opportunityId={OPPORTUNITY}"
APOLLO = "https://apollo-health-and-beauty-care.careerplug.com/jobs/3742073/apps/new"


def ukg(**fields: object) -> str:
    post = {"Title": "QA Technician", "Id": OPPORTUNITY, "Salaried": False,
            "CompensationAmount": {"Code": "CAD", "Value": "24.10"},
            "CompensationHourlyMinimum": "0.00", "CompensationHourlyMaximum": "0.00",
            "JobBoardMemberships": [{"JobBoardId": BOARD, "PublishedExternal": True}], **fields}
    return f"<script>var opportunity = new US.Opportunity.CandidateOpportunityDetail({json.dumps(post)});</script>"


def test_ukg_public_board_uses_actual_rate_not_zero_range(site: Site) -> None:
    site.robots = "User-agent: *\nDisallow: /\nAllow: */JobBoard/\nDisallow: */JobBoard/*/Styles"
    site.body = ukg()
    result = fetch(UKG + "&postingId=35501bc1-7cef-44bc-bbd7-a5d285f7b204", "QA Technician")
    assert result.salary == "Employer: 24.1 CAD hourly"
    assert site.calls[-1] == UKG
    assert fetch(UKG.replace(OPPORTUNITY, OPPORTUNITY.upper()).replace(BOARD, BOARD.upper()),
                 "QA Technician").salary == result.salary
    assert fetch(UKG, "Different").status == "miss"
    site.body = ukg(Id=BOARD)
    assert fetch(UKG, "QA Technician").status == "miss"
    site.body = ukg(JobBoardMemberships=[])
    assert fetch(UKG, "QA Technician").status == "miss"
    site.body = ukg(CompensationAmount={"Code": "CAD", "Value": "0.00"})
    assert fetch(UKG, "QA Technician").status == "miss"
    assert not supported(UKG + "&opportunityId=" + BOARD)
    assert not supported(UKG.replace("OpportunityDetail", "Account/Login"))
    site.robots += "\nDisallow: */JobBoard/*/OpportunityDetail"
    employer_detail._session.cache_clear()
    assert fetch(UKG, "QA Technician").status == "blocked"


def test_careerplug_public_posting_requires_matching_number(site: Site) -> None:
    site.body = ld({**POST, "identifier": {"value": "3742073"},
                    "baseSalary": {"currency": "CAD", "value": {"unitText": "YEAR", "value": "40000.00"}}})
    assert fetch(APOLLO, "QA Technician").salary == "Employer: 40,000 CAD yearly"
    assert fetch(APOLLO.replace("3742073", "123"), "QA Technician").status == "miss"
    assert not supported(APOLLO.removesuffix("/new"))
    assert not supported("https://example.careerplug.com/j/1234")
