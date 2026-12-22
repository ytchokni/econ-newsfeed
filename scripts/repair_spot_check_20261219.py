"""Repair the rows behind the 14-19 Dec 2026 spot-check findings, and their kind.

Dry run by default: prints what each step would change, with counts and
examples. Generic steps apply the pipeline's rules since this PR to every row;
the explicit steps fix reviewed findings that no rule can decide safely.

Generic (same rules as the pipeline):
  placeholder_names     researchers named "Null"/"Unknown"/"Anonymous" (repair_researcher_identity's
                        repair_null_surnames with the new placeholders): merged, renamed or hidden
  phantom_bylines       co-author records that are the page owner's name or URL handle split
                        into another name ("Shengjin Fei" on Jinfei Sheng's papers), or several
                        people run into one name: their authorship rows on those papers go; a
                        fused record that always leaves the same one other person is renamed
                        to that person ("Fabio Trojani C. Ortelli" -> "C. Ortelli")
  initials_surnames     surname-first bylines stored with initials as the surname ("Heal G.R."
                        -> "G. R. Heal"); untracked records only
  paper_author_twins    one person twice on a paper (the 16 Dec step, now with glued initials
                        "On" Skans, surname-first "Tingley Dustin" and "Lebarbanchon")
  cristin_items         talks, interviews and lectures from Cristin profile pages (uib.no):
                        papers that only such a page lists, under such a heading, are deleted
  editorials            editorials and special-issue introductions stored as papers: deleted
  series_venues         R&R/accepted entries whose venue is only a working-paper series: venue cleared
  title_characters      ligatures ("Justiﬁed"), soft hyphens and zero-width characters in titles;
                        "(joint with ...)" and "(with <author names>)" notes (rehashed; a
                        collision with another row is listed, not written); four titles where
                        "²" replaced a letter or hyphen are fixed by hand (TITLE_FIXES)
  future_years          paper years after next year ("2082", arXiv "2411") become NULL

Explicit (reviewed findings):
  merge_researchers     one person under several records (Chad/Charles I. Jones, Ruodo/Ruodu Wang, ...)
  rename_researchers    folded, garbled or swapped names (Bańbura, Artūras Juodis, "Kim Kunhyui")
  unlink_authors        namesakes and misread bylines on single papers (Valente on a neurology paper)
  add_owners            the page owner on a paper left with no authors (411135)
  non_personal_pages    the ECB homepage, an IGIDR listing, ULPGC group lists and a tax blog
                        tracked as personal pages: deactivated; the owner's order-0 credit on
                        papers only those pages list is removed, and papers left with no
                        tracked author are deleted
  non_papers            news lines, bio sentences, an editorial, a dissertation, courses and a
                        magazine piece stored as papers
  merge_papers          working paper and article, or two titles of one paper
  paper_fields          venue, year and status corrections
  wrong_openalex_ids    OpenAlex author IDs of namesakes (1937 Jie Bai, 215 Yuyang Jiang)
  false_events          new_paper / status_change events the sources contradict

    poetry run python scripts/repair_spot_check_20261219.py                    # dry run, all steps
    poetry run python scripts/repair_spot_check_20261219.py --report plan.json # every action
    poetry run python scripts/repair_spot_check_20261219.py --steps X --apply --backup X.jsonl
    poetry run python scripts/repair_spot_check_20261219.py --undo X.jsonl [--apply]

In production, mount /backups into a one-off container (see
repair_researcher_identity.py). --apply requires a new --backup file; each
change is its own transaction recorded there first, and --undo restores them
newest first. The backup/undo machinery is repair_researcher_identity's.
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
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import repair_researcher_identity as rri  # noqa: E402
import repair_spot_check_20261216 as rsc16  # noqa: E402

from backend.database import fetch_all, get_connection  # noqa: E402
from backend.database.papers import compute_title_hash, normalize_title  # noqa: E402
from backend.enrichment.paper_merge import (  # noqa: E402
    _CHILD_TABLES, _STATUS_RANK, _compatible_identity, _connected_groups, _variant_words, spelling_variant_kind,
    title_vocabulary,
)
from backend.database.identity import same_person  # noqa: E402
from backend.pipeline.paper_saver import _letters, _norm_text, fused_remainder, phantom_byline_positions, plausible_year  # noqa: E402
from backend.pipeline.publication import (  # noqa: E402
    is_editorial_title, normalize_title_characters, strip_coauthor_note,
)
from backend.database.researchers import is_bad_researcher_name, is_null_name  # noqa: E402
from backend.publication_rules import is_working_paper_series  # noqa: E402
from backend.pipeline.section_filter import drop_media_items  # noqa: E402

log = logging.getLogger("repair_spot_check_20261219")
SAMPLES = 12
REPORT: dict[str, list] = collections.defaultdict(list)
_set, _delete_tree, _delete_authorship = rsc16._set, rsc16._delete_tree, rsc16._delete_authorship


def _name(r: dict) -> str:
    return f"{r['first_name']} {r['last_name']}"


def _sample(key: str, items: list, fmt) -> None:
    for item in items[:SAMPLES]:
        log.info("    %s", fmt(item))
    if len(items) > SAMPLES:
        log.info("    ... %d more (--report)", len(items) - SAMPLES)
    REPORT[key].extend(items)


def _ph(items) -> str:
    return ",".join(["%s"] * len(items))


def _people(ids) -> dict[int, dict]:
    ids = sorted(set(ids))
    out = {}
    for chunk in rri._chunks(ids):
        for r in fetch_all(
                f"""SELECT r.id, r.first_name, r.last_name, r.openalex_author_id, r.hidden,
                           (SELECT COUNT(*) FROM researcher_urls u WHERE u.researcher_id = r.id) AS n_urls,
                           (SELECT COUNT(*) FROM authorship a WHERE a.researcher_id = r.id) AS n_pubs
                    FROM researchers r WHERE r.id IN ({_ph(chunk)})""", tuple(chunk)):
            out[r["id"]] = r
    return out


# ------------------------------------------------------------ reviewed data
# Each entry names the record as it is stored, so a reused or renamed id is
# skipped instead of written.

# (keep, duplicate, keep's stored surname, duplicate's stored surname)
RESEARCHER_MERGES = [
    (15704, 4418, "Jones", "Jones"),                        # Charles I. / Chad Jones, paper 559996
    (200258, 41749, "Doan", "Ha Thi Thanh"),                # paper 73061
    (200258, 76959, "Doan", "Thanh"),
    (200258, 137309, "Doan", "Ha"),                         # "Doan Thi Thanh Ha", same paper
    (18779, 187097, "Banbura", "Baanbura"),                 # paper 556957
    (38840, 224304, "Martínez Hernández", "MartÑnez HernÑndez"),
    (58196, 182810, "Hütten", "Hötten"),                    # papers 104399, 356376
    (201277, 179845, "Mücke", "M&cke"),                     # 490813, 490814
    (201276, 194686, "Baranović", "Baranovié"),             # 544695
    (179847, 179848, "O'Sullivan", "O\u00adSullivan"),       # soft hyphen for the apostrophe
    (104158, 200486, "Šílová", "Ëílová"),                   # 506510
    (13245, 194756, "Fritsche", "Philipp Fritsche"),        # 544936
    (79673, 104180, "Gleditsch", "Skrede Gleditsch"),       # Bove's papers
    (12186, 84618, "Skans", "Skans"),                       # "On Skans", 336105, 85680
    (18589, 224652, "Barbier", "E.B."),                     # 657445
    (4812, 225172, "Tingley", "Dustin"),                    # 661477
    (48118, 228528, "Sandrini", "Sandrini"),                # Luca / Lucas, 674651
    (3420, 36149, "Wang", "Wang"),                          # Ruodu / "Ruodo", 673655 (URLs move)
    (148522, 82288, "Ramirez", "Ramírez"),                  # Karina / "Kenia", 189340
    (148522, 173634, "Ramirez", "Ramírez"),                 # "K. Ramírez"
    (37237, 169356, "Chen", "Chen"),                        # Maggie (Xiaoyang) Chen, 597670
    (60243, 37271, "Xu", "Yi Xu"),                          # Daniel Yi Xu
    (10111, 202441, "Zabczyk", "Zabcyck"),                  # 76699
    (20236, 225069, "Le Barbanchon", "Lebarbanchon"),       # 142828
    (1349, 73060, "Ge", "Su"),                              # "Ge Su" is on all 19 of Suqin Ge's papers
    (9, 787, "de Frahan", "Frahan"),                        # "De Frahan", paper 202
    (17769, 148819, "Vejlin", "Majlund Vejlin"),    # 367949
    (79964, 143724, "Suleman", "Suleman"),                  # "M. T. Suleman", 696674
    # 20-21 Dec
    (415, 949, "Lau", "Lau"),                               # Conroy Lau = Chun Pong Lau: same OpenAlex ID
    (788, 774, "Vestad", "Vested"),                         # paper 144; OpenAlex has one Vestad
    (788, 780, "Vestad", "L. Vestad"),
    (9, 771, "de Frahan", "Henry de Frahan"),               # paper 144
    (9, 779, "de Frahan", "Henry De-Frahan"),
    (104817, 234193, "Miller", "Miller"),                   # "Luker" Miller, 699339
    (37815, 234206, "Manfredi", "Fre"),                     # "Sveman Fre": svemanfre.github.io, 699983, 542226
    (104449, 158684, "Kim", "Kim"),                         # Madeline H. Kim, 244549
]

# id -> (stored first, stored last, new first, new last)
RESEARCHER_RENAMES = {
    41750: ("Kim", "Kunhyui", "Kunhyui", "Kim"),
    18779: ("Marta", "Banbura", "Marta", "Bańbura"),
    18226: ("Elena", "Barcena-Martin", "Elena", "Bárcena-Martín"),
    83480: ("Arturas", "Juodis", "Artūras", "Juodis"),
    229888: ("E.", "KabaklƱrƱ", "E.", "Kabaklarlı"),
    104919: ("B.", "Nigel", "N.", "Bosch"),                 # "Bosch, N." swapped, paper 245798
    225171: ("Yamamoto", "Teppei", "Teppei", "Yamamoto"),
    224667: ("Umanskaya", "V.I.", "V. I.", "Umanskaya"),
    148522: ("Karina", "Ramirez", "Karina", "Ramírez"),
    214418: ("Vibuthi", "Mendiratta", "Vibhuti", "Mendiratta"),
    179842: ("Laura-Dona", "Capotä", "Laura-Dona", "Capotă"),
    20517: ("Vorada  대해서", "Limjaroenrat", "Vorada", "Limjaroenrat"),
    233696: ("Fabio Trojani", "C. Ortelli", "Claudio", "Ortelli"),   # 695591; OpenAlex: Claudio Ortelli
    67852: ("A (Anne)", "Opschoor", "Anne", "Opschoor"),     # 275330
}

# (paper, researcher): the record is someone else, or the byline was misread
UNLINKS = [
    (374913, 17770),    # neurology paper by a namesake of Simone Valente
    (253772, 20422), (253772, 108051), (253772, 68381),   # "S. Lahiri", "N. Ghosh"
    (251457, 88650),    # "J. Smith" is Jonathan Acosta Smith
    (439227, 194019), (439227, 154384),                   # "Danilo Olivei", "Jie Tang"
    # paper 367949: initials shifted against the full names already on the paper
    (367949, 145977), (367949, 145978), (367949, 145979), (367949, 145980), (367949, 145981),
    (367949, 145982), (367949, 145983), (367949, 145984), (367949, 145985),
    (202, 33869),       # "Niall MacMenamin" next to Niall McMenamin
]
# (paper, wrong researcher, right researcher): the authorship row moves
RELINKS = [(245798, 85511, 19472)]   # "Kim, S." on Soobin Kim's own page, not Se-Jik Kim
# (record, owner): unlink the record from every paper the owner is also on.
# "Julia Peter" is J. Peter Nilsson's byline misread (16 of its 17 papers);
# an untracked "Peter Nilsson" twin sits on paper 187275 (its other paper is
# a namesake's medical article).
UNLINK_NEXT_TO = [(168468, 225070), (229663, 225070)]
# (paper, researcher): a paper with no authors left, listed only on this
# owner's page (411135, "Signaling ideology through consumption").
ADD_OWNERS = [(411135, 49962)]

# researcher_urls ids that are not the owner's page
NON_PERSONAL_URLS = {
    13980: 18593, 27792: 18593, 27793: 18593,                       # ecb.int (Claus Brand)
    11971: 16584,                                                   # IGIDR listing (Chakravarty)
    25179: 9814, 25180: 9814, 25181: 9814, 25182: 9814, 25183: 9814,  # ULPGC group lists
    6626: 11239,                                                    # updatestax.com
}

NON_PAPERS = [559981, 697009, 81705, 697003, 697004, 240631, 240632, 68751, 71360, 80199, 94694,
              702626,           # an editorial introduction (also caught by editorials)
              703065, 703066,   # courses (events 19329, 19330)
              678540]           # an MIT Sloan Management Review magazine piece among op-eds

# (keep, duplicate, title for the kept row or None, venue or None)
PAPER_MERGES = [
    (47854, 186732, "Fundamentals vs. Policies: Can the US Dollar's Dominance in Global Trade be Dented?", None),
    (47850, 391107, None, None),
    (438094, 558097, None, "Review of Economic Dynamics"),
    (183181, 243849, None, None),
    (544698, 78427, None, None),
    (243736, 506510, None, None),
    (597670, 600474, None, None),
    # Researcher 2 (21 Dec report): the same work under an older title on the
    # owner's page, which went private in November and kept its March text,
    # or under its English journal name on a co-author's page.
    (135, 11548, None, None),      # "Dealing with income censoring ..." = JBNST 2026 paper (DOI)
    (11418, 120, None, None),      # "Migration Aspirations and Knowledge ..." = SSRN 5353691
    (21943, 121, None, None),      # "Levels and Drivers ..." = "Distributions and Drivers ..." (SSRN)
    # "Legal Migratio Pathways": same six authors; title_variants keeps it
    # apart because "migratio" also stands in two "migratio n" titles.
    (11418, 260159, None, None),
]

# paper -> {column: (old, new)}
PAPER_FIELDS = {
    438101: {"venue": ("International Economic Review", "Journal of Monetary Economics")},
    438102: {"venue": ("Journal of Economic Dynamics and Control", "International Economic Review"),
             "year": ("2014", "2015")},
    679226: {"venue": ("Venice", "GRETA Working Paper 0107")},
    # Klein's page lists it as a working paper; Pappa's under work in progress.
    410932: {"status": ("accepted", "work_in_progress"),
             "venue": ("American Economic Journal: Macroeconomics", None)},
    # 20-21 Dec
    696232: {"venue": ("J ournal of Financial Economics", "Journal of Financial Economics"),
             "year": ("2026", "2025")},                    # vol. 163
    90021: {"status": ("published", "working_paper"),       # Crossref: OECD Economics Department WP
            "venue": ("OECD Economic Journal", "OECD Economics Department Working Papers")},
}

WRONG_OPENALEX_IDS = {1937: "A5024191864", 215: "A5058689861"}
AFFILIATIONS = {1937: ("Liaoning University", "Harvard Kennedy School")}

# feed event -> paper; the source shows these are not new / not accepted
FALSE_EVENTS = {17715: 551616, 18926: 674154, 17710: 410932,
                19343: 703473,   # new_paper for a study the page dates 2024
                19084: 340578}   # "accepted" into an edited volume, not a journal


# ------------------------------------------------------------------ generic

def placeholder_names() -> dict:
    rri.REPORT.clear()
    out = rri.repair_null_surnames()
    REPORT["placeholder_names"].extend(rri.REPORT.get("repair_null_surnames", []))
    return out


def _authors_by_paper(lo: int, hi: int) -> dict[int, list[dict]]:
    rows = fetch_all(
        """SELECT a.publication_id AS p, a.researcher_id AS id, a.author_order, r.first_name, r.last_name
           FROM authorship a JOIN researchers r ON r.id = a.researcher_id
           WHERE a.publication_id BETWEEN %s AND %s AND r.hidden = FALSE""", (lo, hi))
    out: dict[int, list[dict]] = collections.defaultdict(list)
    for r in rows:
        out[r["p"]].append(dict(r, first_name=r["first_name"] or "", last_name=r["last_name"] or ""))
    return out


def _openalex_authors(papers: set[int]) -> dict[int, list[str]]:
    out: dict[int, list[str]] = collections.defaultdict(list)
    ids = sorted(papers)
    for i in range(0, len(ids), 1000):
        chunk = ids[i:i + 1000]
        for r in fetch_all(f"SELECT paper_id, display_name FROM openalex_coauthors WHERE paper_id IN "
                           f"({','.join(['%s'] * len(chunk))})", tuple(chunk)):
            out[r["paper_id"]].append(r["display_name"])
    return out


_NAME_SUFFIX = re.compile(r",?\s*\b(?:jr|sr|ii|iii|iv)\.?\s*$", re.IGNORECASE)


def _display_order(name: str) -> str:
    """OpenAlex and bylines also write "Ortelli, Claudio": first name first."""
    name = _NAME_SUFFIX.sub("", name.strip())
    if name.count(",") == 1:
        last, first = (p.strip() for p in name.split(","))
        if first and last:
            return f"{first} {last}"
    return name


def _split_display(name: str) -> tuple[str, str]:
    words = _display_order(name).split()
    return (" ".join(words[:-1]), words[-1]) if len(words) > 1 else ("", name)


def _same_display_name(a: str, b: str) -> bool:
    if _norm_text(_display_order(a)).replace(" ", "") == _norm_text(_display_order(b)).replace(" ", ""):
        return True
    (fa, la), (fb, lb) = _split_display(a), _split_display(b)
    return bool(fa and fb) and same_person(fa, la, fb, lb)


def _doubled(name: str) -> bool:
    """One name written twice, in either order ("Natalie Bau Bau Natalie")."""
    words = _norm_text(name).split()
    half = len(words) // 2
    return len(words) % 2 == 0 and half > 0 and sorted(words[:half]) == sorted(words[half:])


def _fused_evidence(name: str, authors: list[str]) -> str:
    """What OpenAlex's author list of the paper says about a fused byline
    name: "unlink" only when it lists at least two different authors whose
    surnames are in the name and none of them is the whole name. Otherwise
    the row is held: "no_openalex" (no list, e.g. an unenriched paper),
    "one_author" (the whole name is one author: "Bernhard Clemm von
    Hohenberg") or "unconfirmed" (fewer than two parts found)."""
    if _doubled(name):
        return "unlink"
    if not authors:
        return "no_openalex"
    if any(_same_display_name(name, a) for a in authors):
        return "one_author"
    tokens = set(_norm_text(_display_order(name)).split())
    parts = {a for a in authors if (w := _norm_text(_split_display(a)[1]).split()) and w[-1] in tokens}
    return "unlink" if len(parts) >= 2 else "unconfirmed"


def phantom_bylines() -> dict:
    """paper_saver.phantom_byline_positions over stored papers. The owners are
    the paper's authors who track a page (their tracked URLs give the
    handles); only untracked records are removed."""
    urls_of: dict[int, list[str]] = collections.defaultdict(list)
    for r in fetch_all("SELECT researcher_id, url FROM researcher_urls"):
        urls_of[r["researcher_id"]].append(r["url"])
    top = fetch_all("SELECT MAX(id) AS m FROM papers")[0]["m"] or 0
    todo = []
    step = 20000
    for lo in range(0, top + 1, step):
        log.info("  papers %d-%d of %d", lo, lo + step - 1, top)
        for pid, authors in _authors_by_paper(lo, lo + step - 1).items():
            if len(authors) < 2:
                continue
            owners = [a for a in authors if a["id"] in urls_of]
            byline = [(a["first_name"], a["last_name"], False) for a in authors]
            hits = {}
            for owner in owners or [None]:
                for url in (urls_of[owner["id"]] if owner else [""]):
                    hits.update(phantom_byline_positions(byline, [owner] if owner else [], url))
            for i, why in hits.items():
                a = authors[i]
                if a["id"] in urls_of:
                    continue
                rest = fused_remainder(byline, i, owners) if why == "fused" else None
                todo.append({"paper": pid, "drop": a["id"], "name": _name(a), "why": why,
                             "owner": [_name(o) for o in owners][:2], "rest": list(rest) if rest else None})
    # OpenAlex's author list of the paper is the independent check: a fused
    # name it lists as one author ("Bernhard Clemm von Hohenberg") is a
    # person, unless it is one name written twice ("Anton Tsoy Anton Tsoy").
    openalex = _openalex_authors({t["paper"] for t in todo if t["why"] == "fused"})
    held = []
    for t in todo:
        if t["why"] == "fused":
            t["evidence"] = _fused_evidence(t["name"], openalex.get(t["paper"], []))
            if t["evidence"] != "unlink":
                held.append(t)
    held_ids = {id(t) for t in held}
    todo = [t for t in todo if id(t) not in held_ids]
    # A fused record whose every paper leaves the same one other person
    # ("Fabio Trojani C. Ortelli" -> C. Ortelli) is renamed, not unlinked,
    # but only if OpenAlex lists that person on one of its papers: "Anibal
    # Emiliano Da Silva" leaves "Da Silva", which is nobody. Unconfirmed
    # ones are left as they are, for review.
    rows_of: dict[int, list[dict]] = collections.defaultdict(list)
    for t in todo:
        rows_of[t["drop"]].append(t)
    # Only to a name no visible record has: a namesake would be a new twin.
    people = _people(list(rows_of))
    renames, held_renames = [], []
    for rid, rows in rows_of.items():
        rests = {tuple(t["rest"]) if t["rest"] else None for t in rows}
        if len(rests) == 1 and None not in rests and people[rid]["n_pubs"] == len(rows):
            first, last = next(iter(rests))
            if is_null_name(first) or is_null_name(last) or is_bad_researcher_name(first, last):
                continue
            if fetch_all("""SELECT 1 FROM researchers WHERE first_name = %s AND last_name = %s
                            AND hidden = FALSE LIMIT 1""", (first, last)):
                continue
            old = (people[rid]["first_name"], people[rid]["last_name"])
            authors = [n for t in rows for n in openalex.get(t["paper"], [])]
            if not any(_same_display_name(f"{first} {last}", n) for n in authors):
                held_renames.append({"id": rid, "old": old, "new": (first, last)})
                continue
            renames.append({"id": rid, "old": old, "new": (first, last)})
    renamed = {r["id"] for r in renames}
    kept = {r["id"] for r in held_renames}
    todo = [t for t in todo if t["drop"] not in renamed and t["drop"] not in kept]
    _sample("phantom_bylines_held", held, lambda t: f"paper {t['paper']}: keep {t['drop']} {t['name']!r} "
                                                   f"({t['evidence']})")
    _sample("phantom_bylines_held_renames", held_renames,
            lambda r: f"keep {r['id']} {' '.join(r['old'])!r} (not {' '.join(r['new'])!r}: unconfirmed)")
    _sample("phantom_bylines_renamed", renames,
            lambda r: f"rename {r['id']} {' '.join(r['old'])!r} -> {' '.join(r['new'])!r}")
    by_why = collections.Counter(t["why"] for t in todo)
    records = collections.Counter(t["drop"] for t in todo)
    log.info("  %d authorship rows (%s) on %d papers; %d records", len(todo), dict(by_why),
             len({t['paper'] for t in todo}), len(records))
    _sample("phantom_bylines", todo, lambda t: f"paper {t['paper']}: drop {t['drop']} {t['name']!r} "
                                               f"({t['why']}; owner {t['owner']})")
    def rename(cur, r):
        _set(cur, "researchers", "first_name", r["id"], r["old"][0], r["new"][0])
        _set(cur, "researchers", "last_name", r["id"], r["old"][1], r["new"][1])
    for r in renames:
        rri._write(f"rename {r['id']}", lambda cur, r=r: rename(cur, r))
    for t in todo:
        rri._write(f"authorship {t['paper']}/{t['drop']}",
                   lambda cur, t=t: _delete_authorship(cur, t["paper"], t["drop"]))
    return {"rows": len(todo), "records": len(records), "renamed": len(renames),
            **{f"held_{k}": v for k, v in collections.Counter(t["evidence"] for t in held).items()},
            "held_renames": len(held_renames),
            **{f"rows_{k}": v for k, v in by_why.items()}}


def paper_author_twins() -> dict:
    rsc16.REPORT.clear()
    out = rsc16.paper_author_twins()
    REPORT["paper_author_twins"].extend(rsc16.REPORT.get("paper_author_twins", []))
    return out


_CRISTIN_HEADINGS = ("<h[1-6][^>]*>[[:space:]]*(Other presentation|Media interview|Media feature article|"
                     "Popular scien(ce|tific) article|Conference lecture)")


def cristin_items() -> dict:
    pages = fetch_all(
        """SELECT ru.id AS url_id, ru.url FROM researcher_urls ru JOIN html_content hc ON hc.url_id = ru.id
           WHERE REGEXP_LIKE(hc.raw_html, %s, 'i')""", (_CRISTIN_HEADINGS,))
    todo = []
    for page in pages:
        papers = fetch_all(
            """SELECT p.id, p.title, (SELECT COUNT(*) FROM paper_urls x WHERE x.paper_id = p.id) AS pages
               FROM paper_urls pu JOIN papers p ON p.id = pu.paper_id WHERE pu.url = %s""", (page["url"],))
        if not papers:
            continue
        html = fetch_all("SELECT raw_html FROM html_content WHERE url_id = %s", (page["url_id"],))[0]["raw_html"]
        pubs = [{"title": p["title"], "_p": p} for p in papers]
        kept = {id(x) for x in drop_media_items(pubs, html, page["url"])}
        for x in pubs:
            if id(x) not in kept:
                p = x["_p"]
                todo.append({"paper": p["id"], "title": p["title"][:80], "url": page["url"],
                             "delete": p["pages"] <= 1})
    deletable = [t for t in todo if t["delete"]]
    log.info("  %d Cristin pages; %d items under talk/outreach headings, %d listed on no other page",
             len(pages), len(todo), len(deletable))
    _sample("cristin_items", todo, lambda t: f"paper {t['paper']}{' (delete)' if t['delete'] else ' (kept: other pages)'}"
                                             f": {t['title']!r}")
    for t in deletable:
        rri._write(f"paper {t['paper']}", lambda cur, t=t: _delete_tree(cur, "papers", [t["paper"]]))
    return {"pages": len(pages), "items": len(todo), "papers_deleted": len(deletable)}


_TITLE_SUSPECTS = ("[\u00ad\u200b\u200c\u200d\u2060\ufeff\ufb00-\ufb06]|\\([[:space:]]*(joint[[:space:]]+(work[[:space:]]+)?)?with[[:space:]]")


# A character read in the wrong encoding as "²" (a soft hyphen, ü, a hyphen)
# or a stray space; the intended word is clear from the rest of the title.
TITLE_FIXES = {
    556767: ("Personal- und Drittmittelausstattung sächsischer Forschungseinrichtungen im Ver²gleich",
             "Personal- und Drittmittelausstattung sächsischer Forschungseinrichtungen im Vergleich"),
    396529: ("R²ckversicherung und alternative Risikotransfers: Ein theoretischer Vergleich",
             "Rückversicherung und alternative Risikotransfers: Ein theoretischer Vergleich"),
    373326: ("GDP Deflator vis-à²vis other Price Indices in India: An Exploratory Study",
             "GDP Deflator vis-à-vis other Price Indices in India: An Exploratory Study"),
    556903: ("Risk-to bu²ffer: setting cyclical and structural banks capital requirements through stress test",
             "Risk-to buffer: setting cyclical and structural banks capital requirements through stress test"),
    695591: ("Robust Efficient Method of Moment s", "Robust Efficient Method of Moments"),
}


def title_characters() -> dict:
    rows = fetch_all(f"SELECT id, title, title_hash FROM papers WHERE title REGEXP %s", (_TITLE_SUSPECTS,))
    rows += [r for r in fetch_all(f"SELECT id, title, title_hash FROM papers WHERE id IN ({_ph(TITLE_FIXES)})",
                                  tuple(TITLE_FIXES))
             if r["title"] == TITLE_FIXES[r["id"]][0] and r["id"] not in {x["id"] for x in rows}]
    authors: dict[int, list[list[str]]] = collections.defaultdict(list)
    ids = [r["id"] for r in rows]
    for chunk in rri._chunks(ids):
        for a in fetch_all(f"""SELECT a.publication_id AS p, r.first_name, r.last_name FROM authorship a
                               JOIN researchers r ON r.id = a.researcher_id
                               WHERE a.publication_id IN ({_ph(chunk)})""", tuple(chunk)):
            authors[a["p"]].append([a["first_name"] or "", a["last_name"] or ""])
    todo, collisions = [], []
    for r in rows:
        new = strip_coauthor_note(normalize_title_characters(r["title"]), authors[r["id"]]).strip()
        if r["id"] in TITLE_FIXES and r["title"] == TITLE_FIXES[r["id"]][0]:
            new = TITLE_FIXES[r["id"]][1]
        if not new or new == r["title"]:
            continue
        new_hash = compute_title_hash(new)
        item = {"paper": r["id"], "old": r["title"], "new": new,
                "old_hash": r["title_hash"], "new_hash": new_hash}
        if new_hash != r["title_hash"]:
            other = fetch_all("SELECT id FROM papers WHERE title_hash = %s AND id <> %s", (new_hash, r["id"]))
            if other:
                collisions.append(dict(item, other=other[0]["id"]))
                continue
        todo.append(item)
    rehashed = sum(1 for t in todo if t["new_hash"] != t["old_hash"])
    log.info("  %d titles to clean (%d change their hash); %d would collide with another paper (review)",
             len(todo), rehashed, len(collisions))
    _sample("title_characters", todo, lambda t: f"paper {t['paper']}: {t['old']!r} -> {t['new']!r}")
    _sample("title_characters_collisions", collisions,
            lambda t: f"paper {t['paper']} {t['new']!r} is also paper {t['other']}")

    def write(cur, t):
        _set(cur, "papers", "title", t["paper"], t["old"], t["new"])
        if t["new_hash"] != t["old_hash"]:
            _set(cur, "papers", "title_hash", t["paper"], t["old_hash"], t["new_hash"])
    for t in todo:
        rri._write(f"title {t['paper']}", lambda cur, t=t: write(cur, t))
    return {"titles": len(todo), "rehashed": rehashed, "collisions": len(collisions)}


def future_years() -> dict:
    limit = datetime.now(timezone.utc).year + 1
    rows = fetch_all("SELECT id, year, LEFT(title, 70) AS title FROM papers "
                     "WHERE year REGEXP '^[0-9]{4}$' AND CAST(year AS UNSIGNED) > %s", (limit,))
    rows = [r for r in rows if plausible_year(r["year"]) is None]
    _sample("future_years", rows, lambda r: f"paper {r['id']}: year {r['year']} -> NULL ({r['title']!r})")
    for r in rows:
        rri._write(f"year {r['id']}", lambda cur, r=r: _set(cur, "papers", "year", r["id"], r["year"], None))
    return {"papers": len(rows)}


# ----------------------------------------------------------------- explicit

def merge_researchers() -> dict:
    people = _people([k for k, *_ in RESEARCHER_MERGES] + [d for _, d, *_ in RESEARCHER_MERGES])
    todo, skipped = [], []
    for keep, dup, keep_last, dup_last in RESEARCHER_MERGES:
        k, d = people.get(keep), people.get(dup)
        if not k or not d or k["last_name"] != keep_last or d["last_name"] != dup_last:
            skipped.append({"keep": keep, "dup": dup, "why": "missing or renamed since review",
                            "now": [_name(x) if x else None for x in (k, d)]})
            continue
        todo.append({"keep": keep, "keep_name": _name(k), "dup": dup, "dup_name": _name(d),
                     "dup_urls": d["n_urls"], "dup_pubs": d["n_pubs"], "dup_openalex": d["openalex_author_id"]})
    _sample("merge_researchers", todo, lambda t: f"{t['dup']} {t['dup_name']!r} (urls={t['dup_urls']} "
                                                 f"pubs={t['dup_pubs']}) -> {t['keep']} {t['keep_name']!r}")
    _sample("merge_researchers_skipped", skipped, lambda t: f"skip {t['dup']} -> {t['keep']}: {t['why']} {t['now']}")
    for t in todo:
        rri._write(f"merge {t['dup']} -> {t['keep']}",
                   lambda cur, t=t: rri._merge_with_backup(cur, t["keep"], t["dup"]))
    return {"merges": len(todo), "skipped": len(skipped),
            "authorships_moved": sum(t["dup_pubs"] for t in todo)}


def rename_researchers() -> dict:
    people = _people(RESEARCHER_RENAMES)
    todo, skipped = [], []
    for rid, (old_first, old_last, new_first, new_last) in RESEARCHER_RENAMES.items():
        r = people.get(rid)
        if not r or (r["first_name"], r["last_name"]) != (old_first, old_last):
            skipped.append({"id": rid, "now": _name(r) if r else None})
            continue
        todo.append({"id": rid, "old": (old_first, old_last), "new": (new_first, new_last)})
    _sample("rename_researchers", todo, lambda t: f"{t['id']}: {' '.join(t['old'])!r} -> {' '.join(t['new'])!r}")
    _sample("rename_researchers_skipped", skipped, lambda t: f"skip {t['id']}: now {t['now']!r}")

    def write(cur, t):
        if t["old"][0] != t["new"][0]:
            _set(cur, "researchers", "first_name", t["id"], t["old"][0], t["new"][0])
        if t["old"][1] != t["new"][1]:
            _set(cur, "researchers", "last_name", t["id"], t["old"][1], t["new"][1])
    for t in todo:
        rri._write(f"rename {t['id']}", lambda cur, t=t: write(cur, t))
    return {"renamed": len(todo), "skipped": len(skipped)}


_INITIALS_SURNAME = r"^([[:alpha:]][.][[:space:]]*-?[[:space:]]*){1,3}$"


def _spaced_initials(text: str) -> str:
    """"M.E." -> "M. E.", "E.-M." -> "E.-M."."""
    return re.sub(r"\.(?=[^\W\d_])", ". ", re.sub(r"\s+", "", text)).strip()


def initials_surnames() -> dict:
    """"Heal G.R.": a surname-first byline stored with the initials as the
    surname (paper_saver._split_author swaps these now). Untracked records
    only; a twin on the same paper is merged by paper_author_twins."""
    rows = fetch_all(
        """SELECT r.id, r.first_name, r.last_name FROM researchers r
           WHERE r.hidden = FALSE AND r.last_name REGEXP %s
             AND CHAR_LENGTH(REPLACE(r.first_name, '.', '')) > 2
             AND NOT EXISTS (SELECT 1 FROM researcher_urls u WHERE u.researcher_id = r.id)""",
        (_INITIALS_SURNAME,))
    todo = [{"id": r["id"], "old": (r["first_name"], r["last_name"]),
             "new": (_spaced_initials(r["last_name"]), r["first_name"].strip())} for r in rows]
    _sample("initials_surnames", todo, lambda t: f"{t['id']}: {' '.join(t['old'])!r} -> {' '.join(t['new'])!r}")

    def write(cur, t):
        _set(cur, "researchers", "first_name", t["id"], t["old"][0], t["new"][0])
        _set(cur, "researchers", "last_name", t["id"], t["old"][1], t["new"][1])
    for t in todo:
        rri._write(f"swap {t['id']}", lambda cur, t=t: write(cur, t))
    return {"swapped": len(todo)}


def unlink_authors() -> dict:
    pairs = UNLINKS + [(p, wrong) for p, wrong, _ in RELINKS]
    for record, owner in UNLINK_NEXT_TO:
        pairs += [(r["p"], record) for r in fetch_all(
            """SELECT a.publication_id AS p FROM authorship a
               JOIN authorship b ON b.publication_id = a.publication_id AND b.researcher_id = %s
               WHERE a.researcher_id = %s""", (owner, record))]
    rows = fetch_all(
        f"""SELECT a.id, a.publication_id AS p, a.researcher_id AS r, r.first_name, r.last_name
            FROM authorship a JOIN researchers r ON r.id = a.researcher_id
            WHERE (a.publication_id, a.researcher_id) IN ({','.join(['(%s,%s)'] * len(pairs))})""",
        tuple(x for pair in pairs for x in pair))
    found = {(r["p"], r["r"]): r for r in rows}
    relink = {(p, wrong): right for p, wrong, right in RELINKS}
    todo = [dict(found[pair], relink=relink.get(pair)) for pair in pairs if pair in found]
    already = [pair for pair in pairs if pair not in found]
    _sample("unlink_authors", todo, lambda t: f"paper {t['p']}: {'move' if t['relink'] else 'unlink'} "
                                              f"{t['r']} {_name(t)!r}" + (f" -> {t['relink']}" if t["relink"] else ""))

    def write(cur, t):
        if t["relink"]:
            cur.execute("SELECT 1 FROM authorship WHERE publication_id = %s AND researcher_id = %s",
                        (t["p"], t["relink"]))
            if not cur.fetchone():
                _set(cur, "authorship", "researcher_id", t["id"], t["r"], t["relink"])
                return
        _delete_authorship(cur, t["p"], t["r"])
    for t in todo:
        rri._write(f"authorship {t['p']}/{t['r']}", lambda cur, t=t: write(cur, t))
    return {"rows": len(todo), "already_gone": len(already)}


def editorials() -> dict:
    """Editorials and special-issue introductions ("Introduction to the Special
    Issue on ...", "Editorial: ..."), which validate_publication now drops."""
    rows = fetch_all("""SELECT id, title, venue FROM papers
                        WHERE title LIKE '%%editorial%%' OR title LIKE 'introduction to%%'""")
    todo = [r for r in rows if is_editorial_title(r["title"])]
    _sample("editorials", todo, lambda r: f"delete paper {r['id']}: {r['title'][:90]!r} ({(r['venue'] or '')[:40]})")
    for r in todo:
        rri._write(f"paper {r['id']}", lambda cur, r=r: _delete_tree(cur, "papers", [r["id"]]))
    return {"papers_deleted": len(todo)}


def series_venues() -> dict:
    """An R&R/accepted entry whose venue is only a working-paper series
    ("KRTK-KTI Working Papers"): the series is not the journal, so the venue
    is cleared, as verify_publication_evidence now does."""
    rows = fetch_all("""SELECT id, status, venue FROM papers
                        WHERE status IN ('reject_and_resubmit', 'revise_and_resubmit', 'accepted')
                          AND venue IS NOT NULL""")
    todo = [r for r in rows if is_working_paper_series(r["venue"])]
    _sample("series_venues", todo, lambda r: f"paper {r['id']} ({r['status']}): clear venue {r['venue']!r}")
    for r in todo:
        rri._write(f"venue {r['id']}", lambda cur, r=r: _set(cur, "papers", "venue", r["id"], r["venue"], None))
    return {"venues_cleared": len(todo), **collections.Counter(r["status"] for r in todo)}


def add_owners() -> dict:
    """Attach the page owner to a paper left with no authors at all."""
    todo, skipped = [], []
    for pid, rid in ADD_OWNERS:
        n = fetch_all("SELECT COUNT(*) AS n FROM authorship WHERE publication_id = %s", (pid,))[0]["n"]
        listed = fetch_all("""SELECT 1 FROM paper_urls pu JOIN researcher_urls ru ON ru.url = pu.url
                              WHERE pu.paper_id = %s AND ru.researcher_id = %s LIMIT 1""", (pid, rid))
        (todo if n == 0 and listed else skipped).append({"paper": pid, "researcher": rid, "authors_now": n})
    _sample("add_owners", todo, lambda t: f"paper {t['paper']}: add owner {t['researcher']} at order 0")
    _sample("add_owners_skipped", skipped, lambda t: f"skip paper {t['paper']}: {t['authors_now']} authors now")

    def write(cur, t):
        cur.execute("INSERT INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, 0)",
                    (t["researcher"], t["paper"]))
        rri._group().append(["added", "authorship", [cur.lastrowid]])
    for t in todo:
        rri._write(f"owner of {t['paper']}", lambda cur, t=t: write(cur, t))
    return {"added": len(todo), "skipped": len(skipped)}


def non_personal_pages() -> dict:
    ids = list(NON_PERSONAL_URLS)
    urls = fetch_all(f"SELECT id, researcher_id, url, is_active, deactivated_at, deactivation_reason "
                     f"FROM researcher_urls WHERE id IN ({_ph(ids)})", tuple(ids))
    urls = [u for u in urls if NON_PERSONAL_URLS[u["id"]] == u["researcher_id"]]
    bad = {u["url"] for u in urls}
    owners = {u["researcher_id"] for u in urls}
    papers = fetch_all(
        f"""SELECT DISTINCT pu.paper_id AS id FROM paper_urls pu WHERE pu.url IN ({_ph(bad)})""", tuple(bad))
    pids = [p["id"] for p in papers]
    only_bad: set[int] = set()
    for chunk in rri._chunks(pids):
        srcs: dict[int, set[str]] = collections.defaultdict(set)
        for r in fetch_all(f"SELECT paper_id, url FROM paper_urls WHERE paper_id IN ({_ph(chunk)})", tuple(chunk)):
            srcs[r["paper_id"]].add(r["url"])
        only_bad |= {p for p, s in srcs.items() if s <= bad}
    tracked = {r["researcher_id"] for r in fetch_all("SELECT DISTINCT researcher_id FROM researcher_urls")}
    unlink, delete = [], []
    for chunk in rri._chunks(sorted(only_bad)):
        by_paper: dict[int, list[dict]] = collections.defaultdict(list)
        for a in fetch_all(f"SELECT publication_id AS p, researcher_id AS r, author_order FROM authorship "
                           f"WHERE publication_id IN ({_ph(chunk)})", tuple(chunk)):
            by_paper[a["p"]].append(a)
        for pid in chunk:
            authors = by_paper.get(pid, [])
            forced = [a for a in authors if a["r"] in owners and a["author_order"] == 0]
            rest = [a for a in authors if a not in forced]
            if not forced and any(a["r"] in owners for a in authors):
                continue    # the owner is in the byline itself
            if not any(a["r"] in tracked and a["r"] not in owners for a in rest):
                delete.append(pid)
            else:
                unlink += [(pid, a["r"]) for a in forced]
    events = fetch_all(f"SELECT COUNT(*) AS n FROM feed_events WHERE paper_id IN ({_ph(delete)})",
                       tuple(delete))[0]["n"] if delete else 0
    log.info("  %d URLs to deactivate (%d active); %d papers only on them: %d deleted (%d feed events), "
             "%d owner credits removed", len(urls), sum(u["is_active"] for u in urls), len(only_bad),
             len(delete), events, len(unlink))
    _sample("non_personal_pages", urls, lambda u: f"deactivate {u['id']} {u['url']} (researcher {u['researcher_id']})")
    REPORT["non_personal_pages_deleted_papers"].extend(delete)
    REPORT["non_personal_pages_unlinked"].extend(unlink)
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    def deactivate(cur, u):
        _set(cur, "researcher_urls", "is_active", u["id"], u["is_active"], 0)
        _set(cur, "researcher_urls", "deactivation_reason", u["id"], u["deactivation_reason"], "not_personal_page")
        if not u["deactivated_at"]:
            _set(cur, "researcher_urls", "deactivated_at", u["id"], None, now)
    for u in urls:
        if u["is_active"] or u["deactivation_reason"] != "not_personal_page":
            rri._write(f"url {u['id']}", lambda cur, u=u: deactivate(cur, u))
    for pid, rid in unlink:
        rri._write(f"authorship {pid}/{rid}", lambda cur, pid=pid, rid=rid: _delete_authorship(cur, pid, rid))
    for pid in delete:
        rri._write(f"paper {pid}", lambda cur, pid=pid: _delete_tree(cur, "papers", [pid]))
    return {"urls": len(urls), "papers_only_there": len(only_bad), "papers_deleted": len(delete),
            "events_deleted": events, "owner_credits_removed": len(unlink)}


def non_papers() -> dict:
    rows = fetch_all(f"""SELECT p.id, LEFT(p.title, 90) AS title,
                                (SELECT COUNT(*) FROM feed_events fe WHERE fe.paper_id = p.id) AS events
                         FROM papers p WHERE p.id IN ({_ph(NON_PAPERS)})""", tuple(NON_PAPERS))
    _sample("non_papers", rows, lambda r: f"delete paper {r['id']} ({r['events']} events): {r['title']!r}")
    for r in rows:
        rri._write(f"paper {r['id']}", lambda cur, r=r: _delete_tree(cur, "papers", [r["id"]]))
    return {"papers": len(rows), "events": sum(r["events"] for r in rows)}


def _merge_papers(cur, keep: int, dup: int, title: str | None, venue: str | None) -> None:
    """merge_paper_group's moves, recorded for --undo: children move to keep
    (rows that would collide stay and cascade with the duplicate), keep takes
    the higher status and fills empty fields, the duplicate row is deleted."""
    ops = rri._group()
    cur.execute("SELECT * FROM papers WHERE id IN (%s, %s) FOR UPDATE", (keep, dup))
    rows = {r["id"]: dict(r) for r in cur.fetchall()}
    if set(rows) != {keep, dup}:
        raise RuntimeError(f"papers {keep}/{dup} missing")
    ops.append(["rows", "papers", ["id"], [rows[keep]]])
    for table, col in _CHILD_TABLES:
        pk = ["user_id", "paper_id"] if table == "user_tracked_papers" else ["id"]
        ops.append(["rows", table, pk, rri._select(cur, table, col, [dup])])
        cur.execute(f"UPDATE IGNORE `{table}` SET `{col}` = %s WHERE `{col}` = %s", (keep, dup))
    k, d = rows[keep], rows[dup]
    from backend.enrichment.paper_merge import highest_known_status
    status = highest_known_status([k["status"], d["status"]])
    take_dup = status == d["status"] and status != k["status"]
    sets = {"status": status,
            "venue": venue or ((d["venue"] or k["venue"]) if take_dup else (k["venue"] or d["venue"])),
            "year": (d["year"] or k["year"]) if take_dup else (k["year"] or d["year"])}
    for col in ("doi", "openalex_id", "abstract", "draft_url"):
        sets[col] = k[col] or d[col]
    cur.execute(f"UPDATE papers SET {', '.join(f'`{c}` = %s' for c in sets)} WHERE id = %s",
                list(sets.values()) + [keep])
    tree = rri._group()
    rri._capture_tree(cur, "papers", "id", [dup], tree)
    cur.execute("DELETE FROM papers WHERE id = %s", (dup,))
    if title and title != k["title"]:
        cur.execute("UPDATE papers SET title = %s, title_hash = %s WHERE id = %s",
                    (title, compute_title_hash(title), keep))


def _accented_letter(c: str) -> bool:
    """A Latin letter with a diacritic (Latin-1 Supplement, Latin Extended-A, Ș/ș Ț/ț)."""
    return c.isalpha() and ("\u00c0" <= c <= "\u017f" or "\u0218" <= c <= "\u021b") and c not in "\u00d7\u00f7"


def _accents(name: str) -> int:
    """The diacritics a spelling keeps; -1 when it has any other non-ASCII
    letter (another script, or mojibake such as "Janైoková", "YƱldƱz")."""
    letters = [c for c in name if c.isalpha() and not c.isascii()]
    if any(not _accented_letter(c) for c in letters):
        return -1
    # A dotless ı counts only beside other Turkish letters ("Hacıoğlu"), not
    # as a stray i in "Garcıa".
    if "\u0131" in letters and not any(c in "şğçöüŞĞÇÖÜİ" for c in letters):
        return -1
    return len(letters)


_FOLD_SPECIAL = {"ł": "l", "Ł": "l", "ø": "o", "Ø": "o", "ı": "i", "đ": "d", "Đ": "d", "ß": "ss",
                 "æ": "ae", "Æ": "ae", "œ": "oe", "Œ": "oe", "þ": "th", "ð": "d"}


def _fold_letter(c: str) -> str:
    if c in _FOLD_SPECIAL:
        return _FOLD_SPECIAL[c]
    return "".join(x for x in unicodedata.normalize("NFKD", c) if not unicodedata.combining(x)).lower()


def _transfer_accents(target: tuple[str, str], source: str) -> tuple[str, str] | None:
    """Copy the source spelling's letters onto target (first, last), keeping
    the target's spaces, hyphens, apostrophes and first/last boundary: only
    letters whose folded form is equal change ("Jose-Luis | Peydro" with
    "Jose Luis Peydró" gives "Jose-Luis | Peydró"). None when the letters
    don't line up."""
    tokens = [(c, _fold_letter(c)) for c in source if c.isalpha()]
    i = off = 0
    out = []
    for part in target:
        new = []
        for c in part:
            if not c.isalpha():
                new.append(c)
                continue
            fc = _fold_letter(c)
            if len(fc) != 1 or i >= len(tokens) or tokens[i][1][off:off + 1] != fc:
                return None
            char, fold = tokens[i]
            if off == 0:
                if char.isascii():
                    new.append(c)
                elif c.isupper() and len(fold) == 1:
                    new.append(char.upper())
                else:
                    new.append(char if c.isupper() else char.lower())
            off += 1
            if off == len(fold):
                i, off = i + 1, 0
        # "Nicolo'" wrote the accent as an apostrophe; once the letter
        # carries it, the apostrophe goes ("Nicolò", not "Nicolò'").
        out.append(re.sub(r"([àáèéìíòóùúÀÁÈÉÌÍÒÓÙÚ])['’](?=\s|$)", r"\1", "".join(new)))
    if i != len(tokens) or off:
        return None
    return out[0], out[1]


def _keeps_accents(old: str, new: str) -> bool:
    """The new spelling keeps every accented letter of the old one
    ("Ayşe Hümeyra" is not respelled "Ayşé Hûmeyra")."""
    have = collections.Counter(c for c in new if c.isalpha() and not c.isascii())
    need = collections.Counter(c for c in old if c.isalpha() and not c.isascii())
    return not need - have


def split_name_twins() -> dict:
    """One full name split in two places on one paper ("Mame Mor Anta" Syll
    and "Mame Mor" "Anta Syll" on 11418): paper_saver.same_paper_author now
    treats them as one author. The records are merged when nothing speaks
    against it (not both with tracked pages, no two different OpenAlex
    author IDs); otherwise only the twin's row on that paper is removed."""
    top = fetch_all("SELECT MAX(id) AS m FROM papers")[0]["m"] or 0
    pairs, rows = set(), []
    for lo in range(0, top + 1, 20000):
        log.info("  papers %d-%d of %d", lo, lo + 19999, top)
        for pid, authors in _authors_by_paper(lo, lo + 19999).items():
            by_key = collections.defaultdict(list)
            for a in authors:
                key = _letters(f"{a['first_name']} {a['last_name']}")
                if len(key) >= 8:
                    by_key[key].append(a)
            for same in by_key.values():
                ids = sorted({a["id"] for a in same})
                if len(ids) > 1 and len({(a["first_name"], a["last_name"]) for a in same}) > 1:
                    pairs.update((ids[0], x) for x in ids[1:])
                    rows.append({"paper": pid, "ids": ids})
    groups = _connected_groups([list(p) for p in pairs])
    people = _people([x for g in groups for x in g])
    merges, unlinks, review, renames, skipped = [], [], [], [], []
    for group in groups:
        recs = [people[x] for x in group if x in people]
        if SKIP_RESEARCHERS & set(group):
            # Left out by the operator: the whole group stays as it is (no
            # merge, rename or unlink for any of its records).
            skipped.append({"ids": sorted(group), "names": [_name(r) for r in recs],
                            "papers": sorted({row["paper"] for row in rows if set(row["ids"]) & set(group)})})
            continue
        oa = {r["openalex_author_id"] for r in recs if r["openalex_author_id"]}
        keep = max(recs, key=lambda r: (r["n_urls"] > 0, bool(r["openalex_author_id"]), r["n_pubs"], -r["id"]))
        if sum(r["n_urls"] > 0 for r in recs) > 1 or len(oa) > 1:
            group_set = set(group)
            for row in rows:
                if set(row["ids"]) <= group_set:
                    unlinks.extend({"paper": row["paper"], "drop": x, "keep": keep["id"]}
                                   for x in row["ids"] if x != keep["id"])
            continue
        for r in recs:
            if r["id"] == keep["id"]:
                continue
            # The same name split differently is what an exact-name lookup
            # would have matched. A different spelling of the same letters
            # ("Yi-Fan Chen" / "Yifan Chen") is merged everywhere only for a
            # small record; a larger one may hold a namesake's papers, so it
            # only loses its row on the shared paper and is listed.
            if _norm_text(_name(r)) == _norm_text(_name(keep)) or r["n_pubs"] <= 3:
                merges.append({"keep": keep["id"], "keep_name": _name(keep), "dup": r["id"], "dup_name": _name(r),
                               "dup_pubs": r["n_pubs"]})
            else:
                review.append({"keep": keep["id"], "keep_name": _name(keep), "dup": r["id"], "dup_name": _name(r),
                               "dup_pubs": r["n_pubs"]})
                unlinks.extend({"paper": row["paper"], "drop": r["id"], "keep": keep["id"]}
                               for row in rows if r["id"] in row["ids"] and keep["id"] in row["ids"])
        # The kept record takes the accented spelling of the same name
        # ("Jose-Luis Peydro" -> "Jose Luis Peydró"): dropping diacritics is
        # the "ASCII-folded" error the spot check logs.
        merged = [keep] + [r for r in recs if any(m["dup"] == r["id"] and m["keep"] == keep["id"] for m in merges)]
        accented = max((r for r in merged if _norm_text(_name(r)) == _norm_text(_name(keep))),
                       key=lambda r: (_accents(_name(r)), r["id"] == keep["id"]))
        if (accented["id"] != keep["id"] and _accents(_name(accented)) > max(_accents(_name(keep)), 0)
                and _keeps_accents(_name(keep), _name(accented))):
            new = _transfer_accents((keep["first_name"], keep["last_name"]), _name(accented))
            if new and new != (keep["first_name"], keep["last_name"]):
                renames.append({"id": keep["id"], "old": (keep["first_name"], keep["last_name"]), "new": new})
    _sample("split_name_twins", merges, lambda m: f"{m['dup']} {m['dup_name']!r} (pubs={m['dup_pubs']}) -> "
                                                  f"{m['keep']} {m['keep_name']!r}")
    _sample("split_name_twins_review", review, lambda m: f"{m['dup']} {m['dup_name']!r} (pubs={m['dup_pubs']}) "
                                                         f"vs {m['keep']} {m['keep_name']!r}: not merged")
    _sample("split_name_twins_unlinked", unlinks, lambda u: f"paper {u['paper']}: drop {u['drop']} (keep {u['keep']})")
    _sample("split_name_twins_skipped", skipped,
            lambda x: f"group {x['ids']} {x['names']} on papers {x['papers'][:5]}: left out by --skip-researchers")
    _sample("split_name_twins_accents", renames,
            lambda r: f"rename {r['id']} {' '.join(r['old'])!r} -> {' '.join(r['new'])!r}")
    for m in merges:
        rri._write(f"merge {m['dup']} -> {m['keep']}",
                   lambda cur, m=m: rri._merge_with_backup(cur, m["keep"], m["dup"]))

    def rename(cur, r):
        _set(cur, "researchers", "first_name", r["id"], r["old"][0], r["new"][0])
        _set(cur, "researchers", "last_name", r["id"], r["old"][1], r["new"][1])
    for r in renames:
        rri._write(f"rename {r['id']}", lambda cur, r=r: rename(cur, r))
    for u in unlinks:
        rri._write(f"authorship {u['paper']}/{u['drop']}",
                   lambda cur, u=u: _delete_authorship(cur, u["paper"], u["drop"]))
    return {"papers": len(rows), "merges": len(merges), "authorships_moved": sum(m["dup_pubs"] for m in merges),
            "unlinked": len(unlinks), "review": len(review), "accents_restored": len(renames),
            "skipped": len(skipped)}


def title_variants() -> dict:
    """The same paper saved twice under two spellings of its title, by the
    same authors (11418 / 260159 "Migratio Pathways"): merge_duplicate_papers
    now merges spelling variants (paper_merge.spelling_variant_title); this
    applies it to stored rows. Same author set (2+ authors), no conflicting
    DOI or OpenAlex ID. The row with a DOI/OpenAlex ID (then the furthest
    status, then the oldest) is kept, with its own title."""
    top = fetch_all("SELECT MAX(id) AS m FROM papers")[0]["m"] or 0
    by_authors: dict[tuple, list[int]] = collections.defaultdict(list)
    papers: dict[int, dict] = {}
    vocabulary: dict[str, int] = {}
    for lo in range(0, top + 1, 20000):
        log.info("  papers %d-%d of %d", lo, lo + 19999, top)
        batch = title_vocabulary(r["title"] for r in fetch_all(
            "SELECT title FROM papers WHERE id BETWEEN %s AND %s", (lo, lo + 19999)))
        for word, n in batch.items():
            vocabulary[word] = vocabulary.get(word, 0) + n
        for pid, authors in _authors_by_paper(lo, lo + 19999).items():
            if len(authors) >= 2:
                by_authors[tuple(sorted({a["id"] for a in authors}))].append(pid)
    candidates = sorted({p for ps in by_authors.values() if len(ps) > 1 for p in ps})
    for chunk in rri._chunks(candidates):
        for r in fetch_all(f"SELECT id, title, status, doi, openalex_id FROM papers WHERE id IN ({_ph(chunk)})",
                           tuple(chunk)):
            papers[r["id"]] = r
    pairs, flagged = [], []
    for authors, ps in by_authors.items():
        ps = [p for p in ps if p in papers]
        for i, a in enumerate(ps):
            for b in ps[i + 1:]:
                pa, pb = papers[a], papers[b]
                if spelling_variant_kind(pa["title"], pb["title"], vocabulary) == "real_words":
                    flagged.append({"a": a, "b": b, "a_title": pa["title"], "b_title": pb["title"]})
                elif _compatible_identity({**pa, "author_ids": list(authors)}, {**pb, "author_ids": list(authors)},
                                          vocabulary):
                    pairs.append([a, b])
    _sample("title_variants_real_words", flagged,
            lambda f: f"keep apart {f['a']} {f['a_title'][:70]!r} / {f['b']} {f['b_title'][:70]!r}")
    todo = []
    for group in _connected_groups(pairs):
        keep = max(group, key=lambda p: (bool(papers[p]["doi"]), bool(papers[p]["openalex_id"]),
                                         _STATUS_RANK.get(papers[p]["status"], -1), -p))
        # The kept row takes the better spelled title: the one whose rarest
        # word is most common in other titles ("Rural Paraguay", not "Paragua").
        def spelling(p):
            return min((vocabulary.get(w, 0) for w in _variant_words(papers[p]["title"])), default=0)
        best = max(group, key=lambda p: (spelling(p), p == keep))
        units = [{"keep": keep, "dup": d, "keep_title": papers[keep]["title"], "dup_title": papers[d]["title"],
                  "title": None} for d in group if d != keep]
        if best != keep:
            units[-1]["title"] = papers[best]["title"]   # set once every duplicate is gone
        todo.extend(units)
    _sample("title_variants", todo, lambda t: f"{t['dup']} {t['dup_title'][:70]!r} -> {t['keep']} {t['keep_title'][:70]!r}")
    for t in todo:
        rri._write(f"papers {t['dup']} -> {t['keep']}",
                   lambda cur, t=t: _merge_papers(cur, t["keep"], t["dup"], t["title"], None))
    return {"merges": len(todo), "kept_apart_real_words": len(flagged),
            "retitled": sum(1 for t in todo if t["title"])}


def merge_papers() -> dict:
    ids = [x for k, d, *_ in PAPER_MERGES for x in (k, d)]
    rows = {r["id"]: r for r in fetch_all(f"SELECT id, LEFT(title, 80) AS title, status, venue, year FROM papers "
                                          f"WHERE id IN ({_ph(ids)})", tuple(ids))}
    todo = [m for m in PAPER_MERGES if m[0] in rows and m[1] in rows]
    _sample("merge_papers", [{"keep": k, "dup": d, "title": t, "venue": v} for k, d, t, v in todo],
            lambda m: f"{m['dup']} {rows[m['dup']]['title']!r} -> {m['keep']} {rows[m['keep']]['title']!r}"
                      + (f" as {m['title']!r}" if m["title"] else ""))
    for keep, dup, title, venue in todo:
        rri._write(f"papers {dup} -> {keep}",
                   lambda cur, keep=keep, dup=dup, title=title, venue=venue: _merge_papers(cur, keep, dup, title, venue))
    return {"merges": len(todo), "already_merged": len(PAPER_MERGES) - len(todo)}


def paper_fields() -> dict:
    ids = list(PAPER_FIELDS)
    rows = {r["id"]: r for r in fetch_all(f"SELECT id, venue, year, status FROM papers WHERE id IN ({_ph(ids)})",
                                          tuple(ids))}
    todo, skipped = [], []
    for pid, fields in PAPER_FIELDS.items():
        for col, (old, new) in fields.items():
            if pid not in rows or rows[pid][col] != old:
                skipped.append({"paper": pid, "col": col, "now": rows.get(pid, {}).get(col)})
            else:
                todo.append({"paper": pid, "col": col, "old": old, "new": new})
    _sample("paper_fields", todo, lambda t: f"paper {t['paper']}.{t['col']}: {t['old']!r} -> {t['new']!r}")
    _sample("paper_fields_skipped", skipped, lambda t: f"skip paper {t['paper']}.{t['col']}: now {t['now']!r}")
    for t in todo:
        rri._write(f"paper {t['paper']}.{t['col']}",
                   lambda cur, t=t: _set(cur, "papers", t["col"], t["paper"], t["old"], t["new"]))
    return {"fields": len(todo), "skipped": len(skipped)}


def wrong_openalex_ids() -> dict:
    people = _people(WRONG_OPENALEX_IDS)
    todo = [r for rid, r in people.items() if r["openalex_author_id"] == WRONG_OPENALEX_IDS[rid]]
    _sample("wrong_openalex_ids", todo, lambda r: f"{_name(r)} ({r['id']}): clear {r['openalex_author_id']}")
    aff = fetch_all(f"SELECT id, affiliation, institution_id FROM researchers WHERE id IN ({_ph(AFFILIATIONS)})",
                    tuple(AFFILIATIONS))
    aff = [a for a in aff if a["affiliation"] == AFFILIATIONS[a["id"]][0]]
    _sample("wrong_affiliations", aff, lambda a: f"{a['id']}: affiliation {a['affiliation']!r} -> "
                                                 f"{AFFILIATIONS[a['id']][1]!r}")
    for r in todo:
        rri._write(f"clear OpenAlex ID of {r['id']}",
                   lambda cur, r=r: _set(cur, "researchers", "openalex_author_id", r["id"],
                                         r["openalex_author_id"], None))

    def write_aff(cur, a):
        from backend.database.institutions import cursor_institution_id
        new = AFFILIATIONS[a["id"]][1]
        _set(cur, "researchers", "affiliation", a["id"], a["affiliation"], new)
        _set(cur, "researchers", "institution_id", a["id"], a["institution_id"], cursor_institution_id(cur, new))
    for a in aff:
        rri._write(f"affiliation {a['id']}", lambda cur, a=a: write_aff(cur, a))
    return {"cleared": len(todo), "affiliations": len(aff)}


def false_events() -> dict:
    ids = list(FALSE_EVENTS)
    rows = fetch_all(f"SELECT id, paper_id, event_type, created_at FROM feed_events WHERE id IN ({_ph(ids)})",
                     tuple(ids))
    rows = [r for r in rows if FALSE_EVENTS[r["id"]] == r["paper_id"]]
    _sample("false_events", rows, lambda r: f"delete event {r['id']} ({r['event_type']}, paper {r['paper_id']}, "
                                            f"{str(r['created_at'])[:10]})")
    for r in rows:
        rri._write(f"event {r['id']}", lambda cur, r=r: _delete_tree(cur, "feed_events", [r["id"]]))
    return {"events": len(rows)}


STEP_ORDER = [placeholder_names, merge_researchers, rename_researchers, unlink_authors, phantom_bylines,
              initials_surnames, paper_author_twins, split_name_twins, add_owners, non_personal_pages, non_papers, editorials,
              cristin_items, merge_papers, title_variants, series_venues,
              title_characters, future_years, paper_fields, wrong_openalex_ids, false_events]
STEPS = [fn.__name__ for fn in STEP_ORDER]

# Researcher ids left out of split_name_twins by the operator (--skip-researchers):
# no merge involving them and no rename of them.
SKIP_RESEARCHERS: set[int] = set()


def main(argv=None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument("--steps", help=f"comma-separated subset of: {', '.join(STEPS)}")
    parser.add_argument("--report", help="write every planned action to this JSON file")
    parser.add_argument("--backup", help="with --apply: a new JSON-lines file for the replaced rows (required)")
    parser.add_argument("--undo", metavar="BACKUP", help="restore a --backup file (dry run unless --apply)")
    parser.add_argument("--skip-researchers", default="",
                        help="split_name_twins: comma-separated researcher ids to leave untouched")
    args = parser.parse_args(argv)
    rri.APPLY = args.apply
    SKIP_RESEARCHERS.clear()
    SKIP_RESEARCHERS.update(int(x) for x in args.skip_researchers.split(",") if x.strip())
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
    log.info("=== repair_spot_check_20261219 (%s) %s ===", mode, datetime.now().isoformat(timespec="seconds"))
    summary = {}
    for fn in selected:
        log.info("\n--- %s ---", fn.__name__)
        started = time.time()
        rri.CURRENT_STEP = fn.__name__
        summary[fn.__name__] = fn()
        log.info("  %s  (%.0fs)", summary[fn.__name__], time.time() - started)
    log.info("\n=== summary (%s) ===", mode)
    for name, counts in summary.items():
        log.info("  %-22s %s", name, counts)
    if args.report:
        Path(args.report).write_text(json.dumps({"mode": mode, "summary": summary, "actions": REPORT},
                                                indent=1, default=str))
    return summary


if __name__ == "__main__":
    main()
