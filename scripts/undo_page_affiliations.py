"""Undo affiliation and job-title changes taken from researchers' homepages.

``backend.pipeline.page_affiliation`` appends every change it makes to
``researcher_affiliation_changes`` (values before and after). This restores
the values before, newest change first, one change per researcher per run:

* the affiliation goes back only while the stored value still equals the one
  the homepage wrote, and the job title likewise, so a later edit from
  another source is never overwritten (reported as ``drifted``);
* restoring goes through ``append_researcher_snapshot``, so the profile
  history records it and ``institution_id`` follows the restored text;
* the change row is closed (``undone_at``, ``undo_outcome`` 'restored'); a
  drifted row is closed too (``undo_outcome`` 'drifted'), so it never blocks
  the older changes; running again undoes the next older change, if any.

Turn ``PAGE_AFFILIATION_ENABLED`` off first if the homepage values should not
come back: the next read of a changed page would set them again.

    # Dry run (default): what would be restored
    python scripts/undo_page_affiliations.py [--since 2026-12-20] [--ids 12,34]
    # Restore
    python scripts/undo_page_affiliations.py --apply [--since ...] [--ids ...]
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.database import execute_query, fetch_all  # noqa: E402
from backend.database.snapshots import append_researcher_snapshot  # noqa: E402

RESTORE = "restore"
DRIFTED = "drifted"


def latest_changes(since: datetime | None = None, ids: list[int] | None = None) -> list[dict]:
    """The newest change not yet undone for each researcher, with the stored profile."""
    where, params = ["c.undone_at IS NULL"], []
    if since is not None:
        where.append("c.changed_at >= %s")
        params.append(since)
    if ids:
        where.append(f"c.researcher_id IN ({', '.join(['%s'] * len(ids))})")
        params.extend(ids)
    return fetch_all(
        f"""SELECT c.id, c.researcher_id, c.previous_affiliation, c.new_affiliation,
                   c.previous_position, c.new_position, c.changed_at,
                   r.affiliation, r.position, r.description
            FROM researcher_affiliation_changes c
            JOIN researchers r ON r.id = c.researcher_id
            WHERE {' AND '.join(where)}
              AND c.id = (SELECT MAX(c2.id) FROM researcher_affiliation_changes c2
                          WHERE c2.researcher_id = c.researcher_id AND c2.undone_at IS NULL)
            ORDER BY c.researcher_id""",
        tuple(params),
    )


def plan(row: dict) -> dict:
    """What undoing one change does: the values to write, or drifted."""
    affiliation_back = row["affiliation"] == row["new_affiliation"] and \
        row["previous_affiliation"] != row["new_affiliation"]
    position_back = row["position"] == row["new_position"] and \
        row["previous_position"] != row["new_position"]
    return {
        "action": RESTORE if affiliation_back or position_back else DRIFTED,
        "affiliation": row["previous_affiliation"] if affiliation_back else row["affiliation"],
        "position": row["previous_position"] if position_back else row["position"],
    }


def run(*, apply: bool, since: datetime | None = None, ids: list[int] | None = None,
        out=print) -> Counter:
    counts: Counter = Counter()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for row in latest_changes(since, ids):
        step = plan(row)
        counts[step["action"]] += 1
        out(f"[{row['researcher_id']}] {step['action']:8} affiliation {row['affiliation']!r} -> "
            f"{step['affiliation']!r}; position {row['position']!r} -> {step['position']!r}")
        if not apply:
            continue
        if step["action"] == RESTORE:
            append_researcher_snapshot(row["researcher_id"], step["position"], step["affiliation"],
                                       row["description"], source_url=None)
            counts["restored"] += 1
        execute_query("UPDATE researcher_affiliation_changes SET undone_at = %s, undo_outcome = %s "
                      "WHERE id = %s",
                      (now, "restored" if step["action"] == RESTORE else DRIFTED, row["id"]))
    return counts


def _ids(value: str) -> list[int]:
    return [int(v) for v in value.split(",") if v.strip()]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--since", type=datetime.fromisoformat, help="only changes made at or after this time (UTC)")
    parser.add_argument("--ids", type=_ids, help="only these researcher ids (comma-separated)")
    args = parser.parse_args(argv)
    counts = run(apply=args.apply, since=args.since, ids=args.ids)
    print(("Applied" if args.apply else "Dry run") + f": {dict(counts)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
