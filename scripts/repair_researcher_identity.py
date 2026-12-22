"""Repair split researcher identities and misattributed page papers.

Dry run by default: prints what each step would change and its counts.
Pass --apply to write. Steps run in this order (later steps see earlier merges):

  strip_repeated_surnames         #249 "Peter Hull" + "Hull" -> "Peter" (merged into an
                                  existing "Peter Hull" record when there is one)
  merge_openalex_twins            #259 records sharing an OpenAlex author ID whose
                                  names agree ("Andy"/"Andrew" Garin) become one
  clear_conflicting_openalex_ids  #259 an ID still on several people stays with the
                                  one OpenAlex names ("Marcel", not "Quinn" Fafchamps)
  merge_shared_url_twins          #260 records tracking the same URL whose names
                                  agree (Gordon B. Dahl 24 / 17140) become one
  merge_garbled_name_twins        a corrupted copy of a name ("Mich&le", "Jos\ufffd",
                                  "Ã…smund", "Bourlè") merges into its clean twin and
                                  the survivor takes the clean spelling; needs a shared
                                  paper, URL/personal site or OpenAlex ID, else review
  route_page_papers_to_owner      #260 byline authors on a page that name its owner
                                  move to the owner ("Dora Costa" stub -> Dora L. Costa)
  deactivate_shared_pages         #262 pages tracked for unrelated people (Bundesbank,
                                  ESRI, stanford.edu/research) stop being crawled; owner
                                  attachments that came only from them are removed
  flag_unowned_pages              #262 review list of pages that never name their owner;
                                  deletes nothing, sets researcher_urls.ownership_flag
  repair_null_surnames            "A. Kovacs" + "Null": the model wrote "null" for the
                                  surname. Merged into the one existing "A. Kovacs" it
                                  can only be, else renamed; names that are not a
                                  person ("29 Others", "Liina", "Null Maltby") are
                                  hidden (researchers.hidden), authorship kept
  repair_name_splits              names split at the wrong place: "Colin | F. Camerer",
                                  "James | E Rauch", "Andreia Inamorato dos | Santos";
                                  double surnames ("Roberto Cazzolla | Gatti") are only
                                  listed for review, with --split-evidence
                                  (resolve_name_splits.py output). Renamed; merged only into a record with the
                                  exact corrected name

Run one step at a time, each with its own backup file. In production the api
container has no volume, so mount /backups into a one-off container:

    docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm -v /backups:/backups \
      api python scripts/repair_researcher_identity.py --steps merge_openalex_twins \
      --apply --backup /backups/identity-merge_openalex_twins.jsonl

    poetry run python scripts/repair_researcher_identity.py                  # dry run, all steps
    poetry run python scripts/repair_researcher_identity.py --report plan.json   # every action
    poetry run python scripts/repair_researcher_identity.py --steps X --apply --backup X.jsonl
    poetry run python scripts/repair_researcher_identity.py --undo X.jsonl              # dry run
    poetry run python scripts/repair_researcher_identity.py --undo X.jsonl --units 3-9 --apply

Each merge or move is its own short transaction, so the script can run while
the API and workers are up. Researcher merges never touch feed_events: events
belong to papers. Only deactivate_shared_pages deletes papers (and with them
their events): items with no remaining author that came only from shared pages.
Safe to re-run: every step selects the current violations. --apply requires
--backup: before each transaction commits, the rows it replaces or deletes
(including cascaded children of deleted papers and URLs) are appended to that
file; --undo restores them, newest change first (--steps / --units narrow it).
Undo restores a value only while it still holds what the repair wrote, so
later edits win, and it skips units that would re-create an opted-out (#256)
researcher or URL.
"""
from __future__ import annotations

import argparse
import base64
import collections
import datetime
import decimal
import json
import logging
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from backend.database import fetch_all, get_connection  # noqa: E402
from backend.database.identity import (  # noqa: E402
    OWNER_NOT_NAMED, SHARED_PAGE, canonical_order, cluster_same_person,
    match_score, matches_display_name, merge_researcher_into, page_ownership_problem,
    same_person, split_name,
)
from backend.database.researchers import (  # noqa: E402
    _LOWERCASE_PARTICLES, _NULL_NAMES, is_bad_researcher_name, is_name_particle, is_null_name, refresh_has_top5_for,
    split_full_name,
)
from backend.name_split import candidate_boundaries  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("repair_identity")

APPLY = False
SAMPLES = 15
REPORT: dict[str, list] = collections.defaultdict(list)
_RETRYABLE = {1205, 1213}  # lock wait timeout, deadlock


def _name(r: dict) -> str:
    return f"{r['first_name']} {r['last_name']}"


def _chunks(items: list, size: int = 2000):
    for i in range(0, len(items), size):
        yield items[i:i + size]



# ---------------------------------------------------------------- backup / undo
#
# With --apply every transaction first records the rows it is about to change
# (full rows for anything deleted or rewritten) as one JSON line in the
# --backup file, and a commit marker once it has committed. --undo replays the
# committed units newest first. Feed events and other children of deleted
# papers are captured through the foreign keys, so undo re-creates them.

class Backup:
    def __init__(self, path: str):
        self.path = path
        self.next_id = 1
        if Path(path).exists():
            for line in Path(path).read_text().splitlines():
                rec = json.loads(line)
                self.next_id = max(self.next_id, int(rec.get("unit") or rec.get("commit") or 0) + 1)

    def _append(self, rec: dict) -> None:
        with open(self.path, "a") as fh:
            fh.write(json.dumps(rec, default=_encode) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def record(self, step: str, label: str, groups: list) -> int:
        unit = self.next_id
        self.next_id += 1
        self._append({"unit": unit, "step": step, "label": label, "groups": groups})
        return unit

    def committed(self, unit: int) -> None:
        self._append({"commit": unit})


BACKUP: Backup | None = None
CURRENT_STEP = ""
_GROUPS: list[list] = []


def _encode(value):
    if isinstance(value, (datetime.datetime, datetime.date)):
        return {"__dt__": value.isoformat()}
    if isinstance(value, (bytes, bytearray)):
        return {"__b64__": base64.b64encode(bytes(value)).decode()}
    if isinstance(value, decimal.Decimal):
        return {"__dec__": str(value)}
    if isinstance(value, set):
        return sorted(value)
    raise TypeError(type(value))


def _decode(value):
    if isinstance(value, dict):
        if "__dt__" in value:
            return datetime.datetime.fromisoformat(value["__dt__"])
        if "__b64__" in value:
            return base64.b64decode(value["__b64__"])
        if "__dec__" in value:
            return decimal.Decimal(value["__dec__"])
        return {k: _decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value


def _select(cur, table: str, col: str, values, columns: str = "*") -> list[dict]:
    values = list(values)
    if not values:
        return []
    try:
        cur.execute(f"SELECT {columns} FROM `{table}` WHERE `{col}` IN ({','.join(['%s'] * len(values))})",
                    tuple(values))
    except Exception as exc:
        if getattr(exc, "errno", None) == 1146:  # optional table not created
            return []
        raise
    return [dict(r) for r in cur.fetchall()]


def _group() -> list:
    """Start a new group of restore operations (undone newest group first)."""
    _GROUPS.append([])
    return _GROUPS[-1]


def _merge_with_backup(cur, canonical_id: int, duplicate_id: int) -> None:
    """merge_researcher_into, recording what it changes and how it left the survivor."""
    researchers_op = _capture_merge(cur, canonical_id, duplicate_id)
    if not merge_researcher_into(cur, canonical_id, duplicate_id):
        # A record already gone (merged by another unit): roll this unit back
        # rather than count a merge that did not happen.
        raise RuntimeError(f"merge {duplicate_id} -> {canonical_id} found a missing record")
    researchers_op.append({str(r["id"]): r for r in _select(cur, "researchers", "id", [canonical_id])})


def _capture_merge(cur, canonical_id: int, duplicate_id: int) -> list:
    """Everything merge_researcher_into changes or deletes for this pair.
    Returns the researchers op, so the caller can attach the post-merge row."""
    ops = _group()
    ids = (canonical_id, duplicate_id)
    researchers_op = ["rows", "researchers", ["id"], _select(cur, "researchers", "id", ids)]
    ops.append(researchers_op)
    urls = _select(cur, "researcher_urls", "researcher_id", ids)
    ops.append(["rows", "researcher_urls", ["id"], urls])
    canonical_urls = {u["url"][:500] for u in urls if u["researcher_id"] == canonical_id}
    dup_url_ids = [u["id"] for u in urls if u["researcher_id"] == duplicate_id]
    doomed = [u["id"] for u in urls
              if u["researcher_id"] == duplicate_id and u["url"][:500] in canonical_urls]
    ops.append(["rows", "html_content", ["id"], _select(cur, "html_content", "url_id", doomed)])
    ops.append(["rows", "html_snapshots", ["id"], _select(cur, "html_snapshots", "url_id", doomed)])
    refs = _select(cur, "html_content", "researcher_id", ids, "id, url_id, researcher_id")
    refs += [r for r in _select(cur, "html_content", "url_id", dup_url_ids, "id, url_id, researcher_id")
             if r not in refs]
    # Rows of doomed URL rows are deleted and restored whole (above).
    ops.append(["set", "html_content", "researcher_id",
                [[r["id"], r["researcher_id"], canonical_id] for r in refs
                 if r["researcher_id"] != canonical_id and r["url_id"] not in doomed]])
    for table in ("authorship", "researcher_snapshots", "url_discoveries"):
        ops.append(["rows", table, ["id"], _select(cur, table, "researcher_id", ids)])
    for table, key in (("user_follows", "user_id"), ("researcher_jel_codes", "jel_code"),
                       ("researcher_fields", "field_id")):
        ops.append(["pairs", table, key, list(ids), _select(cur, table, "researcher_id", ids)])
    ops.append(["rows", "researcher_jel_state", ["researcher_id"],
                _select(cur, "researcher_jel_state", "researcher_id", ids)])
    mining = _select(cur, "site_mining_candidates", "researcher_id", [duplicate_id], "id, researcher_id")
    ops.append(["set", "site_mining_candidates", "researcher_id",
                [[r["id"], r["researcher_id"], canonical_id] for r in mining]])
    return researchers_op


_FK_CHILDREN: dict[str, list[tuple[str, str, str]]] = {}


def _fk_children(cur, table: str) -> list[tuple[str, str, str]]:
    if table not in _FK_CHILDREN:
        cur.execute(
            """SELECT TABLE_NAME AS t, COLUMN_NAME AS c, REFERENCED_COLUMN_NAME AS p
               FROM information_schema.KEY_COLUMN_USAGE
               WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME = %s""", (table,))
        _FK_CHILDREN[table] = [(r["t"], r["c"], r["p"]) for r in cur.fetchall()]
    return _FK_CHILDREN[table]


def _capture_tree(cur, table: str, col: str, values, ops: list, depth: int = 0) -> None:
    """Rows about to be deleted with every row that cascades from them, parents first."""
    rows = _select(cur, table, col, values)
    if not rows:
        return
    ops.append(["insert", table, rows])
    if depth < 4:
        for child, child_col, parent_col in _fk_children(cur, table):
            _capture_tree(cur, child, child_col, {r[parent_col] for r in rows}, ops, depth + 1)


_GENERATED: dict[str, set[str]] = {}


def _writable(cur, table: str, row: dict) -> dict:
    """Row without generated columns (html_content.has_stored_content)."""
    if table not in _GENERATED:
        cur.execute("""SELECT COLUMN_NAME AS c FROM information_schema.COLUMNS
                       WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
                         AND (EXTRA LIKE '%%VIRTUAL GENERATED%%' OR EXTRA LIKE '%%STORED GENERATED%%')""",
                    (table,))
        _GENERATED[table] = {r["c"] for r in cur.fetchall()}
    return {k: v for k, v in row.items() if k not in _GENERATED[table]}


def _insert(cur, table: str, row: dict, ignore: bool = False) -> None:
    row = _writable(cur, table, row)
    cols = list(row)
    cur.execute(f"INSERT {'IGNORE ' if ignore else ''}INTO `{table}` ({', '.join(f'`{c}`' for c in cols)}) "
                f"VALUES ({', '.join(['%s'] * len(cols))})", [row[c] for c in cols])


_UNDO_STATS: collections.Counter = collections.Counter()


def _restore_rows(cur, table: str, pk: list[str], rows: list[dict], after: dict | None = None) -> None:
    """Put rows back by primary key. With `after` ({id: row as the repair
    left it}), a column is restored only if it still holds that value."""
    for row in rows:
        row = _writable(cur, table, row)
        where = " AND ".join(f"`{c}` = %s" for c in pk)
        key = [row[c] for c in pk]
        cur.execute(f"SELECT * FROM `{table}` WHERE {where}", key)
        current = cur.fetchone()
        if current:
            cols = [c for c in row if c not in pk]
            left = (after or {}).get(str(key[0])) if len(pk) == 1 else None
            if left is not None:
                kept = [c for c in cols if c in left and current.get(c) != left[c]]
                _UNDO_STATS["kept_later_values"] += len(kept)
                if kept:
                    log.warning("  %s %s changed since the repair; keeping current %s", table, key, kept)
                cols = [c for c in cols if c not in kept]
            if cols:
                cur.execute(f"UPDATE `{table}` SET {', '.join(f'`{c}` = %s' for c in cols)} WHERE {where}",
                            [row[c] for c in cols] + key)
        else:
            _insert(cur, table, row)


def _undo_op(cur, op: list) -> None:
    kind = op[0]
    if kind == "rows":
        _restore_rows(cur, op[1], op[2], op[3], op[4] if len(op) > 4 else None)
    elif kind == "set":
        _, table, col, pairs = op
        for pair in pairs:
            if len(pair) == 3:  # [id, old, value the repair wrote]: restore only if unchanged since
                row_id, value, written = pair
                cur.execute(f"SELECT `{col}` AS v FROM `{table}` WHERE id = %s", (row_id,))
                current = cur.fetchone()
                if current is None:
                    continue
                if current["v"] != written:
                    _UNDO_STATS["kept_later_values"] += 1
                    log.warning("  %s %s.%s changed since the repair; keeping current value", table, row_id, col)
                    continue
                cur.execute(f"UPDATE `{table}` SET `{col}` = %s WHERE id = %s", (value, row_id))
            else:
                row_id, value = pair
                cur.execute(f"UPDATE `{table}` SET `{col}` = %s WHERE id = %s", (value, row_id))
    elif kind == "pairs":
        # (researcher_id, key) tables: drop what the merge moved onto the
        # surviving record, then put the original rows back.
        _, table, key, ids, rows = op
        canonical = ids[0]
        own = {r[key] for r in rows if r["researcher_id"] == canonical}
        moved = {r[key] for r in rows if r["researcher_id"] != canonical} - own
        for k in moved:
            cur.execute(f"DELETE FROM `{table}` WHERE researcher_id = %s AND `{key}` = %s", (canonical, k))
        for r in rows:
            _insert(cur, table, r, ignore=True)
    elif kind == "added":
        # Rows the repair inserted: undo deletes them.
        _, table, ids = op
        for row_id in ids:
            cur.execute(f"DELETE FROM `{table}` WHERE id = %s", (row_id,))
    elif kind == "insert":
        _, table, rows = op
        for r in rows:
            try:
                _insert(cur, table, r, ignore=True)
            except Exception as exc:
                # The feed-event snapshot guard refuses a new_paper event whose
                # page lost its snapshots; restore everything else.
                if getattr(exc, "errno", None) != 1644:
                    raise
                log.warning("  could not restore %s row %s: %s", table, r.get("id"), exc)
    else:
        raise ValueError(f"unknown backup operation {kind}")


def _parse_units(spec: str | None) -> set[int] | None:
    if not spec:
        return None
    out: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            lo, hi = part.split("-", 1)
            out.update(range(int(lo), int(hi) + 1))
        elif part:
            out.add(int(part))
    return out


def _opted_out(unit: dict) -> list[str]:
    """Researchers or URLs this unit would re-create that have opted out (#256)."""
    try:
        from backend.database.optouts import is_name_opted_out, is_url_opted_out
    except ImportError:  # opt-out tombstones not deployed: nothing to protect
        return []
    hits = []
    for group in unit["groups"]:
        for op in group:
            rows = op[3] if op[0] == "rows" else op[2] if op[0] == "insert" else []
            table = op[1]
            for r in rows if isinstance(rows, list) else []:
                if table == "researchers" and is_name_opted_out(r.get("first_name", ""), r.get("last_name", "")):
                    hits.append(f"researcher {r.get('id')}")
                elif table == "researcher_urls" and is_url_opted_out(r.get("url", "")):
                    hits.append(f"url {r.get('id')}")
    return hits


def undo(path: str, steps: set[str] | None = None, unit_ids: set[int] | None = None) -> dict:
    """Restore committed units of a backup file, newest first."""
    units, committed = {}, set()
    for line in Path(path).read_text().splitlines():
        rec = json.loads(line)
        if "unit" in rec:
            units[rec["unit"]] = _decode(rec)
        elif "commit" in rec:
            committed.add(rec["commit"])
    todo = [units[u] for u in sorted(committed, reverse=True) if u in units
            and (steps is None or units[u]["step"] in steps)
            and (unit_ids is None or u in unit_ids)]
    skipped_optout = 0
    for unit in list(todo):
        hits = _opted_out(unit)
        if hits:
            log.warning("  skip unit %s (%s): would re-create opted-out %s", unit["unit"], unit["label"], hits[:3])
            todo.remove(unit)
            skipped_optout += 1
    by_step = collections.Counter(u["step"] for u in todo)
    log.info("  %d committed units to undo (%d recorded): %s", len(todo), len(units), dict(by_step))
    restored = 0
    for unit in todo:
        def writes(cur, unit=unit):
            for group in reversed(unit["groups"]):
                for op in group:
                    _undo_op(cur, op)
        if APPLY:
            restored += _write(f"undo {unit['unit']} {unit['label']}", writes, record=False)
    if APPLY and restored < len(todo):
        log.error("  %d units could not be restored (see FAILED above)", len(todo) - restored)
    return {"units": len(todo), "restored": restored, "skipped_opted_out": skipped_optout,
            "kept_later_values": _UNDO_STATS["kept_later_values"], **{f"units_{k}": v for k, v in by_step.items()}}


def _write(label: str, fn, record: bool = True) -> bool:
    """Run fn(cursor) in its own transaction (retrying deadlocks) when --apply."""
    if not APPLY:
        return True
    for attempt in range(3):
        with get_connection() as conn:
            cursor = conn.cursor(dictionary=True, buffered=True)
            _GROUPS.clear()
            try:
                fn(cursor)
                unit = BACKUP.record(CURRENT_STEP, label, list(_GROUPS)) if record and BACKUP else None
                conn.commit()
                if unit is not None:
                    BACKUP.committed(unit)
                return True
            except Exception as exc:
                conn.rollback()
                if getattr(exc, "errno", None) in _RETRYABLE and attempt < 2:
                    time.sleep(1 + attempt)
                    continue
                log.exception("FAILED %s (rolled back)", label)
                return False
            finally:
                cursor.close()
    return False


def _weights(ids: list[int]) -> dict[int, dict]:
    out = {}
    for chunk in _chunks(sorted(set(ids))):
        ph = ",".join(["%s"] * len(chunk))
        for r in fetch_all(
            f"""SELECT r.id, r.first_name, r.last_name, r.openalex_author_id,
                  (SELECT COUNT(*) FROM researcher_urls u WHERE u.researcher_id = r.id) AS n_urls,
                  (SELECT COUNT(*) FROM user_follows f WHERE f.researcher_id = r.id) AS n_follows,
                  (SELECT COUNT(*) FROM authorship a WHERE a.researcher_id = r.id) AS n_pubs
                FROM researchers r WHERE r.id IN ({ph})""", tuple(chunk)):
            out[r["id"]] = r
    return out


def _merge_plan(clusters: list[list[dict]]) -> list[tuple[dict, list[dict]]]:
    plan = []
    for cluster in clusters:
        ranked = sorted(cluster, key=canonical_order)
        plan.append((ranked[0], ranked[1:]))
    return plan


def _apply_merges(step: str, plan: list[tuple[dict, list[dict]]]) -> int:
    done = 0
    for canonical, dups in plan:
        REPORT[step].append({"keep": canonical["id"], "name": _name(canonical),
                             "merge": [{"id": d["id"], "name": _name(d)} for d in dups]})

        def writes(cur, canonical=canonical, dups=dups):
            for d in dups:
                _merge_with_backup(cur, canonical["id"], d["id"])
        if _write(f"{step} {canonical['id']}", writes):
            done += 1
    return done


def _log_plan(plan: list[tuple[dict, list[dict]]]) -> None:
    for canonical, dups in plan[:SAMPLES]:
        log.info("  keep %s %s (urls=%s pubs=%s) <- %s", canonical["id"], _name(canonical),
                 canonical.get("n_urls"), canonical.get("n_pubs"),
                 "; ".join(f"{d['id']} {_name(d)} (urls={d.get('n_urls')} pubs={d.get('n_pubs')})"
                           for d in dups))


def _plan_counts(plan) -> dict:
    dups = [d for _, ds in plan for d in ds]
    return {"clusters": len(plan), "records_merged": len(dups),
            "tracked_records_merged": sum(1 for d in dups if d.get("n_urls")),
            "authorships_moved": sum(int(d.get("n_pubs") or 0) for d in dups),
            "follows_moved": sum(int(d.get("n_follows") or 0) for d in dups)}


# ---------------------------------------------------------------- #249

def strip_repeated_surnames() -> dict:
    """PR #249 data fix: first names ending in the surname ("Peter Hull" +
    "Hull" shows as "Peter Hull Hull"). Renamed in place, or merged into an
    existing record that already has the corrected name. Runs first, so the
    later steps compare corrected names."""
    from backend.database.identity import strip_repeated_surname
    rows = fetch_all(
        """SELECT id, first_name, last_name FROM researchers
           WHERE first_name LIKE CONCAT('% ', last_name)
              OR first_name LIKE CONCAT('% ', REPLACE(last_name, '-', ' '))""")
    renames, merges, conflicts = [], [], []
    held: dict[str, list[list[dict]]] = collections.defaultdict(list)
    # Union rows that share an id or a corrected name into one cluster:
    # "Ana Cozzi" Cozzi x2 + "Ana" Cozzi is one merge, not two overlapping ones.
    parent: dict[int, int] = {}

    def find(i: int) -> int:
        while parent.setdefault(i, i) != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    doubled: dict[int, dict] = {}
    by_name: dict[tuple[str, str], int] = {}
    for r in rows:
        fixed = strip_repeated_surname(r["first_name"], r["last_name"])
        if fixed == r["first_name"]:
            continue
        doubled[r["id"]] = r
        find(r["id"])
        key = (fixed.casefold(), r["last_name"].casefold())
        if key in by_name:
            parent[find(r["id"])] = find(by_name[key])
        else:
            by_name[key] = r["id"]
        for t in fetch_all("SELECT id FROM researchers WHERE first_name = %s AND last_name = %s AND id != %s",
                           (fixed, r["last_name"], r["id"])):
            parent[find(t["id"])] = find(r["id"])
    clusters: dict[int, list[int]] = collections.defaultdict(list)
    for i in list(parent):
        clusters[find(i)].append(i)
    for members in clusters.values():
        if len(members) == 1:
            r = doubled[members[0]]
            renames.append((r, strip_repeated_surname(r["first_name"], r["last_name"])))
            continue
        weights = _weights(members)
        # Different OpenAlex authors behind one name (two Markus Goldsteins):
        # neither merge nor rename; list the group for review.
        ids = {w["openalex_author_id"] for w in weights.values() if w["openalex_author_id"]}
        if len(ids) > 1:
            conflicts.append(sorted(weights.values(), key=lambda w: w["id"]))
            continue
        clean = [i for i in members if i not in doubled]
        # The corrected name alone is weak evidence: two doubled "Bo Li" rows
        # (MIT, Tsinghua) are not one person, and one doubled row must not pull
        # together homonyms the database kept apart (two clean "Miklos Koren").
        # Rename the doubled rows, merge nothing, list the group for review;
        # merge_openalex_twins / merge_shared_url_twins catch true duplicates.
        hold = ("same_name_no_twin" if not clean
                else "several_clean_records" if len(clean) > 1 else None)
        if hold:
            for i in sorted(members):
                if i in doubled:
                    r = doubled[i]
                    renames.append((r, strip_repeated_surname(r["first_name"], r["last_name"])))
            held[hold].append(sorted(weights.values(), key=lambda w: w["id"]))
            continue
        ranked = sorted(weights.values(), key=canonical_order)
        keep = ranked[0]
        merges.append((keep, ranked[1:], strip_repeated_surname(keep["first_name"], keep["last_name"])))
    renames.sort(key=lambda rf: rf[0]["id"])
    merges.sort(key=lambda m: m[0]["id"])
    for group in conflicts:
        log.info("  review (different OpenAlex IDs, left unchanged): %s",
                 "; ".join(f"{w['id']} {_name(w)} {w['openalex_author_id']}" for w in group))
        REPORT["strip_repeated_surnames_review"].append(
            [{"id": w["id"], "name": _name(w), "openalex_author_id": w["openalex_author_id"]} for w in group])
    for reason, groups in held.items():
        for group in groups[:SAMPLES]:
            log.info("  review (%s; doubled rows renamed, nothing merged): %s", reason,
                     "; ".join(f"{w['id']} {_name(w)}" for w in group))
        REPORT[f"strip_repeated_surnames_review_{reason}"].extend(
            [{"id": w["id"], "name": _name(w), "openalex_author_id": w["openalex_author_id"]} for w in group]
            for group in groups)
    for r, fixed in renames[:SAMPLES]:
        log.info("  rename %s: %r -> %r (%s)", r["id"], r["first_name"], fixed, r["last_name"])
    _log_plan([(c, d) for c, d, _ in merges])
    for c, _, fixed in merges[:SAMPLES]:
        if c["first_name"] != fixed:
            log.info("  survivor %s renamed: %r -> %r (%s)", c["id"], c["first_name"], fixed, c["last_name"])
    applied = 0
    for r, fixed in renames:
        REPORT["strip_repeated_surnames"].append({"id": r["id"], "from": r["first_name"], "to": fixed})
        if not APPLY:
            continue

        def writes(cur, r=r, fixed=fixed):
            _group().append(["set", "researchers", "first_name", [[r["id"], r["first_name"], fixed]]])
            cur.execute("UPDATE researchers SET first_name = %s WHERE id = %s AND first_name = %s",
                        (fixed, r["id"], r["first_name"]))
        applied += _write(f"rename {r['id']}", writes)
    merged = _apply_strip_merges(merges)
    return {"renamed": len(renames), "merged_into_existing": sum(len(d) for _, d, _ in merges),
            "survivors_renamed": sum(1 for c, _, fixed in merges if c["first_name"] != fixed),
            "left_for_review_conflicting_openalex_ids": len(conflicts),
            "left_for_review_same_name_no_twin": len(held["same_name_no_twin"]),
            "left_for_review_several_clean_records": len(held["several_clean_records"]),
            "applied_renames": applied, "applied_merges": merged if APPLY else 0}


def _apply_strip_merges(merges: list[tuple[dict, list[dict], str]]) -> int:
    """Merge each group into its survivor, which ends with the corrected first
    name even when the survivor is the record stored with the repeated surname
    ("Michèle Belot" + "Belot" keeps its URLs but becomes "Michèle")."""
    done = 0
    for canonical, dups, fixed in merges:
        entry = {"keep": canonical["id"], "name": _name(canonical),
                 "merge": [{"id": d["id"], "name": _name(d)} for d in dups]}
        if canonical["first_name"] != fixed:
            entry["rename_to"] = fixed
        REPORT["strip_repeated_surnames"].append(entry)

        def writes(cur, canonical=canonical, dups=dups, fixed=fixed):
            # Rename first (undone last), so the merge compares corrected names.
            cur.execute("SELECT first_name FROM researchers WHERE id = %s", (canonical["id"],))
            row = cur.fetchone()
            if not row or row["first_name"] != canonical["first_name"]:
                raise RuntimeError(f"researcher {canonical['id']} changed since the plan "
                                   f"({canonical['first_name']!r} -> {row and row['first_name']!r})")
            if canonical["first_name"] != fixed:
                _group().append(["set", "researchers", "first_name",
                                 [[canonical["id"], canonical["first_name"], fixed]]])
                cur.execute("UPDATE researchers SET first_name = %s WHERE id = %s AND first_name = %s",
                            (fixed, canonical["id"], canonical["first_name"]))
            for d in dups:
                _merge_with_backup(cur, canonical["id"], d["id"])
        if _write(f"strip_repeated_surnames {canonical['id']}", writes):
            done += 1
    return done


# ---------------------------------------------------------------- #259

def _openalex_groups() -> dict[str, list[dict]]:
    rows = fetch_all(
        """SELECT r.id, r.first_name, r.last_name, r.openalex_author_id,
             (SELECT COUNT(*) FROM researcher_urls u WHERE u.researcher_id = r.id) AS n_urls,
             (SELECT COUNT(*) FROM user_follows f WHERE f.researcher_id = r.id) AS n_follows,
             (SELECT COUNT(*) FROM authorship a WHERE a.researcher_id = r.id) AS n_pubs
           FROM researchers r
           JOIN (SELECT openalex_author_id FROM researchers WHERE openalex_author_id IS NOT NULL
                 GROUP BY openalex_author_id HAVING COUNT(*) > 1) g
             ON g.openalex_author_id = r.openalex_author_id""")
    groups: dict[str, list[dict]] = collections.defaultdict(list)
    for r in rows:
        groups[r["openalex_author_id"]].append(r)
    return groups


def merge_openalex_twins() -> dict:
    groups = _openalex_groups()
    clusters = [c for recs in groups.values() for c in cluster_same_person(recs, strong=True)]
    plan = _merge_plan(clusters)
    log.info("  %d shared OpenAlex IDs on %d records", len(groups), sum(map(len, groups.values())))
    _log_plan(plan)
    counts = {"shared_ids": len(groups), **_plan_counts(plan)}
    applied = _apply_merges("merge_openalex_twins", plan)
    counts["applied"] = applied if APPLY else 0
    return counts


def _unit_matches(unit: list[dict], display_names: set[str]) -> tuple[bool, bool]:
    """(any record matches an OpenAlex display name, one with a full first name does)."""
    any_match = full_match = False
    for r in unit:
        for d in display_names:
            if matches_display_name(r["first_name"], r["last_name"], d):
                any_match = True
                given = split_name(r["first_name"], r["last_name"])[0]
                if given and len(given[0]) > 1:
                    full_match = True
    return any_match, full_match


def clear_conflicting_openalex_ids() -> dict:
    groups = _openalex_groups()
    names: dict[str, set[str]] = collections.defaultdict(set)
    for chunk in _chunks(list(groups)):
        ph = ",".join(["%s"] * len(chunk))
        for r in fetch_all(f"SELECT DISTINCT openalex_author_id, display_name FROM openalex_coauthors "
                           f"WHERE openalex_author_id IN ({ph})", tuple(chunk)):
            names[r["openalex_author_id"]].add(r["display_name"])
    clears: list[tuple[str, list[dict]]] = []
    ambiguous = 0
    for oa, recs in groups.items():
        clusters = cluster_same_person(recs, strong=True)
        in_cluster = {r["id"] for c in clusters for r in c}
        units = clusters + [[r] for r in recs if r["id"] not in in_cluster]
        if len(units) < 2:
            continue  # one person after merge_openalex_twins
        verdicts = [_unit_matches(u, names[oa]) for u in units]
        keep = [i for i, (m, _) in enumerate(verdicts) if m]
        if len(keep) > 1:
            keep = [i for i, (_, full) in enumerate(verdicts) if full]
        if len(keep) != 1:
            ambiguous += 1
            continue
        losers = [r for i, u in enumerate(units) if i != keep[0] for r in u]
        clears.append((oa, losers))
        REPORT["clear_conflicting_openalex_ids"].append(
            {"openalex_author_id": oa, "keep": [_name(r) for r in units[keep[0]]],
             "clear": [{"id": r["id"], "name": _name(r)} for r in losers],
             "openalex_names": sorted(names[oa])})
    for oa, losers in clears[:SAMPLES]:
        log.info("  %s %s: clear from %s", oa, sorted(names[oa])[:2],
                 "; ".join(f"{r['id']} {_name(r)}" for r in losers))
    applied = 0
    for oa, losers in clears if APPLY else []:
        ids = [r["id"] for r in losers]

        def writes(cur, oa=oa, ids=ids):
            _group().append(["set", "researchers", "openalex_author_id", [[i, oa, None] for i in ids]])
            cur.execute(f"UPDATE researchers SET openalex_author_id = NULL "
                        f"WHERE openalex_author_id = %s AND id IN ({','.join(['%s'] * len(ids))})",
                        (oa, *ids))
        applied += _write(f"clear {oa}", writes)
    cleared = [r for _, losers in clears for r in losers]
    return {"ids_resolved": len(clears), "records_cleared": len(cleared),
            "tracked_records_cleared": sum(1 for r in cleared if r["n_urls"]),
            "ids_left_ambiguous": ambiguous, "applied": applied}


# ---------------------------------------------------------------- #260

def merge_shared_url_twins() -> dict:
    rows = fetch_all(
        """SELECT DISTINCT ru.url, r.id, r.first_name, r.last_name
           FROM researcher_urls ru JOIN researchers r ON r.id = ru.researcher_id
           JOIN (SELECT url FROM researcher_urls GROUP BY url
                 HAVING COUNT(DISTINCT researcher_id) > 1) s ON s.url = ru.url""")
    by_url: dict[str, list[dict]] = collections.defaultdict(list)
    for r in rows:
        by_url[r["url"]].append(r)
    parent: dict[int, int] = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            x = parent[x]
        return x
    for recs in by_url.values():
        for cluster in cluster_same_person(recs, strong=True):
            for r in cluster[1:]:
                parent[find(r["id"])] = find(cluster[0]["id"])
    members: dict[int, list[int]] = collections.defaultdict(list)
    for rid in list(parent):
        members[find(rid)].append(rid)
    weights = _weights([rid for ids in members.values() for rid in ids])
    clusters = []
    for ids in members.values():
        recs = [weights[i] for i in ids if i in weights]
        if len(recs) > 1 and all(same_person(a["first_name"], a["last_name"], b["first_name"],
                                             b["last_name"], strong=True)
                                 for a in recs for b in recs):
            clusters.append(recs)
    plan = _merge_plan(clusters)
    _log_plan(plan)
    counts = {"shared_urls": len(by_url), **_plan_counts(plan)}
    applied = _apply_merges("merge_shared_url_twins", plan)
    counts["applied"] = applied if APPLY else 0
    return counts


def route_page_papers_to_owner() -> dict:
    """Owner missing from a paper on their page, or only attached at position 0,
    while a byline author naming them is a different record."""
    pairs = fetch_all(
        """SELECT DISTINCT ru.researcher_id AS owner_id, pu.paper_id, ao.author_order AS owner_order
           FROM paper_urls pu
           JOIN researcher_urls ru ON ru.url = pu.url
           LEFT JOIN authorship ao ON ao.publication_id = pu.paper_id
                                  AND ao.researcher_id = ru.researcher_id
           WHERE ao.id IS NULL OR COALESCE(ao.author_order, 0) = 0""")
    paper_ids = sorted({p["paper_id"] for p in pairs})
    authors: dict[int, list[dict]] = collections.defaultdict(list)
    for chunk in _chunks(paper_ids):
        ph = ",".join(["%s"] * len(chunk))
        for a in fetch_all(
            f"""SELECT a.publication_id, a.researcher_id, a.author_order,
                       r.first_name, r.last_name, r.openalex_author_id,
                       EXISTS(SELECT 1 FROM researcher_urls u WHERE u.researcher_id = r.id) AS tracked
                FROM authorship a JOIN researchers r ON r.id = a.researcher_id
                WHERE a.publication_id IN ({ph})""", tuple(chunk)):
            authors[a["publication_id"]].append(a)
    owners = _weights([p["owner_id"] for p in pairs])

    moves: dict[int, list[tuple[int, dict, object]]] = collections.defaultdict(list)  # owner -> moves
    twin_pairs: set[tuple[int, int]] = set()
    skipped = collections.Counter()
    for p in pairs:
        owner = owners.get(p["owner_id"])
        if not owner:
            continue
        cands = []
        for a in authors.get(p["paper_id"], []):
            if a["researcher_id"] == owner["id"] or not a["author_order"]:
                continue
            if same_person(owner["first_name"], owner["last_name"], a["first_name"], a["last_name"],
                           strong=True):
                cands.append((match_score(owner["first_name"], owner["last_name"],
                                          a["first_name"], a["last_name"]), a))
        if not cands:
            continue
        cands.sort(key=lambda c: -c[0])
        if len(cands) > 1 and cands[0][0] == cands[1][0]:
            skipped["ambiguous_byline"] += 1
            continue
        score, a = cands[0]
        if (a["openalex_author_id"] and owner["openalex_author_id"]
                and a["openalex_author_id"] != owner["openalex_author_id"]):
            skipped["conflicting_openalex_id"] += 1
            continue
        if a["tracked"]:
            if score == 3:
                twin_pairs.add(tuple(sorted((owner["id"], a["researcher_id"]))))
            else:
                skipped["other_tracked_researcher"] += 1
            continue
        moves[owner["id"]].append((p["paper_id"], a, p["owner_order"]))

    # A stub whose every paper moves to one owner is that owner: merge it so
    # its follows come along and the next byline cannot reach it.
    stub_targets: dict[int, set[int]] = collections.defaultdict(set)
    stub_moves = collections.Counter()
    for owner_id, ms in moves.items():
        for _, a, _ in ms:
            stub_targets[a["researcher_id"]].add(owner_id)
            stub_moves[a["researcher_id"]] += 1
    stub_info = _weights(list(stub_targets))
    emptied = {sid for sid, targets in stub_targets.items()
               if len(targets) == 1 and sid in stub_info
               and stub_moves[sid] >= int(stub_info[sid]["n_pubs"])}

    twin_weights = _weights([i for pair in twin_pairs for i in pair])
    twin_plan = _merge_plan([[twin_weights[a], twin_weights[b]] for a, b in twin_pairs
                             if a in twin_weights and b in twin_weights])

    n_moves = sum(len(ms) for ms in moves.values())
    log.info("  %d (owner, paper) pairs checked; %d authorships move to %d owners; "
             "%d stubs merged; %d tracked twins merged; skipped %s",
             len(pairs), n_moves, len(moves), len(emptied), len(twin_plan), dict(skipped))
    for owner_id, ms in list(moves.items())[:SAMPLES]:
        stubs = collections.Counter((a["researcher_id"], _name(a)) for _, a, _ in ms)
        log.info("  owner %s %s <- %s", owner_id, _name(owners[owner_id]),
                 "; ".join(f"{sid} {nm} x{n}{' (merge)' if sid in emptied else ''}"
                           for (sid, nm), n in stubs.items()))
    _log_plan(twin_plan)

    applied = 0
    for owner_id, ms in moves.items():
        REPORT["route_page_papers_to_owner"].append(
            {"owner": owner_id, "moves": [{"paper": pid, "from": a["researcher_id"]} for pid, a, _ in ms]})

        def writes(cur, owner_id=owner_id, ms=ms):
            touched = {owner_id} | {a["researcher_id"] for _, a, _ in ms}
            pids = {pid for pid, _, _ in ms}
            _group().append(["rows", "authorship", ["id"],
                             [r for r in _select(cur, "authorship", "publication_id", pids)
                              if r["researcher_id"] in touched]])
            for pid, a, owner_order in ms:
                if owner_order is None:
                    cur.execute("UPDATE IGNORE authorship SET researcher_id = %s "
                                "WHERE researcher_id = %s AND publication_id = %s",
                                (owner_id, a["researcher_id"], pid))
                else:
                    cur.execute("UPDATE authorship SET author_order = %s "
                                "WHERE researcher_id = %s AND publication_id = %s",
                                (a["author_order"], owner_id, pid))
                cur.execute("DELETE FROM authorship WHERE researcher_id = %s AND publication_id = %s",
                            (a["researcher_id"], pid))
            for sid in {a["researcher_id"] for _, a, _ in ms} & emptied:
                _merge_with_backup(cur, owner_id, sid)
        if APPLY and _write(f"route to owner {owner_id}", writes):
            applied += 1
            refresh_has_top5_for([owner_id])
    twins_applied = _apply_merges("route_page_papers_to_owner_twins", twin_plan)
    twins_applied = twins_applied if APPLY else 0
    return {"pairs_checked": len(pairs), "authorships_moved": n_moves, "owners": len(moves),
            "papers": len({pid for ms in moves.values() for pid, _, _ in ms}),
            "stubs_merged": len(emptied), "tracked_twins_merged": len(twin_plan),
            **{f"skipped_{k}": v for k, v in skipped.items()},
            "applied_owners": applied, "applied_twins": twins_applied}


# ---------------------------------------------------------------- garbled names

# Hosts where many people have pages: only the person's own part of the path
# counts as their site (sites.google.com/view/<x>, github.com/<x>); on the
# rest (registries, social media, file hosts) only the exact URL counts.
_PATH_SITES = {"sites.google.com": 2, "github.com": 1}
_PLATFORM_HOSTS = (
    "google.com", "ssrn.com", "nber.org", "repec.org", "linkedin.com", "twitter.com", "x.com",
    "researchgate.net", "orcid.org", "dropbox.com", "youtube.com", "facebook.com", "wikipedia.org",
    "academia.edu", "scholar.archive.org", "sciencedirect.com", "cepr.org", "iza.org", "bsky.app",
    "dropboxusercontent.com", "semanticscholar.org", "openalex.org",
)


def _url_key(url: str) -> str:
    u = (url or "").strip().lower()
    u = u.split("://", 1)[-1].split("#", 1)[0]
    if u.startswith("www."):
        u = u[4:]
    return u.rstrip("/")


def site_key(url: str) -> str | None:
    """The part of a URL that belongs to one person, or None for platforms."""
    u = _url_key(url).split("?", 1)[0]
    host, _, path = u.partition("/")
    host = host.split(":", 1)[0]
    if host in _PATH_SITES:
        parts = [p for p in path.split("/") if p]
        need = _PATH_SITES[host]
        return f"{host}/{'/'.join(parts[:need])}" if len(parts) >= need else None
    if any(host == p or host.endswith("." + p) for p in _PLATFORM_HOSTS):
        return None
    return host or None


def _garbled_candidates(rows: list[dict]) -> list[tuple[dict, dict, set[str]]]:
    """(garbled record, clean record, repair kinds) for every name match."""
    from backend.database.garbled_names import (
        WILDCARD, _accent_tail_tokens, _known, _pattern, garbled_match, garbled_surname_key,
        is_garbled, surname_key,
    )
    clean_by_key: dict[str, list[dict]] = collections.defaultdict(list)
    garbled = []
    for r in rows:
        if is_garbled(r["first_name"], r["last_name"]):
            garbled.append(r)
            continue
        clean_by_key[surname_key(r["first_name"], r["last_name"])].append(r)
        if _accent_tail_tokens(r["first_name"]) or _accent_tail_tokens(r["last_name"]):
            garbled.append(r)  # may have lost a letter: Bourlè / Bourlès
    by_stem: dict[str, list[str]] = collections.defaultdict(list)
    for key in clean_by_key:
        by_stem[key[:-1]].append(key)
    out = []
    for g in garbled:
        key = garbled_surname_key(g["first_name"], g["last_name"])
        if WILDCARD in key:
            if _known(key) < 3:
                continue
            pattern = _pattern(key)
            keys = [k for k in clean_by_key if pattern.fullmatch(k)]
        else:
            keys = [key, *by_stem.get(key, [])]
        for k in keys:
            for c in clean_by_key.get(k, []):
                if c["id"] == g["id"]:
                    continue
                kinds = garbled_match(g["first_name"], g["last_name"], c["first_name"], c["last_name"])
                if kinds:
                    out.append((g, c, kinds))
    return out


def _evidence(pairs: list[tuple[dict, dict, set[str]]]
              ) -> tuple[dict[tuple[int, int], list[str]], set[tuple[int, int]]]:
    """Independent evidence that two records are one person, per (garbled, clean)
    id pair, and the pairs where the garbled record also has papers the clean
    one lacks."""
    ids = sorted({r["id"] for g, c, _ in pairs for r in (g, c)})
    papers: dict[int, set[int]] = collections.defaultdict(set)
    urls: dict[int, set[str]] = collections.defaultdict(set)
    sites: dict[int, set[str]] = collections.defaultdict(set)
    for chunk in _chunks(ids):
        ph = ",".join(["%s"] * len(chunk))
        for a in fetch_all(f"SELECT researcher_id, publication_id FROM authorship WHERE researcher_id IN ({ph})",
                           tuple(chunk)):
            papers[a["researcher_id"]].add(a["publication_id"])
        for u in fetch_all(f"SELECT researcher_id, url FROM researcher_urls WHERE researcher_id IN ({ph})",
                           tuple(chunk)):
            urls[u["researcher_id"]].add(_url_key(u["url"]))
            site = site_key(u["url"])
            if site:
                sites[u["researcher_id"]].add(site)
    out, partial = {}, set()
    for g, c, _ in pairs:
        ev = []
        shared = papers[g["id"]] & papers[c["id"]]
        if shared:
            ev.append(f"shared_papers={len(shared)}")
        if papers[g["id"]] - papers[c["id"]]:
            partial.add((g["id"], c["id"]))
        if urls[g["id"]] & urls[c["id"]]:
            ev.append("shared_url")
        elif sites[g["id"]] & sites[c["id"]]:
            ev.append("shared_site=" + sorted(sites[g["id"]] & sites[c["id"]])[0])
        if g.get("openalex_author_id") and g["openalex_author_id"] == c.get("openalex_author_id"):
            ev.append("same_openalex_id")
        out[(g["id"], c["id"])] = ev
    return out, partial


def _initials_only(r: dict) -> bool:
    """Given names are initials only ("M.", "J.-M."): one shared paper says less."""
    from backend.database.garbled_names import mask
    given = split_name(mask(r["first_name"]), mask(r["last_name"]))[0]
    return bool(given) and all(len(t) == 1 for t in given)


def merge_garbled_name_twins() -> dict:
    """Records whose name is a corrupted copy of another record's name
    ("Mich&le" / "Michèle", "Jos�" / "José", "Ã…smund" / "Åsmund",
    "Bourlè" / "Bourlès") merge into one record that carries the clean
    spelling, but only with independent evidence: a shared paper, a shared URL
    or personal site, or the same OpenAlex author ID. A name match alone, a
    corrupted record matching several clean ones, a given name that is only a
    lost letter ("‰. Fize"), a lost letter in a given name (André/Andrés are
    different names), and initials whose only evidence is some of their papers
    ("M. M\"ller" on a paper that also has Gernot Müller is not Max Müller)
    are listed for review."""
    rows = fetch_all("SELECT id, first_name, last_name, openalex_author_id FROM researchers")
    pairs = _garbled_candidates(rows)
    # A record that is itself the corrupted side of a pair is not a clean twin.
    garbled_ids = {g["id"] for g, _, _ in pairs}
    pairs = [(g, c, k) for g, c, k in pairs if c["id"] not in garbled_ids]
    evidence, partial = _evidence(pairs)
    by_garbled: dict[int, list[tuple[dict, dict, set[str]]]] = collections.defaultdict(list)
    for p in pairs:
        by_garbled[p[0]["id"]].append(p)

    review: dict[str, list[dict]] = collections.defaultdict(list)
    accepted: dict[int, list[tuple[dict, set[str], list[str]]]] = collections.defaultdict(list)
    for gid, options in sorted(by_garbled.items()):
        backed = [(g, c, k) for g, c, k in options if evidence[(g["id"], c["id"])]]
        entry = lambda g, c, k: {"garbled": {"id": g["id"], "name": _name(g)},  # noqa: E731
                                 "clean": {"id": c["id"], "name": _name(c)},
                                 "kinds": sorted(k), "evidence": evidence[(g["id"], c["id"])]}
        if not backed:
            review["no_evidence"].extend(entry(*o) for o in options)
        elif len(backed) > 1:
            review["several_clean_records"].extend(entry(*o) for o in backed)
        else:
            g, c, kinds = backed[0]
            if "unknown_token" in kinds:
                review["given_name_lost"].append(entry(g, c, kinds))
            elif "dropped_letter" in kinds and _dropped_in_given(g, c):
                review["given_name_dropped_letter"].append(entry(g, c, kinds))
            elif (_initials_only(g) and (g["id"], c["id"]) in partial
                  and all(e.startswith("shared_papers=") for e in evidence[(g["id"], c["id"])])):
                review["initials_some_papers_shared"].append(entry(g, c, kinds))
            else:
                accepted[c["id"]].append((g, kinds, evidence[(g["id"], c["id"])]))

    weights = _weights([i for cid, gs in accepted.items() for i in (cid, *(g["id"] for g, _, _ in gs))])
    plan = []
    for cid, gs in sorted(accepted.items()):
        clean = weights.get(cid)
        members = [weights[g["id"]] for g, _, _ in gs if g["id"] in weights]
        if not clean or not members:
            continue
        ranked = sorted([clean, *members], key=canonical_order)
        # Evidence per merged record: a garbled record's own pair, or for the
        # clean record (when a garbled one survives) the survivor's pair.
        info = {g["id"]: (sorted(k), ev) for g, k, ev in gs}
        per_dup = {d["id"]: info.get(d["id"], info.get(ranked[0]["id"])) for d in ranked[1:]}
        plan.append((ranked[0], ranked[1:], clean, per_dup))

    for reason, items in review.items():
        for item in items[:SAMPLES]:
            log.info("  review (%s): %s %r ~ %s %r %s %s", reason, item["garbled"]["id"], item["garbled"]["name"],
                     item["clean"]["id"], item["clean"]["name"], item["kinds"], item["evidence"])
        REPORT[f"merge_garbled_name_twins_review_{reason}"].extend(items)
    for keep, dups, clean, per_dup in plan[:SAMPLES]:
        log.info("  keep %s %r as %r <- %s", keep["id"], _name(keep), _name(clean),
                 "; ".join(f"{d['id']} {_name(d)!r} {per_dup[d['id']][0]} {per_dup[d['id']][1]}" for d in dups))

    applied = 0
    for keep, dups, clean, per_dup in plan:
        REPORT["merge_garbled_name_twins"].append(
            {"keep": keep["id"], "name": _name(clean),
             "merge": [{"id": d["id"], "name": _name(d)} for d in dups],
             "evidence": {str(i): ev for i, (_, ev) in per_dup.items()},
             "kinds": {str(i): k for i, (k, _) in per_dup.items()}})
        if not APPLY:
            continue

        def writes(cur, keep=keep, dups=dups, clean=clean):
            for d in dups:
                _merge_with_backup(cur, keep["id"], d["id"])
            cur.execute("SELECT first_name, last_name FROM researchers WHERE id = %s", (keep["id"],))
            row = cur.fetchone()
            for col, value in _clean_spelling(row, clean).items():
                if row[col] != value:
                    _group().append(["set", "researchers", col, [[keep["id"], row[col], value]]])
                    cur.execute(f"UPDATE researchers SET {col} = %s WHERE id = %s", (value, keep["id"]))
        applied += _write(f"merge_garbled_name_twins {keep['id']}", writes)

    dups = [d for _, ds, _, _ in plan for d in ds]
    return {"name_pairs": len(pairs), "pairs_with_evidence": sum(1 for v in evidence.values() if v),
            "clusters": len(plan), "records_merged": len(dups),
            "survivors_renamed": sum(1 for k, _, c, _ in plan if _name(k) != _name(c)),
            "tracked_records_merged": sum(1 for d in dups if d.get("n_urls")),
            "authorships_moved": sum(int(d.get("n_pubs") or 0) for d in dups),
            **{f"left_for_review_{k}": len(v) for k, v in sorted(review.items())},
            "applied": applied}


def _clean_spelling(after: dict, clean: dict) -> dict:
    """The name the survivor ends with: the clean record's spelling, except a
    given name the survivor (or the merge) spells out in full and that reads
    cleanly once repaired ("Juan" + "Juan S&eacute;bastián" -> "Juan Sébastián",
    "Renaud Bourlè" + "R. Bourlès" -> "Renaud Bourlès")."""
    from backend.database.garbled_names import WILDCARD, mask
    first = clean["first_name"]
    repaired = mask(after["first_name"])
    if WILDCARD not in repaired and repaired != first:
        rg, rs = split_name(repaired, clean["last_name"])
        cg, _ = split_name(first, clean["last_name"])
        if (len(repaired.rstrip(".")) > len(first.rstrip(".")) and len(rg) >= len(cg)
                and same_person(repaired, clean["last_name"], first, clean["last_name"])):
            first = repaired
    return {"first_name": first, "last_name": clean["last_name"]}


def _dropped_in_given(g: dict, c: dict) -> bool:
    """The lost letter is in a given name (André/Andrés), not the surname (Bourlè/Bourlès)."""
    from backend.database.garbled_names import _accent_tail_tokens, mask
    tails = _accent_tail_tokens(g["first_name"]) | _accent_tail_tokens(g["last_name"])
    given_g = split_name(mask(g["first_name"]), mask(g["last_name"]))[0]
    given_c = split_name(c["first_name"], c["last_name"])[0]
    return any(t in tails and t not in given_c and any(u[:-1] == t for u in given_c) for t in given_g)


# ---------------------------------------------------------------- #262

def _shared_pages() -> dict[str, str]:
    """Active URLs tracked for researchers with unrelated names."""
    shared = fetch_all(
        """SELECT DISTINCT ru.url, r.id, r.first_name, r.last_name
           FROM researcher_urls ru JOIN researchers r ON r.id = ru.researcher_id
           JOIN (SELECT url FROM researcher_urls GROUP BY url
                 HAVING COUNT(DISTINCT researcher_id) > 1 AND SUM(is_active) > 0) s ON s.url = ru.url""")
    by_url: dict[str, list[dict]] = collections.defaultdict(list)
    for r in shared:
        by_url[r["url"]].append(r)
    return {url: SHARED_PAGE for url, owners in by_url.items()
            if page_ownership_problem(owners, None) == SHARED_PAGE}


def _unnamed_pages(exclude: set[str]) -> dict[str, dict]:
    """Active pages that never name their owner: {url: {owner, page_type}}."""
    flagged: dict[str, dict] = {}
    # SQL prefilter (accent/case-insensitive collation): pages whose text and
    # HTML never contain the stored surname; the Python check then decides.
    candidates = fetch_all(
        """SELECT ru.id AS url_id, ru.url, ru.page_type, r.id AS researcher_id, r.first_name, r.last_name
           FROM researcher_urls ru
           JOIN researchers r ON r.id = ru.researcher_id
           JOIN html_content hc ON hc.url_id = ru.id
           WHERE ru.is_active = TRUE
             AND (hc.content IS NOT NULL OR hc.raw_html IS NOT NULL)
             AND COALESCE(hc.content, '') NOT LIKE CONCAT('%', r.last_name, '%')
             AND COALESCE(hc.raw_html, '') NOT LIKE CONCAT('%', r.last_name, '%')""")
    for chunk in _chunks(candidates, 200):
        ph = ",".join(["%s"] * len(chunk))
        pages = {p["url_id"]: p for p in fetch_all(
            f"SELECT url_id, content, raw_html FROM html_content WHERE url_id IN ({ph})",
            tuple(c["url_id"] for c in chunk))}
        for c in chunk:
            page = pages.get(c["url_id"]) or {}
            owner = [{"first_name": c["first_name"], "last_name": c["last_name"]}]
            if c["url"] not in exclude and page_ownership_problem(
                    owner, page.get("content"), page.get("raw_html"), c["url"], c["page_type"]) == OWNER_NOT_NAMED:
                flagged[c["url"]] = {"researcher_id": c["researcher_id"], "name": _name(c),
                                     "page_type": c["page_type"]}
    return flagged


def flag_unowned_pages() -> dict:
    """#262 review list: pages that never name their owner. Nothing is deleted
    or deactivated; --apply sets researcher_urls.ownership_flag, which lists
    them in the admin Health tab and stops position-0 owner credit from them."""
    pages = _unnamed_pages(set(_shared_pages()))
    for url, info in list(pages.items())[:SAMPLES]:
        log.info("  review: %s (%s, %s)", url, info["name"], info["page_type"])
    REPORT["flag_unowned_pages"] = [{"url": u, **info} for u, info in sorted(pages.items())]
    applied = 0
    if APPLY:
        for chunk in _chunks(sorted(pages), 200):
            def writes(cur, chunk=chunk):
                now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
                rows = _select(cur, "researcher_urls", "url", chunk, "id, ownership_flag, ownership_flagged_at")
                todo = [r for r in rows if r["ownership_flag"] != OWNER_NOT_NAMED]
                _group().append(["set", "researcher_urls", "ownership_flag",
                                 [[r["id"], r["ownership_flag"], OWNER_NOT_NAMED] for r in todo]])
                _group().append(["set", "researcher_urls", "ownership_flagged_at",
                                 [[r["id"], r["ownership_flagged_at"], now] for r in todo]])
                for r in todo:
                    cur.execute("UPDATE researcher_urls SET ownership_flag = %s, ownership_flagged_at = %s "
                                "WHERE id = %s", (OWNER_NOT_NAMED, now, r["id"]))
            applied += _write("flag unowned pages", writes)
    return {"urls_flagged_for_review": len(pages), "applied_chunks": applied}


def deactivate_shared_pages() -> dict:
    """#262: pages tracked for unrelated people stop being crawled; owner
    attachments (position 0) that came only from them are removed, and items
    left with no author that came only from them are deleted. Those items are
    other people's papers or news scraped from institutional list pages; no
    tracked author remains on them."""
    flagged = _shared_pages()
    urls = sorted(flagged)
    detached: list[tuple[int, int]] = []   # (researcher, paper) owner attachments to remove
    doomed: set[int] = set()
    events = 0
    if urls:
        url_owner = collections.defaultdict(set)
        for chunk in _chunks(urls, 500):
            ph = ",".join(["%s"] * len(chunk))
            for r in fetch_all(f"SELECT url, researcher_id FROM researcher_urls WHERE url IN ({ph})",
                               tuple(chunk)):
                url_owner[r["url"]].add(r["researcher_id"])
        flagged_set = set(urls)
        papers: dict[int, set[str]] = collections.defaultdict(set)
        for chunk in _chunks(urls, 500):
            ph = ",".join(["%s"] * len(chunk))
            for r in fetch_all(f"SELECT paper_id, url FROM paper_urls WHERE url IN ({ph})", tuple(chunk)):
                papers[r["paper_id"]].add(r["url"])
        pids = sorted(papers)
        all_urls: dict[int, set[str]] = collections.defaultdict(set)
        auth: dict[int, list[dict]] = collections.defaultdict(list)
        for chunk in _chunks(pids):
            ph = ",".join(["%s"] * len(chunk))
            for r in fetch_all(f"SELECT paper_id, url FROM paper_urls WHERE paper_id IN ({ph})", tuple(chunk)):
                all_urls[r["paper_id"]].add(r["url"])
            for r in fetch_all(f"SELECT publication_id, researcher_id, author_order FROM authorship "
                               f"WHERE publication_id IN ({ph})", tuple(chunk)):
                auth[r["publication_id"]].append(r)
        other_urls = collections.defaultdict(set)  # researcher -> their unflagged URLs
        owner_ids = sorted({rid for ids in url_owner.values() for rid in ids})
        for chunk in _chunks(owner_ids):
            ph = ",".join(["%s"] * len(chunk))
            for r in fetch_all(f"SELECT researcher_id, url FROM researcher_urls WHERE researcher_id IN ({ph})",
                               tuple(chunk)):
                if r["url"] not in flagged_set:
                    other_urls[r["researcher_id"]].add(r["url"])
        for pid in pids:
            via = {rid for u in papers[pid] for rid in url_owner[u]}
            remaining = []
            for a in auth[pid]:
                if (a["researcher_id"] in via and not a["author_order"]
                        and not (all_urls[pid] & other_urls[a["researcher_id"]])):
                    detached.append((a["researcher_id"], pid))
                else:
                    remaining.append(a)
            if not remaining and all_urls[pid] <= flagged_set:
                doomed.add(pid)
        for chunk in _chunks(sorted(doomed)):
            ph = ",".join(["%s"] * len(chunk))
            events += fetch_all(f"SELECT COUNT(*) AS n FROM feed_events WHERE paper_id IN ({ph})",
                                tuple(chunk))[0]["n"]

    for url in urls[:SAMPLES]:
        log.info("  %s: %s", flagged[url], url)
    REPORT["deactivate_shared_pages"] = [{"url": u, "reason": flagged[u]} for u in urls]
    REPORT["deactivate_shared_pages_papers_deleted"] = sorted(doomed)

    applied = 0
    if APPLY:
        for url in urls:
            def writes(cur, url=url):
                now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
                before = _select(cur, "researcher_urls", "url", [url])
                _group().append(["set", "researcher_urls", "is_active",
                                 [[r["id"], r["is_active"], 0] for r in before if r["is_active"]]])
                _group().append(["set", "researcher_urls", "deactivation_reason",
                                 [[r["id"], r["deactivation_reason"], flagged[url]] for r in before if r["is_active"]]])
                _group().append(["set", "researcher_urls", "deactivated_at",
                                 [[r["id"], r["deactivated_at"], now] for r in before if r["is_active"]]])
                cur.execute("""UPDATE researcher_urls SET is_active = FALSE, deactivated_at = %s,
                                 deactivation_reason = %s WHERE url = %s AND is_active = TRUE""",
                            (now, flagged[url], url))
            applied += _write(f"deactivate {url}", writes)
        for chunk in _chunks(detached, 500):
            def writes(cur, chunk=chunk):
                pairs = set(chunk)
                _group().append(["insert", "authorship",
                                 [r for r in _select(cur, "authorship", "publication_id", {p for _, p in chunk})
                                  if (r["researcher_id"], r["publication_id"]) in pairs
                                  and not r["author_order"]]])
                for rid, pid in chunk:
                    cur.execute("DELETE FROM authorship WHERE researcher_id = %s AND publication_id = %s "
                                "AND COALESCE(author_order, 0) = 0", (rid, pid))
            _write("detach owners", writes)
        for chunk in _chunks(sorted(doomed), 200):
            def writes(cur, chunk=chunk):
                ph = ",".join(["%s"] * len(chunk))
                cur.execute(f"SELECT id FROM papers WHERE id IN ({ph}) AND NOT EXISTS "
                            f"(SELECT 1 FROM authorship a WHERE a.publication_id = papers.id)", tuple(chunk))
                ids = [r["id"] for r in cur.fetchall()]
                if not ids:
                    return
                _capture_tree(cur, "papers", "id", ids, _group())
                cur.execute(f"DELETE FROM papers WHERE id IN ({','.join(['%s'] * len(ids))})", tuple(ids))
            _write("delete unowned items", writes)
        for rid in {rid for rid, _ in detached}:
            refresh_has_top5_for([rid])
    return {"urls_deactivated": len(urls),
            "owner_attachments_removed": len(detached),
            "papers_deleted": len(doomed), "feed_events_deleted": events, "applied_urls": applied}


# ---------------------------------------------------------------- "Null" surnames

_NAME_SUFFIX_RE = re.compile(r",?\s+(?:Jr|Sr|II|III|IV)\.?$")


def _null_name_fix(first_name: str, last_name: str) -> tuple[str, str] | None:
    """The real (given, surname) of a record stored with a placeholder part,
    or None when what is left is not a person's name."""
    if not is_null_name(last_name) or is_null_name(first_name):
        return None  # "Null Maltby", "Null Null": no given name to keep
    first_name = re.sub(r"\.(?=[^\W\d_]{2})", ". ", first_name or "")  # "F.Gutekunst"
    first_name = _NAME_SUFFIX_RE.sub("", first_name)  # "William A. Darity, Jr."
    split = split_full_name(first_name)
    if not split:
        return None
    given, surname = split
    # The same test new bylines get (digits, symbols, institutions, et al.).
    if is_bad_researcher_name(given, surname):
        return None
    return given, surname


def _rename_null_record(cur, r: dict, given: str, surname: str) -> None:
    """Give a placeholder record its real name (undone by --undo)."""
    cur.execute("SELECT first_name, last_name FROM researchers WHERE id = %s", (r["id"],))
    now = cur.fetchone()
    if not now or (now["first_name"], now["last_name"]) != (r["first_name"], r["last_name"]):
        raise RuntimeError(f"researcher {r['id']} changed since the plan")
    ops = _group()
    ops.append(["set", "researchers", "first_name", [[r["id"], r["first_name"], given]]])
    ops.append(["set", "researchers", "last_name", [[r["id"], r["last_name"], surname]]])
    cur.execute("UPDATE researchers SET first_name = %s, last_name = %s WHERE id = %s",
                (given, surname, r["id"]))


_TITLES = {"dr", "prof", "mr", "mrs", "ms", "sir"}


def _has_initial(given: str) -> bool:
    """A given name with an initial ("J.", "J.M.", "E-M."): a full name, not a
    double surname. Titles ("Dr.") and long strings (institutions) are not."""
    tokens = given.split()
    if len(tokens) > 3 or any(t.rstrip(".").casefold() in _TITLES for t in tokens):
        return False
    # A dotted initial only: a bare letter is as often an abbreviation
    # ("U Michigan", "S Nelson Mandela") as an initial, so those go to review.
    return any(len(t.replace(".", "").replace("-", "")) <= 2 and "." in t
               and t.replace(".", "").replace("-", "").isalpha() for t in tokens)


def repair_null_surnames() -> dict:
    """Records with a placeholder name part ("A. Kovacs" + "Null", "Null" +
    "Maltby"). The model returned the string "null" for a surname it could
    not separate; the pipeline now splits the full name instead
    (paper_saver._split_author) and refuses placeholders
    (is_bad_researcher_name). Each record whose first name is a full name is
    merged into the single existing record that name can only be (exact name,
    else one same_person match), renamed when there is none, and held for
    review when several fit. The rest (surname-only bylines, "Null Null",
    "29 Others", institutions) are hidden (researchers.hidden): they keep
    their authorship, but no author list, directory, search, follow, digest
    or name match shows them; papers and feed events stay. Records with a
    URL, follower or OpenAlex ID are never hidden, only held."""
    step = "repair_null_surnames"
    rows = fetch_all(
        """SELECT r.id, r.first_name, r.last_name, r.openalex_author_id,
                  (SELECT COUNT(*) FROM researcher_urls u WHERE u.researcher_id = r.id) AS n_urls,
                  (SELECT COUNT(*) FROM user_follows f WHERE f.researcher_id = r.id) AS n_follows,
                  (SELECT COUNT(*) FROM authorship a WHERE a.researcher_id = r.id) AS n_pubs
           FROM researchers r
           WHERE r.hidden = FALSE
             AND (LOWER(TRIM(r.last_name)) IN ({_PLACEHOLDERS})
                  OR LOWER(TRIM(r.first_name)) IN ({_PLACEHOLDERS}))
           ORDER BY r.id""".format(_PLACEHOLDERS=", ".join(f"'{w}'" for w in sorted(_NULL_NAMES))))
    fixes = {r["id"]: _null_name_fix(r["first_name"], r["last_name"]) for r in rows}
    surnames = sorted({f[1] for f in fixes.values() if f})
    by_surname: dict[str, list[dict]] = collections.defaultdict(list)
    for chunk in _chunks(surnames, 500):
        ph = ",".join(["%s"] * len(chunk))
        for c in fetch_all(f"SELECT id, first_name, last_name FROM researchers "
                           f"WHERE last_name IN ({ph}) AND hidden = FALSE", tuple(chunk)):
            by_surname[c["last_name"].casefold()].append(c)

    merges, renames, hides = [], [], []
    held: dict[str, list] = collections.defaultdict(list)
    for r in rows:
        fix = fixes[r["id"]]
        if fix is None:
            if r["n_urls"] or r["n_follows"] or r["openalex_author_id"]:
                held["not_a_name_but_tracked"].append(r)
            else:
                hides.append(r)
            continue
        given, surname = fix
        candidates = [c for c in by_surname.get(surname.casefold(), []) if c["id"] != r["id"]]
        exact = sorted((c for c in candidates if c["first_name"] == given), key=lambda c: c["id"])
        fitting = exact[:1] or [c for c in candidates
                                if same_person(given, surname, c["first_name"], c["last_name"])]
        if len(fitting) == 1:
            merges.append((fitting[0], r, given, surname))
        elif fitting:
            held["several_matching_records"].append(r)
        elif _has_initial(given):
            renames.append((r, given, surname))
        else:
            # "Mendez Acosta", "Paes de Barros", "Roth Tran": a double surname
            # or a full name; only a person can tell.
            held["no_existing_record_not_an_initial"].append(r)
            REPORT[step].append({"review": r["id"], "name": _name(r),
                                 "if_full_name": f"{given} {surname}"})
    # Two placeholder records for one name ("A. Kovacs Null" twice): the first
    # is renamed, the others merge into it afterwards.
    first_of: dict[tuple[str, str], dict] = {}
    twins = []
    for r, given, surname in list(renames):
        key = (given.casefold(), surname.casefold())
        if key in first_of:
            renames.remove((r, given, surname))
            twins.append((first_of[key], r, given, surname))
        else:
            first_of[key] = r

    # Papers whose every author is hidden afterwards: listed without authors.
    no_visible_author: list[int] = []
    hidden_ids = [r["id"] for r in hides]
    for chunk in _chunks(hidden_ids, 500):
        ph = ",".join(["%s"] * len(chunk))
        no_visible_author += [int(x["publication_id"]) for x in fetch_all(
            f"""SELECT a.publication_id FROM authorship a
                JOIN researchers r ON r.id = a.researcher_id
                WHERE a.publication_id IN (SELECT publication_id FROM authorship
                                           WHERE researcher_id IN ({ph}))
                GROUP BY a.publication_id
                HAVING SUM(r.hidden = FALSE AND a.researcher_id NOT IN ({ph})) = 0""",
            tuple(chunk) + tuple(chunk))]
    no_visible_author = sorted(set(no_visible_author))
    if no_visible_author:
        REPORT[step].append({"papers_left_without_visible_authors": no_visible_author})

    for keep, r, given, surname in merges[:SAMPLES]:
        log.info("  merge %s %r -> %s %s", r["id"], _name(r), keep["id"], _name(keep))
    for r, given, surname in renames[:SAMPLES]:
        log.info("  rename %s %r -> %r", r["id"], _name(r), f"{given} {surname}")
    for r in hides[:SAMPLES]:
        log.info("  hide %s %r (pubs=%s)", r["id"], _name(r), r["n_pubs"])
    if no_visible_author:
        log.info("  papers left with no visible author: %s", no_visible_author[:SAMPLES])
    for reason, items in held.items():
        for r in items[:5]:
            log.info("  hold (%s) %s %r", reason, r["id"], _name(r))

    applied = collections.Counter()
    touched: set[int] = set()
    renamed: set[int] = set()
    for keep, r, given, surname in merges:
        REPORT[step].append({"merge": r["id"], "name": _name(r), "into": keep["id"],
                             "into_name": _name(keep)})

        def writes(cur, keep=keep, r=r, given=given, surname=surname):
            # Renamed first, so the merge compares real names ("J." + "Jane").
            _rename_null_record(cur, r, given, surname)
            _merge_with_backup(cur, keep["id"], r["id"])
        if _write(f"{step} merge {r['id']}", writes):
            applied["merged"] += 1
            touched.add(keep["id"])
    for r, given, surname in renames:
        REPORT[step].append({"rename": r["id"], "from": _name(r), "to": f"{given} {surname}"})

        def writes(cur, r=r, given=given, surname=surname):
            _rename_null_record(cur, r, given, surname)
        if _write(f"{step} rename {r['id']}", writes):
            applied["renamed"] += 1
            renamed.add(r["id"])
    for keep, r, given, surname in twins:
        REPORT[step].append({"merge": r["id"], "name": _name(r), "into": keep["id"],
                             "into_name": f"{given} {surname}"})
        if APPLY and keep["id"] not in renamed:
            continue  # its twin kept the placeholder name: leave this one for a re-run

        def writes(cur, keep=keep, r=r, given=given, surname=surname):
            _rename_null_record(cur, r, given, surname)
            _merge_with_backup(cur, keep["id"], r["id"])
        if _write(f"{step} merge {r['id']}", writes):
            applied["merged"] += 1
            touched.add(keep["id"])
    for r in hides:
        REPORT[step].append({"hide": r["id"], "name": _name(r), "authorships": r["n_pubs"]})

        def writes(cur, r=r):
            cur.execute("SELECT first_name, last_name, hidden FROM researchers WHERE id = %s", (r["id"],))
            now = cur.fetchone()
            if not now or (now["first_name"], now["last_name"]) != (r["first_name"], r["last_name"]):
                raise RuntimeError(f"researcher {r['id']} changed since the plan")
            if now["hidden"]:
                return
            _group().append(["set", "researchers", "hidden", [[r["id"], 0, 1]]])
            cur.execute("UPDATE researchers SET hidden = TRUE WHERE id = %s", (r["id"],))
        if _write(f"{step} hide {r['id']}", writes):
            applied["hidden"] += 1
    if APPLY and touched:
        refresh_has_top5_for(sorted(touched))

    return {"records": len(rows),
            "merge_into_existing": len(merges),
            "rename": len(renames),
            "merge_into_renamed_twin": len(twins),
            "hide_not_a_name": len(hides),
            "authorships_moved": sum(int(r["n_pubs"] or 0) for _, r, _, _ in merges + twins),
            "authorships_of_hidden": sum(int(r["n_pubs"] or 0) for r in hides),
            "papers_left_without_visible_authors": len(no_visible_author),
            **{f"held_{k}": len(v) for k, v in held.items()},
            "applied_merged": applied["merged"], "applied_renamed": applied["renamed"],
            "applied_hidden": applied["hidden"]}


# ---------------------------------------------------------------- name splits

SPLIT_EVIDENCE: dict[int, dict] = {}  # --split-evidence: id -> resolve_name_splits.py row


def _split_fix(first_name: str, last_name: str, evidence: dict | None = None) -> tuple[str, str, str]:
    """(given, surname, why) for a stored name split at the wrong place, or ("", "", "") when it
    is right or cannot be settled; why starting with "hold" means a person should look.

    One possible split (backend.name_split.candidate_boundaries): initials stored in the surname
    ("Colin | F. Camerer"), a particle or capital initial read as a connector ("James | E Rauch")
    or a particle left in the given name ("Andreia Inamorato dos | Santos"). Otherwise only a
    resolved row of resolve_name_splits.py (--split-evidence) for this exact name counts:
    "Roberto Cazzolla | Gatti" -> "Roberto | Cazzolla Gatti" from Crossref and OpenAlex.
    """
    tokens = f"{first_name} {last_name}".split()
    if len(tokens) < 3 or len(tokens) > 6 or any(not re.search(r"\w", t) for t in tokens):
        return "", "", ""
    if any(t.startswith("(") != t.endswith(")") for t in tokens):
        return "", "", ""  # a note in brackets: "Richardson (nee Murfet)"
    if any(t.endswith(",") and not all(u.casefold().rstrip(",") in {"jr", "jr.", "sr", "sr."}
                                       for u in tokens[i + 1:]) for i, t in enumerate(tokens)):
        return "", "", ""  # "K. S. G, de Souza"
    if "al" in first_name.split()[1:] or "et" in tokens:
        return "", "", ""  # "Rohan al | Kekre": left over from "et al."
    if len({_script(t) for t in tokens} - {""}) > 1:
        return "", "", ""  # mixed scripts: "Martí 그리고 Mestieri" is not a name to re-split
    stored = len(first_name.split())
    boundaries = candidate_boundaries(tokens)
    if not boundaries:
        return "", "", ""
    target = None
    why = ""
    if len(boundaries) == 1:
        target, why = boundaries[0], "only one split"
    elif evidence and " ".join(evidence.get("name", "").split()) == " ".join(tokens) \
            and str(evidence.get("held")) == "False":
        k = len((evidence.get("first") or "").split())
        if k in boundaries and " ".join(tokens[:k]) == evidence.get("first"):
            target, why = k, f"evidence {evidence.get('votes', '')}"
    if target is None and stored not in boundaries:
        # The nearest valid split: initials join the given name ("Joshua | S. Graff
        # Zivin" -> "Joshua S. | Graff Zivin"), a trailing particle joins the
        # surname ("Karl de | Fine Licht" -> "Karl | de Fine Licht").
        left = [k for k in boundaries if k < stored]
        target = left[-1] if stored > boundaries[0] and left else boundaries[0]
        why = "particle in the given name" if left and stored > boundaries[0] else "only one split"
    if target is None or target == stored:
        return "", "", ""
    moved = tokens[min(stored, target):max(stored, target)]
    if target > stored and any(is_name_particle(t) for t in moved):
        return "", "", ""  # "de Lara Resende" keeps its particle
    if target < stored and not why.startswith("evidence") and any(
            tokens[j].lower() in _LOWERCASE_PARTICLES and tokens[j] != tokens[j].lower()
            for j in range(target, stored)):
        # Only a lower-case particle leaves the given name: "Hai Van Hoang" and
        # "Miao Ben Zhang" are given names, not "van" or "ben".
        return "", "", ""
    if why.startswith("evidence"):
        # A double surname changes only with a given/family record (Crossref,
        # schema.org): OpenAlex alternatives are generated and point both ways
        # ("Katharina Spiess, C.", "Andrew Hallett" for Andrew Hughes Hallett).
        try:
            records = json.loads(evidence.get("record_votes") or "{}")
        except ValueError:
            records = {}
        mine = records.get(f"{' '.join(tokens[:target])} | {' '.join(tokens[target:])}", 0)
        if not mine or any(v * 2 > mine for k, v in records.items()
                           if k != f"{' '.join(tokens[:target])} | {' '.join(tokens[target:])}"):
            return "", "", ""
    given_tokens = tokens[:target]
    if target > stored:
        # "David F. | F. Larcker", "Andrew C. W. | C. W. Myers": initials written twice.
        repeat = len(moved)
        while repeat and [t.rstrip(".") for t in tokens[stored - repeat:stored]] \
                != [t.rstrip(".") for t in moved[:repeat]]:
            repeat -= 1
        given_tokens = tokens[:stored] + moved[repeat:]
    given, surname = " ".join(given_tokens), " ".join(tokens[target:])
    if is_bad_researcher_name(given, surname) or all(is_name_particle(t) for t in surname.split()):
        return given, surname, "hold: not a name after the split"
    if any(len(t) == 1 and t.islower() and t not in "yie" for t in tokens):
        return given, surname, "hold: not a name after the split"  # "J ø rgensen"
    if any(t in {"E", "Y", "I"} for t in tokens[2:-1]):
        # "Gerard Padró I Miquel" (a connector) or "Johnny Noe E Ravalo" (an initial).
        return given, surname, "hold: capital I/E/Y may join two surnames"
    if why.startswith("evidence"):
        # Records point both ways often enough ("Wei-Chiang Samuelson | Hong" has
        # Crossref rows as "Samuelson Hong"; Iberian double surnames filed under the
        # last one): a double surname is listed for a person to decide, never changed.
        return given, surname, "hold: double surname from records"
    if target > stored and not all(_is_initial_token(t) for t in moved):
        # A full name moving out of the surname: "Alexandru Nichifor | László Á. Kóczy".
        return given, surname, "hold: may be two people"
    if target > stored and all(_is_initial_token(t) for t in moved):
        # Initials move to the given name. Two people fused into one record
        # ("Fabio Trojani | D. La Vecchia", "L. Mungo | A. Scott") look the same.
        full_words = [t for t in first_name.split() if not _is_initial_token(t)]
        initial_then_word = any(_is_initial_token(a) and not _is_initial_token(b)
                                for a, b in zip(first_name.split(), first_name.split()[1:]))
        if len(full_words) > 1 or initial_then_word:
            return given, surname, "hold: may be two people"
    surname_words = {w.casefold() for w in surname.split()}
    if any(w.casefold() in surname_words for w in given.split() if not _is_initial_token(w)):
        return given, surname, "hold: surname repeated in the given name"
    return given, surname, why


def _script(token: str) -> str:
    """"latin", "hangul", "cjk", ... for the token's first letter ("" if it has none)."""
    for ch in token:
        if ch.isalpha():
            name = unicodedata.name(ch, "")
            return name.split()[0].lower() if name else ""
    return ""


_INITIAL_TOKEN = re.compile(r"[^\W\d_](?:\.?-?[^\W\d_])?\.?|[^\W\d_]\.(?:[^\W\d_]\.)+", re.UNICODE)


def _is_initial_token(token: str) -> bool:
    """"F.", "H.W.", "E" — not "St.", which starts a surname."""
    return bool(_INITIAL_TOKEN.fullmatch(token)) and not is_name_particle(token)


def repair_name_splits() -> dict:
    """Names split at the wrong place: given names or initials stored in the surname
    ("Colin | F. Camerer"), a capital initial read as a connector ("James | E Rauch"), a
    particle left in the given name, and double surnames cut short ("Roberto Cazzolla |
    Gatti"), the last only listed for review (with --split-evidence). Each record is renamed; when another
    record already has the corrected name exactly, the two merge (the survivor by URLs,
    followers, OpenAlex ID, papers) unless their OpenAlex IDs differ. Records another
    record only fits loosely ("Colin F. Camerer" and "Colin Camerer") are renamed and
    listed as possible duplicates, not merged."""
    step = "repair_name_splits"
    # Short primary-key ranges, counts only for the records that change: a long
    # scan would hold metadata locks a deploy migration waits on.
    rows = []
    top = (fetch_all("SELECT MAX(id) AS m FROM researchers") or [{}])[0].get("m") or 0
    for lo in range(0, top + 1, 20000):
        rows += fetch_all(
            """SELECT id, first_name, last_name, openalex_author_id FROM researchers
               WHERE id >= %s AND id < %s AND hidden = FALSE
                 AND (first_name LIKE '%% %%' OR last_name LIKE '%% %%')
               ORDER BY id""", (lo, lo + 20000))
    fixes = {}
    held: dict[str, list] = collections.defaultdict(list)
    kinds = collections.Counter()
    for r in rows:
        given, surname, why = _split_fix(r["first_name"], r["last_name"], SPLIT_EVIDENCE.get(r["id"]))
        if not why:
            continue
        if why.startswith("hold"):
            held[why].append(r)
            REPORT[step].append({"hold": r["id"], "name": f"{r['first_name']} | {r['last_name']}",
                                 "if_split": f"{given} | {surname}", "why": why})
            continue
        fixes[r["id"]] = (given, surname, why)
        kinds[why.split(" {")[0]] += 1
    surnames = sorted({f[1] for f in fixes.values()})
    by_surname: dict[str, list[dict]] = collections.defaultdict(list)
    for chunk in _chunks(surnames, 500):
        ph = ",".join(["%s"] * len(chunk))
        for c in fetch_all(f"SELECT id, first_name, last_name, openalex_author_id FROM researchers "
                           f"WHERE last_name IN ({ph}) AND hidden = FALSE", tuple(chunk)):
            by_surname[c["last_name"].casefold()].append(c)
    weights: dict[int, dict] = {}
    renames, merges, loose = [], [], []
    for r in rows:
        if r["id"] not in fixes:
            continue
        given, surname, why = fixes[r["id"]]
        others = [c for c in by_surname.get(surname.casefold(), []) if c["id"] != r["id"]]
        exact = sorted((c for c in others if c["first_name"].casefold() == given.casefold()),
                       key=lambda c: c["id"])
        if exact:
            other = exact[0]
            if r["openalex_author_id"] and other["openalex_author_id"] \
                    and r["openalex_author_id"] != other["openalex_author_id"]:
                held["hold: same name, different OpenAlex IDs"].append(r)
                continue
            merges.append((r, other, given, surname, why))
            continue
        renames.append((r, given, surname, why))
        fits = [c["id"] for c in others if same_person(given, surname, c["first_name"], c["last_name"])]
        if fits:
            loose.append((r["id"], f"{given} {surname}", fits))
            REPORT[step].append({"possible_duplicate": r["id"], "name": f"{given} {surname}", "of": fits})
    if merges:
        weights.update(_weights([i for m in merges for i in (m[0]["id"], m[1]["id"])]))

    for r, given, surname, why in renames[:SAMPLES]:
        log.info("  rename %s %r -> %r (%s)", r["id"], f"{r['first_name']} | {r['last_name']}",
                 f"{given} | {surname}", why)
    for r, other, given, surname, why in merges[:SAMPLES]:
        log.info("  rename+merge %s %r -> %r with %s", r["id"], f"{r['first_name']} | {r['last_name']}",
                 f"{given} | {surname}", other["id"])
    for reason, items in held.items():
        for r in items[:5]:
            log.info("  %s: %s %r", reason, r["id"], f"{r['first_name']} | {r['last_name']}")

    applied = collections.Counter()
    touched: set[int] = set()
    for r, given, surname, why in renames:
        REPORT[step].append({"rename": r["id"], "from": f"{r['first_name']} | {r['last_name']}",
                             "to": f"{given} | {surname}", "why": why})

        def writes(cur, r=r, given=given, surname=surname):
            _rename_null_record(cur, r, given, surname)
        if _write(f"{step} rename {r['id']}", writes):
            applied["renamed"] += 1
    done: set[int] = set()
    for r, other, given, surname, why in merges:
        if r["id"] in done or other["id"] in done:
            continue  # twins of twins: the next run sees the merged record
        keep, gone = sorted([weights.get(r["id"], r), weights.get(other["id"], other)],
                            key=canonical_order)
        REPORT[step].append({"merge": gone["id"], "into": keep["id"],
                             "from": f"{r['first_name']} | {r['last_name']}", "to": f"{given} | {surname}"})

        def writes(cur, r=r, keep=keep, gone=gone, given=given, surname=surname):
            _rename_null_record(cur, r, given, surname)
            _merge_with_backup(cur, keep["id"], gone["id"])
        if _write(f"{step} merge {gone['id']}", writes):
            applied["merged"] += 1
            touched.add(keep["id"])
        done |= {r["id"], other["id"]}
    if APPLY and touched:
        refresh_has_top5_for(sorted(touched))
    return {"records": len(rows),
            **{f"rename_{k.replace(' ', '_')}": v for k, v in kinds.items()},
            "rename": len(renames), "rename_and_merge": len(merges),
            "renamed_possible_duplicates": len(loose),
            **{k.replace(": ", "_").replace(" ", "_").replace(",", ""): len(v) for k, v in held.items()},
            "applied_renamed": applied["renamed"], "applied_merged": applied["merged"]}


STEP_ORDER = [
    strip_repeated_surnames,
    merge_openalex_twins,
    clear_conflicting_openalex_ids,
    merge_shared_url_twins,
    merge_garbled_name_twins,
    route_page_papers_to_owner,
    deactivate_shared_pages,
    flag_unowned_pages,
    repair_null_surnames,
    repair_name_splits,
]
STEPS = {fn.__name__: fn for fn in STEP_ORDER}


def main(argv=None) -> dict:
    global APPLY
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument("--steps", help=f"comma-separated subset of: {', '.join(STEPS)}")
    parser.add_argument("--report", help="write every planned action to this JSON file")
    parser.add_argument("--backup", help="with --apply: append the rows each change replaces to this "
                                         "JSON-lines file (required)")
    parser.add_argument("--undo", metavar="BACKUP", help="restore a --backup file, newest change first "
                                                         "(dry run unless --apply; narrow with --steps/--units)")
    parser.add_argument("--units", help="with --undo: unit numbers to restore, e.g. 3,5-9")
    parser.add_argument("--split-evidence", help="repair_name_splits: CSV from scripts/resolve_name_splits.py "
                                                 "with an id column; double surnames change only with it")
    args = parser.parse_args(argv)
    if args.split_evidence:
        import csv
        with open(args.split_evidence, newline="", encoding="utf-8") as fh:
            SPLIT_EVIDENCE.update({int(row["id"]): row for row in csv.DictReader(fh) if row.get("id")})
    APPLY = args.apply
    global BACKUP, CURRENT_STEP
    if args.undo:
        log.info("=== repair_researcher_identity --undo %s (%s) ===", args.undo, "APPLY" if APPLY else "DRY RUN")
        steps = {x.strip() for x in args.steps.split(",") if x.strip()} if args.steps else None
        counts = undo(args.undo, steps, _parse_units(args.units))
        log.info("  %s", counts)
        return {"undo": counts}
    if APPLY and not args.backup:
        parser.error("--apply requires --backup PATH (restore later with --undo PATH --apply)")
    BACKUP = Backup(args.backup) if APPLY else None

    selected = STEP_ORDER
    if args.steps:
        requested = [s.strip() for s in args.steps.split(",") if s.strip()]
        unknown = [s for s in requested if s not in STEPS]
        if unknown:
            parser.error(f"unknown steps: {unknown}")
        selected = [fn for fn in STEP_ORDER if fn.__name__ in requested]

    mode = "APPLY" if APPLY else "DRY RUN"
    log.info("=== repair_researcher_identity (%s) ===", mode)
    summary = {}
    for fn in selected:
        log.info("\n--- %s ---", fn.__name__)
        started = time.time()
        CURRENT_STEP = fn.__name__
        summary[fn.__name__] = fn()
        log.info("  %s  (%.0fs)", summary[fn.__name__], time.time() - started)
    log.info("\n=== summary (%s) ===", mode)
    for name, counts in summary.items():
        log.info("  %-32s %s", name, counts)
    if args.report:
        Path(args.report).write_text(json.dumps({"mode": mode, "summary": summary, "actions": REPORT},
                                                indent=1, default=str))
    return summary


if __name__ == "__main__":
    main()
