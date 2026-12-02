"""Resolve DOIs from publisher URLs via regex extraction and Crossref API."""
import logging
import re
from urllib.parse import unquote

import requests

logger = logging.getLogger(__name__)

_CROSSREF_BASE = "https://api.crossref.org"
_session = None


# A component DOI names a supplement, figure or table of an article, never the
# article itself. PLOS gives them the article DOI plus .s001 (supporting
# information), .g001 (figure) or .t001 (table), so the article is clear.
_PLOS_COMPONENT = re.compile(r'^(10\.1371/journal\.[a-z]+\.\d{7})\.[sgt]\d{3,4}$', re.I)
# Elsewhere the parent is not reliably the article: drop these.
_COMPONENT = re.compile(r'\.s\d{3,4}$|/suppl?(?:[-_./]|$)|\.suppl(?:[-_./]|$)', re.I)


def is_component_doi(value: str | None) -> bool:
    """A supplement/figure/table DOI (…pone.0239523.s001, …/suppl_file/x.pdf)."""
    value = (value or '').strip()
    value = re.sub(r'^https?://(?:dx\.)?doi\.org/|^doi:\s*', '', value, flags=re.I)
    return bool(_PLOS_COMPONENT.match(value) or _COMPONENT.search(value))


def normalize_doi(value: str | None) -> str | None:
    """Remove known publisher URL suffixes without truncating valid DOI paths.

    A PLOS component DOI becomes its article's DOI; other supplement DOIs are
    dropped (None), so they are never stored as a paper's DOI.
    """
    if not value:
        return None
    value = unquote(value).strip()
    value = re.sub(r'^https?://(?:dx\.)?doi\.org/|^doi:\s*', '', value, flags=re.I)
    value = re.split(r'[?#]|&[A-Za-z_][\w.-]*=', value, maxsplit=1)[0].rstrip('/')
    if not re.fullmatch(r'10\.\d{4,9}/\S+', value):
        return None
    plos = _PLOS_COMPONENT.match(value)
    if plos:
        return plos.group(1)
    if _COMPONENT.search(value):
        return None
    # OUP appends a numeric article-route ID after its DOI.
    if value.lower().startswith('10.1093/'):
        value = re.sub(r'/\d+$', '', value)
    if re.match(r'^10\.(1515|1111|1086|1177|1080|1007|1016)/', value):
        value = re.sub(r'/(html|abstract|pdf|epdf|full|fulltext)$', '', value, flags=re.I)
    return value


def _get_session():
    """Lazily create a requests session for Crossref API calls."""
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers.update({"User-Agent": "econ-newsfeed/1.0"})
    return _session


def extract_doi_from_url(url: str) -> str | None:
    """Extract a DOI from a publisher URL using regex. No API calls.

    Returns the DOI string (e.g. '10.1257/aer.20181234') or None.
    Only extracts DOIs that appear to be article-level identifiers.
    Synthesizes DOIs for SSRN URLs from the abstract_id parameter.
    """
    if not url:
        return None

    # Reject supplementary material / asset URLs (/doi/suppl/…, /suppl_file/…)
    if re.search(r'/(?:asset|supinfo|supp|suppl|suppl_file)/', url, flags=re.I):
        return None

    # Strip fragment
    url_clean = url.split('#')[0]

    # SSRN URLs: synthesize DOI from abstract_id parameter
    ssrn_match = re.search(r'ssrn\.com/.*abstract_id=(\d+)', url_clean)
    if ssrn_match:
        return f"10.2139/ssrn.{ssrn_match.group(1)}"

    # Match DOI pattern: 10.NNNN/anything-except-whitespace-?-#
    match = re.search(r'(?:^|[/=])(10\.\d{4,}/[^\s?#]+)', url_clean)
    if not match:
        return None

    return normalize_doi(match.group(1))


def extract_pii_from_url(url: str) -> str | None:
    """Extract a ScienceDirect PII from a URL. Returns PII string or None."""
    if not url:
        return None
    match = re.search(r'/pii/([A-Z0-9]+)', url)
    return match.group(1) if match else None


def resolve_pii_via_crossref(pii: str) -> str | None:
    """Resolve a ScienceDirect PII to a DOI via Crossref alternative-id filter."""
    try:
        resp = _get_session().get(
            f"{_CROSSREF_BASE}/works",
            params={"filter": f"alternative-id:{pii}", "rows": 1},
            timeout=10,
        )
        resp.raise_for_status()
        items = resp.json().get("message", {}).get("items", [])
        if items:
            return normalize_doi(items[0].get("DOI"))
    except (requests.RequestException, ValueError, KeyError) as e:
        logger.warning("Crossref PII lookup failed for %s: %s", pii, e)
    return None


def resolve_doi(url: str) -> str | None:
    """Resolve a DOI from a URL. Tries regex first, then PII→Crossref."""
    doi = extract_doi_from_url(url)
    if doi:
        return doi

    pii = extract_pii_from_url(url)
    if pii:
        return resolve_pii_via_crossref(pii)

    return None
