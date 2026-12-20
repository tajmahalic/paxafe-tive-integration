# The Integration API. Locked dependencies only (uv.lock), no dev tools, non-root.
FROM python:3.12-slim AS base
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY app ./app
COPY migrations ./migrations
COPY scripts ./scripts

# Render SSH (used to issue API keys inside the private network) needs the running
# user to have a shell and a ~/.ssh directory; it adds the authorized keys itself.
RUN useradd --system --uid 10001 --create-home --shell /bin/bash api \
    && install -d -m 0700 -o api -g api /home/api/.ssh
USER api
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000
# Applies pending migrations (safe to re-run), then serves. PORT is set by Render.
CMD ["sh", "-c", "python scripts/migrate.py && exec uvicorn --factory app.api.main:create_app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
