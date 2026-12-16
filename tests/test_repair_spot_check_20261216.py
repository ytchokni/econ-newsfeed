"""Decisions of scripts/repair_spot_check_20261216.py."""
import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))
_spec = importlib.util.spec_from_file_location("repair_spot_check_20261216", _SCRIPTS / "repair_spot_check_20261216.py")
repair = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(repair)


def _r(rid, first, last, tracked=False):
    return {"id": rid, "first_name": first, "last_name": last, "tracked": tracked, "hidden": False}


@pytest.mark.parametrize("a, b, drop, why", [
    (_r(22175, "Claudia Williamson", "Kramer", True), _r(33620, "Claudia C.", "Williamson"), 33620, "untracked"),
    (_r(108249, "C.", "Gibbs"), _r(80843, "Chris", "Gibbs"), 108249, "initials"),
    (_r(88525, "M", "Carrillo"), _r(210457, "Mario", "Carillo"), 88525, "initials"),
    (_r(160401, "C.", "Yalç¼¶n"), _r(123475, "Cihan", "Yalçın"), 160401, "initials"),
    (_r(1, "Teresa", "Hötten"), _r(2, "Teresa", "H&uuml;tten"), 2, "garbled"),
])
def test_drop_side_picks_the_less_specific_record(a, b, drop, why):
    chosen, reason = repair._drop_side(a, b)
    assert chosen["id"] == drop and why in reason


@pytest.mark.parametrize("a, b", [
    (_r(1, "Jane", "Doe", True), _r(2, "Jane", "Doe", True)),   # two tracked records
    (_r(1, "Mario", "Carillo"), _r(2, "Mario", "Carrillo")),     # neither less specific
])
def test_drop_side_leaves_unclear_pairs_for_review(a, b):
    assert repair._drop_side(a, b) is None


@pytest.mark.parametrize("given, looks, sure", [
    ("Ks", True, True), ("D R", True, True), ("Ac", True, False), ("M", True, False),
    ("Ed", False, False), ("Michael", False, False), ("Nancy N.", False, False),
])
def test_stored_vancouver_initials(given, looks, sure):
    assert repair._stored_vancouver(given) == (looks, sure)


def test_media_items_never_applies_without_reviewed_event_ids(monkeypatch):
    rows = {"pages": [{"url_id": 1, "url": "u"}],
            "events": [{"id": 17814, "paper_id": 576075, "title": "Saab vänder sig till startups", "pages": 1}]}
    calls = iter([rows["pages"], rows["events"], [{"raw_html": "<h3>Publikationer</h3><h3>Media</h3>"
                                                   "<p>Saab vänder sig till startups</p>"}]])
    monkeypatch.setattr(repair, "fetch_all", lambda *a, **k: next(calls))
    writes = []
    monkeypatch.setattr(repair.rri, "_write", lambda label, fn: writes.append(label) or True)
    monkeypatch.setattr(repair.rri, "APPLY", True)
    monkeypatch.setattr(repair, "MEDIA_EVENT_IDS", set())
    result = repair.media_items()
    assert result["events"] == 1 and result["allowed"] == 0 and writes == []
