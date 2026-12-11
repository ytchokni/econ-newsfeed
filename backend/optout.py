"""Remove a researcher who asked to be removed, and keep them removed.

Opting out deletes the researcher row. Foreign keys cascade to their URLs,
cached HTML and HTML snapshots, authorships, follows, JEL codes, Searlo
discoveries and researcher snapshots. Papers that no other *tracked* researcher
(one with a crawled URL) lists are deleted with their feed events; co-authored
papers that another tracked researcher lists stay, without the authorship link
and without pointing back at the removed researcher's pages.

What remains is a hash-only tombstone (``researcher_optouts``,
``researcher_optout_urls`` and ``researcher_optout_names``) that refuses
re-creation through co-author extraction, URL imports, Searlo approvals and the
site miner (whose enqueue and preflight read the hashed tables). No plaintext
name or page address of the researcher is kept: their site-miner candidates and
lookup checkpoints are deleted, and their page addresses are cleared from kept
papers' URL lists, paper snapshots and the LLM usage log.
"""
from __future__ import annotations

import json
import logging

from backend.database.connection import get_connection
from backend.database.optouts import (
    full_name_hash,
    name_hash,
    name_variant_hashes,
    url_hash,
    url_key_hash,
)

logger = logging.getLogger(__name__)

# site_mining_sources kinds whose url names one person's page or profile
# (directory and registry index pages list many people and are kept).
_PERSONAL_SOURCE_KINDS = ("cached", "repec_author")


def _in(values) -> str:
    return ",".join(["%s"] * len(values))


def _table_exists(cursor, table: str) -> bool:
    cursor.execute(
        "SELECT COUNT(*) AS n FROM information_schema.tables "
        "WHERE table_schema = DATABASE() AND table_name = %s", (table,),
    )
    return cursor.fetchone()["n"] > 0


def _row_urls(row: dict) -> list[str]:
    """Every URL a site_mining_candidates row holds in plaintext."""
    values = [row.get("url"), row.get("source_url")]
    pages = row.get("urls")
    if isinstance(pages, (str, bytes)):
        try:
            pages = json.loads(pages)
        except (ValueError, TypeError):
            pages = []
    if isinstance(pages, list):
        values += [p.get("url") for p in pages if isinstance(p, dict)]
    return [v for v in values if v]


def _miner_rows_for(cursor, researcher_id: int, full_name: str, url_strings: list[str]) -> list[dict]:
    """Site-miner candidates about this person: theirs, or naming them or their pages."""
    from backend.discovery.mining_policy import url_key

    keys = {k for k in (url_key(u) for u in url_strings) if k}
    name = full_name_hash(full_name)
    cursor.execute(
        """SELECT id, researcher_id, name, url, source_url, urls FROM site_mining_candidates
           WHERE researcher_id = %s OR researcher_id IS NULL""",
        (researcher_id,),
    )
    return [
        row for row in cursor.fetchall()
        if row["researcher_id"] == researcher_id
        or full_name_hash(row.get("name") or "") == name
        or any(url_key(u) in keys for u in _row_urls(row))
    ]


def _source_keys(urls: set[str], openalex_author_id: str | None) -> list[str]:
    """site_mining_sources keys of lookups about this person."""
    from backend.discovery.mining_store import source_key

    keys = [source_key(kind, u) for u in sorted(urls) for kind in _PERSONAL_SOURCE_KINDS]
    if openalex_author_id:
        keys.append(source_key("openalex_orcid", "openalex:" + openalex_author_id))
    return keys


def opt_out_researcher(researcher_id: int, *, apply: bool = False) -> dict:
    """Remove a researcher and tombstone them. Dry run unless ``apply``."""
    conn = get_connection()
    try:
        cursor = conn.cursor(dictionary=True, buffered=True)
        if apply:
            # DDL commits implicitly, so it must run before the transaction.
            from backend.discovery.mining_store import ensure_mining_tables
            ensure_mining_tables(cursor)
        conn.rollback()
        conn.start_transaction()

        cursor.execute(
            "SELECT id, first_name, last_name, openalex_author_id FROM researchers"
            " WHERE id = %s FOR UPDATE",
            (researcher_id,),
        )
        person = cursor.fetchone()
        if person is None:
            raise LookupError(f"Researcher {researcher_id} not found")
        name = f"{person['first_name']} {person['last_name']}"

        cursor.execute(
            "SELECT id, url, page_type FROM researcher_urls WHERE researcher_id = %s ORDER BY id",
            (researcher_id,),
        )
        urls = cursor.fetchall()
        url_strings = [u["url"] for u in urls]

        cursor.execute(
            """SELECT a.publication_id AS id,
                      EXISTS (SELECT 1 FROM authorship o
                              JOIN researcher_urls ru ON ru.researcher_id = o.researcher_id
                              WHERE o.publication_id = a.publication_id
                                AND o.researcher_id <> a.researcher_id) AS shared
               FROM authorship a WHERE a.researcher_id = %s""",
            (researcher_id,),
        )
        papers = cursor.fetchall()
        delete_ids = sorted(p["id"] for p in papers if not p["shared"])
        keep_ids = sorted(p["id"] for p in papers if p["shared"])
        miner_rows = []
        if _table_exists(cursor, "site_mining_candidates"):
            miner_rows = _miner_rows_for(cursor, researcher_id, name, url_strings)

        summary = {
            "researcher_id": researcher_id,
            "name": name,
            "urls": url_strings,
            "papers_deleted": len(delete_ids),
            "papers_kept_for_coauthors": len(keep_ids),
            "miner_candidates_deleted": len(miner_rows),
            "applied": apply,
        }
        if not apply:
            conn.rollback()
            return summary

        cursor.execute(
            "INSERT INTO researcher_optouts (name_hash, former_researcher_id) VALUES (%s, %s)",
            (name_hash(person["first_name"], person["last_name"]), researcher_id),
        )
        optout_id = cursor.lastrowid
        variants = name_variant_hashes(person["first_name"], person["last_name"])
        if variants:
            cursor.executemany(
                "INSERT IGNORE INTO researcher_optout_names (kind, name_hash, optout_id)"
                " VALUES (%s, %s, %s)",
                [(kind, h, optout_id) for kind, h in variants],
            )
        if urls:
            cursor.executemany(
                "INSERT IGNORE INTO researcher_optout_urls (url_hash, url_key_hash, optout_id)"
                " VALUES (%s, %s, %s)",
                [(url_hash(u), url_key_hash(u), optout_id) for u in url_strings],
            )

        if delete_ids:
            cursor.execute(f"DELETE FROM papers WHERE id IN ({_in(delete_ids)})", delete_ids)
        if keep_ids and url_strings:
            cursor.execute(
                f"UPDATE papers SET source_url = NULL WHERE id IN ({_in(keep_ids)})"
                f" AND source_url IN ({_in(url_strings)})",
                [*keep_ids, *url_strings],
            )
            cursor.execute(
                f"UPDATE feed_events SET event_source_url = NULL WHERE paper_id IN ({_in(keep_ids)})"
                f" AND event_source_url IN ({_in(url_strings)})",
                [*keep_ids, *url_strings],
            )
            # Nor their URL lists and snapshots: no plaintext page address stays.
            cursor.execute(
                f"DELETE FROM paper_urls WHERE paper_id IN ({_in(keep_ids)})"
                f" AND url IN ({_in(url_strings)})",
                [*keep_ids, *url_strings],
            )
            cursor.execute(
                f"UPDATE paper_snapshots SET source_url = NULL WHERE paper_id IN ({_in(keep_ids)})"
                f" AND source_url IN ({_in(url_strings)})",
                [*keep_ids, *url_strings],
            )
        if url_strings:
            cursor.execute(
                f"UPDATE llm_usage SET context_url = NULL WHERE context_url IN ({_in(url_strings)})",
                url_strings,
            )

        # The miner refuses the person through the hashed tables; its plaintext
        # candidates and per-person lookup checkpoints go.
        # Checkpoints are deleted for their own pages and for the sources of
        # their own candidates (e.g. their IDEAS profile); rows that merely
        # mention them were found on other people's pages, which stay.
        personal_urls = set(url_strings)
        for row in miner_rows:
            if row["researcher_id"] == researcher_id:
                personal_urls.update(_row_urls(row))
        if miner_rows:
            ids = [row["id"] for row in miner_rows]
            cursor.execute(f"DELETE FROM site_mining_candidates WHERE id IN ({_in(ids)})", ids)
        if _table_exists(cursor, "site_mining_sources"):
            source_keys = _source_keys(personal_urls, person.get("openalex_author_id"))
            if source_keys:
                cursor.execute(
                    f"DELETE FROM site_mining_sources WHERE source_key IN ({_in(source_keys)})",
                    source_keys,
                )

        cursor.execute("DELETE FROM researchers WHERE id = %s", (researcher_id,))
        conn.commit()
        logger.info("Researcher %d opted out: %s", researcher_id, summary)
        return summary
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_optouts() -> list[dict]:
    from backend.database.connection import fetch_all
    return fetch_all(
        """SELECT o.id, o.former_researcher_id, o.created_at, COUNT(u.url_hash) AS urls
           FROM researcher_optouts o LEFT JOIN researcher_optout_urls u ON u.optout_id = o.id
           GROUP BY o.id ORDER BY o.id"""
    )
