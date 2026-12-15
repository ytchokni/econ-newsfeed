"""Affiliation from the researcher's own homepage.

A researcher's homepage says where they work now ("I am an assistant
professor at ..."), which RePEc, OpenAlex and ORCID often do not: they list
several workplaces, an old one, or none. The bio call that already reads the
HOME page (``backend.pipeline.description``) also returns the employer and
job title as the page writes them. This module checks that answer and saves it:

* The employer must appear word for word on the page text the model saw
  (case, accents and punctuation aside), so an invented or paraphrased
  name is never stored. A bare unit ("Department of Economics") is not an
  employer; "Department of Economics, University of X" is.
* Only pages that name their owner count (``researcher_urls.ownership_flag``
  is not ``owner_not_named``); the page types are HOME/HOMEPAGE and the
  RePEc-registered ``personal`` homepage.
* The page's employer replaces the stored affiliation when they name
  different institutions (``same_institution`` or the same institution key)
  and fills an empty one. The same institution keeps the stored spelling.
  The job title is saved alongside when the page states one.
* Every read is recorded in ``researcher_affiliation_checks`` (page hash,
  what the page said, the value it replaced), so a page is read once per
  version and the RePEc repair script leaves homepage values alone.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from backend.database import execute_query, fetch_one
from backend.database.snapshots import append_researcher_snapshot
from backend.enrichment.affiliation import same_institution
from backend.institutions import _fold, canonical_institution, institution_key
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

# Outcomes stored in researcher_affiliation_checks.outcome.
SET = "set"            # the page's employer was saved (replaced or filled)
SAME = "same"          # the page names the stored institution
NONE = "none"          # the page states no employer
REJECTED = "rejected"  # the answer failed the checks (not on the page, a bare unit, ...)
SKIPPED = "skipped"    # the page does not name its owner
FAILED = "failed"      # the call failed; retried later
# Outcomes that mean the stored value comes from (or agrees with) the homepage.
HOMEPAGE_OUTCOMES = (SET, SAME)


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


def on_page(value: str, page_text: str) -> bool:
    """True when ``value`` appears as whole words in ``page_text``."""
    folded = _fold(value)
    return bool(folded) and f" {folded} " in f" {_fold(page_text)} "


def clean_page_affiliation(value, page_text: str) -> str | None:
    """The employer as written on the page, or None if it is not storable."""
    text = _tidy(value)
    if not text or len(text) > MAX_AFFILIATION_CHARS or len(text) < 3:
        return None
    if all(_UNIT_ONLY.match(_fold(part)) for part in text.split(",") if part.strip()):
        return None
    if canonical_institution(text) is None or not on_page(text, page_text):
        return None
    return text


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


def record_check(researcher_id: int, url_id: int | None, content_hash: str | None, outcome: str,
                 page_affiliation: str | None = None, previous_affiliation: str | None = None,
                 now: datetime | None = None) -> None:
    execute_query(
        """INSERT INTO researcher_affiliation_checks
               (researcher_id, url_id, content_hash, outcome, page_affiliation,
                previous_affiliation, checked_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON DUPLICATE KEY UPDATE url_id = VALUES(url_id), content_hash = VALUES(content_hash),
               outcome = VALUES(outcome), page_affiliation = VALUES(page_affiliation),
               previous_affiliation = VALUES(previous_affiliation), checked_at = VALUES(checked_at)""",
        (researcher_id, url_id, content_hash, outcome,
         (page_affiliation or "")[:255] or None, (previous_affiliation or "")[:255] or None,
         now or _utcnow()),
    )


def save_page_profile(researcher_id: int, *, url: str, url_id: int | None, content_hash: str | None,
                      page_text: str, result, owner_named: bool = True,
                      keep_description: bool = False, dry_run: bool = False,
                      report: list | None = None) -> str:
    """Save what one bio call read from the researcher's own page.

    ``result`` is a ``DescriptionResult``. The bio is written when there is
    one (unless ``keep_description``: the bio backfill only fills missing
    bios); the employer and job title per the module rules. Returns the
    outcome recorded in ``researcher_affiliation_checks``, or FAILED without
    recording when the call failed. ``dry_run`` writes nothing; ``report``
    gets one dict per call (id, before, page, after, outcome).
    """
    if result.failed:
        return FAILED
    row = fetch_one(
        "SELECT position, affiliation, description FROM researchers WHERE id = %s", (researcher_id,),
    )
    if not row:
        return FAILED
    position, affiliation, description = row["position"], row["affiliation"], row["description"]
    if result.description and not (keep_description and description):
        description = result.description

    page_affiliation = clean_page_affiliation(result.affiliation, page_text) if owner_named else None
    previous = None
    if not owner_named:
        outcome = SKIPPED
    elif page_affiliation is None:
        outcome = REJECTED if _tidy(result.affiliation) else NONE
    elif names_same_institution(affiliation, page_affiliation):
        outcome = SAME
    else:
        outcome, previous, affiliation = SET, affiliation, page_affiliation
    if outcome in HOMEPAGE_OUTCOMES:
        position = clean_page_position(result.position, page_text) or position

    if report is not None:
        report.append({"id": researcher_id, "url": url, "outcome": outcome, "before": row["affiliation"],
                       "page": page_affiliation or _tidy(result.affiliation), "after": affiliation})
    if dry_run:
        return outcome
    if (position, affiliation, description) != (row["position"], row["affiliation"], row["description"]):
        append_researcher_snapshot(researcher_id, position, affiliation, description, source_url=url)
    if outcome == SET:
        logger.info("Affiliation from homepage for researcher %s: %r -> %r (%s)",
                    researcher_id, previous, affiliation, url)
    record_check(researcher_id, url_id, content_hash, outcome,
                 page_affiliation=page_affiliation or _tidy(result.affiliation), previous_affiliation=previous)
    return outcome


def homepage_affiliation_ids(researcher_ids) -> set[int]:
    """Of ``researcher_ids``, those whose stored affiliation their homepage states."""
    from backend.database import fetch_all

    ids = sorted({int(i) for i in researcher_ids})
    found: set[int] = set()
    for start in range(0, len(ids), 1000):
        chunk = ids[start:start + 1000]
        marks = ", ".join(["%s"] * len(chunk))
        rows = fetch_all(
            f"SELECT researcher_id FROM researcher_affiliation_checks "
            f"WHERE outcome IN ('set', 'same') AND researcher_id IN ({marks})",
            tuple(chunk),
        )
        found.update(int(r["researcher_id"]) for r in rows)
    return found
