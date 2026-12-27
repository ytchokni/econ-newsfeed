"""Repair the rows behind the 20-26 Dec 2026 spot-check findings, and their kind.

Dry run by default: prints what each step would change, with counts and
examples. The explicit steps are repair_spot_check_20261219's, run on this
round's reviewed rows; the generic ones apply the pipeline's new rules to what
is stored.

Generic:
  invented_owner_names  co-author records that are the page owner under a first name the page
                        does not have ("Brian Hickman" on Brent Hickman's site): merged into the
                        owner when all their papers are such, else unlinked from those papers
  run_together_names    records holding several co-authors ("Vasiliki Fouka Elias Dinas Alain
                        Schlaepfer"): unlinked where the paper lists each of them
  reversed_bylines      "Aczel Balazs" next to "Balazs Aczel" on papers with three or more such pairs
  article_variants      one journal article under two titles ("... in Germany"): merged
  preprint_years        a preprint's year beside the journal: the page's year, else none
  split_words           titles with a word cut in two by the page's markup ("Large E lections"):
                        rewritten as the page shows them
  title_labels          "(Job Marker Paper)", "Policy - 2014 ..." and reviewed final periods
  initials_surnames     "Munteanu A.R" stored as first name and surname: swapped
  paper_author_twins    one person twice on a paper (the 16 Dec step with this round's name rules)
  neighbour_decisions   papers announced with the decision of the entry above them: status and
                        venue back to the old ones, event deleted
  relisted_events       new_paper events for items an older version of the page already listed
  social_pages          twitter/linkedin/facebook addresses tracked as home pages: deactivated
                        for good (they were rechecked again and again)
  talk_items            papers listed only under talks or discussions: listed for review, never written

  link_labels           "LinkedOut Paper" titles: listed for review

Explicit (reviewed findings): fouka (one person's records), merge_researchers, rename_researchers, split_namesakes,
unlink_authors, add_authors, merge_papers, paper_fields, wrong_openalex_ids,
non_papers, blog_pages, moved_pages, false_events.

    poetry run python scripts/repair_spot_check_20261226.py                    # dry run, all steps
    poetry run python scripts/repair_spot_check_20261226.py --report plan.json # every action
    poetry run python scripts/repair_spot_check_20261226.py --steps X --apply --backup X.jsonl
    poetry run python scripts/repair_spot_check_20261226.py --undo X.jsonl [--apply]

In production, mount /backups into a one-off container (see
repair_researcher_identity.py). --apply requires a new --backup file; each
change is its own transaction recorded there first, and --undo restores them
newest first.
"""
from __future__ import annotations

import argparse
import collections
import json
import logging
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import repair_researcher_identity as rri  # noqa: E402
import repair_spot_check_20261216 as rsc16  # noqa: E402
import repair_spot_check_20261219 as rsc19  # noqa: E402

from backend.database import fetch_all  # noqa: E402
from backend.database.identity import _norm_text  # noqa: E402
from backend.database.papers import compute_title_hash, has_title_identity, normalize_title  # noqa: E402
from backend.database.researchers import is_social_media_url  # noqa: E402
from backend.pipeline.html_fetcher import HTMLFetcher  # noqa: E402
from backend.pipeline.page_history import page_version  # noqa: E402
from backend.enrichment.paper_merge import find_article_variant_groups  # noqa: E402
from backend.pipeline.paper_saver import (  # noqa: E402
    _MIN_REVERSED, _is_owner_name, _PageText, invented_owner_positions, reversed_name, same_paper_author, split_run_together,
)
from backend.publication_rules import is_journal_venue, is_preprint_doi  # noqa: E402
from backend.pipeline.publication import _mostly_non_latin, clean_title  # noqa: E402
from backend.pipeline.section_filter import drop_media_items, drop_neighbour_decisions  # noqa: E402
from backend.pipeline.split_words import _SMALL_WORDS, rejoin_split_words, rendered_text  # noqa: E402

log = logging.getLogger("repair_spot_check_20261226")
REPORT = rsc19.REPORT
_sample, _ph, _name, _people = rsc19._sample, rsc19._ph, rsc19._name, rsc19._people
_set, _delete_tree, _delete_authorship = rsc16._set, rsc16._delete_tree, rsc16._delete_authorship
_BATCH = 20000

# ------------------------------------------------------------ reviewed data
# In the shape of repair_spot_check_20261219's tables. Each entry names the
# record as it is stored, so a reused or renamed id is skipped, not written.

RESEARCHER_MERGES = [
    (128880, 159052, "Schlaepfer", "Schläpfer"),        # Alain, both only as Fouka's co-author
    (73119, 235295, "Eshaghnia", "Eshaghnia"),          # S. M. Sadegh / Sadegh S. M.
    (73119, 237716, "Eshaghnia", "Eshaghnia"),          # Sadegh, same co-author Heckman
    (38773, 187104, "Ferrero", "Ferrero"),              # Giuseppe / Guiseppe, paper 41850
    (44651, 140423, "Bańkowski", "Bańkowski"),          # Krzysztof / Krzyszto
    (44651, 188231, "Bańkowski", "Ba±kowski"),
    (44651, 203737, "Bańkowski", "BaÔkowski"),
    (18779, 68325, "Bańbura", "Ba»ura"),                # paper 556957, left over from 21 Dec
    (15040, 104147, "Muñoz", "Muñoz"),                  # Manuel A. / M. A., ECB
    (137717, 125488, "Holban", "Holban"),               # Iones Kelanemer / Kalenemar
    (91557, 153768, "Kirkpatrick", "Kirpatrick"),       # typo on a co-author's page
    (103373, 242983, "Tung", "Tung"),                   # Hans H. / "Han"
    (29184, 169418, "Jansen", "Jansen"),                # Jim / B. J., bernardjjansen.com
    (16632, 129864, "Crossley", "Crossley"),            # Thomas F. / "T.T." on his own page
    (115583, 229391, "Chan", "Chan"),                   # Marc K. Chan, sites.google.com/site/marcchanecon
    (162148, 238275, "Gonzalez-Casasus", "First Name"),
    (14598, 120834, "Munteanu", "A.R"),                 # paper 218653
    (8330, 108157, "Rusche", "Felix"),                  # names swapped, paper 53042
    (93274, 120837, "Pavel", "A.P"),
]

RESEARCHER_RENAMES = {
    108990: ("S.", "Sunao", "Stefanie Sayuri", "Sunao"),                 # her page's heading
    29184: ("Jim", "Jansen", 'Bernard J. "Jim"', "Jansen"),              # so "B. J. Jansen" finds him
    115583: ("K.", "Chan", "Marc K.", "Chan"),
    120838: ("Zaharia", "S.E", "S.E.", "Zaharia"),                       # Sorin-Eugen, not Sonia (93280)
    238286: ("R.", "van de n Ende", "R.", "van den Ende"),               # paper 725450
    243084: ("Abdel Abdel", "Ouedraogo", "Abdel", "Ouedraogo"),
}

# A namesake credited with other people's papers: (record, first, last, papers)
# go to a record of that byline name of their own, which the pages find again.
NAMESAKES = [
    (115583, "K.", "Chan", (277734, 322096, 335020, 458082, 604398)),    # not on Marc Chan's page
    (17530, "S.", "Viswanathan", (642886, 642888)),                      # AI papers, not Vish (Duke)
    (108157, "R. M.", "Felix", (254061,)),                               # "R. Felix" matched "Rusche" / "Felix"
    (108157, "R.", "Felix", (573893, 573894)),
]

UNLINKS = [
    (41850, 223570),            # "Work stream On Monetary-Fiscal Policy Interactions"
    (41850, 187107),            # "José Garcia Maria Campos": both are listed
    (243736, 200745),           # "Ramón Adalid Álvaro Álvarez-Blázquez": both are listed
    (554285, 199745),           # "Verónica Amarante Andrés Rius Andrea Vigorito"
    (314163, 127372),           # "Furukakoi Et Al."
    (729334, 10319),            # the discussant, not an author
    (619395, 213824),           # Hiroto for "H." Sawada: the page now says Hiroaki
]
# (paper, wrong record, right record)
RELINKS = [(p, 93280, 120838) for p in (218646, 218653, 218655, 730956, 730957, 730958)]  # S.E. Zaharia
ADD_AUTHORS = [(554285, 27324, 2), (554285, 17815, 3)]                   # Rius, Vigorito

PAPER_MERGES = [
    (48859, 705959, None, None),                # "Paper was earlier circulated as ..."
    (70157, 97001, None, None),                 # "our LinkedOut Paper": a link's label
    (53042, 118088, None, None),                # "... with the SCORE collaboration"
    (358466, 11561, None, None),                # "... in Germany"
]
# One person's records, a step of its own: (kept, duplicates, records holding
# her name run together with co-authors', all papers from her own pages)
FOUKA = (32498, (236289, 236278, 236277), tuple(range(230202, 230215)))
# The run-together records also matched papers with fewer co-authors; her page
# lists only the others there (checked 26 Dec 2026).
FOUKA_CHECKED = {681508, 681513, 681516, 681517, 681522}
FOUKA_PAPER_MERGE = (54530, 681503, "Collective Remembrance and Private Choice: German-Greek Conflict and Behavior "
                                    "in Times of Crisis")   # a co-author's page says "Consumer Behavior"
FOUKA_TITLE = (681528, "Nationalist Education at the Country of Or igin and Im migrant Assimilation at the Destination",
               "Nationalist Education at the Country of Origin and Immigrant Assimilation at the Destination")
PAPER_FIELDS = {
    701811: {"year": ("2022", "2015"), "status": ("working_paper", "published"),
             "venue": (None, "Journal of the Association of Environmental and Resource Economists")},
}
WRONG_OPENALEX_IDS = {1787: "A5103542207"}      # Matthew Jackson, Glasgow
AFFILIATIONS = {1787: ("Health & Safety Laboratory", "Stanford University"),
                5199: ("Moscow Institute of Thermal Technology", "Massachusetts Institute of Technology")}

NON_PAPERS = [
    708705, 708706,                 # conference presentations
    730959,                         # a planned book
    135737,                         # a book's introduction
    *range(744763, 744775),         # Joseph Ramos's newspaper columns and interviews
    62227, 70249, 80576,            # "Published papers", "Working papers", "Example paper"
]
FALSE_EVENTS = {19639: 729334}      # a discussion announced as a new paper
# event: paper. What relisted_events found on the full page history of 26 Dec,
# before old page versions were trimmed (#408); the rule alone finds fewer since.
RELISTED_EVENTS = {
    14653: 429666, 14654: 429667, 14655: 429668, 14870: 430184, 14871: 430185, 14872: 430186, 14873: 430189,
    15731: 433025, 15732: 433026, 15947: 435894, 15948: 435895, 16657: 495618, 16658: 495619, 16804: 496693,
    16943: 501876, 17038: 505090, 17241: 526542, 17426: 529402, 17679: 548257, 18861: 672874, 18862: 672875,
    18935: 674169, 18951: 674668, 19082: 690350, 19141: 692013, 19142: 692015, 19143: 692041, 19289: 698921,
    19291: 698923, 19292: 698924, 19363: 566637, 19364: 704255, 19365: 704256, 19366: 704257, 19876: 735668,
    19988: 742460, 19993: 744763, 19994: 744764, 19995: 744765, 19996: 744766, 19997: 744767, 19998: 744768,
    19999: 744769,
}

# A blog about other people's results: {url id: (researcher, papers of his own to keep)}
BLOG_PAGES = {47258: (6747, (678268, 678269, 678270, 678271))}
# An institute-wide publication list tracked as one person's page
NON_PERSONAL_URLS = {24221: 2707}
MOVED_PAGES = [(6768, 11381, "https://tomschwantje.com/")]     # "This website has moved to ..."

# Titles reported with a citation's final period. The other ~16,000 are
# healed when their page is next read; the title hash ignores the period.
FINAL_PERIODS = (224667, 253772, 340578, 551616, 656246, 656247, 725388, 735064, 742211)
_TITLE_LABELS = (r"job marker paper|^(policy|research|publications?|articles?|reports?|books?|working papers?"
                 r"|discussion papers?)[[:space:]]*[-–—][[:space:]]*(19|20)[0-9]{2} ")


# "Munteanu A.R": the last initial may lack its period (one letter alone does not count)
INITIALS_SURNAME = r"^([[:alpha:]][.][[:space:]]*-?[[:space:]]*){1,2}[[:alpha:]][.]?$|^[[:alpha:]][.]$"


def _load_tables() -> None:
    """Point the 19 Dec steps at this round's rows."""
    rsc19.RESEARCHER_MERGES = RESEARCHER_MERGES
    rsc19.RESEARCHER_RENAMES = RESEARCHER_RENAMES
    rsc19.UNLINKS, rsc19.RELINKS, rsc19.UNLINK_NEXT_TO = UNLINKS, RELINKS, []
    rsc19.PAPER_MERGES, rsc19.PAPER_FIELDS = PAPER_MERGES, PAPER_FIELDS
    rsc19.WRONG_OPENALEX_IDS, rsc19.AFFILIATIONS = WRONG_OPENALEX_IDS, AFFILIATIONS
    rsc19.NON_PAPERS, rsc19.FALSE_EVENTS = NON_PAPERS, FALSE_EVENTS
    rsc19.NON_PERSONAL_URLS = NON_PERSONAL_URLS
    rsc19._INITIALS_SURNAME = INITIALS_SURNAME


# ------------------------------------------------------------------ helpers

def _batches(table: str):
    top = fetch_all(f"SELECT MAX(id) AS m FROM `{table}`")[0]["m"] or 0
    for lo in range(0, top + 1, _BATCH):
        yield lo, lo + _BATCH - 1


def _pages(urls, column: str = "raw_html"):
    """(url, stored HTML or text) of tracked pages, a few at a time."""
    for chunk in rri._chunks(sorted(set(urls)), 25):
        yield from ((r["url"], r["body"] or "") for r in fetch_all(
            f"""SELECT ru.url, hc.{column} AS body FROM researcher_urls ru JOIN html_content hc ON hc.url_id = ru.id
                WHERE ru.url IN ({_ph(chunk)})""", tuple(chunk)))


def _page_text(text: str) -> _PageText:
    page = _PageText(None, "")
    page._text, page._judged = _norm_text(text), not _mostly_non_latin(text)
    page._raw = " ".join(text.split()).casefold()
    return page


def _urls_of_papers(ids) -> dict[int, set[str]]:
    out: dict[int, set[str]] = collections.defaultdict(set)
    for chunk in rri._chunks(sorted(set(ids))):
        for r in fetch_all(f"SELECT paper_id, url FROM paper_urls WHERE paper_id IN ({_ph(chunk)})", tuple(chunk)):
            out[r["paper_id"]].add(r["url"])
    return out


# ------------------------------------------------------------------ generic

def invented_owner_names() -> dict:
    """paper_saver.invented_owner_positions over stored papers. A record is
    judged on every page the paper was read from: a page that has the name, is
    not stored, or no longer lists the paper keeps it (Jihee Kim's page
    dropped the papers with Juho Kim, so his name is missing for another
    reason), and so does OpenAlex listing it or a second author with that
    surname."""
    owners_of: dict[str, list[dict]] = collections.defaultdict(list)
    tracked = set()
    for r in fetch_all("""SELECT ru.url, r.id, r.first_name, r.last_name FROM researcher_urls ru
                          JOIN researchers r ON r.id = ru.researcher_id"""):
        owners_of[r["url"]].append({k: r[k] or "" for k in ("id", "first_name", "last_name")})
        tracked.add(r["id"])
    candidates = []
    for lo, hi in _batches("papers"):
        authors = rsc19._authors_by_paper(lo, hi)
        urls: dict[int, set[str]] = collections.defaultdict(set)
        for r in fetch_all("SELECT paper_id, url FROM paper_urls WHERE paper_id BETWEEN %s AND %s", (lo, hi)):
            urls[r["paper_id"]].add(r["url"])
        for pid, people in authors.items():
            owners = {o["id"]: o for u in urls[pid] for o in owners_of.get(u, ())}
            for a in people:
                if a["id"] in tracked or not any(len(w) >= 3 for w in _norm_text(a["first_name"]).split()):
                    continue
                same = [o for o in owners.values() if _norm_text(o["last_name"]) == _norm_text(a["last_name"])
                        and _norm_text(a["last_name"]) and not _is_owner_name(o, a["first_name"], a["last_name"])]
                if len(same) == 1:
                    candidates.append({"paper": pid, "drop": a["id"], "name": _name(a), "owner": same[0]["id"],
                                       "owner_name": _name(same[0]), "a": a, "o": same[0], "urls": urls[pid],
                                       "owner_on_paper": any(x["id"] == same[0]["id"] for x in people)})
    texts = {u: _page_text(body) for u, body in _pages({u for c in candidates for u in c["urls"]}, "content")}
    openalex = rsc19._openalex_authors({c["paper"] for c in candidates})
    titles: dict[int, str] = {}
    for chunk in rri._chunks(sorted({c["paper"] for c in candidates})):
        titles.update({r["id"]: r["title"] for r in fetch_all(
            f"SELECT id, title FROM papers WHERE id IN ({_ph(chunk)})", tuple(chunk))})
    todo, held, unlisted = [], [], []
    evidence: collections.Counter = collections.Counter()
    for c in candidates:
        byline = [(c["a"]["first_name"], c["a"]["last_name"], False)]
        if not all(u in texts and invented_owner_positions(byline, [c["o"]], u, texts[u]) for u in c["urls"]):
            continue
        known = openalex.get(c["paper"], [])
        surname = _norm_text(c["a"]["last_name"]).split()
        namesakes = sum(1 for n in known if _norm_text(n).split()[-len(surname):] == surname)
        confirmed = namesakes > 1 or any(rsc19._same_display_name(c["name"], n) for n in known)
        title = " ".join(_norm_text(titles.get(c["paper"])).split())
        listed = bool(title) and all(title in " ".join(texts[u].text.split()) for u in c["urls"])
        evidence[("listed" if listed else "not listed",
                  "OpenAlex has the name" if confirmed else "OpenAlex has one namesake" if namesakes == 1
                  else "OpenAlex has none" if known else "no OpenAlex data")] += 1
        row = {k: c[k] for k in ("paper", "drop", "name", "owner", "owner_name", "owner_on_paper")}
        (held if confirmed else todo if listed else unlisted).append(dict(row, single=namesakes == 1))
    # A real co-author of the owner on one paper is one on their others too.
    real = {(t["drop"], t["owner"]) for t in held}
    held += [t for t in todo if (t["drop"], t["owner"]) in real]
    todo = [t for t in todo if (t["drop"], t["owner"]) not in real]
    people = _people({t["drop"] for t in todo})
    rows_of: dict[int, list[dict]] = collections.defaultdict(list)
    for t in todo:
        rows_of[t["drop"]].append(t)
    merges, unlinks, review = [], [], []
    for rid, rows in rows_of.items():
        # "Molly Lambert" on Peter Lambert's page may be a relative; a guess
        # mostly keeps the initial. Without OpenAlex the record stays.
        if not any(t["single"] for t in rows) and _norm_text(rows[0]["name"])[:1] != _norm_text(rows[0]["owner_name"])[:1]:
            review += rows
            continue
        if len({t["owner"] for t in rows}) == 1 and people[rid]["n_pubs"] == len({t["paper"] for t in rows}):
            merges.append({"keep": rows[0]["owner"], "dup": rid, "keep_name": rows[0]["owner_name"],
                           "dup_name": rows[0]["name"], "papers": len(rows)})
        else:
            unlinks += [t for t in rows if t["owner_on_paper"]]
    _sample("invented_owner_names", merges, lambda m: f"{m['dup']} {m['dup_name']!r} ({m['papers']} papers) -> "
                                                      f"{m['keep']} {m['keep_name']!r}")
    _sample("invented_owner_names_unlinked", unlinks,
            lambda t: f"paper {t['paper']}: drop {t['drop']} {t['name']!r} (owner {t['owner_name']!r})")
    _sample("invented_owner_names_review", review, lambda t: f"paper {t['paper']}: keep {t['drop']} {t['name']!r}, another "
                                                             f"initial and no OpenAlex data (owner {t['owner_name']!r})")
    _sample("invented_owner_names_held", held, lambda t: f"paper {t['paper']}: keep {t['drop']} {t['name']!r}, "
                                                         f"OpenAlex lists it (owner {t['owner_name']!r})")
    _sample("invented_owner_names_unlisted", unlisted, lambda t: f"paper {t['paper']}: keep {t['drop']} {t['name']!r}, "
                                                                 f"no longer on the page (owner {t['owner_name']!r})")
    for key, n in sorted(evidence.items()):
        log.info("    evidence: %s, %s: %d", *key, n)
    for m in merges:
        rri._write(f"merge {m['dup']} -> {m['keep']}",
                   lambda cur, m=m: rri._merge_with_backup(cur, m["keep"], m["dup"]))
    for t in unlinks:
        rri._write(f"authorship {t['paper']}/{t['drop']}",
                   lambda cur, t=t: _delete_authorship(cur, t["paper"], t["drop"]))
    return {"checked": len(candidates), "merges": len(merges), "papers_merged": sum(m["papers"] for m in merges),
            "unlinked": len(unlinks), "held_openalex": len(held), "held_unlisted": len(unlisted),
            "held_initial": len(review)}


def _retitle(key: str, wanted: list[dict]) -> dict:
    """Write {paper, old, new} titles; one that another paper has is listed only."""
    rows = {}
    for chunk in rri._chunks([w["paper"] for w in wanted]):
        rows.update({r["id"]: r for r in fetch_all(
            f"SELECT id, title, title_hash FROM papers WHERE id IN ({_ph(chunk)})", tuple(chunk))})
    todo, collisions, taken = [], [], set()
    for w in wanted:
        r, new_hash = rows[w["paper"]], compute_title_hash(w["new"])
        other = [x["id"] for x in fetch_all("SELECT id FROM papers WHERE title_hash = %s AND id <> %s",
                                            (new_hash, r["id"]))] if new_hash != r["title_hash"] else []
        if other or new_hash in taken:
            collisions.append(dict(w, other=other[0] if other else None))
            continue
        taken.add(new_hash)
        todo.append(dict(w, old_hash=r["title_hash"], new_hash=new_hash))
    _sample(key, todo, lambda t: f"paper {t['paper']}: {t['old']!r} -> {t['new']!r}")
    _sample(f"{key}_collisions", collisions, lambda t: f"paper {t['paper']} {t['new']!r} is also paper {t['other']}")

    def write(cur, t):
        _set(cur, "papers", "title", t["paper"], t["old"], t["new"])
        if t["new_hash"] != t["old_hash"]:
            _set(cur, "papers", "title_hash", t["paper"], t["old_hash"], t["new_hash"])
    for t in todo:
        rri._write(f"title {t['paper']}", lambda cur, t=t: write(cur, t))
    return {"titles": len(todo), "collisions": len(collisions)}


def fouka() -> dict:
    """Vicky (Vasiliki) Fouka: the merges into 32498, which also brings the
    OpenAlex ID of 236289, and the run-together co-author records off papers
    that list her and the same co-authors one by one."""
    keep, dups, glued = FOUKA
    people = _people([keep, *dups, *glued])
    if people.get(keep, {}).get("last_name") != "Fouka":
        return {"skipped": 1}
    merges = [d for d in dups if d in people and "Fouka" in _name(people[d])]
    rows = fetch_all(f"SELECT publication_id AS p, researcher_id AS r FROM authorship WHERE researcher_id IN "
                     f"({_ph(glued)})", glued)
    unlinks, held = [], []
    for r in rows:
        who = people[r["r"]]
        others = fetch_all("""SELECT r.id, r.first_name, r.last_name FROM authorship a JOIN researchers r
                              ON r.id = a.researcher_id WHERE a.publication_id = %s AND r.id <> %s""", (r["p"], r["r"]))
        rest = _norm_text(_name(who)).replace("vasiliki fouka", " ")
        for o in others:
            rest = _without_name(rest, o)
        (held if (rest.strip() and r["p"] not in FOUKA_CHECKED) or keep not in {o["id"] for o in others} else unlinks).append(
            {"paper": r["p"], "drop": r["r"], "name": _name(who), "left": rest.strip()})
    _sample("fouka", [{"dup": d, "name": _name(people[d])} for d in merges], lambda m: f"merge {m['dup']} {m['name']!r} -> {keep}")
    _sample("fouka_unlinks", unlinks, lambda t: f"paper {t['paper']}: drop {t['drop']} {t['name']!r}")
    _sample("fouka_held", held, lambda t: f"paper {t['paper']}: keep {t['drop']} {t['name']!r}, not listed: {t['left']!r}")
    for t in unlinks:
        rri._write(f"authorship {t['paper']}/{t['drop']}",
                   lambda cur, t=t: _delete_authorship(cur, t["paper"], t["drop"]))
    for d in merges:
        rri._write(f"merge {d} -> {keep}", lambda cur, d=d: rri._merge_with_backup(cur, keep, d))
    kept, dup, title = FOUKA_PAPER_MERGE
    pid, broken, whole = FOUKA_TITLE
    rows = {r["id"]: r for r in fetch_all("SELECT id, title, title_hash FROM papers WHERE id IN (%s, %s, %s)",
                                          (kept, dup, pid))}
    done = {"papers_merged": 0, "titles": 0}
    if {kept, dup} <= set(rows):
        log.info("    merge paper %d -> %d as %r", dup, kept, title)
        rri._write(f"papers {dup} -> {kept}", lambda cur: rsc19._merge_papers(cur, kept, dup, title, None))
        done["papers_merged"] = 1
    if rows.get(pid, {}).get("title") == broken:
        log.info("    paper %d: %r", pid, whole)

        def retitle(cur):
            _set(cur, "papers", "title", pid, broken, whole)
            _set(cur, "papers", "title_hash", pid, rows[pid]["title_hash"], compute_title_hash(whole))
        rri._write(f"title of {pid}", retitle)
        done["titles"] = 1
    return {"merges": len(merges), "unlinked": len(unlinks), "held": len(held), **done}


def _without_name(text: str, person: dict) -> str:
    """text without the person's name: exactly, or as "given surname" with any
    second given names left out ("Marco E. Tabellini")."""
    given, last = _norm_text(person["first_name"]).split(), _norm_text(person["last_name"])
    for name in (" ".join([*given, last]), f"{given[0]} {last}" if given else ""):
        if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text):
            return re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", " ", text, count=1)
    return text


def run_together_names() -> dict:
    """paper_saver.split_run_together over stored records of four or more
    words: unlinked from a paper when a page that lists it shows the people
    apart and the paper has every one of them already."""
    records = {r["id"]: r for lo, hi in _batches("researchers") for r in fetch_all(
        """SELECT id, first_name, last_name FROM researchers r WHERE id BETWEEN %s AND %s AND NOT hidden
           AND CONCAT(first_name, ' ', last_name) LIKE '%% %% %% %%'
           AND NOT EXISTS (SELECT 1 FROM researcher_urls u WHERE u.researcher_id = r.id)""", (lo, hi))}
    rows = []
    for chunk in rri._chunks(sorted(records)):
        rows += fetch_all(f"SELECT publication_id AS p, researcher_id AS r FROM authorship WHERE researcher_id IN "
                          f"({_ph(chunk)})", tuple(chunk))
    separately: dict[int, list[tuple[str, str]]] = collections.defaultdict(list)
    for chunk in rri._chunks(sorted({r["p"] for r in rows})):
        for a in fetch_all(f"""SELECT a.publication_id AS p, r.first_name, r.last_name FROM authorship a
                               JOIN researchers r ON r.id = a.researcher_id
                               WHERE a.publication_id IN ({_ph(chunk)})""", tuple(chunk)):
            separately[a["p"]].append((a["first_name"], a["last_name"]))
    urls = _urls_of_papers({r["p"] for r in rows})
    owners: dict[str, list[dict]] = collections.defaultdict(list)
    for o in fetch_all("""SELECT ru.url, r.id, r.first_name, r.last_name FROM researcher_urls ru
                          JOIN researchers r ON r.id = ru.researcher_id"""):
        owners[o["url"]].append(o)
    by_url: dict[str, list[dict]] = collections.defaultdict(list)
    for r in rows:
        for u in urls[r["p"]]:
            by_url[u].append(r)
    split: dict[tuple[int, int], list] = {}
    for url, body in _pages(by_url, "content"):
        page = _page_text(body)
        for r in by_url[url]:
            who = records[r["r"]]
            byline = [(who["first_name"], who["last_name"], False)]
            parts = split_run_together(byline, owners.get(url, []), page, separately[r["p"]])
            if parts is not byline:
                split.setdefault((r["p"], r["r"]), parts)
    todo, held = [], []
    for (paper, rid), parts in sorted(split.items()):
        others = fetch_all("""SELECT r.id, r.first_name, r.last_name FROM authorship a JOIN researchers r
                              ON r.id = a.researcher_id WHERE a.publication_id = %s AND r.id <> %s""", (paper, rid))
        missing = [f"{f} {l}" for f, l, _ in parts
                   if not any(same_paper_author(f, l, o["first_name"], o["last_name"]) for o in others)]
        (held if missing else todo).append({"paper": paper, "drop": rid, "name": _name(records[rid]), "missing": missing})
    _sample("run_together_names", todo, lambda t: f"paper {t['paper']}: drop {t['drop']} {t['name']!r}")
    _sample("run_together_names_held", held, lambda t: f"paper {t['paper']}: {t['name']!r}, not listed yet: {t['missing']}")
    for t in todo:
        rri._write(f"authorship {t['paper']}/{t['drop']}",
                   lambda cur, t=t: _delete_authorship(cur, t["paper"], t["drop"]))
    return {"records": len({t["drop"] for t in todo}), "unlinked": len(todo), "held": len(held)}


def reversed_bylines() -> dict:
    """Papers with three or more pairs "Balazs Aczel" / "Aczel Balazs": one
    page's byline was read surname first (paper_saver.unreverse_byline)."""
    todo = []
    for lo, hi in _batches("papers"):
        for pid, people in rsc19._authors_by_paper(lo, hi).items():
            if len(people) < 2 * _MIN_REVERSED:
                continue
            by_name = {(_norm_text(a["first_name"]), _norm_text(a["last_name"])): a for a in people}
            pairs = [(a, by_name[k[::-1]]) for k, a in by_name.items() if k < k[::-1] and k[::-1] in by_name
                     and reversed_name(a["first_name"], a["last_name"],
                                       by_name[k[::-1]]["first_name"], by_name[k[::-1]]["last_name"])]
            if len(pairs) >= _MIN_REVERSED:
                todo += [{"paper": pid, "a": a, "b": b} for a, b in pairs]
    weight = _people({x["id"] for t in todo for x in (t["a"], t["b"])})

    def rank(person: dict) -> tuple:
        w = weight[person["id"]]
        return (w["n_urls"] > 0, bool(w["openalex_author_id"]), w["n_pubs"], -person["id"])
    for t in todo:
        t["keep"], t["drop"] = sorted((t.pop("a"), t.pop("b")), key=rank, reverse=True)
    _sample("reversed_bylines", todo, lambda t: f"paper {t['paper']}: drop {t['drop']['id']} {_name(t['drop'])!r}, "
                                                f"keep {t['keep']['id']} {_name(t['keep'])!r}")
    for t in todo:
        rri._write(f"authorship {t['paper']}/{t['drop']['id']}",
                   lambda cur, t=t: _delete_authorship(cur, t["paper"], t["drop"]["id"]))
    return {"papers": len({t["paper"] for t in todo}), "unlinked": len(todo)}


def article_variants() -> dict:
    """One journal article under two titles (paper_merge._same_article)."""
    explicit = {x for k, d, *_ in [*PAPER_MERGES, FOUKA_PAPER_MERGE] for x in (k, d)}
    groups = [g for g in find_article_variant_groups() if not explicit & set(g)]
    rows = {}
    for chunk in rri._chunks([x for g in groups for x in g]):
        rows.update({r["id"]: r for r in fetch_all(
            f"""SELECT p.id, p.title, p.venue, p.year, p.doi,
                       (SELECT COUNT(*) FROM authorship a WHERE a.publication_id = p.id) AS authors
                FROM papers p WHERE p.id IN ({_ph(chunk)})""", tuple(chunk))})
    todo = []
    for g in groups:
        keep, dup = sorted((rows[i] for i in g), key=lambda r: (
            bool(r["doi"]) and not is_preprint_doi(r["doi"]), r["authors"], -r["id"]), reverse=True)
        todo.append({"keep": keep, "dup": dup})
    _sample("article_variants", todo, lambda t: f"{t['dup']['id']} {t['dup']['title']!r} ({t['dup']['year']}) -> "
                                                f"{t['keep']['id']} {t['keep']['title']!r} ({t['keep']['year']}) "
                                                f"[{t['keep']['venue']}]")
    for t in todo:
        rri._write(f"papers {t['dup']['id']} -> {t['keep']['id']}", lambda cur, t=t: rsc19._merge_papers(
            cur, t["keep"]["id"], t["dup"]["id"], None, None))
    return {"merges": len(todo)}


def preprint_years() -> dict:
    """Accepted and published papers whose identifier is a preprint's: the
    year becomes the later one a page gave with that status. A paper that is
    only accepted loses a year from before it was first seen accepted; a
    published one keeps its year (it may be the article's). Papers without a
    snapshot of that status are left alone."""
    papers: dict[int, dict] = {}
    checked = 0
    for lo, hi in _batches("papers"):
        for r in fetch_all("""SELECT id, title, year, venue, status, doi FROM papers WHERE id BETWEEN %s AND %s
                              AND status IN ('accepted', 'published') AND doi IS NOT NULL AND year IS NOT NULL""", (lo, hi)):
            if is_preprint_doi(r["doi"]) and is_journal_venue(r["venue"]):
                papers[r["id"]] = r
    snaps: dict[int, list[str | None]] = collections.defaultdict(list)
    first_seen: dict[int, int] = {}
    for chunk in rri._chunks(sorted(papers), 1000):
        for r in fetch_all(f"""SELECT paper_id, year, scraped_at FROM paper_snapshots WHERE paper_id IN ({_ph(chunk)})
                               AND status IN ('accepted', 'published') ORDER BY scraped_at, id""", tuple(chunk)):
            first_seen.setdefault(r["paper_id"], r["scraped_at"].year)
            snaps[r["paper_id"]].append(r["year"])
    todo = []
    for pid, p in sorted(papers.items()):
        checked += 1
        if pid not in snaps:
            continue
        years = [y for y in snaps[pid] if y]
        old = str(p["year"])
        if not re.fullmatch(r"\d{4}", old):
            continue
        if years:
            new = years[-1]
            change = re.fullmatch(r"\d{4}", str(new)) and str(new) > old
        else:
            new, change = None, p["status"] == "accepted" and int(old) < first_seen[pid]
        if change:
            todo.append({"paper": pid, "old": p["year"], "new": new, "venue": p["venue"], "title": p["title"][:70]})
    _sample("preprint_years", todo, lambda t: f"paper {t['paper']} {t['title']!r} [{t['venue']}]: {t['old']} -> {t['new']}")
    for t in todo:
        rri._write(f"year of {t['paper']}", lambda cur, t=t: _set(cur, "papers", "year", t["paper"], t["old"], t["new"]))
    return {"with_preprint_doi": checked, "no_snapshot": checked - len(snaps), "to_page_year": sum(1 for t in todo if t["new"]),
            "to_none": sum(1 for t in todo if not t["new"])}


def link_labels() -> dict:
    """Titles that are only a link's label ("LinkedOut Paper"), for review."""
    rows = fetch_all("""SELECT id, title, source_url FROM papers WHERE title REGEXP '^[^ ]+ papers?$'
                        AND venue IS NULL AND status IS NULL AND year IS NULL""")
    _sample("link_labels_review", rows, lambda r: f"paper {r['id']} {r['title']!r} [{r['source_url']}]")
    return {"for_review": len(rows)}


def split_word_titles() -> tuple[int, list[dict]]:
    """(titles checked, {paper, old, new} for each the page shows whole).

    Candidates have a scrap of at most three letters that is a word in
    fewer than 100 titles, or that joins its neighbour into a common word;
    the page then decides (split_words.rejoin_split_words)."""
    vocabulary: collections.Counter = collections.Counter()
    for lo, hi in _batches("papers"):
        for r in fetch_all("SELECT title FROM papers WHERE id BETWEEN %s AND %s", (lo, hi)):
            vocabulary.update(set(normalize_title(r["title"]).split()))

    def suspect(title: str) -> bool:
        words = re.findall(r"[^\W\d_]+", title)
        for a, b in zip(words, words[1:]):
            if not b[0].islower():
                continue
            scraps = [w for w in (a, b) if len(w) <= 3 and w.casefold() not in _SMALL_WORDS]
            if scraps and vocabulary[normalize_title(a + b)] >= 3 and any(
                    len(w) == 1 or vocabulary[normalize_title(w)] < 2000 for w in scraps):
                return True
        return False
    titles: dict[int, str] = {}
    for lo, hi in _batches("papers"):
        titles.update({r["id"]: r["title"] for r in fetch_all(
            "SELECT id, title FROM papers WHERE id BETWEEN %s AND %s", (lo, hi)) if suspect(r["title"] or "")})
    by_url: dict[str, list[int]] = collections.defaultdict(list)
    for pid, urls in _urls_of_papers(titles).items():
        for u in urls:
            by_url[u].append(pid)
    fixes: dict[int, set[str]] = collections.defaultdict(set)
    for url, raw in _pages(by_url):
        rendered = rendered_text(raw)
        for pid in by_url[url]:
            new = rejoin_split_words(titles[pid], rendered)
            if new != titles[pid]:
                fixes[pid].add(new)
    log.info("  %d suspect titles, %d with a page that shows the word whole", len(titles), len(fixes))
    return len(titles), [{"paper": pid, "old": titles[pid], "new": next(iter(new))}
                         for pid, new in sorted(fixes.items()) if len(new) == 1]


def split_words() -> dict:
    checked, wanted = split_word_titles()
    return {"suspects": checked, **_retitle("split_words", wanted)}


def title_labels() -> dict:
    rows = fetch_all("SELECT id, title FROM papers WHERE title REGEXP %s", (_TITLE_LABELS,))
    rows += fetch_all(f"SELECT id, title FROM papers WHERE id IN ({_ph(FINAL_PERIODS)})", FINAL_PERIODS)
    wanted = {r["id"]: {"paper": r["id"], "old": r["title"], "new": clean_title(r["title"])} for r in rows}
    return _retitle("title_labels", [w for _, w in sorted(wanted.items()) if w["new"] and w["new"] != w["old"]])


def paper_author_twins() -> dict:
    return rsc19.paper_author_twins()


def neighbour_decisions() -> dict:
    """section_filter.drop_neighbour_decisions for papers announced with a
    decision and listed on one page: later pages or edits may back the status."""
    events = fetch_all(
        """SELECT fe.id, fe.paper_id, fe.old_status, fe.new_status, p.title, p.status, p.venue, MIN(pu.url) AS url
           FROM feed_events fe JOIN papers p ON p.id = fe.paper_id AND p.status = fe.new_status
           JOIN paper_urls pu ON pu.paper_id = p.id
           WHERE fe.event_type = 'status_change'
             AND fe.new_status IN ('accepted', 'revise_and_resubmit', 'reject_and_resubmit')
           GROUP BY fe.id HAVING COUNT(DISTINCT pu.url) = 1""")
    by_url: dict[str, list[dict]] = collections.defaultdict(list)
    for e in events:
        by_url[e["url"]].append(e)
    # The page's other titles end an entry
    listed: dict[str, list[dict]] = collections.defaultdict(list)
    for lo, hi in _batches("papers"):
        for r in fetch_all("""SELECT pu.url, p.title FROM paper_urls pu JOIN papers p ON p.id = pu.paper_id
                              WHERE pu.paper_id BETWEEN %s AND %s""", (lo, hi)):
            if r["url"] in by_url:
                listed[r["url"]].append({"title": r["title"], "status": None})
    todo = []
    for url, raw in _pages(by_url):
        kept = drop_neighbour_decisions([*(dict(e, _e=e) for e in by_url[url]), *listed[url]], raw, url)
        todo += [k["_e"] for k in kept if k["status"] is None and "_e" in k]
    _sample("neighbour_decisions", todo, lambda e: f"paper {e['paper_id']} {e['title'][:70]!r}: {e['status']} "
                                                   f"({e['venue']}) -> {e['old_status']}, delete event {e['id']} [{e['url']}]")

    def write(cur, e):
        _set(cur, "papers", "status", e["paper_id"], e["status"], e["old_status"])
        if e["venue"]:
            _set(cur, "papers", "venue", e["paper_id"], e["venue"], None)
        _delete_tree(cur, "feed_events", [e["id"]])
    for e in todo:
        rri._write(f"decision of {e['paper_id']}", lambda cur, e=e: write(cur, e))
    return {"events_checked": len(events), "reset": len(todo)}


def relisted_events(days: int = 45) -> dict:
    """new_paper events for a title that an archived version of the page
    listed, a later one did not, and the page then listed again."""
    events = fetch_all(
        """SELECT fe.id, fe.paper_id, fe.created_at, p.title, ru.id AS url_id, ru.url
           FROM feed_events fe JOIN papers p ON p.id = fe.paper_id
           JOIN researcher_urls ru ON ru.url = fe.event_source_url
           WHERE fe.event_type = 'new_paper' AND fe.created_at > NOW() - INTERVAL %s DAY""", (days,))
    by_url: dict[int, dict[int, dict]] = collections.defaultdict(dict)
    for e in events:
        if has_title_identity(e["title"]):
            by_url[e["url_id"]][e["id"]] = e
    todo = []
    for chunk in rri._chunks(sorted(by_url), 50):
        versions = collections.defaultdict(list)
        # Two versions from before an event are needed; later ones say nothing.
        latest = {u: max(e["created_at"] for e in by_url[u].values()) - timedelta(hours=12) for u in chunk}
        older: dict[int, list[int]] = collections.defaultdict(list)
        for r in fetch_all(f"SELECT id, url_id, snapshot_at FROM html_snapshots WHERE url_id IN ({_ph(chunk)})", tuple(chunk)):
            if r["snapshot_at"] < latest[r["url_id"]]:
                older[r["url_id"]].append(r["id"])
        ids = [i for v in older.values() if len(v) > 1 for i in v]
        for r in fetch_all(f"""SELECT url_id, snapshot_at, text_compressed, raw_html_compressed FROM html_snapshots
                               WHERE id IN ({_ph(ids)}) ORDER BY snapshot_at, id""", tuple(ids)) if ids else ():
            try:
                text = HTMLFetcher.snapshot_text(r["text_compressed"], r["raw_html_compressed"])
            except Exception:
                continue
            versions[r["url_id"]].append((r["snapshot_at"], page_version(text)))
        for url_id in chunk:
            for e in by_url[url_id].values():
                before = [v.lists(normalize_title(e["title"])) for at, v in versions[url_id]
                          if at < e["created_at"] - timedelta(hours=12)]
                if True in before and False in before[before.index(True):]:
                    todo.append({k: e[k] for k in ("id", "paper_id", "title", "created_at", "url")})
    found = {e["id"] for e in todo}
    saved = fetch_all(f"""SELECT fe.id, fe.paper_id, p.title, fe.created_at, fe.event_source_url AS url
                          FROM feed_events fe JOIN papers p ON p.id = fe.paper_id
                          WHERE fe.event_type = 'new_paper' AND fe.id IN ({_ph(RELISTED_EVENTS)})""", tuple(RELISTED_EVENTS))
    todo += [e for e in saved if e["id"] not in found and e["paper_id"] == RELISTED_EVENTS[e["id"]]]
    _sample("relisted_events", todo, lambda e: f"delete event {e['id']} ({str(e['created_at'])[:10]}, paper "
                                               f"{e['paper_id']} {e['title'][:70]!r}) [{e['url']}]")
    for e in todo:
        rri._write(f"event {e['id']}", lambda cur, e=e: _delete_tree(cur, "feed_events", [e["id"]]))
    return {"events_checked": len(events), "deleted": len(todo)}


def _deactivate(cur, u: dict, reason: str) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    if u["is_active"]:
        _set(cur, "researcher_urls", "is_active", u["id"], u["is_active"], 0)
    _set(cur, "researcher_urls", "deactivation_reason", u["id"], u["deactivation_reason"], reason)
    if not u["deactivated_at"]:
        _set(cur, "researcher_urls", "deactivated_at", u["id"], None, now)


def _url_rows(where: str, params: tuple) -> list[dict]:
    return fetch_all(f"SELECT id, researcher_id, url, is_active, deactivated_at, deactivation_reason "
                     f"FROM researcher_urls WHERE {where}", params)


def social_pages() -> dict:
    todo = [u for u in _url_rows("deactivation_reason IS NULL OR deactivation_reason <> 'not_personal_page'", ())
            if is_social_media_url(u["url"])]
    _sample("social_pages", todo, lambda u: f"url {u['id']} (researcher {u['researcher_id']}, "
                                            f"{'active' if u['is_active'] else u['deactivation_reason']}): {u['url']}")
    for u in todo:
        rri._write(f"url {u['id']}", lambda cur, u=u: _deactivate(cur, u, "not_personal_page"))
    return {"urls": len(todo), "active": sum(1 for u in todo if u["is_active"])}


def talk_items() -> dict:
    """What the new talk headings would drop, for review: a talk may be the
    only trace of a real paper, so nothing is deleted by rule."""
    # Matched here: MySQL gives up on a regular expression over a long page.
    pattern = re.compile(r"\b(?:conferences?|seminars?|workshops?)\b.{0,40}\b(?:presentations?|talks?)\b"
                         r"|\b(?:papers?|conference) discussions?\b|\b(?:upcoming|invited) (?:presentations?|talks?)\b"
                         r"|columnas? de opini", re.IGNORECASE)
    urls, found = [], []
    top = fetch_all("SELECT MAX(url_id) AS m FROM html_content")[0]["m"] or 0
    for lo in range(0, top + 1, 500):
        urls += [r["url"] for r in fetch_all(
            """SELECT ru.url, hc.content FROM html_content hc JOIN researcher_urls ru ON ru.id = hc.url_id
               WHERE hc.url_id BETWEEN %s AND %s AND (hc.content LIKE '%%presentation%%' OR hc.content LIKE '%%talk%%'
                     OR hc.content LIKE '%%discussion%%' OR hc.content LIKE '%%de opini%%')""", (lo, lo + 499))
            if pattern.search(r["content"])]
    for url, raw in _pages(urls):
        papers = fetch_all("""SELECT p.id, p.title FROM paper_urls pu JOIN papers p ON p.id = pu.paper_id
                              WHERE pu.url = %s AND NOT EXISTS (SELECT 1 FROM paper_urls x
                                    WHERE x.paper_id = p.id AND x.url <> pu.url)""", (url,))
        kept = {k["id"] for k in drop_media_items(papers, raw, url)}
        found += [dict(p, url=url) for p in papers if p["id"] not in kept]
    _sample("talk_items_review", found, lambda p: f"paper {p['id']} {p['title'][:90]!r} [{p['url']}]")
    return {"for_review": len(found)}


# ----------------------------------------------------------------- explicit

def split_namesakes() -> dict:
    """Move papers of another person to a record of the byline's own name."""
    todo = []
    for record, first, last, papers in NAMESAKES:
        rows = fetch_all(f"""SELECT id, publication_id AS p FROM authorship WHERE researcher_id = %s
                             AND publication_id IN ({_ph(papers)})""", (record, *papers))
        if rows:
            todo.append({"record": record, "first": first, "last": last, "rows": rows})
    _sample("split_namesakes", todo, lambda t: f"papers {[r['p'] for r in t['rows']]}: {t['record']} -> new record "
                                               f"{t['first']} {t['last']}")

    def write(cur, t):
        cur.execute("INSERT INTO researchers (first_name, last_name) VALUES (%s, %s)", (t["first"], t["last"]))
        new = cur.lastrowid
        rri._group().append(["added", "researchers", [new]])
        for r in t["rows"]:
            _set(cur, "authorship", "researcher_id", r["id"], t["record"], new)
    for t in todo:
        rri._write(f"split {t['record']}", lambda cur, t=t: write(cur, t))
    return {"records": len(todo), "papers": sum(len(t["rows"]) for t in todo)}


def add_authors() -> dict:
    have = {(r["p"], r["r"]) for r in fetch_all(
        f"SELECT publication_id AS p, researcher_id AS r FROM authorship WHERE publication_id IN "
        f"({_ph(ADD_AUTHORS)})", tuple(p for p, _, _ in ADD_AUTHORS))}
    papers = {r["id"] for r in fetch_all(f"SELECT id FROM papers WHERE id IN ({_ph(ADD_AUTHORS)})",
                                         tuple(p for p, _, _ in ADD_AUTHORS))}
    todo = [a for a in ADD_AUTHORS if a[0] in papers and a[:2] not in have]
    _sample("add_authors", todo, lambda t: f"paper {t[0]}: add {t[1]} at order {t[2]}")

    def write(cur, t):
        cur.execute("INSERT INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, %s)",
                    (t[1], t[0], t[2]))
        rri._group().append(["added", "authorship", [cur.lastrowid]])
    for t in todo:
        rri._write(f"author {t[0]}/{t[1]}", lambda cur, t=t: write(cur, t))
    return {"added": len(todo)}


def blog_pages() -> dict:
    """Stop crawling the blog; delete what only it lists, except the owner's own papers."""
    urls = [u for u in _url_rows(f"id IN ({_ph(BLOG_PAGES)})", tuple(BLOG_PAGES))
            if BLOG_PAGES[u["id"]][0] == u["researcher_id"]]
    papers = []
    for u in urls:
        papers += [p for p in fetch_all(
            """SELECT p.id, p.title, (SELECT COUNT(*) FROM feed_events fe WHERE fe.paper_id = p.id) AS events
               FROM paper_urls pu JOIN papers p ON p.id = pu.paper_id
               WHERE pu.url = %s AND NOT EXISTS (SELECT 1 FROM paper_urls x WHERE x.paper_id = p.id AND x.url <> pu.url)""",
            (u["url"],)) if p["id"] not in BLOG_PAGES[u["id"]][1]]
    _sample("blog_pages", papers, lambda p: f"delete paper {p['id']} ({p['events']} events): {p['title'][:90]!r}")
    for u in urls:
        if u["deactivation_reason"] != "not_personal_page":
            rri._write(f"url {u['id']}", lambda cur, u=u: _deactivate(cur, u, "not_personal_page"))
    for p in papers:
        rri._write(f"paper {p['id']}", lambda cur, p=p: _delete_tree(cur, "papers", [p["id"]]))
    return {"urls": len(urls), "papers_deleted": len(papers), "events_deleted": sum(p["events"] for p in papers)}


def moved_pages() -> dict:
    todo = []
    for url_id, rid, new in MOVED_PAGES:
        rows = _url_rows("id = %s AND researcher_id = %s", (url_id, rid))
        if rows and rows[0]["is_active"]:
            todo.append({"old": rows[0], "new": new, "known": bool(_url_rows("url = %s", (new,)))})
    _sample("moved_pages", todo, lambda t: f"researcher {t['old']['researcher_id']}: {t['old']['url']} -> {t['new']}")

    def write(cur, t):
        _deactivate(cur, t["old"], "moved")
        if not t["known"]:
            cur.execute("INSERT INTO researcher_urls (researcher_id, page_type, url) VALUES (%s, 'HOME', %s)",
                        (t["old"]["researcher_id"], t["new"]))
            rri._group().append(["added", "researcher_urls", [cur.lastrowid]])
    for t in todo:
        rri._write(f"moved {t['old']['id']}", lambda cur, t=t: write(cur, t))
    return {"moved": len(todo)}


# Renames first: a merge can lengthen the kept record's first name.
STEP_ORDER = [fouka, split_namesakes, rsc19.rename_researchers, rsc19.merge_researchers, rsc19.unlink_authors, add_authors,
              invented_owner_names, run_together_names, reversed_bylines, rsc19.initials_surnames, paper_author_twins,
              rsc19.merge_papers, article_variants, preprint_years, rsc19.paper_fields,
              rsc19.wrong_openalex_ids, rsc19.non_papers, blog_pages, rsc19.non_personal_pages, moved_pages,
              social_pages, title_labels, split_words, neighbour_decisions, relisted_events, rsc19.false_events,
              talk_items, link_labels]
STEPS = [fn.__name__ for fn in STEP_ORDER]


def main(argv=None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument("--steps", help=f"comma-separated subset of: {', '.join(STEPS)}")
    parser.add_argument("--report", help="write every planned action to this JSON file")
    parser.add_argument("--backup", help="with --apply: a new JSON-lines file for the replaced rows (required)")
    parser.add_argument("--undo", metavar="BACKUP", help="restore a --backup file (dry run unless --apply)")
    args = parser.parse_args(argv)
    rri.APPLY = args.apply
    _load_tables()
    if args.undo:
        counts = rri.undo(args.undo)
        log.info("  %s", counts)
        return {"undo": counts}
    selected = STEP_ORDER
    if args.steps:
        requested = [s.strip() for s in args.steps.split(",") if s.strip()]
        unknown = [s for s in requested if s not in STEPS]
        if unknown:
            parser.error(f"unknown steps: {unknown}")
        selected = [fn for fn in STEP_ORDER if fn.__name__ in requested]
    if rri.APPLY:
        if not args.backup:
            parser.error("--apply requires --backup PATH")
        if Path(args.backup).exists():
            parser.error(f"{args.backup} exists: use a new backup file per run")
        rri.BACKUP = rri.Backup(args.backup)
    mode = "APPLY" if rri.APPLY else "DRY RUN"
    log.info("=== repair_spot_check_20261226 (%s) %s ===", mode, datetime.now().isoformat(timespec="seconds"))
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
