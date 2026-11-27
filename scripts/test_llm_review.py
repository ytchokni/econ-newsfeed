"""Multi-model comparison test for feed event quality review.

Fetches recent feed events from the live API, sends each to 5 LLM models
with a common review prompt, and compares their quality assessments.

Requires: ANTHROPIC_API_KEY, OPENAI_API_KEY env vars.

Usage: poetry run python scripts/test_llm_review.py
"""
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()

import httpx
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

API_BASE = "https://econ-newsfeed.duckdns.org"
OUTPUT_DIR = Path("parasail_batch_data")
OUTPUT_FILE = OUTPUT_DIR / "llm_review_comparison.json"

MAX_PAYLOAD_CHARS = 8000
MAX_ABSTRACT_CHARS = 500
EVENT_LIMIT = 50
CONCURRENCY_LIMIT = 10

MODELS = {
    "claude-opus-4-8": {"provider": "anthropic", "model": "claude-opus-4-8"},
    "claude-sonnet-4-6": {"provider": "anthropic", "model": "claude-sonnet-4-6"},
    "gpt-5.5": {"provider": "openai", "model": "gpt-5.5"},
    "gpt-5.4": {"provider": "openai", "model": "gpt-5.4"},
    "gpt-5.4-mini": {"provider": "openai", "model": "gpt-5.4-mini"},
}

REVIEW_PROMPT = """You are reviewing a feed event from an economics research paper tracker that monitors ~1,200 researchers' personal websites. An LLM extracted this publication data from the researcher's webpage. Check it for data quality issues.

EVENT:
Type: {event_type}
{event_details}

PAPER METADATA:
Title: {title}
Authors: {authors}
Year: {year}
Venue: {venue}
Status: {status}
Abstract: {abstract}
Source URL: {source_url}
Discovered: {discovered_at}

{snapshot_section}

Check for these issues:
1. MISCLASSIFICATION — is the status wrong? (e.g. paper with a journal name marked "working_paper", or a working paper marked "published")
2. WRONG_VENUE — is the journal/venue name incorrect, garbled, or suspicious?
3. BAD_AUTHORS — are author names garbled, incomplete, duplicated, or clearly wrong?
4. NOT_NEW — for new_paper events, does this look like it was already known or is a duplicate?
5. OTHER — any other data quality issue (bad year, nonsense title, missing info that should be there)

Respond ONLY with JSON (no markdown fences):
{{"issues": [{{"type": "MISCLASSIFICATION|WRONG_VENUE|BAD_AUTHORS|NOT_NEW|OTHER", "description": "...", "severity": "high|medium|low"}}], "overall_quality": <1-5>, "notes": "one-line assessment"}}

If no issues, return: {{"issues": [], "overall_quality": 5, "notes": "No issues found"}}"""


def _format_authors(authors: list[dict]) -> str:
    parts = []
    for a in authors:
        first = a.get("first_name", "")
        last = a.get("last_name", "")
        parts.append(f"{first} {last}".strip())
    return "; ".join(parts) if parts else "(none)"


def _format_snapshot_section(history: list[dict]) -> str:
    if not history or len(history) < 2:
        return ""
    lines = ["SNAPSHOT HISTORY (most recent first):"]
    for i, snap in enumerate(history[:4]):
        lines.append(
            f"  [{i}] status={snap.get('status')}, venue={snap.get('venue')}, "
            f"year={snap.get('year')}, scraped={snap.get('scraped_at')}"
        )
    return "\n".join(lines)


def build_review_payload(event: dict, detail: dict | None) -> str | None:
    event_type = event["event_type"]

    if event_type == "status_change":
        event_details = f"Status changed: {event.get('old_status')} -> {event.get('new_status')}"
    elif event_type == "title_change":
        old_t = event.get("old_title") or "(unknown)"
        new_t = event.get("new_title") or event.get("title", "(unknown)")
        event_details = f"Title changed:\n  Old: {old_t}\n  New: {new_t}"
    else:
        event_details = "This paper was newly discovered on the researcher's page."

    history = detail.get("history", []) if detail else []
    snapshot_section = _format_snapshot_section(history)

    abstract = event.get("abstract") or ""
    if len(abstract) > MAX_ABSTRACT_CHARS:
        abstract = abstract[:MAX_ABSTRACT_CHARS] + "..."

    prompt = REVIEW_PROMPT.format(
        event_type=event_type,
        event_details=event_details,
        title=event.get("title", ""),
        authors=_format_authors(event.get("authors", [])),
        year=event.get("year") or "(none)",
        venue=event.get("venue") or "(none)",
        status=event.get("status") or "(none)",
        abstract=abstract or "(none)",
        source_url=event.get("source_url", ""),
        discovered_at=event.get("discovered_at", ""),
        snapshot_section=snapshot_section,
    )

    if len(prompt) > MAX_PAYLOAD_CHARS:
        return None
    return prompt


def _extract_json(text: str) -> dict | None:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*\n?(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


async def fetch_feed_events(client: httpx.AsyncClient, limit: int) -> list[dict]:
    resp = await client.get(
        f"{API_BASE}/api/publications",
        params={"limit": limit, "per_page": limit},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["items"]


async def fetch_paper_detail(client: httpx.AsyncClient, paper_id: int) -> dict | None:
    try:
        resp = await client.get(
            f"{API_BASE}/api/publications/{paper_id}",
            params={"include_history": "true"},
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


async def call_anthropic(
    client: AsyncAnthropic, model: str, prompt: str, sem: asyncio.Semaphore
) -> str:
    async with sem:
        resp = await client.messages.create(
            model=model,
            max_tokens=512,
            messages=[{"role": "user", "content": prompt}],
        )
        return resp.content[0].text


async def call_openai(
    client: AsyncOpenAI, model: str, prompt: str, sem: asyncio.Semaphore
) -> str:
    async with sem:
        resp = await client.chat.completions.create(
            model=model,
            max_completion_tokens=512,
            messages=[{"role": "user", "content": prompt}],
        )
        return resp.choices[0].message.content


async def review_event_with_all_models(
    prompt: str,
    anthropic_client: AsyncAnthropic,
    openai_client: AsyncOpenAI,
    sem: asyncio.Semaphore,
) -> dict[str, dict]:
    tasks = {}
    for name, cfg in MODELS.items():
        if cfg["provider"] == "anthropic":
            tasks[name] = call_anthropic(anthropic_client, cfg["model"], prompt, sem)
        else:
            tasks[name] = call_openai(openai_client, cfg["model"], prompt, sem)

    results = await asyncio.gather(*tasks.values(), return_exceptions=True)

    model_results = {}
    for name, result in zip(tasks.keys(), results):
        if isinstance(result, Exception):
            model_results[name] = {"error": str(result), "raw": None}
        else:
            parsed = _extract_json(result)
            if parsed:
                model_results[name] = parsed
            else:
                model_results[name] = {"error": "json_parse_failed", "raw": result}
    return model_results


def print_summary(results: list[dict]) -> None:
    print("\n" + "=" * 80)
    print("COMPARISON SUMMARY")
    print("=" * 80)

    model_stats: dict[str, dict] = {}
    for name in MODELS:
        model_stats[name] = {
            "total_issues": 0,
            "quality_scores": [],
            "issue_types": {},
            "errors": 0,
            "high_severity": 0,
        }

    for r in results:
        for name, review in r["reviews"].items():
            stats = model_stats[name]
            if "error" in review and review["error"] not in (None,):
                stats["errors"] += 1
                continue
            issues = review.get("issues", [])
            stats["total_issues"] += len(issues)
            q = review.get("overall_quality")
            if q is not None:
                stats["quality_scores"].append(q)
            for issue in issues:
                t = issue.get("type", "OTHER")
                stats["issue_types"][t] = stats["issue_types"].get(t, 0) + 1
                if issue.get("severity") == "high":
                    stats["high_severity"] += 1

    n_events = len(results)
    print(f"\nEvents reviewed: {n_events}")
    print(f"{'Model':<22} {'Avg Quality':>11} {'Issues':>7} {'High Sev':>9} {'Errors':>7}")
    print("-" * 60)
    for name in MODELS:
        s = model_stats[name]
        scores = s["quality_scores"]
        avg_q = f"{sum(scores) / len(scores):.2f}" if scores else "N/A"
        print(
            f"{name:<22} {avg_q:>11} {s['total_issues']:>7} "
            f"{s['high_severity']:>9} {s['errors']:>7}"
        )

    print("\nIssue type breakdown:")
    all_types = sorted(
        {t for s in model_stats.values() for t in s["issue_types"]},
    )
    if all_types:
        header = f"  {'Type':<22}" + "".join(f" {n[:16]:>16}" for n in MODELS)
        print(header)
        print("  " + "-" * (22 + 16 * len(MODELS)))
        for t in all_types:
            row = f"  {t:<22}"
            for name in MODELS:
                count = model_stats[name]["issue_types"].get(t, 0)
                row += f" {count:>16}"
            print(row)

    # Events where models disagree on quality
    disagreements = []
    for r in results:
        scores = {}
        for name, review in r["reviews"].items():
            q = review.get("overall_quality")
            if q is not None:
                scores[name] = q
        if scores:
            vals = list(scores.values())
            if max(vals) - min(vals) >= 3:
                disagreements.append((r["title"][:60], scores))

    if disagreements:
        print(f"\nHigh disagreement events (quality spread >= 3):")
        for title, scores in disagreements[:10]:
            score_str = ", ".join(f"{k[:8]}={v}" for k, v in scores.items())
            print(f"  {title} | {score_str}")

    print()


async def retry_errors():
    """Re-run only the models that had errors, keeping successful results."""
    with open(OUTPUT_FILE) as f:
        existing = json.load(f)

    anthropic_client = AsyncAnthropic()
    openai_client = AsyncOpenAI()
    sem = asyncio.Semaphore(CONCURRENCY_LIMIT)

    retry_count = 0
    t0 = time.time()
    for i, entry in enumerate(existing):
        models_to_retry = {
            name: cfg for name, cfg in MODELS.items()
            if name in entry["reviews"] and "error" in entry["reviews"][name]
            and entry["reviews"][name]["error"] not in (None,)
        }
        if not models_to_retry:
            continue

        prompt = entry["prompt"]
        print(f"  [{i + 1}/{len(existing)}] Retrying {list(models_to_retry.keys())} | {entry['title'][:50]}")

        tasks = {}
        for name, cfg in models_to_retry.items():
            if cfg["provider"] == "anthropic":
                tasks[name] = call_anthropic(anthropic_client, cfg["model"], prompt, sem)
            else:
                tasks[name] = call_openai(openai_client, cfg["model"], prompt, sem)

        results = await asyncio.gather(*tasks.values(), return_exceptions=True)
        for name, result in zip(tasks.keys(), results):
            retry_count += 1
            if isinstance(result, Exception):
                entry["reviews"][name] = {"error": str(result), "raw": None}
            else:
                parsed = _extract_json(result)
                if parsed:
                    entry["reviews"][name] = parsed
                else:
                    entry["reviews"][name] = {"error": "json_parse_failed", "raw": result}

    elapsed = time.time() - t0
    print(f"\nRetried {retry_count} calls in {elapsed:.1f}s")

    with open(OUTPUT_FILE, "w") as f:
        json.dump(existing, f, indent=2, default=str)
    print(f"Updated results saved to {OUTPUT_FILE}")

    print_summary(existing)


async def main():
    retry_mode = "--retry-errors" in sys.argv

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ERROR: ANTHROPIC_API_KEY not set", file=sys.stderr)
        sys.exit(1)
    if not os.environ.get("OPENAI_API_KEY"):
        print("ERROR: OPENAI_API_KEY not set", file=sys.stderr)
        sys.exit(1)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    if retry_mode:
        print("Retrying failed models from previous run...")
        await retry_errors()
        return

    anthropic_client = AsyncAnthropic()
    openai_client = AsyncOpenAI()
    sem = asyncio.Semaphore(CONCURRENCY_LIMIT)

    print(f"Fetching last {EVENT_LIMIT} feed events from {API_BASE}...")
    async with httpx.AsyncClient() as http:
        events = await fetch_feed_events(http, EVENT_LIMIT)
        print(f"Got {len(events)} events. Fetching paper details...")

        payloads = []
        for event in events:
            detail = await fetch_paper_detail(http, event["id"])
            prompt = build_review_payload(event, detail)
            if prompt is None:
                print(f"  Skipping event {event['event_id']} (payload too large)")
                continue
            payloads.append({
                "event": event,
                "detail": detail,
                "prompt": prompt,
            })

    print(f"\n{len(payloads)} events after filtering. Sending to {len(MODELS)} models...")
    print(f"Total API calls: ~{len(payloads) * len(MODELS)}")

    results = []
    t0 = time.time()
    for i, p in enumerate(payloads):
        event = p["event"]
        print(f"  [{i + 1}/{len(payloads)}] {event['event_type']:15s} | {event.get('title', '')[:55]}")

        reviews = await review_event_with_all_models(
            p["prompt"], anthropic_client, openai_client, sem,
        )
        results.append({
            "event_id": event["event_id"],
            "paper_id": event["id"],
            "title": event.get("title", ""),
            "event_type": event["event_type"],
            "status": event.get("status"),
            "venue": event.get("venue"),
            "authors": _format_authors(event.get("authors", [])),
            "prompt": p["prompt"],
            "reviews": reviews,
        })

    elapsed = time.time() - t0
    print(f"\nDone in {elapsed:.1f}s")

    with open(OUTPUT_FILE, "w") as f:
        json.dump(results, f, indent=2, default=str)
    print(f"Results saved to {OUTPUT_FILE}")

    print_summary(results)


if __name__ == "__main__":
    asyncio.run(main())
