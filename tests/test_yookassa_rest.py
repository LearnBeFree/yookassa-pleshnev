"""Тесты клиента REST API ЮKassa: возвраты, история, платёж, retry и журнал.

Сетевые сбои моделируются `httpx.MockTransport`; живой платёжный путь
проверяется отдельным тестом с маркером `live`.
"""

from __future__ import annotations

import base64
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.catalog import Catalog
from app.config import Settings
from app.db import connect, init_schema, load_kb_articles, reset_and_seed
from app.observability import recent_calls
from app.yookassa_rest import (
    RestNotConfiguredError,
    RestRejectedError,
    RestUnavailableError,
    YooKassaRestClient,
)

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
SHOP_ID = "123456"
SECRET = "test_shop_secret"
IDEMPOTENCE_KEY = "idem-key-1"


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    connection = connect(tmp_path / "data" / "app.db")
    init_schema(connection)
    catalog = Catalog.load(CONFIG_DIR / "catalog.json")
    kb = load_kb_articles(CONFIG_DIR / "tenants" / "lumber" / "kb.json")
    reset_and_seed(connection, catalog, kb)
    yield connection
    connection.close()


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        polza_api_key="test-polza-key",
        yookassa_mcp_token="test-mcp-token",
        yookassa_shop_id=SHOP_ID,
        yookassa_api_secret=SECRET,
        yookassa_api_base_url="https://api.test/v3",
        db_path=tmp_path / "data" / "app.db",
        catalog_path=CONFIG_DIR / "catalog.json",
        kb_path=CONFIG_DIR / "tenants" / "lumber" / "kb.json",
    )


def _refund_payload(
    refund_id: str = "ref-1",
    payment_id: str = "pay-1",
    value: str = "10.00",
    description: str = "Возврат",
) -> dict[str, Any]:
    return {
        "id": refund_id,
        "payment_id": payment_id,
        "status": "succeeded",
        "amount": {"value": value, "currency": "RUB"},
        "created_at": "2026-01-15T10:00:00Z",
        "description": description,
    }


def _make_client(
    settings: Settings,
    conn: sqlite3.Connection,
    handler: Callable[[httpx.Request], httpx.Response],
) -> YooKassaRestClient:
    return YooKassaRestClient(settings, conn, transport=httpx.MockTransport(handler))


def _expected_basic() -> str:
    token = base64.b64encode(f"{SHOP_ID}:{SECRET}".encode()).decode("ascii")
    return f"Basic {token}"


async def test_basic_header_and_create_refund_body(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["authorization"] = request.headers["authorization"]
        captured["idempotence_key"] = request.headers["idempotence-key"]
        captured["user_agent"] = request.headers["user-agent"]
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_refund_payload())

    client = _make_client(settings, conn, handler)
    try:
        result = await client.create_refund(
            "pay-1", "10", IDEMPOTENCE_KEY, description="Возврат"
        )
    finally:
        await client.aclose()

    assert captured["authorization"] == _expected_basic()
    assert captured["idempotence_key"] == IDEMPOTENCE_KEY
    assert captured["user_agent"] == "lumber-backend/0.1"
    assert captured["method"] == "POST"
    assert captured["path"] == "/v3/refunds"
    assert captured["body"] == {
        "payment_id": "pay-1",
        "amount": {"value": "10.00", "currency": "RUB"},
        "description": "Возврат",
    }
    assert result.id == "ref-1"
    assert result.payment_id == "pay-1"
    assert result.status == "succeeded"
    assert result.amount_value == "10.00"
    assert result.currency == "RUB"
    assert result.created_at == "2026-01-15T10:00:00Z"


async def test_create_refund_truncates_description(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json=_refund_payload())

    client = _make_client(settings, conn, handler)
    try:
        await client.create_refund("pay-1", "10", IDEMPOTENCE_KEY, description="Д" * 200)
    finally:
        await client.aclose()

    assert len(captured["description"]) == 128


async def test_500_then_success_retries_with_same_idempotence_key(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers["idempotence-key"])
        if len(keys) == 1:
            return httpx.Response(500)
        return httpx.Response(200, json=_refund_payload())

    client = _make_client(settings, conn, handler)
    try:
        result = await client.create_refund("pay-1", "10", IDEMPOTENCE_KEY)
    finally:
        await client.aclose()

    assert result.id == "ref-1"
    assert len(keys) == 2
    assert keys[0] == keys[1] == IDEMPOTENCE_KEY


async def test_unavailable_after_retries(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(RestUnavailableError):
            await client.create_refund("pay-1", "10", IDEMPOTENCE_KEY)
    finally:
        await client.aclose()

    assert calls == 3
    logs = recent_calls(conn)
    assert logs[0]["status"] == "unavailable"


async def test_400_rejected_without_retry(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    calls = 0
    error_body = {
        "type": "error",
        "code": "invalid_request",
        "description": "Amount is greater than the payment amount",
        "parameter": "amount",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, json=error_body)

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(RestRejectedError) as exc_info:
            await client.create_refund("pay-1", "999", IDEMPOTENCE_KEY)
    finally:
        await client.aclose()

    assert calls == 1
    message = str(exc_info.value)
    assert "invalid_request" in message
    assert "Amount is greater" in message
    assert "amount" in message
    logs = recent_calls(conn)
    assert logs[0]["status"] == "rejected"


async def test_429_is_retried(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429)
        return httpx.Response(200, json=_refund_payload())

    client = _make_client(settings, conn, handler)
    try:
        result = await client.create_refund("pay-1", "10", IDEMPOTENCE_KEY)
    finally:
        await client.aclose()

    assert result.id == "ref-1"
    assert calls == 2


async def test_not_configured_raises_without_http(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    settings = Settings(
        polza_api_key="k",
        yookassa_mcp_token="t",
        db_path=tmp_path / "data" / "app.db",
        catalog_path=CONFIG_DIR / "catalog.json",
        kb_path=CONFIG_DIR / "tenants" / "lumber" / "kb.json",
    )
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=_refund_payload())

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(RestNotConfiguredError):
            await client.create_refund("pay-1", "10", IDEMPOTENCE_KEY)
        with pytest.raises(RestNotConfiguredError):
            await client.list_refunds()
        with pytest.raises(RestNotConfiguredError):
            await client.get_payment("pay-1")
    finally:
        await client.aclose()

    assert calls == 0


async def test_list_refunds_query_and_next_cursor(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={"items": [_refund_payload()], "next_cursor": "cursor-2"},
        )

    client = _make_client(settings, conn, handler)
    try:
        result = await client.list_refunds(payment_id="pay-1", limit=5)
    finally:
        await client.aclose()

    assert captured["method"] == "GET"
    assert captured["path"] == "/v3/refunds"
    assert captured["params"] == {"limit": "5", "payment_id": "pay-1"}
    assert result["next_cursor"] == "cursor-2"
    assert len(result["items"]) == 1


async def test_list_refunds_without_payment_id_and_limit_bounds(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["params"] = dict(request.url.params)
        return httpx.Response(200, json={"items": []})

    client = _make_client(settings, conn, handler)
    try:
        result = await client.list_refunds(limit=500)
    finally:
        await client.aclose()

    assert captured["params"] == {"limit": "100"}
    assert result == {"items": [], "next_cursor": None}


async def test_get_payment_returns_raw_dict(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    payment = {
        "id": "pay-1",
        "status": "succeeded",
        "amount": {"value": "10.00", "currency": "RUB"},
    }
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        return httpx.Response(200, json=payment)

    client = _make_client(settings, conn, handler)
    try:
        result = await client.get_payment("pay-1")
    finally:
        await client.aclose()

    assert captured["method"] == "GET"
    assert captured["path"] == "/v3/payments/pay-1"
    assert result == payment


async def test_log_written_without_secrets(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_refund_payload())

    client = _make_client(settings, conn, handler)
    try:
        await client.create_refund("pay-1", "10", IDEMPOTENCE_KEY)
    finally:
        await client.aclose()

    logs = recent_calls(conn)
    assert logs[0]["service"] == "yookassa_rest"
    assert logs[0]["tool_name"] == "create_refund"
    assert logs[0]["status"] == "ok"
    assert logs[0]["fallback_used"] is False
    raw = conn.execute("SELECT params_json FROM external_call_logs").fetchone()[0]
    assert SECRET not in raw
    assert SHOP_ID not in raw
    assert "Authorization" not in raw
    assert "Basic" not in raw


@pytest.mark.live
async def test_live_rest_get_payment() -> None:
    """Живой вызов песочницы: создать платёж через MCP и прочитать через REST.

    Магазин настроен на чеки 54-ФЗ: `create_payment` без `receipt` отклоняется
    сервером, поэтому чек собирается через mapper.
    """
    from app.config import load_settings
    from app.mcp_client import YooKassaMcpClient
    from app.receipt_mapper import ReceiptLine, build_payment_receipt

    live = load_settings()
    connection = connect(live.db_path)
    init_schema(connection)
    mcp = YooKassaMcpClient(live, connection)
    rest = YooKassaRestClient(live, connection)
    receipt = build_payment_receipt(
        [ReceiptLine("lumber live test", 1, 10.0)],
        10.0,
        customer_email="live-test@example.com",
        tax_system_code=live.tax_system_code,
    )
    try:
        created = await mcp.create_payment(
            "10.00", "lumber live rest test", receipt=receipt
        )
        fetched = await rest.get_payment(created.id)
        assert fetched["id"] == created.id
        assert fetched["status"] in {"pending", "waiting_for_capture", "succeeded"}
    finally:
        await mcp.aclose()
        await rest.aclose()
        connection.close()

async def test_get_payment_quotes_payment_id(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    """Идентификатор платежа экранируется в пути (не ломает URL)."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["raw_path"] = request.url.raw_path
        return httpx.Response(200, json={"id": "pay/1", "status": "succeeded"})

    client = _make_client(settings, conn, handler)
    try:
        await client.get_payment("pay/1?x=1")
    finally:
        await client.aclose()

    assert captured["raw_path"] == b"/v3/payments/pay%2F1%3Fx%3D1"


async def test_http_error_wrapped_as_unavailable(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    """Прочий сбой httpx наружу уходит как RestUnavailableError, не httpx."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(RestUnavailableError):
            await client.get_payment("pay-1")
    finally:
        await client.aclose()


async def test_create_refund_passes_receipt(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    """Чек возврата передаётся в тело; без него тело прежнее."""
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_refund_payload())

    receipt = {"items": [{"description": "Доска", "quantity": "1"}]}
    client = _make_client(settings, conn, handler)
    try:
        await client.create_refund(
            "pay-1", "10", IDEMPOTENCE_KEY, receipt=receipt
        )
        await client.create_refund("pay-1", "10", IDEMPOTENCE_KEY)
    finally:
        await client.aclose()

    assert bodies[0]["receipt"] == receipt
    assert "receipt" not in bodies[1]
