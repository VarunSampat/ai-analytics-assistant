#!/bin/sh
# Container entry point. With SEED_DEMO_DATA=true and DATA_DATABASE_URL set,
# (re)builds the demo loan data first when it is missing or older than
# SEED_STALE_DAYS days, so "this month" always has data. A failed seed never
# stops the app.
set -e
if [ -n "$DATA_DATABASE_URL" ] && [ "${SEED_DEMO_DATA:-false}" = "true" ]; then
  python scripts/seed_demo_db.py --yes --if-stale "${SEED_STALE_DAYS:-3}" || echo "[SEED][WARNING] seeding failed; starting anyway"
fi
# Behind a proxy (Render, nginx): trust its X-Forwarded-* headers.
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1 \
  --proxy-headers --forwarded-allow-ips "*" --timeout-keep-alive 75
