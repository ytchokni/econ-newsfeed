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
from backend.publication_rules import JOURNAL_STATUSES

_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template"})

# "Conference and Seminar Presentations", "Paper discussions": talks given and
# papers discussed, not papers written.
_TALKS = (r"(?:(?:selected|recent|upcoming|invited|past)\s+)*(?:conferences?|seminars?|workshops?)"
          r"(?:\s*(?:&|and|/|,)\s*(?:conferences?|seminars?|workshops?))*\s+(?:presentations?|talks?)"
          r"|(?:upcoming|invited)\s+(?:presentations?|talks?)|(?:papers?|conference)\s+discussions?")
_TALKS_LABEL_RE = re.compile(_TALKS, re.IGNORECASE)

# Press coverage, interviews, op-eds and blog posts. Not "News": personal
# pages announce their new papers there ("News: new working paper ...").
MEDIA_HEADING_RE = re.compile(
    r"(?:(?:in\s+the\s+)?media(?:\s+(?:coverage|mentions?|appearances?|articles?|interviews?|reports?))?"
    r"|(?:in\s+the\s+)?press(?:\s+(?:coverage|mentions?|releases?|articles?|room))?"
    r"|(?:media\s+)?interviews?|op-?eds?|opinion\s+pieces?|blogs?(?:\s+posts?)?|podcasts?"
    r"|news\s*(?:&|and)\s*media|media\s*(?:&|and)\s*(?:news|press)"
    # Swedish, Norwegian, Danish, Finnish, German, French, Spanish, Italian, Dutch
    r"|i\s+media(?:n|et)?|medier|mediassa|presse(?:mitteilungen)?|medien|in\s+den\s+medien"
    r"|columnas?\s+de\s+opini[óo]n|dans\s+les\s+m[ée]dias|en\s+los\s+medios|prensa|stampa|in\s+de\s+media|pers"
    # Cristin profiles (uib.no and other Norwegian universities) list talks
    # and outreach under these category headings next to "Academic article".
    r"|media\s+feature\s+articles?|(?:conference\s+)?lectures?|conference\s+posters?|other\s+presentations?"
    # Talks and discussions of other people's papers on personal pages.
    r"|" + _TALKS +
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


_INLINE_TAGS = frozenset({"b", "strong", "i", "em", "u", "span", "font", "a", "small"})


def _ends_its_line(node) -> bool:
    """No text follows node on its line. "Upcoming presentations: AFA 2027"
    under a paper is part of that entry, not the heading of a section."""
    while node is not None and node.name not in _BLOCK_TAGS:
        for sibling in node.next_siblings:
            if sibling.name is None:
                if str(sibling).strip(" \t\r\n\xa0:"):
                    return False
            elif sibling.name in _INLINE_TAGS:
                if sibling.get_text(strip=True):
                    return False
            else:
                return True
        node = node.parent
        if node is None or node.name not in _INLINE_TAGS:
            return True
    return True


def _page_sections(raw_html: str) -> tuple[str, list[tuple[int, str, str]]]:
    """(normalized page text, [(offset, label, kind)]) with kind "media",
    "publications" or "other".

    Boundaries are h1-h6 headings outside site chrome, and standalone
    publication labels (a bold or paragraph element holding only
    "Working Papers"), which end a media section the way a heading does. A
    bold "Conference Presentations" line also opens a talks section; the next
    bold line of any kind closes it.
    """
    soup = BeautifulSoup(raw_html, "html.parser")
    parts: list[str] = []
    bounds: list[tuple[int, str, str]] = []
    length = 0
    in_talks = False  # inside a talks section opened by a bold label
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
                    in_talks = False
            continue
        raw = str(node).strip()
        if (not in_chrome and raw and len(raw) <= _LABEL_MAX_CHARS
                and _clean_label(node.parent.get_text(" ", strip=True)) == _clean_label(raw)):
            bold = any(p.name in ("b", "strong") for p in node.parents)
            if _is_publications_label(raw):
                bounds.append((length, raw, "publications"))
                in_talks = False
            elif bold and _TALKS_LABEL_RE.fullmatch(_clean_label(raw)) and _ends_its_line(node):
                bounds.append((length, raw, "media"))
                in_talks = True
            elif bold and in_talks:
                # Any other bold line may head the next section.
                bounds.append((length, raw, "other"))
                in_talks = False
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


_BLOCK_TAGS = ("li", "p", "tr", "dd", "dt")
_EDITORIAL_STATUSES = frozenset({"accepted", "revise_and_resubmit", "reject_and_resubmit"})
_DECISION_RE = re.compile(
    r"\br\s*&\s*r\b|\b(?:revis(?:e|ed|ion)|reject(?:ed|ion)?)\s*(?:and|&)\s*resubmi\w*"
    r"|\brevisions?\s+requested\b|\bconditional(?:ly)?\s+accept\w*|\b(?:accepted|forthcoming|in\s+press)\b",
    re.IGNORECASE)
# Words before a decision that make its block an entry of its own; a status
# line above a title ("Revise and resubmit, Journal of X") has none.
_ENTRY_WORDS = 5
# Wording that gives an entry a decision of its own, compared without spaces
# ("Revise and Resub mit, Review of ...", "Second revision submitted, Demography").
_OWN_DECISION = re.compile(r"r&r|resubmi|revisions?(?:submitted|requested)|(?:minor|major)revision|accepted|forthcoming|inpress")
# An entry's lines after its title that are read for its own decision.
_ENTRY_BLOCKS = 4


def drop_neighbour_decisions(pubs: list[dict], raw_html: str | None, url: str = "") -> list[dict]:
    """pubs with an editorial status taken from the entry above cleared.

    The flattened text runs entries together: "Geography and the Technique
    Effect ... Download (revise and resubmit, Canadian Journal of Economics)
    Sample Bias in Decompositions ..." gave the second paper the first one's
    R&R. In the HTML each is a list item. A status is dropped (with its venue)
    when the title's own li/p/tr block states no decision and the block just
    before it, which holds another of the page's titles, ends in one. A
    paper's own line above its title ("Journal of Labor Economics, Volume 42,
    2024 (forthcoming)") names no other paper and is kept, and so is a title found in several places. So is
    a decision on one of the lines below the title ("Tariffs and Retaliation"
    / authors / "IMF Economic Review, forthcoming"), and a journal the entry
    above does not name.
    """
    claimed = [p for p in pubs if p.get("status") in _EDITORIAL_STATUSES and p.get("title")]
    if not claimed or not raw_html:
        return pubs
    try:
        soup = BeautifulSoup(raw_html, "html.parser")
        blocks = [b for b in soup.find_all(_BLOCK_TAGS) if not b.find(_BLOCK_TAGS)]
        texts = [" ".join(b.get_text(" ", strip=True).split()) for b in blocks]
        norms = [normalize_title(t) for t in texts]
    except Exception as e:  # a filter: never block saving the page
        logging.warning("Could not read entries of %s: %s", url, e)
        return pubs
    cleared = set()
    titles = [t for t in (normalize_title(p.get("title") or "") for p in pubs) if _names_an_entry(t)]
    for pub in claimed:
        needle = normalize_title(pub["title"])
        at = [i for i, n in enumerate(norms) if needle and needle in n]
        if len(at) != 1 or at[0] == 0:
            continue
        i = at[0]
        own = re.sub(re.escape(pub["title"]), " ", texts[i], flags=re.IGNORECASE)
        if blocks[i - 1].parent is not blocks[i].parent or _own_decision(own):
            continue
        if not any(t != needle and t in norms[i - 1] for t in titles):
            continue
        rest = []
        for j in range(i + 1, min(i + 1 + _ENTRY_BLOCKS, len(texts))):
            if any(t != needle and t in norms[j] for t in titles):
                break
            rest.append(texts[j])
        if any(_own_decision(t) for t in rest):
            continue
        venue = normalize_title(pub.get("venue") or "")
        if venue and venue not in norms[i - 1]:
            continue
        found = list(_DECISION_RE.finditer(texts[i - 1]))
        if found and len(texts[i - 1][:found[-1].start()].split()) >= _ENTRY_WORDS:
            logging.info("Cleared %s of %r on %s: the decision is the entry above's", pub["status"], pub["title"], url)
            cleared.add(id(pub))
    if not cleared:
        return pubs
    return [dict(p, status=None, venue=None) if id(p) in cleared else p for p in pubs]


def _names_an_entry(title: str) -> bool:
    """A normalized title long enough to mark where a paper's entry is. A
    short one ("Social Mobility") also turns up in a journal's name or in
    another entry's description."""
    return len(title) >= 25 or (len(title) >= 12 and len(title.split()) >= 4)


# Entry lists of a HAL CV (cv.hal.science) that hold talks: conference
# communications, posters, unpublished conference documents.
_HAL_TALK_LISTS = ("COMM", "POSTER", "PRESCONF")
_HAL_LISTS = re.compile(r"[A-Z][A-Z_]{2,}")
# Printed in proceedings, or a computer-science conference, whose papers are
# refereed publications (ECAI, AAMAS, EC, AlgoTel).
_PROCEEDINGS = re.compile(
    r"\bproceedings\b|\bactes\b|\bartificial\s+intelligence\b|\bmulti-?agent\b|\bmachine\s+learning\b"
    r"|\bneural\s+information\b|\bcomputation(?:al)?\b|\balgotel\b|\balgorithm\w*|\bdecision\s+and\s+control\b",
    re.IGNORECASE)


def demote_hal_talks(pubs: list[dict], raw_html: str | None, url: str = "") -> list[dict]:
    """pubs with a HAL CV's conference talks as working papers without venue.

    HAL lists a talk with the conference as if it were its outlet ("European
    Society for Ecological Economics (ESEE), Jun 2026, Ghent"), and the model
    reads that as published. The page's own lists say what is what: titles
    under "Communication dans un congrès" only, not also under "Article dans
    une revue", are talks. Papers in proceedings and at computer-science conferences
    keep their status.
    """
    if not raw_html or "cv.hal.science" not in url or not any(p.get("status") in JOURNAL_STATUSES for p in pubs):
        return pubs
    try:
        soup = BeautifulSoup(raw_html, "html.parser")
        lists: dict[str, set[str]] = {}
        for block in soup.find_all(id=lambda v: bool(v) and _HAL_LISTS.fullmatch(v) is not None):
            for heading in block.find_all(_HEADING_TAGS):
                lists.setdefault(normalize_title(heading.get_text(" ", strip=True)), set()).add(block["id"])
    except Exception as e:  # a filter: never block saving the page
        logging.warning("Could not read HAL lists of %s: %s", url, e)
        return pubs
    out = []
    for pub in pubs:
        found = lists.get(normalize_title(pub.get("title") or ""))
        if (found and found <= set(_HAL_TALK_LISTS) and pub.get("status") in JOURNAL_STATUSES
                and not _PROCEEDINGS.search(pub.get("venue") or "")):
            logging.info("Read %r on %s as a talk, not %s", pub["title"], url, pub["status"])
            pub = dict(pub, status="working_paper", venue=None)
        out.append(pub)
    return out


def _own_decision(text: str) -> bool:
    return _OWN_DECISION.search(re.sub(r"\s+", "", text).casefold()) is not None
