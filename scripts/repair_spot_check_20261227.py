"""Second repair for the 20-27 Dec 2026 spot-check: what the first one left.

Dry run by default. Same helpers, backup and undo as repair_spot_check_20261226.

  paper_fields    reviewed statuses and venues (one list, PAPER_FIELDS), and the
                  events that announced a wrong one
  title_twins     papers whose title is another paper's with a word cut in two
                  ("Bank L iquidity") or a page label in front ("Policy - 2013 ...",
                  "Key Insights | ..."): merged into the correctly titled paper, or
                  retitled when there is none. A co-author only the duplicate has is
                  kept when the paper's entry on a page names that person or the page is theirs
  journal_events  "published"/"accepted" events whose venue is no journal (a study
                  for the European Parliament, a meeting): event deleted, status back
  hal_talks       talks on HAL CVs stored as published: working papers without venue
  rename_authors  reviewed spellings (AUTHOR_RENAMES)

    poetry run python scripts/repair_spot_check_20261227.py --report plan.json  # dry run
    poetry run python scripts/repair_spot_check_20261227.py --steps X --apply --backup X.jsonl
    poetry run python scripts/repair_spot_check_20261227.py --undo X.jsonl [--apply]

In production, mount /backups into a one-off container (see
repair_researcher_identity.py). --apply requires a new --backup file; every
change is its own transaction recorded there first.
"""
from __future__ import annotations

import argparse
import collections
import difflib
import json
import logging
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import repair_researcher_identity as rri  # noqa: E402
import repair_spot_check_20261216 as rsc16  # noqa: E402
import repair_spot_check_20261219 as rsc19  # noqa: E402
import repair_spot_check_20261226 as rsc26  # noqa: E402

from backend.database import fetch_all  # noqa: E402
from backend.database.identity import _norm_text  # noqa: E402
from backend.database.papers import compute_title_hash  # noqa: E402
from backend.database.researchers import is_bad_researcher_name, is_null_name  # noqa: E402
from backend.pipeline.paper_saver import _name_not_on_page, _on_page, same_paper_author  # noqa: E402
from backend.pipeline.publication import _mostly_non_latin, clean_title  # noqa: E402
from backend.pipeline.section_filter import demote_hal_talks  # noqa: E402
from backend.publication_rules import _EDITED_VOLUME, JOURNAL_STATUSES, is_journal_venue  # noqa: E402

log = logging.getLogger("repair_spot_check_20261227")
REPORT = rsc19.REPORT
_sample, _ph = rsc19._sample, rsc19._ph
_set, _delete_tree, _delete_authorship = rsc16._set, rsc16._delete_tree, rsc16._delete_authorship

# ------------------------------------------------------------ reviewed data
# paper: {column: (stored value, new value)}; skipped when the row has changed.
PAPER_FIELDS = {
    # The R&R belongs to the entry above, on the only page that shows one
    317017: {"status": ("revise_and_resubmit", "working_paper"), "venue": ("Canadian Journal of Economics", None)},
    # A chapter: the book, not the whole citation
    340578: {"venue": ("In Natasha Loges and Joe Davies (eds.). In a New Key: Studies of Women Pianists . Oxford: "
                       "Oxford University Press", "In a New Key: Studies of Women Pianists, Oxford University Press")},
    # "Graham Gardner, 2024. ... Review of Economics of the Household [preprint here]"
    183099: {"status": ("working_paper", "published")},
    # Think-tank pieces on csep.org ("Blog", "Key Insights")
    46062: {"status": ("published", "working_paper")},
    441644: {"status": ("published", "working_paper")},
}
FALSE_EVENTS = {19928: 317017}
# Record: (stored first and last name, new ones)
AUTHOR_RENAMES = {225348: (("L.", "Krûger"), ("L.", "Kruger"))}
# Pairs of one title that are not one paper, or whose authors need a person
NOT_TWINS: set[int] = set()
# Records the owner asked to leave alone (Nguyen Huu Cuong, Léon): no computed
# step touches them or a paper that lists one of them.
EXCLUDED_RESEARCHERS = {23392, 41349, 41598}

# Read by hand against the pages (dry run of 27 Dec), by duplicate: co-authors
# not to take over, to take over, and to remove from the correctly titled paper.
AUTHOR_OVERRIDES: dict[int, dict[str, set[int]]] = {
    447672: {"skip": {172198}},                              # Sarsoza is Miguel Sarzosa, listed
    451830: {"skip": {22417}},                               # Gollier: of the entry above
    568396: {"skip": {78696}},                               # Bastien interviewed the author
    584477: {"skip": {206656}},                              # Zanocco: not in either page's list
    614684: {"skip": {147773}},                              # Rey-Fournier is Béatrice Rey, listed
    618149: {"skip": {35087}},                               # Roger H. Moon is Hyungsik Roger Moon, listed
    440328: {"drop_keep": {108505}},                         # "J. Rose" is Jonathan, not Julia
    605214: {"add": {210387}, "drop_keep": {75724, 75725}},  # Görg and Meuchelböck without their umlauts
    614558: {"drop_keep": {70960}},                          # "Martin L" is Ludivine, the page's owner
    620480: {"add": {30473}, "drop_keep": {2698, 65627}},    # Xin Zhang's page: with Anna Grodecka-Messi only
    603796: {"add": {210020}, "drop_keep": {96993}},         # Choonsung Park, not "C Park"
    625717: {"drop_keep": {64436}},                          # Yao Shen's page: with Chemmanur and Xie only
    701191: {"drop_keep": {123868}},                         # "K. Wu" is Keyu, the page's owner
}

# "Key Insights | ..." in MySQL's regex dialect; clean_title decides.
_LABEL_CANDIDATES = r"^key[[:space:]]+(insights?|takeaways?|findings?)[[:space:]]*[|]"


def _excluded_papers(ids) -> set[int]:
    """Those of the papers that list a record in EXCLUDED_RESEARCHERS."""
    out: set[int] = set()
    for chunk in rri._chunks(sorted(set(ids))):
        out |= {r["publication_id"] for r in fetch_all(
            f"SELECT publication_id FROM authorship WHERE publication_id IN ({_ph(chunk)}) "
            f"AND researcher_id IN ({_ph(EXCLUDED_RESEARCHERS)})", (*chunk, *sorted(EXCLUDED_RESEARCHERS)))}
    return out


def paper_fields() -> dict:
    rows = {r["id"]: r for r in fetch_all(
        f"SELECT id, title, status, venue FROM papers WHERE id IN ({_ph(PAPER_FIELDS)})", tuple(PAPER_FIELDS))}
    todo, skipped = [], []
    for pid, fields in PAPER_FIELDS.items():
        for col, (old, new) in fields.items():
            ok = pid in rows and rows[pid][col] == old
            (todo if ok else skipped).append({"paper": pid, "col": col, "old": old, "new": new,
                                              "now": rows.get(pid, {}).get(col)})
    events = [e for e in fetch_all(f"SELECT id, paper_id, new_status FROM feed_events WHERE id IN ({_ph(FALSE_EVENTS)})",
                                   tuple(FALSE_EVENTS)) if e["paper_id"] == FALSE_EVENTS[e["id"]]]
    _sample("paper_fields", todo, lambda t: f"paper {t['paper']}.{t['col']}: {t['old']!r} -> {t['new']!r}")
    _sample("paper_fields_skipped", skipped, lambda t: f"skip paper {t['paper']}.{t['col']}: now {t['now']!r}")
    _sample("false_events", events, lambda e: f"delete event {e['id']} (paper {e['paper_id']}, {e['new_status']})")
    for t in todo:
        rri._write(f"paper {t['paper']}.{t['col']}",
                   lambda cur, t=t: _set(cur, "papers", t["col"], t["paper"], t["old"], t["new"]))
    for e in events:
        rri._write(f"event {e['id']}", lambda cur, e=e: _delete_tree(cur, "feed_events", [e["id"]]))
    return {"fields": len(todo), "skipped": len(skipped), "events_deleted": len(events)}


# ------------------------------------------------------------- title twins

def _letters(*parts: str) -> str:
    return "".join(_norm_text(p or "") for p in parts).replace(" ", "")


def _same_author(a: dict, b: dict) -> bool:
    """One person; also "Elsb y" and "Ca rrillo-T udela, Ca rlos", names the
    markup cut like the title."""
    whole = _letters(a["first_name"], a["last_name"])
    if whole in (_letters(b["first_name"], b["last_name"]), _letters(b["last_name"], b["first_name"])):
        return True
    return same_paper_author(a["first_name"], a["last_name"], b["first_name"], b["last_name"])


def _look_alike(a: dict, b: dict) -> bool:
    """Perhaps one misread name: "Keyu Wu" and "Kaishu Wu"."""
    sa, sb = _letters(a["last_name"]), _letters(b["last_name"])
    return sa == sb or difflib.SequenceMatcher(None, sa, sb).ratio() >= 0.8


def _nearly_same(a: dict, b: dict) -> bool:
    """One name but for a letter or two: "Jinyong Hahn" and "Jinyoung Hahn"."""
    whole = [_letters(x["first_name"], x["last_name"]) for x in (a, b)]
    return _look_alike(a, b) and difflib.SequenceMatcher(None, *whole).ratio() >= 0.9


def _named_in(author: dict, text: str) -> bool:
    surname = " ".join(_norm_text(author["last_name"]).split())
    return (len(surname) >= 2 and bool(_norm_text(author["first_name"])) and _on_page(surname, text)
            and not _name_not_on_page(author["first_name"], surname, text, ""))


def _entry(titles: list[str], page: str) -> str:
    """The page around the paper's title, where its authors stand."""
    out = []
    for title in {" ".join(_norm_text(t).split()) for t in titles}:
        if len(title) >= 12:
            out += [page[max(0, m.start() - 200): m.end() + 250] for m in re.finditer(re.escape(title), page)]
    return " . ".join(out)


def _is_a_name(a: dict) -> bool:
    words = f"{a['first_name']} {a['last_name']}".split()
    return (len(words) <= 5 and len(_letters(a["last_name"])) >= 2 and all(re.search(r"[^\W\d_]", w) for w in words)
            and not is_null_name(a["last_name"]) and not is_bad_researcher_name(a["first_name"], a["last_name"]))


def plan_authors(keep: list[dict], dup: list[dict], entry: str, owners: set[int] = frozenset()) -> dict:
    """What happens to the co-authors only the duplicate lists.

    entry: the pages' text around the paper's title; owners: researchers one
    of the duplicate's pages belongs to.

    drop_dup: the paper has them, perhaps misspelled, or its entry does not
    name them; add: people the correctly titled paper lacks; drop_keep: the
    untracked record an added person takes the place of.
    """
    kept = {a["id"] for a in keep}
    out: dict[str, list[dict]] = {"drop_dup": [], "drop_keep": [], "add": []}
    for d in dup:
        if d["id"] in kept:
            continue
        twins = [k for k in keep if _same_author(k, d) or _nearly_same(k, d)]
        alike = [k for k in keep if k not in twins and _look_alike(k, d)]
        if twins:
            add = d["tracked"] and not any(k["tracked"] for k in twins)
        else:
            add = _is_a_name(d) and (d["id"] in owners or (not alike and _named_in(d, entry)))
        out["add" if add else "drop_dup"].append(d)
        if add:
            out["drop_keep"] += [k for k in twins + alike if not k["tracked"] and k not in out["drop_keep"]
                                 and (k in twins or not _named_in(k, entry))]
    return out


def apply_override(plan: dict, override: dict, keep: list[dict], dup: list[dict]) -> dict:
    kept = {a["id"] for a in keep}
    add = ({a["id"] for a in plan["add"]} | override.get("add", set())) - override.get("skip", set())
    drop = {a["id"] for a in plan["drop_keep"]} | override.get("drop_keep", set())
    return {"drop_dup": [a for a in dup if a["id"] not in kept | add],
            "drop_keep": [a for a in keep if a["id"] in drop],
            "add": [a for a in dup if a["id"] in add and a["id"] not in kept]}


def _authors(ids) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = collections.defaultdict(list)
    for chunk in rri._chunks(sorted(set(ids))):
        for r in fetch_all(
                f"""SELECT a.publication_id AS paper, r.id, r.first_name, r.last_name,
                           EXISTS(SELECT 1 FROM researcher_urls u WHERE u.researcher_id = r.id) AS tracked
                    FROM authorship a JOIN researchers r ON r.id = a.researcher_id
                    WHERE a.publication_id IN ({_ph(chunk)}) ORDER BY a.author_order""", tuple(chunk)):
            out[r["paper"]].append(dict(r, first_name=r["first_name"] or "", last_name=r["last_name"] or "",
                                        tracked=bool(r["tracked"])))
    return out


def _person(a: dict) -> str:
    return f"{a['first_name']} {a['last_name']} ({a['id']})"


def _wanted_titles() -> list[dict]:
    _, wanted = rsc26.split_word_titles()
    rows = fetch_all("SELECT id, title FROM papers WHERE title REGEXP %s OR title REGEXP %s",
                     (rsc26._TITLE_LABELS, _LABEL_CANDIDATES))
    seen = {w["paper"] for w in wanted}
    wanted += [{"paper": r["id"], "old": r["title"], "new": clean_title(r["title"])}
               for r in rows if r["id"] not in seen]
    wanted = [dict(w, new=clean_title(w["new"])) for w in wanted]
    return [w for w in wanted if w["new"] and w["new"] != w["old"] and w["paper"] not in NOT_TWINS]


def title_twins() -> dict:
    wanted = _wanted_titles()
    hashes = {w["paper"]: compute_title_hash(w["new"]) for w in wanted}
    owner: dict[str, int] = {}
    for chunk in rri._chunks(sorted(set(hashes.values()))):
        owner.update({r["title_hash"]: r["id"] for r in fetch_all(
            f"SELECT id, title_hash FROM papers WHERE title_hash IN ({_ph(chunk)})", tuple(chunk))})
    retitle, pairs = [], []
    for w in wanted:
        keep = owner.setdefault(hashes[w["paper"]], w["paper"])
        if keep == w["paper"]:
            retitle.append(w)
        else:
            pairs.append(dict(w, keep=keep))
    excluded = _excluded_papers(x for w in retitle + pairs for x in (w["paper"], w.get("keep", w["paper"])))
    before = len(retitle) + len(pairs)
    retitle = [w for w in retitle if w["paper"] not in excluded]
    pairs = [p for p in pairs if not {p["paper"], p["keep"]} & excluded]
    left_alone = before - len(retitle) - len(pairs)
    counts = rsc26._retitle("title_twins_retitled", retitle)

    ids = {x for p in pairs for x in (p["paper"], p["keep"])}
    authors, urls = _authors(ids), rsc26._urls_of_papers(ids)
    rows: dict[int, dict] = {}
    announced: dict[int, list[int]] = collections.defaultdict(list)
    for chunk in rri._chunks(sorted(ids)):
        rows.update({r["id"]: r for r in fetch_all(
            f"SELECT id, title, status, venue, year, discovered_at FROM papers WHERE id IN ({_ph(chunk)})", tuple(chunk))})
        for e in fetch_all(f"SELECT id, paper_id FROM feed_events WHERE event_type = 'new_paper' "
                           f"AND paper_id IN ({_ph(chunk)})", tuple(chunk)):
            announced[e["paper_id"]].append(e["id"])
    # Only the pages of pairs whose authors differ are read
    differ = [p for p in pairs if {a["id"] for a in authors[p["paper"]]} - {a["id"] for a in authors[p["keep"]]}]
    pages = {url: "" if _mostly_non_latin(text) else _norm_text(text) for url, text in rsc26._pages(
        {u for p in differ for x in (p["paper"], p["keep"]) for u in urls[x]}, "content")}
    page_owners: dict[str, set[int]] = collections.defaultdict(set)
    for chunk in rri._chunks(sorted({u for p in differ for u in urls[p["paper"]]}), 100):
        for r in fetch_all(f"SELECT url, researcher_id FROM researcher_urls WHERE url IN ({_ph(chunk)})", tuple(chunk)):
            page_owners[r["url"]].add(r["researcher_id"])
    todo, review = [], []
    for p in pairs:
        k, d = authors[p["keep"]], authors[p["paper"]]
        if k and d and not {a["id"] for a in k} & {a["id"] for a in d} and not any(_same_author(a, b) for a in k for b in d):
            review.append(dict(p, keep_authors=[_person(a) for a in k], dup_authors=[_person(a) for a in d]))
            continue
        kr, dr = rows[p["keep"]], rows[p["paper"]]
        entry = " . ".join(filter(None, (_entry([p["old"], p["new"], kr["title"]], pages.get(u, ""))
                                         for u in sorted(urls[p["paper"]] | urls[p["keep"]]))))
        plan = plan_authors(k, d, entry, {r for u in urls[p["paper"]] for r in page_owners.get(u, ())})
        if p["paper"] in AUTHOR_OVERRIDES:
            plan = apply_override(plan, AUTHOR_OVERRIDES[p["paper"]], k, d)
        # The title was known already: its garbled form was no new paper
        stale = announced[p["paper"]] if (announced[p["keep"]] or (
            kr["discovered_at"] and dr["discovered_at"] and kr["discovered_at"] <= dr["discovered_at"])) else []
        todo.append(dict(p, status=(dr["status"], kr["status"]), venue=(dr["venue"], kr["venue"]), stale_events=stale,
                         **{name: [_person(a) for a in people] for name, people in plan.items()},
                         evidence=entry[:1500] if plan["add"] or plan["drop_dup"] else "",
                         keep_authors=[_person(a) for a in k],
                         _plan={name: [a["id"] for a in people] for name, people in plan.items()}))

    def show(t):
        extra = "".join(f"; {label} {', '.join(t[key])}" for key, label in (
            ("add", "add"), ("drop_keep", "remove"), ("drop_dup", "leave out")) if t[key])
        return (f"{t['paper']} {t['old'][:70]!r} ({t['status'][0]}) -> {t['keep']} ({t['status'][1]}){extra}"
                + (f"; delete events {t['stale_events']}" if t["stale_events"] else ""))
    _sample("title_twins", todo, show)
    _sample("title_twins_review", review, lambda t: f"{t['paper']} {t['old'][:70]!r} / {t['keep']}: "
                                                    f"{t['dup_authors']} vs {t['keep_authors'][:6]}")

    def write(cur, t):
        for rid in t["_plan"]["drop_dup"]:
            _delete_authorship(cur, t["paper"], rid)
        for rid in t["_plan"]["drop_keep"]:
            _delete_authorship(cur, t["keep"], rid)
        if t["stale_events"]:
            _delete_tree(cur, "feed_events", t["stale_events"])
        rsc19._merge_papers(cur, t["keep"], t["paper"], None, None)
    for t in todo:
        rri._write(f"papers {t['paper']} -> {t['keep']}", lambda cur, t=t: write(cur, t))
    return {"retitled": counts["titles"], "merges": len(todo), "for_review": len(review), "left_alone": left_alone,
            **{f"authors_{k}": sum(len(t[k]) for t in todo) for k in ("add", "drop_keep", "drop_dup")}}


# ----------------------------------------------------------- wrong statuses

def journal_events() -> dict:
    events = fetch_all(
        f"""SELECT fe.id, fe.paper_id, fe.old_status, fe.new_status, fe.event_venue, p.title, p.status, p.venue
            FROM feed_events fe JOIN papers p ON p.id = fe.paper_id
            WHERE fe.event_type = 'status_change' AND fe.event_venue IS NOT NULL
              AND fe.new_status IN ({_ph(JOURNAL_STATUSES)})""", tuple(JOURNAL_STATUSES))
    # A later page may have given the paper a journal since, and a chapter in
    # a book is out, only not news from a journal: those keep their status.
    todo = [dict(e, reset=e["status"] == e["new_status"] and not is_journal_venue(e["venue"])
                 and not _EDITED_VOLUME.search(e["event_venue"]))
            for e in events if not is_journal_venue(e["event_venue"])]
    excluded = _excluded_papers(e["paper_id"] for e in todo)
    todo = [e for e in todo if e["paper_id"] not in excluded]
    _sample("journal_events", todo, lambda e: f"delete event {e['id']}, paper {e['paper_id']} {e['title'][:60]!r}: "
                                              f"{e['status']} -> {e['old_status'] if e['reset'] else 'kept'} "
                                              f"[{e['event_venue'][:90]}]")

    def write(cur, e):
        if e["reset"]:
            _set(cur, "papers", "status", e["paper_id"], e["status"], e["old_status"])
        _delete_tree(cur, "feed_events", [e["id"]])
    for e in todo:
        rri._write(f"event {e['id']}", lambda cur, e=e: write(cur, e))
    return {"events_checked": len(events), "deleted": len(todo), "statuses_reset": sum(e["reset"] for e in todo)}


def hal_talks() -> dict:
    pages = fetch_all("""SELECT ru.url, hc.raw_html FROM researcher_urls ru JOIN html_content hc ON hc.url_id = ru.id
                         WHERE ru.url LIKE '%%cv.hal.science/%%'""")
    todo, kept = [], 0
    for page in pages:
        papers = fetch_all(
            f"""SELECT p.id, p.title, p.status, p.venue, (SELECT COUNT(*) FROM paper_urls x WHERE x.paper_id = p.id) AS pages,
                       (SELECT COUNT(*) FROM feed_events f WHERE f.paper_id = p.id) AS events
                FROM paper_urls pu JOIN papers p ON p.id = pu.paper_id
                WHERE pu.url = %s AND p.doi IS NULL AND p.status IN ({_ph(JOURNAL_STATUSES)})""",
            (page["url"], *JOURNAL_STATUSES))
        for old, new in zip(papers, demote_hal_talks(papers, page["raw_html"], page["url"])):
            if new["status"] == old["status"]:
                continue
            if old["pages"] > 1:    # another page may give it a journal
                kept += 1
                continue
            todo.append(dict(old, url=page["url"]))
    excluded = _excluded_papers(t["id"] for t in todo)
    todo = [t for t in todo if t["id"] not in excluded]
    _sample("hal_talks", todo, lambda t: f"paper {t['id']} {t['title'][:70]!r}: {t['status']} ({(t['venue'] or '')[:60]}) "
                                         f"-> working_paper [{t['url']}]")

    def write(cur, t):
        _set(cur, "papers", "status", t["id"], t["status"], "working_paper")
        if t["venue"]:
            _set(cur, "papers", "venue", t["id"], t["venue"], None)
    for t in todo:
        rri._write(f"talk {t['id']}", lambda cur, t=t: write(cur, t))
    return {"pages": len(pages), "talks": len(todo), "kept_listed_elsewhere": kept,
            "with_events": sum(1 for t in todo if t["events"])}


def rename_authors() -> dict:
    rows = fetch_all(f"SELECT id, first_name, last_name FROM researchers WHERE id IN ({_ph(AUTHOR_RENAMES)})",
                     tuple(AUTHOR_RENAMES))
    todo = [r for r in rows if r["id"] not in EXCLUDED_RESEARCHERS
            and (r["first_name"], r["last_name"]) == AUTHOR_RENAMES[r["id"]][0]]
    _sample("rename_authors", todo, lambda r: f"{r['id']}: {r['first_name']} {r['last_name']} -> "
                                              f"{' '.join(AUTHOR_RENAMES[r['id']][1])}")

    def write(cur, r):
        for col, new in zip(("first_name", "last_name"), AUTHOR_RENAMES[r["id"]][1]):
            if r[col] != new:
                _set(cur, "researchers", col, r["id"], r[col], new)
    for r in todo:
        rri._write(f"researcher {r['id']}", lambda cur, r=r: write(cur, r))
    return {"renamed": len(todo)}


# paper_fields first: a merge takes the higher of the two statuses.
STEP_ORDER = [paper_fields, title_twins, journal_events, hal_talks, rename_authors]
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
    if args.undo:
        counts = rri.undo(args.undo)
        log.info("  %s", counts)
        return {"undo": counts}
    requested = [s.strip() for s in (args.steps or ",".join(STEPS)).split(",") if s.strip()]
    unknown = [s for s in requested if s not in STEPS]
    if unknown:
        parser.error(f"unknown steps: {unknown}")
    if rri.APPLY:
        if not args.backup:
            parser.error("--apply requires --backup PATH")
        if Path(args.backup).exists():
            parser.error(f"{args.backup} exists: use a new backup file per run")
        rri.BACKUP = rri.Backup(args.backup)
    mode = "APPLY" if rri.APPLY else "DRY RUN"
    log.info("=== repair_spot_check_20261227 (%s) %s ===", mode, datetime.now().isoformat(timespec="seconds"))
    summary = {}
    for fn in STEP_ORDER:
        if fn.__name__ not in requested:
            continue
        log.info("\n--- %s ---", fn.__name__)
        started = time.time()
        rri.CURRENT_STEP = fn.__name__
        summary[fn.__name__] = fn()
        log.info("  %s  (%.0fs)", summary[fn.__name__], time.time() - started)
    log.info("\n=== summary (%s) ===", mode)
    for name, counts in summary.items():
        log.info("  %-16s %s", name, counts)
    if args.report:
        Path(args.report).write_text(json.dumps({"mode": mode, "summary": summary, "actions": REPORT}, indent=1, default=str))
    return summary


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    main()
