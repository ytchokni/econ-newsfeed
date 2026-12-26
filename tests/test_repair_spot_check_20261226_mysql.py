"""scripts/repair_spot_check_20261226.py against a real MySQL: a dry run writes
nothing, --apply repairs the seeded rows, --undo puts every one of them back.

Runs when TEST_MYSQL_HOST is set (CI starts a mysql:8.0.40 service); locally:

    docker run -d --rm --name econ-sql-test -e MYSQL_ROOT_PASSWORD=test \\
        -p 3307:3306 mysql:8.0.40
    TEST_MYSQL_HOST=127.0.0.1 TEST_MYSQL_PORT=3307 poetry run pytest tests/test_repair_spot_check_20261226_mysql.py
"""
import sys
import zlib
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tests.test_title_rename_collision_mysql import _exec, _q, _researcher, db  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import repair_researcher_identity as rri  # noqa: E402
import repair_spot_check_20261226 as repair  # noqa: E402

TABLES = ("researchers", "researcher_urls", "papers", "paper_urls", "authorship", "feed_events")
NOW = datetime.now().replace(microsecond=0) - timedelta(hours=13)


@pytest.fixture(autouse=True)
def _restore_state():
    keep = (rri.APPLY, rri.BACKUP, rri.CURRENT_STEP)
    yield
    rri.APPLY, rri.BACKUP, rri.CURRENT_STEP = keep


def _state() -> dict:
    return {t: _q(f"SELECT * FROM `{t}` ORDER BY id") for t in TABLES}


def _url(rid, url, html="", text="", active=1, reason=None) -> int:
    uid = _exec("INSERT INTO researcher_urls (researcher_id, page_type, url, is_active, deactivation_reason) "
                "VALUES (%s, 'HOME', %s, %s, %s)", (rid, url, active, reason))
    if html:
        _exec("INSERT INTO html_content (url_id, researcher_id, content, content_hash, raw_html, timestamp) "
              "VALUES (%s, %s, %s, 'h', %s, %s)", (uid, rid, text, html, NOW))
    return uid


def _paper(title, url, authors, paper_id=None, status="working_paper", venue=None) -> int:
    from backend.database.papers import compute_title_hash
    pid = _exec("INSERT INTO papers (id, title, title_hash, source_url, status, venue, discovered_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (paper_id, title, compute_title_hash(title), url, status, venue, NOW))
    _exec("INSERT INTO paper_urls (paper_id, url, discovered_at) VALUES (%s, %s, %s)", (pid, url, NOW))
    for order, rid in enumerate(authors, 1):
        _exec("INSERT INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, %s)",
              (rid, pid, order))
    return pid


def _event(paper, kind="new_paper", url=None, old=None, new=None, at=NOW) -> int:
    return _exec("INSERT INTO feed_events (paper_id, event_type, event_source_url, old_status, new_status, created_at) "
                 "VALUES (%s, %s, %s, %s, %s, %s)", (paper, kind, url, old, new, at))


def test_dry_run_apply_and_undo(db, tmp_path, monkeypatch):  # noqa: F811
    site = "https://brenthickman.example/research"
    brent, brian = _researcher("Brent", "Hickman"), _researcher("Brian", "Hickman")
    ann = _researcher("Ann", "Other")
    title = "Peer Effects of Large E lections in the United States"
    text = ("Brent Hickman Research Peer Effects of Large E lections in the United States with Ann Other "
            "and further text about teaching, students and seminars. " * 5)
    html = ("<h1>Brent Hickman</h1><p>Peer Effects of Large E<span>lections in the United States</span>"
            " with Ann Other</p>")
    _url(brent, site, html, text)
    hickman = _paper(title, site, [brian, ann])
    # Words for the vocabulary: "elections" is a word, "e" is not
    for i in range(3):
        _paper(f"Elections and Turnout Number {i} in Panel Data", "https://other.example", [ann])

    twitter = _url(ann, "https://twitter.com/annother", active=0, reason="consecutive_failures")

    # A new record for a namesake's papers; the rest of the record is merged and renamed
    chan, marc = _researcher("K.", "Chan"), _researcher("Marc", "Chan")
    his = _paper("Welfare Dynamics and Work Incentives", "https://chan.example", [chan, marc])
    other = _paper("Threshold Autoregressive Models of Animal Populations", "https://ks.example", [ann, chan])
    monkeypatch.setattr(repair, "NAMESAKES", [(chan, "K.", "Chan", (other,))])
    monkeypatch.setattr(repair, "RESEARCHER_MERGES", [(chan, marc, "Chan", "Chan")])
    monkeypatch.setattr(repair, "RESEARCHER_RENAMES", {chan: ("K.", "Chan", "Marc K.", "Chan")})

    # A paper the page listed, dropped and listed again
    relist = "https://relist.example/"
    uid = _url(ann, relist)
    for days, body in ((20, "Ann Other. Pension Replacement Rates in the Long Run (2024)."),
                       (2, "Ann Other. Opening hours of the office on Monday.")):
        _exec("INSERT INTO html_snapshots (url_id, text_content_hash, raw_html_hash, raw_html_compressed, "
              "text_compressed, snapshot_at) VALUES (%s, %s, 'r', '', %s, %s)",
              (uid, f"v{days}", zlib.compress(body.encode()), NOW - timedelta(days=days)))
    columns = _paper("Pension Replacement Rates in the Long Run", relist, [ann])
    event = _event(columns, url=relist)
    fresh = _paper("An Entirely New Study of Pension Funds", relist, [ann])
    fresh_event = _event(fresh, url=relist)
    # Found before old page versions were trimmed; the second entry's paper differs
    trade = _paper("Trade Unions and Regional Wages", relist, [ann])
    listed = _event(trade, url=relist)
    monkeypatch.setattr(repair, "RELISTED_EVENTS", {listed: trade, fresh_event: fresh + 1000})

    policy = _paper("Policy - 2014 Reforming Local Taxes in France", "https://p.example", [ann])
    column = _paper("A Newspaper Column", relist, [ann])
    _event(column, url=relist)
    monkeypatch.setattr(repair, "NON_PAPERS", [column])
    moved = _url(ann, "https://old.example/")
    monkeypatch.setattr(repair, "MOVED_PAGES", [(moved, ann, "https://new.example/")])

    # Vicky Fouka: a formal-name twin with the OpenAlex ID, an invented first
    # name and a run-together record
    vicky, vasiliki, anastasia = (_researcher(f, "Fouka") for f in ("Vicky", "Vasiliki", "Anastasia"))
    dinas, glued = _researcher("Elias", "Dinas"), _researcher("Vasiliki Fouka", "Elias Dinas")
    _exec("UPDATE researchers SET openalex_author_id = 'A5045475903' WHERE id = %s", (vasiliki,))
    _url(vicky, "https://vfouka.example/")
    hers = _paper("Recognition of Collective Victimhood", "https://vfouka.example/", [vicky, anastasia, dinas, glued])
    monkeypatch.setattr(repair, "FOUKA", (vicky, (vasiliki, anastasia), (glued,)))

    # Three names of one paper read surname first
    straight = [_researcher(f, l) for f, l in (("Balazs", "Aczel"), ("Barnabas", "Szaszi"), ("Marton", "Kovacs"))]
    turned = [_researcher(l, f) for f, l in (("Balazs", "Aczel"), ("Barnabas", "Szaszi"), ("Marton", "Kovacs"))]
    many = _paper("Investigating the Robustness of Findings", "https://many.example", [*straight, *turned])

    # One article under two titles, one dated by its preprint
    journal = "Oxford Bulletin of Economics and Statistics"
    short = _paper("Inequality of Opportunity in Wealth : Levels, Trends, and Drivers", "https://k.example/research",
                   [ann, dinas], status="published", venue=journal)
    long_ = _paper("Inequality of Opportunity in Wealth: Levels, Trends and Drivers in Germany", "https://k.example/home",
                   [ann], status="published", venue="Oxford Bulletin of Economics & Statistics")
    _exec("UPDATE papers SET year = '2023', doi = '10.2139/ssrn.4593753' WHERE id = %s", (short,))
    _exec("UPDATE papers SET year = '2026', doi = '10.1111/obes.70112' WHERE id = %s", (long_,))
    accepted = _paper("De-routinization of Jobs and the Distribution of Earnings", "https://l.example", [ann],
                      status="accepted", venue=journal)
    _exec("UPDATE papers SET year = '2024', doi = '10.2139/ssrn.4811511' WHERE id = %s", (accepted,))
    _exec("INSERT INTO paper_snapshots (paper_id, status, venue, scraped_at, content_hash) "
          "VALUES (%s, 'accepted', %s, %s, 'h')", (accepted, journal, NOW))

    # An institute's list: the tracked researcher was put on a colleague's paper
    institute, rupayan = "https://institute.example/publications", _researcher("Rupayan", "Pal")
    shared = _url(rupayan, institute)
    colleague = _paper("Trade Policy in a Colleague's Paper", institute, [ann])
    _exec("INSERT INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, 0)", (rupayan, colleague))
    monkeypatch.setattr(repair, "NON_PERSONAL_URLS", {shared: rupayan})

    before = _state()
    repair.main([])
    assert _state() == before, "a dry run writes nothing"

    backup = str(tmp_path / "all.jsonl")
    summary = repair.main(["--apply", "--backup", backup, "--report", str(tmp_path / "r.json")])
    after = _state()
    people = {r["id"]: f"{r['first_name']} {r['last_name']}" for r in after["researchers"]}
    papers = {p["id"]: p for p in after["papers"]}
    authors = {(a["publication_id"], a["researcher_id"]) for a in after["authorship"]}
    urls = {u["url"]: u for u in after["researcher_urls"]}
    events = {e["id"] for e in after["feed_events"]}

    assert brian not in people and (hickman, brent) in authors
    assert papers[hickman]["title"] == "Peer Effects of Large Elections in the United States"
    assert papers[policy]["title"] == "Reforming Local Taxes in France"
    assert people[chan] == "Marc K. Chan" and marc not in people and (his, chan) in authors
    new = next(i for i, n in people.items() if n == "K. Chan")
    assert (other, new) in authors and (other, chan) not in authors
    assert not {event, listed} & events and fresh_event in events
    assert column not in papers
    assert (colleague, ann) in authors and (colleague, rupayan) not in authors
    assert urls["https://twitter.com/annother"]["deactivation_reason"] == "not_personal_page"
    assert urls["https://twitter.com/annother"]["id"] == twitter
    assert urls["https://old.example/"]["is_active"] == 0 and urls["https://new.example/"]["researcher_id"] == ann
    assert summary["relisted_events"]["deleted"] == 2
    assert not {vasiliki, anastasia} & set(people)
    assert {r for p, r in authors if p == hers} == {vicky, dinas}
    assert next(r for r in after["researchers"] if r["id"] == vicky)["openalex_author_id"] == "A5045475903"
    assert {r for p, r in authors if p == many} == set(straight)
    assert short not in papers and papers[long_]["year"] == "2026" and (long_, dinas) in authors
    assert papers[long_]["doi"] == "10.1111/obes.70112"
    assert papers[accepted]["year"] is None

    repair.main(["--undo", backup, "--apply"])
    assert _state() == before


def test_reviewed_tables_leave_excluded_records_alone():
    excluded = {23392, 41349, 41598}
    merged = {i for keep, dup, *_ in repair.RESEARCHER_MERGES for i in (keep, dup)}
    assert not excluded & (merged | set(repair.RESEARCHER_RENAMES))
    dups = [dup for _, dup, *_ in repair.RESEARCHER_MERGES]
    assert len(dups) == len(set(dups)) and not set(dups) & {k for k, *_ in repair.RESEARCHER_MERGES}
    assert not set(dups) & set(repair.RESEARCHER_RENAMES), "a merged record is gone: rename the kept one"
