#!/usr/bin/env bash
set -e

MODE="${1:-worker}"
QUEUES="${CELERY_QUEUES:-critical,emails,imports,documents,reports}"
CONCURRENCY="${CELERY_CONCURRENCY:-2}"
MAX_TASKS="${CELERY_MAX_TASKS_PER_CHILD:-50}"
LOG_LEVEL="${CELERY_LOG_LEVEL:-info}"

case "$MODE" in
  worker)
    echo "Starting Celery worker on queues: ${QUEUES} (concurrency=${CONCURRENCY})"
    exec celery -A app.workers.celery_app worker \
      --loglevel="${LOG_LEVEL}" \
      --queues="${QUEUES}" \
      --concurrency="${CONCURRENCY}" \
      --max-tasks-per-child="${MAX_TASKS}" \
      --without-gossip --without-mingle
    ;;
  beat)
    echo "Starting Celery Beat scheduler (schedule file: /tmp/celerybeat-schedule)"
    exec celery -A app.workers.celery_app beat \
      --loglevel="${LOG_LEVEL}" \
      --schedule=/tmp/celerybeat-schedule
    ;;
  worker-beat)
    echo "Starting combined Celery worker + beat (single-instance dev/low-RAM mode)"
    exec celery -A app.workers.celery_app worker \
      --beat \
      --schedule=/tmp/celerybeat-schedule \
      --loglevel="${LOG_LEVEL}" \
      --queues="${QUEUES}" \
      --concurrency="${CONCURRENCY}" \
      --max-tasks-per-child="${MAX_TASKS}" \
      --without-gossip --without-mingle
    ;;
  flower)
    echo "Starting Flower monitoring on port ${FLOWER_PORT:-5555}"
    exec celery -A app.workers.celery_app flower \
      --port="${FLOWER_PORT:-5555}"
    ;;
  *)
    echo "Unknown mode '${MODE}'. Use: worker | beat | worker-beat | flower"
    exit 1
    ;;
esac