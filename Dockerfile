FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /uvx /bin/

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY fixtures ./fixtures
COPY captures/.gitkeep ./captures/.gitkeep

RUN uv sync --frozen --no-dev

EXPOSE 18721

CMD ["sh", "-c", "uv run --no-dev uvicorn incident_replay.app:app --host 0.0.0.0 --port ${PORT:-18721}"]
