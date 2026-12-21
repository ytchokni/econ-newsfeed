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
person's page URLs separated by spaces or semicolons. Other columns are copied
to the output, which adds first, last, held, reason, votes and candidates.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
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


def gather_evidence(name: str, urls: list[str], *, fetch_pages: bool = True) -> dict:
    """given_family / name_forms / handles for one person, from Crossref, OpenAlex and their pages."""
    cr = _get_json(CROSSREF, {"query.author": name, "rows": 30, "select": "author"})
    given_family = given_family_from_crossref(cr.get("message", {}).get("items", []), name)
    oa = _get_json(OPENALEX, {"search": name, "per-page": 10}, _openalex_session())
    name_forms, handles = [], []
    for author in oa.get("results", []):
        if openalex_author_spells(author, name):
            name_forms += name_forms_from_openalex(author)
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
    return {"given_family": given_family, "name_forms": name_forms, "handles": handles}


def resolve(name: str, urls: list[str], *, fetch_pages: bool = True) -> dict:
    failed = ""
    if len(candidate_boundaries(name.split())) <= 1:
        r = resolve_split(name)
    else:
        try:
            r = resolve_split(name, **gather_evidence(name, urls, fetch_pages=fetch_pages))
        except SourceFailed as exc:
            failed = f"lookup failed ({exc}); rerun"
            r = resolve_split(name)
    if r is None:
        return {"first": "", "last": "", "held": True, "reason": "not a full name",
                "votes": "", "candidates": ""}
    return {"first": r.first, "last": r.last, "held": r.held or bool(failed),
            "reason": failed or r.reason,
            "votes": json.dumps(r.votes, ensure_ascii=False),
            "candidates": " / ".join(f"{f} | {l}" for f, l in r.candidates)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("names", nargs="*")
    ap.add_argument("--csv", help="input CSV with a name column (and optional urls)")
    ap.add_argument("--out", help="output CSV (default: stdout)")
    ap.add_argument("--no-pages", action="store_true", help="do not fetch the person's pages")
    ap.add_argument("--delay", type=float, default=0.5, help="seconds between people that need lookups")
    args = ap.parse_args(argv)

    rows = [{"name": n} for n in args.names]
    if args.csv:
        with open(args.csv, newline="", encoding="utf-8") as fh:
            rows += list(csv.DictReader(fh))
    if not rows:
        ap.error("give names or --csv")
    out = open(args.out, "w", newline="", encoding="utf-8") if args.out else sys.stdout
    fields = list(dict.fromkeys([*rows[0].keys(), "first", "last", "held", "reason", "votes", "candidates"]))
    writer = csv.DictWriter(out, fieldnames=fields)
    writer.writeheader()
    held = 0
    for row in rows:
        name = " ".join((row.get("name") or "").split())
        urls = [u for u in re.split(r"[\s;]+", row.get("urls") or "") if u]
        result = resolve(name, urls, fetch_pages=not args.no_pages)
        held += bool(result["held"])
        writer.writerow({**row, **result})
        out.flush()
        if len(candidate_boundaries(name.split())) > 1:
            time.sleep(args.delay)
    print(f"{len(rows)} names, {held} held for review", file=sys.stderr)
    if args.out:
        out.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
