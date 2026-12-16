"""Announce papers added while pages waited for their first extraction (15–16 Dec 2026 batch).

On 15–16 Dec 2026 a one-off batch (scripts/openai_batch_extract.py, #375)
read ~11,300 never-extracted pages for the first time. A first extraction
was all baseline: every paper it saved became a silent seed, including
papers researchers added while their page waited weeks in the queue. The
pipeline now compares a first extraction with the version of the page first
fetched (backend.pipeline.page_history); this script applies the same rule
to that batch, from the earlier versions still in html_snapshots.

A paper gets a new_paper event when
  - the window's extraction created it as a seed from this page (papers.source_url),
  - the page had no paper before the window (it was a first extraction),
  - the page has an archived version from before that extraction, and the
    version first fetched did not list the title while a later one (or the
    extracted one) does, under page_history's guards (the first version lists
    at least 3 and 2/3 of the page's titles; at most 10 late titles a page),
  - it passes publication_rules.new_paper_suppression_reason as a new
    non-seed paper, judged at the time its title appeared, and it is not
    listed as published (as the pipeline).
Each event is dated when the first version listing the title was fetched
(older snapshots record only when a version was last seen: then the last
sighting of the version before it, within a scrape interval). recorded_at is
the insert time, so the next weekly digest includes them. The paper's
is_seed flag is cleared, as the pipeline saves late titles.

Run it before the archived versions are pruned: extraction prunes a page's
snapshots older than 30 days (but the newest two) whenever it extracts the
page again (page_history.prune_page_history).

Dry run by default. --apply inserts the events, clears is_seed and writes each
to the --backup JSONL file (required, must not exist); --undo FILE deletes
exactly those events and restores is_seed (dry run unless --apply).

    poetry run python scripts/backfill_first_seen_events.py
    poetry run python scripts/backfill_first_seen_events.py --apply --backup /backups/first-seen-events.jsonl
    poetry run python scripts/backfill_first_seen_events.py --undo /backups/first-seen-events.jsonl --apply

In production, mount /backups into a one-off container:
    docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm -v /backups:/backups api \\
        python scripts/backfill_first_seen_events.py --apply --backup /backups/first-seen-events.jsonl
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from backend.pipeline.page_history import PageHistory, PageVersion, page_version  # noqa: E402
from backend.publication_rules import new_paper_suppression_reason  # noqa: E402

DEFAULT_SINCE = datetime(2026, 12, 15)
DEFAULT_UNTIL = datetime(2026, 12, 17)


def _naive(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def plan_page(url: str, versions: list[PageVersion], current: PageVersion | None,
              page_titles: list[str], seeds: list[dict], extracted_at: datetime) -> list[dict]:
    """The new_paper events of one page.

    versions: archived versions last seen before the extraction, oldest
    first; current: the version that extraction read. page_titles: every
    title that extraction saw on the page; seeds: the papers it created
    (id, title, status, year, discovered_at, announced).
    """
    if not versions or current is None:
        return []
    late = PageHistory(versions, current, fallback_date=extracted_at.replace(tzinfo=timezone.utc)
                       ).late_titles(page_titles, url=url)
    if not late:
        return []
    planned = []
    for paper in seeds:
        if paper["title"] not in late or not paper["status"] or paper["status"] == "published":
            continue
        appeared = late.appeared_at(paper["title"], extracted_at.replace(tzinfo=timezone.utc))
        reason = new_paper_suppression_reason(
            is_new=True, is_seed=False, discovered_at=paper["discovered_at"], year=paper["year"],
            already_announced=paper["announced"], event_at=appeared)
        if reason:
            continue
        planned.append({"paper_id": paper["id"], "url": url, "status": paper["status"],
                        "created_at": _naive(appeared), "title": (paper["title"] or "")[:80]})
    return planned


def load_and_plan(since: datetime, until: datetime, limit: int | None = None) -> tuple[list[dict], dict]:
    from backend.database import fetch_all, fetch_one
    from backend.pipeline.page_history import load_versions

    stats = defaultdict(int)
    rows = fetch_all(
        """SELECT pu.url, p.id, p.title, p.status, p.year, p.is_seed, p.discovered_at, p.source_url,
                  EXISTS(SELECT 1 FROM feed_events fe WHERE fe.paper_id = p.id
                         AND fe.event_type = 'new_paper') AS announced
           FROM paper_urls pu JOIN papers p ON p.id = pu.paper_id
           WHERE pu.discovered_at >= %s AND pu.discovered_at < %s""",
        (since, until),
    )
    pages: dict[str, dict] = defaultdict(lambda: {"titles": [], "seeds": []})
    for r in rows:
        page = pages[r["url"]]
        page["titles"].append(r["title"])
        if (r["is_seed"] and r["source_url"] == r["url"] and r["discovered_at"]
                and since <= r["discovered_at"] < until):
            page["seeds"].append({"id": r["id"], "title": r["title"], "status": r["status"],
                                  "year": r["year"], "discovered_at": r["discovered_at"],
                                  "announced": bool(r["announced"])})
    pages = {url: page for url, page in pages.items() if page["seeds"]}
    stats["pages_with_seeds"] = len(pages)
    seen_before = {r["url"] for r in fetch_all(
        "SELECT DISTINCT url FROM paper_urls WHERE discovered_at < %s", (since,))}
    url_ids = {r["url"]: r["id"] for r in fetch_all("SELECT id, url FROM researcher_urls")}

    planned: list[dict] = []
    for n, (url, page) in enumerate(sorted(pages.items())):
        if limit is not None and n >= limit:
            break
        if url in seen_before:
            stats["extracted_before"] += 1
            continue
        url_id = url_ids.get(url)
        if url_id is None:
            stats["url_gone"] += 1
            continue
        extracted_at = min(s["discovered_at"] for s in page["seeds"])
        stamp = extracted_at.replace(tzinfo=timezone.utc)
        versions = load_versions(url_id)
        before = [v for v in versions if v.last_seen_at and v.last_seen_at < stamp]
        after = [v for v in versions if not (v.last_seen_at and v.last_seen_at < stamp)]
        if not before:
            stats["no_history"] += 1
            continue
        if after:
            current = after[0]
        else:
            row = fetch_one("SELECT content, content_changed_at FROM html_content WHERE url_id = %s",
                            (url_id,))
            current = page_version(row["content"], row.get("content_changed_at")) if row and row["content"] else None
        events = plan_page(url, before, current, page["titles"], page["seeds"], extracted_at)
        stats["pages_with_history"] += 1
        if events:
            stats["pages_with_events"] += 1
        planned += events
    return planned, dict(stats)


def insert_events(planned: list[dict], backup: Path, run_id: str) -> list[int]:
    from backend.database import get_connection

    ids = []
    with get_connection() as conn:
        cur = conn.cursor()
        try:
            for ev in planned:
                cur.execute("UPDATE papers SET is_seed = FALSE WHERE id = %s AND is_seed", (ev["paper_id"],))
                cleared = cur.rowcount == 1
                cur.execute(
                    """INSERT INTO feed_events
                       (paper_id, event_type, new_status, created_at, event_venue, event_source_url,
                        event_metadata_captured, first_seen_baseline)
                       SELECT %s, 'new_paper', %s, %s, venue, %s, TRUE, TRUE FROM papers WHERE id = %s""",
                    (ev["paper_id"], ev["status"], ev["created_at"], ev["url"], ev["paper_id"]),
                )
                event_id = cur.lastrowid
                conn.commit()
                ids.append(event_id)
                with backup.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"run": run_id, "event_id": event_id, "paper_id": ev["paper_id"],
                                         "cleared_is_seed": cleared,
                                         "created_at": ev["created_at"].isoformat(sep=" ")}) + "\n")
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
    return ids


def undo(backup: Path, apply: bool) -> int:
    """Delete the events a backup file lists and restore is_seed, if they are still the ones inserted."""
    from backend.database import get_connection

    entries = [json.loads(line) for line in backup.read_text(encoding="utf-8").splitlines() if line.strip()]
    done = 0
    with get_connection() as conn:
        cur = conn.cursor()
        for e in entries:
            cur.execute(
                """SELECT id FROM feed_events WHERE id = %s AND paper_id = %s AND event_type = 'new_paper'
                   AND first_seen_baseline AND created_at = %s""",
                (e["event_id"], e["paper_id"], e["created_at"]),
            )
            if cur.fetchone() is None:
                print(f"  event {e['event_id']} not found or changed; left alone")
                continue
            if apply:
                cur.execute("DELETE FROM feed_events WHERE id = %s", (e["event_id"],))
                if e.get("cleared_is_seed"):
                    cur.execute("UPDATE papers SET is_seed = TRUE WHERE id = %s", (e["paper_id"],))
            done += 1
        if apply:
            conn.commit()
        cur.close()
    verb = "Deleted" if apply else "Would delete"
    print(f"{verb} {done} of {len(entries)} events listed in {backup} (and restore is_seed).")
    return done


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--since", type=datetime.fromisoformat, default=DEFAULT_SINCE,
                        help="UTC start of the first extractions' window (default 2026-12-15)")
    parser.add_argument("--until", type=datetime.fromisoformat, default=DEFAULT_UNTIL,
                        help="UTC end of the window, exclusive (default 2026-12-17)")
    parser.add_argument("--apply", action="store_true", help="insert the events (or, with --undo, delete them)")
    parser.add_argument("--backup", type=Path, help="new JSONL file recording inserted events (required with --apply)")
    parser.add_argument("--undo", type=Path, metavar="FILE", help="delete the events listed in a backup file")
    parser.add_argument("--limit", type=int, help="look at the first N pages only")
    parser.add_argument("--samples", type=int, default=50, help="events to list in the report")
    args = parser.parse_args(argv)

    if args.undo:
        undo(args.undo, args.apply)
        return 0
    if args.apply and not args.backup:
        parser.error("--apply needs --backup FILE")
    if args.apply and args.backup.exists():
        parser.error(f"{args.backup} exists: give a new file per run")

    since, until = _naive(args.since), _naive(args.until)
    planned, stats = load_and_plan(since, until, args.limit)
    print(f"First extractions {since:%Y-%m-%d %H:%M} – {until:%Y-%m-%d %H:%M} UTC: "
          + ", ".join(f"{k} {v}" for k, v in sorted(stats.items())))
    print(f"{len(planned)} new_paper events for papers added after the page was first fetched")
    for ev in sorted(planned, key=lambda e: e["created_at"], reverse=True)[:args.samples]:
        print(f"  paper {ev['paper_id']} {ev['created_at']:%Y-%m-%d %H:%M} {ev['status']} | {ev['title']}"
              f" | {ev['url']}")
    if not planned:
        return 0
    if not args.apply:
        print("\nDry run — pass --apply --backup FILE to insert these events.")
        return 0
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ids = insert_events(planned, args.backup, run_id)
    print(f"\nInserted {len(ids)} events (run {run_id}); recorded in {args.backup}.")
    print(f"Undo with: python scripts/backfill_first_seen_events.py --undo {args.backup} --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
