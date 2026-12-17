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
# Playwright's bundled Node needs libatomic1, which python:3.12-slim lacks; install it first
# (otherwise: "libatomic.so.1: cannot open shared object file", exit 127).
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && /app/.venv/bin/playwright install --with-deps chromium

RUN useradd --create-home newsroom
USER newsroom
ENV PATH="/app/.venv/bin:$PATH"

# Apply migrations, then run the daily pipeline. Override CMD for one-off commands.
CMD ["sh", "-c", "alembic upgrade head && newsroom run"]
