"""Тесты read-only инструментов РОПа: схемы, диспетчеризация и ошибки.

MCP подменяется `httpx.MockTransport`, REST — тоже; проверяется, что
инструменты только читают, а сбой платёжного сервиса возвращается модели
как `{"error": ...}`, а не бросается наружу.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.cart_service import CartService
from app.catalog import Catalog
from app.config import Settings
from app.db import connect, init_schema, load_kb_articles, reset_and_seed, utc_now_iso
from app.hitl_service import HitlService
from app.mcp_client import YooKassaMcpClient
from app.ports import Order, SqliteOrderAdapter
from app.rop_tools import RopToolRouter
from app.yookassa_rest import YooKassaRestClient

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
SESSION = "s-rop"
ORDER_ID = "order-rop-0001"
PAYMENT_ID = "pay-rop-1"

READ_ONLY_TOOLS = {
    "get_yookassa_payments",
    "get_funnel_metrics",
    "get_unpaid_orders",
    "get_pending_hitl_requests",
    "get_refund_history",
    "get_morning_summary",
    "reconcile_night_finance",
    "get_moysklad_status",
    "get_order_receipts",
}


# --- фикстуры -------------------------------------------------------------


@pytest.fixture()
def conn(tmp_path: Path, catalog: Catalog) -> sqlite3.Connection:
    connection = connect(tmp_path / "data" / "app.db")
    init_schema(connection)
    reset_and_seed(connection, catalog, load_kb_articles(CONFIG_DIR / "kb.json"))
    yield connection
    connection.close()


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        polza_api_key="test-polza-key",
        yookassa_mcp_token="test-mcp-token",
        yookassa_mcp_url="https://mcp.test",
        yookassa_shop_id="123456",
        yookassa_api_secret="test-rest-secret",
        yookassa_api_base_url="https://api.test/v3",
        autonomy_enabled=False,
        db_path=tmp_path / "data" / "app.db",
        catalog_path=CONFIG_DIR / "catalog.json",
        kb_path=CONFIG_DIR / "kb.json",
    )


@pytest.fixture()
def carts(conn: sqlite3.Connection, catalog: Catalog) -> CartService:
    return CartService(conn, catalog)


# --- скриптованные внешние сервисы ----------------------------------------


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


def _method(request: httpx.Request) -> str:
    return str(json.loads(request.content).get("method", ""))


def _tool_name(request: httpx.Request) -> str:
    return str(json.loads(request.content)["params"]["name"])


class FakeMcp:
    """MCP-сервер: initialize, notifications, get_payments и get_receipts."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.mode = "ok"
        self.receipts_mode = "ok"
        self.receipts_calls: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if self.mode == "down":
            return httpx.Response(503)
        if self.mode == "tool_error":
            return _rpc_ok(
                {
                    "content": [{"type": "text", "text": "bad request"}],
                    "isError": True,
                }
            )
        if _tool_name(request) == "get_receipts":
            if self.receipts_mode == "down":
                return httpx.Response(503)
            if self.receipts_mode == "forbidden":
                return _rpc_ok(
                    {"content": [{"type": "text", "text": "forbidden"}], "isError": True}
                )
            arguments = json.loads(request.content)["params"]["arguments"]
            self.receipts_calls.append(arguments)
            return _tool_ok(
                {
                    "items": [
                        {
                            "id": "rec-1",
                            "type": "payment",
                            "payment_id": arguments.get("payment_id"),
                            "status": "succeeded",
                            "items": [],
                        }
                    ],
                    "next_cursor": None,
                }
            )
        arguments = json.loads(request.content)["params"]["arguments"]
        self.calls.append(arguments)
        return _tool_ok(
            {
                "items": [
                    {
                        "id": "pay-1",
                        "status": "succeeded",
                        "amount": {"value": "100.00", "currency": "RUB"},
                    }
                ]
            }
        )


class FakeRest:
    """REST API ЮKassa: история возвратов."""

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/refunds"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "ref-1",
                            "payment_id": PAYMENT_ID,
                            "status": "succeeded",
                            "amount": {"value": "10.00", "currency": "RUB"},
                        }
                    ],
                    "next_cursor": None,
                },
            )
        raise AssertionError(f"{request.method} {request.url}")


def _make_mcp(
    settings: Settings, conn: sqlite3.Connection, fake: FakeMcp
) -> YooKassaMcpClient:
    return YooKassaMcpClient(settings, conn, transport=httpx.MockTransport(fake.handler))


def _make_rest(settings: Settings, conn: sqlite3.Connection) -> YooKassaRestClient:
    return YooKassaRestClient(settings, conn, transport=httpx.MockTransport(FakeRest().handler))


def _router(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    mcp: YooKassaMcpClient | None = None,
    rest: YooKassaRestClient | None = None,
    digest: dict[str, Any] | None = None,
) -> RopToolRouter:
    hitl = HitlService(conn, catalog, carts, mcp, rest)
    payload = digest if digest is not None else {"summary_text": "Сводка", "id": 1}
    return RopToolRouter(conn, mcp, hitl, lambda: payload)


def _seed_paid_order(conn: sqlite3.Connection, carts: CartService) -> None:
    """Оплаченный заказ с исполненным возвратом по заявке."""
    carts.update_cart(
        SESSION,
        sku="DECK-45-140",
        length_m=4.0,
        width_m=3.0,
        lengths_mm=[4000],
        services=["PAINT"],
    )
    state = carts._orders.get_cart(SESSION)  # noqa: SLF001 — снимок корзины
    assert state is not None
    now = utc_now_iso()
    SqliteOrderAdapter(conn).create_order(
        Order(
            order_id=ORDER_ID,
            session_id=SESSION,
            status="paid",
            total_rub=12144.0,
            yookassa_payment_id=PAYMENT_ID,
            payment_status="succeeded",
            items=[item.model_copy(deep=True) for item in state.items],
            created_at=now,
            updated_at=now,
        )
    )
    conn.execute(
        "INSERT INTO order_change_requests (request_id, order_id, session_id, kind, status, "
        "delta_rub, yookassa_refund_id, decided_by, created_at, updated_at) "
        "VALUES ('req-1', ?, ?, 'modify', 'executed', -7084.0, 'ref-1', 'Анна', ?, ?)",
        (ORDER_ID, SESSION, now, now),
    )
    conn.commit()


# --- схемы ----------------------------------------------------------------


def test_schemas_are_nine_read_only_tools(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    schemas = _router(conn, catalog, carts).schemas()

    names = [schema["function"]["name"] for schema in schemas]
    assert len(schemas) == 9
    assert set(names) == READ_ONLY_TOOLS
    for schema in schemas:
        assert schema["type"] == "function"
        assert schema["function"]["description"]
        assert schema["function"]["parameters"]["type"] == "object"
    # Ни одного тула записи/апрува: только чтение (get_* и сверка).
    for name in names:
        assert name.startswith(("get_", "reconcile_"))
    forbidden = ("create", "update", "approve", "reject", "cancel", "change", "delete")
    for name in names:
        assert not any(word in name for word in forbidden)


# --- диспетчеризация ------------------------------------------------------


async def test_get_yookassa_payments_uses_mcp(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    fake = FakeMcp()
    router = _router(conn, catalog, carts, mcp=_make_mcp(settings, conn, fake))

    result = await router.dispatch(
        "get_yookassa_payments", {"status": "succeeded", "limit": 5}, SESSION
    )

    assert result["source"] == "mcp"
    assert result["items"][0]["id"] == "pay-1"
    assert fake.calls == [{"limit": 5, "status": "succeeded"}]


async def test_get_yookassa_payments_clamps_limit(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    fake = FakeMcp()
    router = _router(conn, catalog, carts, mcp=_make_mcp(settings, conn, fake))

    await router.dispatch("get_yookassa_payments", {"limit": 500}, SESSION)

    assert fake.calls[0]["limit"] == 100


async def test_get_yookassa_payments_without_mcp_is_error(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    router = _router(conn, catalog, carts, mcp=None)
    result = await router.dispatch("get_yookassa_payments", {}, SESSION)
    assert "error" in result


async def test_get_yookassa_payments_mcp_down_is_error(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    fake = FakeMcp()
    fake.mode = "down"
    router = _router(conn, catalog, carts, mcp=_make_mcp(settings, conn, fake))

    result = await router.dispatch("get_yookassa_payments", {}, SESSION)

    assert "error" in result
    assert "платёжный сервис недоступен" in result["error"]


async def test_get_yookassa_payments_tool_error_is_error(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    fake = FakeMcp()
    fake.mode = "tool_error"
    router = _router(conn, catalog, carts, mcp=_make_mcp(settings, conn, fake))

    result = await router.dispatch("get_yookassa_payments", {}, SESSION)

    assert "error" in result


async def test_get_funnel_metrics(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    carts.update_cart(SESSION, sku="DECK-45-140", pieces=2, length_mm=4000)
    router = _router(conn, catalog, carts)

    result = await router.dispatch("get_funnel_metrics", {"since_hours": 24}, SESSION)

    assert result["funnel"]["dialogs"] == 1
    assert result["funnel"]["with_cart"] == 1
    assert "by_service" in result["call_stats"]


async def test_get_funnel_metrics_bad_since_is_error(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    router = _router(conn, catalog, carts)
    result = await router.dispatch("get_funnel_metrics", {"since_hours": 0}, SESSION)
    assert "error" in result


async def test_get_unpaid_orders(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    now = utc_now_iso()
    conn.execute(
        "INSERT INTO sessions (session_id, role, channel, created_at) "
        "VALUES (?, 'client', 'widget', ?)",
        (SESSION, now),
    )
    SqliteOrderAdapter(conn).create_order(
        Order(
            order_id="o-pending",
            session_id=SESSION,
            status="pending_payment",
            total_rub=500.0,
            yookassa_payment_id="pay-pending",
            confirmation_url="https://demo.example/pay",
            created_at=now,
            updated_at=now,
        )
    )
    conn.execute(
        "INSERT INTO pending_payment_queue (session_id, order_id, amount_rub, description, "
        "created_at, status) VALUES (?, 'o-pending', 500, 'd', ?, 'queued')",
        (SESSION, now),
    )
    conn.commit()
    router = _router(conn, catalog, carts)

    result = await router.dispatch("get_unpaid_orders", {}, SESSION)

    assert [row["order_id"] for row in result["unpaid"]] == ["o-pending"]
    assert result["unpaid"][0]["reminded"] is False
    assert [row["order_id"] for row in result["manual_queue"]] == ["o-pending"]


async def test_get_pending_hitl_requests(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_paid_order(conn, carts)
    conn.execute(
        "INSERT INTO order_change_requests (request_id, order_id, session_id, kind, status, "
        "delta_rub, created_at, updated_at) "
        "VALUES ('req-pending', ?, ?, 'modify', 'pending_approval', -100.0, ?, ?)",
        (ORDER_ID, SESSION, utc_now_iso(), utc_now_iso()),
    )
    conn.commit()
    router = _router(conn, catalog, carts)

    result = await router.dispatch("get_pending_hitl_requests", {}, SESSION)

    assert [item["request_id"] for item in result["requests"]] == ["req-pending"]
    assert result["requests"][0]["status"] == "pending_approval"


async def test_get_refund_history_merges_remote_and_local(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    _seed_paid_order(conn, carts)
    rest = _make_rest(settings, conn)
    router = _router(conn, catalog, carts, rest=rest)

    result = await router.dispatch("get_refund_history", {"payment_id": PAYMENT_ID}, SESSION)

    assert result["yookassa"]["items"][0]["id"] == "ref-1"
    assert "error" not in result["yookassa"]
    assert result["local"][0]["refund_id"] == "ref-1"
    assert result["local"][0]["amount_rub"] == pytest.approx(7084.0)


async def test_get_refund_history_without_rest_reports_error(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    router = _router(conn, catalog, carts, rest=None)
    result = await router.dispatch("get_refund_history", {}, SESSION)
    assert result["yookassa"]["error"]
    assert result["local"] == []


async def test_get_morning_summary_uses_provider(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    router = _router(conn, catalog, carts, digest={"summary_text": "Сводка ночи", "id": 7})
    result = await router.dispatch("get_morning_summary", {}, SESSION)
    assert result == {"summary_text": "Сводка ночи", "id": 7}


async def test_unknown_tool_is_error(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    router = _router(conn, catalog, carts)
    result = await router.dispatch("approve_request", {}, SESSION)
    assert "error" in result

# --- сверка финансов и статус МойСклад ------------------------------------


async def test_reconcile_night_finance_with_mcp(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    now = utc_now_iso()
    conn.execute(
        "INSERT INTO sessions (session_id, role, channel, created_at) "
        "VALUES (?, 'client', 'widget', ?)",
        (SESSION, now),
    )
    SqliteOrderAdapter(conn).create_order(
        Order(
            order_id="o-rec",
            session_id=SESSION,
            status="paid",
            total_rub=1000.0,
            yookassa_payment_id="pay-1",
            payment_mode="deposit",
            deposit_rub=200.0,
            paid_rub=200.0,
            remaining_rub=800.0,
            created_at=now,
            updated_at=now,
        )
    )
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    router = _router(conn, catalog, carts, mcp=mcp)
    try:
        result = await router.dispatch(
            "reconcile_night_finance", {"since_hours": 24}, SESSION
        )
    finally:
        await mcp.aclose()

    reconciliation = result["reconciliation"]
    assert reconciliation["payments_available"] is True
    assert reconciliation["matched"] == ["pay-1"]
    assert reconciliation["totals"]["deposits_received_rub"] == pytest.approx(200.0)
    assert reconciliation["totals"]["remaining_due_rub"] == pytest.approx(800.0)
    assert "совпало 1" in result["summary"]


async def test_reconcile_night_finance_mcp_down_reports_unavailable(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    fake = FakeMcp()
    fake.mode = "down"
    mcp = _make_mcp(settings, conn, fake)
    router = _router(conn, catalog, carts, mcp=mcp)
    try:
        result = await router.dispatch("reconcile_night_finance", {}, SESSION)
    finally:
        await mcp.aclose()

    assert result["payments_error"]
    assert result["reconciliation"]["payments_available"] is False
    assert "недоступна" in result["summary"]


async def test_get_moysklad_status_without_ms_is_honest(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    router = _router(conn, catalog, carts)

    result = await router.dispatch("get_moysklad_status", {}, SESSION)

    assert result["configured"] is False
    assert result["healthy"] is None
    assert "не подключён" in result["message"]
    assert set(result["orders"]) == {"synced", "failed", "not_configured"}
    assert result["recent_orders"] == []


class FakeMs:
    """Минимальный клиент МойСклад для чтения состояния."""

    async def health_check(self) -> bool:
        return True

    async def list_recent_orders(self, limit: int = 5) -> list[dict[str, Any]]:
        return [
            {"id": "ms-1", "name": "Заказ 1", "sum": 100000, "moment": "2026-01-15"}
        ]


async def test_get_moysklad_status_with_ms(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    hitl = HitlService(conn, catalog, carts, None, None)
    router = RopToolRouter(conn, None, hitl, lambda: {}, ms=FakeMs())

    result = await router.dispatch("get_moysklad_status", {}, SESSION)

    assert result["configured"] is True
    assert result["healthy"] is True
    assert result["recent_orders"][0]["id"] == "ms-1"


async def test_reconcile_passes_created_at_window_and_missing_list(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    """Окно сверки уходит в MCP, платежи вне выборки честно помечаются."""
    now = utc_now_iso()
    conn.execute(
        "INSERT INTO sessions (session_id, role, channel, created_at) "
        "VALUES (?, 'client', 'widget', ?)",
        (SESSION, now),
    )
    SqliteOrderAdapter(conn).create_order(
        Order(
            order_id="o-window",
            session_id=SESSION,
            status="paid",
            total_rub=1000.0,
            yookassa_payment_id="pay-absent",
            created_at=now,
            updated_at=now,
        )
    )
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    router = _router(conn, catalog, carts, mcp=mcp)
    try:
        result = await router.dispatch(
            "reconcile_night_finance", {"since_hours": 2}, SESSION
        )
    finally:
        await mcp.aclose()

    assert fake.calls, "get_payments должен быть вызван"
    assert "created_at_gte" in fake.calls[0]
    # MCP отвергает микросекунды и смещение +00:00: формат должен быть
    # ISO 8601 с миллисекундами и Z.
    window = fake.calls[0]["created_at_gte"]
    assert window.endswith("Z")
    assert "." in window
    assert "+" not in window
    assert len(window) == len("2026-12-05T00:00:00.000Z")
    reconciliation = result["reconciliation"]
    assert reconciliation["payment_missing_in_list"] == ["pay-absent"]


async def test_get_payments_normalizes_llm_iso_window(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    """Дата, присланная моделью, уходит в MCP в формате ммм+Z, а не isoformat()."""
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    router = _router(conn, catalog, carts, mcp=mcp)
    try:
        await router.dispatch(
            "get_yookassa_payments",
            {"created_at_gte": "2026-12-05T00:00:00.123456+00:00"},
            SESSION,
        )
    finally:
        await mcp.aclose()

    assert fake.calls, "get_payments должен быть вызван"
    window = fake.calls[0]["created_at_gte"]
    assert window == "2026-12-05T00:00:00.000Z"


async def test_get_payments_normalizes_offset_and_date_only_window(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    """Смещение переводится в UTC, одна дата — полночь UTC, формат ммм+Z."""
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    router = _router(conn, catalog, carts, mcp=mcp)
    try:
        await router.dispatch(
            "get_yookassa_payments",
            {"created_at_gte": "2026-12-05T04:24:38.817666+03:00"},
            SESSION,
        )
        await router.dispatch(
            "get_yookassa_payments", {"created_at_gte": "2026-12-05"}, SESSION
        )
    finally:
        await mcp.aclose()

    windows = [call["created_at_gte"] for call in fake.calls]
    assert windows == [
        "2026-12-05T01:24:38.000Z",
        "2026-12-05T00:00:00.000Z",
    ]


async def test_get_payments_rejects_unparseable_window(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    """Мусорная дата — понятная ошибка аргумента, а не сбой MCP и не вызов."""
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    router = _router(conn, catalog, carts, mcp=mcp)
    try:
        result = await router.dispatch(
            "get_yookassa_payments", {"created_at_gte": "вчера"}, SESSION
        )
    finally:
        await mcp.aclose()

    assert "ISO-8601" in result["error"]
    assert fake.calls == [], "MCP не должен получать неразобранную дату"


async def test_local_refund_amount_from_audit(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    """Сумма локального возврата — фактическая из аудита, а не delta заявки."""
    _seed_paid_order(conn, carts)
    conn.execute(
        "INSERT INTO hitl_audit_log (ts, request_id, order_id, actor, action, "
        "details_json) VALUES (?, 'req-1', ?, 'manager:Анна', 'executed', ?)",
        (utc_now_iso(), ORDER_ID, json.dumps({"amount_rub": 3000.0})),
    )
    conn.commit()
    router = _router(conn, catalog, carts, rest=_make_rest(settings, conn))

    result = await router.dispatch("get_refund_history", {}, SESSION)

    assert result["local"][0]["amount_rub"] == pytest.approx(3000.0)


# --- чеки (get_order_receipts) --------------------------------------------


async def test_get_order_receipts_success(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    router = _router(conn, catalog, carts, mcp=mcp)
    try:
        result = await router.dispatch(
            "get_order_receipts", {"payment_id": "pay-1"}, SESSION
        )
    finally:
        await mcp.aclose()

    assert result["source"] == "mcp"
    assert result["items"][0]["id"] == "rec-1"
    assert fake.receipts_calls[0]["payment_id"] == "pay-1"


async def test_get_order_receipts_forbidden_is_honest(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    fake = FakeMcp()
    fake.receipts_mode = "forbidden"
    mcp = _make_mcp(settings, conn, fake)
    router = _router(conn, catalog, carts, mcp=mcp)
    try:
        result = await router.dispatch(
            "get_order_receipts", {"payment_id": "pay-1"}, SESSION
        )
    finally:
        await mcp.aclose()

    assert "error" in result
    assert "запрещ" in result["error"]


async def test_get_order_receipts_unavailable_is_honest(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    fake = FakeMcp()
    fake.receipts_mode = "down"
    mcp = _make_mcp(settings, conn, fake)
    router = _router(conn, catalog, carts, mcp=mcp)
    try:
        result = await router.dispatch(
            "get_order_receipts", {"payment_id": "pay-1"}, SESSION
        )
    finally:
        await mcp.aclose()

    assert "error" in result
    assert "недоступен" in result["error"]


async def test_get_order_receipts_passes_cursor(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, settings: Settings
) -> None:
    """m4: тул РОПа прокидывает необязательный cursor в MCP get_receipts."""
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    router = _router(conn, catalog, carts, mcp=mcp)
    try:
        result = await router.dispatch(
            "get_order_receipts",
            {"payment_id": "pay-1", "cursor": "cursor-2"},
            SESSION,
        )
    finally:
        await mcp.aclose()

    assert result["source"] == "mcp"
    assert fake.receipts_calls[0]["cursor"] == "cursor-2"

# --- tenant-фильтр read-only инструментов ----------------------------------


def _tenant_router(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    tenant_id: str,
) -> RopToolRouter:
    hitl = HitlService(conn, catalog, carts, None, None)
    return RopToolRouter(
        conn, None, hitl, lambda: {}, tenant_id=tenant_id, tenant_name=tenant_id
    )


def _seed_two_tenants(conn: sqlite3.Connection) -> None:
    """По одному оплаченному и одному неоплаченному заказу в каждом домене."""
    now = utc_now_iso()
    for tenant_id, prefix in (("lumber", "l"), ("tiles", "t")):
        conn.execute(
            "INSERT INTO sessions (session_id, role, channel, tenant_id, created_at) "
            "VALUES (?, 'client', 'widget', ?, ?)",
            (f"{prefix}-s", tenant_id, now),
        )
        conn.execute(
            "INSERT INTO orders (order_id, session_id, status, total_rub, tenant_id, "
            "yookassa_payment_id, ms_sync_status, created_at, updated_at) "
            "VALUES (?, ?, 'paid', 1000, ?, ?, 'synced', ?, ?)",
            (f"{prefix}-paid", f"{prefix}-s", tenant_id, f"demo-{prefix}", now, now),
        )
        conn.execute(
            "INSERT INTO orders (order_id, session_id, status, total_rub, tenant_id, "
            "yookassa_payment_id, ms_sync_status, created_at, updated_at) "
            "VALUES (?, ?, 'pending_payment', 500, ?, ?, 'not_configured', ?, ?)",
            (f"{prefix}-pending", f"{prefix}-s", tenant_id, f"pay-{prefix}", now, now),
        )
    conn.commit()


def test_router_tenant_filters_local_tools(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_two_tenants(conn)
    tiles = _tenant_router(conn, catalog, carts, "tiles")

    unpaid = tiles._get_unpaid()  # noqa: SLF001 — прямой вызов локального тула
    assert [row["order_id"] for row in unpaid["unpaid"]] == ["t-pending"]

    funnel = tiles._get_funnel({})  # noqa: SLF001
    assert funnel["funnel"]["orders"] == 2
    assert funnel["funnel"]["paid_total_rub"] == pytest.approx(1000.0)


async def test_router_tenant_filters_ms_sync_stats(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_two_tenants(conn)
    tiles = _tenant_router(conn, catalog, carts, "tiles")

    result = await tiles.dispatch("get_moysklad_status", {}, SESSION)

    assert result["orders"] == {"synced": 1, "failed": 0, "not_configured": 1}
    assert result["shared_account"] is True


def test_ms_sync_stats_ignores_demo_orders(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    """Синтетические demo-заказы не считаются «не отправленными на склад»."""
    _seed_two_tenants(conn)
    now = utc_now_iso()
    conn.execute(
        "INSERT INTO orders (order_id, session_id, status, total_rub, tenant_id, "
        "yookassa_payment_id, ms_sync_status, created_at, updated_at) "
        "VALUES ('demo-order-test', 'l-s', 'paid', 100, 'lumber', "
        "'demo-pay-test', 'not_configured', ?, ?)",
        (now, now),
    )
    conn.commit()

    lumber = _tenant_router(conn, catalog, carts, "lumber")

    assert lumber._ms_sync_stats()["not_configured"] == 1  # noqa: SLF001


async def test_router_tenant_reconcile_marks_shared_account(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_two_tenants(conn)
    tiles = _tenant_router(conn, catalog, carts, "tiles")

    result = await tiles.dispatch("reconcile_night_finance", {}, SESSION)

    assert result["tenant_id"] == "tiles"
    assert result["shared_account"] is True
    # MCP без клиента: сверка честно недоступна, локальные заказы — только tiles.
    assert result["reconciliation"]["payments_available"] is False
    assert result["reconciliation"]["local_without_payment"] == []


async def test_router_tenant_morning_summary_is_not_global(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    """Сводка РОПа закреплённого магазина не показывает цифры соседнего.

    Сохранённый дайджест воркера общий для инстанса: для tenant-агента он
    подменяется срезом по своему `tenant_id`.
    """
    _seed_two_tenants(conn)
    hitl = HitlService(conn, catalog, carts, None, None)
    global_digest = {
        "id": 7,
        "ts": utc_now_iso(),
        "payload": {"funnel": {"orders": 99}},
        "summary_text": "Общая сводка",
    }
    tiles = RopToolRouter(
        conn,
        None,
        hitl,
        lambda: global_digest,
        tenant_id="tiles",
        tenant_name="ГранитПро",
    )

    result = await tiles.dispatch("get_morning_summary", {}, SESSION)

    assert result["tenant_id"] == "tiles"
    assert result["payload"]["funnel"]["orders"] == 2
    assert result["payload"]["funnel"]["paid_total_rub"] == pytest.approx(1000.0)
    assert [row["order_id"] for row in result["payload"]["unpaid"]] == ["t-pending"]
    assert result["summary_text"] != "Общая сводка"
    assert result["summary_text"].startswith("Сводка")


async def test_router_global_morning_summary_keeps_digest(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    """Без закреплённого тенанта отдаётся сохранённый дайджест воркера."""
    _seed_two_tenants(conn)
    router = _router(conn, catalog, carts, digest={"summary_text": "Общая", "id": 3})

    result = await router.dispatch("get_morning_summary", {}, SESSION)

    assert result == {"summary_text": "Общая", "id": 3}
