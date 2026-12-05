"""Тесты эскалации на человека: адаптер, тул и эндпоинты РОПа.

Проверяется дедуп открытых эскалаций по причине, изоляция по тенанту,
создание через клиентский API и закрытие менеджером (fail-closed без
ключа администратора).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.cart_service import CartService
from app.catalog import Catalog
from app.config import Settings
from app.db import connect, init_schema, load_kb_articles, reset_and_seed
from app.hitl_service import HitlService
from app.main import create_app
from app.ports import (
    SqliteDialogStore,
    SqliteEscalationAdapter,
    SqliteFtsKnowledgeAdapter,
    SqliteInventoryAdapter,
)
from app.tools import ToolRouter

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
PRIMARY = "qwen/qwen3.6-35b-a3b"
POLZA_KEY = "test-polza-key-secret"
MCP_TOKEN = "test-mcp-token-secret"
ADMIN_KEY = "test-admin-key-secret"
SESSION = "s-escalation"


def _completion(content: str = "Здравствуйте!") -> dict[str, Any]:
    return {
        "choices": [{"message": {"content": content}}],
        "usage": {"cost_rub": 0.01},
        "model": PRIMARY,
    }


def _llm_handler(
    script: list[dict[str, Any]] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    remaining = list(script or [_completion()])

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


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = dict(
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
        static_dir=tmp_path / "static",
        demo_site_dir=tmp_path / "demo_site",
    )
    base.update(overrides)
    return Settings(**base)


def _make_app(
    settings: Settings, llm_script: list[dict[str, Any]] | None = None
) -> FastAPI:
    return create_app(
        settings,
        mcp_transport=httpx.MockTransport(_mcp_handler),
        llm_transport=httpx.MockTransport(_llm_handler(llm_script)),
    )


async def _client(
    app: FastAPI, headers: dict[str, str] | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers=headers or {},
        ) as client:
            yield client


# --- адаптер и тул ---------------------------------------------------------


@pytest.fixture()
def conn(tmp_path: Path, catalog: Catalog) -> sqlite3.Connection:
    connection = connect(tmp_path / "data" / "app.db")
    init_schema(connection)
    reset_and_seed(connection, catalog, load_kb_articles(CONFIG_DIR / "kb.json"))
    yield connection
    connection.close()


@pytest.fixture()
def router(conn: sqlite3.Connection, catalog: Catalog) -> ToolRouter:
    carts = CartService(conn, catalog)
    return ToolRouter(
        carts,
        SqliteFtsKnowledgeAdapter(conn),
        SqliteInventoryAdapter(conn),
        catalog,
        HitlService(conn, catalog, carts, None, None),
    )


def test_list_open_isolated_by_tenant(conn: sqlite3.Connection) -> None:
    """list_open с тенантом не показывает чужие эскалации."""
    adapter = SqliteEscalationAdapter(conn)
    adapter.create("lumber", "s-1", "client_request")
    adapter.create("tiles", "s-2", "client_request")

    lumber = adapter.list_open("lumber")
    assert len(lumber) == 1
    assert lumber[0].session_id == "s-1"
    assert len(adapter.list_open()) == 2


async def test_tool_creates_escalation(
    router: ToolRouter, conn: sqlite3.Connection
) -> None:
    """Тул создаёт открытую эскалацию и не возвращает контакт."""
    dialog = SqliteDialogStore(conn)
    dialog.ensure_session(SESSION, tenant_id="lumber")
    dialog.set_contact(SESSION, "Иван", "+79000000000")

    result = await router.dispatch(
        "escalate_to_manager",
        {"reason": "жалоба", "summary": "Клиент недоволен сроком"},
        SESSION,
    )

    assert result["status"] == "escalated"
    assert result["escalation_id"]
    assert "client_contact" not in result
    stored = SqliteEscalationAdapter(conn).list_open("lumber")
    assert len(stored) == 1
    assert stored[0].reason == "жалоба"
    assert stored[0].summary == "Клиент недоволен сроком"
    assert stored[0].client_contact == "+79000000000"


async def test_tool_escalation_dedup_by_reason(
    router: ToolRouter, conn: sqlite3.Connection
) -> None:
    """Повторный вызов с той же причиной возвращает ту же заявку."""
    dialog = SqliteDialogStore(conn)
    dialog.ensure_session(SESSION, tenant_id="lumber")

    first = await router.dispatch("escalate_to_manager", {"reason": "спор"}, SESSION)
    second = await router.dispatch(
        "escalate_to_manager", {"reason": "спор"}, SESSION
    )

    assert first["escalation_id"] == second["escalation_id"]
    stored = SqliteEscalationAdapter(conn).list_open()
    assert len(stored) == 1


# --- HTTP -----------------------------------------------------------------


async def test_api_escalate_and_dashboard(tmp_path: Path) -> None:
    """POST эскалации 200, неизвестная сессия 404, дашборд видит открытые."""
    app = _make_app(_settings(tmp_path))
    async for client in _client(app, {"X-Admin-Key": ADMIN_KEY}):
        SqliteDialogStore(app.state.conn).ensure_session(SESSION)

        created = await client.post(
            f"/api/sessions/{SESSION}/escalate",
            json={"reason": "нужен человек", "summary": "хочу поговорить"},
        )
        assert created.status_code == 200, created.text
        payload = created.json()
        assert payload["status"] == "open"

        missing = await client.post(
            "/api/sessions/no-such-session/escalate", json={}
        )
        assert missing.status_code == 404

        dashboard = await client.get("/api/rop/dashboard")
        assert dashboard.status_code == 200
        data = dashboard.json()
        assert data["escalations_open"] == 1
        assert data["escalations"][0]["escalation_id"] == payload["escalation_id"]


async def test_resolve_requires_admin_and_clears_list(tmp_path: Path) -> None:
    """resolve закрывает заявку под ключом; без ключа 503/401, чужой id 404."""
    app = _make_app(_settings(tmp_path))
    async for client in _client(app, {"X-Admin-Key": ADMIN_KEY}):
        SqliteDialogStore(app.state.conn).ensure_session(SESSION)
        created = await client.post(f"/api/sessions/{SESSION}/escalate", json={})
        escalation_id = created.json()["escalation_id"]

        wrong = await client.post(
            f"/api/rop/escalations/{escalation_id}/resolve",
            json={"note": "x"},
            headers={"X-Admin-Key": "wrong-key"},
        )
        assert wrong.status_code == 401

        unknown = await client.post(
            "/api/rop/escalations/nope/resolve", json={}
        )
        assert unknown.status_code == 404

        resolved = await client.post(
            f"/api/rop/escalations/{escalation_id}/resolve",
            json={"note": "перезвонили"},
        )
        assert resolved.status_code == 200, resolved.text
        body = resolved.json()
        assert body["status"] == "resolved"
        assert body["resolved_at"]

        listing = await client.get("/api/rop/escalations")
        assert listing.json()["items"] == []


async def test_resolve_fail_closed_without_admin_key(tmp_path: Path) -> None:
    """Пустой MANAGER_API_KEY закрывает resolve: 503 (fail-closed)."""
    app = _make_app(_settings(tmp_path, admin_api_key=""))
    async for client in _client(app):
        SqliteDialogStore(app.state.conn).ensure_session(SESSION)
        response = await client.post("/api/rop/escalations/any/resolve", json={})
        assert response.status_code == 503