"""Repair the rows behind the 20-26 Dec 2026 spot-check findings, and their kind.

Dry run by default: prints what each step would change, with counts and
examples. The explicit steps are repair_spot_check_20261219's, run on this
round's reviewed rows; the generic ones apply the pipeline's new rules to what
is stored.

Generic:
  invented_owner_names  co-author records that are the page owner under a first name the page
                        does not have ("Brian Hickman" on Brent Hickman's site): merged into the
                        owner when all their papers are such, else unlinked from those papers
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

Explicit (reviewed findings): merge_researchers, rename_researchers, split_namesakes,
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
from backend.pipeline.paper_saver import _is_owner_name, _PageText, invented_owner_positions  # noqa: E402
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

PAPER_MERGES = [(48859, 705959, None, None)]    # "Paper was earlier circulated as ..."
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
]
FALSE_EVENTS = {19639: 729334}      # a discussion announced as a new paper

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
    judged on every page that lists the paper: one page that has the name, or
    that is not stored, keeps it, and so does OpenAlex listing it."""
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
    todo, held = [], []
    for c in candidates:
        byline = [(c["a"]["first_name"], c["a"]["last_name"], False)]
        if not all(u in texts and invented_owner_positions(byline, [c["o"]], u, texts[u]) for u in c["urls"]):
            continue
        confirmed = any(rsc19._same_display_name(c["name"], n) for n in openalex.get(c["paper"], []))
        (held if confirmed else todo).append({k: c[k] for k in ("paper", "drop", "name", "owner", "owner_name",
                                                                "owner_on_paper")})
    people = _people({t["drop"] for t in todo})
    rows_of: dict[int, list[dict]] = collections.defaultdict(list)
    for t in todo:
        rows_of[t["drop"]].append(t)
    merges, unlinks = [], []
    for rid, rows in rows_of.items():
        if len({t["owner"] for t in rows}) == 1 and people[rid]["n_pubs"] == len({t["paper"] for t in rows}):
            merges.append({"keep": rows[0]["owner"], "dup": rid, "keep_name": rows[0]["owner_name"],
                           "dup_name": rows[0]["name"], "papers": len(rows)})
        else:
            unlinks += [t for t in rows if t["owner_on_paper"]]
    _sample("invented_owner_names", merges, lambda m: f"{m['dup']} {m['dup_name']!r} ({m['papers']} papers) -> "
                                                      f"{m['keep']} {m['keep_name']!r}")
    _sample("invented_owner_names_unlinked", unlinks,
            lambda t: f"paper {t['paper']}: drop {t['drop']} {t['name']!r} (owner {t['owner_name']!r})")
    _sample("invented_owner_names_held", held, lambda t: f"paper {t['paper']}: keep {t['drop']} {t['name']!r}, "
                                                         f"OpenAlex lists it (owner {t['owner_name']!r})")
    for m in merges:
        rri._write(f"merge {m['dup']} -> {m['keep']}",
                   lambda cur, m=m: rri._merge_with_backup(cur, m["keep"], m["dup"]))
    for t in unlinks:
        rri._write(f"authorship {t['paper']}/{t['drop']}",
                   lambda cur, t=t: _delete_authorship(cur, t["paper"], t["drop"]))
    return {"checked": len(candidates), "merges": len(merges), "papers_merged": sum(m["papers"] for m in merges),
            "unlinked": len(unlinks), "held_openalex": len(held)}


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


def split_words() -> dict:
    """Candidates have a scrap of at most three letters that is a word in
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
                    vocabulary[normalize_title(w)] < 2000 for w in scraps):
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
    return {"suspects": len(titles), **_retitle("split_words", [
        {"paper": pid, "old": titles[pid], "new": next(iter(new))} for pid, new in sorted(fixes.items())
        if len(new) == 1])}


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
    todo = []
    for url, raw in _pages(by_url):
        kept = drop_neighbour_decisions([dict(e, _e=e) for e in by_url[url]], raw, url)
        todo += [k["_e"] for k in kept if k["status"] is None]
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
        for r in fetch_all(f"""SELECT url_id, snapshot_at, text_compressed, raw_html_compressed FROM html_snapshots
                               WHERE url_id IN ({_ph(chunk)}) ORDER BY snapshot_at, id""", tuple(chunk)):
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
    pattern = ("(conferences?|seminars?|workshops?)[^<>]{0,40}(presentations?|talks?)[[:space:]:]*<"
               "|(papers?|conference) discussions?[[:space:]:]*<|(upcoming|invited) (presentations?|talks?)[[:space:]:]*<"
               "|columnas? de opini")
    found = []
    top = fetch_all("SELECT MAX(url_id) AS m FROM html_content")[0]["m"] or 0
    for lo in range(0, top + 1, 1000):
        for page in fetch_all("""SELECT ru.url, hc.raw_html FROM html_content hc JOIN researcher_urls ru ON ru.id = hc.url_id
                                 WHERE hc.url_id BETWEEN %s AND %s AND REGEXP_LIKE(hc.raw_html, %s, 'i')""",
                              (lo, lo + 999, pattern)):
            papers = fetch_all("""SELECT p.id, p.title FROM paper_urls pu JOIN papers p ON p.id = pu.paper_id
                                  WHERE pu.url = %s AND NOT EXISTS (SELECT 1 FROM paper_urls x
                                        WHERE x.paper_id = p.id AND x.url <> pu.url)""", (page["url"],))
            kept = {k["id"] for k in drop_media_items(papers, page["raw_html"], page["url"])}
            found += [dict(p, url=page["url"]) for p in papers if p["id"] not in kept]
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
STEP_ORDER = [split_namesakes, rsc19.rename_researchers, rsc19.merge_researchers, rsc19.unlink_authors, add_authors,
              invented_owner_names, rsc19.initials_surnames, paper_author_twins, rsc19.merge_papers, rsc19.paper_fields,
              rsc19.wrong_openalex_ids, rsc19.non_papers, blog_pages, rsc19.non_personal_pages, moved_pages,
              social_pages, title_labels, split_words, neighbour_decisions, relisted_events, rsc19.false_events,
              talk_items]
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
