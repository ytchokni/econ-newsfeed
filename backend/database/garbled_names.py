"""Researcher names with a corrupted character, and their clean twins.

Some records carry a broken copy of a name another record spells correctly:

* a symbol where a letter was: "Mich&le" (Michèle), "Jos�" (José),
  'M"ller' (Müller), "Y±ld±z" (Yıldız), "‰tienne" (Étienne);
* UTF-8 read as Windows-1252/Latin-1 ("Ã…smund" for Åsmund) or an HTML
  entity left in the text ("J&aacutecome" for Jácome);
* a letter lost after an accented one: "Bourlè" for Bourlès.

``garbled_match`` decides whether a garbled record names the same person as a
clean one. It is a name test only: the repair step that uses it also requires
a shared paper, URL/site or OpenAlex author ID before it merges anything.
"""
from __future__ import annotations

import html
import re
import unicodedata

from backend.database.identity import _core, _norm_text, same_person, split_name

WILDCARD = "?"

# Characters that separate or decorate name parts and are never a lost letter.
_SEPARATORS = frozenset(" \t-.,'’‘`´′()‐‑‒–—")
# Junk around or between name parts ("// K. Desmet", "{\\"u}"): never a lost letter.
_DROPPED = frozenset("/\\|[]{}*")
# Spacing accents left behind by LaTeX/BibTeX (Casta~neda, Mart´ínez, Leno`el):
# they stand for no letter, so the clean name has none in their place.
_ACCENT_MARKS = frozenset("~^¨¸˘ˇ˚˙˛˝")


def _byte(ch: str) -> int | None:
    """The single byte a Windows-1252 (or Latin-1) decoder turned into ch."""
    if ord(ch) < 256:
        return ord(ch)
    try:
        encoded = ch.encode("cp1252")
    except UnicodeEncodeError:
        return None
    return encoded[0] if len(encoded) == 1 else None


def _has_ascii_letter(text: str) -> bool:
    return any(c.isascii() and c.isalpha() for c in text)


def fix_utf8_mojibake(text: str) -> str:
    """Re-decode UTF-8 sequences that were read one byte per character.

    "Ã…smund" -> "Åsmund", "forÃªt" -> "forêt". A sequence is replaced only
    when it decodes to a letter, so ordinary accented names are left alone.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        lead = _byte(text[i])
        width = 2 if lead is not None and 0xC2 <= lead <= 0xDF else 3 if lead is not None and 0xE0 <= lead <= 0xEF else 0
        if width and i + width <= len(text):
            tail = [_byte(c) for c in text[i + 1:i + width]]
            if all(b is not None and 0x80 <= b <= 0xBF for b in tail):
                try:
                    decoded = bytes([lead, *tail]).decode("utf-8")
                except UnicodeDecodeError:
                    decoded = ""
                # A CJK or Hangul letter inside a Latin word is a coincidence,
                # not the letter that was lost: "Yalç¼¶n" is not "Yal缶n".
                if (decoded and unicodedata.category(decoded).startswith("L")
                        and not (ord(decoded) >= 0x2E80 and _has_ascii_letter(text))):
                    out.append(decoded)
                    i += width
                    continue
        out.append(text[i])
        i += 1
    return "".join(out)


def repair_text(text: str | None) -> str:
    """HTML entities (also the legacy ones without ';') and UTF-8 mojibake undone."""
    if not text:
        return text or ""
    return unicodedata.normalize("NFC", fix_utf8_mojibake(html.unescape(text)))


def mask(text: str | None) -> str:
    """repair_text, then every character that cannot be part of a name becomes '?'.

    Letters of any script, combining accents, spaces, hyphens, dots and
    apostrophes are kept; soft hyphens and zero-width characters are dropped;
    spacing accents (~ ´ `) are dropped; anything else ('&', '?', '�', '"',
    '±', '‰', '¹', digits...) is the trace of a lost letter.
    """
    out = []
    for ch in repair_text(text):
        cat = unicodedata.category(ch)
        if ch in _SEPARATORS or cat.startswith("Z") or cat == "Pd":
            out.append(ch)
        elif cat.startswith("L") or cat.startswith("M"):
            out.append(ch)
        elif cat == "Cf" or ch in _ACCENT_MARKS or ch in _DROPPED:
            continue
        else:
            out.append(WILDCARD)
    return " ".join("".join(out).split())


def is_garbled(first_name: str | None, last_name: str | None) -> bool:
    """True if the stored name shows a repairable or masked corruption."""
    # Extra spaces and decomposed accents ("Nata\u0301lia") are not a corruption.
    return any(part and mask(part) != unicodedata.normalize("NFC", " ".join(part.split()))
               for part in (first_name, last_name))


def _known(token: str) -> int:
    return sum(1 for c in token if c != WILDCARD)


# A lost letter is an accented one: a vowel, or a consonant that usually
# carries an accent (ç č ć, ğ, ñ ň ń, ş š ś, ž ż ź, ł ľ, ř, ď đ, ť).
_LOST_LETTERS = "aeiouycgnszlrdt"


def _pattern(token: str) -> re.Pattern:
    """A wildcard stands for one accented letter or for none (M&uller is M\\"uller)."""
    return re.compile("".join(f"[{_LOST_LETTERS}]?" if c == WILDCARD else re.escape(c) for c in token))


def token_matches(garbled: str, clean: str) -> bool:
    """A normalized token with wildcards matches a clean token.

    Needs at least three known letters, and no more wildcards than known
    letters: "Mich?le" matches "michele", "?" or "Li?" match nothing.
    """
    known = _known(garbled)
    if known < 3 or garbled.count(WILDCARD) > known:
        return False
    return bool(_pattern(garbled).fullmatch(clean))


def _raw_words(text: str) -> dict[str, str]:
    """{normalized token: casefolded raw word} for each word of a stored name."""
    words = {}
    for word in re.split(r"[\s\-‐‑–—]+", text or ""):
        normalized = _norm_text(word).split()
        if normalized:
            words[normalized[-1]] = unicodedata.normalize("NFC", "".join(c for c in word if c.isalpha())).casefold()
    return words


def _accent_tail_tokens(text: str) -> dict[str, str]:
    """_raw_words limited to words ending in a non-ASCII letter ("Bourlè")."""
    return {t: w for t, w in _raw_words(text).items() if w and not w[-1].isascii()}


def surname_key(first_name: str, last_name: str) -> str:
    """Index key: the normalized surname without particles, as one string."""
    return "".join(_core(split_name(first_name, last_name)[1]))


def garbled_surname_key(first_name: str, last_name: str) -> str:
    """surname_key of the masked name (may contain '?')."""
    return "".join(_core(split_name(mask(first_name), mask(last_name))[1]))


def _substitute(garbled: list[str], clean: list[str], tails: dict[str, str],
                clean_raw: dict[str, str]) -> tuple[list[str], set[str]] | None:
    """Replace garbled tokens by the clean tokens they stand for.

    Returns (tokens, kinds used) or None when a wildcard token has no
    counterpart. A token that is one lost letter ("?" given name) takes the clean
    token at the same position and is reported as kind "unknown_token".
    """
    out, kinds, used = [], set(), set()
    for pos, token in enumerate(garbled):
        if WILDCARD in token:
            if token == WILDCARD and pos == 0:  # "‰." for "É.": the given name is lost
                if not clean:
                    return None
                out.append(clean[pos])
                used.add(pos)
                kinds.add("unknown_token")
                continue
            hit = next((j for j, c in enumerate(clean) if j not in used and token_matches(token, c)), None)
            if hit is None:
                return None
            out.append(clean[hit])
            used.add(hit)
            kinds.add("wildcard")
            continue
        if token in tails and token not in clean:
            # A letter lost after an accented one: Bourlè / Bourlès. The clean
            # word must be the garbled one plus a letter, accents included
            # (not Giné / Giner, Martí / Martin, Montané / Montañés).
            hit = next((j for j, c in enumerate(clean)
                        if j not in used and len(token) >= 4 and c[:-1] == token
                        and clean_raw.get(c, "")[:-1] == tails[token]), None)
            if hit is not None:
                out.append(clean[hit])
                used.add(hit)
                kinds.add("dropped_letter")
                continue
        out.append(token)
    return out, kinds


def garbled_match(first_g: str, last_g: str, first_c: str, last_c: str) -> set[str] | None:
    """How the garbled name (first_g, last_g) names the clean one, or None.

    Returns the kinds of repair that made the names agree: "repaired"
    (mojibake or HTML entity), "wildcard", "dropped_letter", "unknown_token"
    (a given name that is only a lost letter, e.g. "‰." for "É."). Names that
    agree without any repair are not garbled twins and return None.
    """
    if is_garbled(first_c, last_c):
        return None
    mf, ml = mask(first_g), mask(last_g)
    kinds: set[str] = set()
    if is_garbled(first_g, last_g) and WILDCARD not in mf + ml:
        kinds.add("repaired")
    gg, gs = split_name(mf, ml)
    cg, cs = split_name(first_c, last_c)
    tails = _accent_tail_tokens(first_g) | _accent_tail_tokens(last_g)
    clean_raw = _raw_words(first_c) | _raw_words(last_c)
    given = _substitute(gg, cg, tails, clean_raw)
    surname = _substitute(gs, cs, tails, clean_raw)
    if given is None or surname is None:
        return None
    kinds |= given[1] | surname[1]
    if not kinds or "unknown_token" in surname[1]:
        return None
    if not same_person(" ".join(given[0]), " ".join(surname[0]), first_c, last_c):
        return None
    return kinds
