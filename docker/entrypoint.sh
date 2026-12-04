#!/bin/sh
# LEDGERCORE container entrypoint.
#
#   entrypoint.sh api      -> wait for PostgreSQL, apply migrations, serve HTTP
#   entrypoint.sh workers  -> wait for PostgreSQL, drain the outbox/inbox queues
#   entrypoint.sh migrate  -> apply migrations only
#   entrypoint.sh seed     -> bootstrap reference data and the demo tenant
#   entrypoint.sh shell    -> interactive shell (debugging)
set -eu

MODE="${1:-api}"
WORKERS="${LEDGERCORE_WEB_CONCURRENCY:-2}"

wait_for_database() {
    echo "entrypoint: waiting for the database..."
    python - <<'PY'
import sys
import time

from sqlalchemy import create_engine, text

from ledgercore.config import get_settings

settings = get_settings()
for attempt in range(60):
    try:
        engine = create_engine(settings.database_url, pool_pre_ping=True)
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        engine.dispose()
        print("entrypoint: database is ready")
        sys.exit(0)
    except Exception as exc:  # noqa: BLE001
        print(f"entrypoint: database not ready ({attempt + 1}/60): {type(exc).__name__}")
        time.sleep(2)
print("entrypoint: database never became ready", file=sys.stderr)
sys.exit(1)
PY
}

apply_migrations() {
    echo "entrypoint: applying migrations..."
    alembic upgrade head
}

case "$MODE" in
    api)
        wait_for_database
        apply_migrations
        exec uvicorn ledgercore.main:app \
            --host 0.0.0.0 \
            --port 8000 \
            --workers "$WORKERS" \
            --proxy-headers \
            --forwarded-allow-ips='*' \
            --no-access-log
        ;;
    workers)
        wait_for_database
        exec python -m ledgercore.workers
        ;;
    migrate)
        wait_for_database
        apply_migrations
        ;;
    seed)
        wait_for_database
        apply_migrations
        exec python -m ledgercore.cli seed --demo
        ;;
    shell)
        exec /bin/sh
        ;;
    *)
        exec "$@"
        ;;
esac
