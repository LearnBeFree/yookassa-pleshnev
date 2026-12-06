# syntax=docker/dockerfile:1

# --- Сборка зависимостей -----------------------------------------------------
FROM python:3.12-slim AS builder

# `uv` кладём из официального образа (пин по digest — воспроизводимая сборка).
COPY --from=ghcr.io/astral-sh/uv@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

# Ставим только зависимости без самого проекта: слой кешируется отдельно
# от кода. Версии фиксирует `uv.lock` (`--frozen`): сборка не зависит от
# того, что вышло на PyPI после сдачи.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# --- Запуск ------------------------------------------------------------------
FROM python:3.12-slim AS runtime

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

RUN groupadd --system appuser \
    && useradd --system --gid appuser --no-create-home appuser

COPY --from=builder /app/.venv /app/.venv

# Копируем только то, что нужно для запуска приложения.
COPY app ./app
COPY config ./config
COPY demo_site ./demo_site
COPY scripts/_db_helper.py ./scripts/_db_helper.py

RUN mkdir -p /data && chown -R appuser:appuser /app /data

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]