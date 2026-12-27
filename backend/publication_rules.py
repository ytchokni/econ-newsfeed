"""Shared publication rules, independent of extraction and database clients."""
import os
import re
from datetime import datetime, timedelta, timezone


_SERIES_ONLY = re.compile(
    r"(?:NBER|National Bureau of Economic Research|CEPR|Centre for Economic Policy Research|"
    r"IZA|RIETI|SSRN|CESifo|CES-ifo|IMF|International Monetary Fund|ECB|"
    r"European Central Bank|World Bank|World Bank Policy Research|"
    r"HBS|Harvard Business School)"
    r"(?:\s+(?:(?:policy\s+)?research\s+|working\s+|discussion\s+)?papers?)?"
    r"(?:\s+series)?(?:\s*(?:no\.?|number|#)?\s*[0-9][0-9./-]*)?",
    re.IGNORECASE,
)


# Any institution's own series: "KRTK-KTI Working Papers", "Kiel Working
# Paper No. 2201". A label that also names a journal is not series-only.
_NAMED_SERIES = re.compile(
    r"[^;|]{1,80}?\b(?:working|discussion)\s+papers?(?:\s+series)?"
    r"(?:[\s,]*(?:no\.?|number|#)?\s*[0-9][0-9./-]*)?\.?",
    re.IGNORECASE,
)
_SERIES_JOURNAL_WORD = re.compile(r"\bjournal\b|\breview\b|\bquarterly\b|\beconometrica\b", re.IGNORECASE)


def is_working_paper_series(venue: str | None) -> bool:
    """Recognize a series-only venue; mixed journal/series labels stay untouched."""
    if not venue:
        return False
    venue = venue.strip()
    if _SERIES_ONLY.fullmatch(venue) is not None:
        return True
    return _NAMED_SERIES.fullmatch(venue) is not None and not _SERIES_JOURNAL_WORD.search(venue)


# DOIs of preprint servers and working-paper series. The year of such a record
# is when the paper was posted, never the year of the journal article.
_PREPRINT_DOI = re.compile(
    r"^10\.(?:2139/ssrn|48550/|3386/[wth]\d|1920/wp|31222/|31219/|31234/|31235/|33774/|21203/rs|20944/preprints"
    r"|1101/|5089/978|1596/1813-9450|1596/\d+$|24149/|17016/feds|17016/ifdp|26509/frbc-wp|20955/wp|24148/wp|21033/wp"
    r"|29338/wp|21799/frbp\.wp|59576/sr|1787/\w+-en$|18235/)", re.IGNORECASE)


def is_preprint_doi(doi: str | None) -> bool:
    return bool(doi) and _PREPRINT_DOI.match(doi.strip()) is not None


# ── Feed event plausibility ──
#
# Shared by the extraction pipeline (which decides whether to emit an event),
# scripts/cleanup_spurious_feed_events.py and the data-quality invariants, so
# all three agree on what a spurious event is.

# A new_paper event is suppressed when the paper is dated more than this many
# years before the event (issue #261: 2002 ZEW papers posted as new in 2026).
NEW_PAPER_MAX_AGE_YEARS = 2

# A paper already in the database can still earn a new_paper event the first
# time another URL lists it, but only within this window of its discovery
# (e.g. a coauthor's page catching up a few days later).
NEW_PAPER_MAX_DISCOVERY_LAG_DAYS = 7

# A "now published" event is suppressed when the publication year is more
# than this many years before the event (issue #264). Override with the
# FEED_PUBLISHED_MAX_AGE_YEARS env var (e.g. 2 for a gentler window).
PUBLISHED_MAX_AGE_YEARS = int(os.environ.get("FEED_PUBLISHED_MAX_AGE_YEARS", "1"))

# Other forward transitions (R&R, accepted) carry the working-paper year,
# which can legitimately be several years old.
STATUS_CHANGE_MAX_AGE_YEARS = 10

# The long-page backfill (#283) reads page entries no extraction saw before:
# an "accepted" or R&R there may be years old, so every status it announces
# must be as recent as a "published" one.
BACKFILL_STATUS_CHANGE_MAX_AGE_YEARS = PUBLISHED_MAX_AGE_YEARS

# Status transitions that earn a status_change event. Accepted -> published
# is not news (the acceptance was), and the feed hides any such event
# (backend.database.papers.feed_visible_event_sql).
INTERESTING_STATUS_TRANSITIONS: frozenset[tuple[str, str]] = frozenset({
    ("working_paper", "revise_and_resubmit"),
    ("working_paper", "accepted"),
    ("working_paper", "published"),
    ("work_in_progress", "revise_and_resubmit"),
    ("work_in_progress", "accepted"),
    ("work_in_progress", "published"),
    ("revise_and_resubmit", "accepted"),
    ("revise_and_resubmit", "published"),
})

# Statuses that claim a journal outcome and so must name a journal venue.
JOURNAL_STATUSES = frozenset({"accepted", "published"})

_YEAR = re.compile(r"\b(1[89]\d\d|20\d\d)\b")

# Venue words that mark a series, outlet or format rather than a journal.
_NON_JOURNAL_VENUE = re.compile(
    r"\b(?:working|discussion|policy|occasional|staff|background|technical|research|conference|"
    r"job\s+market|seminar)\s+(?:papers?|notes?|briefs?|reports?|series)\b"
    r"|\b(?:policy|economic|research|issue)\s+(?:briefs?|memos?|insights?|letters?\s+from)\b"
    r"|\bbriefs?\b|\bblogs?\b|\bop-?eds?\b|\bcolumns?\b|\bnewsletters?\b|\bpodcasts?\b"
    r"|\bpreprints?\b|\bmimeo\b|\bmanuscripts?\b|\bunpublished\b|\bthesis\b|\bdissertation\b"
    r"|\bpress\s+releases?\b|\bcommentary\b|\bsubstack\b|\bmedium\.com\b|\bvoxeu\b|\bvox\s+column\b"
    r"|\bssrn\b|\barxiv\b|\brepec\b|\bideas\s+for\s+india\b|\bW\.?P\.?\b|\bD\.?P\.?\b"
    r"|\bedited\s+volumes?\b|\bin\s+preparation\b|\bsubmitted\b|\bunder\s+review\b"
    r"|\bFEDS\s+notes\b|\bfinancial\s+times\b|\bresearch\s+memoranda\b|\bdocumentos\s+de\s+trabajo\b"
    r"|\bborradores\s+de\b|\bquaderni\b|\bensaios\s+econ"
    # Studies a parliament commissions, and meetings where a paper was only presented
    r"|\beuropean\s+parliament\b|\bjoint\s+conference\s+of\b|\bstudy\s+group\s+meeting\b",
    re.IGNORECASE,
)

# Printed in proceedings, or a computer-science conference, whose papers are
# refereed publications (ECAI, AAMAS, EC, AlgoTel).
_PROCEEDINGS = re.compile(
    r"\bproceedings\b|\bprocs?\b|\bactes\b|\bartificial\s+intelligence\b|\bmulti-?agent\b|\bmachine\s+learning\b"
    r"|\bneural\s+information\b|\bcomputation(?:al)?\b|\balgotel\b|\balgorithm\w*|\bdecision\s+and\s+control\b",
    re.IGNORECASE)

# Meetings where a paper was presented: "60th ERSA Congress", "Journées de
# statistique", and HAL's "<meeting>, Jul 2023, Strasbourg, France".
_MEETING = re.compile(
    r"\bcongress(?:es)?\b|\bcongr[eè]s\b|\bcolloques?\b|\bcolloquium\b|\bsymposi(?:um|a)\b|(?<=\S\s)meetings?\b"
    r"|\bjourn[ée]es\b|\bjourn[ée]e\s+d.?[ée]tudes?\b|\bworkshops?\b|\brencontres\b"
    r"|,\s(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s(?:19|20)\d\d,\s+(?!pp?\b|vol|no\b|issue)[^\W\d]",
    re.IGNORECASE)
# ... unless the label is a book, a series, a journal's symposium issue, or a
# computer-science meeting that publishes its papers.
_MEETING_OUTLET = re.compile(
    r"\bpress\b|\bspringer\b|\bpalgrave\b|\belsevier\b|\blecture\s+notes\b|\bmonographs?\b|\bvol(?:ume)?s?\b"
    r"|\bseries\b|\bedited\s+by\b|\badvances\s+in\s+econom|\bsymposi(?:um|a)\s+(?:issue|on\s+motivation|in\s+economic\s+theory)\b"
    r"|\(\s*symposium\b|\bcongress\s*(?:&|and)\s*the\s+presidency\b|\bjackson\s+hole\b|\bcolloquium\s+mathematicum\b"
    r"|\bcomput(?:ing|er\s+(?:science|vision))\b|\bautomata\b|\binternet\s+and\s+network\s+economics\b"
    r"|\b(?:ACM|IEEE|AAAI|SIAM|USENIX|IJCAI|KDD|LNCS|LNAI|ICML|ICLR|NeurIPS|NIPS|SODA|STOC|FOCS|ICALP|AISTATS)\b",
    re.IGNORECASE)


def is_proceedings_venue(venue: str | None) -> bool:
    return bool(venue) and _PROCEEDINGS.search(venue) is not None


def _is_meeting(venue: str) -> bool:
    return (_MEETING.search(venue) is not None and not is_proceedings_venue(venue)
            and _MEETING_OUTLET.search(venue) is None)


# Words that identify a journal even when a series is named alongside it,
# e.g. "NBER WP 123; published in Journal of Finance".
_JOURNAL_HINT = re.compile(
    r"\bjournal\b|\breview\b|\bquarterly\b|\beconometrica\b|\beconomica\b|\bannals\b"
    r"|\bletters\b|\bproceedings\b|\btransactions\b|\bAEJ\b|\bAER\b|\bQJE\b|\bJPE\b|\bREStud\b|\bReStat\b",
    re.IGNORECASE,
)


# A chapter in an edited volume is not a journal outcome, whatever words its
# book title holds: "In N. Loges and J. Davies (eds.). In a New Key ...".
_EDITED_VOLUME = re.compile(r"^in\s+\S|\(eds?\.?\)|\beds?\.\s*[),:]", re.IGNORECASE)


def parse_year(value) -> int | None:
    """First plausible four-digit year in a stored year value ('2024', '2023-24')."""
    if value is None:
        return None
    if isinstance(value, int):
        return value if 1800 <= value <= 2100 else None
    match = _YEAR.search(str(value))
    return int(match.group(1)) if match else None


def is_stale_year(year, reference_year: int, max_age_years: int) -> bool:
    """True when year is known and more than max_age_years before reference_year."""
    parsed = parse_year(year)
    return parsed is not None and reference_year - parsed > max_age_years


def is_journal_venue(venue: str | None) -> bool:
    """Whether a venue plausibly names a journal (or book) outlet.

    Blank venues, working-paper series, blog/brief/column outlets and meetings
    are not journals. A label that mentions both a series and a journal word counts
    as a journal, because the journal is the newer, more specific outcome.
    """
    if not venue or not venue.strip():
        return False
    venue = venue.strip()
    if _EDITED_VOLUME.search(venue):
        return False
    if _JOURNAL_HINT.search(venue) and not re.search(
            r"\b(?:working|discussion)\s+papers?\b", venue, re.IGNORECASE):
        return True
    if is_working_paper_series(venue):
        return False
    if _JOURNAL_HINT.search(venue):
        # "Review of X; NBER Working Paper 123" — journal named alongside a series.
        return bool(re.search(r"\bjournal\b|\breview\s+of\b|\beconometrica\b", venue, re.IGNORECASE))
    return _NON_JOURNAL_VENUE.search(venue) is None and not _is_meeting(venue)


def status_change_suppression_reason(new_status: str | None, venue: str | None,
                                     year, reference_year: int,
                                     published_max_age_years: int | None = None,
                                     max_age_years: int | None = None,
                                     old_status_observed: bool = True) -> str | None:
    """Why a forward status_change event would be spurious, or None if plausible.

    max_age_years, when given, bounds every status (the long-page backfill,
    whose entries may have sat unread on the page for years).

    old_status_observed=False (passed only by the first full read of a page
    earlier extractions saw cut off) means no earlier snapshot of the paper
    recorded the status it moves away from, so the "change" may be years old
    (a legacy row stored as a working paper while its page already said
    "forthcoming").
    """
    if not old_status_observed:
        return "old status never observed"
    if new_status in JOURNAL_STATUSES and not is_journal_venue(venue):
        return "no journal venue"
    if max_age_years is not None:
        max_age = max_age_years
    elif new_status == "published":
        max_age = PUBLISHED_MAX_AGE_YEARS if published_max_age_years is None else published_max_age_years
    else:
        max_age = STATUS_CHANGE_MAX_AGE_YEARS
    if is_stale_year(year, reference_year, max_age):
        return f"year {parse_year(year)} older than {max_age}y"
    return None


def _as_utc(value: datetime) -> datetime:
    """MySQL returns naive UTC datetimes; the pipeline passes aware ones."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


# Paper identifiers that date a paper by themselves. SSRN abstract IDs and
# NBER working-paper numbers grow over time: each pair is (an ID somewhat
# below the first one of the next year, year), so an ID under the bound was
# posted in that year or earlier. The bounds err low; an ID just above one is
# simply dated a year later, which suppresses less.
_SSRN_YEAR_BOUNDS = (
    (1_450_000, 2009), (2_150_000, 2012), (2_450_000, 2014), (2_600_000, 2015),
    (2_800_000, 2016), (3_000_000, 2017), (3_200_000, 2018), (3_400_000, 2019),
    (3_650_000, 2020), (3_850_000, 2021), (4_150_000, 2022), (4_500_000, 2023),
    (4_900_000, 2024),
)
_NBER_YEAR_BOUNDS = (
    (19_500, 2013), (20_600, 2014), (21_600, 2015), (22_700, 2016), (24_000, 2017),
    (25_200, 2018), (26_400, 2019), (28_000, 2020), (29_400, 2021), (30_600, 2022),
    (31_800, 2023), (33_000, 2024),
)
_SSRN_ID = re.compile(r"ssrn\.com/.*?\babstract(?:_?id)?=(\d{5,8})|\bssrn\.(\d{5,8})\b|ssrn\.com/abstract=(\d{5,8})",
                      re.IGNORECASE)
_ARXIV_ID = re.compile(r"arxiv(?:\.org/(?:abs|pdf)/|[.:/])\s*(\d{2})(\d{2})\.\d{4,5}", re.IGNORECASE)
_NBER_ID = re.compile(r"(?:nber\.org/(?:papers|system/files/working_papers)/|10\.3386/)w(\d{3,6})\b",
                      re.IGNORECASE)


def _bounded_year(number: int, bounds: tuple[tuple[int, int], ...]) -> int | None:
    for bound, year in bounds:
        if number < bound:
            return year
    return None


def identifier_year(value: str | None) -> int | None:
    """The latest year a paper with this SSRN, arXiv or NBER link or DOI can
    date from, or None ("papers.cfm?abstract_id=2978127" -> 2017)."""
    if not value:
        return None
    m = _SSRN_ID.search(value)
    if m:
        return _bounded_year(int(next(g for g in m.groups() if g)), _SSRN_YEAR_BOUNDS)
    m = _ARXIV_ID.search(value)
    if m and 1 <= int(m.group(2)) <= 12:
        return 2000 + int(m.group(1))
    m = _NBER_ID.search(value)
    if m:
        return _bounded_year(int(m.group(1)), _NBER_YEAR_BOUNDS)
    return None


def earliest_identifier_year(values) -> int | None:
    years = [y for y in (identifier_year(v) for v in values or ()) if y is not None]
    return min(years) if years else None


def new_paper_suppression_reason(*, is_new: bool, is_seed: bool, discovered_at: datetime | None,
                                 year, already_announced: bool, event_at: datetime,
                                 identifier_year: int | None = None) -> str | None:
    """Why a new_paper event would be spurious, or None if the paper is genuinely new.

    A paper is new when this save created it, or when it was discovered (not
    as a seed) only days before another URL listed it. Seed and backfilled
    papers, papers known for longer, and papers dated years before the event
    are not news (issue #261). identifier_year is the earliest year the
    paper's links or DOI date it to (see identifier_year()).
    """
    if is_seed:
        return "seed paper"
    if already_announced:
        return "already announced"
    if (not is_new and discovered_at is not None
            and _as_utc(event_at) - _as_utc(discovered_at) > timedelta(days=NEW_PAPER_MAX_DISCOVERY_LAG_DAYS)):
        return f"known since {discovered_at:%Y-%m-%d}"
    if is_stale_year(year, event_at.year, NEW_PAPER_MAX_AGE_YEARS):
        return f"year {parse_year(year)} older than {NEW_PAPER_MAX_AGE_YEARS}y"
    # The page may give no year: a paper's SSRN/arXiv/NBER link dates it
    # (SSRN 2978127, posted in 2017, shown as new in December 2026).
    if is_stale_year(identifier_year, event_at.year, NEW_PAPER_MAX_AGE_YEARS):
        return f"identifier from {identifier_year} older than {NEW_PAPER_MAX_AGE_YEARS}y"
    return None
