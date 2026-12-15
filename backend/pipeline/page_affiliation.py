"""Affiliation from the researcher's own homepage.

A researcher's homepage says where they work now ("I am an assistant
professor at ..."), which RePEc, OpenAlex and ORCID often do not: they list
several workplaces, an old one, or none. The bio call that already reads the
HOME page (``backend.pipeline.description``) also returns the employer and
job title as the page writes them. This module checks that answer and saves it.

Writing is off unless ``PAGE_AFFILIATION_ENABLED=true``: until then a read
changes only the bio, as before, and ``backfill-bios --dry-run`` shows what
the rules below would do.

What counts as the page's employer:

* It must appear word for word on the page text the model saw (case, accents
  and punctuation aside), so an invented or paraphrased name is never stored.
* It must name an institution: not a bare unit ("Department of Economics"),
  not only generic words ("University", "Economics", "Research"), not a
  country or US state, and not a single ordinary word ("Mannheim" is as
  likely the city): a single word passes only as an acronym ("NBER") or a
  curated name ("ifo").
* At least one place on the page where it appears must not follow a cue for
  another kind of tie ("visiting", "previously", "formerly", a degree such as
  "B.A." or "PhD from"), whichever cue is nearest before it, nor be followed
  within three words by "visiting", "formerly", "until" and the like.
* Only pages that name their owner count (``researcher_urls.ownership_flag``
  is not ``owner_not_named``); the page types are HOME/HOMEPAGE and the
  RePEc-registered ``personal`` homepage.

What is saved:

* An empty affiliation is filled.
* The same institution (``same_institution`` or the same institution key)
  keeps the stored spelling.
* A different institution replaces the stored one only on stronger evidence:
  a place on the page where the nearest cue is employment ("professor",
  "economist", "PhD candidate", "I am", ...), and the page's value must not
  be a shorter part of the stored one ("Mannheim" never replaces "University
  of Mannheim"), nor a research network (NBER, CEPR, CESifo, ...).
  Otherwise the stored value stays (outcome ``kept``).
* The job title is saved with a filled, replaced or confirmed employer.

Records:

* ``researcher_affiliation_checks``: one row per researcher with the last
  read (page hash, outcome, what the page said), so a page is read once per
  version, and ``homepage_affiliation``, the stored value the homepage last
  set or confirmed. That mark outlives later reads, and while the stored
  affiliation still equals it, the RePEc repair script leaves it alone.
* ``researcher_affiliation_changes``: append-only, one row per change made
  here (affiliation and job title before and after), which
  ``scripts/undo_page_affiliations.py`` restores from.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone

from backend.database import execute_query, fetch_one
from backend.database.snapshots import append_researcher_snapshot
from backend.enrichment.affiliation import same_institution
from backend.pipeline import bio_quote
from backend.institutions import (
    _CURATED_BY_KEY, _MULTIWORD_STATES, _US_STATES, _fold, _is_acronym, _is_country,
    canonical_institution, institution_key,
)
from backend.pipeline.description import looks_like_reasoning, strip_thought_blocks

logger = logging.getLogger(__name__)

# Page types whose text speaks for the researcher (upper-cased).
OWN_PAGE_TYPES = frozenset({"HOME", "HOMEPAGE", "PERSONAL"})
OWNER_NOT_NAMED = "owner_not_named"

MAX_AFFILIATION_CHARS = 200
MAX_POSITION_CHARS = 150
_NULL_ANSWERS = {"", "null", "none", "n/a", "na", "unknown", "not stated", "not specified"}
# A unit without its institution says nothing about where someone works.
_UNIT_ONLY = re.compile(
    r"^(the )?(department|dept|dep|dipartimento|departamento|departement|departament|faculty|faculdade"
    r"|facultad|faculte|fakultat|school of|graduate school of|division|chair|lehrstuhl|section|area"
    r"|economics department|research group|group)\b"
)
# Words that name a kind of place, not a place. A value made only of these
# ("University", "School of Economics", "Research Department") names nothing.
_GENERIC_WORDS = frozenset("""
the of and for in at de del der des di du la le
university universities universitat universita universidad universidade universite universiteit
college institute institut instituto istituto school schools academy
economics economic economy research department departments dept faculty
centre center centro business management studies study science sciences social
graduate division group lab laboratory program programme unit chair section
""".split())

# Cues before (or just after) a mention of the employer on the page. The
# nearest cue before a mention decides what the mention is.
_POSITIVE_CUES = (
    "professor", "prof", "lecturer", "reader", "economist", "economists", "researcher",
    "research associate", "research scientist", "scientist", "postdoc", "postdoctoral",
    "post doc", "fellow", "assistant", "associate", "director", "head", "chair", "dean",
    "candidate", "student", "doctoral", "phd candidate", "phd student", "i am", "i m",
    "im", "work at", "working at", "works at", "employed", "joined", "faculty member",
    "currently", "now at", "presently", "staff", "analyst", "advisor", "adviser",
    "department of", "dept of", "faculty of", "school of", "position",
)
_NEGATIVE_CUES = (
    "visiting", "visitor", "visited", "previously", "formerly", "former", "prior to",
    "before joining", "until", "alumnus", "alumna", "alumni", "graduated", "graduate of",
    "received", "obtained", "earned", "degree", "diploma", "bachelor", "master", "masters",
    "ba", "b a", "bsc", "b sc", "ma", "m a", "msc", "m sc", "mphil", "m phil", "mba",
    "phd from", "ph d from", "phd in", "ph d in", "phd", "ph d", "doctorate", "dphil",
    "affiliate", "affiliated", "research affiliate",
)
_CUE_RE = re.compile(
    r"(?<![^ ])(" + "|".join(
        re.escape(c) for c in sorted(set(_POSITIVE_CUES) | set(_NEGATIVE_CUES), key=len, reverse=True)
    ) + r")(?![^ ])"
)
_POSITIVE = frozenset(_POSITIVE_CUES)
# A cue right after the name that makes it something else ("Université de
# Montréal (visiting)", "Bundesbank, formerly"): within its next three words.
_NEGATIVE_RIGHT_AFTER = frozenset({"visiting", "visitor", "previously", "formerly", "former", "until"})
# Research networks: membership is not employment, so they fill an empty
# affiliation at most and never replace one.
_NETWORK_KEYS = frozenset(institution_key(n) for n in (
    "NBER", "National Bureau of Economic Research", "CEPR", "Centre for Economic Policy Research",
    "CESifo", "CESifo Network", "J-PAL", "IPA", "Innovations for Poverty Action", "BREAD", "ECGI",
))
_BEFORE_CHARS = 80
_AFTER_CHARS = 60

# Outcomes stored in researcher_affiliation_checks.outcome.
SET = "set"            # the page's employer was saved (replaced or filled)
SAME = "same"          # the page names the stored institution
KEPT = "kept"          # the page names another employer, not strongly enough to replace
NONE = "none"          # the page states no employer
REJECTED = "rejected"  # the answer failed the checks (not on the page, a bare unit, ...)
SKIPPED = "skipped"    # the page does not name its owner
FAILED = "failed"      # the call failed; retried later
OFF = "off"            # PAGE_AFFILIATION_ENABLED is off: employer not read, nothing recorded
# Outcomes that mean the stored value comes from (or agrees with) the homepage.
HOMEPAGE_OUTCOMES = (SET, SAME)


def employer_writes_enabled() -> bool:
    """PAGE_AFFILIATION_ENABLED (default off): may page reads change affiliations?"""
    return os.environ.get("PAGE_AFFILIATION_ENABLED", "false").strip().lower() == "true"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _tidy(value) -> str | None:
    if value is None:
        return None
    text = strip_thought_blocks(str(value))
    text = " ".join(text.split()).strip().strip("\"'").strip(" .,;:")
    if text.lower() in _NULL_ANSWERS or looks_like_reasoning(text) or any(c in text for c in "{}<>"):
        return None
    return text


_APOSTROPHES = re.compile(r"['’]")


def _fold_words(text: str) -> str:
    """``_fold`` with apostrophes as word breaks ("l'Université" has "universite")."""
    return _fold(_APOSTROPHES.sub(" ", text))


def _mentions(value: str, page_text: str) -> list[tuple[str, str]]:
    """(text before, text after) each whole-word mention of ``value`` on the folded page."""
    folded = _fold_words(value)
    if not folded:
        return []
    page = _fold_words(page_text)
    return [(page[max(0, m.start() - _BEFORE_CHARS):m.start()], page[m.end():m.end() + _AFTER_CHARS])
            for m in re.finditer(r"(?<![^ ])" + re.escape(folded) + r"(?![^ ])", page)]


def on_page(value: str, page_text: str) -> bool:
    """True when ``value`` appears as whole words in ``page_text``."""
    return bool(_mentions(value, page_text))


def _nearest_cue_before(before: str) -> str | None:
    cues = list(_CUE_RE.finditer(before))
    return cues[-1].group(1) if cues else None


def _mention_kind(before: str, after: str) -> str:
    """'positive', 'negative' or 'plain' for one mention, by its nearest cue."""
    if _NEGATIVE_RIGHT_AFTER.intersection(after.split()[:3]):
        return "negative"
    cue = _nearest_cue_before(before)
    if cue is not None:
        return "positive" if cue in _POSITIVE else "negative"
    first_after = _CUE_RE.search(after)
    if first_after and first_after.group(1) in _POSITIVE:
        return "positive"
    return "plain"


def _names_a_place(text: str) -> bool:
    """False for values that name no particular institution."""
    words = _fold(text).split()
    if not words or all(w in _GENERIC_WORDS for w in words):
        return False
    folded = " ".join(words)
    if _is_country(folded) or folded in _US_STATES or folded in _MULTIWORD_STATES:
        return False
    if len(words) == 1:
        # One ordinary word ("Mannheim", "Harvard") may be a city or a
        # school's informal name; an acronym or a curated name is an employer.
        return _is_acronym(text) or institution_key(text) in _CURATED_BY_KEY
    return True


def clean_page_affiliation(value, page_text: str) -> str | None:
    """The employer as written on the page, or None if it is not storable."""
    text = _tidy(value)
    if not text or len(text) > MAX_AFFILIATION_CHARS or len(text) < 3:
        return None
    if all(_UNIT_ONLY.match(_fold(part)) for part in text.split(",") if part.strip()):
        return None
    if not _names_a_place(text) or canonical_institution(text) is None:
        return None
    mentions = _mentions(text, page_text)
    if not mentions or all(_mention_kind(b, a) == "negative" for b, a in mentions):
        return None
    return text


def strong_enough_to_replace(page_value: str, stored: str | None, page_text: str) -> bool:
    """May ``page_value`` replace a stored affiliation for another institution?"""
    if institution_key(page_value) in _NETWORK_KEYS:
        return False
    if stored:
        page_folded, stored_folded = _fold(page_value), _fold(stored)
        if page_folded and f" {page_folded} " in f" {stored_folded} ":
            return False  # "Mannheim" is part of "University of Mannheim"
    return any(_mention_kind(b, a) == "positive" for b, a in _mentions(page_value, page_text))


def clean_page_position(value, page_text: str) -> str | None:
    """The job title as written on the page, or None."""
    text = _tidy(value)
    if not text or len(text) > MAX_POSITION_CHARS or not on_page(text, page_text):
        return None
    return text


def _key(value: str | None) -> str:
    canon = canonical_institution(value)
    return canon[1] if canon else institution_key(value)


def names_same_institution(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return same_institution(a, b) or _key(a) == _key(b)


def _cut(value: str | None, size: int = 255) -> str | None:
    return (value or "")[:size] or None


def record_check(researcher_id: int, url_id: int | None, content_hash: str | None, outcome: str,
                 page_affiliation: str | None = None, homepage_affiliation: str | None = None,
                 now: datetime | None = None) -> None:
    """Record the last read. ``homepage_affiliation`` changes only on set/same."""
    execute_query(
        """INSERT INTO researcher_affiliation_checks
               (researcher_id, url_id, content_hash, outcome, page_affiliation,
                homepage_affiliation, checked_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON DUPLICATE KEY UPDATE url_id = VALUES(url_id), content_hash = VALUES(content_hash),
               outcome = VALUES(outcome), page_affiliation = VALUES(page_affiliation),
               homepage_affiliation = IF(VALUES(outcome) IN ('set', 'same'),
                                         VALUES(homepage_affiliation), homepage_affiliation),
               checked_at = VALUES(checked_at)""",
        (researcher_id, url_id, content_hash, outcome, _cut(page_affiliation),
         _cut(homepage_affiliation) if outcome in HOMEPAGE_OUTCOMES else None, now or _utcnow()),
    )


def record_change(researcher_id: int, url_id: int | None, content_hash: str | None, *,
                  previous_affiliation: str | None, new_affiliation: str | None,
                  previous_position: str | None, new_position: str | None,
                  now: datetime | None = None) -> None:
    """Append one change to researcher_affiliation_changes (the undo record)."""
    execute_query(
        """INSERT INTO researcher_affiliation_changes
               (researcher_id, url_id, content_hash, previous_affiliation, new_affiliation,
                previous_position, new_position, changed_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
        (researcher_id, url_id, content_hash, previous_affiliation, new_affiliation,
         previous_position, new_position, now or _utcnow()),
    )


def _employer_outcome(affiliation: str | None, result, page_text: str,
                      owner_named: bool) -> tuple[str, str | None]:
    """(outcome, page's cleaned employer) for one read."""
    if not owner_named:
        return SKIPPED, None
    page_affiliation = clean_page_affiliation(result.affiliation, page_text)
    if page_affiliation is None:
        return (REJECTED if _tidy(result.affiliation) else NONE), None
    if names_same_institution(affiliation, page_affiliation):
        return SAME, page_affiliation
    if affiliation and not strong_enough_to_replace(page_affiliation, affiliation, page_text):
        return KEPT, page_affiliation
    return SET, page_affiliation


def _choose_bio(researcher_id: int, stored: str | None, result, page_text: str,
                last_name: str | None, keep_description: bool, quotes: bool) -> tuple[str | None, str]:
    """(bio to store, kind): kind is "quote", "ai", "kept" or "none".

    A quote found on the page always wins (see backend.pipeline.bio_quote).
    Otherwise the AI summary fills a missing bio and, on a live refresh,
    replaces the stored one, except a stored quote still on the page.
    """
    if quotes:
        quote = bio_quote.clean_quote(result.quote, page_text, last_name)
        if quote:
            return quote, "quote"
    if not result.description:
        return stored, "kept" if stored else "none"
    if stored and keep_description:
        return stored, "kept"
    if stored and bio_quote.is_quote(researcher_id, stored) and bio_quote.find_on_page(stored, page_text):
        return stored, "kept"
    return result.description, "ai"


def save_page_profile(researcher_id: int, *, url: str, url_id: int | None, content_hash: str | None,
                      page_text: str, result, owner_named: bool = True,
                      keep_description: bool = False, dry_run: bool = False,
                      report: list | None = None, employer: bool | None = None,
                      quotes: bool | None = None) -> str:
    """Save what one bio call read from the researcher's own page.

    ``result`` is a ``DescriptionResult``. The bio is a passage quoted from
    the page when ``quotes`` (default: ``bio_quote.quotes_enabled()``) or
    ``dry_run`` and the page has one; else the AI summary when there is one
    (unless ``keep_description``: the bio backfill only fills missing bios,
    or replaces an AI one with a quote). The employer and job title follow the module rules, only when
    ``employer`` (default: ``employer_writes_enabled()``) or ``dry_run``;
    otherwise the read changes the bio only and returns OFF. Returns the
    outcome recorded in ``researcher_affiliation_checks``, or FAILED without
    recording when the call failed. ``dry_run`` writes no researcher data and
    no records; ``report`` gets one dict per call (id, before, page, after,
    outcome).
    """
    if result.failed:
        return FAILED
    employer = employer_writes_enabled() if employer is None else employer
    quotes = bio_quote.quotes_enabled() if quotes is None else quotes
    row = fetch_one(
        "SELECT position, affiliation, description, last_name FROM researchers WHERE id = %s",
        (researcher_id,),
    )
    if not row:
        return FAILED
    position, affiliation = row["position"], row["affiliation"]
    description, bio_kind = _choose_bio(researcher_id, row["description"], result, page_text,
                                        row.get("last_name"), keep_description, quotes or dry_run)

    if employer or dry_run:
        outcome, page_affiliation = _employer_outcome(affiliation, result, page_text, owner_named)
    else:
        outcome, page_affiliation = OFF, None
    if outcome == SET:
        affiliation = page_affiliation
    if outcome in HOMEPAGE_OUTCOMES:
        position = clean_page_position(result.position, page_text) or position

    if report is not None:
        report.append({"id": researcher_id, "url": url, "outcome": outcome, "before": row["affiliation"],
                       "page": page_affiliation or _tidy(result.affiliation), "after": affiliation,
                       "bio": bio_kind, "bio_text": description if bio_kind in ("quote", "ai") else None})
    if dry_run:
        return outcome
    if (position, affiliation, description) != (row["position"], row["affiliation"], row["description"]):
        append_researcher_snapshot(researcher_id, position, affiliation, description, source_url=url)
    if bio_kind == "quote":
        bio_quote.record_quote(researcher_id, description, url)
    if outcome == OFF:
        return outcome
    if (position, affiliation) != (row["position"], row["affiliation"]):
        record_change(researcher_id, url_id, content_hash,
                      previous_affiliation=row["affiliation"], new_affiliation=affiliation,
                      previous_position=row["position"], new_position=position)
    if outcome == SET:
        logger.info("Affiliation from homepage for researcher %s: %r -> %r (%s)",
                    researcher_id, row["affiliation"], affiliation, url)
    record_check(researcher_id, url_id, content_hash, outcome,
                 page_affiliation=page_affiliation or _tidy(result.affiliation),
                 homepage_affiliation=affiliation)
    return outcome


def homepage_affiliation_ids(researcher_ids) -> set[int]:
    """Of ``researcher_ids``, those whose stored affiliation their homepage set or confirmed.

    The mark lasts until the stored affiliation changes, whatever later reads
    of the page found.
    """
    from backend.database import fetch_all

    ids = sorted({int(i) for i in researcher_ids})
    found: set[int] = set()
    for start in range(0, len(ids), 1000):
        chunk = ids[start:start + 1000]
        marks = ", ".join(["%s"] * len(chunk))
        rows = fetch_all(
            f"SELECT c.researcher_id FROM researcher_affiliation_checks c "
            f"JOIN researchers r ON r.id = c.researcher_id "
            f"WHERE c.homepage_affiliation IS NOT NULL AND c.homepage_affiliation = r.affiliation "
            f"AND c.researcher_id IN ({marks})",
            tuple(chunk),
        )
        found.update(int(r["researcher_id"]) for r in rows)
    return found
