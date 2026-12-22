"""Split full names into first/last for new researchers, from the person's records.

For imports that give one full-name column (the researcher spreadsheet, a
department list): each name goes through backend.name_split.resolve_split with
evidence from Crossref (author given/family), OpenAlex (the author whose names
include this spelling: display name and alternatives), and the person's pages
if their URLs are given (schema.org givenName/familyName, <title>, e-mail
handles, bibliography forms such as "Trujano-Ochoa, D."). Names that the
records do not settle are marked held: import those only after a reviewer picks
one of the listed splits.

Reads nothing from and writes nothing to the database. About two API requests
per name with more than two words (Crossref, OpenAlex), one per page; names with
one possible split ("Peter Hull", "Maria de la Cruz") make no requests.

    poetry run python scripts/resolve_name_splits.py --csv people.csv --out splits.csv
    poetry run python scripts/resolve_name_splits.py "Juan-Andres Castro Cienfuegos" "Hwee Bin Koh"

The input CSV needs a `name` column; an optional `urls` column holds the
person's page URLs separated by spaces or semicolons, and an optional
`openalex_author_id` names the person's OpenAlex author (fetched by ID, 50 per
request, instead of a name search). Other columns are copied
to the output, which adds first, last, held, reason, votes, record_votes (votes
from Crossref/schema.org given/family records only) and candidates.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.name_split import (
    candidate_boundaries,
    given_family_from_crossref,
    given_family_from_html,
    handles_in_text,
    inverted_forms_in_text,
    name_forms_from_openalex,
    openalex_author_spells,
    resolve_split,
    title_from_html,
)

CROSSREF = "https://api.crossref.org/works"
OPENALEX = "https://api.openalex.org/authors"
_session = requests.Session()
_session.headers["User-Agent"] = "econ-newsfeed/1.0"


class SourceFailed(Exception):
    pass


def _get_json(url: str, params: dict, session: requests.Session | None = None) -> dict:
    """GET JSON; raise SourceFailed after three failures so a missing source is never read as no evidence."""
    session = session or _session
    for attempt in range(3):
        try:
            r = session.get(url, params=params, timeout=30)
            if r.status_code == 200:
                return r.json()
            if r.status_code not in (429, 500, 502, 503, 504):
                break
        except (requests.RequestException, ValueError):
            pass
        time.sleep(2 ** attempt)
    raise SourceFailed(url.split("/")[2])


def _openalex_session() -> requests.Session:
    # The enrichment client's session: OPENALEX_API_KEY when set, else anonymous.
    from backend.enrichment.openalex import _get_session
    return _get_session()


def fetch_openalex_authors(ids: list[str]) -> dict[str, dict]:
    """OpenAlex authors by ID, 50 per request: {"A123": author}."""
    out = {}
    ids = sorted({i.strip() for i in ids if i and i.strip()})
    for start in range(0, len(ids), 50):
        chunk = ids[start:start + 50]
        data = _get_json(OPENALEX, {"filter": "ids.openalex:" + "|".join(chunk), "per-page": 50,
                                    "select": "id,display_name,display_name_alternatives"},
                         _openalex_session())
        for author in data.get("results", []):
            out[author["id"].rsplit("/", 1)[-1]] = author
    return out


def gather_evidence(name: str, urls: list[str], *, fetch_pages: bool = True,
                    openalex_author: dict | None = None, openalex_search: bool = True,
                    crossref: bool = True) -> dict:
    """given_family / name_forms / handles for one person, from Crossref, OpenAlex and their pages.

    With openalex_author (the record's own OpenAlex author) no search is made.
    """
    given_family = []
    if crossref:
        cr = _get_json(CROSSREF, {"query.author": name, "rows": 30, "select": "author"})
        given_family = given_family_from_crossref(cr.get("message", {}).get("items", []), name)
    if openalex_author is not None:
        authors = [openalex_author]
    elif openalex_search:
        authors = _get_json(OPENALEX, {"search": name, "per-page": 10}, _openalex_session()).get("results", [])
    else:
        authors = []
    name_forms, generated_forms, handles = [], [], []
    for author in authors:
        if openalex_author_spells(author, name):
            generated_forms += name_forms_from_openalex(author)
    if fetch_pages and urls:
        from backend.pipeline.html_fetcher import HTMLFetcher
        for url in urls:
            if not HTMLFetcher.is_allowed_by_robots(url):
                continue
            html = HTMLFetcher.fetch_html(url) or ""
            if not html:
                continue
            text = HTMLFetcher.extract_text_content(html)
            given_family += given_family_from_html(html, name)
            title = title_from_html(html)
            if title:
                name_forms.append(title)
            name_forms += inverted_forms_in_text(name, text)
            handles += handles_in_text(text)
            handles.append(url.rstrip("/").rsplit("/", 1)[-1])
            host = (urlparse(url).hostname or "").removeprefix("www.")
            if host:
                handles.append(host.split(".")[0])
    return {"given_family": given_family, "name_forms": name_forms, "handles": handles,
            "generated_forms": generated_forms}


def resolve(name: str, urls: list[str], *, fetch_pages: bool = True, **lookup) -> dict:
    failed = ""
    if len(candidate_boundaries(name.split())) <= 1:
        r = resolve_split(name)
    else:
        try:
            r = resolve_split(name, **gather_evidence(name, urls, fetch_pages=fetch_pages, **lookup))
        except SourceFailed as exc:
            failed = f"lookup failed ({exc}); rerun"
            r = resolve_split(name)
    if r is None:
        return {"first": "", "last": "", "held": True, "reason": "not a full name",
                "votes": "", "record_votes": "", "candidates": ""}
    return {"first": r.first, "last": r.last, "held": r.held or bool(failed),
            "reason": failed or r.reason,
            "votes": json.dumps(r.votes, ensure_ascii=False),
            "record_votes": json.dumps(r.record_votes, ensure_ascii=False),
            "candidates": " / ".join(f"{f} | {l}" for f, l in r.candidates)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("names", nargs="*")
    ap.add_argument("--csv", help="input CSV with a name column (and optional urls, openalex_author_id)")
    ap.add_argument("--out", help="output CSV (default: stdout)")
    ap.add_argument("--no-pages", action="store_true", help="do not fetch the person's pages")
    ap.add_argument("--no-openalex-search", action="store_true",
                    help="use OpenAlex only for rows with an openalex_author_id (saves the daily budget)")
    ap.add_argument("--no-crossref", action="store_true", help="skip Crossref (its public pool allows 1 request/s)")
    ap.add_argument("--workers", type=int, default=1,
                    help="people looked up in parallel (keep 1 with Crossref: its public pool allows one at a time)")
    ap.add_argument("--delay", type=float, default=0.5, help="seconds between lookups per worker")
    args = ap.parse_args(argv)

    rows = [{"name": n} for n in args.names]
    if args.csv:
        with open(args.csv, newline="", encoding="utf-8") as fh:
            rows += list(csv.DictReader(fh))
    if not rows:
        ap.error("give names or --csv")
    authors = {}
    oa_ids = [r.get("openalex_author_id") or "" for r in rows
              if len(candidate_boundaries((r.get("name") or "").split())) > 1]
    if any(oa_ids):
        try:
            authors = fetch_openalex_authors(oa_ids)
        except SourceFailed as exc:
            print(f"OpenAlex author lookup failed ({exc}); those rows are held", file=sys.stderr)
            authors = None

    def one(row):
        name = " ".join((row.get("name") or "").split())
        urls = [u for u in re.split(r"[\s;]+", row.get("urls") or "") if u]
        oa_id = (row.get("openalex_author_id") or "").strip()
        lookup = {"openalex_search": not args.no_openalex_search, "crossref": not args.no_crossref}
        if oa_id:
            if authors is None:
                return {"first": "", "last": "", "held": True, "reason": "lookup failed (api.openalex.org); rerun",
                        "votes": "", "record_votes": "", "candidates": ""}
            lookup["openalex_author"] = authors.get(oa_id, {})
        result = resolve(name, urls, fetch_pages=not args.no_pages, **lookup)
        if len(candidate_boundaries(name.split())) > 1:
            time.sleep(args.delay)
        return result

    out = open(args.out, "w", newline="", encoding="utf-8") if args.out else sys.stdout
    fields = list(dict.fromkeys([*rows[0].keys(), "first", "last", "held", "reason", "votes", "record_votes",
                                         "candidates"]))
    writer = csv.DictWriter(out, fieldnames=fields)
    writer.writeheader()
    held = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for row, result in zip(rows, pool.map(one, rows)):
            held += bool(result["held"])
            writer.writerow({**row, **result})
            out.flush()
    print(f"{len(rows)} names, {held} held for review", file=sys.stderr)
    if args.out:
        out.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
