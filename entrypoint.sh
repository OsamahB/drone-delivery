#!/bin/sh
set -e

echo "Checking database and redis connections..."
python -m app.pre_start

echo "Running database migrations..."
alembic upgrade head

echo "Starting application..."
exec "$@"
