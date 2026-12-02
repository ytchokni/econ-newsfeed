"""scripts/backup.sh frees space only by deleting dumps verified off the server.

Runs the real script with stand-in `docker` (emits a small dump) and `df`
(reports a fake disk whose free space shrinks with the files in BACKUP_DIR).
Needs GNU coreutils and flock, so it is skipped on macOS.
"""
import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup.sh"
MiB = 1024 * 1024
OLD = "econ_newsfeed_20261201_030001.sql.gz"

pytestmark = pytest.mark.skipif(
    shutil.which("flock") is None or subprocess.run(
        ["df", "--output=avail", "/"], capture_output=True).returncode != 0,
    reason="needs GNU df and flock (Linux)",
)

DOCKER = """#!/bin/sh
case "$1" in
  ps) echo abc123 ;;
  exec) printf -- '-- MySQL dump\\nINSERT INTO t VALUES (1);\\n-- Dump completed on 2026-12-02  3:05:00\\n' ;;
esac
"""
# `df -B1 --output=avail DIR`: a disk of FAKE_DISK_BYTES minus what DIR holds.
DF = """#!/bin/sh
for dir; do :; done
used=$(find "$dir" -maxdepth 1 -type f -printf '%s\\n' | awk '{s += $1} END {print s + 0}')
printf 'Avail\\n%s\\n' $(( FAKE_DISK_BYTES - used ))
"""


def _run(tmp_path, disk_mib, marker=None):
    bindir, backups = tmp_path / "bin", tmp_path / "backups"
    bindir.mkdir()
    backups.mkdir()
    for name, body in (("docker", DOCKER), ("df", DF)):
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    old = backups / OLD
    old.write_bytes(os.urandom(10 * MiB))  # size estimate for the next dump: 13 MB
    if marker is not None:
        sha = hashlib.sha256(old.read_bytes()).hexdigest() if marker == "match" else "0" * 64
        (backups / "offsite-verified.txt").write_text(f"{OLD} {sha} 2026-12-01T05:40:00Z\n")
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "BACKUP_DIR": str(backups),
        "MYSQL_ROOT_PASSWORD": "x",
        "KEEP_BACKUPS": "1",
        "MIN_FREE_MB": "1",
        "FAKE_DISK_BYTES": str(disk_mib * MiB),
    }
    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    dumps = sorted(p.name for p in backups.glob("econ_newsfeed_*.sql.gz"))
    return proc, dumps


def test_tight_disk_deletes_a_verified_dump_first(tmp_path):
    proc, dumps = _run(tmp_path, disk_mib=18, marker="match")  # 8 MB free, 14 needed
    assert proc.returncode == 0, proc.stderr
    assert f"Deleted old backup before the dump (verified copy off the server): {OLD}" in proc.stdout
    assert len(dumps) == 1 and dumps[0] != OLD


@pytest.mark.parametrize("marker", [None, "mismatch"])
def test_tight_disk_without_a_verified_copy_keeps_the_old_dump(tmp_path, marker):
    proc, dumps = _run(tmp_path, disk_mib=18, marker=marker)
    assert proc.returncode == 1
    assert "backup skipped" in proc.stderr
    assert dumps == [OLD]


def test_enough_space_keeps_the_old_dump_until_the_new_one_is_verified(tmp_path):
    proc, dumps = _run(tmp_path, disk_mib=40, marker="match")
    assert proc.returncode == 0, proc.stderr
    assert "before the dump" not in proc.stdout
    assert f"Deleted old backup: {OLD}" in proc.stdout  # normal retention, after the dump
    assert len(dumps) == 1 and dumps[0] != OLD
