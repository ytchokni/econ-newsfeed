"""scripts/requeue_own_site_holds.py: dry run, backup, re-queue and undo."""
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "requeue_own_site_holds.py"
spec = importlib.util.spec_from_file_location("requeue_own_site_holds", _PATH)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)

ROWS = [
    {"id": 1, "researcher_id": 10, "url": "https://a.example/research", "attempts": 1,
     "reason": "No verified personal homepage/profile coverage", "next_attempt_at": "2026-11-20 10:00:00",
     "updated_at": "2026-11-20 10:00:00"},
    {"id": 2, "researcher_id": 11, "url": "https://b.example/papers", "attempts": 1,
     "reason": "Linked sections need identity/content review: https://b.example/x",
     "next_attempt_at": "2026-11-21 10:00:00", "updated_at": "2026-11-21 10:00:00"},
]


def connection(rowcount):
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.rowcount = rowcount
    return conn, cursor


def test_selection_is_own_site_review_rows_for_the_held_reasons():
    with patch.object(script, "fetch_all", return_value=ROWS) as fetch:
        assert script.held_rows(5) == ROWS
    sql, params = fetch.call_args.args
    assert "source_kind = 'known_site' and status = 'review'" in " ".join(sql.lower().split())
    assert "'$.source_researcher_id'" in sql and "= researcher_id" in sql
    assert "identity_hold" in sql
    assert params == tuple(f"{r}%" for r in script.REASONS) + (5,)


def test_dry_run_writes_nothing(capsys):
    with patch.object(script, "fetch_all", return_value=ROWS), \
         patch.object(script, "get_connection") as conn:
        assert script.main([]) == 0
    conn.assert_not_called()
    out = capsys.readouterr().out
    assert "2 own-site section candidates" in out and "Dry run" in out


def test_apply_needs_a_new_backup_file(tmp_path):
    existing = tmp_path / "b.jsonl"
    existing.write_text("")
    with patch.object(script, "fetch_all", return_value=ROWS):
        with pytest.raises(SystemExit):
            script.main(["--apply"])
        with pytest.raises(SystemExit):
            script.main(["--apply", "--backup", str(existing)])


def test_apply_backs_up_then_requeues_only_review_rows(tmp_path):
    backup = tmp_path / "b.jsonl"
    conn, cursor = connection(2)
    with patch.object(script, "fetch_all", return_value=ROWS), \
         patch.object(script, "get_connection", return_value=conn):
        script.main(["--apply", "--backup", str(backup)])
    saved = [json.loads(line) for line in backup.read_text().splitlines()]
    assert [r["id"] for r in saved] == [1, 2]
    sql, params = cursor.execute.call_args.args
    assert "set status = 'pending'" in sql.lower() and "where status = 'review'" in sql.lower()
    assert params == (1, 2)
    conn.commit.assert_called_once()


def test_undo_restores_only_rows_not_yet_verified(tmp_path):
    backup = tmp_path / "b.jsonl"
    backup.write_text("\n".join(json.dumps(r) for r in ROWS) + "\n")
    conn, cursor = connection(1)
    with patch.object(script, "get_connection", return_value=conn):
        script.main(["--undo", str(backup)])  # dry run
        cursor.execute.assert_not_called()
        script.main(["--undo", str(backup), "--apply"])
    sql, params = cursor.execute.call_args_list[0].args
    assert "status in ('pending', 'retry')" in sql.lower()
    assert params == (ROWS[0]["reason"], 1, ROWS[0]["next_attempt_at"], 1)


def test_researcher_ids_limit_the_selection():
    with patch.object(script, "fetch_all", return_value=[]) as fetch:
        script.main(["--researcher-ids", "1249,17852"])
    sql, params = fetch.call_args.args
    assert "researcher_id IN (%s,%s)" in sql and sql.index("researcher_id IN") < sql.index("ORDER BY")
    assert params[-2:] == (1249, 17852)
