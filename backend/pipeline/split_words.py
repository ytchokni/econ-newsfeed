"""Put words back together that a page's markup cut in two.

Site builders (Google Sites, Word exports) style parts of a word separately:
"<span>Large E</span><span>lections</span>" shows as "Large Elections", but
the page text the model reads puts a space between any two elements, so the
title came back, and was stored, as "Large E lections". The text itself must
keep its form (it is what content_hash covers, and changing it would queue
every page for extraction again), so the words are rejoined when an
extraction is saved, from the stored HTML.
"""
from __future__ import annotations

import html as html_module
import re

_DROP = re.compile(r"<(script|style|noscript|template)\b.*?</\1\s*>|<!--.*?-->", re.IGNORECASE | re.DOTALL)
# Tags that style text without separating it.
_INLINE_TAG = re.compile(r"</?(?:span|b|i|em|strong|a|font|u|mark|small|big|ins|s|wbr)\b[^>]*>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]*>")
# Common short words: next to a longer word they are more likely a missing
# space on the page than half a word ("<b>the</b><b>economy</b>").
_SMALL_WORDS = frozenset("a an the of on in and or for to at by is it as do no not with from but we be if".split())


def rendered_text(raw_html: str | None) -> str:
    """Page text with a space only where the browser shows a break."""
    if not raw_html:
        return ""
    text = _INLINE_TAG.sub("", _DROP.sub(" ", raw_html))
    return " ".join(html_module.unescape(_TAG.sub(" ", text)).split())


def _joins_look_right(before: list[str], after: list[str], rendered: str) -> bool:
    """after is before with some neighbouring words written together. Each
    such word must be half a word for sure (a piece of at most three letters
    that is no word of its own) or appear on the page elsewhere."""
    i = 0
    for word in after:
        pieces = [before[i]]
        while "".join(pieces) != word:
            i += 1
            if i >= len(before):
                return False
            pieces.append(before[i])
        i += 1
        if len(pieces) == 1:
            continue
        if any(not a[-1].isalpha() or not b[0].isalpha() or b[0].isupper()
               for a, b in zip(pieces, pieces[1:])):
            return False
        letters = [re.sub(r"\W", "", p).casefold() for p in pieces]
        stray = [p for p in letters if len(p) <= 3 and p not in _SMALL_WORDS]
        core = re.escape(word.strip(".,;:!?()[]\"'“”‘’"))
        elsewhere = len(re.findall(rf"(?<!\w){core}(?!\w)", rendered, re.IGNORECASE)) > 1
        if not stray and not elsewhere:
            return False
    return i == len(before)


def rejoin_split_words(text: str | None, rendered: str) -> str | None:
    """text with its split words written as the page shows them; unchanged
    when the page shows it as is, not at all, or in several spellings."""
    words = (text or "").split()
    if len(words) < 2 or not rendered:
        return text
    plain = " ".join(words)
    if plain in rendered:
        return text
    # The same characters, with a space or none between any two words.
    pattern = r"\s?".join(re.escape(w) for w in words)
    shown = {" ".join(m.split()) for m in re.findall(pattern, rendered)}
    if len(shown) != 1:
        return text
    fixed = shown.pop()
    if fixed == plain or not _joins_look_right(words, fixed.split(), rendered):
        return text
    return fixed


def rejoin_publications(pubs: list[dict], raw_html: str | None) -> list[dict]:
    """pubs with split words in titles and author names rejoined.

    A changed title keeps the form it was read in under '_stored_titles', so
    the saver renames a row stored under that form instead of adding a twin.
    """
    if not pubs or not raw_html:
        return pubs
    rendered = rendered_text(raw_html)
    out = []
    for pub in pubs:
        title = pub.get("title")
        fixed = rejoin_split_words(title, rendered)
        authors = [[rejoin_split_words(part, rendered) if part else part for part in author] if author else author
                   for author in pub.get("authors") or []]
        if fixed != title or authors != (pub.get("authors") or []):
            pub = dict(pub, title=fixed, authors=authors)
            if fixed != title:
                pub["_stored_titles"] = [*pub.get("_stored_titles", ()), title]
        out.append(pub)
    return out
