"""Prune html_snapshots rows that extraction no longer needs, for every page.

Extraction prunes a page's history whenever it extracts the page
(backend.pipeline.page_history.prune_page_history): it keeps the newest two
snapshots, which the new_paper guard counts, and every snapshot seen in the
last 30 days. Pages that do not change again keep their older rows, which
before page history were raw HTML (about 24 KB each compressed). This sweep
applies the same rule once to every page that is not waiting for extraction.

Waiting pages (never extracted, or changed since), inactive ones included
because rechecks can reactivate them, are left alone: their extraction still
compares with the version first fetched or the one last extracted, which can
be older than the rule keeps. It prunes them itself afterwards.

Run scripts/backfill_first_seen_events.py first: it reads the versions this
deletes. Deleted rows are not recoverable except from the nightly backup;
InnoDB reuses the space for new rows (the file does not shrink), and
backups shrink at once.

Dry run by default (counts from the index only; --bytes also sums the sizes,
which reads every row). --apply deletes, one page at a time.

    poetry run python scripts/prune_page_history.py [--bytes]
    poetry run python scripts/prune_page_history.py --apply
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from backend.pipeline.page_history import KEEP_DAYS, KEEP_SNAPSHOTS  # noqa: E402

_RANKED = f"""(SELECT id, url_id, snapshot_at,
                 ROW_NUMBER() OVER (PARTITION BY url_id ORDER BY snapshot_at DESC, id DESC) AS rn
          FROM html_snapshots) ranked"""
# <=> is NULL-safe equality: never extracted (NULL) counts as waiting.
_PRUNABLE = f"""ranked.rn > {KEEP_SNAPSHOTS} AND ranked.snapshot_at < %s
                AND EXISTS (SELECT 1 FROM html_content hc WHERE hc.url_id = ranked.url_id
                            AND hc.content_hash IS NOT NULL
                            AND hc.extracted_hash <=> hc.content_hash)"""


def prunable(cutoff: datetime, with_bytes: bool) -> list[dict]:
    """Extracted pages with prunable rows: url_id, n (and bytes). The count reads indexes only."""
    from backend.database import fetch_all
    if with_bytes:
        sql = f"""SELECT ranked.url_id, COUNT(*) AS n,
                         SUM(OCTET_LENGTH(hs.raw_html_compressed)
                             + COALESCE(OCTET_LENGTH(hs.text_compressed), 0)) AS bytes
                  FROM {_RANKED} JOIN html_snapshots hs ON hs.id = ranked.id
                  WHERE {_PRUNABLE} GROUP BY ranked.url_id"""
    else:
        sql = f"SELECT ranked.url_id, COUNT(*) AS n FROM {_RANKED} WHERE {_PRUNABLE} GROUP BY ranked.url_id"
    return fetch_all(sql, (cutoff,))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="delete the rows")
    parser.add_argument("--bytes", action="store_true", help="also sum their sizes (reads every row)")
    parser.add_argument("--pause", type=float, default=0.05, help="seconds between pages with --apply")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=KEEP_DAYS)).replace(tzinfo=None)
    pages = prunable(cutoff, args.bytes)
    rows = sum(p["n"] for p in pages)
    size = f", {sum(int(p['bytes'] or 0) for p in pages) / 1048576:.0f} MB" if args.bytes else ""
    print(f"{rows} snapshots on {len(pages)} pages are prunable (older than {cutoff:%Y-%m-%d}, "
          f"beyond the newest {KEEP_SNAPSHOTS}, pages waiting for extraction left out){size}")
    if not args.apply:
        print("Dry run — pass --apply to delete them.")
        return 0
    from backend.pipeline.page_history import prune_page_history
    deleted = 0
    for n, page in enumerate(pages, 1):
        deleted += prune_page_history(page["url_id"], now=now)
        if n % 500 == 0:
            print(f"  {n}/{len(pages)} pages, {deleted} rows deleted")
        time.sleep(args.pause)
    print(f"Deleted {deleted} snapshots.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
