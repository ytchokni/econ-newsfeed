#!/usr/bin/env bash
set -euo pipefail

# Refresh the local MySQL database from the latest production backup.
#
#   ./scripts/sync_prod_db.sh
#
# DESTRUCTIVE to local data: drops the local docker volume and rebuilds it
# from the newest /backups/econ_newsfeed_*.sql.zst (or older .sql.gz) on the
# server. Reading a .zst dump needs zstd locally (`brew install zstd`).
# The dump is downloaded and verified BEFORE anything local is touched,
# so a failed download leaves the local DB exactly as it was.
#
# Steps:
#   1. Find + scp the latest prod backup (fail early, local DB untouched)
#   2. Stop db service, remove the mysql_data volume (also removes any
#      stray econ-dq-mysql container holding the volume)
#   3. Recreate db via docker compose (pinned image, fresh volume)
#   4. Import as root with a temporary memory bump (large imports OOM at
#      the compose mem_limit — see CLAUDE.md gotchas); the container's own
#      limit is put back afterwards
#   5. Apply schema migrations from the current checkout (create_tables)
#
# Overrides: PROD_HOST, PROD_SSH_KEY (default: the Hetzner host),
# IMPORT_MEMORY (container memory during the import, default 2560m),
# PYTHON_BIN (e.g. a venv python when poetry is not set up in this checkout).

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

PROD_HOST="${PROD_HOST:-root@167.233.132.217}"
PROD_SSH_KEY="${PROD_SSH_KEY:-$HOME/.ssh/hetzner}"
PYTHON_BIN="${PYTHON_BIN:-poetry run python}"
IMPORT_MEMORY="${IMPORT_MEMORY:-2560m}"
# Pin the compose project so the same containers/volume are targeted no
# matter which checkout (main repo or worktree) this script runs from.
COMPOSE=(docker compose -p econ-newsfeed)
WORK_DIR="/tmp/econ-sync"
DB_NAME="${DB_NAME:-econ_newsfeed}"

if [ ! -f .env ]; then
    echo "ERROR: .env not found in $PROJECT_DIR (need MYSQL_ROOT_PASSWORD)" >&2
    exit 1
fi
MYSQL_ROOT_PASSWORD="$(grep '^MYSQL_ROOT_PASSWORD=' .env | head -1 | cut -d= -f2-)"
if [ -z "$MYSQL_ROOT_PASSWORD" ]; then
    echo "ERROR: MYSQL_ROOT_PASSWORD not set in .env" >&2
    exit 1
fi

# ── 1. Download latest backup (before touching anything local) ──────────────
mkdir -p "$WORK_DIR"
echo "=== Finding latest prod backup on $PROD_HOST ==="
LATEST=$(ssh -i "$PROD_SSH_KEY" -o ConnectTimeout=15 "$PROD_HOST" \
    'ls -t /backups/econ_newsfeed_*.sql.zst /backups/econ_newsfeed_*.sql.gz 2>/dev/null | head -1')
if [ -z "$LATEST" ]; then
    echo "ERROR: no backups found in /backups on the server" >&2
    exit 1
fi
DUMP="$WORK_DIR/$(basename "$LATEST")"
echo "Latest: $LATEST"
# backup.sh writes zstd since 2026-12; older dumps are gzip.
case "$DUMP" in
    *.zst)
        command -v zstd >/dev/null || { echo "ERROR: zstd not installed (brew install zstd)" >&2; exit 1; }
        decompress() { zstd -q -dc -- "$1"; } ;;
    *.gz) decompress() { gunzip -c -- "$1"; } ;;
    *) echo "ERROR: unexpected backup name: $LATEST" >&2; exit 1 ;;
esac
if [ -f "$DUMP" ]; then
    echo "Already downloaded: $DUMP"
else
    scp -i "$PROD_SSH_KEY" "$PROD_HOST:$LATEST" "$DUMP.partial"
    mv "$DUMP.partial" "$DUMP"
fi
# Decompressing all of it checks the gzip/zstd checksums. A file that passes
# can still be a TRUNCATED dump (mysqldump died mid-stream but the compressor
# closed cleanly — happened with the 2026-06-01 prod backup, which silently
# lacked researchers/papers). Only a '-- Dump completed' trailer proves
# mysqldump finished.
if ! decompress "$DUMP" | tail -1 | grep -q '^-- Dump completed'; then
    mv "$DUMP" "$DUMP.truncated"
    echo "ERROR: backup is TRUNCATED or corrupt — no '-- Dump completed' trailer." >&2
    echo "The server-side mysqldump died mid-dump. Fix backups on the server" >&2
    echo "(scripts/backup.sh) and create a fresh one. Local DB left untouched." >&2
    echo "Truncated file kept at $DUMP.truncated for inspection." >&2
    exit 1
fi
echo "Downloaded and verified: $DUMP ($(du -h "$DUMP" | cut -f1))"

# ── 2. Tear down local DB ────────────────────────────────────────────────────
echo "=== Recreating local database volume ==="
if docker ps --format '{{.Names}}' | grep -q '^econ-newsfeed-api'; then
    "${COMPOSE[@]}" stop api
fi
if pgrep -f "uvicorn.*api" >/dev/null 2>&1; then
    echo "WARNING: a local API process appears to be running — stop it to avoid writes during import"
fi
"${COMPOSE[@]}" rm -sf db 2>/dev/null || true
# A repair container (e.g. econ-dq-mysql) may still hold the volume
docker ps -aq --filter volume=econ-newsfeed_mysql_data | xargs -r docker rm -f
docker volume rm -f econ-newsfeed_mysql_data 2>/dev/null || true

# ── 3. Fresh DB under the pinned compose image ──────────────────────────────
"${COMPOSE[@]}" up -d db
DB_CONTAINER=$("${COMPOSE[@]}" ps -q db)
echo -n "Waiting for MySQL to initialize"
for _ in $(seq 1 90); do
    if docker exec "$DB_CONTAINER" mysqladmin ping -uroot -p"$MYSQL_ROOT_PASSWORD" --silent 2>/dev/null; then
        echo " — ready"; break
    fi
    echo -n "."; sleep 2
done
docker exec "$DB_CONTAINER" mysqladmin ping -uroot -p"$MYSQL_ROOT_PASSWORD" --silent 2>/dev/null \
    || { echo "ERROR: MySQL did not become ready" >&2; exit 1; }

# ── 4. Import with temporary memory bump ────────────────────────────────────
echo "=== Importing $(basename "$DUMP") ==="
# Put back whatever compose set (mem_limit, 1536m today) instead of a hard-coded size.
ORIG_MEMORY=$(docker inspect -f '{{.HostConfig.Memory}}' "$DB_CONTAINER")
ORIG_SWAP=$(docker inspect -f '{{.HostConfig.MemorySwap}}' "$DB_CONTAINER")
restore_memory() {
    if [ "$ORIG_MEMORY" = 0 ]; then return; fi  # no limit to put back
    local swap="$ORIG_SWAP"; [ "$swap" = 0 ] && swap="$ORIG_MEMORY"
    # Lowering the limit can be refused after a large import (usage above it).
    if ! docker update --memory "$ORIG_MEMORY" --memory-swap "$swap" "$DB_CONTAINER" >/dev/null; then
        echo "WARNING: could not restore the db container's memory limit. Run by hand:" >&2
        echo "  docker update --memory $ORIG_MEMORY --memory-swap $swap $DB_CONTAINER" >&2
    fi
}
trap restore_memory EXIT  # set before the bump, so no exit path leaves it raised
docker update --memory "$IMPORT_MEMORY" --memory-swap "$IMPORT_MEMORY" "$DB_CONTAINER" >/dev/null
decompress "$DUMP" | docker exec -i "$DB_CONTAINER" mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$DB_NAME"
trap - EXIT
restore_memory
echo "Import complete."

# ── 5. Apply migrations from this checkout ──────────────────────────────────
echo "=== Applying schema migrations ($PYTHON_BIN) ==="
# From the repo root (cd above), like CLAUDE.md's seed command.
$PYTHON_BIN -c "from backend.database import Database; Database.create_tables(); print('Migrations applied')"

echo
echo "=== Summary ==="
docker exec "$DB_CONTAINER" mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$DB_NAME" -N -e \
    "SELECT CONCAT('researchers: ', COUNT(*)) FROM researchers
     UNION ALL SELECT CONCAT('papers: ', COUNT(*)) FROM papers
     UNION ALL SELECT CONCAT('feed_events: ', COUNT(*)) FROM feed_events
     UNION ALL SELECT CONCAT('latest event: ', COALESCE(MAX(created_at), 'none')) FROM feed_events" 2>/dev/null
echo "Local DB now mirrors: $(basename "$DUMP")"
echo "Dump kept at $DUMP — next run reuses it unless a newer backup exists."
