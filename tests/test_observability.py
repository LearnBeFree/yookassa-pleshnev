"""Тесты наблюдаемости: маскирование секретов и журнал внешних вызовов."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.observability import MASK, log_call, recent_calls, redact_params

_SCHEMA = """
CREATE TABLE IF NOT EXISTS external_call_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    service TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    params_json TEXT NOT NULL DEFAULT '{}',
    latency_ms INTEGER NOT NULL,
    status TEXT NOT NULL,
    fallback_used INTEGER NOT NULL DEFAULT 0,
    error_text TEXT
);
"""


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(tmp_path / "app.db")
    connection.row_factory = sqlite3.Row
    connection.executescript(_SCHEMA)
    connection.commit()
    yield connection
    connection.close()


def test_redact_flat_secret_keys() -> None:
    params = {
        "token": "abc",
        "api_key": "def",
        "APIKEY": "ghi",
        "client_secret": "jkl",
        "Authorization": "Bearer xyz",
        "password": "pwd",
        "sku": "DECK-45-140",
        "limit": 3,
    }
    redacted = redact_params(params)
    for key in ("token", "api_key", "APIKEY", "client_secret", "Authorization", "password"):
        assert redacted[key] == MASK
    assert redacted["sku"] == "DECK-45-140"
    assert redacted["limit"] == 3


def test_token_counters_not_masked() -> None:
    """Регрессия: max_tokens/prompt_tokens — метрики LLM, не секреты."""
    params = {"max_tokens": 4000, "prompt_tokens": 16, "token": "abc"}
    redacted = redact_params(params)
    assert redacted["max_tokens"] == 4000
    assert redacted["prompt_tokens"] == 16
    assert redacted["token"] == MASK


def test_redact_nested_structures() -> None:
    params = {
        "headers": {"Authorization": "Bearer abc.def-ghi", "Content-Type": "application/json"},
        "items": [
            {"name": "доска", "api_key": "secret-value"},
            {"name": "покраска", "note": "Bearer token123"},
        ],
        "nested": {"deeper": {"password": "qwerty", "ok": True}},
    }
    redacted = redact_params(params)
    assert redacted["headers"]["Authorization"] == MASK
    assert redacted["headers"]["Content-Type"] == "application/json"
    assert redacted["items"][0]["api_key"] == MASK
    assert redacted["items"][0]["name"] == "доска"
    assert redacted["items"][1]["note"] == "Bearer ***"
    assert redacted["nested"]["deeper"]["password"] == MASK
    assert redacted["nested"]["deeper"]["ok"] is True


def test_redact_bearer_in_string_values() -> None:
    params = {"header": "Bearer abc.def-ghi_123", "text": "токен Bearer xyz и всё"}
    redacted = redact_params(params)
    assert redacted["header"] == "Bearer ***"
    assert redacted["text"] == "токен Bearer *** и всё"


def test_redact_basic_in_string_values() -> None:
    token = "MTIzNDU2OnNlY3JldA=="
    params = {
        "header": f"Basic {token}",
        "text": f"заголовок Basic {token} и всё",
        "note": "Basic auth",
    }
    redacted = redact_params(params)
    assert redacted["header"] == "Basic ***"
    assert redacted["text"] == "заголовок Basic *** и всё"
    assert token not in json.dumps(redacted, ensure_ascii=False)
    # Слово без токена не трогаем.
    assert redacted["note"] == "Basic auth"


def test_redact_bearer_and_basic_together() -> None:
    params = {"mixed": "Bearer abc.def и Basic MTIzNDU2OnNlY3JldA=="}
    redacted = redact_params(params)
    assert redacted["mixed"] == "Bearer *** и Basic ***"


def test_token_counters_not_masked_after_basic_support() -> None:
    """Регрессия: счётчики токенов LLM по-прежнему не маскируются."""
    params = {"max_tokens": 4000, "completion_tokens": 12, "total_tokens": 4012}
    redacted = redact_params(params)
    assert redacted == params


def test_redact_does_not_mutate_input() -> None:
    params = {"token": "abc", "nested": {"api_key": "def"}}
    redact_params(params)
    assert params == {"token": "abc", "nested": {"api_key": "def"}}


def test_log_call_and_recent_calls(conn: sqlite3.Connection) -> None:
    log_call(
        conn,
        service="llm",
        tool_name="chat.completions",
        params={"model": "primary", "api_key": "super-secret", "messages": [{"role": "user"}]},
        latency_ms=120,
        status="ok",
    )
    log_call(
        conn,
        service="mcp",
        tool_name="create_payment",
        params={"amount": "10800.00", "token": "mcp-token"},
        latency_ms=340,
        status="error",
        fallback_used=True,
        error_text="timeout",
    )

    calls = recent_calls(conn)
    assert len(calls) == 2
    newest, oldest = calls
    assert newest["service"] == "mcp"
    assert newest["tool_name"] == "create_payment"
    assert newest["status"] == "error"
    assert newest["fallback_used"] is True
    assert newest["error_text"] == "timeout"
    assert newest["params"] == {"amount": "10800.00", "token": MASK}
    assert oldest["service"] == "llm"
    assert oldest["fallback_used"] is False
    assert oldest["params"]["api_key"] == MASK
    assert oldest["params"]["model"] == "primary"


def test_log_call_stores_no_secrets(conn: sqlite3.Connection) -> None:
    log_call(
        conn,
        service="mcp",
        tool_name="get_payment",
        params={"Authorization": "Bearer abc.def", "payment_id": "pay-1"},
        latency_ms=50,
        status="ok",
    )
    raw = conn.execute("SELECT params_json FROM external_call_logs").fetchone()[0]
    assert "abc.def" not in raw
    assert "Bearer abc" not in raw
    stored = json.loads(raw)
    assert stored["Authorization"] == MASK
    assert stored["payment_id"] == "pay-1"


def test_recent_calls_limit(conn: sqlite3.Connection) -> None:
    for index in range(5):
        log_call(
            conn,
            service="llm",
            tool_name=f"call-{index}",
            params={},
            latency_ms=index,
            status="ok",
        )
    calls = recent_calls(conn, limit=3)
    assert [call["tool_name"] for call in calls] == ["call-4", "call-3", "call-2"]