"""Correct researcher affiliations the RePEc import took from the wrong workplace.

The April 2026 RePEc import stored the first ``Workplace-Name`` of each person
record and ignored the shares RePEc keeps, so fellows of an institute got the
institute as their affiliation ("(10%) DIW Berlin, (90%) NTNU" became DIW).
This re-reads each researcher's IDEAS profile and picks the main workplace
with ``backend.enrichment.affiliation.choose_primary``: largest share, a tie
decided by the researcher's own homepage domain, else no change.

Three steps; only ``apply`` and ``undo`` with ``--apply`` write.

    # 1. Scan (reads the DB, fetches IDEAS at 2 s per request; resumable):
    python scripts/repair_affiliations.py scan --state /backups/affiliations-scan.jsonl
    # 2. Review: counts and every change, before -> after
    python scripts/repair_affiliations.py report --state /backups/affiliations-scan.jsonl
    # 3. Apply the "change" rows (dry run without --apply):
    python scripts/repair_affiliations.py apply --state /backups/affiliations-scan.jsonl \
        --apply --backup /backups/affiliations-backup.jsonl
    # Undo:
    python scripts/repair_affiliations.py undo --backup /backups/affiliations-backup.jsonl --apply

Scope: visible researchers with an affiliation and a ``personal`` URL (the
page type the RePEc import used); ``--all-tracked`` adds every researcher
with a URL. A profile counts only when its name matches and either its
registered homepage is one of the researcher's URLs or the stored
affiliation is one of its workplaces. A value is replaced only when it is
itself one of the profile's workplaces but not the main one (the import's
signature); a stored value the profile does not list came from elsewhere or
predates a move and is reported as ``kept_other_source``, never replaced
(a homepage-confirmed profile is the researcher's, not proof that RePEc is
more current than that value). Apply and undo set ``institution_id`` with the
affiliation (#354); undo recomputes it from the restored text rather than
restoring ``institution_id_before`` from the backup.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.database.identity import same_person  # noqa: E402
from backend.database.institutions import cursor_institution_id  # noqa: E402
from backend.discovery.mining_policy import norm_name, url_key  # noqa: E402
from backend.discovery.registry_sources import (  # noqa: E402
    IDEAS_HOST, parse_ideas_author, parse_ideas_index,
)
from backend.enrichment.affiliation import (  # noqa: E402
    choose_primary, listed_on, parse_ideas_affiliations, same_institution,
)

def homepage_affiliation_ids(researcher_ids) -> set[int]:
    """Researchers whose stored affiliation their own homepage states."""
    from backend.pipeline.page_affiliation import homepage_affiliation_ids as from_checks
    return from_checks(researcher_ids)


MAX_CANDIDATES = 3
CHANGE = "change"
# Page types that are the researcher's own homepage; only these break ties
# (research/publication subpages and institute profiles say less).
OWN_PAGE_TYPES = {"personal", "home"}


def letter_of(last_name: str) -> str | None:
    key = norm_name(last_name)
    return key[0] if key and "a" <= key[0] <= "z" else None


def index_url(letter: str) -> str:
    return f"https://{IDEAS_HOST}/i/e{letter}.html"


def build_index(entries: list[dict]) -> dict[str, list[dict]]:
    """IDEAS index entries by normalized surname."""
    by_last = defaultdict(list)
    for entry in entries:
        by_last[norm_name(entry["last_name"])].append(entry)
    return by_last


def name_candidates(person: dict, by_last: dict[str, list[dict]]) -> list[dict]:
    return [e for e in by_last.get(norm_name(person["last_name"]), [])
            if same_person(person["first_name"], person["last_name"], e["first_name"], e["last_name"])]


def _keys(urls) -> set:
    return {k for k in (url_key(u) for u in urls if u) if k}


def confirmation(person: dict, urls: list[str], author: dict, workplaces) -> str | None:
    """Why this IDEAS profile is this researcher's, or None."""
    if not author.get("last_name") or not same_person(
            person["first_name"], person["last_name"], author["first_name"], author["last_name"]):
        return None
    if author.get("homepage") and url_key(author["homepage"]) in _keys(urls):
        return "homepage"
    stored = person.get("affiliation")
    if stored and any(same_institution(stored, line) for w in workplaces for line in w.lines):
        return "affiliation"
    return None


def decide(person: dict, own_pages: list[str], profile_url: str, author: dict, workplaces,
           confirmed_by: str) -> dict:
    """The state-file row for a researcher with a confirmed IDEAS profile."""
    homepages = list(own_pages) + ([author["homepage"]] if author.get("homepage") else [])
    choice = choose_primary(workplaces, homepages)
    before = person.get("affiliation")
    # A unit of the main workplace (its school or department) is already right.
    main = [w for w in workplaces if same_institution(w.label, choice.label)]
    if choice.label is None:
        outcome = "no_workplace" if not workplaces else "tie"
    elif same_institution(before, choice.label) or listed_on(before, main):
        outcome = "unchanged"
    elif listed_on(before, workplaces):
        outcome = CHANGE
    else:
        outcome = "kept_other_source"
    return {
        "id": person["id"], "name": f"{person['first_name']} {person['last_name']}",
        "before": before, "after": choice.label if outcome == CHANGE else before,
        "outcome": outcome, "reason": choice.reason, "confirmed_by": confirmed_by,
        "ideas_url": profile_url,
        "workplaces": [{"label": w.label, "share": w.share, "homepage": w.homepage} for w in workplaces],
    }


def skipped(person: dict, outcome: str, **extra) -> dict:
    return {"id": person["id"], "name": f"{person['first_name']} {person['last_name']}",
            "before": person.get("affiliation"), "after": person.get("affiliation"),
            "outcome": outcome, **extra}


def resolve(person: dict, urls: list[str], by_last: dict, fetch, own_pages: list[str] | None = None) -> dict:
    """Find, confirm and evaluate one researcher's IDEAS profile.

    ``urls``: every tracked URL (confirms a profile's registered homepage);
    ``own_pages``: the researcher's homepages (break ties), default ``urls``.
    """
    candidates = name_candidates(person, by_last)
    if not candidates:
        return skipped(person, "no_profile")
    if len(candidates) > MAX_CANDIDATES:
        return skipped(person, "ambiguous_name", candidates=len(candidates))
    confirmed = []
    for entry in candidates:
        page = fetch(entry["url"])
        if page.get("status") != 200 or not page.get("html"):
            return skipped(person, "fetch_error", ideas_url=entry["url"],
                           error=str(page.get("error") or page.get("status")))
        author = parse_ideas_author(page["html"], page["url"]) or {}
        workplaces = parse_ideas_affiliations(page["html"], page["url"])
        why = confirmation(person, urls, author, workplaces)
        if why:
            confirmed.append((page["url"], author, workplaces, why))
    if len(confirmed) != 1:
        return skipped(person, "unconfirmed" if not confirmed else "ambiguous_profile",
                       candidates=len(candidates))
    return decide(person, urls if own_pages is None else own_pages, *confirmed[0])


# ---------------------------------------------------------------- DB access

def load_people(all_tracked: bool, ids: list[int] | None) -> list[dict]:
    from backend.database import fetch_all
    page_filter = "" if all_tracked else " AND u.page_type = 'personal'"
    sql = ("SELECT r.id, r.first_name, r.last_name, r.affiliation FROM researchers r "
           "WHERE r.hidden = FALSE AND r.affiliation IS NOT NULL AND r.affiliation <> '' "
           f"AND EXISTS (SELECT 1 FROM researcher_urls u WHERE u.researcher_id = r.id{page_filter})")
    params: list = []
    if ids:
        sql += f" AND r.id IN ({','.join(['%s'] * len(ids))})"
        params = list(ids)
    return fetch_all(sql + " ORDER BY r.id", params)


def load_urls(researcher_ids: list[int]) -> tuple[dict[int, list[str]], dict[int, list[str]]]:
    """All tracked URLs, and the own-homepage ones, per researcher."""
    from backend.database import fetch_all
    urls, own = defaultdict(list), defaultdict(list)
    for start in range(0, len(researcher_ids), 1000):
        chunk = researcher_ids[start:start + 1000]
        for row in fetch_all("SELECT researcher_id, url, page_type FROM researcher_urls WHERE researcher_id IN ("
                             + ",".join(["%s"] * len(chunk)) + ")", chunk):
            urls[row["researcher_id"]].append(row["url"])
            if (row["page_type"] or "").lower() in OWN_PAGE_TYPES:
                own[row["researcher_id"]].append(row["url"])
    return urls, own


# ---------------------------------------------------------------- state files

def read_jsonl(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def append_jsonl(fh, row: dict) -> None:
    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    fh.flush()
    os.fsync(fh.fileno())


# ---------------------------------------------------------------- commands

def cmd_scan(args) -> int:
    from backend.discovery.mining_sources import BudgetExceeded, MiningFetcher
    done = {row["id"] for row in read_jsonl(args.state)}
    people = [p for p in load_people(args.all_tracked, args.ids) if p["id"] not in done]
    if args.limit:
        people = people[:args.limit]
    urls, own = load_urls([p["id"] for p in people])
    by_letter = defaultdict(list)
    for person in people:
        by_letter[letter_of(person["last_name"])].append(person)
    print(f"{len(done)} already scanned; {len(people)} to scan", flush=True)
    fetcher = MiningFetcher(max_requests=args.max_requests, max_seconds=args.max_hours * 3600,
                            host_delays={IDEAS_HOST: args.delay})
    counts = Counter()
    with open(args.state, "a", encoding="utf-8") as fh:
        try:
            for letter in sorted(by_letter, key=lambda x: x or "~"):
                group = by_letter[letter]
                if letter is None:
                    for person in group:
                        row = skipped(person, "no_profile")
                        append_jsonl(fh, row)
                        counts[row["outcome"]] += 1
                    continue
                page = fetcher.fetch(index_url(letter))
                if page.get("status") != 200 or not page.get("html"):
                    print(f"index {letter}: {page.get('error') or page.get('status')}; retry later", flush=True)
                    continue
                by_last = build_index(parse_ideas_index(page["html"], page["url"]))
                for person in group:
                    row = resolve(person, urls.get(person["id"], []), by_last, fetcher.fetch,
                                  own_pages=own.get(person["id"], []))
                    if row["outcome"] == "fetch_error":
                        counts["fetch_error"] += 1  # not recorded: retried next run
                        continue
                    row["checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    append_jsonl(fh, row)
                    counts[row["outcome"]] += 1
                    if row["outcome"] == CHANGE:
                        print(f"[{row['id']}] {row['name']}: {row['before']} -> {row['after']}", flush=True)
                print(f"letter {letter} done ({fetcher.requests} requests): {dict(counts)}", flush=True)
        except BudgetExceeded as exc:
            print(f"Stopped: {exc}. Run again to resume.", flush=True)
    print(f"Scan totals this run: {dict(counts)}")
    return 0


def cmd_report(args) -> int:
    rows = read_jsonl(args.state)
    counts = Counter(row["outcome"] for row in rows)
    print(f"{len(rows)} researchers scanned")
    for outcome, n in counts.most_common():
        print(f"  {n:6d}  {outcome}")
    shown = [row for row in rows if row["outcome"] in set(args.show)]
    for row in shown[:args.max_lines]:
        shares = ", ".join(f"{w['share'] if w['share'] is not None else '?'}% {w['label']}"
                           for w in row.get("workplaces", []))
        print(f"[{row['id']}] {row['name']} ({row['outcome']}): {row['before']} -> {row['after']}"
              + (f"   [{shares}]" if shares else ""))
    return 0


def _rows_to_apply(state_rows: list[dict], ids: list[int] | None) -> list[dict]:
    latest = {}
    for row in state_rows:
        latest[row["id"]] = row
    rows = [r for r in latest.values() if r["outcome"] == CHANGE and r.get("after")]
    if ids:
        wanted = set(ids)
        rows = [r for r in rows if r["id"] in wanted]
    return sorted(rows, key=lambda r: r["id"])


def _write(pairs: list[tuple[int, str | None, str | None]], apply: bool, backup: str | None,
           undo_of: str | None = None) -> Counter:
    """Set affiliation from ``old`` to ``new`` where it still is ``old``.

    ``institution_id`` follows the new value in the same UPDATE (#354); for
    undo that means it is recomputed from the restored text, not copied from
    the backup's ``institution_id_before``. Writes the backup line before each UPDATE, inside the same
    transaction.
    """
    counts = Counter()
    if not apply:
        from backend.database import fetch_all
        current = {}
        ids = [p[0] for p in pairs]
        for start in range(0, len(ids), 1000):
            chunk = ids[start:start + 1000]
            for row in fetch_all("SELECT id, affiliation FROM researchers WHERE id IN ("
                                 + ",".join(["%s"] * len(chunk)) + ")", chunk):
                current[row["id"]] = row["affiliation"]
        for rid, old, new in pairs:
            state = "would change" if current.get(rid, object()) == old else "drifted, skip"
            counts[state] += 1
            print(f"{state}: [{rid}] {old} -> {new}")
        return counts
    from backend.database.connection import get_connection
    with open(backup, "x", encoding="utf-8") as fh, get_connection() as conn:
        cursor = conn.cursor(dictionary=True, buffered=True)
        try:
            for rid, old, new in pairs:
                cursor.execute("SELECT affiliation, institution_id FROM researchers WHERE id = %s FOR UPDATE",
                               (rid,))
                row = cursor.fetchone()
                if row is None or row["affiliation"] != old:
                    conn.rollback()
                    counts["drifted, skipped"] += 1
                    print(f"drifted, skipped: [{rid}] now {row and row['affiliation']!r}, expected {old!r}")
                    continue
                institution_id = cursor_institution_id(cursor, new)
                append_jsonl(fh, {"id": rid, "before": old, "after": new,
                                  "institution_id_before": row.get("institution_id"),
                                  "institution_id_after": institution_id, "undo_of": undo_of,
                                  "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
                cursor.execute("UPDATE researchers SET affiliation = %s, institution_id = %s WHERE id = %s",
                               (new, institution_id, rid))
                conn.commit()
                counts["changed"] += 1
                print(f"changed: [{rid}] {old} -> {new}")
        finally:
            cursor.close()
    return counts


def cmd_apply(args) -> int:
    rows = _rows_to_apply(read_jsonl(args.state), args.ids)
    if args.apply and not args.backup:
        print("--apply needs --backup FILE (a new file)", file=sys.stderr)
        return 2
    # The researcher's own homepage outranks RePEc (backend.pipeline.page_affiliation).
    held = homepage_affiliation_ids([r["id"] for r in rows])
    for r in rows:
        if r["id"] in held:
            print(f"homepage value, skip: [{r['id']}] {r['before']} -> {r['after']}")
    counts = _write([(r["id"], r["before"], r["after"]) for r in rows if r["id"] not in held],
                    args.apply, args.backup)
    if held:
        counts["homepage value, skipped"] = len(held)
    print(f"{'Applied' if args.apply else 'Dry run'}: {dict(counts)}")
    return 0


def cmd_undo(args) -> int:
    rows = [r for r in read_jsonl(args.backup) if not r.get("undo_of")]
    if args.ids:
        rows = [r for r in rows if r["id"] in set(args.ids)]
    if args.apply and not args.undo_backup:
        args.undo_backup = args.backup + ".undo-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    counts = _write([(r["id"], r["after"], r["before"]) for r in rows], args.apply, args.undo_backup,
                    undo_of=args.backup)
    print(f"{'Undone' if args.apply else 'Dry run'}: {dict(counts)}")
    return 0


def _ids(value: str) -> list[int]:
    return [int(x) for x in value.split(",") if x.strip()]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    scan = sub.add_parser("scan", help="read IDEAS profiles and record decisions (no DB writes)")
    scan.add_argument("--state", required=True)
    scan.add_argument("--ids", type=_ids)
    scan.add_argument("--limit", type=int, default=0)
    scan.add_argument("--all-tracked", action="store_true")
    scan.add_argument("--delay", type=float, default=2.0, help="seconds between IDEAS requests")
    scan.add_argument("--max-requests", type=int, default=20000)
    scan.add_argument("--max-hours", type=float, default=14.0)
    report = sub.add_parser("report", help="counts and the proposed changes")
    report.add_argument("--state", required=True)
    report.add_argument("--show", nargs="*", default=[CHANGE, "tie", "kept_other_source"])
    report.add_argument("--max-lines", type=int, default=10**6)
    apply = sub.add_parser("apply", help="write the scan's changes (dry run without --apply)")
    apply.add_argument("--state", required=True)
    apply.add_argument("--ids", type=_ids)
    apply.add_argument("--apply", action="store_true")
    apply.add_argument("--backup")
    undo = sub.add_parser("undo", help="restore values from an apply backup")
    undo.add_argument("--backup", required=True)
    undo.add_argument("--ids", type=_ids)
    undo.add_argument("--apply", action="store_true")
    undo.add_argument("--undo-backup")
    args = parser.parse_args(argv)
    return {"scan": cmd_scan, "report": cmd_report, "apply": cmd_apply, "undo": cmd_undo}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
