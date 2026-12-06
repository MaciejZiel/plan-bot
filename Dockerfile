# syntax=docker/dockerfile:1

FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.18 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --extra postgres --extra discord --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --extra postgres --extra discord --no-editable

FROM python:3.12-slim
RUN useradd --create-home --uid 10001 planbot \
    && mkdir /data \
    && chown planbot /data
COPY --from=build /app/.venv /app/.venv
# DATABASE_URL is an absolute path into the volume. A relative one from .env would
# resolve against WORKDIR (/data/data/...), so .env.example leaves it unset.
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    DATABASE_URL=sqlite+aiosqlite:////data/plan-bot.db \
    PLAN_BOT_HEARTBEAT_FILE=/tmp/plan-bot.heartbeat
USER planbot
WORKDIR /data
VOLUME ["/data"]
# Healthy while the scheduler keeps finishing ticks (each one queries the database);
# see `plan-bot healthcheck`.
HEALTHCHECK --interval=60s --timeout=10s --start-period=120s --retries=3 \
    CMD ["plan-bot", "healthcheck"]
ENTRYPOINT ["plan-bot"]
CMD ["run"]
