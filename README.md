# shigoto

Self-hosted job aggregator. Every 6 hours it searches job boards, normalizes and deduplicates results into SQLite, syncs Google Sheets, then reviews a configured batch of jobs, default 120, with the Codex CLI on a ChatGPT login (or, configured, the Claude Code CLI on a Claude subscription token). Python handles selection, pay arithmetic, validation and writes. The model judges job fit from the complete posting.

```
Search -> save source records -> verify employer facts -> reconcile copies -> sync job rows
SQLite evidence + current Sheet status -> Codex/Claude -> save judgment -> verify five AI cells
```

## Sources

| Source | How | Rate limiting |
| --- | --- | --- |
| Indeed | [JobSpy](https://github.com/speedyapply/JobSpy), every term x city, 7-day window at cap 200; weekly no-date-limit sweep at cap 400 | JobSpy: effectively unlimited |
| LinkedIn | JobSpy, three focused OR groups; one group per run across all cities, 72-hour window at cap 50, 90s between cities | Rations each IP: through the static proxy, pages 12s apart got 429 on every other request, 30s apart passed 10 of 10, so pages and detail requests are about 30s apart. LinkedIn lets the IP fetch only a few pages a minute, so through the proxy a search waits 60s after a 429 and retries from the page it stopped at, and stops LinkedIn for the run after 5 rate-limited attempts; without it the first 429 stops the run. Descriptions fetched for at most 25 new jobs per run |
| ZipRecruiter | JobSpy, every term x city in Canada, cap 20 per search; JobSpy can paginate when records are skipped | 10s between searches; skips failed queries and stops on 429/999. With a Cloudflare clearance, fetches at most 50 open, nonexcluded postings per run. Every posting gets at most four paced requests, including redirects, with fresh sessions and a Next.js Flight fallback; failed postings rotate behind untried ones |
| Glassdoor | JobSpy, off by default | Blocks after ~30 requests; no descriptions |
| Canada Job Bank | Recent Atom feed every run; newest-first nationwide HTML search once a day. The first pass reads every page; later passes stop each term at postings older than two days before the last complete pass | robots.txt `Crawl-delay: 5` honored for feed, search and details. Keyword search is fuzzy ("QA technician" matches ~5,000 jobs), so the first pass takes hours; daily passes take a few pages per term. Same-date postings reorder between requests, so pages overlap; only a page identical to the previous one stops a term early and leaves the pass incomplete. Partner listings (Indeed, Talent.com, ...) use the partner text Job Bank embeds |
| SuccessFactors | RMK HTML tiles, per term in Canada | At least 1s between requests; robots.txt restrictions and crawl delays honored; details only for title/city matches |
| Workday | Public CXS API, per term, filtered to Canada or target-city facets | 0.5s between requests, backoff on 429 |
| SmartRecruiters | Public postings API, per term, `country=ca` | 1s between requests |
| Greenhouse, Lever, Ashby | Public board APIs, whole board filtered by title keywords; Greenhouse includes HelloFresh | 1 request per board |

HelloFresh is included through its Greenhouse board. Employer boards live in `config.yaml` (`boards:`). Existing boards were verified on 2026-10-06 to have Canadian postings. SuccessFactors includes Bureau Veritas, Cargill, Nestlé Canada and Bunge; Lactalis Canada was verified on 2026-10-12. Ingredion and Unilever use Workday. Some employer career sites still lack a verified adapter route, including Intertek, Charles River and Maple Leaf Foods. Gay Lea Foods uses Dayforce and Danone Canada uses iCIMS, which have no adapter here. Their postings may also appear through Indeed and LinkedIn. Nutrien was removed because its CSB API is disallowed by robots.txt.

ZipRecruiter detail requests try HTML first, then the lighter Next.js Flight response after a challenge, connection failure or unrecognized page. HTTP redirects and redirects encoded in Flight are checked before following them and count against the same four-request budget. Requests cannot leave HTTPS ZipRecruiter hosts. ZipRecruiter lists one posting under a new listing key and URL slug in different searches, so its jobs are grouped by the URL's `jid`. A blank job copies the text of an already described job with the same `jid`; otherwise each posting is fetched once and fills every pending job sharing it. The configured description delay applies between postings even after failures; retries within a posting back off at 2, 4 and 8 seconds with the default delay. At the default 50-posting cap, description enrichment makes at most 200 HTTP requests per run. A 404/410 marks a posting checked; blocked and unrecognized pages remain pending. Logs report every request, description length and completed/attempted job counts.

ZipRecruiter is disabled in `config.yaml`: since Nov 30 2026 it redirects every logged-out search, including its public `/Jobs/...` pages, to `/authn/login`, even with a valid Cloudflare clearance. Without searches there is no clearance, so its description fetches and closure checks skip too. The rest of this section describes how it worked before.

ZipRecruiter answers almost every request with a Cloudflare challenge, even from residential proxies. With `SHIGOTO_BYPARR_URL` and `SHIGOTO_PROXY` set, a [Byparr](https://github.com/ThePhaseless/Byparr) sidecar solves it once in a real browser through that proxy, which must keep one exit IP. ZipRecruiter searches, descriptions and closure checks then send that browser's cookies and User-Agent through the same proxy. On the VPS that is a ProxyEmpire static residential IP (flat monthly price, unlimited traffic); a home IP did not work, because Cloudflare gave Byparr a challenge it never passed (0 of 11 solves). A clearance is kept across runs until a request with it is challenged (403) or the proxy stops answering. Only searches solve: a solve usually takes 20-35s, times out at 45s and fails about half the time, and a failed one keeps loading ZipRecruiter until the timeout, so each run attempts at most 4. Descriptions and closure checks, including the ticks between runs, only reuse the clearance a search left. Without a clearance, ZipRecruiter sends no requests for the rest of the run, and closure checks skip its postings without counting them as checked.

JobSpy stores successful search checkpoints per site and query group in `meta`, using the pass start time so jobs indexed during a pass remain covered next run. After missed or failed runs, the lookback grows to cover the gap plus two hours. A first pass is a full sweep. Indeed and each LinkedIn group also sweep weekly to catch delayed indexing. Exceptions and logged search errors skip that query and leave the pass incomplete while remaining queries continue. A 429/999 stops that source for the run. Incomplete passes keep the jobs they found and leave the checkpoint unchanged. Group rotation still advances, and a weekly sweep counts as done once tried, since LinkedIn's rate limit stops nearly every one partway; retrying it every run kept two groups from any complete pass for over a week.

## Relevance filter

Employer boards and the main filter recognize cleanroom, aseptic filling, contamination control, regulatory and quality systems titles. LinkedIn also searches for aseptic filling in the QC group. Senior food safety and QC microbiology jobs can pass to review, including Senior Food Safety Systems Analyst. Customer support, technical support, sales and account management titles are excluded. QA team support roles remain eligible.

Indeed and Workday match search terms against descriptions, so "food safety" alone would pull in every line cook with a food-handler certificate. Every job's title must therefore contain one of `title_keywords` (whole word, or prefix with a trailing `*`), and none of `exclude_title_keywords`, unless that keyword's `exclude_title_exceptions` also match: "Senior Lab Technician" passes, "Senior QA Specialist" does not. A bare bench title with no keyword ("Technologist", "Technician II") also passes when its description names at least four different bench-work terms (microbiology, aseptic, LIMS, media prep, autoclave, ...); plant compliance words like GMP and HACCP don't count. Board sources filter on title alone, and LinkedIn search results carry no description, so in practice this applies to Indeed listings. Company names must not match `exclude_companies`, using the same case/accent-insensitive whole-word and trailing `*` prefix rules. A job type that is part-time without a full-time option (`parttime`, `Part-time, Contract`) is always a Casual Role and is rejected with reason `job_type`. Indeed's older `Toronto, ON, CA` locations are stored as `Toronto, ON, Canada`, its current spelling, so the switch doesn't look like an edit that queues another review. Multi-location text drops US and UK components, then chooses a matching city in configured city order. JobSpy keeps the searched city even for distant suburbs, so a location whose every place is in `too_far_locations` (Guelph, Barrie, Nanaimo, ...) is rejected with reason `location`; the model judges the distance of everything else. New jobs are ingested only for configured cities (or their suburb aliases) and matching titles. Known postings still update if their latest fields fail the filters. Every run also re-applies the current city, too-far, title and company filters to all stored jobs. Jobs that no longer pass get `excluded_at` and disappear from the sheet, but stay in SQLite with their reviews. Relaxing the filters restores them. New rejected postings are saved in `rejected_postings` with raw JSON, a location/title/excluded_title/company reason and first/last-seen timestamps. Later acceptance, through a scrape or replay, preserves the original first-seen date. Rows unseen for 60 days are pruned. Run stats count each rejection reason.

## Dedup and change detection

- `job_sources` maps every `(source, source_id)` to a `job_id`, so the same posting seen again is always the same job. It also stores the latest raw adapter record as JSON, before normalization, for `shigoto reprocess`.
- A new posting merges with a stored job of the same requisition, title and city, even from the same source. The requisition comes from the employer page an aggregator links to, or a full listing's own URL, and only known ATS link formats count: Workday (`R820542` in `..._R820542/apply`), Greenhouse, Lever, Ashby, Rippling, SmartRecruiters, iCIMS, Dayforce, ADP, BambooHR, Oracle, Workable, CareerPlug, Jobvite, Breezy, ApplyToJob, UKG, Cornerstone, Njoyn, and SuccessFactors, Radancy and Phenom career sites. Unknown links give no requisition, because a guessed number can be a board or category ID. IDs are scoped to the tenant where they are only unique per employer, and slugs, locales, `/apply` suffixes and tracking parameters are ignored. ZipRecruiter's relistings of one posting and Indeed's link to the same requisition therefore land on one job. A relisted posting doesn't replace the first listing's text. One requisition advertised in several cities keeps one job per city. Postings that link different requisitions in the same tenant never merge, not even on company, title and city, and an old row that already holds two such requisitions takes no more postings. SmartRecruiters is the exception: it gives job boards their own id for a posting, so its ids can prove a match but never rule one out.
- Without a shared requisition, two sources must agree on employer, title, metro and a substantial description after formatting differences are removed. A posting with no description waits separately. Different known posting dates more than seven days apart block a text-only match. Explicit site, shift or contract conflicts can veto even a shared posting number. Dayforce postings can have separate publication numbers for the same verified requisition.
- Apply URLs learned later (Indeed's closure check backfills them) can reveal that two stored jobs are one requisition. Every sheet sync merges those, right after backing up the sheet's reviewer values and before the rebuild, so no edit is lost. The kept job is the one marked Applied, then one with an Applied At date, then Skip, then other reviewer edits, then the oldest. It takes the duplicate's source links, fills its blank description, salary, type and Posted date, keeps the earliest First Seen, and fills its blank reviewer values from the duplicate (both `User Notes` are kept). Its own AI values stay. It stays closed only if both were closed; otherwise closure checks, now covering both postings' links, settle it again. AI notes that called the duplicate canonical now name the kept job. The duplicate's job, reviews and AI results are deleted, and its sheet row disappears. LinkedIn details can supply an external application link when the public page exposes one.
- Each scrape checks up to 40 linked employer pages, including jobs already described by aggregators. Missing descriptions and promising jobs with missing pay get priority. Shigoto checks known HTTPS posting routes, honors robots rules, and requires a matching title and posting identity. It reads embedded Dayforce data, UKG fixed pay or a single structured JobPosting, including CareerPlug public job pages. Unsupported hosts are counted in logs. A failed parse never closes a job.
- SQLite keeps the original search records, fetched descriptions and verified employer data separately. Structured base pay and employer text take priority. Explicit conflicting employer rates remain visible. Missing or estimated pay can be recovered from the description. A failed refresh retains recent evidence and falls back to the listing after two weeks without verification. Material changes to the effective review fields advance `Updated At`.
- A job becomes a closure candidate when no full-listing source (Workday, SmartRecruiters, Greenhouse, Lever, Ashby or SuccessFactors) has seen it in the last two days. Indeed, LinkedIn and Job Bank searches are partial, so their postings are checked directly whether or not they are still listed. Glassdoor can't be checked, and ZipRecruiter lags employers by days and keeps showing closed postings as active. Their links are ignored when a job has a checkable source; jobs listed only on those two sites close once none of their links has been seen for 30 days, without requests, unless an apply URL gives them a check. With ZipRecruiter configured, such a job's ZipRecruiter posting is also checked once it has gone two days unseen, which can close it sooner. Candidates are checked least recently checked first, then stalest, so the request budget rotates through every candidate. A job is due a day after its last check; each consecutive "alive" answer beyond the first doubles the wait, up to 4 days. The employer settles the job either way when it answers, since aggregators keep listing postings the employer has removed and sometimes end listings for jobs still open. Its answer comes from a full-listing source, or from the page behind an apply URL when no full-listing source has the job. When it can't answer, every checkable source must confirm removal before the app sets `closed_at` and marks the job `Closed`:
  - Employer pages: Indeed and ZipRecruiter give the employer's apply URL, saved in `job_sources.apply_url`. Indeed's closure check also backfills it for stored jobs. Only recognized ATS hosts are requested: Workday, Greenhouse, Lever, JazzHR (public ApplyToJob postings), SuccessFactors (`*.jobs.hr.cloud.sap` pages, whose "not available at this time" message is English only) and Oracle (a `recruitingCEJobRequisitionDetails` lookup returning `count: 0`). `grnh.se` shortlinks, Oracle URLs without a site ID and robots-blocked `career*.successfactors.*` pages can't be checked. Other hosts are display-only.
  - Indeed: one GraphQL `jobData` request (the mobile API JobSpy uses) per 100 jobs reports `expired`. Viewjob pages are behind a bot challenge. A posting hosted on Indeed has no other employer page, so its expiry settles the job even when LinkedIn still lists it.
  - LinkedIn: the guest posting page returns 404/410 or shows its "No longer accepting applications" banner. Requests are at least 30s apart, and the first inconclusive answer, usually a rate limit, stops LinkedIn checks for the run.
  - ZipRecruiter, only for jobs with no other checkable source or employer page, and only with a Cloudflare clearance: the posting returns 404/410 or its page data has `status.deactivatedAtUtc` (the "This job posting has expired" page). `status.isActive` counts as alive for backoff, but never outlasts the 30-day rule. Each posting uses the description fetcher's four-request budget and counts once against the closure budget. Jobs sharing a `jid` share one answer per run, postings are `ziprecruiter_delay_seconds` apart, and three inconclusive postings in a row stop ZipRecruiter checks for the run. Skipped and rejected jobs get no requests. A ZipRecruiter closure isn't the employer's, so a later sighting reopens the job.
  - Job Bank and board sources: a posting endpoint returns HTTP 404/410 (expired Job Bank postings redirect to a 410), Workday returns 403 `S22` for an unposted requisition, or a successful complete Ashby board response omits the posting. Workday links on the shared `myworkdaysite.com` host are checked on the board's own host.

  Employer sources are asked first, then Indeed answers settle the job when it is still open there. Other sources share `liveness_max_per_run` (default 40) requests per run. Between runs, `serve` ticks every `tick_minutes` (default 10) with `liveness_max_per_tick` (default 10) more requests, writes only changed `Status` cells and reapplies the filter when a job closes; jobs over budget wait for the next tick. Excluded jobs spend no closure-check requests until restored. Skipped jobs spend none either, and neither do current AI rejects unless the saved Application Status is Applied or Applied At is filled. Jobs with only uncheckable links still close automatically after 30 days unseen, including rejects, without making requests. Application edits are picked up by the regular Sheet sync. A changed posting or a later review that promotes the job resumes checks. Decisions use the latest published AI result or a newer Sheet backup; an unpublished review does not replace the published decision. Errors, rate limits, robots restrictions, redirects to another host and unexpected responses are inconclusive and fall back on the aggregators. Current SmartRecruiters robots rules block its API, Ashby robots retrieval returns 401, and SuccessFactors' generic error redirects are inconclusive, so those direct checks can't confirm removal. For those three sources, an inconclusive check counts as gone once the posting has been missing for two days while another posting on the same board was seen in that time, so a board that fails can't look like closures. If a partial failure ever hides a single posting that long, its next sighting reopens the job. A job that spent requests without settling moves back in the queue. Seeing a closed job again clears `closed_at` and queues it for an immediate recheck, since Indeed search can still list expired postings. A job closed by its employer doesn't bounce like that: aggregator sightings only reopen it for a recheck once a week, in case a requisition reopened at the same URL, while a sighting on the employer's own listing reopens it right away. Status changes sync without changing `Updated At` or `content_hash`.

## Google Sheet

The canonical tab is `Jobs to Review`. The configured `sheet.worksheet_id` identifies the existing master tab across renames; a missing explicit ID stops the run rather than falling back to a same-named lookup view. Without an ID, `sheet.worksheet` selects the tab by name and creates it when missing. The app owns columns `Job ID` through `Description`, including `Status` just after `Updated At`. A non-empty header must match that app-owned prefix exactly; an unfamiliar layout stops sync before any writes. The legacy layout without `Status` is no longer supported. Duplicate Job IDs or reviewer header names also stop sync before writes to avoid overwriting reviews.

Every column to the right of `Description` belongs to the reviewer. Names and order can change, and blank headers get a stable name such as `Column X`. At the start of every sync, the app reads the entire tab and commits all reviewer values, including cleared cells, to SQLite's `reviews` table. `meta` stores their header order. `AI Reviewed At` is also copied into `jobs.ai_reviewed_at` by header name; removing that header leaves the stored timestamp alone. Rows with IDs absent from SQLite have their reviews backed up, but are removed from the sheet with a warning.

The app then rebuilds the tab from SQLite in `first_seen`, `job_id` order, pairing each job with its saved reviewer values. `URL` shows the best link at that moment: the employer's page if known, otherwise a listing not known to be gone, preferring the job's first link. `Sources` keeps every listing. Excluded jobs stay hidden; confirmed closed jobs remain visible with `Status = Closed`. The grid shrinks to the written rows and columns. Writes use chunks of at most 200 jobs. A full rebuild can exceed the 60 writes/minute quota, so Sheets 429s and server errors are retried with exponential backoff up to 128 seconds. App and AI values are written raw so text cannot become a formula and AI timestamps retain their timezone offsets. AI scores remain numeric. Other reviewer values use Google Sheets' user-entered parsing for dates and checkboxes. Backups contain formatted strings, not formulas or cell formatting. Avoid reviewer edits while a sync is running because the rebuild uses the snapshot taken at its start. If a rebuild fails partway through, the next sync restores the committed snapshot before accepting further reviewer changes; wait for a successful rebuild before editing again.

The review step reads all underlying rows, including filtered-out rows, and skips `Status = Closed` and `Application Status = Skip`. It resolves columns by header and rows by Job ID. It writes only `AI Reviewed At`, `AI Score`, `AI Notes`, `AI Decision` and `AI Category`, one job per request with a readback check. It never changes filters, sort, headers, dropdowns or grid size, and never edits the `Applied` or `Closed` formula views. The scrape's existing sync and control setup still run before review.

After every sync, `shigoto.sheet_controls.configure_tracker` reapplies native controls; no Apps Script is needed. `Application Status` and `Application Stage` get dropdowns. `Applied At` and `Follow-up Date` get date formats and a date picker. If the tab has no basic filter, one is created that hides `Status = Closed`, `AI Decision = Reject` and `Application Status = Skip` (blanks stay visible) and sorts by `AI Score`, highest first. An existing filter keeps its criteria and sort, even when both are empty; only its range grows to cover the rebuilt grid. Cell values are never written.

`Application Status = Skip` is the manual close for a dead posting the app can't detect: `Status` belongs to the app, and a sighting would undo a closure anyway. When `Application Status` exists, sync writes `Not Applied` for jobs with a blank or missing status, including new jobs. Existing statuses and all other reviewer values are preserved.

The `Closed` tab is read-only and built from two formulas. Widen both if reviewer columns go past X:

- A1: `=ARRAYFORMULA('Jobs to Review'!A1:X1)`
- A2: `=IFNA(FILTER('Jobs to Review'!A2:X,'Jobs to Review'!M2:M="Closed"),"")`

## Config

`config.yaml` holds search terms, cities (with suburb aliases), JobSpy settings, employer boards and keyword filters. Env vars:

`max_posting_age_days: 180` hides postings older than roughly six months using the source-reported `Posted` date, including jobs already stored. The boundary date is included and undated jobs stay eligible. Use `365` for one year or `null` to disable the limit; omitted settings also disable it. The cutoff advances on each run or sync, before AI review. Hidden jobs retain their IDs, source history and reviews in SQLite and return to the sheet if the limit is relaxed. This does not mark them closed. Run `shigoto reprocess` to apply a changed limit to the sheet immediately without AI reviews.

| Var | Default (Docker) |
| --- | --- |
| `GOOGLE_APPLICATION_CREDENTIALS` | `/secrets/google.json` (service account with edit access to the sheet) |
| `SHIGOTO_SPREADSHEET_ID` | required |
| `SHIGOTO_DB` | `/data/shigoto.db` |
| `SHIGOTO_CONFIG` | `/app/config.yaml` (mount your own to override) |
| `CODEX_HOME` | `/data/codex` in Docker; `data/codex` locally. Codex login for `provider: codex` |
| `CLAUDE_CODE_OAUTH_TOKEN` | required for `provider: claude`. One-year subscription token from `claude setup-token` |
| `SHIGOTO_PROXY` | unset. Proxy with one fixed residential exit IP (`http://user:pass@host:port`) for JobSpy sites with `use_proxy: true` (LinkedIn), LinkedIn detail/closure fetches, and every ZipRecruiter request and Byparr solve. LinkedIn is paced the same with or without it. ZipRecruiter needs it and `SHIGOTO_BYPARR_URL` |
| `SHIGOTO_BYPARR_URL` | unset. Byparr endpoint (`http://byparr:8191`) that solves ZipRecruiter's Cloudflare challenge; needs `SHIGOTO_PROXY` |

## AI reviews

`review.provider` picks the CLI: `codex` (shipped, `gpt-6.1-sol` at low effort) or `claude`. `model` and `reasoning_effort` belong to that provider.

`review.enabled: true` in the shipped config runs reviews after each successful scrape and Sheet sync. `run --no-sheet` and `reprocess` do not review. Manual `review` reads the existing master tab without rebuilding it. Missing required headers stop review rather than changing the sheet. Scheduled and manual commands share a nonblocking lock next to SQLite.

Selection is deterministic: open jobs with a missing, invalid or stale AI timestamp, or no published result for the current policy version, newest `Updated At` first, at most `review.max_per_run` jobs, default 120. `Updated At` moves when the job's own content changes. A possible duplicate appearing, changing or closing does not requeue the others, so a new posting costs one review instead of re-judging its whole group. Manual `review --limit N` accepts any positive integer and overrides that batch size. Timestamps are compared with their offsets. Changing the prompt, model or reasoning setting queues a new review of every open job. To switch provider without re-reviewing everything, copy current `ai_results` rows under the new policy hash, as was done when switching from Codex to Claude.

Each fresh model invocation receives the candidate profile and scoring instructions in [review_prompt.md](src/shigoto/review_prompt.md), plus the full job data. The reviewer reads full evidence from SQLite for matching sheet revisions, including text truncated in the sheet. It compares possible duplicates only when they share an employer posting or identical evidence. The sheet controls skips and closed rows. Confirmed duplicates share the most complete posting's judgment, including across capped runs. Separate shifts and plants can receive different judgments. If the model's canonical conflicts with an already saved group member's, the saved result stays and the job is published on its own.

A job whose title, company, location, salary, type, description and city all match another job in its duplicate group reuses that job's current judgment without a model call, so a repost under a new listing ID costs nothing. Only a job judged as its own canonical is reused, since a confirmed duplicate's score can depend on its canonical's pay wording. The copy is published on its own, not as a confirmed duplicate, and reports count it as `ai_skipped`. Any difference, including salary or location text, sends it to the model.

For eligible jobs the score starts at 33 plus half of fit. A concrete new responsibility with a credible path from existing skills adds 5. Permanent work adds 3, a guaranteed year or longer adds 1 and a short or seasonal contract subtracts 6. Unknown term is neutral. The final score can exceed fit by at most 8. Preferences alone cannot turn a viable match into a Reject. Substantial qualification gaps, material uncertainty and short contracts cap the score at 74. Hard blockers cap it at 29. Recommend starts at 75 and Maybe at 55.

CAD $60,000 is neutral. Add one point per $3,000 above it or subtract one per $2,000 below it, up to 8 in either direction. A range uses its minimum plus one third of the spread, counting at most $30,000 of spread. Missing pay and upper bounds without a minimum get the same adjustment as $55,000. The minimum acceptable salary is tested separately against the highest credible rate. Unresolved conflicting offers require verification unless every offer fails the floor and its exceptions.

The Pay Floor is CAD $55,000 in annual base pay. Python uses regular paid hours and 52 weeks, or 52 weekly, 26 biweekly, 24 semimonthly or 12 monthly payments. A confirmed maximum below the floor caps at 54. An open start or explicitly negotiable figure within 5% below the floor caps at 74. A documented raise reaching the floor also caps at 74 pending confirmation. An hourly rate without stated hours uses 40 hours only for screening, with the same 5% margin. Ranges reaching the floor stay eligible. Notes flag uncertain hours and offers to verify. A two-digit CAD base rate missing its period is screened as possibly hourly, with the same margin and no pay bonus. Explicit estimates are ignored. If the reviewer finds no credible amount but an older listing shows pay below the floor, Shigoto caps it at Maybe for verification. The reviewer can still use employer pay in the description.

Indeed and SmartRecruiters label structured employer pay in the Salary cell. Indeed estimates carry a separate label. One-sided figures retain “from” or “up to”. The model reads the description before any pay decision, including for conflicting figures. Explicit casual or part-time work with no full-time option skips the model. These skips publish as Reject with score 0 and notes starting with `Skipped AI review`.

Python timestamps and saves results in SQLite before publication. Before publication the app checks current job IDs, revisions and skips again. Ten or more results use one batch write, followed by verification by job ID. Failed writes resume from cached judgments without another model call. A rejected payload gets one retry with `Notes withheld: write blocked.`; transport and quota retries retain the original notes. Logs include each Job ID, exact errors, original notes and retry outcome. Reads are paced below the service-account quota.

Up to five Codex calls run at once. Possible duplicates wait for each other so they can reuse a saved judgment. Claude runs one call at a time. SQLite and Sheets writes stay sequential and Sheets publication starts after the batch is scored. A login, usage-limit, process or timeout failure stops new calls for the run. Calls in flight finish and successful results can still publish. Between scrapes, `serve` reviews another batch on the next tick, default 10 minutes, when the previous batch published reviews, left jobs pending and had no errors. An empty queue, a batch with no progress, or any review errors restores the hourly retry delay, so usage limits are retried hourly while a healthy backlog drains sooner. Review failure does not undo a completed scrape or sync. Normal reports contain reviewed and pending counts, decisions and failures; dry runs also include proposed values.

Both providers run their official CLI in a temporary home and working directory with no saved session, no user config, MCP servers, plugins, web search or tools, so they can only answer. Posting text is treated as untrusted data. Neither has Sheets access; Shigoto writes results with its own service account. The subprocess inherits only `PATH`, CA settings and its own login: no API keys, proxies (model traffic never goes through `SHIGOTO_PROXY`), Google credentials or T3 configuration.

### Codex login

`codex exec` (Docker pins `CODEX_VERSION`) runs on a saved ChatGPT login in `CODEX_HOME`, `/data/codex` in Docker and `data/codex` locally. It forces ChatGPT login and never falls back to API billing. Log in once per install, as the user that runs Shigoto, with the `/data` volume mounted:

```bash
docker compose exec shigoto sh -c 'mkdir -p "$CODEX_HOME" && codex login --device-auth'   # open the link, enter the code
docker compose exec shigoto codex login status
mkdir -p data/codex && CODEX_HOME="$PWD/data/codex" codex login --device-auth   # local development
```

Codex refuses to start when `CODEX_HOME` doesn't exist, and a mounted `/data` hides the image's copy, hence the `mkdir`.

Don't mount your normal `~/.codex`: each install keeps its own login. A lost or revoked login fails reviews until the next device login; pending jobs wait in the queue.

### Claude token

`claude -p` (Docker pins `CLAUDE_CODE_VERSION`) gets the review prompt as its system prompt and runs on a long-lived subscription token, the way Anthropic documents for scripts. It never falls back to API billing (`--bare` is not used, since bare mode ignores the token). Keep the batch size modest: steady personal usage is fine, sudden bursts trip Anthropic's abuse detection. See [authentication](https://code.claude.com/docs/en/authentication#generate-a-long-lived-token).

```bash
claude setup-token   # on a machine with a browser; prints the token once
```

Put it in the service's environment as `CLAUDE_CODE_OAUTH_TOKEN`, set `review.provider: claude` and a Claude `model` (`claude-sonnet-5-5`), and recreate the container. The token lasts a year; an expired one fails reviews with a 401.

## Running

```bash
uv sync
uv run shigoto run --no-sheet --only indeed,jobbank   # one run, selected sources, no sheet
uv run shigoto run                                    # one full run
uv run shigoto reprocess --no-sheet                    # replay accepted and rejected raw jobs, re-apply filters locally
uv run shigoto reprocess                               # replay and rebuild the sheet, without scraping
uv run shigoto review --dry-run --limit 3               # inspect proposed reviews without saving or writing
uv run shigoto review --job JOB_ID --limit 1            # publish one eligible job's review
uv run shigoto review                                  # review the next batch without scraping or rebuilding
uv run shigoto serve                                  # loop: next run is due 6h after the last one in the DB; ticks in between
uv run mypy src tests && uv run pytest
```

`reprocess` uses the current normalization and merge rules. It preserves job/source `first_seen` and `last_seen` and does not reopen closed jobs or run liveness checks. Older source rows without raw JSON remain unchanged, though all stored jobs still have their exclusions re-evaluated. Raw records accumulate for accepted and rejected postings as sources are fetched. Rejected rows that now pass become jobs using their original first/last-seen timestamps and leave the rejected table. Rows still rejected keep their sighting timestamps; replay does not extend the 60-day retention window.

`review --job` still respects eligibility; it does not force a fresh score for an already current job. Dry runs may consume subscription usage but do not save judgments or change Sheet cells.

CI type-checks, runs the tests, and publishes `ghcr.io/louismollick/shigoto:main` (amd64 + arm64). The VPS runs it from `louismollick-server`'s compose file, and Watchtower picks up new images.

Useful queries:

```bash
sqlite3 /data/shigoto.db "select id, started_at, finished_at, stats from runs order by id desc limit 5"
sqlite3 /data/shigoto.db "select primary_source, city, count(*) from jobs group by 1, 2"
```

Unique jobs and latest published AI decisions per source, counting a merged job once per source:

```sql
WITH latest AS (
  SELECT job_id, json_extract(fields, '$.decision') AS decision,
         row_number() OVER (PARTITION BY job_id ORDER BY written_at DESC, rowid DESC) AS n
  FROM ai_results WHERE error IS NULL AND written_at IS NOT NULL
)
SELECT s.source, count(DISTINCT s.job_id) AS jobs,
       count(DISTINCT CASE WHEN a.decision = 'Recommend' THEN s.job_id END) AS recommend,
       count(DISTINCT CASE WHEN a.decision = 'Maybe' THEN s.job_id END) AS maybe,
       count(DISTINCT CASE WHEN a.decision = 'Reject' THEN s.job_id END) AS reject
FROM job_sources s LEFT JOIN latest a ON a.job_id = s.job_id AND a.n = 1
GROUP BY s.source;
```
