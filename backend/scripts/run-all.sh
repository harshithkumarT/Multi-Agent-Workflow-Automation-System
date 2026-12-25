#!/bin/sh
# Runs the whole backend in one container: migrations, then the Celery worker (with
# the beat scheduler inside it) next to the API. For hosts whose free plan offers a
# single web service and no background workers (backend/render.free.yaml).
#
# One small container does three jobs here, so this is for demos, not for load:
# docker-compose.yml and backend/render.yaml run them as separate services.
set -eu

alembic upgrade head

# Exactly one beat: this container is the only scheduler. The solo pool runs jobs in
# the worker's own process, which saves about 100 MB against a forked child and keeps
# the three processes inside 512 MB. Its price: Celery's time limits do not apply, so
# a stuck job is bounded only by the LLM, search and SMTP timeouts.
celery -A app.worker worker --beat --schedule=/tmp/celerybeat-schedule \
    --loglevel=INFO --pool=solo &
worker=$!

uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --timeout-graceful-shutdown 5 &
api=$!

stop() {
    # SIGQUIT is Celery's cold shutdown: unfinished jobs go back to the queue.
    kill -TERM "$api" 2>/dev/null || true
    kill -QUIT "$worker" 2>/dev/null || true
    wait
    exit "${1:-0}"
}
trap 'stop 0' TERM INT

# If either process dies, stop the other and exit, so the host restarts both.
while kill -0 "$worker" 2>/dev/null && kill -0 "$api" 2>/dev/null; do
    sleep 2
done
echo "a backend process exited; stopping the container" >&2
stop 1
