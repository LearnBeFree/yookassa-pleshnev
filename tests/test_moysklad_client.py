"""Тесты клиента МойСклад: заголовки, копейки, остатки, повторы, контекст.

Сеть моделируется `httpx.MockTransport`; живой вызов песочницы — отдельным
тестовым прогоном скрипта сида и e2e-пробой (см. отчёт).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.db import connect, init_schema
from app.moysklad_client import (
    MoySkladApiError,
    MoySkladClient,
    MoySkladNotConfiguredError,
    MoySkladUnavailableError,
    MSOrderPosition,
)
from app.observability import recent_calls

BASE = "https://api.moysklad.ru/api/remap/1.2"
TOKEN = "ms-secret-token-xyz"


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    connection = connect(tmp_path / "data" / "app.db")
    init_schema(connection)
    yield connection
    connection.close()


def _make_client(
    conn: sqlite3.Connection, handler: Callable[[httpx.Request], httpx.Response]
) -> MoySkladClient:
    return MoySkladClient(TOKEN, conn, transport=httpx.MockTransport(handler))


def _product(
    article: str = "DECK-45-140-4000", product_id: str = "prod-1"
) -> dict[str, Any]:
    return {
        "id": product_id,
        "article": article,
        "name": "Доска палубная 4 м",
        "meta": {"href": f"{BASE}/entity/product/{product_id}"},
    }


def _order(order_id: str = "order-1", name: str = "DEMO-1") -> dict[str, Any]:
    return {"id": order_id, "name": name, "sum": 90000}


def _context_response(request: httpx.Request) -> httpx.Response:
    """Ответы контекста: организация, склад, тип цен, валюта."""
    path = request.url.path
    if path.endswith("/entity/organization"):
        return httpx.Response(
            200,
            json={
                "rows": [
                    {
                        "id": "org-1",
                        "meta": {"href": f"{BASE}/entity/organization/org-1"},
                    }
                ]
            },
        )
    if path.endswith("/entity/store"):
        return httpx.Response(
            200,
            json={
                "rows": [
                    {
                        "id": "store-1",
                        "meta": {"href": f"{BASE}/entity/store/store-1"},
                    }
                ]
            },
        )
    if path.endswith("/context/companysettings/pricetype/default"):
        return httpx.Response(
            200,
            json={
                "id": "pt-1",
                "meta": {
                    "href": f"{BASE}/context/companysettings/pricetype/pt-1"
                },
            },
        )
    if path.endswith("/entity/currency"):
        return httpx.Response(
            200,
            json={
                "rows": [
                    {
                        "id": "cur-1",
                        "meta": {"href": f"{BASE}/entity/currency/cur-1"},
                    }
                ]
            },
        )
    return httpx.Response(404, json={"errors": [{"error": "not found"}]})


async def test_accept_encoding_gzip_and_no_token_in_logs(
    conn: sqlite3.Connection,
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["accept_encoding"] = request.headers["accept-encoding"]
        captured["authorization"] = request.headers["authorization"]
        return httpx.Response(200, json={"rows": [_product()]})

    client = _make_client(conn, handler)
    try:
        await client.find_product_by_article("DECK-45-140-4000")
    finally:
        await client.aclose()

    assert captured["accept_encoding"] == "gzip"
    assert captured["authorization"] == f"Bearer {TOKEN}"
    raw = conn.execute("SELECT params_json FROM external_call_logs").fetchone()[0]
    assert TOKEN not in raw
    assert "Authorization" not in raw
    assert "Bearer" not in raw
    assert recent_calls(conn)[0]["service"] == "moysklad"


async def test_order_price_in_kopeks_and_assortment_position(
    conn: sqlite3.Connection,
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith(
            "/entity/customerorder"
        ):
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json=_order())
        if request.url.path.endswith("/entity/product"):
            return httpx.Response(200, json={"rows": [_product()]})
        if request.url.path.endswith("/entity/counterparty"):
            return httpx.Response(
                200, json={"rows": [{"id": "cp-1", "name": "Демо"}]}
            )
        return _context_response(request)

    client = _make_client(conn, handler)
    try:
        result = await client.create_customer_order(
            [MSOrderPosition("DECK-45-140-4000", 2, 450, reserve=2)],
            agent_name="Демо",
            order_name="DEMO-1",
        )
    finally:
        await client.aclose()

    position = captured["body"]["positions"][0]
    assert position["price"] == 45000
    assert position["quantity"] == 2
    assert position["reserve"] == 2
    assert position["assortment"]["meta"]["href"] == f"{BASE}/entity/product/prod-1"
    assert position["assortment"]["meta"]["type"] == "product"
    assert "product" not in position
    assert captured["body"]["name"] == "DEMO-1"
    assert captured["body"]["applicable"] is True
    assert result["id"] == "order-1"


async def test_stock_report_uses_quantity_and_paginates(
    conn: sqlite3.Connection,
) -> None:
    requests: list[dict[str, Any]] = []
    next_href = f"{BASE}/report/stock/all?groupBy=product&limit=1000&offset=1000"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(dict(request.url.params))
        if request.url.params.get("offset") == "1000":
            return httpx.Response(
                200,
                json={"rows": [{"article": "B", "quantity": 0, "stock": 0}]},
            )
        return httpx.Response(
            200,
            json={
                "rows": [{"article": "A", "quantity": 5, "stock": 7, "reserve": 2}],
                "meta": {"nextHref": next_href},
            },
        )

    client = _make_client(conn, handler)
    try:
        report = await client.stock_report()
        available = await client.available_stock("A")
    finally:
        await client.aclose()

    assert requests[0]["groupBy"] == "product"
    assert requests[0]["limit"] == "1000"
    assert set(report) == {"A", "B"}
    assert report["A"]["quantity"] == 5
    assert available == 5
    assert len(requests) == 4  # 2 страницы отчёта + 2 в available_stock


async def test_429_honours_retry_after_header(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("app.moysklad_client.asyncio.sleep", fake_sleep)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429, headers={"X-Lognex-Retry-After": "25"}
            )
        return httpx.Response(200, json={"rows": [_product()]})

    client = _make_client(conn, handler)
    try:
        await client.find_product_by_article("DECK-45-140-4000")
    finally:
        await client.aclose()

    assert calls == 2
    assert sleeps == [0.025]


async def test_5xx_retries_twice_then_unavailable(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("app.moysklad_client.asyncio.sleep", fake_sleep)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    client = _make_client(conn, handler)
    try:
        with pytest.raises(MoySkladUnavailableError):
            await client.find_product_by_article("DECK-45-140-4000")
    finally:
        await client.aclose()

    assert calls == 3
    assert sleeps == [1.0, 2.0]
    assert recent_calls(conn)[0]["status"] == "unavailable"


async def test_400_is_api_error_without_retry(conn: sqlite3.Connection) -> None:
    calls = 0
    body = {
        "errors": [
            {"error": "bad_request", "code": 412, "error_message": "Нет поля name"}
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, json=body)

    client = _make_client(conn, handler)
    try:
        with pytest.raises(MoySkladApiError) as exc_info:
            await client.find_product_by_article("X")
    finally:
        await client.aclose()

    assert calls == 1
    message = str(exc_info.value)
    assert "bad_request" in message
    assert "Нет поля name" in message
    assert recent_calls(conn)[0]["status"] == "rejected"


async def test_empty_token_raises_without_http(conn: sqlite3.Connection) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"rows": []})

    client = MoySkladClient("", conn, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(MoySkladNotConfiguredError):
            await client.find_product_by_article("X")
        with pytest.raises(MoySkladNotConfiguredError):
            await client.stock_report()
        with pytest.raises(MoySkladNotConfiguredError):
            await client.create_customer_order(
                [MSOrderPosition("X", 1, 10)], agent_name="Демо"
            )
    finally:
        await client.aclose()

    assert calls == 0


async def test_counterparty_find_or_create_and_context_cached(
    conn: sqlite3.Connection,
) -> None:
    org_calls = 0
    cp_get_calls = 0
    cp_post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal org_calls, cp_get_calls, cp_post_calls
        if request.url.path.endswith("/entity/organization"):
            org_calls += 1
        if request.url.path.endswith("/entity/counterparty"):
            if request.method == "POST":
                cp_post_calls += 1
                payload = json.loads(request.content)
                assert payload["companyType"] == "individual"
                return httpx.Response(200, json={"id": "cp-new", "name": payload["name"]})
            cp_get_calls += 1
            return httpx.Response(200, json={"rows": []})
        if request.url.path.endswith("/entity/product"):
            return httpx.Response(200, json={"rows": [_product()]})
        if request.method == "POST" and request.url.path.endswith(
            "/entity/customerorder"
        ):
            return httpx.Response(200, json=_order())
        return _context_response(request)

    client = _make_client(conn, handler)
    try:
        await client.ensure_context()
        await client.ensure_context()
        await client.create_customer_order(
            [MSOrderPosition("DECK-45-140-4000", 1, 450)],
            agent_name="Новый клиент",
        )
        await client.create_customer_order(
            [MSOrderPosition("DECK-45-140-4000", 1, 450)],
            agent_name="Новый клиент",
        )
    finally:
        await client.aclose()

    assert org_calls == 1  # ensure_context кэширует
    assert cp_get_calls == 1  # контрагент закэширован по имени
    assert cp_post_calls == 1


async def test_update_replaces_positions_and_delete_409(
    conn: sqlite3.Connection,
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            captured["method"] = request.method
            captured["path"] = request.url.path
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json=_order())
        if request.method == "DELETE":
            return httpx.Response(
                409,
                json={
                    "errors": [
                        {
                            "error": "object_in_use",
                            "code": 409,
                            "error_message": "Объект используется",
                        }
                    ]
                },
            )
        if request.url.path.endswith("/entity/product"):
            return httpx.Response(200, json={"rows": [_product()]})
        return _context_response(request)

    client = _make_client(conn, handler)
    try:
        await client.update_customer_order(
            "order-1", [MSOrderPosition("DECK-45-140-4000", 3, 450)]
        )
        with pytest.raises(MoySkladApiError) as exc_info:
            await client.delete_customer_order("order-1")
    finally:
        await client.aclose()

    assert captured["method"] == "PUT"
    assert captured["path"] == "/api/remap/1.2/entity/customerorder/order-1"
    assert len(captured["body"]["positions"]) == 1
    assert captured["body"]["positions"][0]["price"] == 45000
    assert "object_in_use" in str(exc_info.value)
    assert "Объект используется" in str(exc_info.value)

async def test_recent_orders_sum_converted_to_rub(conn: sqlite3.Connection) -> None:
    """sum последних заказов отдаётся в рублях, а не в копейках МойСклад."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/entity/customerorder"):
            return httpx.Response(
                200,
                json={
                    "rows": [
                        {
                            "id": "o-1",
                            "name": "00010",
                            "sum": 5195200,
                            "moment": "2026-09-06 09:23:00.000",
                        }
                    ]
                },
            )
        return _context_response(request)

    client = _make_client(conn, handler)
    try:
        rows = await client.list_recent_orders(limit=5)
    finally:
        await client.aclose()

    assert rows[0]["sum"] == 51952.0
