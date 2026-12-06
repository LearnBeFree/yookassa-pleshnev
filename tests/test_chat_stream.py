"""Тесты SSE-чата: индикаторы инструментов и финальный `done`.

LLM подменяется скриптованным `httpx.MockTransport`; сценарий — один вызов
инструмента базы знаний без денежного пути, поэтому MCP не участвует.
Проверяются формат событий, набор ключей `done` и те же коды валидации,
что у обычного `/api/chat`.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.config import Settings
from app.main import create_app

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
PRIMARY = "qwen/qwen3.6-35b-a3b"
POLZA_KEY = "test-polza-key-secret"
MCP_TOKEN = "test-mcp-token-secret"
ADMIN_KEY = "test-admin-key"
ADMIN_HEADERS = {"X-Admin-Key": ADMIN_KEY}


def _tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "call-1",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _completion(
    content: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {"content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "choices": [{"message": message}],
        "usage": {"cost_rub": 0.01},
        "model": PRIMARY,
    }


def _llm_handler(script: list[dict[str, Any]]) -> Callable[[httpx.Request], httpx.Response]:
    remaining = list(script)

    def handler(request: httpx.Request) -> httpx.Response:
        if not remaining:
            raise AssertionError("LLM вызван больше раз, чем задано в скрипте")
        return httpx.Response(200, json=remaining.pop(0))

    return handler


def _mcp_handler(request: httpx.Request) -> httpx.Response:
    method = str(json.loads(request.content).get("method", ""))
    if method == "initialize":
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "x"}}
        )
    if method == "notifications/initialized":
        return httpx.Response(202)
    raise AssertionError(method)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        polza_api_key=POLZA_KEY,
        polza_base_url="https://polza.test/api/v1",
        llm_primary_model=PRIMARY,
        yookassa_mcp_token=MCP_TOKEN,
        yookassa_mcp_url="https://mcp.test",
        autonomy_enabled=False,
        admin_api_key=ADMIN_KEY,
        db_path=tmp_path / "data" / "app.db",
        catalog_path=CONFIG_DIR / "catalog.json",
        kb_path=CONFIG_DIR / "kb.json",
    )


def _app(tmp_path: Path, script: list[dict[str, Any]]) -> FastAPI:
    return create_app(
        _settings(tmp_path),
        mcp_transport=httpx.MockTransport(_mcp_handler),
        llm_transport=httpx.MockTransport(_llm_handler(script)),
    )


async def _client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client


def _events(body: str) -> list[tuple[str, dict[str, Any]]]:
    """Разобрать SSE-тело на пары (событие, JSON)."""
    parsed: list[tuple[str, dict[str, Any]]] = []
    event = ""
    for line in body.splitlines():
        if line.startswith("event: "):
            event = line[len("event: ") :]
        elif line.startswith("data: "):
            parsed.append((event, json.loads(line[len("data: ") :])))
    return parsed


@pytest.fixture()
def script() -> list[dict[str, Any]]:
    return [
        _completion(
            tool_calls=[_tool_call("search_knowledge_base", {"query": "зазор"})]
        ),
        _completion(content="Зазор 5 мм."),
    ]


async def test_stream_emits_status_and_done(
    tmp_path: Path, script: list[dict[str, Any]]
) -> None:
    """Поток отдаёт `status` по инструменту и `done` с ключами `/api/chat`."""
    app = _app(tmp_path, script)
    async for client in _client(app):
        response = await client.post(
            "/api/chat/stream", json={"message": "Какой зазор нужен?"}
        )

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache"

        events = _events(response.text)
        kinds = [kind for kind, _ in events]
        assert "status" in kinds
        assert kinds[-1] == "done"

        status = dict(events)["status"]
        assert status["tool"] == "search_knowledge_base"
        assert status["message"] == "Ищу в базе знаний…"

        done = dict(events)["done"]
        assert set(done) == {
            "session_id",
            "content",
            "steps",
            "degraded",
            "tool_trace",
        }
        assert done["content"] == "Зазор 5 мм."
        assert done["tool_trace"][0]["tool"] == "search_knowledge_base"


async def test_stream_empty_message_is_400(
    tmp_path: Path, script: list[dict[str, Any]]
) -> None:
    app = _app(tmp_path, script)
    async for client in _client(app):
        response = await client.post("/api/chat/stream", json={"message": "   "})
        assert response.status_code == 400


async def test_stream_rejects_rop_session(
    tmp_path: Path, script: list[dict[str, Any]]
) -> None:
    app = _app(tmp_path, script)
    async for client in _client(app):
        response = await client.post(
            "/api/chat/stream", json={"message": "привет", "session_id": "rop-1"}
        )
        assert response.status_code == 409


class _ExplodingAgent:
    """Агент, падающий неожиданной ошибкой с «секретом» внутри текста."""

    async def chat(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret-internal")


async def test_stream_error_event_hides_internal_details(
    tmp_path: Path, script: list[dict[str, Any]]
) -> None:
    """`event: error` отдаёт общий текст, а не сообщение исключения."""
    app = _app(tmp_path, script)
    async for client in _client(app):
        # Ошибка вне ожидаемых доменных исключений: проверяем, что клиенту
        # не утекает текст исключения, а уходит общий STREAM_ERROR_TEXT.
        app.state.runtimes["lumber"].agent = _ExplodingAgent()
        response = await client.post(
            "/api/chat/stream", json={"message": "привет"}
        )

        assert response.status_code == 200
        events = _events(response.text)
        assert events[-1][0] == "error"
        assert "secret-internal" not in response.text
        assert events[-1][1]["detail"]

# --- SSE-чат РОПа ---------------------------------------------------------


async def test_rop_stream_emits_done(tmp_path: Path) -> None:
    """`/api/rop/chat/stream` отдаёт `text/event-stream` и финальный `done`."""
    app = _app(tmp_path, [_completion("Диалогов за сутки: 0")])
    async for client in _client(app):
        response = await client.post(
            "/api/rop/chat/stream",
            json={"message": "Сколько диалогов?"},
            headers=ADMIN_HEADERS,
        )

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache"

        events = _events(response.text)
        kinds = [kind for kind, _ in events]
        assert kinds[-1] == "done"
        done = dict(events)["done"]
        assert done["session_id"].startswith("rop-")
        assert done["content"] == "Диалогов за сутки: 0"


async def test_rop_stream_empty_message_is_400(tmp_path: Path) -> None:
    app = _app(tmp_path, [_completion()])
    async for client in _client(app):
        response = await client.post(
            "/api/rop/chat/stream",
            json={"message": "   "},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 400


async def test_rop_stream_rejects_client_session(tmp_path: Path) -> None:
    """Клиентский session_id без префикса `rop-` — 400, LLM не вызывается."""
    app = _app(tmp_path, [])
    async for client in _client(app):
        response = await client.post(
            "/api/rop/chat/stream",
            json={"message": "Привет", "session_id": "client-1"},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 400
        assert "rop-" in response.json()["detail"]
