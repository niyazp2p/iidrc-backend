#!/usr/bin/env bash
set -e

echo "Running Alembic migrations..."
python -m alembic upgrade head

echo "Seeding RBAC roles and permissions..."
python -m app.scripts.seed_rbac

echo "Seeding initial Super Admin (if absent)..."
python -m app.scripts.seed_superadmin

echo "Starting FastAPI server..."
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips="*"