"""Extract never-extracted backlog pages with OpenAI's Batch API (gpt-6-luna).

A one-off catch-up: the free Gemma worker reads ~700 pages a day while the
site miner keeps adding pages. This sends the never-extracted pages that fit
one call (text up to CONTENT_MAX_CHARS) to OpenAI's Batch API at half price,
then saves the answers through the normal pipeline (extract_one_url), so
validation, title checks against the page, ownership rules, paper saving,
links and snapshots are exactly what the worker does. Any page whose prompt
differs from the one sent (it changed, failed before, needs chunks) gets no
answer and simply stays in the queue for the Gemma worker.

Steps (DIR holds every file; nothing is written to the database before apply --apply):

  compare --dir DIR [--pages 50]   live side-by-side on recently extracted pages: Luna vs
                                   what Gemma stored (read-only; ~1 cent per 10 pages)
  plan    --dir DIR [--limit N]    read-only: write the batch request files and a manifest
  submit  --dir DIR                upload the files and start the batches (costs money)
  status  --dir DIR                batch progress
  fetch   --dir DIR                download finished output and error files
  apply   --dir DIR [--apply]      dry run: count usable answers; --apply saves them

Needs OPENAI_API_KEY for compare/submit/status/fetch/apply --apply. Never put
it in the server .env or on a command line: pipe it in and pass it by name to a
one-off container, e.g. (production; /root/openai-batch holds the files):

  ... | ssh SERVER 'cd /opt/econ-newsfeed && read -r K && OPENAI_API_KEY="$K" \
      docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm -T \
      -e OPENAI_API_KEY -v /root/openai-batch/run1:/batch api \
      python scripts/openai_batch_extract.py submit --dir /batch'

with plan, status, fetch, apply and compare in place of submit (plan needs no key).

Before apply --apply, pause the Gemma extraction worker: set
EXTRACTION_WORKER_ENABLED=false in the server .env, run
`FORCE_BACKEND=1 ./scripts/deploy.sh`, and turn it back on the same way once
apply has finished. There is no per-page lock between the two processes: the
worker holds up to 200 queued pages in memory, and a page saved here would be
read again there as a changed (non-seed) page. apply --apply refuses to start,
and stops at the next 200-page checkpoint, while the container's
EXTRACTION_WORKER_ENABLED is true, Gemma extraction calls were logged in the
last 15 minutes, or the worker was refused by the provider in that time
(llm_quota_signals); --allow-worker skips the check. Re-running apply is safe:
pages already saved are skipped.

Every page in the batch is a first read (seed): it saves papers, links and
snapshots but emits no feed events, so the feed and the digest are unchanged.
A HOME page's AI bio is written by the same OpenAI model during apply (still
labelled as AI). Batch answers are logged in llm_usage as "<model>-batch"
(batch price), the live calls as the model itself.

During apply --apply, the save path's own model calls (co-author disambiguation,
home-page bios) go to the same OpenAI model live, so they don't compete with
the Gemma worker for the Google key's per-minute quota.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

MODEL = os.environ.get("OPENAI_BATCH_MODEL", "gpt-6-luna")
# Luna is a reasoning model (default effort "medium"); reasoning is billed as
# output, and extraction is copying, not reasoning.
REASONING_EFFORT = os.environ.get("OPENAI_BATCH_REASONING_EFFORT", "none")
# Batch API limits: 50,000 requests and 200 MB per input file.
MAX_REQUESTS_PER_FILE = 50_000
MAX_BYTES_PER_FILE = 190 * 1024 * 1024
# Batch prices per 1M tokens (developers.openai.com pricing, 15 Dec 2026);
# only for the estimate printed by plan.
BATCH_PRICE_IN, BATCH_PRICE_OUT = 0.05, 0.25
# Measured on production (llm_usage, Dec 2026): output tokens per input token
# for single-call extraction of small pages.
OUTPUT_PER_INPUT = 0.6


def prompt_key(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def request_body(prompt: str, model: str = MODEL, effort: str = REASONING_EFFORT) -> dict:
    """The Chat Completions body for one extraction prompt (same schema as Gemma's)."""
    from backend.llm.client import build_json_schema_format
    from backend.pipeline.publication import EXTRACTION_MAX_OUTPUT_TOKENS, PublicationExtractionList
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": build_json_schema_format(PublicationExtractionList),
        "max_completion_tokens": EXTRACTION_MAX_OUTPUT_TOKENS,
    }
    if effort:
        body["reasoning_effort"] = effort
    return body


def page_prompt(url_row: dict, payload: dict | None) -> tuple[str | None, str]:
    """(prompt, reason) for a never-extracted page, built as extract_one_url
    builds it for a one-call seed extraction; prompt is None when the page is
    left to the worker, with the reason."""
    from backend.pipeline.html_fetcher import HTMLFetcher
    from backend.pipeline.publication import CONTENT_MAX_CHARS, Publication

    if not payload:
        return None, "no stored page"
    if payload.get("extracted_at") is not None:
        return None, "extracted before"
    if payload.get("extraction_failures") and payload.get("extraction_failed_hash") == payload.get("content_hash"):
        return None, "failed before (read in half-size chunks)"
    text = payload.get("content")
    raw_html = payload.get("raw_html")
    if not raw_html and not text:
        raw_html = HTMLFetcher.get_raw_html(url_row["id"])
    if raw_html:
        text = HTMLFetcher.normalize_text(HTMLFetcher.extract_text_content(raw_html))
    if not text:
        return None, "no text"
    if "JFIF\x00" in text[:64] or "Exif\x00\x00" in text[:64]:
        return None, "decoded JPEG"
    if len(text) > CONTENT_MAX_CHARS:
        return None, "needs chunks"
    return Publication.build_extraction_prompt(text, url_row["url"]), "ok"


# ---------------------------------------------------------------- OpenAI calls

def openai_client():
    from openai import OpenAI
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        sys.exit("OPENAI_API_KEY is not set")
    return OpenAI(api_key=key, max_retries=3, timeout=600)


def _translate_kwargs(kwargs: dict, model: str, effort: str) -> dict:
    """Gemma-style Chat Completions arguments for a reasoning model."""
    kwargs = dict(kwargs)
    kwargs["model"] = model
    if "max_tokens" in kwargs:
        kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
    kwargs.pop("temperature", None)  # reasoning models take only the default
    if effort:
        kwargs.setdefault("reasoning_effort", effort)
    return kwargs


def route_live_calls_to_openai(model: str = MODEL, effort: str = REASONING_EFFORT) -> None:
    """Point this process's shared LLM client at OpenAI (disambiguation and
    bio calls during apply), with a limiter sized for OpenAI's limits."""
    from backend.llm import client as llm_client
    from backend.llm import throttle

    oa = openai_client()
    completions = oa.chat.completions
    create = completions.create
    completions.create = lambda *a, **kw: create(*a, **_translate_kwargs(kw, model, effort))
    llm_client._throttle_completions(oa)
    llm_client._client = oa
    os.environ["LLM_MODEL"] = model
    # Luna's entry tier: 5,000 RPM and 2M TPM; stay well under.
    throttle.limiter.tokens_per_minute = 500_000
    throttle.limiter.requests_per_minute = 1_000


# ---------------------------------------------------------------- files

def _write_jsonl(path: Path, rows) -> None:
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _batches_path(d: Path) -> Path:
    return d / "batches.json"


def _load_batches(d: Path) -> dict:
    p = _batches_path(d)
    return json.loads(p.read_text()) if p.exists() else {}


def _save_batches(d: Path, batches: dict) -> None:
    _batches_path(d).write_text(json.dumps(batches, indent=2))


# ---------------------------------------------------------------- plan

def cmd_plan(args) -> None:
    from backend.database.researchers import get_urls_needing_extraction
    from backend.pipeline.html_fetcher import HTMLFetcher

    d = Path(args.dir)
    d.mkdir(parents=True, exist_ok=True)
    if (d / "manifest.jsonl").exists() and not args.force:
        sys.exit(f"{d}/manifest.jsonl exists; use a new --dir or --force")
    rows = [r for r in get_urls_needing_extraction(limit=None) if r.get("never_extracted")]
    if args.limit:
        rows = rows[:args.limit]
    manifest, skipped = [], {}
    files: list[list[str]] = [[]]
    size = 0
    for i, row in enumerate(rows, 1):
        payload = HTMLFetcher.get_extraction_payload(row["id"])
        prompt, reason = page_prompt(row, payload)
        if prompt is None:
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        custom_id = f"url-{row['id']}"
        line = json.dumps({"custom_id": custom_id, "method": "POST", "url": "/v1/chat/completions",
                           "body": request_body(prompt, args.model, args.effort)}, ensure_ascii=False)
        if len(files[-1]) >= MAX_REQUESTS_PER_FILE or size + len(line) > MAX_BYTES_PER_FILE:
            files.append([])
            size = 0
        files[-1].append(line)
        size += len(line) + 1
        manifest.append({"custom_id": custom_id, "url_id": row["id"], "url": row["url"],
                         "content_hash": payload["content_hash"], "prompt_sha": prompt_key(prompt),
                         "prompt_chars": len(prompt)})
        if i % 1000 == 0:
            print(f"  {i}/{len(rows)} pages read", flush=True)
    for n, lines in enumerate(files, 1):
        if lines:
            (d / f"requests-{n:03d}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    _write_jsonl(d / "manifest.jsonl", manifest)
    in_tokens = sum(m["prompt_chars"] for m in manifest) * 0.3  # ~0.3 tokens/char, mixed scripts
    out_tokens = in_tokens * OUTPUT_PER_INPUT
    cost = in_tokens / 1e6 * BATCH_PRICE_IN + out_tokens / 1e6 * BATCH_PRICE_OUT
    print(f"never-extracted pages in the queue: {len(rows)}")
    print(f"requests written: {len(manifest)} in {sum(1 for f in files if f)} file(s) under {d}")
    for reason, n in sorted(skipped.items(), key=lambda kv: -kv[1]):
        print(f"  left to the worker ({reason}): {n}")
    print(f"estimate: ~{in_tokens / 1e6:.1f}M input, ~{out_tokens / 1e6:.1f}M output tokens, "
          f"~${cost:.0f} at batch prices ({args.model}, reasoning_effort={args.effort or 'default'})")


# ---------------------------------------------------------------- submit / status / fetch

def cmd_submit(args) -> None:
    d = Path(args.dir)
    client = openai_client()
    batches = _load_batches(d)
    for path in sorted(d.glob("requests-*.jsonl")):
        if path.name in batches:
            print(f"{path.name}: already submitted as {batches[path.name]['batch_id']}")
            continue
        with path.open("rb") as f:
            uploaded = client.files.create(file=f, purpose="batch")
        batch = client.batches.create(input_file_id=uploaded.id, endpoint="/v1/chat/completions",
                                      completion_window="24h",
                                      metadata={"job": "econ-newsfeed backlog", "file": path.name})
        batches[path.name] = {"batch_id": batch.id, "input_file_id": uploaded.id}
        _save_batches(d, batches)
        print(f"{path.name}: batch {batch.id} ({batch.status})")


def cmd_status(args) -> None:
    client = openai_client()
    for name, info in _load_batches(Path(args.dir)).items():
        b = client.batches.retrieve(info["batch_id"])
        counts = b.request_counts
        print(f"{name}: {b.status} — {counts.completed}/{counts.total} done, {counts.failed} failed")


def cmd_fetch(args) -> None:
    d = Path(args.dir)
    client = openai_client()
    batches = _load_batches(d)
    for name, info in batches.items():
        b = client.batches.retrieve(info["batch_id"])
        info["status"] = b.status
        for kind in ("output", "error"):
            file_id = getattr(b, f"{kind}_file_id", None)
            target = d / f"{kind}-{info['batch_id']}.jsonl"
            if file_id and not target.exists():
                target.write_bytes(client.files.content(file_id).read())
                print(f"{name}: saved {target.name}")
        if b.status not in ("completed", "expired", "cancelled", "failed"):
            print(f"{name}: still {b.status}")
    _save_batches(d, batches)


# ---------------------------------------------------------------- apply

def load_answers(d: Path) -> dict[str, dict]:
    """custom_id → {content, usage, finish_reason} for every successful answer."""
    answers = {}
    for path in sorted(d.glob("output-*.jsonl")):
        for line in _read_jsonl(path):
            response = line.get("response") or {}
            if response.get("status_code") != 200:
                continue
            body = response.get("body") or {}
            choices = body.get("choices") or []
            if not choices:
                continue
            answers[line["custom_id"]] = {
                "content": (choices[0].get("message") or {}).get("content") or "",
                "finish_reason": choices[0].get("finish_reason"),
                "usage": body.get("usage") or {},
            }
    return answers


def make_answer_hook(answers_by_sha: dict[str, dict]):
    """An extract_json stand-in that answers the planned prompts from the batch
    output and refuses any other prompt (provider_error: the page just stays
    in the queue, no failure is recorded against it)."""
    from backend.llm.client import StructuredResponse, _validate_content
    from backend.pipeline.publication import PublicationExtractionList

    def answer(prompt, model_class, **_kwargs):
        found = answers_by_sha.get(prompt_key(prompt)) if model_class is PublicationExtractionList else None
        if found is None:
            return StructuredResponse(parsed=None, usage=None, provider_error=True)
        usage = SimpleNamespace(**{k: v for k, v in found["usage"].items() if isinstance(v, int)})
        try:
            parsed = _validate_content(model_class, found["content"])
        except Exception:
            return StructuredResponse(parsed=None, usage=usage, provider_error=True,
                                      truncated=found.get("finish_reason") == "length")
        return StructuredResponse(parsed=parsed, usage=usage)
    return answer


@contextlib.contextmanager
def answers_from_batch(answers_by_sha: dict[str, dict], model: str):
    """Within the block, publication extraction reads batch answers instead of calling the model."""
    from backend.pipeline import publication
    saved = publication.extract_json, publication.get_model
    publication.extract_json = make_answer_hook(answers_by_sha)
    publication.get_model = lambda: f"{model}-batch"  # logged at batch price
    try:
        yield
    finally:
        publication.extract_json, publication.get_model = saved


def _current_state(url_id: int) -> dict | None:
    from backend.database.connection import fetch_one
    return fetch_one(
        "SELECT ru.id, ru.url, ru.researcher_id, ru.page_type, ru.is_active,"
        " hc.content_hash, hc.extracted_hash"
        " FROM researcher_urls ru JOIN html_content hc ON hc.url_id = ru.id WHERE ru.id = %s",
        (url_id,),
    )


WORKER_QUIET_MINUTES = 15


def worker_activity() -> str | None:
    """Why the Gemma extraction worker looks active, or None when it is paused."""
    from backend.database.connection import fetch_one
    if os.environ.get("EXTRACTION_WORKER_ENABLED", "").strip().lower() in ("1", "true", "yes"):
        return "EXTRACTION_WORKER_ENABLED is true in this container's environment (the server .env)"
    row = fetch_one(
        "SELECT COUNT(*) AS n, MAX(called_at) AS last FROM llm_usage"
        " WHERE call_type IN ('publication_extraction', 'diff_extraction')"
        " AND model NOT LIKE 'gpt-%%' AND called_at >= UTC_TIMESTAMP() - INTERVAL %s MINUTE",
        (WORKER_QUIET_MINUTES,))
    if row and row["n"]:
        return (f"{row['n']} extraction call(s) by the worker in the last {WORKER_QUIET_MINUTES} minutes "
                f"(latest {row['last']} UTC)")
    # A worker held back by quota refusals logs no calls, only these signals
    # (batch answers never record one: the hook gives no retry_after).
    refused = fetch_one(
        "SELECT limited_at FROM llm_quota_signals WHERE source = 'extraction'"
        " AND limited_at >= UTC_TIMESTAMP() - INTERVAL %s MINUTE",
        (WORKER_QUIET_MINUTES,))
    if refused:
        return f"the worker was refused by the provider at {refused['limited_at']} UTC (llm_quota_signals)"
    return None


def cmd_apply(args) -> None:
    from backend.llm.client import _validate_content
    from backend.pipeline.publication import PublicationExtractionList

    d = Path(args.dir)
    manifest = _read_jsonl(d / "manifest.jsonl")
    answers = load_answers(d)
    usable, invalid, missing = [], 0, 0
    for m in manifest:
        a = answers.get(m["custom_id"])
        if a is None:
            missing += 1
            continue
        try:
            _validate_content(PublicationExtractionList, a["content"])
        except Exception:
            invalid += 1
            continue
        usable.append((m, a))
    print(f"manifest: {len(manifest)} pages; answers: {len(answers)}; usable: {len(usable)}; "
          f"not valid JSON for the schema: {invalid}; no answer: {missing}")
    if args.limit:
        usable = usable[:args.limit]
    if not args.apply:
        print(f"dry run: --apply saves {len(usable)} page(s) through extract_one_url")
        return

    active = None if args.allow_worker else worker_activity()
    if active:
        sys.exit(f"The Gemma extraction worker looks active: {active}. Pause it first "
                 "(EXTRACTION_WORKER_ENABLED=false, FORCE_BACKEND=1 ./scripts/deploy.sh), "
                 "or pass --allow-worker.")
    from backend.pipeline.extraction import extract_one_url
    route_live_calls_to_openai(args.model, args.effort)
    answers_by_sha = {m["prompt_sha"]: a for m, a in usable}
    tally: dict[str, int] = {}
    started = time.monotonic()
    with answers_from_batch(answers_by_sha, args.model):
        for i, (m, _a) in enumerate(usable, 1):
            state = _current_state(m["url_id"])
            if (not state or not state["is_active"] or state["content_hash"] != m["content_hash"]
                    or state["extracted_hash"] is not None):
                status = "skipped (changed, inactive or already extracted)"
            else:
                try:
                    status = extract_one_url(state).status
                except Exception as e:
                    print(f"  url_id={m['url_id']}: {type(e).__name__}: {e}", flush=True)
                    status = "error"
            tally[status] = tally.get(status, 0) + 1
            if i % 200 == 0:
                print(f"  {i}/{len(usable)} pages, {time.monotonic() - started:.0f}s: {tally}", flush=True)
                # The api may not have been recreated after the .env change, or a
                # quota-blocked worker may wake up: stop rather than race it.
                active = None if args.allow_worker else worker_activity()
                if active:
                    print(f"stopping: the Gemma extraction worker looks active: {active}. "
                          f"Saved so far: {tally}; run apply again once it is paused.", flush=True)
                    sys.exit(2)
    print(f"done: {tally}")
    print("pages that did not save stay in the queue for the Gemma worker")


# ---------------------------------------------------------------- compare

def _stored_papers(url: str) -> dict[str, dict]:
    from backend.database.connection import fetch_all
    from backend.database.papers import compute_title_hash
    rows = fetch_all(
        "SELECT p.title, p.status, p.year FROM paper_urls pu JOIN papers p ON p.id = pu.paper_id"
        " WHERE pu.url = %s", (url,))
    return {compute_title_hash(r["title"]): r for r in rows if r.get("title")}


def _compare_sample(n: int, seed: int) -> list[dict]:
    """Recently extracted single-call pages whose stored papers all come from
    that extraction (their paper_urls rows are recent): the pages most like
    the backlog, with Gemma's answer as stored."""
    from backend.database.connection import fetch_all
    rows = fetch_all(
        "SELECT ru.id, ru.url, ru.researcher_id, ru.page_type FROM researcher_urls ru"
        " JOIN html_content hc ON hc.url_id = ru.id"
        " WHERE ru.is_active = TRUE AND hc.extracted_hash = hc.content_hash"
        " AND hc.extracted_at >= UTC_TIMESTAMP() - INTERVAL 4 DAY"
        " AND NOT EXISTS (SELECT 1 FROM paper_urls pu WHERE pu.url = ru.url"
        "                 AND pu.discovered_at < UTC_TIMESTAMP() - INTERVAL 5 DAY)"
        " ORDER BY ru.id")
    random.Random(seed).shuffle(rows)
    return rows[: n * 3]


def cmd_compare(args) -> None:
    from backend.database.papers import compute_title_hash
    from backend.pipeline import publication
    from backend.pipeline.html_fetcher import HTMLFetcher
    from backend.pipeline.publication import Publication

    d = Path(args.dir)
    d.mkdir(parents=True, exist_ok=True)
    client = openai_client()
    from backend.llm.client import StructuredResponse, _validate_content, build_json_schema_format

    def live(prompt, model_class, **kwargs):
        body = request_body(prompt, args.model, args.effort)
        body["response_format"] = build_json_schema_format(model_class)
        try:
            r = client.chat.completions.create(**body)
        except Exception as e:
            print(f"  call failed: {type(e).__name__}: {e}", flush=True)
            return StructuredResponse(parsed=None, usage=None, provider_error=True)
        usage = r.usage
        try:
            return StructuredResponse(parsed=_validate_content(model_class, r.choices[0].message.content or ""),
                                      usage=usage)
        except Exception:
            return StructuredResponse(parsed=None, usage=usage,
                                      truncated=r.choices[0].finish_reason == "length")

    pages = []
    for row in _compare_sample(args.pages, args.seed):
        payload = dict(HTMLFetcher.get_extraction_payload(row["id"]) or {})
        payload["extracted_at"] = None  # read an extracted page as a first (seed) read
        payload["extraction_failures"] = 0
        prompt, _reason = page_prompt(row, payload)
        if prompt:
            text = payload.get("content")
            if payload.get("raw_html"):
                text = HTMLFetcher.normalize_text(HTMLFetcher.extract_text_content(payload["raw_html"]))
            pages.append((row, text))
        if len(pages) >= args.pages:
            break

    def run(item):
        row, text = item
        return row, Publication.try_extract_publications(text, row["url"])

    calls = []

    def counting_live(prompt, model_class, **kwargs):
        r = live(prompt, model_class, **kwargs)
        if r.usage is not None:
            calls.append((getattr(r.usage, "prompt_tokens", 0) or 0, getattr(r.usage, "completion_tokens", 0) or 0))
        return r

    saved = publication.extract_json, publication.log_llm_usage
    publication.extract_json = counting_live
    publication.log_llm_usage = lambda *a, **k: None  # read-only
    report = []
    try:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            for row, result in pool.map(run, pages):
                stored = _stored_papers(row["url"])
                if result is None or result.pubs is None:
                    report.append({"url": row["url"], "failed": True, "gemma": len(stored)})
                    continue
                luna = {compute_title_hash(p["title"]): p for p in result.pubs if p.get("title")}
                both = set(stored) & set(luna)
                status_same = sum(1 for h in both if (stored[h]["status"] or None) == (luna[h].get("status") or None))
                year_same = sum(1 for h in both if str(stored[h]["year"] or "") == str(luna[h].get("year") or ""))
                report.append({
                    "url": row["url"], "gemma": len(stored), "luna": len(luna), "both": len(both),
                    "status_same": status_same, "year_same": year_same,
                    "gemma_only": [stored[h]["title"][:120] for h in set(stored) - both],
                    "luna_only": [luna[h]["title"][:120] for h in set(luna) - both],
                })
    finally:
        publication.extract_json, publication.log_llm_usage = saved
    usage_totals = {"prompt_tokens": sum(p for p, _ in calls),
                    "completion_tokens": sum(c for _, c in calls)}
    (d / "compare.json").write_text(json.dumps({"model": args.model, "effort": args.effort,
                                                "usage": usage_totals, "pages": report},
                                               indent=2, ensure_ascii=False))
    ok = [r for r in report if not r.get("failed")]
    g = sum(r["gemma"] for r in ok)
    lu = sum(r["luna"] for r in ok)
    both = sum(r["both"] for r in ok)
    print(f"pages compared: {len(ok)} (failed: {len(report) - len(ok)})")
    print(f"papers: Gemma stored {g}, Luna found {lu}, both {both} "
          f"({both / g:.0%} of Gemma's)" if g else f"papers: Gemma stored 0, Luna found {lu}")
    if both:
        print(f"same status on {sum(r['status_same'] for r in ok) / both:.0%} and same year on "
              f"{sum(r['year_same'] for r in ok) / both:.0%} of the papers both found")
    print(f"pages where Gemma had papers Luna missed: {sum(1 for r in ok if r['gemma_only'])}; "
          f"where Luna found extra papers: {sum(1 for r in ok if r['luna_only'])}")
    cost = usage_totals["prompt_tokens"] / 1e6 * 0.10 + usage_totals["completion_tokens"] / 1e6 * 0.50
    print(f"tokens: {usage_totals['prompt_tokens']} in, {usage_totals['completion_tokens']} out "
          f"(~${cost:.2f} at standard prices); details in {d}/compare.json")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("compare", "plan", "submit", "status", "fetch", "apply"):
        p = sub.add_parser(name)
        p.add_argument("--dir", required=True, help="directory for request, manifest and output files")
        p.add_argument("--model", default=MODEL)
        p.add_argument("--effort", default=REASONING_EFFORT, help="reasoning_effort ('' for the model default)")
        if name in ("plan", "apply"):
            p.add_argument("--limit", type=int, default=None)
        if name == "plan":
            p.add_argument("--force", action="store_true")
        if name == "apply":
            p.add_argument("--apply", action="store_true", help="save the answers (default: dry run)")
            p.add_argument("--allow-worker", action="store_true",
                           help="skip the check that the extraction worker is paused")
        if name == "compare":
            p.add_argument("--pages", type=int, default=50)
            p.add_argument("--seed", type=int, default=1)
            p.add_argument("--concurrency", type=int, default=5)
    args = parser.parse_args(argv)
    {"compare": cmd_compare, "plan": cmd_plan, "submit": cmd_submit, "status": cmd_status,
     "fetch": cmd_fetch, "apply": cmd_apply}[args.command](args)


if __name__ == "__main__":
    main()
