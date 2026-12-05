"""Тесты HTTP-слоя мультитенантности и демо-режима приложения.

Проверяется маршрутизация по тенантам (`/api/chat`, `/api/catalog`),
публичные профили, новые поля состояния заказа/корзины, флаг открытого
дашборда и честный статус МойСклад без ключа. LLM подменяется
скриптованным `httpx.MockTransport`.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.config import Settings
from app.db import utc_now_iso
from app.main import create_app
from app.ports import Order, SqliteDialogStore, SqliteOrderAdapter

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
POLZA_KEY = "test-polza-key-secret"
MCP_TOKEN = "test-mcp-token-secret"
PRIMARY = "qwen/qwen3.6-35b-a3b"
SESSION = "s-main"
ADMIN_KEY = "test-admin-key-secret"
ADMIN_HEADERS = {"X-Admin-Key": ADMIN_KEY}


def _completion(content: str = "Здравствуйте!") -> dict[str, Any]:
    return {
        "choices": [{"message": {"content": content}}],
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


def _rest_handler(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"{request.method} {request.url}")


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
    )
    base.update(overrides)
    return Settings(**base)


def _make_app(
    settings: Settings, llm_script: list[dict[str, Any]] | None = None
) -> FastAPI:
    script = llm_script if llm_script is not None else [_completion()]
    return create_app(
        settings,
        mcp_transport=httpx.MockTransport(_mcp_handler),
        llm_transport=httpx.MockTransport(_llm_handler(script)),
        rest_transport=httpx.MockTransport(_rest_handler),
    )


async def _client(
    app: FastAPI, headers: dict[str, str] | None = ADMIN_HEADERS
) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=headers
        ) as client:
            yield client


@pytest.fixture()
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    async for value in _client(_make_app(_settings(tmp_path))):
        yield value


async def test_tenants_lists_both_profiles(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/tenants")

    assert response.status_code == 200
    payload = response.json()
    assert payload["default_tenant_id"] == "lumber"
    tenants = {item["tenant_id"]: item for item in payload["tenants"]}
    assert set(tenants) == {"lumber", "tiles"}
    assert tenants["lumber"]["delivery_zones"]
    assert {"zone_id", "name", "estimate_rub"} <= set(
        tenants["lumber"]["delivery_zones"][0]
    )


async def test_catalog_tiles_contains_tile_sku(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/catalog", params={"tenant": "tiles"})

    assert response.status_code == 200
    skus = {item["sku"] for item in response.json()["lumber"]}
    assert "TILE-600-600" in skus


async def test_catalog_unknown_tenant_is_400(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/catalog", params={"tenant": "mars"})

    assert response.status_code == 400
    assert "error" in response.json()


async def test_chat_routes_to_tenant(tmp_path: Path) -> None:
    app = _make_app(_settings(tmp_path))
    async for client in _client(app):
        response = await client.post(
            "/api/chat", json={"message": "Привет", "tenant": "tiles"}
        )
        assert response.status_code == 200
        session_id = response.json()["session_id"]
        dialog = SqliteDialogStore(app.state.conn)
        assert dialog.get_session_tenant(session_id) == "tiles"
        tiles_skus = {item.sku for item in app.state.runtimes["tiles"].catalog.lumber}
        assert "TILE-600-600" in tiles_skus


async def test_chat_unknown_tenant_is_400(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/chat", json={"message": "Привет", "tenant": "mars"}
    )

    assert response.status_code == 400


async def test_state_has_tenant_and_order_payment_fields(
    tmp_path: Path,
) -> None:
    app = _make_app(_settings(tmp_path))
    async for client in _client(app):
        dialog = SqliteDialogStore(app.state.conn)
        dialog.ensure_session(SESSION, tenant_id="lumber")
        carts = app.state.runtimes["lumber"].cart_service
        carts.update_cart(SESSION, sku="DECK-45-140", pieces=5, length_mm=4000)
        carts.patch_cart(
            SESSION,
            {
                "payment_mode": "deposit",
                "delivery_mode": "delivery",
                "delivery_zone": "spb",
            },
        )
        now = utc_now_iso()
        SqliteOrderAdapter(app.state.conn).create_order(
            Order(
                order_id="o-state",
                session_id=SESSION,
                status="paid",
                total_rub=1000.0,
                payment_mode="deposit",
                deposit_rub=200.0,
                paid_rub=200.0,
                remaining_rub=800.0,
                delivery_mode="delivery",
                delivery_zone="spb",
                delivery_estimate_rub=3500.0,
                ms_order_name="Заказ 1",
                ms_sync_status="synced",
                reservation_expires_at=(
                    datetime.now(UTC) + timedelta(hours=24)
                ).isoformat(),
                created_at=now,
                updated_at=now,
            )
        )

        response = await client.get(f"/api/sessions/{SESSION}/state")

    assert response.status_code == 200
    payload = response.json()
    assert payload["tenant_id"] == "lumber"
    assert payload["cart"]["payment_mode"] == "deposit"
    assert payload["cart"]["delivery_mode"] == "delivery"
    assert payload["cart"]["delivery_zone"] == "spb"
    assert payload["cart"]["delivery_estimate_rub"] == pytest.approx(3500.0)
    order = payload["orders"][0]
    for field in (
        "payment_mode",
        "deposit_rub",
        "paid_rub",
        "remaining_rub",
        "delivery_mode",
        "delivery_zone",
        "delivery_estimate_rub",
        "ms_order_name",
        "ms_sync_status",
        "reservation_expires_at",
    ):
        assert field in order


async def test_demo_open_dashboard_allows_admin_without_key(tmp_path: Path) -> None:
    app = _make_app(_settings(tmp_path, demo_open_dashboard=True, admin_api_key=""))
    async for client in _client(app, headers=None):
        response = await client.get("/api/digests/latest")

    assert response.status_code == 200


async def test_admin_closed_without_key_when_demo_flag_off(tmp_path: Path) -> None:
    app = _make_app(_settings(tmp_path, admin_api_key=""))
    async for client in _client(app, headers=None):
        response = await client.get("/api/digests/latest")

    assert response.status_code == 503


async def test_moysklad_status_without_key(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/moysklad/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["configured"] is False
    assert payload["healthy"] is None
    assert set(payload["orders"]) == {"synced", "failed", "not_configured"}

async def test_legacy_single_tenant_fallback(tmp_path: Path) -> None:
    """Нет папки тенантов — работает прежний однодоменный режим."""
    app = _make_app(_settings(tmp_path, tenants_dir=tmp_path / "no-tenants"))
    async for client in _client(app):
        tenants = (await client.get("/api/tenants")).json()
        assert [item["tenant_id"] for item in tenants["tenants"]] == ["lumber"]
        assert tenants["default_tenant_id"] == "lumber"
        catalog = (await client.get("/api/catalog")).json()
        assert {item["sku"] for item in catalog["lumber"]} == {
            "DECK-45-140",
            "PLANED-20-90",
            "BEAM-100-100",
        }


async def test_demo_reset_night_keeps_tiles_inventory(
    client: httpx.AsyncClient,
) -> None:
    """Ночной сид не стирает остатки второго тенанта (мультитенантный wipe)."""
    reset = await client.post("/api/demo/reset", params={"seed_night": "true"})
    assert reset.status_code == 200
    assert reset.json()["seeded_sessions"]

    catalog = await client.get("/api/catalog", params={"tenant": "tiles"})
    assert catalog.status_code == 200
    tile = next(
        item for item in catalog.json()["lumber"] if item["sku"] == "TILE-600-600"
    )
    assert tile["stock_pieces"] == 30
