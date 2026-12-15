#!/usr/bin/env bash
set -euo pipefail

# Deploy econ-newsfeed on Hetzner
# Usage: ./scripts/deploy.sh
#
# Pulls latest code from main, rebuilds the images, runs the database
# migrations in a one-off container (aborting with the old containers still
# serving if they fail), then restarts the containers. The scraper and the
# Next.js frontend are rebuilt only when their code changed.
# Caddy is managed separately (systemd): reload it by hand after changing the
# Caddyfile (see its header).

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

echo "==> Pulling latest code..."
git pull --ff-only origin main

echo "==> Building and restarting containers..."
compose=(docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile mining)
revision=$(git rev-parse HEAD)
# Preserve a running database; database configuration changes need their own
# maintenance step. A fresh host still creates and waits for the database.
"${compose[@]}" up -d --no-recreate --wait --wait-timeout 120 db

# A push that changes only app/ (the Next.js frontend) leaves the api and the
# miner alone: no image build, migration or container swap. Their revision
# stays the one they run (backend_revision) and is what the readiness check
# expects. Anything else, a missing or unknown revision label, a re-run at
# the revision they already run, or FORCE_BACKEND=1 deploys them as before.
revision_of() {
    local container
    container=$("${compose[@]}" ps -q "$1" 2>/dev/null || true)
    [ -n "$container" ] || return 0
    docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$container" 2>/dev/null || true
}
backend_revision=$revision
running_api=$(revision_of api)
running_miner=$(revision_of site-miner)
if [ "${FORCE_BACKEND:-0}" != 1 ] && [ -n "$running_api" ] && [ "$running_api" = "$running_miner" ] \
    && git cat-file -e "${running_api}^{commit}" 2>/dev/null \
    && [ -z "$(git diff --name-only "$running_api" "$revision" -- . ':(exclude)app')" ]; then
    backend_revision=$running_api
fi

if [ "$backend_revision" != "$revision" ]; then
    # Their containers keep the environment they were created with, so a
    # .env edit reaches them only through a full deploy.
    echo "==> Only app/ changed since $backend_revision; api and site-miner left running (after editing .env, run FORCE_BACKEND=1 ./scripts/deploy.sh)"
else
"${compose[@]}" build --build-arg "APP_REVISION=$revision" api site-miner

# Run the new image's migrations in a one-off api container while the old
# containers keep serving, so a failing migration cannot take the API down
# (12 Dec 2026: #340's ALTER failed in every startup and the API crash-looped
# for 11 minutes). `run` uses the api service's image, environment and
# network but not its ports or restart policy. create_tables() takes the
# MySQL named lock econ_migrations, so it cannot race the new api's own
# startup migrations, which then find nothing left to do.
echo "==> Running database migrations (old containers keep serving)..."
migrator="econ-newsfeed-migrate-${revision:0:12}"
# Leftover migrators of any revision (an interrupted earlier deploy).
docker ps -aq --filter name=econ-newsfeed-migrate- | xargs -r docker rm -f > /dev/null 2>&1 || true
# -k: a compose client that ignores SIGTERM is killed 30 s later.
if ! timeout -k 30 "${MIGRATION_TIMEOUT_SECONDS:-900}" "${compose[@]}" run --rm --no-deps -T --name "$migrator" \
        api python -c "from backend.database import create_tables; create_tables()"; then
    docker rm -f "$migrator" > /dev/null 2>&1 || true
    echo "ERROR: database migrations failed or timed out; nothing was replaced and the" >&2
    echo "       running api, site-miner and scraper still serve the previous revision." >&2
    exit 1
fi

"${compose[@]}" up -d --no-deps api site-miner
fi

# The scraper service (profile "scraper") runs multi-hour fetch passes, so it
# is not restarted with the API. It is rebuilt and restarted only when code it
# runs changed since its image's revision (RESTART_SCRAPER=1 forces it). A
# restart stops it with SIGTERM: in-flight fetches finish, progress is saved
# and the new container resumes the pass (stop_grace_period 120s).
# Keep SCRAPER_PATHS in sync with what backend.pipeline.scrape_worker imports
# (tests/test_scrape_resume.py::TestDeployScraperPaths checks it).
SCRAPER_PATHS=(
    backend/__init__.py backend/config.py backend/crawler_identity.py backend/researcher.py backend/publication_rules.py
    backend/institutions.py
    backend/database
    backend/pipeline/__init__.py backend/pipeline/scheduler.py backend/pipeline/html_fetcher.py
    backend/pipeline/fetch_lanes.py backend/pipeline/scrape_worker.py backend/pipeline/feed_events.py
    backend/enrichment/__init__.py backend/enrichment/paper_merge.py
    backend/enrichment/rename_merge.py backend/enrichment/doi_resolver.py
    backend/llm/__init__.py backend/llm/throttle.py
    Dockerfile.api pyproject.toml poetry.lock docker-compose.yml docker-compose.prod.yml
)
scraper_compose=(docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile scraper)
scraper=$("${scraper_compose[@]}" ps -q scraper 2>/dev/null || true)
if [ -n "$scraper" ]; then
    scraper_revision=$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$scraper" 2>/dev/null || true)
    if [ "${RESTART_SCRAPER:-0}" = 1 ] \
        || ! git cat-file -e "${scraper_revision:-unknown}^{commit}" 2>/dev/null \
        || ! git diff --quiet "$scraper_revision" "$revision" -- "${SCRAPER_PATHS[@]}"; then
        echo "==> Scraper code changed since ${scraper_revision:-unknown}; restarting it (the pass resumes)..."
        "${scraper_compose[@]}" build --build-arg "APP_REVISION=$revision" scraper
        "${scraper_compose[@]}" up -d --no-deps scraper
    else
        echo "==> Scraper unchanged since $scraper_revision; left running"
    fi
fi

echo "==> Waiting for API to be ready..."
api_ready=0
for _ in $(seq 1 150); do
    if curl -sf http://localhost:8000/api/ready > /dev/null 2>&1; then
        api_ready=1
        break
    fi
    sleep 2
done
if [ "$api_ready" != 1 ]; then
    echo "ERROR: API did not become healthy within 300 seconds" >&2
    docker compose -f docker-compose.yml -f docker-compose.prod.yml logs api --tail 20
    exit 1
fi
for service in api site-miner; do
    container=$("${compose[@]}" ps -q "$service")
    running=$(docker inspect --format '{{.State.Running}}' "$container")
    deployed_revision=$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$container")
    if [ "$running" != true ] || [ "$deployed_revision" != "$backend_revision" ]; then
        echo "ERROR: $service is not running the requested revision" >&2
        exit 1
    fi
done
echo "==> API ready; API and miner running $backend_revision"

# The Next.js frontend (profile "frontend", www.econnewsfeed.org behind Caddy)
# is rebuilt only when FRONTEND_PATHS changed since its image's revision
# (RESTART_FRONTEND=1 forces it), after the API is up: `next build` needs
# ~1-1.5 GB, so it does not run next to the api image build, and a failed
# frontend build leaves the old frontend serving. Like the scraper, it is
# never created here: the first start is manual (CLAUDE.md, Deployment).
FRONTEND_PATHS=(app docker-compose.yml docker-compose.prod.yml)
frontend_compose=(docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile frontend)
frontend=$("${frontend_compose[@]}" ps -q frontend 2>/dev/null || true)
if [ -n "$frontend" ]; then
    frontend_revision=$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$frontend" 2>/dev/null || true)
    if [ "${RESTART_FRONTEND:-0}" = 1 ] \
        || ! git cat-file -e "${frontend_revision:-unknown}^{commit}" 2>/dev/null \
        || ! git diff --quiet "$frontend_revision" "$revision" -- "${FRONTEND_PATHS[@]}"; then
        echo "==> Frontend changed since ${frontend_revision:-unknown}; rebuilding it..."
        if ! "${frontend_compose[@]}" build --build-arg "APP_REVISION=$revision" frontend; then
            echo "ERROR: frontend build failed; the previous frontend is still serving" >&2
            exit 1
        fi
        "${frontend_compose[@]}" up -d --no-deps frontend
        frontend_ok=0
        for _ in $(seq 1 60); do
            if curl -sf -A econ-newsfeed-deploy http://127.0.0.1:3000/robots.txt > /dev/null 2>&1; then
                frontend_ok=1
                break
            fi
            sleep 2
        done
        if [ "$frontend_ok" != 1 ]; then
            echo "ERROR: frontend did not answer on 127.0.0.1:3000 within 120 seconds" >&2
            "${frontend_compose[@]}" logs frontend --tail 20
            exit 1
        fi
        echo "==> Frontend running $revision"
    else
        echo "==> Frontend unchanged since $frontend_revision; left running"
    fi
fi

# The page-view counter (profile "stats", a pinned GoatCounter image, no build)
# is applied only when it already runs: `up -d` recreates it just when its
# compose block changed (a new image tag, limits) and otherwise leaves it alone.
# Like the scraper and the frontend it is never created here: the first start
# and the site setup are manual (docker-compose.prod.yml, stats service).
stats_compose=(docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile stats)
stats=$("${stats_compose[@]}" ps -q stats 2>/dev/null || true)
if [ -n "$stats" ]; then
    if "${stats_compose[@]}" up -d --no-deps stats; then
        echo "==> Page-view counter (stats) up to date"
    else
        echo "WARNING: could not apply the stats service; the deploy itself succeeded" >&2
    fi
fi

# Every build leaves cache behind (~0.5-1 GB per frontend build) on a disk that
# also has to fit the nightly backup. Keep the most recently used
# BUILD_CACHE_KEEP of it, so the next builds stay fast, and drop the rest.
# Build cache only: never `docker image prune -a`, which would delete images
# of other projects on this host.
echo "==> Pruning the build cache to ${BUILD_CACHE_KEEP:-2g}..."
docker builder prune -a -f --keep-storage "${BUILD_CACHE_KEEP:-2g}" > /dev/null \
    || echo "WARNING: docker builder prune failed; the deploy itself succeeded" >&2
exit 0
