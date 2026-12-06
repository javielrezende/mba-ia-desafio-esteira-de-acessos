FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# The virtualenv lives outside /app so a bind mount of the source never hides it.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_FROZEN=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --no-install-project

COPY . .
RUN uv sync

EXPOSE 8000

# Exec form: uvicorn is PID 1 and receives Ctrl+C / SIGTERM directly.
CMD ["uvicorn", "web:app", "--host", "0.0.0.0", "--port", "8000"]
