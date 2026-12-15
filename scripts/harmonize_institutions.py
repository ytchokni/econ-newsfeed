"""Point every researcher at its canonical institution (researchers.institution_id).

Affiliation strings stay as found; this fills researchers.institution_id from
backend/institutions.py, creates the institutions rows it needs, and renames
curated institutions whose display name changed in the list. New affiliations
are resolved when they are written, so this is for existing rows and for
re-running after a change to the curated list or the rules.

Dry run by default: prints how many strings become how many institutions, the
merged clusters (canonical <= variants [researchers]) and the most common
before -> after changes. --apply needs --backup, a new file for each run;
--undo restores that run.

    poetry run python scripts/harmonize_institutions.py
    poetry run python scripts/harmonize_institutions.py --examples 300
    poetry run python scripts/harmonize_institutions.py --apply --backup institutions.jsonl
    poetry run python scripts/harmonize_institutions.py --undo institutions.jsonl          # dry run
    poetry run python scripts/harmonize_institutions.py --undo institutions.jsonl --apply

In production the api container has no volume, so mount /backups into a one-off
container and write the backup under /backups/institutions/ (owned by the
container's user, uid 999; /backups itself is root's):

    docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T api \\
      python scripts/harmonize_institutions.py                        # dry run
    docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm -v /backups:/backups \\
      api python scripts/harmonize_institutions.py --apply --backup /backups/institutions/<date>.jsonl

Idempotent: a second run finds nothing to change.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from backend.database.connection import fetch_all, get_connection  # noqa: E402
from backend.institutions import CURATED, canonical_institution  # noqa: E402

BATCH = 500


def build_plan(researchers: list[dict], institutions: list[dict]) -> dict:
    """What to create, rename and repoint. Pure: takes rows, returns the plan.

    researchers: id, affiliation, institution_id. institutions: id, name, name_key.
    """
    by_key = {row["name_key"]: row for row in institutions}
    key_of_id = {row["id"]: row["name_key"] for row in institutions}
    name_of_id = {row["id"]: row["name"] for row in institutions}

    counts = Counter(r["affiliation"] for r in researchers if r["affiliation"])
    resolved: dict[str, tuple[str, str] | None] = {}
    names: dict[str, str] = {}          # key -> display name for keys not in the table
    variants: dict[str, Counter] = defaultdict(Counter)
    # Most common spelling first, so it names an institution nobody named yet.
    for affiliation, n in counts.most_common():
        canonical = canonical_institution(affiliation)
        resolved[affiliation] = canonical
        if canonical is None:
            continue
        name, key = canonical
        variants[key][affiliation] += n
        if key not in by_key:
            names.setdefault(key, name)

    create = [{"name": name, "name_key": key, "curated": name in CURATED} for key, name in names.items()]
    rename = []
    for key, row in by_key.items():
        curated = canonical_institution(row["name"])
        if curated and curated[1] == key and curated[0] in CURATED and curated[0] != row["name"]:
            rename.append({"id": row["id"], "old": row["name"], "new": curated[0]})
    renamed = {r["id"]: r["new"] for r in rename}

    def display(key: str | None) -> str | None:
        if key is None:
            return None
        row = by_key.get(key)
        return renamed.get(row["id"], row["name"]) if row else names[key]

    repoint = []
    for r in researchers:
        canonical = resolved.get(r["affiliation"]) if r["affiliation"] else None
        target_key = canonical[1] if canonical else None
        current_key = key_of_id.get(r["institution_id"])
        if r["institution_id"] is not None and current_key is None:
            current_key = "<missing institution>"
        if target_key == current_key:
            continue
        before = name_of_id.get(r["institution_id"]) or r["affiliation"]
        repoint.append({
            "id": r["id"], "old_institution_id": r["institution_id"], "key": target_key,
            "before": before, "after": display(target_key),
        })

    merged = {k: v for k, v in variants.items() if len(v) > 1}
    return {
        "strings": len(counts),
        "researchers_with_affiliation": sum(counts.values()),
        "institutions_after": len(variants),
        "create": create,
        "rename": rename,
        "repoint": repoint,
        "merged": merged,
        "display": {k: display(k) for k in variants},
    }


def print_plan(plan: dict, examples: int) -> None:
    print(f"Affiliation strings:          {plan['strings']} "
          f"({plan['researchers_with_affiliation']} researchers)")
    print(f"Institutions after:           {plan['institutions_after']}")
    merged = plan["merged"]
    print(f"Clusters merging 2+ strings:  {len(merged)} "
          f"({sum(len(v) for v in merged.values())} strings)")
    print(f"Institutions to create:       {len(plan['create'])}")
    print(f"Curated renames:              {len(plan['rename'])}")
    print(f"Researchers to repoint:       {len(plan['repoint'])}")
    shown_changes = Counter(
        (p["before"], p["after"]) for p in plan["repoint"] if p["before"] != p["after"]
    )
    print(f"  of which the shown name changes: {sum(shown_changes.values())}")

    if plan["rename"]:
        print("\nCurated renames (old -> new):")
        for r in plan["rename"]:
            print(f"  {r['old']} -> {r['new']}")

    print(f"\nLargest merged clusters (canonical <= variants [researchers]), top {examples}:")
    ranked = sorted(merged.items(), key=lambda kv: -sum(kv[1].values()))
    for key, variants in ranked[:examples]:
        parts = " | ".join(f"{a} [{n}]" for a, n in variants.most_common())
        print(f"  {plan['display'][key]}  <=  {parts}")

    print(f"\nMost common shown-name changes (before -> after [researchers]), top {examples}:")
    for (before, after), n in shown_changes.most_common(examples):
        print(f"  {before} -> {after} [{n}]")


def apply_plan(plan: dict, backup_path: Path) -> None:
    run = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with backup_path.open("x" if not backup_path.exists() else "w", encoding="utf-8") as backup, \
            get_connection() as conn:
        def record(entry: dict) -> None:
            backup.write(json.dumps({"run": run, **entry}, ensure_ascii=False) + "\n")
            backup.flush()

        with conn.cursor(dictionary=True, buffered=True) as cur:
            ids: dict[str, int] = {}
            for row in plan["create"]:
                cur.execute(
                    "INSERT IGNORE INTO institutions (name, name_key, curated) VALUES (%s, %s, %s)",
                    (row["name"], row["name_key"], row["curated"]),
                )
                created = cur.rowcount == 1
                cur.execute("SELECT id FROM institutions WHERE name_key = %s", (row["name_key"],))
                ids[row["name_key"]] = cur.fetchone()["id"]
                if created:
                    record({"kind": "institution_created", "id": ids[row["name_key"]]})
            for row in plan["rename"]:
                record({"kind": "institution_renamed", "id": row["id"], "old": row["old"]})
                cur.execute("UPDATE institutions SET name = %s WHERE id = %s", (row["new"], row["id"]))
            conn.commit()

            keys = {p["key"] for p in plan["repoint"] if p["key"] and p["key"] not in ids}
            for key in keys:
                cur.execute("SELECT id FROM institutions WHERE name_key = %s", (key,))
                ids[key] = cur.fetchone()["id"]

            done = 0
            for start in range(0, len(plan["repoint"]), BATCH):
                batch = plan["repoint"][start:start + BATCH]
                for p in batch:
                    new_id = ids[p["key"]] if p["key"] else None
                    record({"kind": "researcher", "id": p["id"], "old": p["old_institution_id"], "new": new_id})
                    # Only if nobody changed the row since the plan was read.
                    cur.execute(
                        "UPDATE researchers SET institution_id = %s WHERE id = %s AND institution_id <=> %s",
                        (new_id, p["id"], p["old_institution_id"]),
                    )
                    done += cur.rowcount
                conn.commit()
            record({"kind": "committed"})
    print(f"\nApplied: {len(plan['create'])} institutions created, {len(plan['rename'])} renamed, "
          f"{done} researchers repointed. Backup: {backup_path}")


def undo(backup_path: Path, apply: bool) -> None:
    entries = [json.loads(line) for line in backup_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    researchers = [e for e in entries if e["kind"] == "researcher"]
    renamed = [e for e in entries if e["kind"] == "institution_renamed"]
    created = [e["id"] for e in entries if e["kind"] == "institution_created"]
    print(f"Backup {backup_path}: {len(researchers)} researcher pointers, {len(renamed)} renames, "
          f"{len(created)} created institutions")
    if not apply:
        print("Dry run: add --apply to restore.")
        return
    with get_connection() as conn, conn.cursor(buffered=True) as cur:
        restored = 0
        for e in reversed(researchers):
            cur.execute(
                "UPDATE researchers SET institution_id = %s WHERE id = %s AND institution_id <=> %s",
                (e["old"], e["id"], e["new"]),
            )
            restored += cur.rowcount
        for e in reversed(renamed):
            cur.execute("UPDATE institutions SET name = %s WHERE id = %s", (e["old"], e["id"]))
        deleted = 0
        for inst_id in created:
            cur.execute(
                "DELETE FROM institutions WHERE id = %s AND NOT EXISTS "
                "(SELECT 1 FROM researchers WHERE institution_id = %s)",
                (inst_id, inst_id),
            )
            deleted += cur.rowcount
        conn.commit()
    print(f"Restored {restored} researcher pointers and {len(renamed)} names; deleted {deleted} institutions.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument("--backup", help="with --apply: append every replaced value to this JSONL file")
    parser.add_argument("--undo", metavar="BACKUP", help="restore a --backup file (dry run without --apply)")
    parser.add_argument("--examples", type=int, default=40, help="clusters and changes to print (default 40)")
    args = parser.parse_args(argv)

    if args.undo:
        undo(Path(args.undo), args.apply)
        return
    if args.apply and not args.backup:
        parser.error("--apply requires --backup PATH (restore later with --undo PATH --apply)")
    if args.apply and Path(args.backup).exists() and Path(args.backup).stat().st_size > 0:
        # One file per run, so --undo restores exactly that run.
        parser.error(f"backup file {args.backup} already exists: use a new file for each run")

    researchers = fetch_all("SELECT id, affiliation, institution_id FROM researchers")
    institutions = fetch_all("SELECT id, name, name_key FROM institutions")
    plan = build_plan(researchers, institutions)
    print_plan(plan, args.examples)
    if not args.apply:
        print("\nDry run: nothing written. Add --apply --backup FILE to write.")
        return
    apply_plan(plan, Path(args.backup))


if __name__ == "__main__":
    main()
