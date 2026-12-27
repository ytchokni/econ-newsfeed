# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Econ Newsfeed monitors economics researchers' personal websites, detects new/changed publications via LLM extraction (Google AI Studio/Gemini), and displays them in a chronological newsfeed. Full-stack monorepo: Python backend (FastAPI) + Next.js frontend + MySQL.

## Commands

```bash
# Setup
poetry install && cd app && npm install

# Development
poetry run uvicorn backend.api:app --reload --port 8001  # API on :8001
cd app && API_INTERNAL_URL=http://localhost:8001 npm run dev  # Frontend on :3000

# Database
poetry run python -c "from backend.database import create_database, create_tables; create_database(); create_tables()"  # seed (idempotent)
./scripts/sync_prod_db.sh  # DESTRUCTIVE: replace local DB with latest prod backup

# Scraping pipeline
poetry run python -c "from backend.pipeline.scheduler import run_scrape_job; run_scrape_job()"  # Fetch-only: download HTML + draft URL validation
poetry run python -m backend.main extract          # LLM extraction for URLs with pending changes
poetry run python -m backend.main extract --limit 5  # Extract a limited batch

# Enrichment & classification
poetry run python -m backend.main enrich            # Enrich papers via OpenAlex
poetry run python -m backend.main classify-jel      # One budgeted JEL batch (bio + papers + OpenAlex topics)
poetry run python -m backend.main classify-jel --until-done  # Repeat batches until nothing is due, a limit is hit, or extraction needs the key
poetry run python -m backend.main backfill-bios     # Regenerate missing bios from stored HOME pages (paced, budgeted)
poetry run python -m backend.main discover-domains  # Scan HTML for untrusted domains with paper-like links
poetry run python -m backend.main top5-coverage [--dry-run] [--force]  # Top-5 journal coverage vs Crossref; stores the /about result
poetry run python scripts/validate_top5_coverage.py  # Full read-only top-5 audit with miss diagnosis (prod over SSH; --source local)

# Researcher removal requests (GDPR objection)
poetry run python -m backend.main opt-out --researcher-id 123          # dry run: shows what would be removed
poetry run python -m backend.main opt-out --researcher-id 123 --apply  # delete + tombstone
poetry run python -m backend.main opt-out --list                       # recorded opt-outs (hashes only)

# Testing & validation
poetry run python scripts/check_env.py && poetry run pytest && cd app && npx tsc --noEmit && npm run lint && npx jest  # Full suite
poetry run pytest tests_data_quality -v             # Data-quality invariants against real DB
DATA_QUALITY_LIVE=1 poetry run pytest tests_data_quality -v  # + pipeline-liveness checks (server only)
poetry run pytest                                   # All Python tests
poetry run pytest tests/test_api_publications.py    # Single test file
poetry run pytest -k test_name                      # Single test by name
cd app && npx jest                                  # All frontend tests
cd app && npx jest --testPathPattern=ComponentName  # Single frontend test

# One-time scripts
poetry run python scripts/backfill_paper_links.py   # Populate paper_links from stored HTML + enrich
poetry run python scripts/cleanup_data_quality.py   # Fix rows flagged by data-quality checks (dry-run; add --apply to write)
poetry run python scripts/recompute_has_top5.py     # Recompute researchers.has_top5_pub (dry-run; add --apply to write)
poetry run python scripts/reverify_openalex_ids.py --max-requests 300 --apply  # #266: re-check pre-15-Oct OpenAlex IDs (~900 budgeted requests: pause ENRICHMENT_WORKER_ENABLED or raise OPENALEX_DAILY_BUDGET for ~3 days; DB-cached, resumable; --status, --undo, --reclassify-cleared (re-run current rules on earlier clears from the cache, no requests), --reresolve-missing (dead IDs: re-resolve by DOI, then title search; replace only on a verified match), --purge-cache)
poetry run python scripts/merge_renamed_papers.py   # #265: merge renames sharing an SSRN/NBER/arXiv/DOI link (dry-run; --apply)
poetry run python scripts/repair_researcher_identity.py  # Merge split researchers, route page papers to owners, shared pages (dry-run; --apply --backup F; --undo F)
poetry run python scripts/cleanup_spurious_feed_events.py  # Delete stale new_paper / bogus "published" events (dry-run; --apply backs up first; --undo RUN)
poetry run python scripts/recheck_too_large_urls.py   # Queue response_too_large URLs for a recheck on the next scrape (dry-run; --apply)
poetry run python scripts/backfill_lost_status_events.py  # Status changes the #283 long-page backfill swallowed (dry-run; --apply --backup F; --undo F)
poetry run python scripts/repair_spot_check_20261226.py  # Rows behind the 20-26 Dec spot-check findings (dry-run; --steps X --apply --backup NEW_FILE; --undo F [--apply])
poetry run python scripts/repair_spot_check_20261227.py  # What that repair left: twins of cut or labelled titles, HAL talks, non-journal events (same flags)
poetry run python scripts/harmonize_institutions.py  # #354: point researchers at canonical institutions (dry-run; --apply --backup NEW_FILE; --undo F [--apply])

# Docker
docker compose up         # Full stack (db + api + frontend)
docker compose --profile scraper up scraper  # Fetch pass in its own process (set SCRAPE_IN_API=false for the api)
poetry run python -m backend.pipeline.scrape_worker  # Same, outside Docker

# Production (Hetzner)
./scripts/deploy.sh       # Pull latest; rebuild API + miner (skipped when only app/ changed; FORCE_BACKEND=1 forces); migrate in a one-off container (abort, old containers serving, if it fails); verify revision and DB readiness; rebuild the frontend if app/ changed; prune build cache to BUILD_CACHE_KEEP (2g)
# If deploy.sh reports "Only app/ changed", it did not recreate the api or miner: after editing .env, run FORCE_BACKEND=1 ./scripts/deploy.sh
./scripts/backup.sh       # Manual DB backup (also runs daily via cron at 3am UTC)
```

### Pipeline Details

**Scrape job** (`run_scrape_job()`) is **fetch-only**:
1. **Fetch phase** (all URLs): Download HTML for all researcher URLs, skip unchanged (content hash).
2. **Draft URL validation**: HEAD-request validation of `draft_url` fields

Extraction is owned by the extraction worker (below) — the scrape job only refreshes stored HTML and the `content_hash ≠ extracted_hash` queue.

**Scraper service, resume and parallel fetch:** in production the fetch pass runs in the `scraper` Compose service (`python -m backend.pipeline.scrape_worker`, profile `scraper`, 512 MB / 1 CPU, own DB pool `SCRAPER_DB_POOL_SIZE`=8), not in the API, which sets `SCRAPE_IN_API=false`; API deploys therefore never cut a pass off. The worker reads its schedule from `scrape_log` (due `SCRAPE_INTERVAL_HOURS` after the last pass started, or at once when one can be resumed). Every processed URL gets `researcher_urls.scrape_checked_at`; an unfinished pass (`interrupted`, `failed` or a killed `running` row with `is_fetch_run`) younger than 18 h is resumed (`resumed_count`), skipping URLs checked since it started, and keeps its counters. SIGTERM (`docker stop`, a scraper redeploy; `stop_grace_period` 120 s) stops handing out URLs, lets in-flight fetches finish (up to 90 s), saves progress and marks the row `interrupted`; the post-pass merge then waits for the resumed pass. The API's `SCRAPE_ON_STARTUP` also resumes or starts only a due pass, and `shutdown_scheduler` interrupts an in-process pass the same way. `SCRAPE_CONCURRENCY` (6) workers fetch in parallel from per-host lanes (`backend/pipeline/fetch_lanes.py`): one request per host at a time, lowest `researcher_urls.id` first, with the unchanged per-host spacing (2 s, 0.5 s for `FAST_DOMAINS`), robots.txt, User-Agent, 10 MB streaming cap, compaction and login-redirect handling. Measured on prod logs (37.5k URLs, ~1.6 s per real fetch), a full pass takes ~17 h serially and ~3 h with 6 workers; the sites.google.com lane (15.6k URLs at 0.5 s) is the ~2.2–2.5 h floor, so more than 8 workers gains nothing. The scrape advisory lock still guards every pass, so the API (`/api/scrape`, `SCRAPE_IN_API=true`) and the service never fetch at once.

**Large pages:** downloads are streamed and capped at `FETCH_MAX_BYTES` (10 MB). Pages over 1 MB are compacted (`compact_html`: inline CSS, SVG, comments, data: URIs and >1 KB attributes, then scripts) and stored if they fit 1 MB; smaller pages are stored byte-for-byte. Only pages still too large are deactivated as `response_too_large`. A redirect to a sign-in page (`accounts.google.com`: retired classic `sites.google.com/site/...` and private Google Sites) is not followed and deactivates the URL as `login_required`, so Google's 1.25 MB login screen is never stored as a researcher's page. Both reasons are rechecked by the scrape job after `TOO_LARGE_RECHECK_DAYS` (30) and reactivated when a fetch succeeds. URLs deactivated after 3 failed passes (`consecutive_failures`: timeouts, blocks, outages) are rechecked `FAILURE_RECHECK_DAYS` (7) later, the wait doubling with each failed recheck up to 90 days, at most `FAILURE_RECHECKS_PER_PASS` (500) per pass, most recently deactivated first. The full page text is stored and hashed. Extraction splits text over `CONTENT_MAX_CHARS` into chunks between HTML blocks (`backend/pipeline/chunking.py`), carries the publication-section heading into each chunk's prompt, and merges results by title hash; the diff path sends only changed hunks. An unchanged long page re-queued by a hash change is extracted as seed (`_backfill_long_page`), so tails cut off by the old 20k truncation are saved without new_paper events; papers the database already had still get status_change events under the usual rules.

**Enrichment worker:** When `ENRICHMENT_WORKER_ENABLED=true`, a background thread in the API process continuously enriches unenriched papers via OpenAlex. Polls every 5 minutes, processes batches of 50, respects the daily budget. Backs off to 10-minute sleep after 5 consecutive failures. In local dev (worker disabled), run `python -m backend.main enrich` manually after scraping.

**Extraction worker:** When `EXTRACTION_WORKER_ENABLED=true`, a background thread in the API process continuously extracts publications from changed pages (`content_hash ≠ extracted_hash`) using synchronous free-tier Gemma calls. Calls are latency-bound (45–190s each, ~35 output tokens/s); `EXTRACTION_DELAY_SECONDS` (default 2) paces the fast tail under the 30 RPM free-tier cap. Polls every 5 minutes when idle, backs off 10 minutes after 10 consecutive failures (quota exhaustion), and after 3 failed attempts on the same page version skips it for an hour, doubling per further failure up to a week (poison-pill guard; the count, hash and retry time live in `html_content.extraction_*`, so restarts do not reset it). An LLM answer cut off at `max_tokens` (32000 for full and diff calls) or by the 300 s call timeout (at ~35 tokens/s a call writes ~10k tokens, so 60-80 dense entries per 20k-character chunk do not fit) is not retried as is: the text is split in two (twice at most), and a cut-off diff falls back to chunked full extraction. Once one chunk of a page had to be split, its remaining chunks are sent as halves, and a page version that already failed (`html_content.extraction_failures`) is chunked at half size (twice the chunk limit) from the start. A timeout on text of at most 8,000 characters is a degenerate loop, not a long answer (Gemma writing a letter such as the ö of Rößler as `\u00F6` and repeating the escape until the timeout): that text is retried once with Latin letters folded to ASCII (not when most of its non-ASCII letters are Cyrillic, CJK or another non-Latin script, which folding leaves as they are: those go straight to halves), and the page's spelling is restored in the answer (exact substrings first, then word by word, keeping the answer's case); if a title or author word could come from two of the page's spellings (Müller and Muller), the ASCII answer is dropped and the original text is read in halves (the part fails if it is too short to split), so the ASCII form is never stored. All calls for one page share a wall-clock budget (`EXTRACTION_PAGE_BUDGET_SECONDS`, 1800, raised to 240 s per planned chunk call up to twice that; no call starts with under 60 s left, each is capped at what remains); a page that runs out, or fails after a call timeout, goes into its persisted cooldown after that one attempt. Account errors from the provider (HTTP 401/402/403, e.g. depleted AI Studio billing) pause the whole worker for 10 minutes per attempt instead of counting against individual pages. A prompt larger than the key's per-minute input-token quota (the 429 names the limit, 16k on gemma-4-31b) is refused every time, so its 429 counts against the page, not as a quota pause: a diff prompt over `LLM_INPUT_TOKENS_PER_MINUTE` (old + new text of a rewritten Cyrillic or CJK page) is not sent and the new page is extracted in chunks, and a refused extraction part is split in halves like a cut-off answer. In local dev (worker disabled), run `python -m backend.main extract` manually after fetching.

**Extraction queue order and throughput:** `get_urls_needing_extraction()` orders the queue in Python (`backend/database/extraction_queue.py`): changed pages that have waited 12h first (diffs compare with the previous *fetched* version, so a second change before extraction would hide the first), then never-extracted pages, then fresh changes. Within each tier, researchers with a top-5 paper or a feed event in the last year and publication/research pages get a head start of a few hours' waiting. Long-page re-reads (a previously extracted page over `CONTENT_MAX_CHARS` whose last extraction predates chunking, so it is read whole; #283 re-queued ~760 at once) get no head start and count as having waited a week less (`LONG_REREAD_DELAY_HOURS`), so ordinary changed pages go first, and the worker runs at most `EXTRACTION_LONG_REREAD_SLOTS` (1) of them at once; each loop re-polls the queue every 15 minutes even mid-batch. `html_content.content_changed_at` records when the text last changed (`timestamp` moves on every fetch). `EXTRACTION_CONCURRENCY` (default 2; raise once 429s and pool use look fine) loops run in parallel, never two pages of one researcher at once; they hold `throttle.extraction_gate` while saving, so papers/events are written one page at a time and only model calls overlap. Every LLM call in the process goes through `backend/llm/throttle.py`, which keeps input tokens and requests per minute under `LLM_INPUT_TOKENS_PER_MINUTE` (14000; the gemma-4-31b Tier 1 key allows 16k) and `LLM_REQUESTS_PER_MINUTE` (25); extraction runs in its own lane with 80% of that, and the JEL job and bio backfill share a background lane with 20%, so neither side crowds out the other. The limiter is per process: don't run the `extract` or `classify-jel` CLI while the worker runs, or the two processes together can exceed the key's cap. Page changes that are only spacing or counters (`backend/pipeline/change_filter.py`) are marked extracted without a call.

**Bio backfill:** `BIO_BACKFILL_ENABLED=true` (off by default) schedules an hourly job that regenerates missing researcher bios (`description IS NULL`) from stored HOME page text, e.g. after the #258 cleanup NULLed ~3,500 bios. It shares the free-tier key with extraction, so it is small and yields: `BIO_BACKFILL_BATCH_CALLS` (10) calls per run, `BIO_BACKFILL_DAILY_LIMIT` (150) per UTC day, `BIO_BACKFILL_DELAY_SECONDS` (30) between calls, a run stops at the first quota refusal, and, like the JEL job, it yields to extraction: no run within `BIO_BACKFILL_YIELD_AFTER_QUOTA_MINUTES` (15) of an extraction quota refusal (`llm_quota_signals`) and none while more than `BIO_BACKFILL_MAX_BACKLOG` (50) pages wait for extraction. `researcher_bio_backfill` records the page hash per attempt, so a page with no bio is not retried until it changes. Run by hand with `python -m backend.main backfill-bios [--max-calls N]`. Bio answers are structured JSON and must pass `backend.pipeline.description.clean_description()`; a rejected answer never replaces a stored bio.

**Extraction circuit breaker (CLI):** The `extract` CLI stops after 10 consecutive failed extractions (e.g. LLM quota exhausted). Fetched HTML is preserved — extraction resumes on the next run for URLs where `content_hash ≠ extracted_hash`. The continuous worker uses backoff + per-URL retry limits instead of stopping.

**JEL classification:** When `JEL_CLASSIFICATION_ENABLED=true`, a scheduler job
(every `JEL_CLASSIFICATION_INTERVAL_MINUTES`, default 60) classifies tracked
researchers into top-level JEL codes from their bio, up to 20 paper titles (3
abstracts) and OpenAlex topics (stored paper topics plus the author's topics).
Bios containing leaked `<thought>`/reasoning text are ignored. Only researchers
that are new, have changed evidence (`researcher_jel_state.input_hash`), or a
due retry are sent to the LLM; others are skipped without a call. It has its own
budget so extraction keeps priority on the shared free-tier key:
`JEL_CLASSIFICATION_BATCH_CALLS` (40) per run, `JEL_CLASSIFICATION_DAILY_LIMIT`
(600) per UTC day counted from `llm_usage`, `JEL_CLASSIFICATION_DELAY_SECONDS`
(20) between calls, and a run stops at the first quota refusal. It also yields
to extraction: extraction records every provider refusal in `llm_quota_signals`,
and JEL skips a run (or stops before its next call) within
`JEL_YIELD_AFTER_QUOTA_MINUTES` (15) of one. It also skips runs while more than
`JEL_MAX_EXTRACTION_BACKLOG` (1000) pages wait for extraction. The DB signal
works across processes, so the CLI yields too. When the LLM finds nothing, codes
mapped from OpenAlex topics are used. The `classify-jel` CLI runs the same
batches under the same advisory lock, daily budget and yield checks
(`--no-yield` skips the checks). Catch-up after a large backlog, run overnight
once the extraction backlog has cleared:
`nohup docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T api python -m backend.main classify-jel --until-done --daily-limit 2000 --delay 30 > /root/jel-backfill.log 2>&1 &`

**Paper merge:** `merge_duplicate_papers()` dedupes papers post-run. A page renaming a paper to a title another paper already has (`PaperSaver.apply_title_rename`) merges the two via `merge_paper_group(as_title=...)` when their authors match (or they share an identifier), otherwise keeps both and logs `Skipped title rename` at WARNING; neither emits a feed event, and the page is still marked extracted.

**Zombie scrape_log cleanup:** On scheduler start and hourly thereafter, `scrape_log` entries stuck in `'running'` are marked `'failed'` based on the scrape advisory lock: if no connection holds the lock, all running rows older than 5 minutes are zombies; if the lock is held, all but the newest running row are. Deploys that restart the container mid-scrape are swept on the next boot. The sweep runs in the API and also covers the scraper service's passes (the lock is per database, not per process); a swept fetch pass is still resumed.

**Researcher identity:** `backend/database/identity.py` decides when two names are one person (`same_person`: initials, nicknames, accents, hyphen/space, repeated surnames; `strong=True` adds typos, compound surnames and reversed order and is used only by the backed-up repair script, byline routing to a page's owner and the shared-page check; merges during the pipeline use default strength). An OpenAlex author ID stays on one record: `assign_openalex_author_id` merges a compatible holder or refuses. `merge_researcher_into` moves authorship, URLs, follows, JEL codes and the rest; feed events belong to papers and are never touched. When papers are saved from a page, a byline name that matches the page owner resolves to the owner. A page tracked for unrelated researchers is deactivated at extraction (`shared_page`). A page that never names its owner keeps being crawled but gets `researcher_urls.ownership_flag = 'owner_not_named'` (admin Health tab) and its owner is not attached at author_order 0; Google Sites/github.io/`/~x`/`/people/x` pages, home pages, short pages and profile registries are not judged. Names with a corrupted letter ("Mich&le", "Jos�", "Battal Do&an", UTF-8 read as Latin-1, "Bourlè" for Bourlès) are matched by `backend/database/garbled_names.py` (`garbled_match`): byline names are repaired (HTML entities, mojibake) in `get_researcher_id`, a garbled byline of the page owner routes to the owner, and the `merge_garbled_name_twins` repair step merges stored twins only with a shared paper, URL/personal site or OpenAlex ID (the rest goes to its review list). `researchers.hidden` marks records that are kept for their authorship but are not a person (placeholder "Null" names, surname-only bylines, "29 Others"; set by the `repair_null_surnames` step): author lists, the directory, detail pages (404), search, researcher options, filter options, the sitemap, follows, the digest, byline matching and the miner skip them; their papers and feed events stay. `scripts/repair_researcher_identity.py` runs one step at a time with its own `--backup`; in production mount `/backups` into a one-off container (`docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm -v /backups:/backups api python scripts/repair_researcher_identity.py --steps <step> --apply --backup /backups/identity-<step>.jsonl`), and `--undo FILE [--steps/--units] --apply` restores.

The public site, API, Atom feed, sitemap and digest show each paper only as it is now: one feed item per paper (its latest visible event, `latest_visible_event_sql`), with no discovery dates and no earlier statuses. The one public date is a feed item's `event_date`, the UTC day of that event's `created_at` (the column the feed is ordered by: when the change showed on the page, up to weeks before `recorded_at` for pages re-read later), printed as day headings (`app/src/lib/feed-days.ts`). It is on `/api/publications` items only: paper and researcher pages and their API answers, the Atom feed, sitemap and digest carry no event dates, and there is no date filter. The rest of the history stays in the database and the admin views (`tests/test_no_public_paper_history.py`).

**Saving what the page shows:** at save time (`persist_extraction`, `PaperSaver`), against the page's stored HTML: words the markup cut in two ("Large E lections") are rejoined as a browser shows them (`split_words.py`; the stored page text keeps the split, since changing it would change every content hash); a co-author with the page owner's surname and a first name the page does not have is the owner, misread by the LLM (`invented_owner_positions`); a decision that starts the *next* entry ("Accepted at ...") is not the status of the one above it (`drop_neighbour_decisions`); items under talk, discussion and opinion-column headings are dropped (`MEDIA_HEADING_RE`); and `new_paper` is not announced for a title an older version of the page already listed (`_titles_on_earlier_versions`). Talks on a HAL CV (`demote_hal_talks`: listed only under "Communication dans un
congrès") are working papers without a venue, and an accent the page does not have
("Krûger" for its "Kruger") is dropped (`page_spelling`). Titles lose a citation's final period and labels such as "(Job Market Paper)"; stored titles are corrected when their page is next read.
A name of four or more words that the page only shows as separate people is split
only when one part is the page owner or all parts are already authors of the paper
(`split_run_together`; "Perez Garcia, Juan Carlos" is one person), and a byline read surname first is turned when at least three
names say so (`unreverse_byline`).

**Years beside a journal:** `papers.year` of an R&R, accepted or published paper is
never taken from a preprint's OpenAlex record (`is_preprint_doi`), and a paper that
moves to accepted/published without a year on the page loses the working paper's year
(`append_paper_snapshot` still returns the old one for the event checks).
`merge_duplicate_papers()` also merges one journal article stored under two titles
(`_same_article`: same journal, years at most one apart, one author list inside the
other, no page listing both). Search and byline matching share the nickname table in
`identity.py` ("Vasiliki Fouka" finds Vicky Fouka).

Feed event integrity is protected by `_title_in_previous_snapshot()` and the `_url_has_baseline()` check in `backend.pipeline.extraction.extract_one_url()`. The plausibility rules in `backend/publication_rules.py` also apply: `new_paper` only for papers new to the database (not seeds, not known for over a week, not dated more than 2 years before the event), and `accepted`/`published` only with a journal venue (a `published` item at most a year old). On the first full read of a page earlier extractions saw cut at 20k characters (the `_backfill_long_page` backfill and the changed-long-page read), a `status_change` also needs an earlier `paper_snapshots` row with the old status (`PaperSnapshotResult.old_status_observed`), so a legacy row stored as a working paper whose page said "forthcoming" all along just takes the new status (on the changed-long-page read only for entries in the never-extracted tail, listed more than once, or that the edit did not change, `_unchanged_entry_check`: an entry runs from its title to its last author surname, year or status word before the next extracted title, plus a status prefix on pages whose layout puts statuses before titles (at least 3 gap votes, 2:1); words compare with punctuation as spaces; the diff covers only what lies between the pages' common start and end, and above 20k words there each entry is compared in place with its old position); other paths keep the stored status as the baseline (diffs snapshot only changed entries, and many seeds have no snapshot). `scripts/cleanup_spurious_feed_events.py` applies the same rules to stored events (`--reason TEXT` limits a run to one rule; the unobserved-status rule is opt-in with `--unobserved-since DATE`, reviewed and applied with `--event-ids`).

Deployment waits for `/api/ready`, which checks the database, versioned snapshot
guard, and required schema. `/api/health` is process liveness only. Losing the
scheduler advisory-lock connection terminates that worker so its jobs cannot
continue alongside a new owner. OpenAlex paid-request reservations are stored
per UTC day in `enrichment_daily_budget` and survive restarts.

**Monitoring and alerts:** `.github/workflows/monitor.yml` runs once a day
(07:17 UTC) and sends at most one email per run. It probes
the public API, frontend and TLS certificate from the runner, then streams
`scripts/monitor.py` to the server over SSH (the deploy secrets) to check
containers (the `scraper` container once it exists), disk, backups, scrape
recency (a pass started within 36 h, and a full pass *finished* within 36 h:
`scrape_completed`), extraction throughput against the
backlog, feed freshness and volume (`feed_volume`: alerts when events a day
over the last 48 h fall below 25% of the usual level, the upper quartile of
the 28 days before capped at 2× the median of the days with at least 10
events, and always below 10 a day), enrichment, the snapshot-guard trigger
(`SNAPSHOT_GUARD_TRIGGER`, kept equal to `schema.py`'s), and LLM calls rejected
for billing or credentials, and that the homepage's default view, status
changes into RePEc Top-50 journals, has an item under 72 h old
(`homepage_default_view`: it reads the newest item's `event_id` from the
public frontend and that event's time from the database, since the API
publishes only the event's day; its query is pinned to
`defaultFeedUrl()` by `app/src/__tests__/feed-params.test.ts`). A failure opens one GitHub issue labelled `monitor-alert` and asks
Claude to fix it with an `@claude` comment (handled by `claude.yml`). The
repository owner is only mentioned, which is what sends the alert email, when
the checks still fail at the next daily run (the fix did not work or was not
merged), and again every third daily run while they keep failing
(`REMIND_AFTER_HOURS`); the issue closes itself on recovery. The `@claude` comment is posted
with the `MONITOR_GH_TOKEN` secret (a personal access token with Issues
read/write), because GitHub starts no workflow for comments made with the
workflow's own token; without that secret, or if it is rejected, the monitor
alerts the owner straight away. Every other call uses the workflow token so the
owner mention comes from a bot (a self-mention sends no email). The script is standard
library only because it runs on the server's system Python. Run it by hand with
`python3 scripts/monitor.py --external`, or `--host` on the server.

"Has Top-5" means a published or accepted paper in exactly AER, Econometrica,
JPE, QJE or REStud (sister journals, look-alikes and R&Rs do not count); the
"Top-20" preset matches department names as whole words. Both are regexes in
`backend/database/top_presets.py` that MySQL and Python apply identically.
Both feed and directory presets read `researchers.has_top5_pub`, refreshed for a
page's authors on save and in full after each scrape job's paper merge.

The feed's default view (no URL parameters) is the `repec_top50` preset:
`backend/database/repec_top50.py` holds a dated snapshot of RePEc's aggregate
journal ranking (ranks 1-54 minus three Fed "Proceedings" and the defunct
Journal of Business) and matches whole journal names with the Top-5 matcher's
normalization, so it always includes the Top-5. Its source and date are in the
module; refresh it by editing that list. `repec_rank(venue)` reads the same list:
`/api/researchers/{id}` sends it per paper as `journal_rank` (from the venue as
stored, so "EJ" or "RES" has no rank, as in the preset), and a researcher's
Publications tab is ordered by it (then newest first; `?sort=year` orders by year
only). The frontend has no journal list of its own. Papers there are never
ordered by discovery date, which is private. Clicking a journal on a feed card filters
to that one journal (`journal` parameter, `top_presets.journal_key`), which
replaces any journal-list preset.

**Data spot-check:** a Claude cloud scheduled task ("econ-newsfeed daily data
spot-check", `trig_01FcGbCwf7NE8GYnE8w8nvrq`, edited at
https://claude.ai/code/routines, 09:00 UTC) samples ~20 researchers, ~20 papers and
~30 feed events through the public API only, checks them against the researchers'
pages, OpenAlex, Crossref and RePEc, and logs confirmed errors (wrong person,
duplicate researcher/paper, junk name, ASCII-folded spelling, false new_paper,
wrong status, broken link, non-paper title, affiliation) in the owner's Google
Sheet "Econ Newsfeed — data spot-check log" (one row per `TYPE:ENTITY` key with a
Status column to mark `fixed`, plus one row per run). It writes nothing to GitHub
or the repository, and its only connector is Google Sheets. Its prompt lives only
in the scheduled task. Its cloud environment needs unrestricted network access
(researchers' pages are on arbitrary hosts). `tests_data_quality` is run by hand
(no workflow runs it).

**About page and top-5 coverage:** `/about` (server-rendered, revalidates every
15 min) reads `GET /api/stats` (`backend/database/site_stats.py`; cached 15 min
per worker, aggregates only, not a `DATA_PATHS` endpoint): researchers with an
active page, papers by status, feed events per UTC week (12 weeks), last crawl,
and the latest row of `top5_coverage_runs`. That row is written by the weekly
`top5_coverage` job (`backend/coverage/top5_job.py`, every Sunday 04:30 UTC,
plus a catch-up 15 min after boot when no result is newer than 8 days and no
attempt, failed ones included (`status='failed'` rows), was made in 24 h;
`TOP5_COVERAGE_ENABLED`, default true): Crossref research articles in
AER/Econometrica/JPE/QJE/REStud since `TOP5_COVERAGE_FROM_YEAR` (2020) are
matched with the classification of `backend/coverage/top5_validation.py` (the
library behind `scripts/validate_top5_coverage.py`), but the database is
streamed and only candidate papers/researchers are kept (~100 MB instead of
~1 GB; same numbers). About 30 Crossref and 60 anonymous OpenAlex requests a
run; page views never call Crossref. Keep the page's description of the method
in sync with the matcher.

**Long author lists:** `app/src/components/AuthorList.tsx` shows lists of up to 10
names in full and cuts longer ones to 5 plus "and N more" (a button that opens the
rest in place); the page's researcher, up to 3 followed authors and up to 3 search
matches stay visible. `/api/researchers/{id}` sends only the first 10 names and
that researcher for papers with over 50 authors, with `author_count` and
`coauthor_count`; opening such a list loads `/api/publications/{id}`. `coauthors` holds only
OpenAlex names missing from the byline (`names_beyond_byline` in `identity.py`:
accents, transliteration, hyphens, initials, word order, one misspelled given
name); they follow the byline in the same list, unlinked. The Atom
feed names 10 authors, JSON-LD and page tags 50.

**Paper look:** every list of papers and the paper page use
`app/src/components/PaperStanding.tsx` (title class, then one line with status,
journal and year). For accepted and R&R papers the year reads "2024 paper", since
it is the draft's, not the decision's.

**Search engines:** the canonical host is `https://www.econnewsfeed.org`
(`SITE_URL` in the frontend's environment overrides it). `next.config.mjs` 308-redirects pages on
`econ-newsfeed.vercel.app` and the apex to it (not `/api/*`, so auth callbacks
and unsubscribe POSTs keep working); preview deployments get `noindex` and a
`Disallow: /` robots.txt. Per-page titles, descriptions, canonicals and JSON-LD
come from `app/src/lib/seo.ts`. `/sitemap.xml` is an index over
`/sitemaps/{pages,researchers-N,papers-N}.xml`, built from `/api/sitemap` and
`/api/sitemap/{kind}?page=N` (10k ids per chunk). Researcher profiles are
indexed only if tracked (have a URL) and have papers; keep
`isIndexableResearcher` and `backend/database/sitemap.py` in sync. Detail
pages 404 only on a backend 404 and error (5xx) on other failures, so crawlers
retry. The sitemap fetches send `INTERNAL_API_KEY` without a visitor, so they
are exempt from rate limits and paging caps (see API scrape protection below).

**Institutions:** `researchers.affiliation` keeps the string as found (RePEc,
OpenAlex, ORCID); `researchers.institution_id` points to one `institutions` row
per match key (no foreign key, so deleting an institution never cascades).
`backend/institutions.py` maps a string to a display name and key: case,
accents, punctuation, a leading "The", "at", a bracketed acronym ("(NBER)", but
not a country such as "(UK)"), a leading department, and trailing departments,
states, postcodes and countries up to the first other segment; a dropped
country stays in brackets ("Ministry of Finance (Germany)") and a city after
its country (ORCID order) stays, unless the rest is a curated name. Word order
is never changed automatically ("University of York" is not "York
University"); only the `CURATED` list joins names across languages (DIW, ifo,
ZEW, Fed Board, LSE, "Universität Zürich" = "University of Zurich"). Every
writer of `affiliation` sets `institution_id` too (`get_researcher_id`,
`append_researcher_snapshot`, identity merges, the RePEc/OpenAlex scripts,
`repair_affiliations.py`): a new one must as well
(`backend/database/institutions.py`: `institution_id_for`,
`cursor_institution_id`, `sync_researcher_institution`). Filter options list
canonical names; the feed and directory filters match a name or key
(`institution_filter`), fall back to a substring of the canonical name, and keep
the old LIKE on the raw string for unresolved rows. The `institution` URL
parameter joins names with "," and escapes a comma inside a name as "\,"
(`app/src/lib/institution-list.ts`, `split_institution_list`). After changing
`CURATED` or the rules, run `scripts/harmonize_institutions.py` (dry run
first; `--apply` needs a new `--backup` file per run; in production write it
under `/backups/institutions/`, which the api container's user can write).

Researcher filter choices are fetched on demand from `/api/researcher-options`
(at most 50 results), rather than included in `/api/filter-options`. Both that
chooser and the researchers-tab search (`/api/researchers?search=`) rank names
with the in-process index in `backend/database/researcher_index.py`: it ignores
case, accents and punctuation, puts surnames before first names, matches
affiliation words (plus `INSTITUTION_ALIASES` such as DIW), and falls back to
similar spellings with a `suggestion`. It is rebuilt in the background every 10
minutes, so new researchers appear in search within that time. The feed's free-text
search still uses the SQL helpers in `search_helpers.py`. Weekly
digest controls follow `/api/capabilities`; an unavailable delivery provider
cannot be enabled through settings. Digest events use ingestion timestamps and
a per-user delivery ledger so delayed extraction is not skipped. A digest looks
back at most 7 days before the last send (from now for a first digest, never
before signup) and lists the newest 50 distinct events, with an "…and N more" line linking
My Feed (`/?preset=following`); all fetched events count as delivered
(`backend/digest.py`).
Each digest carries `List-Unsubscribe` + `List-Unsubscribe-Post` (RFC 8058)
headers and a footer button. `GET /api/users/unsubscribe` only redirects to the
`/unsubscribe` confirmation page (link scanners prefetch GETs); `POST` unsubscribes
with no login. Tokens are HMAC-signed with `NEXTAUTH_SECRET`, never expire, and
only toggle that user's digest, so rotating the secret breaks old links.

**Researcher opt-out:** researcher pages and `/privacy` link a prefilled
`mailto:` to `CONTACT_EMAIL`; the owner then runs `opt-out --apply`
(`backend/optout.py`). It deletes the researcher (cascading URLs, cached HTML,
authorships, follows) and papers no other researcher with a crawled URL lists,
then keeps a hash-only tombstone (`researcher_optouts`, `researcher_optout_urls`).
Their tracked page addresses are not kept in plaintext: it deletes
`site_mining_candidates` rows about them (their id, their name, or proposing their
pages; not rows merely found on their page, which only lose that `source_url`),
their `cached`/`repec_author`/`openalex_orcid` checkpoints, and their page
addresses in kept papers' `paper_urls`/`paper_snapshots` and in `llm_usage`. Kept
co-authored papers keep their author lists (`openalex_coauthors`) and file links
(`paper_urls`/`paper_links`, e.g. a PDF on their domain), since only exact page
URLs are matched. The dry run lists their pages other researchers also track
(the tombstone stops those crawls too). The tombstone is
checked in `get_researcher_id()` (co-author extraction), `add_researcher_url()`
(Searlo approvals, imports), `get_all_researcher_urls()`, the extraction queue,
and the miner's enqueue/preflight. `get_researcher_id()` also refuses hashed name
variants (`researcher_optout_names`: same first given name, or initials only, plus
last name), so "A. M. Name" is not re-created as a co-author. Scripts that insert
researchers or URLs must check `name_optout_query()` / use `add_researcher_url()`
(the RePEc import scripts and `repair_verified_papers.py` do); crawl and extraction
skip opted-out URLs regardless.

**Legal pages:** `/contact` (Impressum, § 5 DDG; `/impressum` redirects there)
and `/privacy` read `CONTACT_EMAIL` on the Next.js server; the owner's name and
postal address live in `app/src/lib/site-info.ts` (address lines that are `null`
are left out, never shown as placeholders). Crawlers send
`EconNewsfeedBot/1.0 (+<FRONTEND_URL>/contact)` and honor robots.txt groups for
`EconNewsfeedBot`.

**API scrape protection** (`backend/api_protection.py`): the Next.js
`app/src/proxy.ts` (Next 16's name for middleware) adds `X-Internal-Api-Key`
(`INTERNAL_API_KEY`, same value for the frontend and the API) and the visitor's IP to
proxied `/api/*` calls. The paper and researcher detail pages are ISR
(`revalidate` 1 h, empty `generateStaticParams`), served from the frontend's
64 MB in-memory cache (cold after a restart). Their `fetchBackend` calls
(`app/src/lib/server-api.ts`) send only the key (tier `internal`: exempt) and
must never read request headers or cookies, which would make every hit a server
render again (Vercel's Hobby CPU limit paused the site on 13 Dec 2026). Instead
`proxy.ts` limits detail-page requests per visitor IP, hits and misses alike
(`app/src/lib/page-rate-limit.ts`: 120/minute and 3000/hour, the backend's
`RATE_LIMIT_SSR`, counted in the one frontend process; 429 with `Retry-After`,
logged as `page_rate_limited`), because Caddy 2.6 cannot rate-limit. Signed-in
state stays in client components; links to detail pages use
`prefetch={false}`, and the detail pages' SWR hooks don't refetch the server's
data. The API trusts `X-Visitor-IP` only with a valid
key, otherwise it uses the rightmost `X-Forwarded-For` entry that Caddy writes.
Rate limits key on that IP (or the signed-in user) per tier; publication and
researcher lists/details share one "data" budget. Anonymous callers get
`per_page` clamped to 50 and at most 2000 results deep (400 beyond). Known
scraper/HTTP-library User-Agents and empty UAs get 403 on data endpoints.
`API_DIRECT_ACCESS` (open/limited/deny) sets the policy for calls straight to
the duckdns host. 429s carry `Retry-After` and log `rate_limited ip=... path=...`;
the monitor's `api_traffic` check counts them. Without `INTERNAL_API_KEY`, and
for keyless calls while `API_DIRECT_ACCESS=open`, the API fails open to
per-edge-IP per-minute limits. The frontend container and the API read the key
from the same server `.env` (recreate both after changing it:
`FORCE_BACKEND=1 RESTART_FRONTEND=1 ./scripts/deploy.sh`, since a plain deploy
recreates neither when no code changed); switch
`API_DIRECT_ACCESS` away from `open` only once the frontend sends it: otherwise
all site traffic arrives from the frontend container's one IP and gets 429s. New server-side calls from
the frontend to the backend should go through `fetchBackend` or send
`internalApiHeaders()` from `app/src/lib/internal-api.ts`.

## Architecture

### Data Flow

```
Researcher URLs (DB) → HTMLFetcher (fetch + hash-based change detection)
  → Publication extractor (Google AI Studio/Gemini structured outputs) → Database (papers, feed_events)
  → Link extractor (trusted-domain links → DOI resolution → paper_links)
  → OpenAlex enrichment (DOI lookup or title search → coauthors, abstracts)
  → FastAPI REST API → Next.js frontend (SWR)
```

### Backend (Python — `backend/` package)

| File | Role |
|------|------|
| `backend/api.py` | FastAPI REST API — 20+ endpoints, CORS, rate limiting (`slowapi`), standardized error envelope |
| `backend/database/` | Package with facade class (`Database`) — submodules: `connection.py` (pool), `schema.py` (DDL/migrations), `researchers.py`, `researcher_index.py` (in-memory name search index), `papers.py`, `snapshots.py`, `llm.py`, `admin.py` |
| `backend/main.py` | CLI entry points for scraping pipeline stages |
| `backend/pipeline/html_fetcher.py` | Web scraper — per-domain rate limiting, robots.txt compliance, content hashing for change detection |
| `backend/pipeline/publication.py` | LLM extraction (Google AI Studio/Gemini) — Pydantic structured outputs, title dedup via SHA-256 hash |
| `backend/pipeline/chunking.py` | Splits long page text into extraction chunks between HTML blocks, with section-heading context |
| `backend/pipeline/extraction.py` | Per-URL extraction logic shared by worker and CLI — reads stored HTML, runs LLM, persists papers/links/snapshots, marks extracted |
| `backend/pipeline/paper_saver.py` | Persists extracted papers and authorship links to the database |
| `backend/pipeline/feed_events.py` | Emits feed events (new_paper, status_change, etc.) after extraction |
| `backend/pipeline/scheduler.py` | APScheduler background jobs with MySQL advisory locks to prevent concurrent scraping |
| `backend/llm/client.py` | Google AI Studio LLM client — OpenAI-compatible SDK, guided JSON via `response_format`, retry with reprompt |
| `backend/enrichment/link_extractor.py` | Trusted-domain link extraction from HTML, DOI-based and anchor text matching to papers |
| `backend/enrichment/doi_resolver.py` | DOI resolution from publisher URLs — regex extraction + Crossref PII-to-DOI lookup |
| `backend/enrichment/openalex.py` | OpenAlex API client — DOI lookup, title search, coauthor/abstract enrichment, researcher ID backfill |
| `backend/enrichment/jel_classifier.py` | JEL code classification via LLM — bio cleaning, prompt from bio + papers + topics, evidence hash |
| `backend/enrichment/jel_job.py` | Incremental, budgeted JEL classification batch (scheduler job + `classify-jel` CLI) |
| `backend/enrichment/jel_enrichment.py` | Maps OpenAlex topics to JEL codes (`enrich-jel` CLI; topic fallback for the JEL job) |
| `backend/enrichment/paper_merge.py` | Deduplicates papers post-extraction |
| `backend/coverage/top5_job.py` | Weekly top-5 journal coverage (streaming match against Crossref), stored for `/about` |
| `backend/database/site_stats.py` | `/api/stats` numbers for the About page |
| `backend/researcher.py` | Researcher data access layer |
| `backend/config.py` | Env var validation + encoding guard — raises `EnvironmentError` on import if required vars missing |
| `scripts/check_env.py` | Validates required env vars (used by the check suite) |
| `scripts/deploy.sh` | Production deploy: git pull + docker-compose rebuild + health check |
| `scripts/monitor.py` | Production health checks behind the daily Monitor workflow; opens/closes the `monitor-alert` issue |
| `scripts/backup.sh` | Daily MySQL backup as `.sql.zst` (zstd -12, host `zstd` package; older dumps are `.sql.gz`), keeps newest 3 (`KEEP_BACKUPS`, cron uses 1); verifies frame checksums and the `-- Dump completed` trailer; skips with an ERROR in `/backups/backup.log` rather than fill the disk (cron on Hetzner) |
| `Caddyfile` | Reverse proxy config for auto-SSL on Hetzner |
| `docker-compose.prod.yml` | Production override: no frontend, `restart: always`, 2 workers |

No ORM — direct parameterized SQL via `mysql-connector-python`. All code imports `from backend.database import Database` — the facade preserves this API while submodules are organized by domain.

### Frontend (Next.js — `app/` directory)

- **Pages**: `/` (newsfeed with filters), `/researchers` (directory), `/researchers/[id]` (detail), `/about` (method and live coverage numbers), `/admin` (password-protected dashboard)
- **Data fetching**: SWR hooks with type-safe API client (`lib/api.ts`)
- **Styling**: Tailwind CSS + Source Serif 4 / DM Sans fonts
- **Tests**: Jest + React Testing Library (`src/__tests__/`)
- **Path alias**: `@/` maps to `src/`

### Key Database Tables

- `papers` — publications with `title_hash` for cross-researcher dedup, `doi`/`openalex_id` from enrichment
- `paper_links` — extracted links to academic resources matched to papers, with `doi` from resolution
- `html_content` — cached HTML with `content_hash` for change detection; `extracted_hash` tracks what was last sent to LLM
- `feed_events` — event-driven newsfeed (new_paper, status_change, etc.)
- `authorship` — researcher↔paper links with `author_order`
- `researchers` — includes `openalex_author_id` for deterministic disambiguation (skips LLM)
- `openalex_coauthors` — coauthor data from OpenAlex enrichment
- `llm_usage` — LLM cost tracking

All foreign keys use `ON DELETE CASCADE`. Tables use `utf8mb4` charset.

## Deployment (Production)

Everything runs on one **Hetzner** 4 GB VPS: Caddy on the host, Docker Compose for MySQL, the API, the workers and the Next.js frontend. The frontend left Vercel in December 2026 (the Hobby plan's CPU limit paused the site: uncached SSR of detail pages under crawler and scraper traffic).

| Component | URL / Location |
|-----------|---------------|
| Frontend | `https://www.econnewsfeed.org` (`frontend` container on Hetzner; the apex redirects to www; deployed by `deploy.sh`) |
| DNS | `econnewsfeed.org` zone at Vercel DNS (apex and www A records → the Hetzner IP; leave the Resend records `resend._domainkey`, `send`, `rsend`, `_dmarc` and CAA alone) |
| Backend API | `https://econ-newsfeed.duckdns.org` (Hetzner, manual deploy via SSH) |
| SSH | `ssh -i ~/.ssh/hetzner root@167.233.132.217` |
| App directory | `/opt/econ-newsfeed` on the Hetzner instance |
| Backups | `/backups/` on Hetzner, daily at 3am UTC, newest kept (cron sets `KEEP_BACKUPS=1`; ~3.8GB `.sql.zst`). Restore: `zstd -dc FILE \| mysql ...` (`gunzip -c` for older `.sql.gz`) |

**How it works:**
- Caddy runs on the host (not Docker; Debian package, 2.6, no rate-limit module), auto-provisions Let's Encrypt certificates and proxies `econ-newsfeed.duckdns.org` → `localhost:8000` (API) and `www.econnewsfeed.org` → `127.0.0.1:3000` (frontend), redirects the apex to www, compresses (zstd/gzip; Next's own `compress` is off), sets `X-Real-IP` from the connection, and answers 403 to the API's `BLOCKED_USER_AGENTS` and empty User-Agents. Apply a changed `Caddyfile` by hand (its header has the command)
- The `frontend` service (profile `frontend`, `app/Dockerfile`, Next.js `output: 'standalone'`, 512 MB / 1 CPU, heap capped at 256 MB) renders pages and rewrites `/api/*` to `http://api:8000` on the Compose network (fixed at build time). ISR pages and `fetch` data live only in a 64 MB in-memory LRU (`cacheMaxMemorySize`, `experimental.isrFlushToDisk: false`), so the cache cannot fill the disk; a restart starts cold. With `REQUIRE_PRODUCTION_ENV=1` the entrypoint refuses to start without `NEXTAUTH_URL`, `NEXTAUTH_SECRET`, `INTERNAL_API_KEY` and `API_INTERNAL_URL`, and logs which optional ones are empty (`GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET`, `ADMIN_PASSWORD`, `SCRAPE_API_KEY`, `CONTACT_EMAIL`). Static pages (`/contact`, `/privacy`, layout metadata) are prerendered during `next build`, so `CONTACT_EMAIL`, `SITE_URL` and the site-verification codes are also build args: after changing one in `.env`, rebuild with `RESTART_FRONTEND=1 ./scripts/deploy.sh`. `INTERNAL_API_KEY` must be set (same value for api and frontend, both read `.env`): without it every visitor reaches the API from the frontend container's one IP and shares its rate limits. `deploy.sh` rebuilds and restarts it only when `app/` or the compose files changed since its image's revision (`RESTART_FRONTEND=1` forces it), after the API is ready; a failed build leaves the old container serving. A push that changes only `app/` skips the api/site-miner build, migration and swap (their revision label stays the one they run; `FORCE_BACKEND=1` deploys them anyway). After a successful deploy the build cache is pruned to the most recently used `BUILD_CACHE_KEEP` (2g) with `docker builder prune -a --keep-storage`, so builds don't eat the room the nightly backup needs. Frontend build args must be public settings on the allow-list in `tests/test_frontend_build_env.py` (they stay readable in the image history). `deploy.sh` never creates it: the first start is `docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile frontend build --build-arg APP_REVISION=$(git rev-parse HEAD) frontend && docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile frontend up -d --no-deps frontend`, with `frontend` in `COMPOSE_PROFILES`. `next build` needs ~1–1.5 GB, so prune the build cache (`docker builder prune`, never `docker image prune -a`: another project's image lives on this host) when the disk is tight
- Docker Compose on Hetzner also runs FastAPI API + MySQL
- Scheduler runs inside the API process; MySQL advisory lock prevents duplicate scrapes across workers
- The fetch pass runs in the separate `scraper` service (profile `scraper`, `SCRAPE_IN_API=false` on the API); `deploy.sh` leaves it running unless files in its `SCRAPER_PATHS` changed since its image's revision (then it rebuilds it and the restarted pass resumes; `RESTART_SCRAPER=1 ./scripts/deploy.sh` forces it). Stop it with `docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile scraper stop scraper` (graceful; the pass resumes on start). `deploy.sh` never creates the service: the first start is manual (`docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile scraper up -d --build scraper`, with `scraper` in `COMPOSE_PROFILES`), and only after that is `SCRAPE_IN_API=false` set and the api recreated. An image built that way has no revision label, so the next deploy restarts the scraper once to label it

**Deploy to production:**
```bash
# SSH in and run:
cd /opt/econ-newsfeed && ./scripts/deploy.sh
# Or manually:
git pull origin main && docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

**Env vars:** Production `.env` lives on the server at `/opt/econ-newsfeed/.env`. Key differences from dev: `DB_HOST=db`, `FRONTEND_URL=https://www.econnewsfeed.org`, `WEB_CONCURRENCY=3`, `EXTRACTION_WORKER_ENABLED=true` (required in prod — the scrape job is fetch-only, so without the worker extraction stops), `COMPOSE_PROFILES=mining,scraper,frontend` with `SCRAPE_IN_API=false`. The frontend reads `NEXTAUTH_SECRET`, `INTERNAL_API_KEY`, `ADMIN_PASSWORD`, `SCRAPE_API_KEY` from the same `.env` as the API, plus its own `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `CONTACT_EMAIL` (optional: `NEXTAUTH_URL`/`SITE_URL`, default `https://www.econnewsfeed.org`; `GOOGLE_SITE_VERIFICATION`, `BING_SITE_VERIFICATION`).

## Configuration

### Cheap website mining

`backend.discovery.mining` discovers researcher websites from changed cached HTML
and eight curated economics department/job-market directories. It makes no search
or LLM calls. A full-name personal page plus a matching publication title is
required before automatically adding an existing researcher's HOME and verified
research/publication/working-paper sections. Unknown people, conflicting owners,
and uncertain pages remain in `site_mining_candidates` for review. Explicit
`evidence.identity_hold` records block unresolved researcher identities, including
later candidates. Do not bypass the transactional miner to bulk-approve holds.

Registry sources (`backend/discovery/registry_sources.py`, mode `registries`) look
only at researchers with papers and no `researcher_urls` row: the RePEc/IDEAS
author index → a unique exact-name match whose IDEAS page lists one of our titles
→ its registered homepage, and (off by default, `SITE_MINING_ORCID_AUTHORS=0`)
OpenAlex author → ORCID iD → websites on `orcid.org/<iD>/public-record.json`, an
undocumented ORCID web-UI endpoint (pub.orcid.org's robots.txt disallows all
robots; orcid.org's allows this path). ORCID needs sign-off before it is enabled,
spends the shared `OPENALEX_DAILY_BUDGET`, and only looks up researchers whose
author ID is an OpenAlex author of one of their papers whose work ID was verified
by the #266 re-verification or enriched on/after 16 Oct 2026. They only queue `orcid`/`repec` candidates, which pass
the same `_verify` and `approve_bundle`. Lookups are checkpointed in
`site_mining_sources` (`openalex_orcid` 90 days, `repec_author` 90 days, IDEAS
letter pages weekly). Per batch they use at most `SITE_MINING_REGISTRY_MAX_REQUESTS`
(60) of `SITE_MINING_MAX_REQUESTS`, `SITE_MINING_ORCID_AUTHORS` (0; per 50 authors one OpenAlex
request, counted in `OPENALEX_DAILY_BUDGET`; dry runs only check it),
`SITE_MINING_REPEC_INDEX_PAGES` (1), and space orcid.org and ideas.repec.org
requests `SITE_MINING_REGISTRY_DELAY_SECONDS` (2) apart. Directory adapters were
re-recorded in November 2026 (fixtures in `tests/fixtures/mining/`).

```bash
poetry run python -m backend.main mine-urls --mode cached --limit 10  # read-only dry run; fetches candidates
poetry run python -m backend.main mine-urls --mode registries --limit 10  # ORCID/RePEc dry run
poetry run python -m backend.main mine-urls --apply                  # bounded persistent run
poetry run python -m backend.main mine-urls --status                 # runs, counts, review evidence
```

Production uses the optional `site-miner` Compose service. Set
`COMPOSE_PROFILES=mining` in the server `.env`, leave `SITE_MINING_ENABLED=false`,
then run `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build --no-deps site-miner`.
This worker mines hourly without restarting the API; directory seeds refresh
weekly, and profile tasks resume from the durable queue. It has a 512 MB / 0.5 CPU
limit. Defaults per batch: 500 cached pages, 30 candidate verifications, 200 HTTP
requests (including robots and redirects), and 600 seconds. `SITE_MINING_*` env
settings in `.env.example` control those budgets. Raw-HTML hashes avoid repeating
unchanged pages and detect href-only changes. The `econ_site_mining` MySQL lock
also protects simultaneous CLI runs. Each URL bundle and its approval commit
together; existing URLs are never reassigned or reactivated.

Reviewed paid-search (Searlo) discoveries are applied through the same store, never
through the legacy admin approve/bulk-approve (which write `researcher_urls` without
the miner's guards). `python -m backend.main apply-searlo-review --decisions F.json`
is a dry run; `--apply --manifest M.jsonl` runs one `approve_bundle` transaction per
researcher (URL inserts + `url_discoveries.status` together; identity holds, URL
ownership and prior rejections still hold a bundle back), and `--undo --manifest M.jsonl
[--apply]` deletes the inserted URL rows and reopens the discoveries (clean only until the
next scrape/extraction picks the pages up: deleting a URL cascades to its stored HTML).
A rejected discovery also blocks that URL for the miner (`MiningStore._rejected_urls`
reads `url_discoveries.status='rejected'`), so reject wrong-person and not-a-homepage
pages but leave dead pages pending. The admin approve button runs the same guarded
path (a refused bundle answers 409 with the reason); bulk-approve answers 410.
A reviewed bundle gets its own queue row (`source_kind='searlo_review'`, its own
`candidate_key`), so it never overwrites the miner's pending/retry candidate for the
same site. If the miner already put that researcher+home page in `review`/`rejected`,
the miner's verdict stands (held as "Candidate already review"). If the miner already
approved it, our pages that match its approved URLs (same `url_key`) take its exact
spelling and become existing rows; only the missing pages are inserted, through the
same preflight. The dry run reads the real queue, so its counts match the apply.
A hold on our own row is permanent: it stays `review` and later runs report
"Candidate already review" without re-checking, so delete the row once the cause
is fixed. `scripts/cleanup_searlo_candidates.py` (dry run; `--apply --backup F`;
`--undo F`) repairs what the first apply (#299) wrote: it restores the miner
candidates that run overwrote from the pre-apply backup (`--dump`), moves approved
`searlo_review` rows to the suffixed key and deletes the ones left in `review`.

Alternatively, `SITE_MINING_ENABLED=true` schedules the same bounded job inside
the API hourly and after a scrape. Use one scheduling mechanism at a time. The
paid Searlo discovery job remains separate and its configuration is unchanged.
To pause the production worker, stop `site-miner`; its persisted queue resumes
when it starts again. Mining adds URLs for the normal crawl/extraction pipeline.

Required env vars: `DB_HOST`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`, `GOOGLE_API_KEY`, `SCRAPE_API_KEY`. LLM model selection via `LLM_MODEL` (default: `gemini-2.5-flash`). See `.env.example` for all options with defaults.

`ADMIN_PASSWORD` enables the `/admin` dashboard (must also be set in `app/.env.local` for local dev and in the server `.env`, which the frontend container reads, for production). Auth uses HMAC-signed cookies with 7-day expiry.

**User login** has two NextAuth providers: Google, and passwordless email codes
(`backend/email_login.py`, `/api/email-login/request-code` and `verify-code`;
not under `/api/auth/`, which NextAuth owns). Codes are 6 digits, HMAC-hashed in
`email_login_codes`, valid 10 minutes, single use, 5 wrong tries, 60 s resend
cooldown, 5 per address per hour plus a deployment-wide hourly cap
(`EMAIL_LOGIN_HOURLY_LIMIT`). After 15 wrong codes in a day an address is
"guarded" (not locked out): 2 codes an hour, one try each. 100 wrong codes in an
hour across all addresses (`EMAIL_LOGIN_MAX_FAILURES_PER_HOUR`) pause email
sign-in until they age out of that rolling hour (up to an hour) and log `email_login_circuit_open`, which the daily monitor's
`api_traffic` check reports. An hourly scheduler job deletes code rows older
than a day. All checks and writes for one address run under a MySQL named lock
(`address_lock`); writes touch rows by primary key, so parallel requests neither
send extra codes nor deadlock. Concurrency tests against a real MySQL run in CI
via `TEST_MYSQL_*` (`tests/test_email_login_mysql.py`). Per-IP limits use `api_protection`'s client key (strict per
visitor; coarse in the keyless fail-open tier, where visitors share the frontend's IP);
the credentials provider forwards the visitor with `internalApiHeaders`. Email
login is offered only with a Resend key and an explicit `LOGIN_FROM_EMAIL` or
`DIGEST_FROM_EMAIL` (the compose placeholder sender does not count). Email sessions carry `sub = "user:<id>"`; Google
sessions keep the Google subject. Both reach the same `users` row for the same
address (a first Google login adopts an email account only when Google reports
`email_verified`). Codes go out through the digest's Resend sender
(`LOGIN_FROM_EMAIL`, default `DIGEST_FROM_EMAIL`); `/api/capabilities` reports
`email_login_available` and the modal hides the option without a provider. For
local dev without Resend, `EMAIL_LOGIN_DEV_LOG_CODES=true` logs codes to the API
console (ignored unless `FRONTEND_URL` is localhost).

`backend/config.py` validates required vars at import time — tests set defaults in `tests/conftest.py` (must be set before any app imports).

## Testing Patterns

- Python tests use `httpx.AsyncClient` with FastAPI's `TestClient` — no real database needed for API contract tests
- `conftest.py` sets env vars *before* importing app modules to avoid `backend/config.py`'s `sys.exit()`
- Fonts are self-hosted with `next/font/local` (`app/src/app/fonts.ts`, woff2 files in `app/src/app/fonts/`), so builds never fetch Google Fonts; tests mock it via `__mocks__/next-font-local.ts`

## Gotchas

- **`.dockerignore` uses a directory-based whitelist**: The entire `backend/` directory is whitelisted as a unit (`!backend/`), so new modules added under `backend/` are automatically included. However, any new top-level files or directories outside `backend/` must still be explicitly added to `.dockerignore` with a `!` prefix, or they will be silently excluded from the Docker build and cause `ModuleNotFoundError` in production.
- **docker-compose env vars are whitelisted too**: The `environment:` blocks in `docker-compose.yml` / `docker-compose.prod.yml` enumerate which `.env` vars reach the api container. A new env var read by the backend must be added there, or it will silently be unset in production (the `.env` file alone is not enough).
- **Two DB pools per process** (`backend/database/connection.py`): request handlers use `DB_POOL_SIZE`; background threads (extraction/enrichment workers, APScheduler jobs, in-process scrapes) call `mark_worker_thread()`/`as_worker()` and use `DB_WORKER_POOL_SIZE`, so a stuck worker cannot starve the API (2 Dec 2026 outage). A new background thread in the API process should be started with `as_worker(target)`. Never call the LLM while holding a connection: the client logs `LLM call while holding N DB connection(s)` with the call site, and an exhausted pool logs `DB pool ... exhausted` with every holder's thread and call site. Don't do blocking DB work in `async def` endpoints (it runs on the event loop): use `def`. A query that can match several rows must not leave rows unread on a pooled connection (that lost one connection each on 2 Dec 2026): `fetch_one` uses a buffered cursor, returned connections have unread rows discarded, and such queries say which row they want (`ORDER BY ... LIMIT 1`, or an aggregate like the exact-name researcher lookup).
- **DB container has 512MB memory limit**: Large MySQL imports (e.g., restoring a full dump) will OOM. Temporarily increase with `docker update --memory 1500m econ-newsfeed-db-1`, import, then restore.
- **`API_INTERNAL_URL`** is baked in at build time for the Next.js `/api` rewrite (a build arg in `docker-compose.prod.yml`). Changing it needs a frontend rebuild, not just a restart.
- **Rate limits are per gunicorn worker**: slowapi counts in process memory, so the effective ceiling is the configured limit times `WEB_CONCURRENCY`, and counters reset on restart.
- **DuckDNS** points `econ-newsfeed.duckdns.org` to the Hetzner IP. Update via: `curl "https://www.duckdns.org/update?domains=econ-newsfeed&token=<DUCKDNS_TOKEN>&ip=<NEW_IP>"`
