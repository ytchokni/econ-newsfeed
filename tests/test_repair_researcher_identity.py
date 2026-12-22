"""Dry-run planning of scripts/repair_researcher_identity.py (no database)."""
import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "repair_researcher_identity.py"
_spec = importlib.util.spec_from_file_location("repair_researcher_identity", _SCRIPT)
repair = importlib.util.module_from_spec(_spec)
sys.modules["repair_researcher_identity"] = repair
_spec.loader.exec_module(repair)


@pytest.fixture(autouse=True)
def dry_run(monkeypatch):
    monkeypatch.setattr(repair, "APPLY", False)
    repair.REPORT.clear()
    yield


def _fake_fetch(monkeypatch, routes):
    """routes: list of (substring, rows-or-callable); first match wins."""
    def fetch_all(sql, params=None):
        for needle, rows in routes:
            if needle in sql:
                return rows(sql, params) if callable(rows) else rows
        raise AssertionError(f"unexpected query: {sql[:120]}")
    monkeypatch.setattr(repair, "fetch_all", fetch_all)


def _rec(rid, first, last, oa="A1", urls=0, pubs=1, follows=0):
    return {"id": rid, "first_name": first, "last_name": last, "openalex_author_id": oa,
            "n_urls": urls, "n_pubs": pubs, "n_follows": follows}


GARIN_GROUP = [
    _rec(9583, "Andrew", "Garin", "A5", urls=2, pubs=22),
    _rec(42608, "Andy", "Garin", "A5", pubs=16, follows=1),
    _rec(7869, "Marcel", "Fafchamps", "A6", urls=7, pubs=128),
    _rec(29938, "Quinn", "Fafchamps", "A6"),
]


def test_merge_openalex_twins_plans_only_agreeing_names(monkeypatch):
    _fake_fetch(monkeypatch, [("GROUP BY openalex_author_id HAVING", GARIN_GROUP)])
    counts = repair.merge_openalex_twins()
    assert counts["clusters"] == 1 and counts["records_merged"] == 1
    assert counts["authorships_moved"] == 16 and counts["follows_moved"] == 1
    assert counts["applied"] == 0
    assert repair.REPORT["merge_openalex_twins"] == [
        {"keep": 9583, "name": "Andrew Garin", "merge": [{"id": 42608, "name": "Andy Garin"}]}]


def test_clear_conflicting_ids_keeps_the_person_openalex_names(monkeypatch):
    _fake_fetch(monkeypatch, [
        ("GROUP BY openalex_author_id HAVING", GARIN_GROUP),
        ("FROM openalex_coauthors", [{"openalex_author_id": "A6", "display_name": "Marcel Fafchamps"},
                                     {"openalex_author_id": "A5", "display_name": "Andrew Garin"}]),
    ])
    counts = repair.clear_conflicting_openalex_ids()
    assert counts["ids_resolved"] == 1 and counts["records_cleared"] == 1
    assert repair.REPORT["clear_conflicting_openalex_ids"][0]["clear"] == [
        {"id": 29938, "name": "Quinn Fafchamps"}]


def test_clear_conflicting_ids_prefers_full_name_over_initials(monkeypatch):
    group = [_rec(1, "David", "Powell", "A7"), _rec(2, "Daniel", "Powell", "A7"), _rec(3, "D.", "Powell", "A7")]
    _fake_fetch(monkeypatch, [
        ("GROUP BY openalex_author_id HAVING", group),
        ("FROM openalex_coauthors", [{"openalex_author_id": "A7", "display_name": "Daniel Powell"}]),
    ])
    repair.clear_conflicting_openalex_ids()
    cleared = {r["id"] for r in repair.REPORT["clear_conflicting_openalex_ids"][0]["clear"]}
    assert cleared == {1, 3}


def test_merge_shared_url_twins(monkeypatch):
    url = "https://econweb.ucsd.edu/~gdahl/research.html"
    _fake_fetch(monkeypatch, [
        ("HAVING COUNT(DISTINCT researcher_id) > 1) s", [
            {"url": url, "id": 24, "first_name": "Gordon B.", "last_name": "Dahl"},
            {"url": url, "id": 17140, "first_name": "Gordon B.", "last_name": "Dahl"},
            {"url": "http://www.stanford.edu/research", "id": 5655, "first_name": "Ran", "last_name": "Abramitzky"},
            {"url": "http://www.stanford.edu/research", "id": 18349, "first_name": "Nicholas", "last_name": "Bloom"},
        ]),
        ("FROM researchers r WHERE r.id IN", [_rec(24, "Gordon B.", "Dahl", None, urls=2, pubs=72),
                                              _rec(17140, "Gordon B.", "Dahl", None, urls=2, pubs=0)]),
    ])
    counts = repair.merge_shared_url_twins()
    assert counts["records_merged"] == 1
    assert repair.REPORT["merge_shared_url_twins"][0]["keep"] == 24


def test_route_page_papers_moves_stub_authorship_to_owner(monkeypatch):
    """Dora L. Costa 16478; all 50 papers of her page sit on stub "Dora Costa" 67804."""
    pairs = [{"owner_id": 16478, "paper_id": p, "owner_order": None} for p in (319495, 319496)]
    authors = [
        {"publication_id": 319495, "researcher_id": 67804, "author_order": 1, "first_name": "Dora",
         "last_name": "Costa", "openalex_author_id": None, "tracked": 0},
        {"publication_id": 319495, "researcher_id": 129563, "author_order": 2, "first_name": "Ziqi",
         "last_name": "Zhao", "openalex_author_id": None, "tracked": 0},
        {"publication_id": 319496, "researcher_id": 67804, "author_order": 1, "first_name": "Dora",
         "last_name": "Costa", "openalex_author_id": None, "tracked": 0},
    ]

    def weights(sql, params):
        rows = {16478: _rec(16478, "Dora L.", "Costa", None, urls=1, pubs=2),
                67804: _rec(67804, "Dora", "Costa", None, pubs=2)}
        return [rows[i] for i in params if i in rows]
    _fake_fetch(monkeypatch, [
        ("FROM paper_urls pu", pairs),
        ("FROM authorship a JOIN researchers r", authors),
        ("FROM researchers r WHERE r.id IN", weights),
    ])
    counts = repair.route_page_papers_to_owner()
    assert counts["authorships_moved"] == 2 and counts["papers"] == 2
    assert counts["stubs_merged"] == 1  # the stub had no other papers
    assert repair.REPORT["route_page_papers_to_owner"] == [
        {"owner": 16478, "moves": [{"paper": 319495, "from": 67804}, {"paper": 319496, "from": 67804}]}]


def test_route_page_papers_skips_tracked_namesakes_and_conflicting_ids(monkeypatch):
    pairs = [{"owner_id": 1, "paper_id": 10, "owner_order": 0}, {"owner_id": 1, "paper_id": 11, "owner_order": None}]
    authors = [
        {"publication_id": 10, "researcher_id": 2, "author_order": 1, "first_name": "J.",
         "last_name": "Smith", "openalex_author_id": None, "tracked": 1},
        {"publication_id": 11, "researcher_id": 3, "author_order": 1, "first_name": "Jane",
         "last_name": "Smith", "openalex_author_id": "A2", "tracked": 0},
    ]
    _fake_fetch(monkeypatch, [
        ("FROM paper_urls pu", pairs),
        ("FROM authorship a JOIN researchers r", authors),
        ("FROM researchers r WHERE r.id IN",
         lambda sql, params: [_rec(1, "Jane Q.", "Smith", "A1", urls=1)] if 1 in params else []),
    ])
    counts = repair.route_page_papers_to_owner()
    assert counts["authorships_moved"] == 0
    assert counts["skipped_other_tracked_researcher"] == 1
    assert counts["skipped_conflicting_openalex_id"] == 1


def test_main_rejects_unknown_step():
    with pytest.raises(SystemExit):
        repair.main(["--steps", "nope"])


def test_apply_requires_backup():
    with pytest.raises(SystemExit):
        repair.main(["--apply"])


def test_backup_round_trips_values_and_undo_skips_uncommitted_units(tmp_path, monkeypatch):
    import datetime
    path = tmp_path / "b.jsonl"
    bk = repair.Backup(str(path))
    when = datetime.datetime(2026, 11, 27, 14, 20, 47, 139131)
    done = bk.record("merge_openalex_twins", "a", [[["insert", "papers", [{"id": 1, "at": when, "blob": b"\x00z"}]]]])
    bk.committed(done)
    bk.record("merge_openalex_twins", "b", [[["insert", "papers", [{"id": 2}]]]])  # never committed
    assert repair.Backup(str(path)).next_id == 3

    applied = []
    monkeypatch.setattr(repair, "APPLY", True)
    monkeypatch.setattr(repair, "_write", lambda label, fn, record=True: applied.append(label) or True)
    counts = repair.undo(str(path))
    assert counts["units"] == 1 and applied == ["undo 1 a"]

    unit = repair._decode(__import__("json").loads(path.read_text().splitlines()[0]))
    row = unit["groups"][0][0][2][0]
    assert row["at"] == when and row["blob"] == b"\x00z"


def test_undo_pairs_removes_only_rows_moved_onto_survivor():
    from unittest.mock import MagicMock
    cur = MagicMock()
    cur.fetchall.return_value = []
    rows = [{"user_id": 1, "researcher_id": 42608}, {"user_id": 2, "researcher_id": 9583}]
    repair._undo_op(cur, ["pairs", "user_follows", "user_id", [9583, 42608], rows])
    deletes = [c.args[1] for c in cur.execute.call_args_list if c.args[0].startswith("DELETE")]
    assert deletes == [(9583, 1)]


def test_undo_set_keeps_values_changed_after_the_repair():
    from unittest.mock import MagicMock
    cur = MagicMock()
    cur.fetchone.side_effect = [{"v": None}, {"v": "A9"}]
    repair._undo_op(cur, ["set", "researchers", "openalex_author_id", [[1, "A6", None], [2, "A6", None]]])
    updates = [c.args[1] for c in cur.execute.call_args_list if c.args[0].startswith("UPDATE")]
    assert updates == [("A6", 1)]  # researcher 2 got a new ID since: kept


def test_undo_skips_units_that_recreate_opted_out_researchers(tmp_path, monkeypatch):
    import types
    fake = types.ModuleType("backend.database.optouts")
    fake.is_name_opted_out = lambda first, last: last == "Garin"
    fake.is_url_opted_out = lambda url: False
    monkeypatch.setitem(sys.modules, "backend.database.optouts", fake)
    path = tmp_path / "b.jsonl"
    bk = repair.Backup(str(path))
    unit = bk.record("merge_openalex_twins", "a", [[["rows", "researchers", ["id"],
                                                    [{"id": 42608, "first_name": "Andy", "last_name": "Garin"}]]]])
    bk.committed(unit)
    monkeypatch.setattr(repair, "APPLY", True)
    monkeypatch.setattr(repair, "_write", lambda *a, **k: pytest.fail("must not restore"))
    counts = repair.undo(str(path))
    assert counts["skipped_opted_out"] == 1 and counts["units"] == 0


def test_undo_filters_by_step_and_unit(tmp_path, monkeypatch):
    path = tmp_path / "b.jsonl"
    bk = repair.Backup(str(path))
    for step in ("merge_openalex_twins", "clear_conflicting_openalex_ids", "merge_openalex_twins"):
        bk.committed(bk.record(step, step, []))
    monkeypatch.setattr(repair, "APPLY", True)
    seen = []
    monkeypatch.setattr(repair, "_write", lambda label, fn, record=True: seen.append(label) or True)
    repair.undo(str(path), steps={"merge_openalex_twins"})
    assert seen == ["undo 3 merge_openalex_twins", "undo 1 merge_openalex_twins"]
    seen.clear()
    repair.undo(str(path), unit_ids=repair._parse_units("2-3"))
    assert seen == ["undo 3 merge_openalex_twins", "undo 2 clear_conflicting_openalex_ids"]


def test_strip_repeated_surnames_renames_or_merges_into_existing(monkeypatch):
    def twins(sql, params):
        return [{"id": 6330}] if params[0] == "Peter" else []
    _fake_fetch(monkeypatch, [
        ("LIKE CONCAT", [{"id": 1, "first_name": "Peter Hull", "last_name": "Hull"},
                         {"id": 2, "first_name": "Paola Conconi", "last_name": "Conconi"},
                         {"id": 3, "first_name": "Hullman", "last_name": "Hull"}]),
        ("WHERE first_name = %s", twins),
        ("FROM researchers r WHERE r.id IN",
         lambda sql, params: [_rec(6330, "Peter", "Hull", None, urls=1, pubs=40),
                              _rec(1, "Peter Hull", "Hull", None, pubs=2)]),
    ])
    counts = repair.strip_repeated_surnames()
    assert counts["renamed"] == 1 and counts["merged_into_existing"] == 1
    assert repair.REPORT["strip_repeated_surnames"] == [
        {"id": 2, "from": "Paola Conconi", "to": "Paola"},
        {"keep": 6330, "name": "Peter Hull", "merge": [{"id": 1, "name": "Peter Hull Hull"}]}]



def test_strip_repeated_surnames_leaves_conflicting_openalex_twins_for_review(monkeypatch):
    """Markus Goldstein 2614 / 168866: two OpenAlex authors behind one name."""
    _fake_fetch(monkeypatch, [
        ("LIKE CONCAT", [{"id": 168866, "first_name": "Markus Goldstein", "last_name": "Goldstein"}]),
        ("WHERE first_name = %s", [{"id": 2614}]),
        ("FROM researchers r WHERE r.id IN",
         lambda sql, params: [_rec(2614, "Markus", "Goldstein", "A1", urls=1, pubs=30),
                              _rec(168866, "Markus Goldstein", "Goldstein", "A2", pubs=1)]),
    ])
    counts = repair.strip_repeated_surnames()
    assert counts["renamed"] == 0 and counts["merged_into_existing"] == 0
    assert counts["left_for_review_conflicting_openalex_ids"] == 1
    assert "strip_repeated_surnames" not in repair.REPORT
    assert [r["id"] for r in repair.REPORT["strip_repeated_surnames_review"][0]] == [2614, 168866]


def test_strip_repeated_surnames_merges_when_only_one_side_has_an_id(monkeypatch):
    _fake_fetch(monkeypatch, [
        ("LIKE CONCAT", [{"id": 66623, "first_name": "Massimo Anelli", "last_name": "Anelli"}]),
        ("WHERE first_name = %s", [{"id": 3979}]),
        ("FROM researchers r WHERE r.id IN",
         lambda sql, params: [_rec(3979, "Massimo", "Anelli", "A1", urls=2, pubs=31),
                              _rec(66623, "Massimo Anelli", "Anelli", None, pubs=1)]),
    ])
    counts = repair.strip_repeated_surnames()
    assert counts["merged_into_existing"] == 1
    assert counts["left_for_review_conflicting_openalex_ids"] == 0


def _belot_routes(monkeypatch):
    """Prod 150529 "Michèle Belot Belot" (3 papers) outranks 162052 "Michèle Belot" (2)."""
    _fake_fetch(monkeypatch, [
        ("LIKE CONCAT", [{"id": 150529, "first_name": "Michèle Belot", "last_name": "Belot"}]),
        ("WHERE first_name = %s", [{"id": 162052}]),
        ("FROM researchers r WHERE r.id IN",
         lambda sql, params: [_rec(150529, "Michèle Belot", "Belot", None, pubs=3),
                              _rec(162052, "Michèle", "Belot", None, pubs=2)]),
    ])


def test_strip_repeated_surnames_plans_rename_of_doubled_survivor(monkeypatch):
    _belot_routes(monkeypatch)
    counts = repair.strip_repeated_surnames()
    assert counts["merged_into_existing"] == 1 and counts["survivors_renamed"] == 1
    assert repair.REPORT["strip_repeated_surnames"] == [
        {"keep": 150529, "name": "Michèle Belot Belot", "rename_to": "Michèle",
         "merge": [{"id": 162052, "name": "Michèle Belot"}]}]


def test_strip_repeated_surnames_apply_leaves_survivor_with_corrected_name(monkeypatch):
    """The surviving record must end as "Michèle Belot", not "Michèle Belot Belot"."""
    _belot_routes(monkeypatch)
    names = {150529: "Michèle Belot", 162052: "Michèle"}

    class Cursor:
        def execute(self, sql, params=()):
            self.last = None
            if sql.startswith("SELECT first_name"):
                self.last = {"first_name": names[params[0]]}
            elif sql.startswith("UPDATE researchers SET first_name"):
                fixed, rid, old = params
                if names[rid] == old:
                    names[rid] = fixed

        def fetchone(self):
            return self.last

        def close(self):
            pass

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def cursor(self, **kw):
            return Cursor()

        def commit(self):
            pass

        def rollback(self):
            pass

    merged = []
    monkeypatch.setattr(repair, "APPLY", True)
    monkeypatch.setattr(repair, "BACKUP", None)
    monkeypatch.setattr(repair, "get_connection", lambda: Conn())
    monkeypatch.setattr(repair, "_merge_with_backup",
                        lambda cur, keep, dup: (merged.append((keep, dup)), names.pop(dup)))
    counts = repair.strip_repeated_surnames()
    assert counts["applied_merges"] == 1
    assert merged == [(150529, 162052)]
    assert names == {150529: "Michèle"}


def test_strip_repeated_surnames_unions_overlapping_groups(monkeypatch):
    """600 and 602 "Ana Cozzi" Cozzi both twin 601 "Ana": one cluster, one merge unit."""
    _fake_fetch(monkeypatch, [
        ("LIKE CONCAT", [{"id": 600, "first_name": "Ana Cozzi", "last_name": "Cozzi"},
                         {"id": 602, "first_name": "Ana Cozzi", "last_name": "Cozzi"}]),
        ("WHERE first_name = %s", lambda sql, params: [{"id": 601}]),
        ("FROM researchers r WHERE r.id IN",
         lambda sql, params: [_rec(600, "Ana Cozzi", "Cozzi", None, urls=1, pubs=5),
                              _rec(601, "Ana", "Cozzi", None, pubs=2),
                              _rec(602, "Ana Cozzi", "Cozzi", None, pubs=1)]),
    ])
    counts = repair.strip_repeated_surnames()
    assert counts["renamed"] == 0 and counts["merged_into_existing"] == 2
    assert repair.REPORT["strip_repeated_surnames"] == [
        {"keep": 600, "name": "Ana Cozzi Cozzi", "rename_to": "Ana",
         "merge": [{"id": 601, "name": "Ana Cozzi"}, {"id": 602, "name": "Ana Cozzi Cozzi"}]}]


def test_strip_repeated_surnames_holds_doubled_rows_without_a_clean_twin(monkeypatch):
    """700 "Bo Li" Li (MIT) and 701 "Bo Li" Li (Tsinghua): renamed, not merged."""
    _fake_fetch(monkeypatch, [
        ("LIKE CONCAT", [{"id": 700, "first_name": "Bo Li", "last_name": "Li"},
                         {"id": 701, "first_name": "Bo Li", "last_name": "Li"}]),
        ("WHERE first_name = %s", []),
        ("FROM researchers r WHERE r.id IN",
         lambda sql, params: [_rec(700, "Bo Li", "Li", None, pubs=5),
                              _rec(701, "Bo Li", "Li", None, pubs=1)]),
    ])
    counts = repair.strip_repeated_surnames()
    assert counts["merged_into_existing"] == 0 and counts["renamed"] == 2
    assert counts["left_for_review_same_name_no_twin"] == 1
    assert repair.REPORT["strip_repeated_surnames"] == [
        {"id": 700, "from": "Bo Li", "to": "Bo"}, {"id": 701, "from": "Bo Li", "to": "Bo"}]
    assert [w["id"] for w in repair.REPORT["strip_repeated_surnames_review_same_name_no_twin"][0]] == [700, 701]


def test_strip_repeated_surnames_holds_cluster_with_several_clean_records(monkeypatch):
    """A doubled "Miklos Koren" must not pull clean 2088 and 19508 into one merge."""
    _fake_fetch(monkeypatch, [
        ("LIKE CONCAT", [{"id": 150000, "first_name": "Miklos Koren", "last_name": "Koren"}]),
        ("WHERE first_name = %s", [{"id": 2088}, {"id": 19508}]),
        ("FROM researchers r WHERE r.id IN",
         lambda sql, params: [_rec(2088, "Miklos", "Koren", None, urls=2, pubs=40),
                              _rec(19508, "Miklos", "Koren", None, pubs=3),
                              _rec(150000, "Miklos Koren", "Koren", None, pubs=1)]),
    ])
    counts = repair.strip_repeated_surnames()
    assert counts["merged_into_existing"] == 0 and counts["renamed"] == 1
    assert counts["left_for_review_several_clean_records"] == 1
    assert repair.REPORT["strip_repeated_surnames"] == [{"id": 150000, "from": "Miklos Koren", "to": "Miklos"}]
    assert [w["id"] for w in repair.REPORT["strip_repeated_surnames_review_several_clean_records"][0]] == [
        2088, 19508, 150000]


def test_merge_with_backup_raises_when_a_record_is_gone(monkeypatch):
    monkeypatch.setattr(repair, "_capture_merge", lambda cur, a, b: [])
    monkeypatch.setattr(repair, "merge_researcher_into", lambda cur, a, b: False)
    with pytest.raises(RuntimeError):
        repair._merge_with_backup(object(), 600, 601)


def test_strip_merge_rolls_back_when_survivor_changed_since_plan(monkeypatch):
    _belot_routes(monkeypatch)

    class Cursor:
        def execute(self, sql, params=()):
            assert not sql.startswith("UPDATE"), "must not write after a changed survivor"

        def fetchone(self):
            return {"first_name": "Michèle Anne Belot"}

        def close(self):
            pass

    class Conn:
        rolled_back = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def cursor(self, **kw):
            return Cursor()

        def commit(self):
            raise AssertionError("must not commit")

        def rollback(self):
            Conn.rolled_back = True

    monkeypatch.setattr(repair, "APPLY", True)
    monkeypatch.setattr(repair, "BACKUP", None)
    monkeypatch.setattr(repair, "get_connection", lambda: Conn())
    monkeypatch.setattr(repair, "_merge_with_backup", lambda *a: pytest.fail("merged"))
    counts = repair.strip_repeated_surnames()
    assert counts["applied_merges"] == 0 and Conn.rolled_back


def _null_routes(monkeypatch, nulls, existing):
    _fake_fetch(monkeypatch, [
        ("LOWER(TRIM(r.last_name))", nulls),
        ("WHERE last_name IN", lambda sql, params: [c for c in existing if c["last_name"] in params]),
        ("HAVING SUM(r.hidden = FALSE", [{"publication_id": 777}]),
    ])


def test_null_name_fix_splits_full_names_and_rejects_non_names():
    fix = repair._null_name_fix
    assert fix("A. Kovacs", "Null") == ("A.", "Kovacs")
    assert fix("Peter van der Berg", "None") == ("Peter", "van der Berg")
    assert fix("F.Gutekunst", "Null") == ("F.", "Gutekunst")
    assert fix("William A. Darity, Jr.", "Null") == ("William A.", "Darity")
    assert fix("Monitoring of Essential Health Services Team", "Null") is None
    assert fix("ISW Consult GbR", "Null") is None
    assert repair._has_initial("J.M.") and repair._has_initial("E-M.") and not repair._has_initial("S Nelson")
    assert not repair._has_initial("Dr.") and not repair._has_initial("Mendez")
    assert not repair._has_initial("McKinsey &") and not repair._has_initial("U")
    assert fix("McKinsey & Company", "Null") is None
    assert not repair._has_initial("Instituto de Estudios de la r Universidad")
    for first, last in (("Liina", "Null"), ("29 Others", "Null"), ("//", "Null"),
                        ("104482", "Null"), ("1401-1430", "Null"), ("Smith Et Al.", "Null"),
                        ("Null", "Maltby"), ("Null", "Null"), ("Jane", "Smith")):
        assert fix(first, last) is None, (first, last)


def test_repair_null_surnames_plans_merge_rename_hold_and_hide(monkeypatch):
    nulls = [_rec(1, "A. Kovacs", "Null", None),
             _rec(2, "J. Doe", "Null", None),
             _rec(3, "J. Lee", "Null", None),
             _rec(4, "29 Others", "Null", None, pubs=3),
             _rec(5, "Null", "Maltby", None),
             _rec(6, "Liina", "Null", "A9"),
             _rec(7, "J. Doe", "Null", None),
             _rec(8, "Mendez Acosta", "Null", None),
             _rec(9, "de Frahan", "Null", None)]
    existing = [{"id": 50, "first_name": "Andras", "last_name": "Kovacs"},
                {"id": 60, "first_name": "Jane", "last_name": "Lee"},
                {"id": 61, "first_name": "John", "last_name": "Lee"}]
    _null_routes(monkeypatch, nulls, existing)
    counts = repair.repair_null_surnames()
    assert counts["records"] == 9
    assert counts["merge_into_existing"] == 1      # A. Kovacs -> Andras Kovacs
    assert counts["rename"] == 1                   # J. Doe (first of two)
    assert counts["merge_into_renamed_twin"] == 1  # the second J. Doe
    assert counts["held_several_matching_records"] == 1  # J. Lee: Jane or John
    assert counts["held_no_existing_record_not_an_initial"] == 1  # Mendez Acosta
    assert counts["hide_not_a_name"] == 3          # 29 Others, Null Maltby, de Frahan
    assert counts["held_not_a_name_but_tracked"] == 1  # Liina has an OpenAlex ID
    assert counts["authorships_of_hidden"] == 5
    assert counts["papers_left_without_visible_authors"] == 1
    report = repair.REPORT["repair_null_surnames"]
    assert {"merge": 1, "name": "A. Kovacs Null", "into": 50, "into_name": "Andras Kovacs"} in report
    assert {"rename": 2, "from": "J. Doe Null", "to": "J. Doe"} in report
    assert {"merge": 7, "name": "J. Doe Null", "into": 2, "into_name": "J. Doe"} in report
    assert {"review": 8, "name": "Mendez Acosta Null", "if_full_name": "Mendez Acosta"} in report
    assert {"hide": 4, "name": "29 Others Null", "authorships": 3} in report
    assert {"papers_left_without_visible_authors": [777]} in report


def test_repair_null_surnames_prefers_an_exact_name(monkeypatch):
    nulls = [_rec(1, "Jane Lee", "Null", None)]
    existing = [{"id": 60, "first_name": "Jane", "last_name": "Lee"},
                {"id": 61, "first_name": "J.", "last_name": "Lee"}]
    _null_routes(monkeypatch, nulls, existing)
    counts = repair.repair_null_surnames()
    assert counts["merge_into_existing"] == 1
    assert repair.REPORT["repair_null_surnames"][0]["into"] == 60


def test_repair_null_surnames_apply_renames_before_merging(monkeypatch):
    nulls = [_rec(1, "Jane Kovacs", "Null", None), _rec(2, "M. Smith", "Null", None),
             _rec(3, "29 Others", "Null", None)]
    existing = [{"id": 50, "first_name": "J.", "last_name": "Kovacs"}]
    _null_routes(monkeypatch, nulls, existing)
    names = {1: ("Jane Kovacs", "Null"), 2: ("M. Smith", "Null"), 3: ("29 Others", "Null"),
             50: ("J.", "Kovacs")}
    events = []
    hidden = set()

    class Cursor:
        def execute(self, sql, params=()):
            self.last = None
            if sql.startswith("SELECT first_name, last_name"):
                n = names.get(params[0])
                self.last = {"first_name": n[0], "last_name": n[1], "hidden": 3 in hidden} if n else None
            elif sql.startswith("UPDATE researchers SET first_name"):
                names[params[2]] = (params[0], params[1])
                events.append(("rename", params[2], params[0], params[1]))
            elif sql.startswith("UPDATE researchers SET hidden"):
                hidden.add(params[0])
                events.append(("hide", params[0]))

        def fetchone(self):
            return self.last

        def close(self):
            pass

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def cursor(self, **kw):
            return Cursor()

        def commit(self):
            pass

        def rollback(self):
            pass

    monkeypatch.setattr(repair, "APPLY", True)
    monkeypatch.setattr(repair, "BACKUP", None)
    monkeypatch.setattr(repair, "get_connection", lambda: Conn())
    monkeypatch.setattr(repair, "refresh_has_top5_for", lambda ids: None)
    monkeypatch.setattr(repair, "_GROUPS", [])
    monkeypatch.setattr(repair, "_merge_with_backup",
                        lambda cur, keep, dup: events.append(("merge", keep, dup, names[dup])))
    counts = repair.repair_null_surnames()
    assert (counts["applied_merged"], counts["applied_renamed"], counts["applied_hidden"]) == (1, 1, 1)
    assert events == [("rename", 1, "Jane", "Kovacs"), ("merge", 50, 1, ("Jane", "Kovacs")),
                      ("rename", 2, "M.", "Smith"), ("hide", 3)]
    # Hidden, not deleted: --undo restores the flag from the backup.
    assert ["set", "researchers", "hidden", [[3, 0, 1]]] in [op for g in repair._GROUPS for op in g]


def test_undo_unhides_a_hidden_record():
    from unittest.mock import MagicMock
    cur = MagicMock()
    cur.fetchone.side_effect = [{"v": 1}]
    repair._undo_op(cur, ["set", "researchers", "hidden", [[3, 0, 1]]])
    updates = [c.args for c in cur.execute.call_args_list if c.args[0].startswith("UPDATE")]
    assert updates == [("UPDATE `researchers` SET `hidden` = %s WHERE id = %s", (0, 3))]


# ---------------------------------------------------------------- repair_name_splits

def test_split_fix_moves_initials_particles_and_connectors():
    fix = repair._split_fix
    assert fix("Colin", "F. Camerer")[:2] == ("Colin F.", "Camerer")
    assert fix("Jonathan", "H. W. Tan")[:2] == ("Jonathan H. W.", "Tan")
    assert fix("James", "E Rauch")[:2] == ("James E", "Rauch")
    assert fix("C. van der", "Kwaak")[:2] == ("C.", "van der Kwaak")
    assert fix("Andreia Inamorato dos", "Santos")[:2] == ("Andreia Inamorato", "dos Santos")
    assert fix("Edward", "S. Knotek II")[:2] == ("Edward S.", "Knotek II")
    assert fix("Joshua", "S. Graff Zivin")[:2] == ("Joshua S.", "Graff Zivin")
    assert fix("Karl de", "Fine Licht")[:2] == ("Karl", "de Fine Licht")
    assert fix("Paul Quarles van", "Ufford")[:2] == ("Paul Quarles", "van Ufford")
    assert fix("David F.", "F. Larcker")[:2] == ("David F.", "Larcker")
    assert fix("Andrew C. W.", "C. W. Myers")[:2] == ("Andrew C. W.", "Myers")
    assert fix("Martí  그리고", "Mestieri") == ("", "", "")
    assert fix("Anupam B.", "B Jena")[:2] == ("Anupam B.", "Jena")
    assert fix("K. S. G, de", "Souza") == ("", "", "")
    assert fix("Rohan al", "Kekre") == ("", "", "")
    assert fix("James", "R. Hines, Jr.")[:2] == ("James R.", "Hines, Jr.")
    assert fix("Md.", "S. Islam")[:2] == ("Md. S.", "Islam")


def test_split_fix_leaves_right_and_unsettled_names_alone():
    fix = repair._split_fix
    for first, last in (("Peter", "Hull"), ("Mary Jane", "Smith"), ("Ludwig", "van Beethoven"),
                        ("Roberto Cazzolla", "Gatti"), ("Lancelot Henry", "de Frahan"),
                        ("Atze Jan", "van der Goot"), ("Margaret G.", "Kallus"),
                        ("Hai Van", "Hoang"), ("Miao Ben", "Zhang"),
                        ("Hannah", "Richardson (nee Murfet)"), ("Raymond E.", "Owens III")):
        assert fix(first, last) == ("", "", ""), (first, last)


def test_split_fix_double_surname_needs_resolved_evidence_for_this_name():
    fix = repair._split_fix
    ev = {"name": "Roberto Cazzolla Gatti", "first": "Roberto", "last": "Cazzolla Gatti",
          "held": "False", "votes": '{"Roberto | Cazzolla Gatti": 44}',
          "record_votes": '{"Roberto | Cazzolla Gatti": 22, "Roberto Cazzolla | Gatti": 6}'}
    given, surname, why = fix("Roberto Cazzolla", "Gatti", ev)
    assert (given, surname, why) == ("Roberto", "Cazzolla Gatti", "hold: double surname from records")
    assert fix("Roberto Cazzolla", "Gatti", dict(ev, held="True")) == ("", "", "")
    assert fix("Roberta Cazzolla", "Gatti", ev) == ("", "", "")  # another name


def test_split_fix_longer_surname_needs_a_given_family_record():
    # OpenAlex alternatives alone ("Katharina Spiess, C.") do not lengthen a surname.
    ev = {"name": "C. Katharina Spiess", "first": "C.", "last": "Katharina Spiess", "held": "False",
          "votes": '{"C. | Katharina Spiess": 3, "C. Katharina | Spiess": 1}', "record_votes": "{}"}
    assert repair._split_fix("C. Katharina", "Spiess", ev) == ("", "", "")
    # Nor shorten one: OpenAlex writes "Andrew Hallett" for Andrew Hughes Hallett.
    ev = {"name": "Andrew Hughes Hallett", "first": "Andrew Hughes", "last": "Hallett", "held": "False",
          "votes": '{"Andrew Hughes | Hallett": 3}', "record_votes": "{}"}
    assert repair._split_fix("Andrew", "Hughes Hallett", ev) == ("", "", "")


def test_split_fix_saint_is_a_surname_particle_not_an_initial():
    fix = repair._split_fix
    for first, last in (("Travis", "St. Clair"), ("Jean", "St. Hilaire"), ("Anne", "St. Martin"),
                        ("Paul", "St. AUBYN"), ("Paul", "St. Aubyn"), ("Ann", "St. Arnaud"),
                        ("Henry", "St. George Brooke")):
        assert fix(first, last) == ("", "", ""), (first, last)
    assert fix("Travis St.", "Clair")[:2] == ("Travis", "St. Clair")
    # San and Santa are also given names ("Wai San Lee"): never moved without evidence.
    assert fix("Wai San", "Lee") == ("", "", "")
    assert fix("Juan", "San Martín") == ("", "", "")


def test_split_fix_holds_changes_that_hinge_on_a_capital_i_e_y():
    fix = repair._split_fix
    assert fix("Johnny Noe E", "Ravalo") == ("", "", "")  # the stored split stands
    for first, last in (("Gerard Padró I", "Miquel"), ("Marc Roca I", "Llevadot"),
                        ("Mary", "Ann E Smith"), ("Kai", "Wing Y Chan"), ("Jean", "Paul E Dupont")):
        given, surname, why = fix(first, last)
        assert why in ("", "hold: capital I/E/Y may join two surnames"), (first, last, why)
        assert not why or why.startswith("hold"), (first, last)


def test_split_fix_never_moves_a_particle_into_the_given_name():
    ev = {"name": "Jose Guilherme de Lara Resende", "first": "Jose Guilherme de Lara",
          "last": "Resende", "held": "False", "votes": "{}", "record_votes": "{}"}
    assert repair._split_fix("Jose Guilherme", "de Lara Resende", ev) == ("", "", "")


def test_split_fix_holds_what_may_be_two_people_or_no_name():
    fix = repair._split_fix
    assert fix("Fabio Trojani", "D. La Vecchia")[2] == "hold: may be two people"
    assert fix("L. Mungo", "A. Scott")[2] == "hold: may be two people"
    assert fix("Pietreanu", "C. V")[2] == "hold: not a name after the split"
    assert fix("Ooijen", "R. van")[2] == "hold: not a name after the split"
    assert fix("Thomas H.", "J ø rgensen")[2] == "hold: not a name after the split"
    assert fix("Richard Posner", "Cass R. Sunstein")[2] == "hold: may be two people"
    assert fix("C. Feldhaus", "C. Feldhaus")[2].startswith("hold")
    assert fix("Anna", "B. Anna")[2] == "hold: surname repeated in the given name"


def test_repair_name_splits_renames_merges_exact_and_lists_loose(monkeypatch):
    records = [_rec(1, "Colin", "F. Camerer", None),
               _rec(2, "Jenny", "S. Kim", None),
               _rec(3, "Barry", "T. Hirsch", "A1"),
               _rec(4, "Fabio Trojani", "D. La Vecchia", None),
               _rec(5, "Peter", "Hull", None)]
    existing = [{"id": 50, "first_name": "Colin F.", "last_name": "Camerer", "openalex_author_id": None},
                {"id": 60, "first_name": "Jenny", "last_name": "Kim", "openalex_author_id": None},
                {"id": 70, "first_name": "Barry T.", "last_name": "Hirsch", "openalex_author_id": "A2"}]
    scans = []

    def scan(sql, params):
        scans.append(params)
        return [r for r in records if params[0] <= r["id"] < params[1]]
    _fake_fetch(monkeypatch, [
        ("SELECT MAX(id)", [{"m": 25000}]),
        ("first_name LIKE", scan),
        ("WHERE last_name IN", lambda sql, params: [c for c in existing if c["last_name"] in params]),
        ("FROM researchers r WHERE r.id IN", lambda sql, params: [
            dict(c, n_urls=1, n_follows=0, n_pubs=5) for c in existing if c["id"] in params]
            + [dict(r, n_urls=0, n_follows=0, n_pubs=1) for r in records if r["id"] in params]),
    ])
    counts = repair.repair_name_splits()
    assert counts["rename"] == 1 and counts["rename_and_merge"] == 1
    assert counts["renamed_possible_duplicates"] == 1
    assert counts["hold_same_name_different_OpenAlex_IDs"] == 1
    assert counts["hold_may_be_two_people"] == 1
    assert scans == [(0, 20000), (20000, 40000)]  # short primary-key ranges
    report = repair.REPORT["repair_name_splits"]
    assert {"merge": 1, "into": 50, "from": "Colin | F. Camerer", "to": "Colin F. | Camerer"} in report
    assert {"possible_duplicate": 2, "name": "Jenny S. Kim", "of": [60]} in report
