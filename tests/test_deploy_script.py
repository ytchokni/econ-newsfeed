"""scripts/deploy.sh runs the migrations in a one-off container before it
replaces the serving api and site-miner, and stops if they fail.

The script is run for real with stub `docker`, `git`, `curl` and `timeout`
commands that record what they were asked to do.
"""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REVISION = "0123456789abcdef0123456789abcdef01234567"

STUBS = {
    "docker": f"""#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
case "$*" in
  *" run "*) exit "${{MIGRATE_EXIT:-0}}" ;;
  *" ps -q scraper"*) exit 0 ;;
  "ps -aq --filter name=econ-newsfeed-migrate-") echo old-migrator-1; echo old-migrator-2 ;;
  *" ps -q "*) echo container-id ;;
  "inspect --format {{{{.State.Running}}}}"*) echo true ;;
  inspect*) echo {REVISION} ;;
esac
exit 0
""",
    "git": f"""#!/usr/bin/env bash
echo "git $*" >> "$CALLS"
[ "$1" = rev-parse ] && echo {REVISION}
exit 0
""",
    "curl": """#!/usr/bin/env bash
exit 0
""",
    "timeout": """#!/usr/bin/env bash
args=()
while [ "${1#-}" != "$1" ]; do args+=("$1" "$2"); shift 2; done
echo "timeout ${args[*]} $1" >> "$CALLS"
shift
exec "$@"
""",
    "xargs": """#!/usr/bin/env bash
echo "xargs $* <- $(tr '\\n' ' ')" >> "$CALLS"
exit 0
""",
    "sleep": "#!/usr/bin/env bash\nexit 0\n",
}


@pytest.fixture
def deploy(tmp_path):
    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "deploy.sh", tmp_path / "scripts" / "deploy.sh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STUBS.items():
        path = bin_dir / name
        path.write_text(body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    calls = tmp_path / "calls.log"

    def run(**env):
        result = subprocess.run(
            ["bash", str(tmp_path / "scripts" / "deploy.sh")],
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(calls), **env},
            capture_output=True, text=True, timeout=60,
        )
        lines = calls.read_text().splitlines() if calls.exists() else []
        return result, lines
    return run


def _index(lines, needle):
    return next(i for i, line in enumerate(lines) if needle in line)


def test_migrations_run_after_the_build_and_before_the_swap(deploy):
    result, calls = deploy()
    assert result.returncode == 0, result.stderr
    build = _index(calls, " build ")
    migrate = _index(calls, " run --rm --no-deps -T ")
    swap = _index(calls, "up -d --no-deps api site-miner")
    assert build < migrate < swap
    assert "create_tables()" in calls[migrate] and " api python -c " in calls[migrate]
    assert f"--name econ-newsfeed-migrate-{REVISION[:12]}" in calls[migrate]
    assert calls[migrate - 1] == "timeout -k 30 900"
    # leftover migrators of any revision are removed before the run
    cleanup = _index(calls, "xargs -r docker rm -f <- old-migrator-1 old-migrator-2")
    assert _index(calls, "ps -aq --filter name=econ-newsfeed-migrate-") < cleanup < migrate


def test_failed_migration_leaves_the_old_containers_serving(deploy):
    result, calls = deploy(MIGRATE_EXIT="1")
    assert result.returncode == 1
    assert "database migrations failed" in result.stderr
    assert not any("up -d --no-deps" in line for line in calls)
    # the one-off container is cleaned up
    assert any(f"rm -f econ-newsfeed-migrate-{REVISION[:12]}" in line for line in calls[_index(calls, " run "):])


def test_script_is_shellcheck_clean():
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    subprocess.run(["shellcheck", str(ROOT / "scripts" / "deploy.sh")], check=True)
