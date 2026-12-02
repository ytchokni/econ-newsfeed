"""scripts/backup.sh writes verified zstd dumps and retires the old gzip ones.

Runs the real script with stand-in `docker` (emits a small dump) and `df`
(reports a fake disk whose free space shrinks with the files in BACKUP_DIR).
Needs GNU coreutils, flock and zstd, so it is skipped on macOS.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup.sh"
MiB = 1024 * 1024
OLD_GZ = "econ_newsfeed_20261201_030001.sql.gz"
OLD_ZST = "econ_newsfeed_20261202_030001.sql.zst"

pytestmark = pytest.mark.skipif(
    shutil.which("flock") is None or shutil.which("zstd") is None or subprocess.run(
        ["df", "--output=avail", "/"], capture_output=True).returncode != 0,
    reason="needs GNU df, flock and zstd (Linux)",
)

DUMP = "-- MySQL dump\\nINSERT INTO t VALUES (1);\\n"
TRAILER = "-- Dump completed on 2026-12-03  3:05:00\\n"
DOCKER = """#!/bin/sh
case "$1" in
  ps) echo abc123 ;;
  exec) printf -- '%s' ;;
esac
"""
# `df -B1 --output=avail DIR`: a disk of FAKE_DISK_BYTES minus what DIR holds.
DF = """#!/bin/sh
for dir; do :; done
used=$(find "$dir" -maxdepth 1 -type f -printf '%s\\n' | awk '{s += $1} END {print s + 0}')
printf 'Avail\\n%s\\n' $(( FAKE_DISK_BYTES - used ))
"""


def _run(tmp_path, existing=(), disk_mib=1000, keep=1, trailer=True):
    """existing: (name, MiB) pairs already in BACKUP_DIR (random bytes)."""
    bindir, backups = tmp_path / "bin", tmp_path / "backups"
    bindir.mkdir()
    backups.mkdir()
    docker = DOCKER % (DUMP + (TRAILER if trailer else ""))
    for name, body in (("docker", docker), ("df", DF)):
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    for name, mib in existing:
        (backups / name).write_bytes(os.urandom(int(mib * MiB)))
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "BACKUP_DIR": str(backups),
        "MYSQL_ROOT_PASSWORD": "x",
        "KEEP_BACKUPS": str(keep),
        "MIN_FREE_MB": "1",
        "FALLBACK_DUMP_MB": "1",
        "FAKE_DISK_BYTES": str(disk_mib * MiB),
    }
    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    return proc, backups, sorted(p.name for p in backups.iterdir() if p.name != "backup.log")


def test_writes_a_verified_zstd_dump(tmp_path):
    proc, backups, files = _run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert len(files) == 1 and files[0].endswith(".sql.zst")
    subprocess.run(["zstd", "-q", "-t", backups / files[0]], check=True)
    out = subprocess.run(["zstd", "-q", "-dc", backups / files[0]], capture_output=True, text=True)
    assert out.stdout.rstrip("\n").splitlines()[-1].startswith("-- Dump completed")


def test_first_zstd_dump_retires_the_old_gzip(tmp_path):
    proc, _, files = _run(tmp_path, existing=[(OLD_GZ, 2)])
    assert proc.returncode == 0, proc.stderr
    assert f"Deleted old backup: {OLD_GZ}" in proc.stdout
    assert len(files) == 1 and files[0].endswith(".sql.zst")


def test_truncated_dump_is_discarded_and_the_gzip_kept(tmp_path):
    proc, _, files = _run(tmp_path, existing=[(OLD_GZ, 2)], trailer=False)
    assert proc.returncode == 1
    assert "dump truncated or corrupt" in proc.stderr
    assert files == [OLD_GZ]  # no .partial left behind either


def test_retention_orders_both_formats_by_date(tmp_path):
    proc, _, files = _run(tmp_path, existing=[(OLD_GZ, 1), (OLD_ZST, 1)], keep=2)
    assert proc.returncode == 0, proc.stderr
    assert f"Deleted old backup: {OLD_GZ}" in proc.stdout
    assert OLD_ZST in files and OLD_GZ not in files and len(files) == 2


@pytest.mark.parametrize("existing, ok", [
    ([(OLD_GZ, 10), (OLD_ZST, 1)], True),   # sized from the 1 MB zstd dump: 2 + 1 MB needed
    ([(OLD_GZ, 10)], False),                # only gzip: sized from it, 13 + 1 MB needed
])
def test_space_check_sizes_from_zstd_dumps_once_one_exists(tmp_path, existing, ok):
    used = sum(mib for _, mib in existing)
    proc, _, files = _run(tmp_path, existing=existing, disk_mib=used + 5, keep=3)  # 5 MB free
    assert (proc.returncode == 0) is ok, proc.stderr
    if not ok:
        assert "backup skipped" in proc.stderr
        assert files == sorted(name for name, _ in existing)


def test_removes_a_stale_zstd_partial(tmp_path):
    stale = "econ_newsfeed_20261130_030001.sql.zst.partial"
    proc, _, files = _run(tmp_path, existing=[(stale, 1)])
    assert proc.returncode == 0, proc.stderr
    assert "Removed stale partial: " in proc.stdout and stale not in files
