"""Тесты клиента Polza LLM: RU-allowlist, fallback и санитизация логов.

Сетевые сбои моделируются `httpx.MockTransport`; живой вызов primary
проверяется отдельным тестом с маркером `live`.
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
    RU_ALLOWLIST,
    LlmNotAllowedError,
    LlmUnavailableError,
    PolzaLlmClient,
)
from app.observability import recent_calls

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
API_KEY = "test-polza-key-secret"
PRIMARY = "qwen/qwen3.6-35b-a3b"
BACKUP = "deepseek/deepseek-v3.2"


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    connection = connect(tmp_path / "data" / "app.db")
    init_schema(connection)
    yield connection
    connection.close()


def _settings(tmp_path: Path, primary: str = PRIMARY, backup: str = BACKUP) -> Settings:
    return Settings(
        polza_api_key=API_KEY,
        polza_base_url="https://polza.test/api/v1",
        llm_primary_model=primary,
        llm_fallback_model=backup,
        yookassa_mcp_token="test-mcp-token",
        db_path=tmp_path / "data" / "app.db",
        catalog_path=CONFIG_DIR / "catalog.json",
        kb_path=CONFIG_DIR / "kb.json",
    )


def _completion(content: str = "Привет", model: str = PRIMARY) -> dict[str, Any]:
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


async def test_primary_success(tmp_path: Path, conn: sqlite3.Connection) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_completion())

    client = _make_client(_settings(tmp_path), conn, handler)
    try:
        result = await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()

    assert result.content == "Привет"
    assert result.model == PRIMARY
    assert result.provider == "yandex"
    assert result.fallback_used is False
    assert result.cost_rub == pytest.approx(0.12)
    assert result.tool_calls[0]["function"]["name"] == "get_cart"


async def test_primary_failure_falls_back(tmp_path: Path, conn: sqlite3.Connection) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        seen.append(model)
        if model == PRIMARY:
            return httpx.Response(500)
        return httpx.Response(200, json=_completion(model=BACKUP))

    client = _make_client(_settings(tmp_path), conn, handler)
    try:
        result = await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()

    assert result.model == BACKUP
    assert result.fallback_used is True
    assert seen == [PRIMARY, PRIMARY, BACKUP]
    logs = recent_calls(conn)
    assert logs[0]["fallback_used"] is True
    assert logs[0]["status"] == "ok"


async def test_non_ru_model_rejected(tmp_path: Path, conn: sqlite3.Connection) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("запрос не должен уходить")

    client = _make_client(
        _settings(tmp_path, primary="openai/gpt-oss-120b"), conn, handler
    )
    try:
        with pytest.raises(LlmNotAllowedError):
            await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()


async def test_precheck_rejection_logged_as_error(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """Отказ до HTTP-вызова (модель вне allowlist) тоже виден в журнале."""
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("запрос не должен уходить")

    client = _make_client(
        _settings(tmp_path, primary="openai/gpt-oss-120b"), conn, handler
    )
    try:
        with pytest.raises(LlmNotAllowedError):
            await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()

    logs = recent_calls(conn)
    assert logs
    assert logs[0]["service"] == "llm"
    assert logs[0]["tool_name"] == "openai/gpt-oss-120b"
    assert logs[0]["status"] == "error"
    assert logs[0]["latency_ms"] == 0
    assert "allowlist" in logs[0]["error_text"]


async def test_both_fail_raises_unavailable(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = _make_client(_settings(tmp_path), conn, handler)
    try:
        with pytest.raises(LlmUnavailableError):
            await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()


async def test_request_body_has_provider_only(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json=_completion())

    client = _make_client(_settings(tmp_path), conn, handler)
    try:
        await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()

    assert captured["provider"] == {"only": ["yandex"], "allow_fallbacks": False}
    assert captured["max_tokens"] == 4000
    assert captured["temperature"] == 0.5


async def test_log_has_no_content_or_key(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_completion())

    client = _make_client(_settings(tmp_path), conn, handler)
    try:
        await client.chat(
            [{"role": "user", "content": "Секретный текст клиента"}],
            tools=[{"type": "function", "function": {"name": "get_cart"}}],
        )
    finally:
        await client.aclose()

    logs = recent_calls(conn)
    dumped = json.dumps(logs[0]["params"], ensure_ascii=False)
    assert "Секретный текст клиента" not in dumped
    assert API_KEY not in dumped
    assert logs[0]["params"]["message_count"] == 1
    assert logs[0]["params"]["tool_names"] == ["get_cart"]


def test_allowlist_excludes_gpt_oss() -> None:
    assert "openai/gpt-oss-120b" not in RU_ALLOWLIST
    assert RU_ALLOWLIST[PRIMARY] == "yandex"


async def test_response_provider_mismatch_rejected(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """Регрессия L1: ответ с чужим provider отклоняется (fail-closed)."""
    def handler(request: httpx.Request) -> httpx.Response:
        payload = _completion()
        payload["provider"] = "some-other"
        return httpx.Response(200, json=payload)

    client = _make_client(_settings(tmp_path), conn, handler)
    try:
        with pytest.raises(LlmNotAllowedError):
            await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()


async def test_provider_mismatch_logged_as_error(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """Регрессия N1: отклонение по RU-allowlist пишется в журнал как error."""
    def handler(request: httpx.Request) -> httpx.Response:
        payload = _completion()
        payload["provider"] = "other"
        return httpx.Response(200, json=payload)

    client = _make_client(_settings(tmp_path), conn, handler)
    try:
        with pytest.raises(LlmNotAllowedError):
            await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()

    logs = recent_calls(conn)
    assert logs
    assert logs[0]["status"] == "error"
    assert logs[0]["error_text"]
    assert "other" in logs[0]["error_text"]


async def test_response_provider_match_accepted(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """Поле provider с тем же значением не мешает ответу."""
    def handler(request: httpx.Request) -> httpx.Response:
        payload = _completion()
        payload["provider"] = "yandex"
        return httpx.Response(200, json=payload)

    client = _make_client(_settings(tmp_path), conn, handler)
    try:
        result = await client.chat([{"role": "user", "content": "Привет"}])
    finally:
        await client.aclose()

    assert result.content == "Привет"


def test_error_detail_logs_only_message() -> None:
    """Регрессия L2: в лог идёт только error.message, без metadata.raw и тела."""
    response = httpx.Response(
        400,
        json={
            "error": {
                "message": "bad request",
                "metadata": {"raw": "Секретный текст клиента"},
            }
        },
    )
    detail = PolzaLlmClient._error_detail(response)  # noqa: SLF001
    assert detail == "bad request"
    assert "Секретный текст клиента" not in detail


def test_error_detail_empty_without_message() -> None:
    """Без error.message диагностика пустая — тело ответа не эхом."""
    response = httpx.Response(400, text="Секретный текст клиента")
    assert PolzaLlmClient._error_detail(response) == ""  # noqa: SLF001
    no_message = httpx.Response(400, json={"error": {"metadata": {"raw": "x"}}})
    assert PolzaLlmClient._error_detail(no_message) == ""  # noqa: SLF001


async def test_phone_and_email_masked_in_payload(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """ПД клиента уходят в LLM замаскированными (152-ФЗ)."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json=_completion())

    client = _make_client(_settings(tmp_path), conn, handler)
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


async def test_tool_call_arguments_masked_in_payload(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """Строковые аргументы tool_calls маскируются, структура остаётся валидной."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json=_completion())

    arguments = json.dumps({"phone": "+79991234567"}, ensure_ascii=False)
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "save_contact", "arguments": arguments},
                }
            ],
        }
    ]

    client = _make_client(_settings(tmp_path), conn, handler)
    try:
        await client.chat(messages)
    finally:
        await client.aclose()

    sent_call = captured["messages"][0]["tool_calls"][0]
    sent_args = json.loads(sent_call["function"]["arguments"])
    assert sent_args == {"phone": "[PHONE_REDACTED]"}
    # Исходные сообщения не изменились (маскируется только исходящий payload).
    assert json.loads(messages[0]["tool_calls"][0]["function"]["arguments"]) == {
        "phone": "+79991234567"
    }


async def test_pii_mask_logs_counts_without_content(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    """В лог идут только счётчики маскирования, без содержимого сообщений."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_completion())

    client = _make_client(_settings(tmp_path), conn, handler)
    try:
        await client.chat([{"role": "user", "content": "тел +79991234567"}])
    finally:
        await client.aclose()

    logs = recent_calls(conn)
    params = logs[0]["params"]
    assert params["pii_masked"] == {"phone": 1}
    dumped = json.dumps(params, ensure_ascii=False)
    assert "79991234567" not in dumped


@pytest.mark.live
async def test_live_llm_primary() -> None:
    """Живой короткий чат primary: непустой content или tool_calls."""
    from app.config import load_settings

    live = load_settings()
    connection = connect(live.db_path)
    init_schema(connection)
    client = PolzaLlmClient(live, connection)
    try:
        result = await client.chat(
            [{"role": "user", "content": "Ответь одним словом: привет"}],
        )
        # max_tokens не занижаем: yandex-qwen всегда тратит бюджет на reasoning
        # (дефолт клиента 4000); при 200 токенах content остаётся пустым.
        assert result.content or result.tool_calls
    finally:
        await client.aclose()
        connection.close()