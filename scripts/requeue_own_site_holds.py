"""Send own-site section candidates held in review back to the site miner.

The miner (backend.discovery.mining._verify) used to re-prove the owner of a
section found on a researcher's own tracked page with the name-heading rule,
so thousands of such known_site candidates were held in review: the tracked
home page has no full-name heading ("No verified personal homepage/profile
coverage"), or the research page's topic headings looked like a second person
("Full name found but no corroborating publication title on site", "Linked
sections need identity/content review"). OWN_SITE_SECTION_REASONS now lets
such a section through when it lists one of the researcher's own titles, but
review is terminal, so held candidates are never looked at again.

This sets those rows back to pending, so the miner verifies them again under
the current rules (nothing is approved here: each one still has to pass
_verify and approve_bundle). Only known_site rows found on the same
researcher's page (evidence.source_researcher_id = researcher_id), held for
one of REASONS, and without an identity_hold are selected.

Dry run by default. --apply needs --backup NEW_FILE (JSONL of the rows'
previous state); --researcher-ids limits a run to some researchers (e.g.
the authors behind missing top-5 articles), --limit to a number of rows.
Every re-queued row costs a verification of the hourly miner (~750 a day in
December 2026), so a full run of ~6,400 rows takes it about nine days.
--undo FILE puts rows back to review if the miner has not
verified them yet (still pending or retry). URLs the miner approved after a
re-queue are not removed by --undo.

    poetry run python scripts/requeue_own_site_holds.py [--limit N] [--researcher-ids 1249,17852]
    poetry run python scripts/requeue_own_site_holds.py --apply --backup F [--limit N]
    poetry run python scripts/requeue_own_site_holds.py --undo F [--apply]

In production (from /opt/econ-newsfeed), with a backup under /backups:

    docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm -v /backups:/backups \\
        api python scripts/requeue_own_site_holds.py --apply --backup /backups/own-site-requeue-1.jsonl
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from backend.database.connection import fetch_all, get_connection  # noqa: E402

REASONS = (
    "No verified personal homepage/profile coverage",
    "Full name found but no corroborating publication title on site",
    "Linked sections need identity/content review",
)

_SELECT = """
    SELECT id, researcher_id, url, reason, attempts, next_attempt_at, updated_at
    FROM site_mining_candidates
    WHERE source_kind = 'known_site' AND status = 'review'
      AND CAST(JSON_EXTRACT(evidence, '$.source_researcher_id') AS SIGNED) = researcher_id
      AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(evidence, '$.identity_hold')), 'false') <> 'true'
      AND ({reasons})
    ORDER BY id
"""


def held_rows(limit: int | None = None, researcher_ids: list[int] | None = None) -> list[dict]:
    sql = _SELECT.format(reasons=" OR ".join(["reason LIKE %s"] * len(REASONS)))
    params: tuple = tuple(f"{reason}%" for reason in REASONS)
    if researcher_ids:
        sql = sql.replace("ORDER BY id", "AND researcher_id IN ("
                          + ",".join(["%s"] * len(researcher_ids)) + ")\n    ORDER BY id")
        params += tuple(researcher_ids)
    if limit is not None:
        sql += " LIMIT %s"
        params += (limit,)
    return fetch_all(sql, params) or []


def _update(sql: str, params: tuple) -> int:
    """Run one UPDATE and commit; returns the number of rows changed."""
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            conn.commit()
            return cursor.rowcount
    finally:
        conn.close()


def requeue(rows: list[dict], chunk: int = 500) -> int:
    changed = 0
    ids = [r["id"] for r in rows]
    for start in range(0, len(ids), chunk):
        part = ids[start:start + chunk]
        changed += _update(
            "UPDATE site_mining_candidates SET status = 'pending', attempts = 0, "
            "next_attempt_at = UTC_TIMESTAMP() WHERE status = 'review' AND source_kind = 'known_site' "
            "AND id IN (" + ",".join(["%s"] * len(part)) + ")",
            tuple(part),
        )
    return changed


def undo(rows: list[dict]) -> int:
    changed = 0
    for row in rows:
        changed += _update(
            "UPDATE site_mining_candidates SET status = 'review', reason = %s, attempts = %s, "
            "next_attempt_at = %s WHERE id = %s AND status IN ('pending', 'retry')",
            (row["reason"], row["attempts"], row["next_attempt_at"], row["id"]),
        )
    return changed


def _reason_key(reason: str | None) -> str:
    return next((r for r in REASONS if (reason or "").startswith(r)), reason or "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="write the change")
    parser.add_argument("--backup", type=Path, help="new JSONL file for the rows' previous state")
    parser.add_argument("--undo", type=Path, help="restore rows from this backup")
    parser.add_argument("--limit", type=int, help="re-queue at most this many rows")
    parser.add_argument("--researcher-ids", type=lambda v: [int(x) for x in v.split(",") if x.strip()],
                        help="only these researchers (comma-separated ids)")
    args = parser.parse_args(argv)

    if args.undo:
        rows = [json.loads(line) for line in args.undo.read_text().splitlines() if line.strip()]
        print(f"{len(rows)} rows in {args.undo}")
        if not args.apply:
            print("Dry run: rows still pending or retry would go back to review. Add --apply.")
            return 0
        print(f"Restored {undo(rows)} rows (the rest were verified since and are left as they are)")
        return 0

    rows = held_rows(args.limit, args.researcher_ids)
    print(f"{len(rows)} own-site section candidates held in review")
    for reason, n in Counter(_reason_key(r["reason"]) for r in rows).most_common():
        print(f"  {n:6d}  {reason}")
    print(f"  {len({r['researcher_id'] for r in rows})} researchers")
    if not args.apply:
        print("Dry run. Add --apply --backup NEW_FILE to re-queue.")
        return 0
    if not args.backup:
        parser.error("--apply needs --backup NEW_FILE")
    if args.backup.exists():
        parser.error(f"{args.backup} exists; use a new file")
    with args.backup.open("w") as f:
        for row in rows:
            f.write(json.dumps(row, default=str) + "\n")
    print(f"Backed up {len(rows)} rows to {args.backup}; re-queued {requeue(rows)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
