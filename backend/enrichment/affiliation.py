"""Which institution is a researcher's main affiliation.

RePEc profiles list every workplace an author registered, each with a share
("(90%) NTNU", "(10%) DIW Berlin"). The April 2026 import stored the first
``Workplace-Name`` of the person record, which is often a minority share: an
institute's research fellows, or a former employer the author never removed.
The rule here:

1. the workplace with the largest share wins;
2. a tie between different institutions goes to the one whose website shares
   a domain with the researcher's own homepage (a page they maintain);
3. otherwise the answer is unknown (``None``): callers keep what they have
   rather than guess.

A workplace's label is the last line of its IDEAS heading, the institution
itself ("Department of Economics / Example University" -> "Example
University"), which is also what the import stored as ``Workplace-Name``.
Spelling and grouping of institution names is a separate concern
(``scripts/harmonize_institutions.py``).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from backend.discovery.mining_policy import (
    TENANT_HOSTS, norm_name, normalized_url, registrable,
)

IDEAS_HOST = "ideas.repec.org"
_SHARE = re.compile(r"^\(\s*(\d{1,3})\s*%\s*\)\s*")
# Hosts many unrelated people share: a match on them says nothing.
_SHARED_REGISTRABLE = {"google.com", "github.io", "github.com", "wordpress.com", "blogspot.com",
                       "wixsite.com", "weebly.com", "squarespace.com", "netlify.app", "vercel.app",
                       "ssrn.com", "repec.org", "linkedin.com", "researchgate.net", "academia.edu"}


@dataclass(frozen=True)
class Workplace:
    """One affiliation on an IDEAS author page."""
    label: str                 # the institution (last heading line)
    lines: tuple[str, ...]     # every heading line, department first
    share: int | None          # percent; None when the page gives no share
    homepage: str | None = None
    handle: str | None = None  # RePEc:edi:...


@dataclass(frozen=True)
class Choice:
    label: str | None          # None: unknown, keep the stored value
    reason: str                # only | top_share | homepage_domain | same_institution | tie | none


def _site(url: str | None) -> str | None:
    clean = normalized_url(url) if url else None
    host = (urlparse(clean).hostname or "").lower() if clean else ""
    if not host:
        return None
    if host == "sites.google.com" or host.endswith(TENANT_HOSTS):
        return None
    site = registrable(host)
    return None if site in _SHARED_REGISTRABLE else site


def parse_ideas_affiliations(html: str, url: str) -> list[Workplace]:
    """The workplaces in the Affiliation tab of an IDEAS author page."""
    if (urlparse(url).hostname or "").lower() != IDEAS_HOST:
        return []
    soup = BeautifulSoup(html, "html.parser")
    pane = soup.select_one("#affiliation")
    if not pane:
        return []
    found = []
    for heading in pane.find_all("h3"):
        for br in heading.find_all("br"):
            br.replace_with("\n")
        text = heading.get_text()
        share = None
        match = _SHARE.match(text.strip())
        if match:
            share = int(match.group(1))
            text = text.strip()[match.end():]
        lines = tuple(line for line in (re.sub(r"\s+", " ", part).strip() for part in text.split("\n")) if line)
        if not lines:
            continue
        homepage = handle = None
        for sibling in heading.find_next_siblings():
            if sibling.name == "h3":
                break
            classes = sibling.get("class") or []
            if "homelabel" in classes and homepage is None:
                anchor = sibling.find("a", href=True)
                homepage = normalized_url(anchor["href"].strip()) if anchor else None
            elif "handlelabel" in classes and handle is None:
                handle = sibling.get_text(" ", strip=True) or None
        found.append(Workplace(label=lines[-1], lines=lines, share=share, homepage=homepage, handle=handle))
    return found


def same_institution(a: str | None, b: str | None) -> bool:
    """Equal labels, ignoring case, accents, punctuation and a ", City, Country" tail.

    The RePEc import appended ``Workplace-Location`` to some values
    ("University of East Anglia, Norwich"); that is the same institution.
    """
    if not a or not b:
        return False
    parts_a = [p for p in (norm_name(x) for x in a.split(",")) if p]
    parts_b = [p for p in (norm_name(x) for x in b.split(",")) if p]
    if not parts_a or not parts_b:
        return False
    # One label is the other plus trailing comma-separated parts (a location).
    shorter, longer = sorted((parts_a, parts_b), key=len)
    return longer[:len(shorter)] == shorter


def workplace_names(w: Workplace) -> list[str]:
    """The names a workplace goes by: each heading line with the lines above it.

    For "Department of Economics / Faculty of Social Sciences / Example
    University" these are the full path, "Faculty of Social Sciences, Example
    University" and "Example University". With ``same_institution`` a stored
    "Department of Economics" matches the first, but "Department of
    Economics, Other University" matches none.
    """
    return [", ".join(w.lines[i:]) for i in range(len(w.lines))] or [w.label]


def listed_on(value: str | None, workplaces) -> bool:
    """True when ``value`` names one of ``workplaces`` (a unit of it or the whole)."""
    return any(same_institution(value, name) for w in workplaces for name in workplace_names(w))


def choose_primary(workplaces: list[Workplace], homepages: list[str] = ()) -> Choice:
    """Main affiliation among ``workplaces`` (see the module docstring)."""
    if not workplaces:
        return Choice(None, "none")
    if len(workplaces) == 1:
        return Choice(workplaces[0].label, "only")
    # Workplaces are weighed equally unless every one has a share (ReDIF
    # records carry none; a page missing some shares is no ranking either).
    if all(w.share is not None for w in workplaces):
        top = max(w.share for w in workplaces)
        leaders = [w for w in workplaces if w.share == top]
    else:
        leaders = list(workplaces)
    labels = []
    for w in leaders:
        if not any(same_institution(w.label, seen) for seen in labels):
            labels.append(w.label)
    if len(labels) == 1:
        return Choice(labels[0], "top_share" if len(leaders) < len(workplaces) else "same_institution")
    own_sites = {s for s in (_site(u) for u in homepages) if s}
    if own_sites:
        matching = []
        for w in leaders:
            if _site(w.homepage) in own_sites and not any(same_institution(w.label, m) for m in matching):
                matching.append(w.label)
        if len(matching) == 1:
            return Choice(matching[0], "homepage_domain")
    return Choice(None, "tie")
