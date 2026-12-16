"""Count stored venues that the site shows with a journal abbreviation written out.

Read-only. The site never shows "JOLE" or "ReStud": the API passes every venue
through ``backend.database.journal_names.display_venue`` and the journal filter
treats a full name and its abbreviations as one journal, so nothing stored has
to change. This report lists, per journal and abbreviation, how many rows of
``papers.venue``, ``feed_events.event_venue`` and ``paper_snapshots.venue`` are
displayed differently from how they are stored, with examples.

There is deliberately no --apply: extraction keeps writing the venue as the
researcher's page spells it, so rewriting stored venues would be undone (and
show up as venue changes) on the next extraction of each page.

    poetry run python scripts/report_journal_abbreviations.py
    poetry run python scripts/report_journal_abbreviations.py --examples 5

In production:

    docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T api \\
        python scripts/report_journal_abbreviations.py
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from backend.database.journal_names import display_venue, full_name_for  # noqa: E402
from backend.database.top_presets import journal_key  # noqa: E402

SOURCES = (
    ("papers", "SELECT venue AS v, COUNT(*) AS n FROM papers "
               "WHERE venue IS NOT NULL AND venue <> '' GROUP BY venue"),
    ("feed_events", "SELECT event_venue AS v, COUNT(*) AS n FROM feed_events "
                    "WHERE event_venue IS NOT NULL AND event_venue <> '' GROUP BY event_venue"),
    ("paper_snapshots", "SELECT venue AS v, COUNT(*) AS n FROM paper_snapshots "
                        "WHERE venue IS NOT NULL AND venue <> '' GROUP BY venue"),
)


def summarize(rows_by_source: dict[str, list[tuple[str, int]]]) -> dict:
    """{(full title, journal key as stored): {source: rows}} plus examples, for changed venues."""
    counts: dict[tuple[str, str], Counter] = defaultdict(Counter)
    examples: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for source, rows in rows_by_source.items():
        for venue, n in rows:
            shown = display_venue(venue)
            if shown == venue:
                continue
            for stored_part, shown_part in zip(venue.split(";"), shown.split(";")):
                if stored_part == shown_part:
                    continue
                group = (full_name_for(stored_part) or shown_part.strip(), journal_key(stored_part))
                counts[group][source] += n
                if len(examples[group]) < 20 and (venue, shown) not in examples[group]:
                    examples[group].append((venue, shown))
    return {"counts": counts, "examples": examples}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--examples", type=int, default=2, help="examples per abbreviation")
    args = parser.parse_args(argv)

    from backend.database.connection import fetch_all

    rows_by_source = {
        source: [(row["v"], int(row["n"])) for row in fetch_all(query)]
        for source, query in SOURCES
    }
    result = summarize(rows_by_source)
    counts, examples = result["counts"], result["examples"]

    names = [s for s, _ in SOURCES]
    print(f"{'written as':<34} {'shown as':<52} " + " ".join(f"{s:>15}" for s in names))
    for group in sorted(counts, key=lambda g: -sum(counts[g].values())):
        shown, written = group
        print(f"{written[:34]:<34} {shown[:52]:<52} "
              + " ".join(f"{counts[group][s]:>15}" for s in names))
        for stored, display in examples[group][:args.examples]:
            print(f"    {stored!r} -> {display!r}")
    totals = Counter()
    for sources in counts.values():
        totals.update(sources)
    print("\nRows shown with a full name instead of the stored abbreviation: "
          + ", ".join(f"{s} {totals[s]}" for s in names))
    print("Dry run only: nothing was written (see the module docstring).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
