"""Codex or Claude (ReviewConfig.provider) judges job fit; Python selects, validates, stores and
publishes reviews.

The sheet is read in full without changing its controls. Cached judgments are
keyed by all supplied job inputs and the prompt/model version, not row numbers.
Jobs Python can already reject skip the model and publish through the same path.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from importlib.resources import files
from math import floor
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, TypeVar
from zoneinfo import ZoneInfo

import gspread
from gspread.exceptions import APIError
from gspread.utils import ValueInputOption, ValueRenderOption, rowcol_to_a1
from pydantic import BaseModel, ConfigDict, Field
from requests.exceptions import RequestException

from shigoto.config import Config, ReviewConfig
from shigoto.db import Store
from shigoto.normalize import norm_company, norm_title
from shigoto.pay import MIN_PLAUSIBLE_ANNUAL, Pay as Pay
from shigoto.salary_display import display_salary
from shigoto.sheets import AI_COLUMNS, APP_COLUMNS, SKIPPED, job_row, open_worksheet
from shigoto.text import unverified_salary

log = logging.getLogger(__name__)
INPUT_COLUMNS = ["Job ID", "Title", "Company", "Location", "Salary", "Type", "Description", "Updated At", "Status"]
PROMPT = files("shigoto").joinpath("review_prompt.md").read_text()
POLICY_VERSION = "5"
PAY_FLOOR = 55000
UNKNOWN_PAY_POINTS = -2.5
NEAR_FLOOR = 0.95 * PAY_FLOOR  # screen for open offers and unknown hours only
SUMMARY_CHARS = 600  # Reposters' rewrites run shorter; real short ads (Job Bank) state pay or run longer.
WITHHELD = "Notes withheld: write blocked."
# Require corroborating language before accepting the model's negotiable flag.
_NEGOTIABLE = re.compile(
    r"(?<!non-)(?<!non )(?<!not )negotiable|negotiated|open to negotiation|commensurate"
    r"|(?:depend\w*\s+(?:on|upon)|based\s+(?:on|upon)|according\s+to)\b[^.\n]{0,80}\b(?:experience|qualifications?|skills)"
    r"|starting\s+(?:at|from|wage|rate|salary|pay)|\bfrom\s+(?:CAD\s*|CA)?\$|\bDOE\b",
    re.IGNORECASE,
)
# Labelled or affirmative statements only: "casual dress" and "not a part-time role" aren't casual roles.
# On-call wording goes to the model, since it can be a rota on top of regular hours.
_CASUAL = re.compile(
    r"(?:employment type|job type|position type|status|type of (?:position|employment))\s*[:\-]\s*\**\s*"
    r"(?:casual|part[- ]time|temporary part)"
    r"|\bis\s+an?\s+(?:casual|part[- ]time|relief)\s+(?:position|role|job)\b",
    re.IGNORECASE,
)
_FULL_TIME = re.compile(r"\bfull[- ]?time\b", re.IGNORECASE)
Category = Literal["Food QA", "Microbiology Lab", "QC Lab", "Biotech/Pharma", "Environmental Lab",
                   "Regulatory/Food Safety", "R&D/Product Development", "Other"]
Decision = Literal["Recommend", "Maybe", "Reject"]
BlockerCode = Literal["french_essential", "missing_mandatory_cert", "software_qa", "management_senior",
                      "essential_4plus_years", "phd_required", "unrelated", "too_far", "off_hours_shift", "casual_role",
                      "internal_only"]
ReadResult = TypeVar("ReadResult")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Blocker(StrictModel):
    code: BlockerCode
    evidence: str = Field(min_length=1, max_length=1000)


class Career(StrictModel):
    """What the job would add to her next application, separate from whether she can get it."""
    value: Literal["step_up", "useful", "lateral", "detour"]
    evidence: str = Field(pattern=r"\w")


class Judgment(StrictModel):
    canonical_job_id: str = Field(min_length=1)
    duplicate_job_ids: list[str]
    base_score: int = Field(ge=0, le=100)
    ceiling: Literal[100, 84, 79, 74, 54]
    career: Career
    schedule: str | None = Field(pattern=r"\w", max_length=300)
    verification: str | None = Field(pattern=r"\w", max_length=500)
    term: Literal["permanent", "short", "long", "unknown"]
    blockers: list[Blocker]
    category: Category
    notes: str = Field(min_length=1, max_length=1200)
    pay: Pay
    conflicting_pay: list[Pay]


class AIFields(StrictModel):
    reviewed_at: str
    score: int = Field(ge=0, le=100)
    notes: str
    decision: Decision
    category: Category
    salary: str | None = Field(default=None, exclude=True)  # Derived for SQLite-backed rows only.

    def cells(self) -> dict[str, str | int]:
        cells: dict[str, str | int] = {"AI Reviewed At": self.reviewed_at, "AI Score": self.score,
                                       "AI Notes": self.notes, "AI Decision": self.decision, "AI Category": self.category}
        if self.salary is not None:
            cells["Salary"] = self.salary
        return cells


class Failure(StrictModel):
    job_id: str
    error: str
    original_notes: str | None = None
    retry_succeeded: bool | None = None
    retry_error: str | None = None


class ReviewReport(BaseModel):
    reviewed: int = 0  # every published result, including skipped
    skipped: int = 0  # published without a model call
    recommend: int = 0
    maybe: int = 0
    reject: int = 0
    pending: int = 0
    held: int = 0
    failures: list[Failure] = Field(default_factory=list)
    # Populated only for dry runs so proposed scores/notes can be inspected.
    previews: dict[str, AIFields] = Field(default_factory=dict)

    def stats(self) -> dict[str, int]:
        return {"ai_reviewed": self.reviewed, "ai_skipped": self.skipped, "ai_recommend": self.recommend,
                "ai_maybe": self.maybe, "ai_reject": self.reject, "ai_pending": self.pending,
                "ai_held": self.held, "ai_errors": len(self.failures)}


@dataclass(frozen=True)
class ReviewJob:
    values: dict[str, str]
    updated_at: datetime
    sheet_input: dict[str, str] | None = None
    posting: str = ""

    @property
    def job_id(self) -> str:
        return self.values["Job ID"]

    @property
    def limited(self) -> bool:
        description = self.values["Description"].strip()
        return not description or description.endswith("[truncated]")


class ChangedRow(RuntimeError):
    """The job was edited or skipped before its review could be published."""


class ReviewerUnavailable(RuntimeError):
    """Stop further calls this run on login, usage, process or timeout failures."""


class ReviewSheet:
    """Pace reads below the service-account quota and retry transient read failures.

    The write path retains its own one-row retry/reporting rules. Read pacing also
    spaces those writes, so a cached 40-job run cannot burst through Sheets quotas.
    """

    def __init__(self, worksheet: gspread.Worksheet) -> None:
        self.worksheet = worksheet
        self.next_read = 0.0

    def read(self, fetch: Callable[[], ReadResult]) -> ReadResult:
        for attempt in range(3):
            delay = self.next_read - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.next_read = time.monotonic() + 1.2  # 50 reads/minute; leave room for sync/open calls.
            try:
                return fetch()
            except (APIError, RequestException) as error:
                if isinstance(error, APIError) and error.code != 429 and error.code < 500:
                    raise
                if attempt == 2:
                    raise
                time.sleep(60 if isinstance(error, APIError) and error.code == 429 else 2 ** (attempt + 1))
        raise AssertionError("unreachable")

    def get_all_values(self) -> list[list[str]]:
        return self.read(self.worksheet.get_all_values)

    def row_values(self, row: int, *, unformatted: bool = False) -> list[str]:
        option = ValueRenderOption.unformatted if unformatted else ValueRenderOption.formatted
        return [str(value) for value in self.read(lambda: self.worksheet.row_values(row, value_render_option=option))]

    def col_values(self, column: int) -> list[str]:
        return [str(value) if value is not None else ""
                for value in self.read(lambda: self.worksheet.col_values(column))]


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"Timestamp has no timezone offset: {value!r}")
    return parsed


def read_jobs(rows: list[list[str]], report: ReviewReport) -> tuple[dict[str, int], list[ReviewJob]]:
    """Resolve headers and read all underlying rows, including filtered ones."""
    header = rows[0] if rows else []
    required = INPUT_COLUMNS + AI_COLUMNS
    for name in required:
        if header.count(name) != 1:
            raise RuntimeError(f"Expected exactly one sheet header {name!r}")
    columns = {name: index for index, name in enumerate(header) if name}
    jobs: list[ReviewJob] = []
    ids: set[str] = set()
    for row in rows[1:]:
        values = {name: row[index] if index < len(row) else "" for name, index in columns.items()}
        job_id = values["Job ID"]
        if not job_id:
            continue
        if job_id in ids:
            raise RuntimeError(f"Duplicate sheet Job ID: {job_id}")
        ids.add(job_id)
        if values["Status"] == "Closed" or values.get("Application Status", "").strip().casefold() == "skip":
            continue  # Skip doubles as the reviewer's manual close.
        try:
            updated = timestamp(values["Updated At"])
        except ValueError as error:
            report.failures.append(Failure(job_id=job_id, error=str(error)))
            continue
        jobs.append(ReviewJob(values, updated))
    return columns, jobs


def job_input(job: ReviewJob) -> dict[str, str]:
    return {name: job.values.get(name, "") for name in [*INPUT_COLUMNS, "City"]}


def review_evidence(store: Store, jobs: list[ReviewJob]) -> list[ReviewJob]:
    """Only expand the exact sheet revision. User edits and row order stay sheet-owned."""
    saved = {job.job_id: job for job in store.visible_jobs()}
    result = []
    for job in jobs:
        stored = saved.get(job.job_id)
        if not stored:
            if not store.conn.execute("SELECT 1 FROM jobs WHERE job_id=?", (job.job_id,)).fetchone():
                result.append(job)
            continue
        if stored.status or stored.updated_at != job.values["Updated At"]:
            continue  # waiting for sync
        inputs = job_input(job)
        full = dict(zip(APP_COLUMNS, job_row(stored, len(stored.description)), strict=True))
        # Never pass another opening's pay or terms to the model on a title match.
        keys = store.job_requisitions(job.job_id)
        if keys:
            posting = next(iter(keys)) if len(keys) == 1 else job.job_id
        else:
            posting = hashlib.sha256(json.dumps([full[k] for k in POSTING_FIELDS]).encode()).hexdigest()
        result.append(ReviewJob({**job.values, **full}, job.updated_at, inputs, posting))
    return result


def group_key(job: ReviewJob) -> tuple[str, str, str]:
    return (norm_company(job.values["Company"]), norm_title(job.values["Title"]),
            (job.values.get("City") or job.values["Location"]).casefold().strip() + "|" + job.posting)


def policy_hash(config: ReviewConfig) -> str:
    return hashlib.sha256(json.dumps([POLICY_VERSION, PROMPT, config.model, config.reasoning_effort]).encode()).hexdigest()


def input_hash(group: list[ReviewJob]) -> str:
    return hashlib.sha256(json.dumps([job_input(j) for j in sorted(group, key=lambda j: j.job_id)],
                                    sort_keys=True).encode()).hexdigest()


def review_reason(store: Store, job: ReviewJob, policy: str,
                  by_id: dict[str, ReviewJob] | None = None) -> Literal["fresh", "policy"] | None:
    # Never judge a title alone. A blank row waits, unscored, until a detail fetch fills it.
    if not job.values["Description"].strip():
        return None
    # Updated At moves when this job's own content changes. Its duplicates changing or closing
    # doesn't requeue it: that re-judged whole groups of unchanged jobs for no change in outcome.
    try:
        if timestamp(job.values["AI Reviewed At"]) < job.updated_at:
            return "fresh"
    except ValueError:
        return "fresh"
    # Check the latest publication before decoding it. Older policies used different schemas.
    saved = store.conn.execute(
        """SELECT policy, result, fields FROM ai_results WHERE job_id=? AND written_at IS NOT NULL
           AND julianday(written_at) >= julianday(?) ORDER BY julianday(written_at) DESC, rowid DESC LIMIT 1""",
        (job.job_id, job.values["Updated At"])).fetchone()
    if saved is None:
        return "fresh"
    if saved["policy"] != policy:
        return "policy"
    # Reapply a tighter floor to cached evidence without rejudging unaffected jobs.
    score = AIFields.model_validate_json(saved["fields"]).score
    if score < 55:
        return None
    result = Judgment.model_validate_json(saved["result"])
    canonical = (by_id or {}).get(result.canonical_job_id, job)
    return "fresh" if score > resolve_pay(result, canonical)[1] else None


def review_queue(store: Store, rows: list[ReviewJob], policy: str, by_id: dict[str, ReviewJob],
                 report: ReviewReport) -> list[ReviewJob]:
    fresh, backlog = [], []
    for job in rows:
        reason = review_reason(store, job, policy, by_id)
        if reason == "fresh":
            fresh.append(job)
        elif reason == "policy":
            backlog.append(job)
    rescore = store.get_meta("rescore_policy") == policy
    report.held = 0 if rescore else len(backlog)
    queue = fresh + (backlog if rescore else [])
    report.pending = len(queue) + len(report.failures)
    return queue


def annual_pay(pay: Pay, amount: float | None, *, screen: bool = False) -> float | None:
    """Rank using regular low hours. Give the offer its best case when checking eligibility."""
    if amount is None or pay.currency != "CAD" or (pay.unit == "hourly" and amount > 1000):
        return None
    hours = pay.screen_hours if screen else pay.ranking_hours
    factor = {"annual": 1, "monthly": 12, "semimonthly": 24, "biweekly": 26, "weekly": 52,
              "hourly": 52 * hours}.get(pay.unit)
    return amount * factor if factor else None


def pay_is_open(job: ReviewJob) -> bool:
    return bool(_NEGOTIABLE.search(f"{job.values['Salary']}\n{job.values['Description']}"))


def rule_judgment(job: ReviewJob) -> Judgment | None:
    """The Reject Python already knows without a model call, or None if the model must judge the job."""
    # Even structured pay can contradict the description or omit paid hours.
    casual = _CASUAL.search(job.values["Description"])
    if casual and not _FULL_TIME.search(f"{job.values['Type']}\n{job.values['Description']}"):
        unknown = Pay(minimum=None, maximum=None, currency=None, unit="unknown", weekly_hours=None, max_weekly_hours=None,
                      scheduled_raise_to=None, negotiable=False)
        return Judgment(canonical_job_id=job.job_id, duplicate_job_ids=[], base_score=0,
                        ceiling=54, term="unknown", schedule=None,
                        career=Career(value="lateral", evidence="Not assessed"),
                        verification=None, conflicting_pay=[],
                        blockers=[Blocker(code="casual_role", evidence=casual.group(0))], category="Other",
                        notes=f'{SKIPPED}: the posting says "{casual.group(0)}".', pay=unknown)
    return None


# Every judged field except identity and timing. Reposts under a new ID (LinkedIn, ZipRecruiter
# jids, Job Bank) often match on all of them.
POSTING_FIELDS = ["Title", "Company", "Location", "Salary", "Type", "Description", "City"]


def twin_judgment(store: Store, job: ReviewJob, group: list[ReviewJob], policy: str,
                  fingerprints: dict[str, str]) -> Judgment | None:
    """A current judgment of an identical posting in the group, reused standalone so a repost
    costs no model call. None when no group member has the same fields and a current result.
    Only a twin judged as its own canonical counts: a duplicate's score can lean on its canonical's
    pay wording, which a standalone copy wouldn't see."""
    posting = [job.values.get(name, "") for name in POSTING_FIELDS]
    for other in group:
        if other.job_id == job.job_id or [other.values.get(name, "") for name in POSTING_FIELDS] != posting:
            continue
        # Current means saved for the group as it is now, or published after the twin's own content.
        row = store.conn.execute(
            """SELECT result FROM ai_results WHERE job_id=? AND policy=?
               AND json_extract(result, '$.canonical_job_id') = job_id
               AND (fingerprint=? OR julianday(written_at) >= julianday(?))
               ORDER BY fingerprint=? DESC, written_at DESC LIMIT 1""",
            (other.job_id, policy, fingerprints[other.job_id], other.values["Updated At"],
             fingerprints[other.job_id])).fetchone()
        if row:
            log.info("Job ID %s: reusing the judgment of identical posting %s", job.job_id, other.job_id)
            return Judgment.model_validate_json(row["result"]).model_copy(
                update={"canonical_job_id": job.job_id, "duplicate_job_ids": []})
    return None


def job_data(focus: ReviewJob, group: list[ReviewJob]) -> str:
    records = [job_input(job) for job in group]
    for record in records:
        if unverified_salary(record["Salary"]):
            record["Salary"] = ""
    return json.dumps({"focus_job_id": focus.job_id, "jobs": records,
                       "review_month": datetime.now(ZoneInfo("America/Winnipeg")).strftime("%Y-%m")}, ensure_ascii=False)


def run_codex(focus: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
    """A fresh, tool-free `codex exec` call on the saved ChatGPT login in `codex_home`, never an API key.

    Only PATH and CA settings are inherited: no API keys, proxies, Sheets credentials or T3 config.
    """
    with TemporaryDirectory(prefix="shigoto-review-") as directory:
        work = Path(directory)
        schema, output = work / "schema.json", work / "result.json"
        schema.write_text(json.dumps(Judgment.model_json_schema()))
        prompt = PROMPT + "\n\nJOB DATA\n" + job_data(focus, group)
        env = {name: value for name, value in os.environ.items()
               if name in {"PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "CODEX_CA_CERTIFICATE"}}
        env.update(HOME=directory, CODEX_HOME=str(config.codex_home.resolve()))
        command = [config.codex_bin, "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
                   "--skip-git-repo-check", "--no-subagents", "--sandbox", "read-only", "--output-schema", str(schema),
                   "-o", str(output), "--model", config.model]
        overrides = ["forced_login_method=\"chatgpt\"", "cli_auth_credentials_store=\"file\"",
                     "approval_policy=\"never\"", "features.shell_tool=false", "features.unified_exec=false",
                     "features.apps=false", "web_search=\"disabled\"",
                     "project_doc_max_bytes=0", f"model_reasoning_effort=\"{config.reasoning_effort}\""]
        for override in overrides:
            command.extend(["-c", override])
        command.append("-")
        try:
            completed = subprocess.run(command, input=prompt, text=True, cwd=work, env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                       timeout=config.timeout_seconds, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ReviewerUnavailable(str(error)) from error
        if completed.returncode:
            raise ReviewerUnavailable(f"Codex exited {completed.returncode}: {completed.stderr.strip()[-2000:]}")
        if not output.exists():
            raise ValueError("Codex produced no structured review")
        return Judgment.model_validate_json(output.read_text())


def run_claude(focus: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
    """A fresh, tool-free `claude -p` call on the Claude subscription token, never an API key.

    The prompt is the system prompt and the job data arrives on stdin. Only PATH, CA settings and
    CLAUDE_CODE_OAUTH_TOKEN are inherited: no API keys, proxies, Sheets credentials or T3 config.
    """
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
    if not token:
        raise ReviewerUnavailable("CLAUDE_CODE_OAUTH_TOKEN is not set; create one with `claude setup-token`")
    with TemporaryDirectory(prefix="shigoto-review-") as directory:
        env = {name: value for name, value in os.environ.items()
               if name in {"PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS"}}
        env.update(HOME=directory, CLAUDE_CODE_OAUTH_TOKEN=token)
        command = [config.claude_bin, "-p", "--model", config.model, "--effort", config.reasoning_effort,
                   "--system-prompt", PROMPT, "--json-schema", json.dumps(Judgment.model_json_schema()),
                   "--output-format", "json", "--tools", "", "--strict-mcp-config", "--setting-sources", "",
                   "--disable-slash-commands", "--no-session-persistence"]
        try:
            completed = subprocess.run(command, input="JOB DATA\n" + job_data(focus, group), text=True, cwd=directory, env=env,
                                       capture_output=True, timeout=config.timeout_seconds, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ReviewerUnavailable(str(error)) from error
    try:
        output = json.loads(completed.stdout)
    except json.JSONDecodeError:
        output = None
    # Login, usage-limit and API errors come back as is_error with the reason in `result`.
    if completed.returncode or not isinstance(output, dict) or output.get("is_error"):
        reason = output.get("result") if isinstance(output, dict) else None
        raise ReviewerUnavailable(f"Claude exited {completed.returncode}: {reason or completed.stderr.strip()}")
    if output.get("structured_output") is None:
        raise ValueError("Claude produced no structured review")
    return Judgment.model_validate_json(json.dumps(output["structured_output"]))


def run_model(focus: ReviewJob, group: list[ReviewJob], config: ReviewConfig) -> Judgment:
    """Judge with the configured provider's CLI."""
    return (run_codex if config.provider == "codex" else run_claude)(focus, group, config)


def validate_references(result: Judgment, focus: ReviewJob, group: list[ReviewJob]) -> None:
    ids = {job.job_id for job in group}
    duplicates = result.duplicate_job_ids
    if result.canonical_job_id not in ids or not set(duplicates) <= ids:
        raise ValueError("The model referenced an unknown Job ID")
    if result.canonical_job_id in duplicates or len(duplicates) != len(set(duplicates)):
        raise ValueError("Invalid duplicate references")
    if focus.job_id not in {result.canonical_job_id, *duplicates}:
        raise ValueError("The model did not review the requested Job ID")


def pay_adjustment(pay: Pay, open_wording: bool) -> tuple[float, int, str]:
    """Rank the lower part of a range, but screen eligibility against its maximum."""
    # A two-digit CAD base rate may omit "/hour". Test the floor provisionally,
    # without changing the quoted unit, awarding pay points or counting premiums.
    amount = pay.maximum if pay.maximum is not None else pay.minimum
    hours_up_to = pay.weekly_hours is None and pay.max_weekly_hours is not None
    if pay.currency == "CAD" and pay.unit == "unknown" and amount is not None and 10 <= amount < 100:
        hours = pay.screen_hours
        projected = amount * hours * 52
        if projected < PAY_FLOOR:
            raise_to = pay.scheduled_raise_to
            near = projected >= NEAR_FLOOR or (raise_to is not None and raise_to * hours * 52 >= PAY_FLOOR)
            reason = f"if hourly at {hours:g} h/week, CAD ${projected:,.0f}/year is below the $55,000 floor"
            return UNKNOWN_PAY_POINTS, 74 if near else 54, reason + ", verify pay period and hours"
        midpoint = (pay.minimum + amount) / 2 if pay.minimum is not None else amount
        cap = 74 if hours_up_to or midpoint * pay.ranking_hours * 52 < PAY_FLOOR else 100
        return UNKNOWN_PAY_POINTS, cap, "verify pay period and hours"
    low, high = annual_pay(pay, pay.minimum), annual_pay(pay, pay.maximum)
    top = annual_pay(pay, amount, screen=True)
    if top is None or top < MIN_PLAUSIBLE_ANNUAL:
        return UNKNOWN_PAY_POINTS, 100, "verify base pay"
    points = UNKNOWN_PAY_POINTS
    if low is not None:
        estimate = low + min(high - low, 30000) / 3 if high is not None else low
        points = max(-8, min(4, (estimate - 60000) / (2000 if estimate < 60000 else 3000)))
    screen = pay.unit == "hourly" and pay.weekly_hours is None and not hours_up_to
    if top < PAY_FLOOR:
        flexible = high is None or (pay.negotiable and open_wording)
        later = annual_pay(pay, pay.scheduled_raise_to, screen=True)
        note = f"CAD ${top:,.0f}/year" + (" at 40 h/week" if screen else "") + ", below the $55,000 floor"
        if later is not None and later >= PAY_FLOOR:
            return points, 74, note + ", verify scheduled increase"
        if top >= NEAR_FLOOR and (screen or flexible):
            return points, 74, note + (", verify paid hours" if screen else ", verify offer")
        return points, 54, note
    if pay.unit == "hourly" and hours_up_to:
        return points, 74, "only maximum hours stated, verify paid hours and confirm at least $55,000 base"
    regular_top = high if high is not None else low
    if regular_top is not None and regular_top < PAY_FLOOR:
        hours = pay.ranking_hours
        return points, 74, f"below $55,000 at {hours:g} h/week, verify paid hours and confirm at least $55,000 base"
    if low is not None and high is not None and (low + high) / 2 < PAY_FLOOR:
        basis = f" at {pay.ranking_hours:g} h/week" if pay.unit == "hourly" else ""
        return points, 74, f"range midpoint below $55,000{basis}, confirm at least $55,000 base"
    if low is None or low < PAY_FLOOR:
        return points, 100, ("verify paid hours and " if screen else "") + "confirm at least $55,000 base"
    return points, 100, "verify paid hours and annual base" if screen else ""


def omitted_pay_cap(pay: Pay, job: ReviewJob) -> tuple[float, int, str] | None:
    """A low listing the reviewer couldn't verify should not be a recommendation."""
    salary = job.values["Salary"]
    text = job.values["Description"]
    if re.search(r"\bestimated?\b[^.\n]{0,40}\b(?:salary|pay|wage|rate|compensation)\b", text, re.I):
        return None  # Older JobSpy fallbacks lost the estimate label.
    match = re.fullmatch(
        r"(?:(?:Employer|Description): )?(?:up to )?(?:[\d,.]+ - )?(\d+(?:,\d{3})*(?:\.\d+)?) CAD"
        r"(?: (hourly|weekly|biweekly|semimonthly|monthly|yearly|annual))?", salary)
    if not match:
        return None
    amount = float(match[1].replace(",", ""))
    unit = "annual" if match[2] == "yearly" else match[2] or "unknown"
    candidate = pay.model_copy(update={"currency": "CAD", "maximum": amount, "unit": unit})
    adjustment = pay_adjustment(candidate, pay_is_open(job))
    if adjustment[1] == 100:
        return None
    # A quoted base rate plus shift premiums is direct evidence of a wage.
    if (salary.startswith("Description: ") and text.count("$") == 1
            and re.search(r"\b(?:plus|with) shift premiums?\b", text, re.I)):
        return adjustment
    return UNKNOWN_PAY_POINTS, 74, "unverified listing may be below $55,000, check employer base pay"


def resolve_pay(result: Judgment, job: ReviewJob) -> tuple[float, int, str]:
    open_wording = pay_is_open(job)
    if not result.conflicting_pay:
        pay = result.pay
        if pay.currency in (None, "CAD") and pay.minimum is None and pay.maximum is None:
            if fallback := omitted_pay_cap(pay, job):
                return fallback
        # A reposter's summary can drop the pay and hours that would reject the full ad.
        if pay.minimum is None and pay.maximum is None and len(job.values["Description"].strip()) < SUMMARY_CHARS:
            return UNKNOWN_PAY_POINTS, 74, "only a short summary was available, check pay and hours"
        return pay_adjustment(pay, open_wording)

    # Each employer figure has its own hours, period and possible exceptions.
    # Reject only if every credible figure fails, citing the highest one.
    offers: list[tuple[int, float, str]] = []
    for pay in [result.pay, *result.conflicting_pay]:
        top = annual_pay(pay, pay.maximum if pay.maximum is not None else pay.minimum, screen=True)
        if top is None or top < MIN_PLAUSIBLE_ANNUAL:
            return UNKNOWN_PAY_POINTS, 74, "verify conflicting base pay and units"
        _, cap, note = pay_adjustment(pay, open_wording)
        offers.append((cap, top, note))
    cap, _, note = max(offers, default=(74, 0.0, ""))
    if cap == 54:
        return UNKNOWN_PAY_POINTS, 54, "highest conflicting base pay is " + note
    return UNKNOWN_PAY_POINTS, 74, "verify conflicting base pay" + (", " + note if note else "")


CAREER_POINTS = {"step_up": 8, "useful": 3, "lateral": 0, "detour": 0}


def rank(result: Judgment, pay_points: float, pay_cap: int) -> int:
    """Half of fit, plus career value, pay and term. Recommend starts at 75, Maybe at 55."""
    fit = min(result.base_score, result.ceiling)
    cap = min(pay_cap, 29 if result.blockers else 100)
    if fit < 55 or cap < 55:
        return min(fit, cap)
    gap = result.ceiling == 74  # Not qualified yet, so she can't bank what the job would do for her.
    career = 0 if gap else CAREER_POINTS[result.career.value]
    total = 33 + 0.5 * fit + pay_points + career - (6 if result.term == "short" else 0)
    # Shift the rest down so these Maybes keep their order instead of piling up at 74. A gap already
    # lost its career points, so needing to verify that same gap costs nothing more.
    if result.term == "short" or result.career.value == "detour" or cap == 74 or (result.verification and not gap):
        total, cap = total - 8, min(cap, 74)
    elif gap:
        cap = min(cap, 74)
    return min(max(55, floor(total + 0.5)), fit + 8, cap)


def finalize(result: Judgment, target: ReviewJob, canonical: ReviewJob) -> AIFields:
    points, pay_cap, pay_note = resolve_pay(result, canonical)
    score = rank(result, points, pay_cap)
    notes = result.notes.strip()
    details: list[str] = []
    if not notes:
        raise ValueError("Model notes are blank")
    if result.verification and not result.blockers:
        details.append(result.verification.strip().rstrip("."))
    if result.schedule and not result.blockers:
        details.append(result.schedule.strip().rstrip("."))
    if result.term == "short":
        details.append("short or seasonal contract")
    if pay_note and not result.blockers and (score >= 55 or pay_cap == 54):
        details.append(pay_note)
    if result.blockers and not notes.startswith(SKIPPED):
        evidence = result.blockers[0].evidence.strip().rstrip(".")
        # Lead with the reason for the rejection so it isn't buried behind smaller gaps.
        if evidence and not notes.startswith(evidence):
            notes = f"{evidence}. {notes}"
    decision: Decision = "Recommend" if score >= 75 else "Maybe" if score >= 55 else "Reject"
    category = result.category
    if any(blocker.code in {"unrelated", "software_qa"} for blocker in result.blockers):
        category = "Other"
    if target.limited or canonical.limited:
        details.append("description information was limited because it was blank or truncated")
    if details:
        sentence = "; ".join(details)
        notes += " " + sentence[0].upper() + sentence[1:] + "."
    if target.job_id != canonical.job_id:
        notes = f"Duplicate of {canonical.job_id}. " + notes
    return AIFields(reviewed_at=datetime.now(ZoneInfo("America/Winnipeg")).isoformat(timespec="seconds"),
                    score=score, notes=notes, decision=decision, category=category,
                    salary=display_salary(target.values["Salary"], None if result.notes.startswith(SKIPPED) else result.pay,
                                          result.conflicting_pay)
                    if target.sheet_input is not None else None)


def save_result(store: Store, job: ReviewJob, fingerprint: str, policy: str,
                result: Judgment, fields: AIFields) -> None:
    store.conn.execute("""INSERT INTO ai_results (job_id, fingerprint, policy, result, fields)
        VALUES (?, ?, ?, ?, ?) ON CONFLICT (job_id, fingerprint, policy)
        DO UPDATE SET result=excluded.result, fields=excluded.fields, written_at=NULL, error=NULL""",
        (job.job_id, fingerprint, policy, result.model_dump_json(), fields.model_dump_json()))
    store.commit()


def locate_job(ws: ReviewSheet, job: ReviewJob, *, published_salary: str | None = None) -> tuple[dict[str, int], int]:
    """Refresh headers and IDs for every row; reject changed or closed inputs."""
    columns = {name: index for index, name in enumerate(ws.row_values(1)) if name}
    for name in INPUT_COLUMNS + AI_COLUMNS:
        if name not in columns:
            raise RuntimeError(f"Sheet header disappeared: {name}")
    matches = [index for index, value in enumerate(ws.col_values(columns["Job ID"] + 1), start=1)
               if index > 1 and value == job.job_id]
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly one current row for Job ID {job.job_id}")
    row_number = matches[0]
    row = ws.row_values(row_number)
    status = columns.get("Application Status")
    if status is not None and status < len(row) and row[status].strip().casefold() == "skip":
        raise ChangedRow(f"Job {job.job_id} skipped during review")
    for name, original in (job.sheet_input or job_input(job)).items():
        index = columns.get(name)
        current = row[index] if index is not None and index < len(row) else ""
        if name == "Salary" and current == published_salary:
            continue
        if current != original:
            raise ChangedRow(f"Job {job.job_id} changed during review: {name}")
    return columns, row_number


def write_fields(ws: ReviewSheet, job: ReviewJob, fields: AIFields) -> None:
    columns, row_number = locate_job(ws, job, published_salary=fields.salary)
    ws.worksheet.batch_update([{"range": rowcol_to_a1(row_number, columns[name] + 1), "values": [[value]]}
                               for name, value in fields.cells().items()], value_input_option=ValueInputOption.raw)
    # Refresh identity again so normal re-sorts do not make verification use old rows.
    columns, row_number = locate_job(ws, job, published_salary=fields.salary)
    row = ws.row_values(row_number, unformatted=True)
    for name, value in fields.cells().items():
        index = columns[name]
        matches = index < len(row) and row[index] == str(value)
        if name == "AI Score" and index < len(row):
            try:
                matches = float(row[index]) == value
            except ValueError:
                matches = False
        if not matches:
            raise RuntimeError(f"Review write could not be verified for {job.job_id}: {name}")


def publish_batch(sheet: ReviewSheet, jobs: list[ReviewJob], prepared: dict[str, AIFields]) -> bool:
    """Refresh identities immediately before a large write and verify by ID after it.

    Leave changed jobs pending and publish the rest. An uncertain write is never
    acknowledged in SQLite, so a restart can publish the cached judgments safely.
    """
    rows = sheet.get_all_values()
    columns, current = read_jobs(rows, ReviewReport())
    inputs = {job.job_id: job_input(job) for job in current}
    for job in jobs:
        if inputs.get(job.job_id) != (job.sheet_input or job_input(job)):
            prepared.pop(job.job_id)
    jobs = [job for job in jobs if job.job_id in prepared]
    if not jobs:
        return True
    ids = {row[columns["Job ID"]]: i for i, row in enumerate(rows, 1) if len(row) > columns["Job ID"]}
    try:
        sheet.worksheet.batch_update([
            {"range": rowcol_to_a1(ids[job.job_id], columns[name] + 1), "values": [[value]]}
            for job in jobs for name, value in prepared[job.job_id].cells().items()
        ], value_input_option=ValueInputOption.raw)
    except APIError as error:
        if error.code == 400:
            return False  # isolate a rejected payload using the one-row retry path
        raise
    _, verified = read_jobs(sheet.get_all_values(), ReviewReport())
    by_id = {job.job_id: job for job in verified}
    for job in jobs:
        after = by_id.get(job.job_id)
        salary = prepared[job.job_id].salary
        if salary is not None:
            inputs[job.job_id]["Salary"] = salary
        if (not after or job_input(after) != inputs[job.job_id]
                or any(after.values[k] != str(v) for k, v in prepared[job.job_id].cells().items())):
            raise RuntimeError(f"Batch review write could not be verified for {job.job_id}")
    return True


def review_rows(store: Store, ws: gspread.Worksheet, config: ReviewConfig, *, dry_run: bool = False,
                job_id: str | None = None, limit: int | None = None,
                judge: Callable[[ReviewJob, list[ReviewJob], ReviewConfig], Judgment] = run_model) -> ReviewReport:
    """Prepare and persist judgments before publishing the AI cells and salary display."""
    if store.sheet_rebuild_pending():
        raise RuntimeError("Finish the interrupted Sheet sync before reviewing jobs")
    report = ReviewReport()
    sheet = ReviewSheet(ws)
    _, rows = read_jobs(sheet.get_all_values(), report)
    jobs = review_evidence(store, rows)
    groups: dict[tuple[str, str, str], list[ReviewJob]] = {}
    for job in jobs:
        groups.setdefault(group_key(job), []).append(job)
    policy = policy_hash(config)
    fingerprints = {job.job_id: input_hash(groups[group_key(job)]) for job in jobs}
    by_id = {job.job_id: job for job in jobs}
    rows.sort(key=lambda job: (job.updated_at, job.job_id), reverse=True)
    eligible = review_queue(store, rows, policy, by_id, report)
    selected = [by_id[job.job_id] for job in eligible if job.job_id in by_id
                and (job_id is None or job.job_id == job_id)]
    selected = selected[:limit if limit is not None else config.max_per_run]
    if job_id is not None and not any(job.job_id == job_id for job in jobs):
        raise ValueError(f"Open Job ID not found: {job_id}")
    prepared: dict[str, AIFields] = {}
    selected_ids = {job.job_id for job in selected}
    reused: set[str] = set()  # published from an identical posting's judgment

    def prepare(job: ReviewJob, result: Judgment, *, cached: bool = False, fresh: bool = False) -> None:
        group = groups[group_key(job)]
        fingerprint = fingerprints[job.job_id]
        validate_references(result, job, group)
        # Never overwrite a member of an already confirmed group with a conflicting
        # canonical. Publish this job on its own instead, leaving other members' results
        # untouched, so it does not stay pending and get re-judged on every run.
        for member_id in {result.canonical_job_id, *result.duplicate_job_ids}:
            member = store.conn.execute("SELECT result FROM ai_results WHERE job_id=? AND fingerprint=? AND policy=?",
                                        (member_id, fingerprint, policy)).fetchone()
            if member and Judgment.model_validate_json(member["result"]).canonical_job_id != result.canonical_job_id:
                log.warning("Job ID %s: canonical %s conflicts with the saved result for %s; publishing it standalone",
                            job.job_id, result.canonical_job_id, member_id)
                result = result.model_copy(update={"canonical_job_id": job.job_id, "duplicate_job_ids": []})
                break
        # A newly confirmed duplicate inherits an existing canonical judgment,
        # including when its canonical was published in an earlier capped run.
        known = store.conn.execute("SELECT result FROM ai_results WHERE job_id=? AND fingerprint=? AND policy=?",
                                   (result.canonical_job_id, fingerprint, policy)).fetchone()
        if known and not cached:
            prior = Judgment.model_validate_json(known["result"])
            members = {result.canonical_job_id, *result.duplicate_job_ids, *prior.duplicate_job_ids}
            result = prior.model_copy(update={"duplicate_job_ids": sorted(members - {prior.canonical_job_id})})
            validate_references(result, job, group)
        elif fresh:
            # Check the decision after resolving duplicate conflicts, since canonical pay can cap it.
            fields = finalize(result, job, by_id[result.canonical_job_id])
            first = confirmations.pop(job.job_id, None)
            if fields.decision == "Recommend":
                if first is None:
                    # Use the same queue so provider failures also stop new confirmation calls.
                    confirmations[job.job_id] = result
                    pending.insert(0, (group_key(job), job))
                    return
                result = first
        canonical = by_id[result.canonical_job_id]
        for target_id in {result.canonical_job_id, *result.duplicate_job_ids}:
            target = by_id[target_id]
            fields = finalize(result, target, canonical)
            if target_id in selected_ids:
                prepared[target_id] = fields
            if not dry_run:
                existing = store.conn.execute("SELECT result FROM ai_results WHERE job_id=? AND fingerprint=? AND policy=?",
                                              (target_id, fingerprints[target_id], policy)).fetchone()
                if target_id not in selected_ids and existing:
                    continue
                save_result(store, target, fingerprints[target_id], policy, result, fields)

    # Only the CLI calls run off-thread. Save each result before looking up another
    # member of its group so twins and confirmed duplicates see the same cache.
    workers = 5 if config.provider == "codex" else 1
    pending = [(group_key(job), job) for job in selected]
    running: dict[Future[Judgment], ReviewJob] = {}
    confirmations: dict[str, Judgment] = {}
    stopped = False
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while pending or running:
            busy = {group_key(job) for job in running.values()}
            while not stopped and len(running) < workers:
                index = next((i for i, (key, _) in enumerate(pending) if key not in busy), None)
                if index is None:
                    break
                key, job = pending.pop(index)
                if job.job_id in prepared:
                    continue
                group = groups[key]
                try:
                    cached = store.conn.execute(
                        "SELECT result FROM ai_results WHERE job_id=? AND fingerprint=? AND policy=?",
                        (job.job_id, fingerprints[job.job_id], policy)).fetchone()
                    if cached:
                        prepare(job, Judgment.model_validate_json(cached["result"]), cached=True)
                    elif (twin := twin_judgment(store, job, group, policy, fingerprints)) is not None:
                        prepare(job, twin)
                        reused.add(job.job_id)
                    elif (rule := rule_judgment(job)) is not None:
                        prepare(job, rule)
                    elif any(f.done() for f in running):
                        # A provider failure may have arrived during lookup. Handle it before submitting.
                        pending.insert(index, (key, job))
                        break
                    else:
                        running[pool.submit(judge, job, group, config)] = job
                        busy.add(key)
                except ValueError as error:
                    report.failures.append(Failure(job_id=job.job_id, error=str(error)))
            if not running:
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                job = running.pop(future)
                try:
                    prepare(job, future.result(), fresh=True)
                except ReviewerUnavailable as error:
                    stopped = True  # Drain calls already in flight but spend no more quota.
                    report.failures.append(Failure(job_id=job.job_id, error=str(error)))
                except ValueError as error:
                    report.failures.append(Failure(job_id=job.job_id, error=str(error)))
    if dry_run:
        report.previews = prepared
        return report
    ready_jobs = [job for job in selected if job.job_id in prepared]
    batched = len(ready_jobs) >= 10 and publish_batch(sheet, ready_jobs, prepared)
    decisions: Counter[str] = Counter()
    for job in selected:
        ready = prepared.get(job.job_id)
        if ready is None:
            continue
        fields = ready
        failure: Failure | None = None
        try:
            if not batched:
                write_fields(sheet, job, fields)
        except (APIError, RequestException) as error:
            failure = Failure(job_id=job.job_id, error=str(error), original_notes=fields.notes, retry_succeeded=False)
            report.failures.append(failure)
            # Retain notes for transient transport/quota failures. A rejected payload
            # gets exactly the legacy one-row fallback; all other values stay fixed.
            if isinstance(error, APIError) and error.code not in {429} and error.code < 500:
                fields = fields.model_copy(update={"notes": WITHHELD})
            try:
                if isinstance(error, APIError) and error.code == 429:
                    time.sleep(60)
                write_fields(sheet, job, fields)
                failure.retry_succeeded = True
            except (APIError, RequestException, RuntimeError) as retry_error:
                failure.retry_error = str(retry_error)
                store.conn.execute("UPDATE ai_results SET error=? WHERE job_id=? AND fingerprint=? AND policy=?",
                                   (failure.model_dump_json(), job.job_id, fingerprints[job.job_id], policy))
                store.commit()
                continue
        except ChangedRow as error:
            report.failures.append(Failure(job_id=job.job_id, error=str(error), original_notes=fields.notes))
            continue
        except RuntimeError as error:
            report.failures.append(Failure(job_id=job.job_id, error=str(error), original_notes=fields.notes))
            break  # A changed identity or an uncertain write needs inspection.
        store.conn.execute("UPDATE ai_results SET fields=?, written_at=?, error=? "
                           "WHERE job_id=? AND fingerprint=? AND policy=?",
                           (fields.model_dump_json(), fields.reviewed_at, failure.error if failure else None,
                            job.job_id, fingerprints[job.job_id], policy))
        if not batched:
            store.commit()
        decisions[fields.decision] += 1
        report.skipped += fields.notes.startswith(SKIPPED) or job.job_id in reused
    if batched:
        store.commit()
    report.reviewed = sum(decisions.values())
    report.recommend, report.maybe, report.reject = (decisions[name] for name in ("Recommend", "Maybe", "Reject"))
    # Report the live backlog after writes, so changed/added rows remain visible.
    remaining = ReviewReport()
    try:
        _, current = read_jobs(sheet.get_all_values(), remaining)
    except (APIError, RequestException, RuntimeError) as error:
        report.pending = max(0, report.pending - report.reviewed)
        report.failures.append(Failure(job_id="", error=f"Backlog refresh failed: {error}"))
        return report
    review_queue(store, current, policy, by_id, remaining)
    report.pending, report.held = remaining.pending, remaining.held
    return report


def review(config: Config, *, dry_run: bool = False, job_id: str | None = None,
           limit: int | None = None) -> ReviewReport:
    """Manual review never creates, rebuilds, resizes or configures a worksheet."""
    if config.google_credentials is None or not config.sheet.spreadsheet_id:
        raise RuntimeError("GOOGLE_APPLICATION_CREDENTIALS and SHIGOTO_SPREADSHEET_ID must be set")
    if limit is not None and limit < 1:
        raise ValueError("Review limit must be positive")
    ws = open_worksheet(config.google_credentials, config.sheet, create=False)
    if ws.title in {"Applied", "Closed"}:
        raise RuntimeError("Cannot review a formula-view worksheet")
    store = Store(config.db_path)
    try:
        return review_rows(store, ws, config.review, dry_run=dry_run, job_id=job_id, limit=limit)
    finally:
        store.close()
