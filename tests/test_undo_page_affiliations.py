"""Undo of homepage affiliation changes (scripts/undo_page_affiliations.py)."""
import importlib.util
from datetime import datetime
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "undo_page_affiliations", Path(__file__).resolve().parent.parent / "scripts" / "undo_page_affiliations.py")
undo = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(undo)


def _row(**kw):
    row = {"id": 5, "researcher_id": 7, "previous_affiliation": "University of Pittsburgh",
           "new_affiliation": "Johns Hopkins University", "previous_position": None,
           "new_position": "Assistant Professor", "changed_at": datetime(2026, 12, 20),
           "affiliation": "Johns Hopkins University", "position": "Assistant Professor",
           "description": "Bio."}
    row.update(kw)
    return row


def test_restores_both_while_unchanged():
    assert undo.plan(_row()) == {"action": "restore", "affiliation": "University of Pittsburgh",
                                 "position": None}


def test_a_later_edit_is_never_overwritten():
    step = undo.plan(_row(affiliation="MIT"))
    assert step == {"action": "restore", "affiliation": "MIT", "position": None}
    assert undo.plan(_row(affiliation="MIT", position="Professor"))["action"] == "drifted"


def test_a_filled_affiliation_goes_back_to_empty():
    assert undo.plan(_row(previous_affiliation=None))["affiliation"] is None


@pytest.fixture
def db(monkeypatch):
    state = {"rows": [_row()], "snaps": [], "updates": [], "queries": []}

    def fake_fetch_all(sql, params):
        state["queries"].append((sql, params))
        return state["rows"]
    monkeypatch.setattr(undo, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(undo, "append_researcher_snapshot",
                        lambda *a, **k: state["snaps"].append((a, k)))
    monkeypatch.setattr(undo, "execute_query", lambda sql, params: state["updates"].append((sql, params)))
    return state


def test_dry_run_writes_nothing(db):
    counts = undo.run(apply=False, out=lambda line: None)
    assert counts["restore"] == 1 and not db["snaps"] and not db["updates"]


def test_apply_goes_through_the_snapshot_and_marks_the_row(db):
    counts = undo.run(apply=True, out=lambda line: None)
    assert counts["restored"] == 1
    assert db["snaps"] == [((7, None, "University of Pittsburgh", "Bio."), {"source_url": None})]
    sql, params = db["updates"][0]
    assert "SET undone_at" in sql and params[1:] == ("restored", 5)


def test_drifted_rows_are_left_but_closed(db):
    db["rows"] = [_row(affiliation="MIT", position="Professor")]
    counts = undo.run(apply=True, out=lambda line: None)
    assert counts == {"drifted": 1} and not db["snaps"]
    sql, params = db["updates"][0]
    assert "undo_outcome" in sql and params[1:] == ("drifted", 5)  # older changes are reachable next run


def test_dry_run_closes_nothing(db):
    db["rows"] = [_row(affiliation="MIT", position="Professor")]
    undo.run(apply=False, out=lambda line: None)
    assert not db["updates"]


def test_filters_reach_the_query(db):
    undo.run(apply=False, since=datetime(2026, 12, 20), ids=[7, 8], out=lambda line: None)
    sql, params = db["queries"][0]
    assert "c.changed_at >= %s" in sql and "c.researcher_id IN (%s, %s)" in sql
    assert params == (datetime(2026, 12, 20), 7, 8)
    assert "c.undone_at IS NULL" in sql and "MAX(c2.id)" in sql
