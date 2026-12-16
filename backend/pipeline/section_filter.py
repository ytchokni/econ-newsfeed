"""Drop extracted items that a page lists under a media or press heading.

Institute pages put their publications next to "Media" or "News" columns
(entreprenorskapsforum.se: "Publikationer" | "Media"), and the model reads the
press items as papers ("Saab vänder sig till startups – scoutat över 500
bolag", shown as a new working paper). The flattened page text the model sees
has lost the layout, but the stored HTML still has the headings: an item whose
title appears on the page only after a media, press, interview, op-ed or blog
heading (h1-h6) is dropped. "News" headings are left alone: personal pages
announce their new papers there.
"""
from __future__ import annotations

import logging
import re

from bs4 import BeautifulSoup

from backend.database.papers import normalize_title

_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template"})

# Press coverage, interviews, op-eds and blog posts. Not "News": personal
# pages announce their new papers there ("News: new working paper ...").
MEDIA_HEADING_RE = re.compile(
    r"(?:(?:in\s+the\s+)?media(?:\s+(?:coverage|mentions?|appearances?|articles?|interviews?|reports?))?"
    r"|(?:in\s+the\s+)?press(?:\s+(?:coverage|mentions?|releases?|articles?|room))?"
    r"|(?:media\s+)?interviews?|op-?eds?|opinion\s+pieces?|blogs?(?:\s+posts?)?|podcasts?"
    r"|news\s*(?:&|and)\s*media|media\s*(?:&|and)\s*(?:news|press)"
    # Swedish, Norwegian, Danish, Finnish, German, French, Spanish, Italian, Dutch
    r"|i\s+media(?:n|et)?|medier|mediassa|presse(?:mitteilungen)?|medien|in\s+den\s+medien"
    r"|dans\s+les\s+m[ée]dias|en\s+los\s+medios|prensa|stampa|in\s+de\s+media|pers)",
    re.IGNORECASE,
)

# Long enough to identify an entry, short enough to survive a title the
# model shortened or completed.
_TITLE_PREFIX_CHARS = 60


def _is_media_heading(text: str) -> bool:
    return MEDIA_HEADING_RE.fullmatch(" ".join(text.split()).strip(" :.-–—|")) is not None


def _page_sections(raw_html: str) -> tuple[str, list[tuple[int, str]]]:
    """(normalized page text, [(offset where a heading starts, heading text)])."""
    soup = BeautifulSoup(raw_html, "html.parser")
    parts: list[str] = []
    headings: list[tuple[int, str]] = []
    length = 0
    seen_headings: set[int] = set()
    for node in soup.find_all(string=True):
        parent = node.parent
        if parent is None or any(p.name in _SKIP_TAGS for p in node.parents if p.name):
            continue
        heading = next((p for p in node.parents if p.name in _HEADING_TAGS), None)
        if heading is not None:
            if id(heading) not in seen_headings:
                seen_headings.add(id(heading))
                headings.append((length, heading.get_text(" ", strip=True)))
            continue
        text = normalize_title(str(node))
        if text:
            parts.append(text)
            length += len(text) + 1
    return " ".join(parts), headings


def _section_at(headings: list[tuple[int, str]], offset: int) -> str | None:
    current = None
    for start, text in headings:
        if start > offset:
            break
        current = text
    return current


def drop_media_items(pubs: list[dict], raw_html: str | None, url: str = "") -> list[dict]:
    """pubs without the items listed only under media/press headings.

    An item is kept when its title is not found in the HTML, or when any of
    its occurrences sits outside a media heading (a paper both listed and
    covered in the news stays).
    """
    if not pubs or not raw_html or "<h" not in raw_html.lower():
        return pubs
    try:
        text, headings = _page_sections(raw_html)
    except Exception as e:  # a filter: never block saving the page
        logging.warning("Could not read headings of %s: %s", url, e)
        return pubs
    if not any(_is_media_heading(h) for _, h in headings):
        return pubs
    kept = []
    for pub in pubs:
        needle = normalize_title(pub.get("title") or "")
        if len(needle) > _TITLE_PREFIX_CHARS:
            needle = needle[:_TITLE_PREFIX_CHARS].rsplit(" ", 1)[0]
        offsets = [m.start() for m in re.finditer(re.escape(needle), text)] if len(needle) >= 12 else []
        sections = [_section_at(headings, o) for o in offsets]
        if sections and all(s is not None and _is_media_heading(s) for s in sections):
            logging.info("Dropped %r from %s: listed under %r", pub.get("title"), url, sections[0])
            continue
        kept.append(pub)
    return kept
