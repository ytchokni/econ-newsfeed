"""Repair the rows behind the 16 Dec 2026 spot-check findings, and their kind.

Dry run by default: prints what each step would change, with counts and
examples. The rules are the pipeline's since PR #377, so the same queries
find the reported rows and every other row with the same fault.

  paper_author_twins      one person listed twice on a paper ("C. Gibbs" and
                          "Chris Gibbs", "M Carrillo"/"Mario Carillo", "C. Yalç¼¶n"
                          /"Cihan Yalçın", "Claudia C. Williamson" on Claudia
                          Williamson Kramer's papers). The less specific record's
                          authorship row on that paper is deleted: an untracked
                          twin of a tracked researcher, an initials-only twin of a
                          full name, or a garbled twin of a clean name. Other
                          pairs are listed for review, as are records that run
                          two people together ("Amy Finkelstein Liran Einav")
                          and clean names whose surnames differ by a letter
                          (Gelbach/Gehlbach: a typo or another co-author). No researcher is merged or
                          deleted: the merge list is printed for the owner.
  wrong_openalex_ids      clears OpenAlex author IDs known to name someone else
                          (33620 "Claudia C. Williamson" holds Charles
                          Williamson's A5032932603)
  vancouver_bylines       papers with Vancouver initials ("Wei AC, Devitt KS"):
                          records named "Ac"/"Ks"/"D R" whose papers are all such
                          papers become "A. C."/"K. S."/"D. R.". Full-name
                          researchers on those papers are listed for review; the
                          confirmed namesakes (paper 549826: Michael Wiebe 86202,
                          Edward Kennedy 108482) are unlinked
  split_names             names spaced letter by letter ("M onica", "J a mes")
                          are rejoined (backend.database.researchers.join_split_capital)
  title_punctuation       titles stored with the page's quotes, a trailing comma
                          or " ." (strip_title_wrapping); the title hash ignores
                          punctuation, so it does not change
  stale_new_paper_events  new_paper events the emitter now suppresses: the paper's
                          year, or the year its SSRN/arXiv/NBER link or DOI dates
                          it to, is more than two years before the event
  media_items             items a page lists only under a Media/Press/Interviews heading
                          that produced a new_paper event are listed; only the
                          events passed with --media-event-ids (after review) are
                          deleted, with the paper when no other page lists it

    poetry run python scripts/repair_spot_check_20261216.py                    # dry run, all steps
    poetry run python scripts/repair_spot_check_20261216.py --report plan.json # every action
    poetry run python scripts/repair_spot_check_20261216.py --steps X --apply --backup X.jsonl
    poetry run python scripts/repair_spot_check_20261216.py --undo X.jsonl [--apply]

In production, mount /backups into a one-off container (see
repair_researcher_identity.py). --apply requires a new --backup file; each
change is its own transaction recorded there first, and --undo restores them
newest first, keeping values changed since. The backup/undo machinery is
repair_researcher_identity's.
"""
from __future__ import annotations

import argparse
import collections
import json
import logging
import re
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import repair_researcher_identity as rri  # noqa: E402

from backend.database import fetch_all, get_connection  # noqa: E402
from backend.database.garbled_names import garbled_match, is_garbled  # noqa: E402
from backend.database.identity import _core, split_name  # noqa: E402
from backend.database.researchers import is_initials_only, join_split_capital  # noqa: E402
from backend.pipeline.paper_saver import _initials, same_paper_author  # noqa: E402
from backend.pipeline.publication import strip_title_wrapping  # noqa: E402
from backend.pipeline.section_filter import drop_media_items  # noqa: E402
from backend.database.papers import normalize_title  # noqa: E402
from backend.publication_rules import earliest_identifier_year, new_paper_suppression_reason  # noqa: E402

log = logging.getLogger("repair_spot_check")
SAMPLES = 12
REPORT: dict[str, list] = collections.defaultdict(list)

# OpenAlex author IDs confirmed to belong to someone else (researcher -> ID).
WRONG_OPENALEX_IDS = {33620: "A5032932603"}
# Confirmed namesakes matched to Vancouver initials: (paper, researcher).
VANCOUVER_NAMESAKES = [(549826, 86202), (549826, 108482)]
# media_items deletes only these reviewed events (and their papers when no
# other page lists them); set by --media-event-ids.
MEDIA_EVENT_IDS: set[int] = set()


def _name(r: dict) -> str:
    return f"{r['first_name']} {r['last_name']}"


def _sample(key: str, items: list, fmt) -> None:
    for item in items[:SAMPLES]:
        log.info("    %s", fmt(item))
    if len(items) > SAMPLES:
        log.info("    ... %d more (--report)", len(items) - SAMPLES)
    REPORT[key].extend(items)


def _delete_authorship(cur, paper_id: int, researcher_id: int) -> None:
    cur.execute("SELECT * FROM authorship WHERE publication_id = %s AND researcher_id = %s",
                (paper_id, researcher_id))
    rows = [dict(r) for r in cur.fetchall()]
    if rows:
        rri._group().append(["insert", "authorship", rows])
        cur.execute("DELETE FROM authorship WHERE publication_id = %s AND researcher_id = %s",
                    (paper_id, researcher_id))


def _set(cur, table: str, col: str, row_id: int, old, new) -> None:
    cur.execute(f"SELECT `{col}` AS v FROM `{table}` WHERE id = %s", (row_id,))
    current = cur.fetchone()
    if current is None or current["v"] != old:
        raise RuntimeError(f"{table} {row_id}.{col} changed since the plan was made")
    rri._group().append(["set", table, col, [[row_id, old, new]]])
    cur.execute(f"UPDATE `{table}` SET `{col}` = %s WHERE id = %s", (new, row_id))


def _delete_tree(cur, table: str, ids: list[int]) -> None:
    ops = rri._group()
    rri._capture_tree(cur, table, "id", ids, ops)
    cur.execute(f"DELETE FROM `{table}` WHERE id IN ({','.join(['%s'] * len(ids))})", tuple(ids))


# ------------------------------------------------------------------ loaders

def _researchers() -> dict[int, dict]:
    rows = fetch_all("SELECT id, first_name, last_name, hidden FROM researchers")
    tracked = {r["researcher_id"] for r in fetch_all("SELECT DISTINCT researcher_id FROM researcher_urls")}
    out = {}
    for r in rows:
        r = dict(r, first_name=r["first_name"] or "", last_name=r["last_name"] or "")
        r["tracked"] = r["id"] in tracked
        out[r["id"]] = r
    return out


def _papers_authors() -> dict[int, list[int]]:
    """{paper_id: [researcher_id, ...]} for papers with two or more authors (streamed)."""
    by_paper: dict[int, list[int]] = collections.defaultdict(list)
    with get_connection() as conn:
        cur = conn.cursor(buffered=False)
        try:
            cur.execute("SELECT publication_id, researcher_id FROM authorship")
            while True:
                rows = cur.fetchmany(50000)
                if not rows:
                    break
                for pid, rid in rows:
                    by_paper[pid].append(rid)
        finally:
            cur.close()
    return {p: ids for p, ids in by_paper.items() if len(set(ids)) >= 2}


# ------------------------------------------------------------------ steps

def _keys(r: dict) -> set[str]:
    """Cheap pre-filter: 3-letter starts of the surname and of longer given words."""
    given, surname = split_name(r["first_name"], r["last_name"])
    words = _core(surname) + [g for g in given if len(g) >= 4]
    return {w[:3] for w in words if len(w) >= 3}


def _drop_side(a: dict, b: dict) -> tuple[dict, str] | None:
    """(record whose row goes, why), or None when a person has to look."""
    if a["tracked"] != b["tracked"]:
        return (b if a["tracked"] else a), "untracked twin of a tracked researcher"
    if a["tracked"]:
        return None
    ia, ib = is_initials_only(a["first_name"]), is_initials_only(b["first_name"])
    if ia != ib:
        return (a if ia else b), "initials-only twin of a full name"
    ga, gb = is_garbled(a["first_name"], a["last_name"]), is_garbled(b["first_name"], b["last_name"])
    if ga != gb:
        return (a if ga else b), "garbled twin of a clean name"
    return None


# Pairs the typo rule matches that are two people (checked by hand on the
# 16 Dec 2026 dry run): Anirban Chakraborti next to Anindya S. Chakrabarti,
# M. Nakazawa next to Mariko Nakagawa.
NOT_SAME_PERSON = {frozenset({150614, 66327}), frozenset({85189, 85191})}
# Spelling pairs confirmed as one person: the 16 Dec spot-check's M Carrillo /
# Mario Carillo.
SAME_PERSON = {frozenset({88525, 210457})}

_NOT_A_NAME_WORD = {"ii", "iii", "iv", "jr", "sr", "et", "al", "last_name", "last_name_missing", "author", "authors", "de", "da", "do", "dos", "das",
                    "del", "della", "der", "den", "di", "du", "la", "le", "van", "von", "y", "e", "and"}


_NAME_SPLIT = re.compile(r"[\s,;\-\u2010-\u2015]+")


# Letters NFKD does not decompose: Sørensen, Orłowski, Yılancı, Næss, Heß.
_LETTERS = str.maketrans({"ø": "o", "Ø": "o", "ł": "l", "Ł": "l", "ı": "i", "æ": "ae", "Æ": "ae",
                          "ß": "ss", "đ": "d", "Đ": "d", "œ": "oe", "Œ": "oe", "þ": "th"})


def _fold(word: str) -> str:
    word = unicodedata.normalize("NFKD", word.translate(_LETTERS)).encode("ascii", "ignore").decode().casefold()
    # Kaenzig and Känzig, Woessmann and Wößmann are one word.
    return word.strip(".,;:()").replace("ae", "a").replace("oe", "o").replace("ue", "u").replace("ss", "s")


_IGNORED_WORDS = frozenset(_fold(w) for w in _NOT_A_NAME_WORD)


def _spelling_variant(a: str, b: str) -> bool:
    """Folded words that differ by at most two edits (Carillo/Carrillo, Yalç¼¶n/Yalcin)."""
    if abs(len(a) - len(b)) > 2:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] <= 2


def _names_another_person(drop: dict, keep: dict) -> bool:
    """True when the record to drop is two people run together, so deleting its
    row would lose the second person:
      - the kept researcher's surname is among its given names and its own
        surname is someone else's ("Daron Acemoglu" + "Restrepo" next to Daron
        Acemoglu, the former-surname pairing), or
      - two or more name words follow the kept surname ("Amy" + "Finkelstein
        Liran Einav" next to Amy Finkelstein)."""
    def split(text: str) -> list[str]:
        return [w for w in (_fold(x) for x in _NAME_SPLIT.split(text or "")) if w]

    keep_words = set(split(f"{keep['first_name'] or ''} {keep['last_name'] or ''}"))
    surnames = [w for w in split(keep["last_name"]) if w not in _IGNORED_WORDS]
    if not surnames:
        return False
    given = set(split(drop["first_name"]))
    own = [w for w in split(drop["last_name"]) if len(w) >= 2 and w not in _IGNORED_WORDS]
    # Only the same spelling (after folding accents) or a garbled form of it is
    # the same surname here: "Lars Peter Hansen" + "Jensen" is two people.
    if (given & set(surnames) and any(w not in keep_words and w not in surnames for w in own)
            and not _garbled_twin(drop, keep)):
        return True
    words = split(f"{drop['first_name'] or ''} {drop['last_name'] or ''}")
    surname = surnames[-1]
    if surname not in words:
        return False
    after = words[words.index(surname) + 1:]
    extra = [w for w in after if len(w) >= 2 and w not in keep_words and w not in _IGNORED_WORDS]
    return len(extra) >= 2


def _garbled_twin(a: dict, b: dict) -> bool:
    """One name is a garbled form of the other, garbled letters as wildcards."""
    return bool(garbled_match(a["first_name"], a["last_name"], b["first_name"], b["last_name"])
                or garbled_match(b["first_name"], b["last_name"], a["first_name"], a["last_name"]))


def _surname_typo(drop: dict, keep: dict) -> bool:
    """True when two names differ by a real letter in the surname (Gelbach/
    Gehlbach, Jansen/Hansen, "Pedersen Holm"/"Petersen Holm"). The typo rule
    can't tell a misspelling from a different co-author, so these go to review.
    Not typos: accents and ae/oe/ue/ss, a surname contained word for word in
    the other (Garcia/Garcia-Lopez), the same letters split differently
    ("Gür tler"), the dropped surname being one of the kept given names
    (swapped order, a truncated record), placeholders, and a garbled form of the
    same surname."""
    def split(text: str) -> list[str]:
        return [w for w in (_fold(x) for x in _NAME_SPLIT.split(text or "")) if w and w not in _IGNORED_WORDS]

    ds, ks = split(drop["last_name"]), split(keep["last_name"])
    if not ds or not ks:
        return False
    rd, rk = [w for w in ds if w not in ks], [w for w in ks if w not in ds]
    if not rd or not rk:
        return False
    if "".join(rd) == "".join(rk):      # "Gür tler" / Gürtler, "Soto Vieira" / Sotovieira
        return False
    if set(ds) <= set(split(keep["first_name"])):
        return False
    if is_garbled(drop["first_name"], drop["last_name"]) or is_garbled(keep["first_name"], keep["last_name"]):
        return not _garbled_twin(drop, keep)
    return True


def paper_author_twins() -> dict:
    people = _researchers()
    papers = _papers_authors()
    keys = {}
    planned, review = [], []
    merges: collections.Counter = collections.Counter()
    for pid, ids in papers.items():
        authors = [people[i] for i in dict.fromkeys(ids) if i in people and not people[i]["hidden"]]
        for r in authors:
            if r["id"] not in keys:
                keys[r["id"]] = _keys(r)
        pairs = []
        for i, a in enumerate(authors):
            for b in authors[i + 1:]:
                if keys[a["id"]] & keys[b["id"]] and same_paper_author(
                        a["first_name"], a["last_name"], b["first_name"], b["last_name"]):
                    pairs.append((a, b))
        if not pairs:
            continue
        partners = collections.Counter(x["id"] for pair in pairs for x in pair)
        for a, b in pairs:
            decision = _drop_side(a, b)
            if decision is None:
                review.append({"paper": pid, "a": (a["id"], _name(a)), "b": (b["id"], _name(b))})
                continue
            drop, why = decision
            keep = b if drop is a else a
            if frozenset({a["id"], b["id"]}) in NOT_SAME_PERSON:
                review.append({"paper": pid, "a": (a["id"], _name(a)), "b": (b["id"], _name(b)),
                               "why": "two people (checked by hand)"})
                continue
            if _names_another_person(drop, keep):
                review.append({"paper": pid, "a": (a["id"], _name(a)), "b": (b["id"], _name(b)),
                               "why": "name holds a second person"})
                continue
            if _surname_typo(drop, keep) and frozenset({a["id"], b["id"]}) not in SAME_PERSON:
                review.append({"paper": pid, "a": (a["id"], _name(a)), "b": (b["id"], _name(b)),
                               "why": "surname spelled differently"})
                continue
            if partners[drop["id"]] > 1:
                review.append({"paper": pid, "a": (a["id"], _name(a)), "b": (b["id"], _name(b)),
                               "why": "matches several authors"})
                continue
            planned.append({"paper": pid, "drop": (drop["id"], _name(drop)), "keep": (keep["id"], _name(keep)),
                            "why": why})
            merges[(keep["id"], drop["id"])] += 1
    log.info("  %d duplicate author rows on %d papers; %d pairs for review",
             len(planned), len({p["paper"] for p in planned}), len(review))
    _sample("paper_author_twins", planned,
            lambda p: f"paper {p['paper']}: drop {p['drop'][1]} ({p['drop'][0]}), keep "
                      f"{p['keep'][1]} ({p['keep'][0]}) - {p['why']}")
    log.info("  review:")
    _sample("paper_author_twins_review", review,
            lambda p: f"paper {p['paper']}: {p['a'][1]} ({p['a'][0]}) / {p['b'][1]} ({p['b'][0]})"
                      + (f" - {p['why']}" if p.get("why") else ""))
    merge_list = [{"keep": k, "merge": d, "shared_papers": n,
                   "keep_name": _name(people[k]), "merge_name": _name(people[d])}
                  for (k, d), n in merges.most_common()]
    log.info("  researcher merges for the owner to decide (%d pairs, most shared papers first):", len(merge_list))
    _sample("researcher_merge_candidates", merge_list,
            lambda m: f"{m['merge_name']} ({m['merge']}) -> {m['keep_name']} ({m['keep']}): {m['shared_papers']} papers")
    done = 0
    for p in planned:
        if rri._write(f"paper {p['paper']}: drop {p['drop'][0]}",
                      lambda cur, p=p: _delete_authorship(cur, p["paper"], p["drop"][0])):
            done += 1
    return {"rows": len(planned), "papers": len({p["paper"] for p in planned}), "review_pairs": len(review),
            "merge_candidates": len(merge_list), "written": done if rri.APPLY else 0}


def wrong_openalex_ids() -> dict:
    rows = fetch_all(f"SELECT id, first_name, last_name, openalex_author_id FROM researchers "
                     f"WHERE id IN ({','.join(['%s'] * len(WRONG_OPENALEX_IDS))})", tuple(WRONG_OPENALEX_IDS))
    todo = [r for r in rows if r["openalex_author_id"] == WRONG_OPENALEX_IDS[r["id"]]]
    _sample("wrong_openalex_ids", todo, lambda r: f"{_name(r)} ({r['id']}): clear {r['openalex_author_id']}")
    for r in todo:
        rri._write(f"clear OpenAlex ID of {r['id']}",
                   lambda cur, r=r: _set(cur, "researchers", "openalex_author_id", r["id"],
                                         r["openalex_author_id"], None))
    return {"cleared": len(todo)}


_STORED_INITIALS_2 = "bcdfghjklmnpqrstvwxz"
_REAL_TWO_LETTER = {"al", "ed", "ty", "cy", "jd"}
# Two-letter given names in their own right (Li Wang, Ho Kim): never renamed.
_TWO_LETTER_NAMES = {"li", "ho", "ai", "mi", "na", "ka", "ha", "yu", "xi", "bo", "jo", "le", "ya", "yi", "ye",
                     "he", "lu", "hu", "su", "wu", "xu", "ru", "mo", "so", "do", "to", "ro", "no", "ko", "go",
                     "ji", "jy", "ky", "my", "py", "sy", "ny", "ry", "ly", "dy", "hy", "gy", "wy", "fu", "ku", "ni",
                     "si", "ti", "di", "bi", "ki", "pi", "ri", "vi", "zi", "qi"}


def _stored_vancouver(given: str) -> tuple[bool, bool]:
    """(looks like stored Vancouver initials, unambiguous) for a stored given name.

    "AC" was stored as "Ac" (name case normalized); "DR" sometimes as "D R".
    "Ks", "Nn" (no vowel) and "D R" cannot be first names; "Ac", "Of" can be
    initials only next to unambiguous ones.
    """
    g = given.strip()
    if len(g) == 1 and g.isupper():
        return True, False
    if len(g) == 2 and g[0].isupper() and g[1].islower() and g.casefold() not in _REAL_TWO_LETTER:
        return True, g[0].lower() not in "aeiouy" and g[1] in _STORED_INITIALS_2
    if len(g) in (3, 5) and all(c.isupper() for c in g.replace(" ", "")) and " " in g:
        return True, True
    return False, False


def vancouver_bylines() -> dict:
    people = _researchers()
    papers = _papers_authors()
    vancouver: set[int] = set()
    for pid, ids in papers.items():
        authors = [people[i] for i in dict.fromkeys(ids) if i in people]
        looks = [_stored_vancouver(a["first_name"]) for a in authors]
        hits = sum(1 for v, _ in looks if v)
        if hits >= 3 and any(u for _, u in looks) and 2 * hits >= len(authors):
            vancouver.add(pid)
    by_researcher: dict[int, set[int]] = collections.defaultdict(set)
    for pid in vancouver:
        for rid in papers[pid]:
            by_researcher[rid].add(pid)
    all_papers: dict[int, int] = {}
    if by_researcher:
        ids = list(by_researcher)
        for chunk in rri._chunks(ids):
            for r in fetch_all(f"SELECT researcher_id, COUNT(*) AS n FROM authorship WHERE researcher_id IN "
                               f"({','.join(['%s'] * len(chunk))}) GROUP BY researcher_id", tuple(chunk)):
                all_papers[r["researcher_id"]] = r["n"]
    renames, full_names = [], []
    for rid, pids in by_researcher.items():
        r = people.get(rid)
        if not r:
            continue
        looks, _ = _stored_vancouver(r["first_name"])
        if (looks and len(r["first_name"].replace(" ", "")) >= 2 and all_papers.get(rid) == len(pids)
                and r["first_name"].strip().casefold() not in _TWO_LETTER_NAMES):
            renames.append({"id": rid, "old": r["first_name"], "new": _initials(r["first_name"].upper()),
                            "last_name": r["last_name"]})
        elif not looks and not is_initials_only(r["first_name"]):
            full_names.append({"id": rid, "name": _name(r), "tracked": r["tracked"],
                               "vancouver_papers": sorted(pids)[:5]})
    log.info("  %d Vancouver-style papers; %d initials records to rename; %d full-name researchers on them",
             len(vancouver), len(renames), len(full_names))
    _sample("vancouver_renames", renames, lambda x: f"{x['old']} {x['last_name']} ({x['id']}) -> {x['new']}")
    log.info("  full-name researchers on Vancouver papers (review; only the confirmed ones are unlinked):")
    _sample("vancouver_full_names", sorted(full_names, key=lambda x: not x["tracked"]),
            lambda x: f"{x['name']} ({x['id']}{', tracked' if x['tracked'] else ''}) papers {x['vancouver_papers']}")
    for x in renames:
        rri._write(f"rename {x['id']}", lambda cur, x=x: _set(cur, "researchers", "first_name", x["id"],
                                                               x["old"], x["new"]))
    unlinked = 0
    for pid, rid in VANCOUVER_NAMESAKES:
        if rid in papers.get(pid, []):
            unlinked += 1
            log.info("  unlink %s (%s) from paper %s", _name(people[rid]), rid, pid)
            rri._write(f"unlink {rid} from {pid}", lambda cur, pid=pid, rid=rid: _delete_authorship(cur, pid, rid))
    return {"papers": len(vancouver), "renamed": len(renames), "full_name_review": len(full_names),
            "unlinked": unlinked}


def split_names() -> dict:
    rows = fetch_all(
        "SELECT id, first_name, last_name FROM researchers "
        "WHERE REGEXP_LIKE(first_name, '(^| )[A-Z] [a-z]', 'c') OR REGEXP_LIKE(last_name, '(^| )[A-Z] [a-z]', 'c')")
    todo, review = [], []
    for r in rows:
        first, last = join_split_capital(r["first_name"] or ""), join_split_capital(r["last_name"] or "")
        if (first, last) == (r["first_name"], r["last_name"]):
            continue
        if len(last.split()) > 4 or (last[:1].islower()):
            review.append({"id": r["id"], "name": _name(r), "would_be": f"{first} {last}"})
            continue
        todo.append({"id": r["id"], "old": (r["first_name"], r["last_name"]), "new": (first, last)})
    log.info("  %d names to rejoin, %d for review (not a name, or split across fields)", len(todo), len(review))
    _sample("split_names", todo, lambda x: f"{x['id']}: {' '.join(x['old'])!r} -> {' '.join(x['new'])!r}")
    log.info("  review:")
    _sample("split_names_review", review, lambda x: f"{x['id']}: {x['name']!r}")

    def write(cur, x):
        for col, old, new in zip(("first_name", "last_name"), x["old"], x["new"]):
            if old != new:
                _set(cur, "researchers", col, x["id"], old, new)
    for x in todo:
        rri._write(f"rename {x['id']}", lambda cur, x=x: write(cur, x))
    return {"renamed": len(todo), "review": len(review)}


def title_punctuation() -> dict:
    rows = fetch_all(
        """SELECT id, title FROM papers
           WHERE title LIKE '"%%' OR title LIKE '“%%' OR title LIKE '«%%' OR title LIKE '„%%'
              OR title LIKE '''%%' OR title LIKE '%%,' OR title LIKE '%%;' OR title LIKE '%%:'
              OR title LIKE '%% .'""")
    todo = []
    for r in rows:
        new = strip_title_wrapping(r["title"])
        if new and new != r["title"] and normalize_title(new) == normalize_title(r["title"]):
            todo.append({"id": r["id"], "old": r["title"], "new": new})
    log.info("  %d of %d candidate titles change", len(todo), len(rows))
    _sample("title_punctuation", todo, lambda x: f"{x['id']}: {x['old'][:70]!r} -> {x['new'][:70]!r}")
    for x in todo:
        rri._write(f"title {x['id']}", lambda cur, x=x: _set(cur, "papers", "title", x["id"], x["old"], x["new"]))
    return {"titles": len(todo)}


def stale_new_paper_events() -> dict:
    events = fetch_all(
        """SELECT fe.id, fe.paper_id, fe.created_at, p.is_seed, p.discovered_at, p.year, p.doi, p.draft_url,
                  LEFT(p.title, 70) AS title
           FROM feed_events fe JOIN papers p ON p.id = fe.paper_id WHERE fe.event_type = 'new_paper'""")
    links: dict[int, list[str]] = collections.defaultdict(list)
    ids = [e["paper_id"] for e in events]
    for chunk in rri._chunks(ids):
        for r in fetch_all(f"SELECT paper_id, url, doi FROM paper_links WHERE paper_id IN "
                           f"({','.join(['%s'] * len(chunk))})", tuple(chunk)):
            links[r["paper_id"]] += [v for v in (r["url"], r["doi"]) if v]
    todo = []
    for e in events:
        reason = new_paper_suppression_reason(
            is_new=False, is_seed=bool(e["is_seed"]), discovered_at=e["discovered_at"], year=e["year"],
            already_announced=False, event_at=e["created_at"],
            identifier_year=earliest_identifier_year(links[e["paper_id"]] + [e["doi"], e["draft_url"]]))
        if reason:
            todo.append({"event": e["id"], "paper": e["paper_id"], "created_at": str(e["created_at"]),
                         "reason": reason, "title": e["title"]})
    by_reason = collections.Counter(t["reason"].split(" older")[0].split(" from")[0].split(" ")[0] for t in todo)
    log.info("  %d of %d new_paper events fail the emitter rules: %s", len(todo), len(events), dict(by_reason))
    _sample("stale_new_paper_events", todo,
            lambda t: f"event {t['event']} paper {t['paper']} ({t['created_at'][:10]}): {t['reason']} - {t['title']!r}")
    for t in todo:
        rri._write(f"event {t['event']}", lambda cur, t=t: _delete_tree(cur, "feed_events", [t["event"]]))
    return {"events": len(todo), **{f"reason_{k}": v for k, v in by_reason.items()}}


_MEDIA_HEADING_SQL = ("<h[1-6][^>]*>[[:space:]]*(in the |i |news (&|and) )?(media|press|presse|medien|medier|"
                      "interviews?|blogs?|op-?eds?|opinion|podcasts?|prensa|stampa|pers)")


def media_items() -> dict:
    pages = fetch_all(
        """SELECT ru.id AS url_id, ru.url FROM researcher_urls ru
           JOIN html_content hc ON hc.url_id = ru.id
           WHERE ru.url IN (SELECT DISTINCT event_source_url FROM feed_events
                            WHERE event_type = 'new_paper' AND event_source_url IS NOT NULL)
             AND REGEXP_LIKE(hc.raw_html, %s, 'i')""", (_MEDIA_HEADING_SQL,))
    todo = []
    for page in pages:
        events = fetch_all(
            """SELECT fe.id, fe.paper_id, p.title,
                      (SELECT COUNT(*) FROM paper_urls pu WHERE pu.paper_id = p.id) AS pages
               FROM feed_events fe JOIN papers p ON p.id = fe.paper_id
               WHERE fe.event_type = 'new_paper' AND fe.event_source_url = %s""", (page["url"],))
        if not events:
            continue
        raw = fetch_all("SELECT raw_html FROM html_content WHERE url_id = %s", (page["url_id"],))
        html = raw[0]["raw_html"] if raw else None
        pubs = [{"title": e["title"], "_event": e} for e in events]
        kept = {id(p) for p in drop_media_items(pubs, html, page["url"])}
        for p in pubs:
            if id(p) not in kept:
                e = p["_event"]
                todo.append({"event": e["id"], "paper": e["paper_id"], "title": e["title"][:80],
                             "url": page["url"], "delete_paper": e["pages"] <= 1})
    log.info("  %d pages with a media heading produced new_paper events; %d events are media items "
             "(%d papers listed nowhere else)", len(pages), len(todo), sum(t["delete_paper"] for t in todo))
    _sample("media_items", todo, lambda t: f"event {t['event']} paper {t['paper']}"
                                           f"{' (delete paper)' if t['delete_paper'] else ''}: {t['title']!r} on {t['url']}")
    allowed = MEDIA_EVENT_IDS
    if rri.APPLY and not allowed:
        log.info("  not applied: pass --media-event-ids with the reviewed events (the heading rule is a heuristic)")
    for t in todo:
        if t["event"] not in allowed:
            continue
        if t["delete_paper"]:
            rri._write(f"paper {t['paper']}", lambda cur, t=t: _delete_tree(cur, "papers", [t["paper"]]))
        else:
            rri._write(f"event {t['event']}", lambda cur, t=t: _delete_tree(cur, "feed_events", [t["event"]]))
    return {"pages": len(pages), "events": len(todo), "papers_deleted": sum(t["delete_paper"] for t in todo),
            "allowed": len([t for t in todo if t["event"] in allowed])}


STEP_ORDER = [paper_author_twins, wrong_openalex_ids, vancouver_bylines, split_names, title_punctuation,
              stale_new_paper_events, media_items]
STEPS = [fn.__name__ for fn in STEP_ORDER]


def main(argv=None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument("--steps", help=f"comma-separated subset of: {', '.join(STEPS)}")
    parser.add_argument("--report", help="write every planned action to this JSON file")
    parser.add_argument("--backup", help="with --apply: a new JSON-lines file for the replaced rows (required)")
    parser.add_argument("--undo", metavar="BACKUP", help="restore a --backup file (dry run unless --apply)")
    parser.add_argument("--media-event-ids", metavar="ID,ID",
                        help="media_items: delete only these reviewed new_paper events (default: list only)")
    args = parser.parse_args(argv)
    if args.media_event_ids:
        MEDIA_EVENT_IDS.update(int(x) for x in args.media_event_ids.split(",") if x.strip())
    rri.APPLY = args.apply
    if args.undo:
        counts = rri.undo(args.undo)
        log.info("  %s", counts)
        return {"undo": counts}
    if rri.APPLY:
        if not args.backup:
            parser.error("--apply requires --backup PATH")
        if Path(args.backup).exists():
            parser.error(f"{args.backup} exists: use a new backup file per run")
        rri.BACKUP = rri.Backup(args.backup)
    selected = STEP_ORDER
    if args.steps:
        requested = [s.strip() for s in args.steps.split(",") if s.strip()]
        unknown = [s for s in requested if s not in STEPS]
        if unknown:
            parser.error(f"unknown steps: {unknown}")
        selected = [fn for fn in STEP_ORDER if fn.__name__ in requested]
    mode = "APPLY" if rri.APPLY else "DRY RUN"
    log.info("=== repair_spot_check_20261216 (%s) %s ===", mode, datetime.now().isoformat(timespec="seconds"))
    summary = {}
    for fn in selected:
        log.info("\n--- %s ---", fn.__name__)
        started = time.time()
        rri.CURRENT_STEP = fn.__name__
        summary[fn.__name__] = fn()
        log.info("  %s  (%.0fs)", summary[fn.__name__], time.time() - started)
    log.info("\n=== summary (%s) ===", mode)
    for name, counts in summary.items():
        log.info("  %-24s %s", name, counts)
    if args.report:
        Path(args.report).write_text(json.dumps({"mode": mode, "summary": summary, "actions": REPORT},
                                                indent=1, default=str))
    return summary


if __name__ == "__main__":
    main()
