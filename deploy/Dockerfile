# Production image: one command, `newsroom run`.
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv
WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY config ./config
COPY migrations ./migrations
COPY alembic.ini ./
RUN uv sync --frozen --no-dev

# Headless Chromium for the Snapchat news designs (1080×1920 PNGs), shared by all users.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN /app/.venv/bin/playwright install --with-deps chromium

RUN useradd --create-home newsroom
USER newsroom
ENV PATH="/app/.venv/bin:$PATH"

# Apply migrations, then run the daily pipeline. Override CMD for one-off commands.
CMD ["sh", "-c", "alembic upgrade head && newsroom run"]
