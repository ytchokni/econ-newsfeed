"""A small, tolerant BibTeX reader for importing papers to track.

Reads what Zotero, Better BibTeX, JabRef, Google Scholar and journal sites
export: ``@type{key, field = {value} | "value" | 123, ...}``, nested braces,
``@string`` abbreviations and ``#`` concatenation. ``@comment`` and
``@preamble`` are skipped. LaTeX in titles and names is turned into plain
Unicode (``{\\"o}`` -> ö, ``\\&`` -> &, ``--`` -> en dash). Only the fields the
import needs are kept: title, authors' surnames, year, DOI.

Nothing here touches the database or keeps the file.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# Most entries read from one file; the rest are ignored.
MAX_ENTRIES = 2000
# Limits on @string expansion: abbreviations that use each other with ``#``
# double in size per line (a 600-byte file could expand to gigabytes). A value
# stops growing at MAX_VALUE_CHARS, and once MAX_EXPANSION_CHARS of macro text
# has been pasted in for one file, further macros expand to nothing.
MAX_VALUE_CHARS = 10_000
MAX_EXPANSION_CHARS = 2_000_000
# Fields kept from an entry (the others are read past and dropped).
_KEEP_FIELDS = {"title", "author", "year", "date", "doi", "url"}

_SKIP_TYPES = {"comment", "preamble"}
_ACCENTS = {
    '"': "\u0308", "'": "\u0301", "`": "\u0300", "^": "\u0302", "~": "\u0303",
    "=": "\u0304", ".": "\u0307", "u": "\u0306", "v": "\u030c", "H": "\u030b",
    "c": "\u0327", "k": "\u0328", "r": "\u030a",
}
_LETTERS = {
    "ss": "ß", "o": "ø", "O": "Ø", "aa": "å", "AA": "Å", "ae": "æ", "AE": "Æ",
    "oe": "œ", "OE": "Œ", "l": "ł", "L": "Ł", "i": "ı", "j": "ȷ", "dh": "ð",
    "DH": "Ð", "th": "þ", "TH": "Þ",
}
_SYMBOLS = {"&": "&", "%": "%", "$": "$", "#": "#", "_": "_", "{": "{", "}": "}", " ": " "}
_DOI_RE = re.compile(r"10\.\d{4,9}/\S+", re.IGNORECASE)


@dataclass
class BibEntry:
    key: str
    entry_type: str
    title: str
    authors: list[str] = field(default_factory=list)  # surnames
    year: str | None = None
    doi: str | None = None


def latex_to_text(value: str) -> str:
    """Plain Unicode text from a BibTeX field value."""
    s = value

    def accent(match: re.Match) -> str:
        mark, letter = match.group(1), match.group(2)
        if letter in ("i", "\\i"):
            letter = "i"
        return unicodedata.normalize("NFC", letter + _ACCENTS[mark])

    # \"{o}, {\"o}, \"o, \c{c}, \v s
    s = re.sub(r"\\([\"'`^~=.])\s*\{?\s*(\\i|[A-Za-z])\s*\}?", accent, s)
    s = re.sub(r"\\([uvHckr])(?:\s+|\{)\s*(\\i|[A-Za-z])\s*\}?", accent, s)
    s = re.sub(r"\\(ss|aa|AA|ae|AE|oe|OE|dh|DH|th|TH|[oOlLij])(?![A-Za-z])\s*(?:\{\})?",
               lambda m: _LETTERS[m.group(1)], s)
    s = re.sub(r"\\([&%$#_{} ])", lambda m: _SYMBOLS[m.group(1)], s)
    s = s.replace("---", "\u2014").replace("--", "\u2013")
    s = s.replace("``", "\u201c").replace("''", "\u201d")
    # \textit{x}, \emph{x} and other commands: keep the argument, drop the command.
    s = re.sub(r"\\[A-Za-z]+\*?\s*", "", s)
    s = s.replace("{", "").replace("}", "").replace("~", " ")
    return re.sub(r"\s+", " ", s).strip()


def _surnames(authors: str) -> list[str]:
    """Surnames from a BibTeX author list ("Last, First and First Last")."""
    names = []
    for raw in re.split(r"\s+and\s+", authors):
        raw = raw.strip()
        if not raw or raw.lower() == "others":
            continue
        if raw.startswith("{") and raw.endswith("}") and raw.count("{") == 1:
            names.append(latex_to_text(raw))  # an institution: {World Bank}
            continue
        name = latex_to_text(raw)
        if "," in name:
            surname = name.split(",", 1)[0].strip()
        else:
            parts = name.split()
            surname = parts[-1] if parts else ""
        if surname:
            names.append(surname)
    return names


class _Reader:
    def __init__(self, text: str):
        self.text = text
        self.pos = 0
        self.strings: dict[str, str] = {}
        self.expansion_left = MAX_EXPANSION_CHARS

    def _skip_space(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos].isspace():
            self.pos += 1

    def _braced(self) -> str:
        """Text inside {...} starting at the opening brace, nesting respected."""
        depth, start = 0, self.pos
        while self.pos < len(self.text):
            ch = self.text[self.pos]
            if ch == "\\":
                self.pos += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    self.pos += 1
                    return self.text[start + 1:self.pos - 1]
            self.pos += 1
        return self.text[start + 1:]

    def _quoted(self) -> str:
        start = self.pos + 1
        self.pos = start
        depth = 0
        while self.pos < len(self.text):
            ch = self.text[self.pos]
            if ch == "\\":
                self.pos += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            elif ch == '"' and depth == 0:
                self.pos += 1
                return self.text[start:self.pos - 1]
            self.pos += 1
        return self.text[start:]

    def _value(self) -> str:
        parts: list[str] = []
        size = 0
        while True:
            self._skip_space()
            if self.pos >= len(self.text):
                break
            ch = self.text[self.pos]
            if ch == "{":
                part = self._braced()
            elif ch == '"':
                part = self._quoted()
            else:
                m = re.compile(r"[^\s,#}]+").match(self.text, self.pos)
                if not m:
                    break
                word = m.group(0)
                self.pos = m.end()
                part = self.strings.get(word.lower())
                if part is None:
                    part = word
                else:
                    part = part[:max(0, min(self.expansion_left, MAX_VALUE_CHARS - size))]
                    self.expansion_left -= len(part)
            part = part[:max(0, MAX_VALUE_CHARS - size)]
            parts.append(part)
            size += len(part)
            self._skip_space()
            if self.pos < len(self.text) and self.text[self.pos] == "#":
                self.pos += 1
                continue
            break
        return "".join(parts)

    def _fields(self, closer: str, keep: set[str] | None = None) -> dict[str, str]:
        """Fields up to the entry's closer; only the names in ``keep``, if given."""
        fields: dict[str, str] = {}
        while self.pos < len(self.text):
            self._skip_space()
            if self.pos >= len(self.text):
                break
            if self.text[self.pos] == closer:
                self.pos += 1
                break
            if self.text[self.pos] == ",":
                self.pos += 1
                continue
            m = re.compile(r"([A-Za-z][\w\-:.+]*)\s*=").match(self.text, self.pos)
            if not m:
                # Not a field: skip to the next comma or the end of the entry.
                nxt = re.compile(r"[,%s]" % re.escape(closer)).search(self.text, self.pos)
                self.pos = nxt.start() if nxt else len(self.text)
                continue
            self.pos = m.end()
            name = m.group(1).lower()
            value = self._value()
            if keep is None or name in keep:
                fields[name] = value
        return fields

    def entries(self) -> list[BibEntry]:
        out: list[BibEntry] = []
        head = re.compile(r"@\s*([A-Za-z]+)\s*([{(])")
        while len(out) < MAX_ENTRIES:
            m = head.search(self.text, self.pos)
            if not m:
                break
            kind = m.group(1).lower()
            closer = "}" if m.group(2) == "{" else ")"
            self.pos = m.end()
            if kind in _SKIP_TYPES:
                self.pos = m.start(2)
                if m.group(2) == "{":
                    self._braced()
                continue
            if kind == "string":
                for name, value in self._fields(closer).items():
                    self.strings[name] = value
                continue
            key_match = re.compile(r"\s*([^,\s{}()]*)\s*,").match(self.text, self.pos)
            key = ""
            if key_match:
                key = key_match.group(1)
                self.pos = key_match.end()
            fields = self._fields(closer, _KEEP_FIELDS)
            title = latex_to_text(fields.get("title", ""))
            if not title:
                continue
            doi = None
            for source in (fields.get("doi", ""), fields.get("url", "")):
                found = _DOI_RE.search(latex_to_text(source).replace(" ", ""))
                if found:
                    doi = found.group(0).rstrip(".;,").lower()
                    break
            year = re.search(r"\d{4}", fields.get("year", "") or fields.get("date", ""))
            out.append(BibEntry(
                key=key, entry_type=kind, title=title,
                authors=_surnames(fields.get("author", "")),
                year=year.group(0) if year else None, doi=doi,
            ))
        return out


def parse_bibtex(text: str) -> list[BibEntry]:
    """Entries with a title, in file order (at most MAX_ENTRIES)."""
    return _Reader(text or "").entries()
