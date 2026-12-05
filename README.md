# agent-kassa

Агентная касса для сложного SMB-ритейла (расчётные товары) с финансовым контуром на MCP ЮKassa.

## Стек

Python 3.11+ / FastAPI, SQLite, LLM через Polza (`https://polza.ai/api/v1`), MCP ЮKassa.

## Запуск

```bash
uv sync --extra dev
cp .env.example .env   # заполнить секреты
.venv/bin/uvicorn app.main:app --port 8000
```

## Проверки

```bash
.venv/bin/python -m pytest -q -m "not live"
.venv/bin/ruff check app tests
.venv/bin/mypy app
```