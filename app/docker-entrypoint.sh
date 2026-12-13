#!/bin/sh
# Refuse to start a production frontend without the settings it cannot work
# without, instead of serving a site whose sign-in or rate limiting is broken.
# docker-compose.prod.yml sets REQUIRE_PRODUCTION_ENV=1; the local compose
# stack does not. Prints variable names only, never values.
set -eu

if [ "${REQUIRE_PRODUCTION_ENV:-0}" = 1 ]; then
    missing=""
    for name in NEXTAUTH_URL NEXTAUTH_SECRET INTERNAL_API_KEY API_INTERNAL_URL; do
        eval "value=\${$name:-}"
        [ -n "$value" ] || missing="$missing $name"
    done
    if [ -n "$missing" ]; then
        echo "frontend: required settings are empty:$missing (set them in /opt/econ-newsfeed/.env)" >&2
        exit 1
    fi
    for name in GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET ADMIN_PASSWORD SCRAPE_API_KEY CONTACT_EMAIL; do
        eval "value=\${$name:-}"
        [ -n "$value" ] || echo "frontend: $name is empty; the features that use it are off" >&2
    done
fi

exec "$@"
