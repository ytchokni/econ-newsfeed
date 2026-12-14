"""scripts/harmonize_institutions.py: the plan it builds from rows."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "harmonize_institutions", Path(__file__).resolve().parent.parent / "scripts" / "harmonize_institutions.py")
harmonize = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(harmonize)


def _researchers(*rows):
    return [{"id": i, "affiliation": a, "institution_id": inst} for i, (a, inst) in enumerate(rows, start=1)]


def test_plan_merges_variants_and_names_them_by_the_curated_name():
    rows = _researchers(
        ("DIW Berlin (Deutsches Institut für Wirtschaftsforschung)", None),
        ("German Institute for Economic Research", None),
        ("DIW Berlin", None),
        ("University of York", None),
        ("York University", None),
        (None, None),
    )
    plan = harmonize.build_plan(rows, [])
    assert plan["strings"] == 5
    assert plan["institutions_after"] == 3
    created = {c["name_key"]: c for c in plan["create"]}
    assert created["diw berlin"] == {"name": "DIW Berlin", "name_key": "diw berlin", "curated": True}
    assert {"university of york", "york university"} <= set(created)
    assert len(plan["repoint"]) == 5
    assert list(plan["merged"]) == ["diw berlin"]


def test_most_common_spelling_names_an_uncurated_institution():
    rows = _researchers(
        ("International Food Policy Research Institute", None),
        ("International Food Policy Research Institute (IFPRI)", None),
        ("International Food Policy Research Institute (IFPRI)", None),
    )
    plan = harmonize.build_plan(rows, [])
    assert [c["name"] for c in plan["create"]] == ["International Food Policy Research Institute (IFPRI)"]


def test_plan_is_idempotent_and_fixes_stale_pointers():
    institutions = [
        {"id": 1, "name": "DIW Berlin", "name_key": "diw berlin"},
        {"id": 2, "name": "German Institute for Economic Research", "name_key": "german institute for economic research"},
    ]
    rows = _researchers(
        ("DIW Berlin", 1),
        ("German Institute for Economic Research", 2),   # made before the alias existed
        (None, 1),                                        # affiliation removed
    )
    plan = harmonize.build_plan(rows, institutions)
    assert plan["create"] == []
    moves = {p["id"]: (p["old_institution_id"], p["key"]) for p in plan["repoint"]}
    assert moves == {2: (2, "diw berlin"), 3: (1, None)}

    settled = _researchers(("DIW Berlin", 1), ("German Institute for Economic Research", 1), (None, None))
    assert harmonize.build_plan(settled, institutions)["repoint"] == []


def test_curated_rename_of_an_existing_row():
    institutions = [{"id": 5, "name": "Oxford University", "name_key": "university of oxford"}]
    plan = harmonize.build_plan(_researchers(("Oxford University", 5)), institutions)
    assert plan["rename"] == [{"id": 5, "old": "Oxford University", "new": "University of Oxford"}]
    assert plan["repoint"] == []


def test_apply_requires_backup(capsys):
    import pytest
    with pytest.raises(SystemExit):
        harmonize.main(["--apply"])
    assert "--apply requires --backup" in capsys.readouterr().err


def test_apply_refuses_an_existing_backup(tmp_path, capsys):
    import pytest
    backup = tmp_path / "institutions.jsonl"
    backup.write_text('{"kind": "committed"}\n')
    with pytest.raises(SystemExit):
        harmonize.main(["--apply", "--backup", str(backup)])
    assert "already exists" in capsys.readouterr().err
