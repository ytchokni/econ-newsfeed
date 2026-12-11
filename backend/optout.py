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
site miner (whose enqueue and preflight read the hashed tables). Their tracked
page addresses are not kept in plaintext: site-miner candidates about them or
proposing one of their pages as the main url are deleted, other bundles listing one of
their pages are trimmed, other candidates found on their pages lose that
source_url (and candidates kept lose their pages from evidence), their
lookup checkpoints are deleted, and their page addresses are cleared from kept
papers' URL lists, paper snapshots and the LLM usage log.

What stays, by design: kept co-authored papers keep their bibliographic author
lists (``openalex_coauthors``, which can include the researcher's name) and
their file links (``paper_urls``/``paper_links``, e.g. a PDF on the
researcher's domain), since only exact page URLs are matched. The dry run lists
their pages that other researchers also track: the tombstone stops those
crawls too.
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

def _in(values) -> str:
    return ",".join(["%s"] * len(values))


def _table_exists(cursor, table: str) -> bool:
    cursor.execute(
        "SELECT COUNT(*) AS n FROM information_schema.tables "
        "WHERE table_schema = DATABASE() AND table_name = %s", (table,),
    )
    return cursor.fetchone()["n"] > 0


def _url_keys(urls) -> set[str]:
    from backend.discovery.mining_policy import url_key

    return {k for k in (url_key(u) for u in urls if u) if k}


def _host_patterns(urls) -> list[str]:
    """LIKE patterns that pre-select rows on the same hosts (exact match follows in Python)."""
    from backend.discovery.mining_policy import host_key

    hosts = sorted({h for h in (host_key(u) for u in urls) if h})
    escape = str.maketrans({"\\": "\\\\", "%": "\\%", "_": "\\_"})
    return [f"%{h.translate(escape)}%" for h in hosts]


def _json_value(value):
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return None
    return value


def _candidate_pages(row: dict) -> list[str]:
    """The pages a site_mining_candidates row proposes (url and urls[]).

    Not source_url: that is the page the candidate was found on, usually
    someone else's.
    """
    values = [row.get("url")]
    pages = _json_value(row.get("urls"))
    if isinstance(pages, list):
        values += [p.get("url") for p in pages if isinstance(p, dict)]
    return [v for v in values if v]


def _is_their_url(value, keys: set[str]) -> bool:
    from backend.discovery.mining_policy import url_key

    return (isinstance(value, str) and value.lower().startswith(("http://", "https://"))
            and url_key(value) in keys)


def _scrub(value, keys: set[str]):
    """``value`` (decoded JSON) without their page addresses.

    Drops list items that are one of their URLs or an object whose ``url`` is,
    and blanks other strings that are one of their URLs.
    """
    if isinstance(value, dict):
        return {k: _scrub(v, keys) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, keys) for v in value
                if not _is_their_url(v, keys)
                and not (isinstance(v, dict) and _is_their_url(v.get("url"), keys))]
    return "" if _is_their_url(value, keys) else value


def _miner_rows_for(cursor, researcher_id: int, full_name: str, keys: set[str],
                    urls: list[str]) -> tuple[list[dict], list[dict]]:
    """Site-miner candidates that hold this person in plaintext.

    Returns ``(delete, trim)``. Rows are deleted when they are about them
    (``own``: their researcher id, or an unassigned row with their name) or
    propose one of their pages as the main ``url``, whoever the row is for.
    Rows for someone else that only list one of their pages in ``urls[]`` (a
    lab or group bundle) are kept and trimmed.
    """
    name = full_name_hash(full_name)
    patterns = _host_patterns(urls)
    where = ["researcher_id = %s", "researcher_id IS NULL"]
    where += ["url LIKE %s"] * len(patterns) + ["CAST(urls AS CHAR) LIKE %s"] * len(patterns)
    cursor.execute(
        "SELECT id, researcher_id, name, url, source_url, urls, evidence FROM site_mining_candidates WHERE "
        + " OR ".join(where),
        [researcher_id, *patterns, *patterns],
    )
    delete, trim = [], []
    for row in cursor.fetchall():
        own = (row["researcher_id"] == researcher_id
               or (row["researcher_id"] is None and full_name_hash(row.get("name") or "") == name))
        if own or _is_their_url(row.get("url"), keys):
            delete.append({**row, "own": own})
        elif _url_keys(_candidate_pages(row)) & keys:
            trim.append({**row, "own": False})
    return delete, trim


def _rows_found_on(cursor, keys: set[str], urls: list[str], skip_ids: set[int]) -> list[dict]:
    """Other candidates whose source_url (the page they were found on) is one of theirs."""
    from backend.discovery.mining_policy import url_key

    patterns = _host_patterns(urls)
    if not patterns:
        return []
    cursor.execute(
        "SELECT id, source_url, evidence FROM site_mining_candidates WHERE "
        + " OR ".join(["source_url LIKE %s"] * len(patterns)),
        patterns,
    )
    return [row for row in cursor.fetchall()
            if row["id"] not in skip_ids and url_key(row["source_url"] or "") in keys]


def _shared_urls(cursor, researcher_id: int, keys: set[str], urls: list[str]) -> list[dict]:
    """Their pages (or aliases) that other researchers also track.

    The tombstone stops the crawl of those URLs for everyone, so the dry run
    lists them for the operator to decide.
    """
    from backend.discovery.mining_policy import url_key

    patterns = _host_patterns(urls)
    if not patterns:
        return []
    cursor.execute(
        "SELECT researcher_id, url FROM researcher_urls WHERE researcher_id <> %s AND ("
        + " OR ".join(["url LIKE %s"] * len(patterns)) + ") ORDER BY researcher_id, id",
        [researcher_id, *patterns],
    )
    return [{"researcher_id": row["researcher_id"], "url": row["url"]}
            for row in cursor.fetchall() if url_key(row["url"]) in keys]


def _source_keys(pages: set[str], profiles: set[str], openalex_author_id: str | None) -> list[str]:
    """site_mining_sources keys of lookups about this person.

    ``cached`` checkpoints of their own pages, ``repec_author`` checkpoints of
    the profiles their own candidates came from (e.g. their IDEAS page), and
    the OpenAlex→ORCID lookup of their author id. Directory and index pages
    list many people and are kept.
    """
    from backend.discovery.mining_store import source_key

    keys = [source_key("cached", u) for u in sorted(pages)]
    keys += [source_key("repec_author", u) for u in sorted(profiles)]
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
        keys = _url_keys(url_strings)
        shared = _shared_urls(cursor, researcher_id, keys, url_strings)
        miner_rows, trimmed, found_on = [], [], []
        if _table_exists(cursor, "site_mining_candidates"):
            miner_rows, trimmed = _miner_rows_for(cursor, researcher_id, name, keys, url_strings)
            found_on = _rows_found_on(cursor, keys, url_strings, {row["id"] for row in miner_rows})

        summary = {
            "researcher_id": researcher_id,
            "name": name,
            "urls": url_strings,
            "papers_deleted": len(delete_ids),
            "papers_kept_for_coauthors": len(keep_ids),
            "miner_candidates_deleted": len(miner_rows),
            "miner_bundles_trimmed": len(trimmed),
            "miner_source_urls_cleared": len(found_on),
            # Tombstoning these stops their crawl for the other researcher too.
            "urls_also_tracked_by_others": shared,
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
        # Checkpoints go for their own pages and for the profiles their own
        # candidates came from; pages where they were only mentioned stay.
        pages, profiles = set(url_strings), set()
        for row in [*miner_rows, *trimmed]:
            pages.update(u for u in _candidate_pages(row) if row["own"] or _url_keys([u]) & keys)
            if row["researcher_id"] == researcher_id and row.get("source_url"):
                profiles.add(row["source_url"])
        if miner_rows:
            ids = [row["id"] for row in miner_rows]
            cursor.execute(f"DELETE FROM site_mining_candidates WHERE id IN ({_in(ids)})", ids)
        # Rows for other people keep their row without their page addresses:
        # bundles lose their pages from urls[], rows found on their page lose
        # that source_url ('' as the column is NOT NULL), and both lose them
        # from evidence (verification checks list every page fetched).
        for row in trimmed:
            cursor.execute(
                "UPDATE site_mining_candidates SET urls = %s, evidence = %s WHERE id = %s",
                (json.dumps(_scrub(_json_value(row["urls"]), keys)),
                 json.dumps(_scrub(_json_value(row["evidence"]) or {}, keys)), row["id"]),
            )
        for row in found_on:
            cursor.execute(
                "UPDATE site_mining_candidates SET source_url = '', evidence = %s WHERE id = %s",
                (json.dumps(_scrub(_json_value(row["evidence"]) or {}, keys)), row["id"]),
            )
        if _table_exists(cursor, "site_mining_sources"):
            source_keys = _source_keys(pages, profiles, person.get("openalex_author_id"))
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
