"""Where a full name splits into given names and surname, from how the person writes it.

A name such as "Juan-Andres Castro Cienfuegos", "Simon Donker van Heel" or
"Hwee Bin Koh" can be split at more than one place, and no rule read off the
string alone settles which: Spanish and Catalan names carry two surnames,
Dutch and German ones can be compounds ("Donker van Heel", "Schulze
Tilling"), and "Bin" is a Malay particle in "Muhammad Sukri Bin Ramli" but a
given-name syllable in "Hwee Bin Koh". A name parser only moves the guess to
a choice of locale (python-nameparser's Spanish locale reads "Mary Jane Smith"
as given "Mary", surname "Jane Smith").

So the split comes from records that already separate the parts, in this order
of weight:

- given/family pairs (``given_family``): Crossref ``author.given``/``family``,
  ORCID, schema.org ``Person`` ``givenName``/``familyName`` on the person's
  page. Each counts twice.
- written forms of the name (``name_forms``): page titles, bibliography
  entries, and (as ``generated_forms``, which cannot settle a split alone)
  OpenAlex ``display_name`` and ``display_name_alternatives``. An
  inverted form ("Donker van Heel, Simon") names the surname; a short form
  says which words are given names ("Hans C. Wika", "Anna Pede": the shortened
  or dropped words come before the surname) or that the last words are a second
  surname ("Juan-Andrés Castro" for "Juan-Andres Castro Cienfuegos"). One vote
  each.
- handles (``handles``): an e-mail local part or URL handle that spells a
  compound surname after the given initials ("j.castrocienfuegos"). One vote,
  and only for a surname of two or more words: a handle that keeps only the
  last word says nothing about the words it dropped.

The split with the most votes wins if it has at least twice the votes of the
next. With no evidence the name keeps ``split_full_name``'s split; when that
name could be split elsewhere too, the result is ``held`` for review instead
of being guessed. Two-word names, and names whose given part ends in an
initial or a bracketed nickname, have one possible split and are never held.
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from html import unescape

from backend.database.researchers import is_name_particle, split_full_name

# A capitalised "Bin" is also a Chinese given-name syllable ("Hwee Bin Koh"),
# so a name may end its given part with it.
_GIVEN_SYLLABLE_PARTICLES = frozenset({"Bin"})
_CONNECTORS = frozenset({"y", "i", "e"})
# Generational suffixes stay with the surname: "Knotek II", never "II" alone.
_SUFFIXES = frozenset({"jr", "jr.", "sr", "sr.", "ii", "iii", "iv"})
_INITIAL_RE = re.compile(r"^[^\W\d_](?:[.\-]?[^\W\d_]?\.)?$|^[^\W\d_]\.$", re.UNICODE)

GIVEN_FAMILY_WEIGHT = 2
FORM_WEIGHT = 1
HANDLE_WEIGHT = 1


@dataclass(frozen=True)
class NameSplit:
    first: str
    last: str
    held: bool
    reason: str
    votes: dict = field(default_factory=dict)  # "first | last" -> weight
    # Votes from given/family records only (Crossref, schema.org): OpenAlex's
    # alternatives include machine inversions ("Katharina Spiess, C.").
    record_votes: dict = field(default_factory=dict)
    candidates: tuple = ()  # every possible (first, last)


def _words(text: str) -> list[str]:
    """Lower-case, accent-free words; apostrophes dropped, other punctuation splits."""
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[’'`´]", "", s)
    return re.sub(r"[^a-z0-9]+", " ", s).split()


def _key(text: str) -> str:
    return " ".join(_words(text))


def _is_initial(token: str) -> bool:
    return bool(_INITIAL_RE.match(token)) and not is_name_particle(token)  # "St." is no initial


def _is_bracketed(token: str) -> bool:
    return token.startswith("(") or token.endswith(")")


def candidate_boundaries(tokens: list[str]) -> list[int]:
    """Every k where tokens[:k] / tokens[k:] is a possible given/surname split.

    The given part keeps every initial and bracketed nickname, never ends in a
    particle (except a capitalised "Bin"), and the surname never starts with a
    connector ("y", "i", "e"): "Foucault i Llopart" is one surname. A
    generational suffix is never the whole surname ("Knotek II").
    """
    n = len(tokens)
    if n < 2:
        return []
    lo = 1
    for j, tok in enumerate(tokens[:-1]):
        if _is_initial(tok) or _is_bracketed(tok):
            lo = j + 1
    out = []
    for k in range(lo, n):
        before, start = tokens[k - 1], tokens[k]
        if is_name_particle(before) and before not in _GIVEN_SYLLABLE_PARTICLES:
            continue
        if start in _CONNECTORS:
            continue
        if all(t.casefold() in _SUFFIXES for t in tokens[k:]):
            continue
        out.append(k)
    return out


def _boundary_for_pair(tokens: list[str], given: str, family: str) -> int | None:
    """k where tokens split into exactly this given/family pair (spelling-insensitive)."""
    g, f = _key(given), _key(family)
    if not g or not f:
        return None
    for k in range(1, len(tokens)):
        if _key(" ".join(tokens[:k])) == g and _key(" ".join(tokens[k:])) == f:
            return k
    return None


def _given_compatible(given_tokens: list[str], written: str) -> bool:
    """Do the written given names fit (initials allowed, later names may be left out)?"""
    words = _words(written)
    mine = [w for t in given_tokens for w in _words(t)]
    if not words or not mine:
        return False
    if len(words) > len(mine):
        return False
    return all(w == m or (len(w) == 1 and m.startswith(w)) for w, m in zip(words, mine))


def _boundary_for_inverted(tokens: list[str], form: str) -> int | None:
    """"Donker van Heel, S." -> the k whose surname is "Donker van Heel"."""
    family, _, given = form.partition(",")
    fam = _words(family)
    if not fam or not given.strip():
        return None
    for k in range(1, len(tokens)):
        if [w for t in tokens[k:] for w in _words(t)] == fam:
            return k if _given_compatible(tokens[:k], given) else None
    return None


def _marks(tokens: list[str], words: list[str]) -> list[str] | None:
    """How a written form shows each name word: full, initial or dropped."""
    token_words = [_words(t) for t in tokens]
    first = token_words[0]
    if not first:
        return None
    for s in range(len(words)):
        if words[s:s + len(first)] != first:
            continue
        p, marks = s, []
        for tw in token_words:
            if tw and words[p:p + len(tw)] == tw:
                marks.append("full")
                p += len(tw)
            elif tw and p < len(words) and words[p] == tw[0][0]:
                marks.append("initial")
                p += 1
            else:
                marks.append("dropped")
        if marks.count("full") >= 2:
            return marks
    return None


def _boundary_for_short_form(tokens: list[str], form: str) -> int | None:
    """"Hans C. Wika" -> 2; "Juan-Andrés Castro" (of "... Castro Cienfuegos") -> 1."""
    marks = _marks(tokens, _words(form))
    if not marks or all(m == "full" for m in marks):
        return None
    n = len(marks)
    kept = marks.index("dropped") if "dropped" in marks else n
    if kept >= 2 and all(m == "dropped" for m in marks[kept:]):
        # Only the last words left out: they are a second surname.
        return kept - 1
    if marks[-1] == "full":
        q = max(i for i, m in enumerate(marks) if m != "full")
        if q >= 1:
            return q + 1
    return None


def _boundaries_for_handle(tokens: list[str], handle: str) -> set[int]:
    """Boundaries whose surname a handle spells after the given name or its initials."""
    h = "".join(_words(handle.split("@")[0]))
    found = set()
    for k in range(1, len(tokens)):
        surname = "".join(w for t in tokens[k:] for w in _words(t))
        if not h.endswith(surname) or not surname:
            continue
        prefix = h[: len(h) - len(surname)]
        given = [w for t in tokens[:k] for w in _words(t)]
        allowed = {"", given[0], "".join(given)}
        allowed |= {"".join(w[0] for w in given[:m]) for m in range(1, len(given) + 1)}
        if prefix in allowed:
            found.add(k)
    return found


def resolve_split(full_name: str, *, given_family=(), name_forms=(), handles=(),
                  generated_forms=()) -> NameSplit | None:
    """Split full_name using the evidence; None if it has no given name and surname.

    generated_forms are name variants a service made up rather than found
    (OpenAlex display_name_alternatives drop and invert words: "Andrew Hallett"
    and "Hughes Hallett, Andrew" for the same person). They count like
    name_forms but cannot settle a split on their own.
    """
    tokens = (full_name or "").split()
    default = split_full_name(full_name)
    if default is None:
        return None
    boundaries = candidate_boundaries(tokens)
    default_k = len(default[0].split())
    if default_k not in boundaries:
        boundaries = sorted(set(boundaries) | {default_k})
    candidates = tuple((" ".join(tokens[:k]), " ".join(tokens[k:])) for k in boundaries)
    if len(boundaries) == 1:
        return NameSplit(*default, held=False, reason="only one split", candidates=candidates)

    votes: Counter = Counter()
    records: Counter = Counter()
    generated: Counter = Counter()
    for given, family in given_family:
        k = _boundary_for_pair(tokens, given or "", family or "")
        if k in boundaries:
            votes[k] += GIVEN_FAMILY_WEIGHT
            records[k] += 1
    for forms, made_up in ((name_forms, False), (generated_forms, True)):
        for form in forms:
            form = (form or "").strip()
            k = _boundary_for_inverted(tokens, form) if "," in form else _boundary_for_short_form(tokens, form)
            if k in boundaries:
                votes[k] += FORM_WEIGHT
                if made_up:
                    generated[k] += FORM_WEIGHT
    for handle in handles:
        ks = _boundaries_for_handle(tokens, handle or "") & set(boundaries)
        if len(ks) == 1:
            k = ks.pop()
            if len(tokens) - k >= 2:
                votes[k] += HANDLE_WEIGHT

    def label(k):
        return f"{' '.join(tokens[:k])} | {' '.join(tokens[k:])}"
    shown = {label(k): v for k, v in votes.most_common()}
    from_records = {label(k): v for k, v in records.most_common()}
    if not votes:
        return NameSplit(*default, held=True, reason="no evidence for the split",
                         votes=shown, candidates=candidates)
    (best, top), *rest = votes.most_common()
    runner = rest[0][1] if rest else 0
    if top < 2 * runner:
        return NameSplit(*default, held=True, reason="evidence disagrees", votes=shown,
                         candidates=candidates, record_votes=from_records)
    if generated[best] == top:
        return NameSplit(*default, held=True, reason="only generated name variants", votes=shown,
                         candidates=candidates, record_votes=from_records)
    return NameSplit(" ".join(tokens[:best]), " ".join(tokens[best:]), held=False,
                     reason="evidence", votes=shown, candidates=candidates, record_votes=from_records)


# --- evidence from records -------------------------------------------------

def given_family_from_crossref(items, full_name: str) -> list[tuple[str, str]]:
    """Crossref works' (given, family) pairs that spell full_name."""
    want = _key(full_name)
    out = []
    for item in items or ():
        for author in item.get("author") or ():
            given, family = author.get("given") or "", author.get("family") or ""
            if given and family and _key(f"{given} {family}") == want:
                out.append((given, family))
    return out


def name_forms_from_openalex(author: dict) -> list[str]:
    """An OpenAlex author's display name and its alternatives."""
    if not author:
        return []
    forms = [author.get("display_name") or ""]
    forms += list(author.get("display_name_alternatives") or ())
    return [f for f in dict.fromkeys(forms) if f]


def openalex_author_spells(author: dict, full_name: str) -> bool:
    """Does this OpenAlex author show full_name as one of its names?"""
    want = _key(full_name)
    return any(_key(f) == want for f in name_forms_from_openalex(author))


_JSON_LD_RE = re.compile(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)
_ITEMPROP_RE = re.compile(
    r"itemprop=[\"'](givenName|familyName)[\"'][^>]*?(?:content=[\"']([^\"']*)[\"'][^>]*)?>([^<]*)",
    re.I)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)


def _walk_people(node):
    if isinstance(node, list):
        for x in node:
            yield from _walk_people(x)
    elif isinstance(node, dict):
        kind = node.get("@type")
        kinds = kind if isinstance(kind, list) else [kind]
        if "Person" in kinds:
            yield node
        for v in node.values():
            if isinstance(v, (dict, list)):
                yield from _walk_people(v)


def given_family_from_html(html: str, full_name: str) -> list[tuple[str, str]]:
    """schema.org Person givenName/familyName on a page (JSON-LD or microdata) that spell full_name."""
    want = _key(full_name)
    pairs = []
    for block in _JSON_LD_RE.findall(html or ""):
        try:
            data = json.loads(unescape(block).strip())
        except ValueError:
            continue
        for person in _walk_people(data):
            given, family = person.get("givenName"), person.get("familyName")
            if isinstance(given, str) and isinstance(family, str):
                pairs.append((given, family))
    props: dict[str, str] = {}
    for prop, content, text in _ITEMPROP_RE.findall(html or ""):
        props.setdefault(prop, unescape(content or text).strip())
    if props.get("givenName") and props.get("familyName"):
        pairs.append((props["givenName"], props["familyName"]))
    return [(g, f) for g, f in pairs if _key(f"{g} {f}") == want]


def title_from_html(html: str) -> str:
    m = _TITLE_RE.search(html or "")
    return " ".join(unescape(m.group(1)).split()) if m else ""


def inverted_forms_in_text(full_name: str, text: str) -> list[str]:
    """Bibliography forms of the name on a page: "Trujano-Ochoa, D." for Dario Trujano Ochoa.

    A form whose surname is the tail of a longer one written on the page
    ("Ochoa, D." inside "Trujano-Ochoa, D.") is not counted.
    """
    tokens = (full_name or "").split()
    if len(tokens) < 2 or not text:
        return []
    initial = re.escape(_words(tokens[0])[0][0]) if _words(tokens[0]) else ""
    out = []
    for k in range(1, len(tokens)):
        parts = [re.escape(t) for t in tokens[k:]]
        pat = re.compile(r"(?<![\w-])" + r"[\s-]+".join(parts) + r",\s*" + initial, re.I)
        for m in pat.finditer(text):
            before = text[max(0, m.start() - 40):m.start()]
            prev = _words(before)[-1:] if before and before[-1:] in " -" else []
            if prev and prev[0] == (_words(tokens[k - 1]) or [""])[-1]:
                continue
            out.append(text[m.start():m.end() + 30].split(")")[0])
            break
    return out


def handles_in_text(text: str) -> list[str]:
    """E-mail local parts written on a page."""
    return re.findall(r"([A-Za-z0-9._%+-]+)@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text or "")
