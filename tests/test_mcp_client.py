"""Тесты клиента MCP ЮKassa: парсинг, ошибки, retry и защита от дубля.

Сетевые сбои моделируются `httpx.MockTransport`; живой платёжный путь
проверяется отдельным тестом с маркером `live`.
"""

from __future__ import annotations

import asyncio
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
from app.mcp_client import (
    McpForbiddenError,
    McpRateLimitedError,
    McpUnavailableError,
    YooKassaMcpClient,
)
from app.observability import recent_calls

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
TOKEN = "test-mcp-token-secret"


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
        yookassa_mcp_token=TOKEN,
        yookassa_mcp_url="https://mcp.test",
        db_path=tmp_path / "data" / "app.db",
        catalog_path=CONFIG_DIR / "catalog.json",
        kb_path=CONFIG_DIR / "tenants" / "lumber" / "kb.json",
    )


def _rpc_ok(result: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


def _tool_ok(structured: dict[str, Any]) -> httpx.Response:
    return _rpc_ok(
        {
            "content": [{"type": "text", "text": json.dumps(structured)}],
            "isError": False,
            "structuredContent": structured,
        }
    )


def _payment_payload(
    payment_id: str = "pay-1",
    value: str = "10.00",
    description: str = "Заказ",
) -> dict[str, Any]:
    return {
        "id": payment_id,
        "status": "pending",
        "amount": {"value": value, "currency": "RUB"},
        "confirmation_url": "https://yoomoney.ru/checkout/pay-1",
        "description": description,
        "created_at": "2026-01-15T10:00:00Z",
    }


def _make_client(
    settings: Settings,
    conn: sqlite3.Connection,
    handler: Callable[[httpx.Request], httpx.Response],
) -> YooKassaMcpClient:
    return YooKassaMcpClient(settings, conn, transport=httpx.MockTransport(handler))


def _method(request: httpx.Request) -> str:
    return str(json.loads(request.content).get("method", ""))


async def test_request_goes_to_configured_url_without_trailing_slash(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    """URL MCP шлётся как есть: `.../hackathon` + httpx base_url дал бы 404.

    Хакатонный сервер отвечает 404 на путь с завершающим слэшем, поэтому
    клиент обязан постить ровно в настроенный URL.
    """
    settings = settings.model_copy(update={"yookassa_mcp_url": "https://mcp.test/hackathon"})
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        return _tool_ok(_payment_payload())

    client = _make_client(settings, conn, handler)
    try:
        await client.create_payment("10", "Заказ")
    finally:
        await client.aclose()

    assert urls
    assert set(urls) == {"https://mcp.test/hackathon"}


async def test_create_payment_parses_structured_content(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        calls.append(method)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26", "capabilities": {}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/call":
            return _tool_ok(_payment_payload())
        raise AssertionError(method)

    client = _make_client(settings, conn, handler)
    try:
        result = await client.create_payment("10", "Заказ")
    finally:
        await client.aclose()

    assert result.id == "pay-1"
    assert result.status == "pending"
    assert result.amount_value == "10.00"
    assert result.currency == "RUB"
    assert result.confirmation_url == "https://yoomoney.ru/checkout/pay-1"
    assert calls[0] == "initialize"
    assert calls[1] == "notifications/initialized"


async def test_create_payment_formats_amount_and_truncates_description(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        captured.update(json.loads(request.content)["params"]["arguments"])
        return _tool_ok(_payment_payload(description=captured["description"]))

    client = _make_client(settings, conn, handler)
    long_description = "Д" * 200
    try:
        await client.create_payment("10.5", long_description)
    finally:
        await client.aclose()

    assert captured["amount"] == {"value": "10.50", "currency": "RUB"}
    assert len(captured["description"]) == 128


async def test_forbidden_is_not_retried(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    tool_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tool_calls
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        tool_calls += 1
        return _rpc_ok(
            {
                "content": [{"type": "text", "text": "forbidden"}],
                "isError": True,
            }
        )

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(McpForbiddenError):
            await client.create_payment("10", "Заказ")
    finally:
        await client.aclose()

    assert tool_calls == 1
    logs = recent_calls(conn)
    assert logs[0]["status"] == "forbidden"


async def test_5xx_create_rechecks_list_after_cache_lag(
    settings: Settings,
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """После сбоя список сверяется дважды: он отстаёт от создания ~10 с.

    Первая сверка пуста (кэш), вторая (после паузы лага) находит созданный
    платёж — повторный create_payment не должен случиться.
    """
    from app import mcp_client as mcp_module

    monkeypatch.setattr(mcp_module, "DEDUP_LAG_SECONDS", 0)
    create_calls = 0
    list_calls = 0
    existing = _payment_payload(payment_id="pay-lagged", description="Заказ")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal create_calls, list_calls
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        params = json.loads(request.content)["params"]
        if params["name"] == "create_payment":
            create_calls += 1
            return httpx.Response(500)
        if params["name"] == "get_payments":
            list_calls += 1
            return _tool_ok({"items": [existing] if list_calls > 1 else []})
        raise AssertionError(params["name"])

    client = _make_client(settings, conn, handler)
    try:
        result = await client.create_payment("10", "Заказ")
    finally:
        await client.aclose()

    assert result.id == "pay-lagged"
    assert create_calls == 1
    assert list_calls == 2


async def test_429_then_success_retries(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    """429 = запрос не обработан: повтор без сверки списка платежей."""
    tool_calls = 0
    list_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tool_calls, list_calls
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        name = json.loads(request.content)["params"]["name"]
        if name == "get_payments":
            list_calls += 1
            return _tool_ok({"items": []})
        tool_calls += 1
        if tool_calls == 1:
            return httpx.Response(429)
        return _tool_ok(_payment_payload())

    client = _make_client(settings, conn, handler)
    try:
        result = await client.create_payment("10", "Заказ")
    finally:
        await client.aclose()

    assert result.id == "pay-1"
    assert tool_calls == 2
    # Листинг при 429 не нужен: сервер гарантировал, что платёж не создан.
    assert list_calls == 0


async def test_429_exhausted_raises_rate_limited(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    """Исчерпанные повторы 429 — `McpRateLimitedError`, без сверки списка.

    Отдельный тип нужен вызывающему: 429 (не обработан) не путается с 5xx/
    таймаутом (исход неизвестен), и облачная очередь не тратит паузу лага.
    """
    create_calls = 0
    list_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal create_calls, list_calls
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        name = json.loads(request.content)["params"]["name"]
        if name == "get_payments":
            list_calls += 1
            return _tool_ok({"items": []})
        create_calls += 1
        return httpx.Response(429)

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(McpRateLimitedError):
            await client.create_payment("10", "Заказ")
    finally:
        await client.aclose()

    assert create_calls == 3
    assert list_calls == 0


async def test_5xx_on_create_reconciles_existing_payment(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    create_calls = 0
    existing = _payment_payload(payment_id="pay-existing", description="Заказ")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal create_calls
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        params = json.loads(request.content)["params"]
        if params["name"] == "create_payment":
            create_calls += 1
            return httpx.Response(500)
        if params["name"] == "get_payments":
            return _tool_ok({"items": [existing]})
        raise AssertionError(params["name"])

    client = _make_client(settings, conn, handler)
    try:
        result = await client.create_payment("10", "Заказ")
    finally:
        await client.aclose()

    assert result.id == "pay-existing"
    assert create_calls == 1


async def test_sse_response_is_parsed(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    payload = {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "create_payment"}]}}

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        body = f"event: message\ndata: {json.dumps(payload)}\n\n"
        return httpx.Response(
            200, text=body, headers={"content-type": "text/event-stream"}
        )

    client = _make_client(settings, conn, handler)
    try:
        tools = await client.list_tools()
    finally:
        await client.aclose()

    assert tools == [{"name": "create_payment"}]


async def test_log_written_without_token(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        return _tool_ok(_payment_payload())

    client = _make_client(settings, conn, handler)
    try:
        await client.create_payment("10", "Заказ")
    finally:
        await client.aclose()

    logs = recent_calls(conn)
    assert logs[0]["service"] == "mcp"
    assert logs[0]["tool_name"] == "create_payment"
    assert logs[0]["status"] == "ok"
    assert TOKEN not in json.dumps(logs[0]["params"], ensure_ascii=False)


async def test_unavailable_after_retries(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(503)

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(McpUnavailableError):
            await client.get_payment("pay-1")
    finally:
        await client.aclose()


@pytest.mark.live
async def test_live_mcp_create_get() -> None:
    """Живой вызов песочницы: create_payment 10 ₽ + get_payment → pending.

    Хакатонный магазин настроен на чеки 54-ФЗ: `create_payment` без
    `receipt` отклоняется сервером, поэтому чек собирается через mapper.
    """
    from app.config import load_settings
    from app.receipt_mapper import ReceiptLine, build_payment_receipt

    live = load_settings()
    connection = connect(live.db_path)
    init_schema(connection)
    client = YooKassaMcpClient(live, connection)
    receipt = build_payment_receipt(
        [ReceiptLine("lumber live test", 1, 10.0)],
        10.0,
        customer_email="live-test@example.com",
        tax_system_code=live.tax_system_code,
    )
    try:
        created = await client.create_payment(
            "10.00", "lumber live test", receipt=receipt
        )
        assert created.id
        assert created.confirmation_url
        fetched = await client.get_payment(created.id)
        assert fetched.id == created.id
        assert fetched.status in {"pending", "waiting_for_capture", "succeeded"}
    finally:
        await client.aclose()
        connection.close()

async def test_cancelled_call_logged_as_cancelled(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    """Отмена вызова (дедлайн чата) пишется в журнал статусом `cancelled`."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(asyncio.CancelledError):
            await client.get_payment("pay-1")
    finally:
        await client.aclose()

    logs = recent_calls(conn)
    assert logs[0]["tool_name"] == "get_payment"
    assert logs[0]["status"] == "cancelled"


async def test_create_payment_passes_receipt_and_save_method(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    """Чек и сохранение способа оплаты попадают в arguments только по запросу."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        captured.update(json.loads(request.content)["params"]["arguments"])
        return _tool_ok(
            {
                **_payment_payload(),
                "payment_method": {"id": "pm-1", "type": "bank_card"},
            }
        )

    client = _make_client(settings, conn, handler)
    receipt = {
        "customer": {"email": "a@b.c"},
        "items": [{"description": "Доска", "quantity": 1, "amount": {"value": "10.00"}}],
    }
    try:
        result = await client.create_payment(
            "10", "Заказ", receipt=receipt, save_payment_method="required"
        )
    finally:
        await client.aclose()

    assert captured["receipt"] == receipt
    assert captured["save_payment_method"] == "required"
    assert captured["save_payment_method"] is not True
    assert result.payment_method_id == "pm-1"


async def test_create_payment_omits_optional_fields_by_default(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    """Без явных опций тело create_payment не меняется."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        captured.update(json.loads(request.content)["params"]["arguments"])
        return _tool_ok(_payment_payload())

    client = _make_client(settings, conn, handler)
    try:
        result = await client.create_payment("10", "Заказ")
    finally:
        await client.aclose()

    assert "receipt" not in captured
    assert "save_payment_method" not in captured
    assert result.payment_method_id is None


def _refund_payload(
    refund_id: str = "ref-1",
    payment_id: str = "pay-1",
    value: str = "7084.00",
) -> dict[str, Any]:
    return {
        "id": refund_id,
        "payment_id": payment_id,
        "status": "succeeded",
        "amount": {"value": value, "currency": "RUB"},
        "created_at": "2026-12-05T10:00:00Z",
        "description": "Возврат по заказу",
    }


async def test_create_refund_parses_response(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        captured.update(json.loads(request.content)["params"]["arguments"])
        return _tool_ok(_refund_payload(value=captured["amount"]["value"]))

    client = _make_client(settings, conn, handler)
    receipt = {"items": [{"description": "Доска", "quantity": 1}]}
    try:
        result = await client.create_refund(
            "pay-1", "7084", "Возврат по заказу", receipt=receipt
        )
    finally:
        await client.aclose()

    assert result.id == "ref-1"
    assert result.payment_id == "pay-1"
    assert result.status == "succeeded"
    assert result.amount_value == "7084.00"
    assert result.currency == "RUB"
    assert captured["payment_id"] == "pay-1"
    assert captured["amount"] == {"value": "7084.00", "currency": "RUB"}
    assert captured["description"] == "Возврат по заказу"
    assert captured["receipt"] == receipt


async def test_create_refund_forbidden_is_not_retried(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    tool_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tool_calls
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        tool_calls += 1
        return _rpc_ok(
            {
                "content": [{"type": "text", "text": "forbidden"}],
                "isError": True,
            }
        )

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(McpForbiddenError):
            await client.create_refund("pay-1", "10")
    finally:
        await client.aclose()

    assert tool_calls == 1


async def test_create_refund_timeout_is_unavailable_without_retry(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    tool_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tool_calls
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        tool_calls += 1
        raise httpx.TimeoutException("timeout")

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(McpUnavailableError):
            await client.create_refund("pay-1", "10")
    finally:
        await client.aclose()

    assert tool_calls == 1


async def test_get_receipts_rejects_both_ids_before_http(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        calls.append(_method(request))
        return _rpc_ok({"tools": []})

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(ValueError):
            await client.get_receipts(payment_id="pay-1", refund_id="ref-1")
    finally:
        await client.aclose()

    assert calls == []


async def test_get_receipts_returns_listing(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    captured: dict[str, Any] = {}
    receipt = {"id": "rec-1", "type": "payment", "status": "succeeded", "items": []}

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        captured.update(json.loads(request.content)["params"]["arguments"])
        return _tool_ok({"items": [receipt], "next_cursor": None})

    client = _make_client(settings, conn, handler)
    try:
        listing = await client.get_receipts(payment_id="pay-1", limit=5)
    finally:
        await client.aclose()

    assert listing["items"] == [receipt]
    assert captured["payment_id"] == "pay-1"
    assert captured["limit"] == 5
    assert "refund_id" not in captured


async def test_get_receipts_forbidden_raises(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        return _rpc_ok(
            {
                "content": [{"type": "text", "text": "forbidden"}],
                "isError": True,
            }
        )

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(McpForbiddenError):
            await client.get_receipts(payment_id="pay-1")
    finally:
        await client.aclose()


async def test_create_refund_429_is_unavailable_without_retry(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    """429 от MCP не ретраится на create_refund: исход неизвестен (сверка у вызывающего)."""
    tool_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tool_calls
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        tool_calls += 1
        return httpx.Response(429)

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(McpUnavailableError):
            await client.create_refund("pay-1", "10")
    finally:
        await client.aclose()

    assert tool_calls == 1


@pytest.mark.parametrize("limit", [0, -1, 101])
async def test_get_receipts_rejects_bad_limit_before_http(
    settings: Settings, conn: sqlite3.Connection, limit: int
) -> None:
    """m4: `limit` вне 1..100 — ValueError до HTTP-вызова."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        calls.append(_method(request))
        return _rpc_ok({"tools": []})

    client = _make_client(settings, conn, handler)
    try:
        with pytest.raises(ValueError):
            await client.get_receipts(payment_id="pay-1", limit=limit)
    finally:
        await client.aclose()

    assert calls == []


async def test_get_receipts_passes_cursor(
    settings: Settings, conn: sqlite3.Connection
) -> None:
    """m4: `cursor` предыдущего ответа пробрасывается в аргументы get_receipts."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        captured.update(json.loads(request.content)["params"]["arguments"])
        return _tool_ok({"items": [], "next_cursor": None})

    client = _make_client(settings, conn, handler)
    try:
        await client.get_receipts(payment_id="pay-1", cursor="cursor-2")
    finally:
        await client.aclose()

    assert captured["cursor"] == "cursor-2"
