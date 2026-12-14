"""Canonical institutions in the database.

``researchers.affiliation`` keeps the string as found; ``researchers.institution_id``
points to one ``institutions`` row per match key (see ``backend/institutions.py``).
New affiliations are resolved when they are written; existing rows are filled
by ``scripts/harmonize_institutions.py``. Filters and options read the
canonical name, and fall back to the raw affiliation for rows not resolved yet.
"""
from __future__ import annotations

import logging
from typing import Callable

from backend.database.connection import execute_query, fetch_one
from backend.database.search_helpers import escape_like as _escape_like
from backend.institutions import CURATED, canonical_institution

logger = logging.getLogger(__name__)

# Display name of a researcher's institution, for SELECTs that LEFT JOIN
# institutions i ON i.id = r.institution_id.
DISPLAY_AFFILIATION = "COALESCE(i.name, r.affiliation)"
INSTITUTION_JOIN = "LEFT JOIN institutions i ON i.id = r.institution_id"

_SELECT_ID = "SELECT id FROM institutions WHERE name_key = %s"
_INSERT = "INSERT IGNORE INTO institutions (name, name_key, curated) VALUES (%s, %s, %s)"


def _row_id(row) -> int | None:
    if not row:
        return None
    return row["id"] if isinstance(row, dict) else row[0]


def institution_id_for(
    affiliation: str | None,
    *,
    fetch_one_fn: Callable = fetch_one,
    execute_fn: Callable = execute_query,
) -> int | None:
    """The institutions.id for an affiliation, creating the row if needed."""
    canonical = canonical_institution(affiliation)
    if canonical is None:
        return None
    name, key = canonical
    found = _row_id(fetch_one_fn(_SELECT_ID, (key,)))
    if found is not None:
        return found
    # INSERT IGNORE: a concurrent writer may have added the key meanwhile.
    execute_fn(_INSERT, (name, key, name in CURATED))
    return _row_id(fetch_one_fn(_SELECT_ID, (key,)))


def cursor_institution_id(cursor, affiliation: str | None) -> int | None:
    """institution_id_for inside the caller's transaction (no commit)."""
    def _one(sql, params):
        cursor.execute(sql, params)
        return cursor.fetchone()

    def _exec(sql, params):
        cursor.execute(sql, params)
        return cursor.lastrowid

    return institution_id_for(affiliation, fetch_one_fn=_one, execute_fn=_exec)


def sync_researcher_institution(researcher_id: int, cursor=None) -> None:
    """Point researchers.institution_id at its affiliation's institution.

    Never raises: a missing institution only costs grouping, so writers of
    affiliations call this after their own update without risking it.
    """
    try:
        if cursor is None:
            row = fetch_one("SELECT affiliation FROM researchers WHERE id = %s", (researcher_id,))
            affiliation = row["affiliation"] if row else None
            inst_id = institution_id_for(affiliation)
            execute_query("UPDATE researchers SET institution_id = %s WHERE id = %s", (inst_id, researcher_id))
        else:
            cursor.execute("SELECT affiliation FROM researchers WHERE id = %s", (researcher_id,))
            row = cursor.fetchone()
            affiliation = (row["affiliation"] if isinstance(row, dict) else row[0]) if row else None
            inst_id = cursor_institution_id(cursor, affiliation)
            cursor.execute("UPDATE researchers SET institution_id = %s WHERE id = %s", (inst_id, researcher_id))
    except Exception as exc:  # noqa: BLE001 - see docstring
        logger.warning("Could not set institution for researcher %s: %s", researcher_id, exc)


def institution_filter(values: list[str], alias: str = "r") -> tuple[str, list]:
    """SQL condition matching researchers at any of the given institutions.

    A value matches an institution by its display name or by its key, so
    "DIW", "DIW Berlin" and "German Institute for Economic Research" find the
    same researchers, and "York University" does not find "New York
    University". Rows whose institution is not resolved yet keep the old
    substring match on the raw affiliation.
    """
    values = [v.strip() for v in values if v and v.strip()]
    if not values:
        return "TRUE", []
    keys = [c[1] for c in (canonical_institution(v) for v in values) if c]
    names_ph = ", ".join(["%s"] * len(values))
    params: list = list(values)
    lookup = f"name IN ({names_ph})"
    if keys:
        lookup += f" OR name_key IN ({', '.join(['%s'] * len(keys))})"
        params.extend(keys)
    likes = " OR ".join([f"{alias}.affiliation LIKE %s"] * len(values))
    params.extend(f"%{_escape_like(v)}%" for v in values)
    sql = (
        f"({alias}.institution_id IN (SELECT id FROM institutions WHERE {lookup}) "
        f"OR ({alias}.institution_id IS NULL AND ({likes})))"
    )
    return sql, params
