#!/usr/bin/env sh
set -eu

PGDATA="${PGDATA:-/tmp/pgdata}"
PGRUN="${PGRUN:-/tmp/pgrun}"
mkdir -p "$PGDATA" "$PGRUN" /tmp/prometheus

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  initdb -D "$PGDATA" --username=postgres --auth=trust >/dev/null
  echo "unix_socket_directories = '$PGRUN'" >> "$PGDATA/postgresql.conf"
  pg_ctl -D "$PGDATA" -l /tmp/postgres.log -o "-k $PGRUN" start
  psql -h "$PGRUN" -U postgres -c "CREATE USER demo WITH SUPERUSER PASSWORD 'demo';"
  psql -h "$PGRUN" -U postgres -c "CREATE DATABASE flagsmith OWNER demo;"
else
  pg_ctl -D "$PGDATA" -l /tmp/postgres.log -o "-k $PGRUN" start
fi

export DATABASE_URL="${DATABASE_URL:-postgresql://demo:demo@127.0.0.1:5432/flagsmith}"
export DJANGO_ALLOWED_HOSTS="${DJANGO_ALLOWED_HOSTS:-localhost,127.0.0.1}"
export DJANGO_SECRET_KEY="${DJANGO_SECRET_KEY:-space-demo-secret-key}"
export FLAGSMITH_DOMAIN="${FLAGSMITH_DOMAIN:-127.0.0.1:8000}"
export USE_POSTGRES_FOR_ANALYTICS="${USE_POSTGRES_FOR_ANALYTICS:-true}"
export TASK_RUN_METHOD="${TASK_RUN_METHOD:-SYNCHRONOUSLY}"
export GUNICORN_WORKERS="${GUNICORN_WORKERS:-1}"
export GUNICORN_THREADS="${GUNICORN_THREADS:-2}"

# Run Flagsmith migrations & serve on its default internal port 8000
(cd /app && PYTHONPATH=/app flagsmith migrate-and-serve >/tmp/flagsmith.log 2>&1) &
FLAGSMITH_PID=$!

# Wait for Flagsmith API to become ready
i=0
until curl -sf http://127.0.0.1:8000/health >/dev/null 2>&1; do
  i=$((i + 1))
  if ! kill -0 "$FLAGSMITH_PID" 2>/dev/null; then
    echo "Flagsmith exited unexpectedly:" >&2
    cat /tmp/flagsmith.log >&2 || true
    exit 1
  fi
  if [ "$i" -ge 90 ]; then
    echo "Timed out waiting for Flagsmith" >&2
    cat /tmp/flagsmith.log >&2 || true
    exit 1
  fi
  sleep 1
done

export FLAGSMITH_URL="http://127.0.0.1:8000"
export FLAGSMITH_AUTO_BOOTSTRAP="true"
APP_PORT="${SPACE_PORT:-7860}"
export INCIDENT_APP_URL="http://127.0.0.1:${APP_PORT}"

cd /opt/incident-replay
/opt/incident-replay/.venv/bin/python -m incident_replay.flagsmith_client bootstrap-http \
  --flagsmith-url "$FLAGSMITH_URL" \
  --app-url "$INCIDENT_APP_URL"

exec /opt/incident-replay/.venv/bin/uvicorn incident_replay.app:app --host 0.0.0.0 --port "$APP_PORT"
