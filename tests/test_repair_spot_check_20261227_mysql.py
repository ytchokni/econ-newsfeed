"""scripts/repair_spot_check_20261227.py against a real MySQL: a dry run writes
nothing, --apply repairs the seeded rows, --undo puts every one of them back.

Runs when TEST_MYSQL_HOST is set, see test_repair_spot_check_20261226_mysql.py.
"""
import sys
import zlib
from datetime import timedelta
from pathlib import Path

import pytest

from tests.test_repair_spot_check_20261226_mysql import NOW, _event, _paper, _state, _url
from tests.test_title_rename_collision_mysql import _exec, _researcher, db  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import repair_researcher_identity as rri  # noqa: E402
import repair_spot_check_20261227 as repair  # noqa: E402

VENUE = "European Parliament, Economic Governance and EMU Scrutiny Unit (EGOV), Study"


@pytest.fixture(autouse=True)
def _restore_state():
    keep = (rri.APPLY, rri.BACKUP, rri.CURRENT_STEP)
    yield
    rri.APPLY, rri.BACKUP, rri.CURRENT_STEP = keep


def test_dry_run_apply_and_undo(db, tmp_path, monkeypatch):  # noqa: F811
    ernst, kaishu, keyu = (_researcher(*n) for n in (("Ernst", "Fehr"), ("Kaishu", "Wu"), ("Keyu", "Wu")))
    kruger = _researcher("L.", "Krûger")
    site = "https://keyuwu.example/research"
    # The page cut the word; "e" is in thousands of titles and still counts as a scrap
    split = "Risk Attitudes and Large E lections"
    uid = _url(keyu, site, "<p>Risk Attitudes and Large E<span>lections</span>, with Ernst Fehr</p>",
         f"Keyu Wu Research {split} with Ernst Fehr. " + "Teaching, students and seminars in economics. " * 6)
    dup = _paper(split, site, [keyu, ernst], status="published", venue="Econometrica")
    keep = _paper("Risk Attitudes and Large Elections", "https://fehr.example", [ernst, kaishu])
    # The new_paper trigger asks for a page with a baseline
    for days in (20, 10):
        _exec("INSERT INTO html_snapshots (url_id, text_content_hash, raw_html_hash, raw_html_compressed, "
              "text_compressed, snapshot_at) VALUES (%s, %s, 'r', '', %s, %s)",
              (uid, f"v{days}", zlib.compress(b"Keyu Wu"), NOW - timedelta(days=days)))
    first, second = _event(keep, url=site), _event(dup, url=site)
    for i in range(3):
        _paper(f"Elections and Turnout Number {i} in Panel Data", "https://other.example", [ernst])

    label = _paper("Key Insights | Letting the Elephant Dance in India", "https://csep.example", [ernst], status="published")
    piece = _paper("Letting the Elephant Dance in India", "https://csep.example", [ernst])
    alone = _paper("Policy - 2013 Reforming Local Taxes in France", "https://p.example", [ernst])
    # One title, two books: for review
    other = _paper("Policy - 2012 Handbook of Defense Economics", "https://a.example", [kruger])
    book = _paper("Handbook of Defense Economics", "https://b.example", [ernst])

    study = _paper("Fiscal Implications of Defence Spending", "https://w.example", [ernst], status="published", venue=VENUE)
    event = _event(study, "status_change", old="working_paper", new="published")
    _exec("UPDATE feed_events SET event_venue = %s WHERE id = %s", (VENUE, event))

    volume = "In Claire Bowen (ed.). Data Privacy Protection"
    chapter = _paper("Estimating Models with Private Data", "https://w.example", [ernst], status="published", venue=volume)
    chapter_event = _event(chapter, "status_change", old="working_paper", new="published")
    _exec("UPDATE feed_events SET event_venue = %s WHERE id = %s", (volume, chapter_event))

    hal = "https://cv.hal.science/ernst-fehr"
    _url(ernst, hal, '<div id="COMM"><h3>What do people value in lakes?</h3></div>', "What do people value in lakes?")
    talk = _paper("What do people value in lakes?", hal, [ernst], status="published", venue="European Society (ESEE)")

    monkeypatch.setattr(repair, "PAPER_FIELDS", {label: {"status": ("published", "working_paper")},
                                                 book: {"venue": ("Not what is stored", None)}})
    monkeypatch.setattr(repair, "AUTHOR_RENAMES", {kruger: (("L.", "Krûger"), ("L.", "Kruger"))})

    before = _state()
    planned = repair.main([])
    assert _state() == before, "a dry run writes nothing"
    assert planned["title_twins"] == {"retitled": 1, "merges": 2, "for_review": 1,
                                      "authors_add": 1, "authors_drop_keep": 1, "authors_drop_dup": 0}

    backup = str(tmp_path / "all.jsonl")
    done = repair.main(["--apply", "--backup", backup])
    after = _state()
    assert done == planned
    papers = {p["id"]: p for p in after["papers"]}
    authors = {(a["publication_id"], a["researcher_id"]) for a in after["authorship"]}
    events = {e["id"] for e in after["feed_events"]}
    assert dup not in papers and (papers[keep]["status"], papers[keep]["venue"]) == ("published", "Econometrica")
    assert {r for p, r in authors if p == keep} == {ernst, keyu}
    assert first in events and second not in events
    assert label not in papers and papers[piece]["status"] == "working_paper"
    assert papers[alone]["title"] == "Reforming Local Taxes in France"
    assert {other, book} <= set(papers)
    assert event not in events and papers[study]["status"] == "working_paper"
    assert chapter_event not in events and papers[chapter]["status"] == "published"
    assert (papers[talk]["status"], papers[talk]["venue"]) == ("working_paper", None)
    assert next(r["last_name"] for r in after["researchers"] if r["id"] == kruger) == "Kruger"

    repair.main(["--undo", backup, "--apply"])
    assert _state() == before


def test_excluded_records_are_not_named():
    assert not {23392, 41349, 41598} & set(repair.AUTHOR_RENAMES)
