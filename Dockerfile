# syntax=docker/dockerfile:1

############################
# Builder: install deps
############################
FROM python:3.12-slim AS builder

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    POETRY_VERSION=2.3.3 \
    POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_IN_PROJECT=true

RUN pip install "poetry==${POETRY_VERSION}"

WORKDIR /app

# Install dependencies first to leverage Docker layer caching.
COPY pyproject.toml poetry.lock ./
RUN poetry install --only main --no-root

############################
# Runtime
############################
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    PATH="/app/.venv/bin:$PATH"

# Create an unprivileged user.
RUN groupadd --system app && useradd --system --gid app --home /app app

WORKDIR /app

# Copy the virtual environment built in the previous stage.
COPY --from=builder /app/.venv /app/.venv

# Copy application code and migration assets.
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./
COPY entrypoint.sh ./

RUN chmod +x entrypoint.sh && chown -R app:app /app
USER app

EXPOSE 8000

ENTRYPOINT ["./entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
