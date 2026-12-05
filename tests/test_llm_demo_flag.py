"""Тесты opt-in флага для не-RU демо-модели (`APP_LLM_ALLOW_NON_RU_DEMO`).

Проверяют, что fail-closed RU-контур по умолчанию не меняется, а демо-флаг
разрешает ровно одну модель из `DEMO_NON_RU_ALLOWLIST` без `provider.only`
и с `reasoning_effort`, сохраняя маскирование ПД. Сети нет: `httpx.MockTransport`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.db import connect, init_schema
from app.llm_client import (
    DEMO_NON_RU_ALLOWLIST,
    DEMO_NON_RU_PROVIDER_LABEL,
    LlmNotAllowedError,
    PolzaLlmClient,
)
from app.observability import recent_calls

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
API_KEY = "test-polza-key-secret"
RU_PRIMARY = "qwen/qwen3.6-35b-a3b"
RU_BACKUP = "deepseek/deepseek-v3.2"
DEMO_MODEL = "deepseek/deepseek-v4.1-flash-1017"


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    connection = connect(tmp_path / "data" / "app.db")
    init_schema(connection)
    yield connection
    connection.close()


def _settings(
    tmp_path: Path,
    *,
    primary: str = RU_PRIMARY,
    backup: str = RU_BACKUP,
    allow_demo: bool = False,
) -> Settings:
    return Settings(
        polza_api_key=API_KEY,
        polza_base_url="https://polza.test/api/v1",
        llm_primary_model=primary,
        llm_fallback_model=backup,
        llm_allow_non_ru_demo=allow_demo,
        yookassa_mcp_token="test-mcp-token",
        db_path=tmp_path / "data" / "app.db",
        catalog_path=CONFIG_DIR / "catalog.json",
        kb_path=CONFIG_DIR / "kb.json",
    )


def _completion(content: str = "Привет", model: str = RU_PRIMARY) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "content": content,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "get_cart", "arguments": "{}"},
                        }
                    ],
                }
            }
        ],
        "usage": {"cost_rub": 0.12},
        "model": model,
    }


def _make_client(
    settings: Settings,
    conn: sqlite3.Connection,
    handler: Callable[[httpx.Request], httpx.Response],
) -> PolzaLlmClient:
    return PolzaLlmClient(settings, conn, transport=httpx.MockTransport(handler))


def test_demo_model_in_allowlist() -> None:
    assert DEMO_MODEL in DEMO_NON_RU_ALLOWLIST


async def test_demo_flag_off_rejects_before_http(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """Флаг выключен: демо-модель отклоняется, HTTP не уходит, лог — error."""
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("запрос не должен уходить")

    client = _make_client(
        _settings(tmp_path, primary=DEMO_MODEL, allow_demo=False), conn, handler
    )
    try:
        with pytest.raises(LlmNotAllowedError):
            await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()

    logs = recent_calls(conn)
    assert logs
    assert logs[0]["service"] == "llm"
    assert logs[0]["status"] == "error"
    assert logs[0]["latency_ms"] == 0
    assert "allowlist" in logs[0]["error_text"]


async def test_demo_flag_on_allows_without_provider_only(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """Флаг включён: вызов уходит без provider.only, с reasoning_effort."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        payload = _completion(model=DEMO_MODEL)
        # Демо-режим не фиксирует провайдера: чужое имя в ответе не отклоняем.
        payload["provider"] = "deepseek"
        return httpx.Response(200, json=payload)

    client = _make_client(
        _settings(tmp_path, primary=DEMO_MODEL, allow_demo=True), conn, handler
    )
    try:
        result = await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()

    assert "provider" not in captured
    assert "reasoning_effort" in captured
    assert result.provider == DEMO_NON_RU_PROVIDER_LABEL
    assert result.model == DEMO_MODEL

    logs = recent_calls(conn)
    assert logs[0]["status"] == "ok"
    assert logs[0]["params"]["provider"] == DEMO_NON_RU_PROVIDER_LABEL


async def test_demo_flag_on_still_rejects_other_models(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """Флаг включён, но модели нет в демо-whitelist → отказ, HTTP не уходит."""
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("запрос не должен уходить")

    client = _make_client(
        _settings(tmp_path, primary="openai/gpt-4o", allow_demo=True), conn, handler
    )
    try:
        with pytest.raises(LlmNotAllowedError):
            await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()


async def test_ru_model_unchanged_when_flag_on(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """RU-модель при включённом флаге: provider.only без reasoning_effort."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json=_completion(model=RU_PRIMARY))

    client = _make_client(
        _settings(tmp_path, primary=RU_PRIMARY, allow_demo=True), conn, handler
    )
    try:
        result = await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()

    assert captured["provider"] == {"only": ["yandex"], "allow_fallbacks": False}
    assert "reasoning_effort" not in captured
    assert result.provider == "yandex"


async def test_demo_mode_masks_pii(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """PII-маскирование работает и в демо-режиме (152-ФЗ)."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json=_completion(model=DEMO_MODEL))

    client = _make_client(
        _settings(tmp_path, primary=DEMO_MODEL, allow_demo=True), conn, handler
    )
    try:
        await client.chat(
            [
                {
                    "role": "user",
                    "content": "Телефон +7 (999) 123-45-67, почта client@example.com",
                }
            ]
        )
    finally:
        await client.aclose()

    body = json.dumps(captured, ensure_ascii=False)
    assert "+7 (999) 123-45-67" not in body
    assert "client@example.com" not in body
    assert "[PHONE_REDACTED]" in body
    assert "[EMAIL_REDACTED]" in body


async def test_demo_failure_falls_back_to_ru(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """Сбой демо-модели (500) → обычный RU-fallback, флаг fallback не врёт."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        seen.append(model)
        if model == DEMO_MODEL:
            return httpx.Response(500)
        return httpx.Response(200, json=_completion(model=RU_BACKUP))

    client = _make_client(
        _settings(tmp_path, primary=DEMO_MODEL, backup=RU_BACKUP, allow_demo=True),
        conn,
        handler,
    )
    try:
        result = await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()

    assert result.model == RU_BACKUP
    assert result.provider == "yandex"
    assert result.fallback_used is True
    assert seen == [DEMO_MODEL, DEMO_MODEL, RU_BACKUP]
    logs = recent_calls(conn)
    assert logs[0]["status"] == "ok"
    assert logs[0]["fallback_used"] is True