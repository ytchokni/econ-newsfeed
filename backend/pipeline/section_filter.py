"""Drop extracted items that a page lists under a media, press or talks heading.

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
    r"|dans\s+les\s+m[ée]dias|en\s+los\s+medios|prensa|stampa|in\s+de\s+media|pers"
    # Cristin profiles (uib.no and other Norwegian universities) list talks
    # and outreach under these category headings next to "Academic article".
    r"|media\s+feature\s+articles?|(?:conference\s+)?lectures?|conference\s+posters?|other\s+presentations?"
    r"|popular\s+scien(?:ce|tific)\s+articles?|editorial\s*/\s*leader\s+articles?"
    r"|letters?\s+to\s+the\s+editor|journal\s+reviews?|master[\'’]?s\s+thes[ie]s"
    # Course lists ("Teaching: Dynamic Optimization workshops (PhD)").
    r"|teaching(?:\s+(?:experience|activities))?|courses(?:\s+taught)?|(?:undergraduate|graduate)\s+courses)",
    re.IGNORECASE,
)

# Long enough to identify an entry, short enough to survive a title the
# model shortened or completed.
_TITLE_PREFIX_CHARS = 60


# Section labels of a publication list, as headings or as bold/paragraph
# labels ("<p><b>Working Papers</b></p>", "<p>Papers:</p>").
PUBLICATIONS_LABEL_RE = re.compile(
    r"(?:(?:selected|recent|refereed|peer[-\s]reviewed|published|journal|academic)\s+)?"
    r"(?:publications?|papers?|working\s+papers?|discussion\s+papers?|research(?:\s+papers?)?"
    r"|works?\s+in\s+progress|research\s+in\s+progress|articles?|journal\s+articles?|books?"
    r"|book\s+chapters?|chapters?|forthcoming|reports?|policy\s+papers?|pre-?prints?"
    r"|job\s+market\s+papers?|selected\s+works?|(?:ongoing|current|research)\s+(?:research|projects?|work)"
    r"|publikationer|publikationen|ver(?:ö|oe)ffentlichungen|publicaciones|publica(?:ç|c)(?:õ|o)es"
    r"|pubblicazioni|publications\s+scientifiques|julkaisut|publicaties)",
    re.IGNORECASE,
)
# Site chrome: a "News" menu entry there heads no part of the page.
_CHROME_TAGS = frozenset({"nav", "header", "footer", "aside"})
_LABEL_MAX_CHARS = 60


def _clean_label(text: str) -> str:
    return " ".join(text.split()).strip(" :.-–—|")


def _is_media_heading(text: str) -> bool:
    return MEDIA_HEADING_RE.fullmatch(_clean_label(text)) is not None


def _is_publications_label(text: str) -> bool:
    return PUBLICATIONS_LABEL_RE.fullmatch(_clean_label(text)) is not None


def _page_sections(raw_html: str) -> tuple[str, list[tuple[int, str, str]]]:
    """(normalized page text, [(offset, label, kind)]) with kind "media",
    "publications" or "other".

    Boundaries are h1-h6 headings outside site chrome, and standalone
    publication labels (a bold or paragraph element holding only
    "Working Papers"), which end a media section the way a heading does.
    """
    soup = BeautifulSoup(raw_html, "html.parser")
    parts: list[str] = []
    bounds: list[tuple[int, str, str]] = []
    length = 0
    seen_headings: set[int] = set()
    for node in soup.find_all(string=True):
        if node.parent is None:
            continue
        ancestors = [p.name for p in node.parents if p.name]
        if any(name in _SKIP_TAGS for name in ancestors):
            continue
        in_chrome = any(name in _CHROME_TAGS for name in ancestors)
        heading = next((p for p in node.parents if p.name in _HEADING_TAGS), None)
        if heading is not None:
            if id(heading) not in seen_headings:
                seen_headings.add(id(heading))
                label = heading.get_text(" ", strip=True)
                if not in_chrome:
                    kind = ("media" if _is_media_heading(label)
                            else "publications" if _is_publications_label(label) else "other")
                    bounds.append((length, label, kind))
            continue
        raw = str(node).strip()
        if (not in_chrome and raw and len(raw) <= _LABEL_MAX_CHARS
                and _clean_label(node.parent.get_text(" ", strip=True)) == _clean_label(raw)
                and _is_publications_label(raw)):
            bounds.append((length, raw, "publications"))
        text = normalize_title(str(node))
        if text:
            parts.append(text)
            length += len(text) + 1
    return " ".join(parts), bounds


def _section_at(bounds: list[tuple[int, str, str]], offset: int) -> tuple[str, str] | None:
    current = None
    for start, label, kind in bounds:
        if start > offset:
            break
        current = (label, kind)
    return current


def drop_media_items(pubs: list[dict], raw_html: str | None, url: str = "") -> list[dict]:
    """pubs without the items listed only under media/press headings.

    Only on pages that also have their own publications heading or label.
    An item is kept when its title is not found in the HTML, or when any of
    its occurrences sits outside a media section (a paper both listed and
    covered in the press stays). A media section ends at the next heading or
    publications label; headings in nav/header/footer/aside are ignored.
    """
    if not pubs or not raw_html or "<h" not in raw_html.lower():
        return pubs
    try:
        text, bounds = _page_sections(raw_html)
    except Exception as e:  # a filter: never block saving the page
        logging.warning("Could not read headings of %s: %s", url, e)
        return pubs
    # Only a page that sets its publications apart from its media column
    # ("Publikationer" | "Media") is filtered; otherwise keep everything.
    kinds = {kind for _, _, kind in bounds}
    if "media" not in kinds or "publications" not in kinds:
        return pubs
    kept = []
    for pub in pubs:
        needle = normalize_title(pub.get("title") or "")
        if len(needle) > _TITLE_PREFIX_CHARS:
            needle = needle[:_TITLE_PREFIX_CHARS].rsplit(" ", 1)[0]
        offsets = [m.start() for m in re.finditer(re.escape(needle), text)] if len(needle) >= 12 else []
        sections = [_section_at(bounds, o) for o in offsets]
        if sections and all(sec is not None and sec[1] == "media" for sec in sections):
            logging.info("Dropped %r from %s: listed under %r", pub.get("title"), url, sections[0][0])
            continue
        kept.append(pub)
    return kept
