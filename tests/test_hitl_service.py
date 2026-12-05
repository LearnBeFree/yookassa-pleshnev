"""Тесты HITL-сервиса: заявки на изменение оплаченного заказа и их апрув.

MCP и REST подменяются `httpx.MockTransport` со скриптованными ответами:
проверяется механика заявок, денежных операций после апрува, аудита и
уведомлений клиенту. Живой путь (реальная песочница) — отдельный `live`-тест.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.cart_service import CartService
from app.catalog import Catalog
from app.config import Settings
from app.db import connect, init_schema, load_kb_articles, reset_and_seed, utc_now_iso
from app.hitl_service import (
    FAILED_NOTICE_TEXT,
    HitlConflict,
    HitlError,
    HitlNotFound,
    HitlService,
    _client_message,
)
from app.mcp_client import YooKassaMcpClient
from app.ports import (
    ChangeRequest,
    Order,
    SqliteDialogStore,
    SqliteInventoryAdapter,
    SqliteOrderAdapter,
    SqliteReservationAdapter,
)
from app.yookassa_rest import YooKassaRestClient

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
SESSION = "s-hitl"
OTHER_SESSION = "s-other"
SHOP_ID = "123456"
SECRET = "test_shop_secret"
ORDER_ID = "order-hitl-0001"
PAYMENT_ID = "pay-hitl-1"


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
        yookassa_shop_id=SHOP_ID,
        yookassa_api_secret=SECRET,
        yookassa_api_base_url="https://api.test/v3",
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


def _payment_payload(payment_id: str = "pay-extra-1", value: str = "100.00") -> dict[str, Any]:
    return {
        "id": payment_id,
        "status": "pending",
        "amount": {"value": value, "currency": "RUB"},
        "confirmation_url": f"https://yoomoney.ru/checkout/{payment_id}",
        "description": "Доплата",
        "created_at": "2026-01-15T10:00:00Z",
    }


def _refund_payload(refund_id: str = "ref-1", value: str = "10.00") -> dict[str, Any]:
    return {
        "id": refund_id,
        "payment_id": PAYMENT_ID,
        "status": "succeeded",
        "amount": {"value": value, "currency": "RUB"},
        "created_at": "2026-01-15T10:00:00Z",
        "description": "Возврат",
    }


class FakeMcp:
    """MCP-сервер: initialize, notifications, create_payment и create_refund."""

    def __init__(self) -> None:
        self.create_calls = 0
        self.amounts: list[str] = []
        self.descriptions: list[str] = []
        self.mode = "ok"
        # Сверка платежей (get_payments) недоступна — имитация обрыва.
        self.list_mode = "ok"
        # Уже существующие платежи (сверка перед create_payment).
        self.payments: list[dict[str, Any]] = []
        # create_refund: счётчик и режим (ok|forbidden|down|tool_error).
        self.refund_calls = 0
        self.refund_mode = "ok"
        self.refund_arguments: list[dict[str, Any]] = []
        # Колбэк после попытки create_refund (например, «возврат уже создан»).
        self.on_create: Callable[[], None] | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        name = _tool_name(request)
        if name == "get_payments":
            if self.list_mode == "down":
                return httpx.Response(503)
            return _tool_ok({"items": self.payments})
        if name == "create_refund":
            self.refund_calls += 1
            if self.on_create is not None:
                self.on_create()
            arguments = json.loads(request.content)["params"]["arguments"]
            self.refund_arguments.append(arguments)
            if self.refund_mode == "forbidden":
                return _rpc_ok(
                    {"content": [{"type": "text", "text": "forbidden"}], "isError": True}
                )
            if self.refund_mode == "tool_error":
                return _rpc_ok(
                    {"content": [{"type": "text", "text": "bad"}], "isError": True}
                )
            if self.refund_mode == "down":
                return httpx.Response(503)
            return _tool_ok(_refund_payload(value=str(arguments["amount"]["value"])))
        if self.mode == "down":
            return httpx.Response(503)
        arguments = json.loads(request.content)["params"]["arguments"]
        self.create_calls += 1
        self.amounts.append(str(arguments["amount"]["value"]))
        self.descriptions.append(str(arguments["description"]))
        return _tool_ok(_payment_payload(value=str(arguments["amount"]["value"])))


class FakeRest:
    """REST API ЮKassa: POST /refunds и GET /refunds со счётчиками."""

    def __init__(self) -> None:
        self.refund_calls = 0
        self.idempotence_keys: list[str] = []
        self.bodies: list[dict[str, Any]] = []
        self.list_queries: list[dict[str, str]] = []
        self.mode = "ok"
        # phantom: POST создаёт возврат на транспорте, но отвечает 503 (ответ
        # потерян). list_mode: "down" — сверка возвратов (GET) недоступна.
        self.phantom = False
        self.list_mode = "ok"
        # Уже существующие возвраты (сверка перед create_refund).
        self.refunds: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/refunds"):
            self.refund_calls += 1
            self.idempotence_keys.append(request.headers["idempotence-key"])
            body = json.loads(request.content)
            self.bodies.append(body)
            if self.phantom:
                if not self.refunds:
                    self.refunds.append(
                        _refund_payload(value=body["amount"]["value"])
                        | {"description": body.get("description", "")}
                    )
                return httpx.Response(503)
            if self.mode == "down":
                return httpx.Response(503)
            return httpx.Response(200, json=_refund_payload(value=body["amount"]["value"]))
        if request.method == "GET" and request.url.path.endswith("/refunds"):
            self.list_queries.append(dict(request.url.params))
            if self.list_mode == "down":
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={"items": self.refunds, "next_cursor": "cursor-2"},
            )
        raise AssertionError(f"{request.method} {request.url}")


def _make_mcp(
    settings: Settings, conn: sqlite3.Connection, fake: FakeMcp
) -> YooKassaMcpClient:
    return YooKassaMcpClient(settings, conn, transport=httpx.MockTransport(fake.handler))


def _make_rest(
    settings: Settings, conn: sqlite3.Connection, fake: FakeRest
) -> YooKassaRestClient:
    return YooKassaRestClient(settings, conn, transport=httpx.MockTransport(fake.handler))


def _seed_paid_order(
    conn: sqlite3.Connection,
    carts: CartService,
    *,
    session_id: str = SESSION,
    order_id: str = ORDER_ID,
    payment_id: str | None = PAYMENT_ID,
    status: str = "paid",
) -> Order:
    """Оплаченный заказ из эталонной корзины: доска 4×3 м + покраска."""
    carts.update_cart(
        session_id,
        sku="DECK-45-140",
        length_m=4.0,
        width_m=3.0,
        lengths_mm=[4000],
        services=["PAINT"],
    )
    state = carts._orders.get_cart(session_id)  # noqa: SLF001 — снимок корзины
    assert state is not None
    now = utc_now_iso()
    order = Order(
        order_id=order_id,
        session_id=session_id,
        status=status,  # type: ignore[arg-type] — статус задаёт тест
        total_rub=12144.0,
        yookassa_payment_id=payment_id,
        payment_status="succeeded" if payment_id else None,
        items=[item.model_copy(deep=True) for item in state.items],
        created_at=now,
        updated_at=now,
    )
    SqliteOrderAdapter(conn).create_order(order)
    return order


def _service(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    mcp: YooKassaMcpClient | None = None,
    rest: YooKassaRestClient | None = None,
    *,
    mcp_refunds_enabled: bool = False,
) -> HitlService:
    return HitlService(
        conn, catalog, carts, mcp, rest, mcp_refunds_enabled=mcp_refunds_enabled
    )


def _audit_actions(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT action FROM hitl_audit_log ORDER BY id").fetchall()
    return [str(row["action"]) for row in rows]


def _assistant_messages(conn: sqlite3.Connection, session_id: str = SESSION) -> list[str]:
    """Уведомления клиенту: буфер уведомлений (в историю пишет агентный цикл)."""
    return SqliteDialogStore(conn).drain_notifications(session_id)


# --- создание заявок: типы решения ----------------------------------------


async def test_modify_refund_resolution(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    """Меньше досок → delta<0 → refund; услуга пересчитана каскадом."""
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)

    request = await service.request_order_change(
        SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "передумал по площади"
    )

    assert request.status == "pending_approval"
    assert request.kind == "modify"
    assert request.resolution_type == "refund"
    assert request.old_total_rub == pytest.approx(12144.0)
    # 10 досок × 450 = 4500 + покраска 10 × 0.56 м² × 100 = 560 → 5060.
    assert request.new_total_rub == pytest.approx(5060.0)
    assert request.delta_rub == pytest.approx(-7084.0)
    deck = next(item for item in request.proposed_items if item.sku == "DECK-45-140")
    paint = next(item for item in request.proposed_items if item.sku == "PAINT")
    assert deck.pieces == 10
    assert paint.pieces == 10
    assert paint.line.amount == pytest.approx(560.0)
    assert _audit_actions(conn) == ["request_created"]
    # Заказ не меняется до апрува.
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.total_rub == pytest.approx(12144.0)


async def test_modify_extra_payment_resolution(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    """Больше досок → delta>0 → extra_payment."""
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)

    request = await service.request_order_change(
        SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "нужно больше"
    )

    assert request.resolution_type == "extra_payment"
    assert request.delta_rub > 0
    assert request.new_total_rub == pytest.approx(30 * 450 + 30 * 0.56 * 100)


async def test_modify_no_payment_resolution(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    """Смена длины при той же сумме → no_payment."""
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)

    request = await service.request_order_change(
        SESSION,
        ORDER_ID,
        [{"sku": "DECK-45-140", "pieces": 24, "length_mm": 4000}],
        "без изменений",
    )

    assert request.resolution_type == "no_payment"
    assert request.delta_rub == pytest.approx(0.0)


async def test_modify_remove_board_removes_services(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    """Удаление доски удаляет и её услуги; остаётся штучный товар."""
    _seed_paid_order(conn, carts)
    carts.update_cart(SESSION, sku="SCREW-5-50-100", pieces=2)
    state = carts._orders.get_cart(SESSION)  # noqa: SLF001
    assert state is not None
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    order.items = [item.model_copy(deep=True) for item in state.items]
    order.total_rub = 12144.0 + 700.0
    SqliteOrderAdapter(conn).update_order(order)
    service = _service(conn, catalog, carts)

    request = await service.request_order_change(
        SESSION, ORDER_ID, [{"sku": "DECK-45-140", "remove": True}], "доска не нужна"
    )

    assert [item.sku for item in request.proposed_items] == ["SCREW-5-50-100"]
    assert request.new_total_rub == pytest.approx(700.0)
    assert request.resolution_type == "refund"


# --- отклонения при создании заявки ---------------------------------------


async def test_foreign_session_rejected(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)
    with pytest.raises(HitlError, match="другой сессии"):
        await service.request_order_change(
            OTHER_SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "x"
        )


async def test_unknown_order_is_not_found(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    service = _service(conn, catalog, carts)
    with pytest.raises(HitlNotFound):
        await service.request_order_change(
            SESSION, "missing", [{"sku": "DECK-45-140", "pieces": 10}], "x"
        )


async def test_unpaid_order_rejected(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_paid_order(conn, carts, status="pending_payment")
    service = _service(conn, catalog, carts)
    with pytest.raises(HitlError, match="оплаченный"):
        await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "x"
        )


async def test_order_without_payment_rejected(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_paid_order(conn, carts, payment_id=None)
    service = _service(conn, catalog, carts)
    with pytest.raises(HitlError, match="платежа"):
        await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "x"
        )


@pytest.mark.parametrize(
    ("changes", "reason", "match"),
    [
        ([], "x", "пустым"),
        ([{"sku": "DECK-45-140", "pieces": 10}], "  ", "причину"),
        ([{"sku": "DECK-45-140", "remove": True}], "x", "отмен"),
        ([{"sku": "DECK-45-140", "qty": 3}], "x", "неизвестные поля"),
        ([{"pieces": 3}], "x", "sku"),
    ],
)
async def test_bad_changes_rejected(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    changes: list[dict[str, Any]],
    reason: str,
    match: str,
) -> None:
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)
    with pytest.raises(HitlError, match=match):
        await service.request_order_change(SESSION, ORDER_ID, changes, reason)
    assert conn.execute("SELECT COUNT(*) FROM order_change_requests").fetchone()[0] == 0


async def test_snapshot_mismatch_rejected(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    """Сумма снимка позиций не совпадает с total_rub — инвариант нарушен."""
    order = _seed_paid_order(conn, carts)
    order.total_rub = 999.0
    SqliteOrderAdapter(conn).update_order(order)
    service = _service(conn, catalog, carts)
    with pytest.raises(HitlError, match="снимок"):
        await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "x"
        )


async def test_second_open_request_conflict(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)
    first = await service.request_order_change(
        SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "x"
    )
    with pytest.raises(HitlConflict):
        await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 12}], "y"
        )
    assert service.get_open_request(ORDER_ID) is not None
    assert service.get_open_request(ORDER_ID).request_id == first.request_id  # type: ignore[union-attr]


# --- апрув: возврат -------------------------------------------------------


async def test_approve_refund_updates_order_and_audit(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        approved = await service.approve_request(request.request_id, "Анна", "ок")
    finally:
        await rest.aclose()

    assert approved.status == "executed"
    assert approved.yookassa_refund_id == "ref-1"
    assert fake.refund_calls == 1
    assert fake.idempotence_keys == [f"hitl-{request.request_id}"]
    assert fake.bodies[0]["payment_id"] == PAYMENT_ID
    assert fake.bodies[0]["amount"] == {"value": "7084.00", "currency": "RUB"}
    assert fake.bodies[0]["description"] == (
        f"Возврат по заказу {ORDER_ID[:8]}, заявка {request.request_id[:8]}"
    )

    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.status == "paid"
    assert order.total_rub == pytest.approx(5060.0)
    assert sorted(item.sku for item in order.items) == ["DECK-45-140", "PAINT"]
    assert _audit_actions(conn) == ["request_created", "executed"]
    executed = conn.execute(
        "SELECT actor, details_json FROM hitl_audit_log WHERE action = 'executed'"
    ).fetchone()
    assert executed["actor"] == "manager:Анна"
    details = json.loads(executed["details_json"])
    assert details["resolution_type"] == "refund"
    assert details["refund_id"] == "ref-1"
    messages = _assistant_messages(conn)
    assert messages
    assert "7084.00" in messages[-1]


async def test_approve_cancel_sets_cancelled(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_cancel(SESSION, ORDER_ID, "не нужен")
        assert request.kind == "cancel"
        assert request.proposed_items == []
        assert request.new_total_rub == pytest.approx(0.0)
        assert request.delta_rub == pytest.approx(-12144.0)
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert approved.status == "executed"
    assert fake.bodies[0]["amount"]["value"] == "12144.00"
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.status == "cancelled"
    assert "отмену" in _assistant_messages(conn)[-1]


# --- апрув: доплата -------------------------------------------------------


async def test_approve_extra_payment_via_mcp(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_paid_order(conn, carts)
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = _service(conn, catalog, carts, mcp=mcp)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    assert approved.status == "executed"
    assert fake.create_calls == 1
    assert fake.amounts == [f"{request.delta_rub:.2f}"]
    assert fake.descriptions == [
        f"Доплата к заказу {ORDER_ID[:8]}, заявка {request.request_id[:8]}"
    ]
    assert approved.extra_payment_id == "pay-extra-1"
    assert approved.extra_confirmation_url == "https://yoomoney.ru/checkout/pay-extra-1"
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.status == "paid"
    assert order.total_rub == pytest.approx(request.new_total_rub)
    assert "https://yoomoney.ru/checkout/pay-extra-1" in _assistant_messages(conn)[-1]


async def test_approve_no_payment_updates_order(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)
    request = await service.request_order_change(
        SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 24}], "без изменений"
    )
    approved = await service.approve_request(request.request_id, "Анна")
    assert approved.status == "executed"
    assert approved.resolution_type == "no_payment"
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.total_rub == pytest.approx(12144.0)


# --- сбои и идемпотентность -----------------------------------------------


async def test_rest_failure_marks_failed_and_retry_same_key(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """503×3 → failed, заказ не тронут; повтор — тот же Idempotence-Key."""
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    fake.mode = "down"
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        failed = await service.approve_request(request.request_id, "Анна")
        assert failed.status == "failed"
        assert failed.last_error
        assert fake.refund_calls == 3
        order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
        assert order is not None
        assert order.total_rub == pytest.approx(12144.0)
        assert _audit_actions(conn) == ["request_created", "execution_failed"]

        fake.mode = "ok"
        retried = await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert retried.status == "executed"
    assert fake.refund_calls == 4
    assert set(fake.idempotence_keys) == {f"hitl-{request.request_id}"}
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.total_rub == pytest.approx(5060.0)


async def test_mcp_failure_marks_failed(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_paid_order(conn, carts)
    fake = FakeMcp()
    fake.mode = "down"
    mcp = _make_mcp(settings, conn, fake)
    service = _service(conn, catalog, carts, mcp=mcp)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        failed = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    assert failed.status == "failed"
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.total_rub == pytest.approx(12144.0)
    assert "execution_failed" in _audit_actions(conn)


async def test_mcp_tool_error_marks_failed_without_rest_fallback(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """MCP `isError` (McpToolError) → заявка failed, один вызов, без REST-fallback."""
    _seed_paid_order(conn, carts)
    fake_mcp = FakeMcp()
    fake_mcp.refund_mode = "tool_error"
    fake_rest = FakeRest()
    mcp = _make_mcp(settings, conn, fake_mcp)
    rest = _make_rest(settings, conn, fake_rest)
    service = _service(
        conn, catalog, carts, mcp=mcp, rest=rest, mcp_refunds_enabled=True
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        failed = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()
        await rest.aclose()

    assert failed.status == "failed"
    assert fake_mcp.refund_calls == 1
    # Fallback на REST допустим только при McpForbiddenError.
    assert fake_rest.refund_calls == 0
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.total_rub == pytest.approx(12144.0)
    assert "execution_failed" in _audit_actions(conn)


async def test_double_approve_does_not_repeat_refund(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        first = await service.approve_request(request.request_id, "Анна")
        with pytest.raises(HitlConflict):
            await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert first.status == "executed"
    assert fake.refund_calls == 1


async def test_approve_after_reject_conflict(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)
    request = await service.request_order_change(
        SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
    )
    await service.reject_request(request.request_id, "Анна", "не согласовано")
    with pytest.raises(HitlConflict):
        await service.approve_request(request.request_id, "Анна")


async def test_approve_requires_manager_name(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)
    request = await service.request_order_change(
        SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
    )
    with pytest.raises(HitlError, match="менеджера"):
        await service.approve_request(request.request_id, "  ")


async def test_approve_refund_without_rest_is_error(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)
    request = await service.request_order_change(
        SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
    )
    with pytest.raises(HitlError, match="возвраты не настроены"):
        await service.approve_request(request.request_id, "Анна")


# --- отказ ----------------------------------------------------------------


async def test_reject_request(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)
    request = await service.request_order_change(
        SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
    )
    rejected = await service.reject_request(request.request_id, "Анна", "не согласовано")

    assert rejected.status == "rejected"
    assert rejected.decided_by == "Анна"
    assert _audit_actions(conn) == ["request_created", "rejected"]
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.total_rub == pytest.approx(12144.0)
    messages = _assistant_messages(conn)
    assert messages
    assert "отклонил" in messages[-1]
    with pytest.raises(HitlConflict):
        await service.reject_request(request.request_id, "Анна")


# --- чтение ---------------------------------------------------------------


async def test_list_requests_and_audit(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    _seed_paid_order(conn, carts)
    service = _service(conn, catalog, carts)
    request = await service.request_order_change(
        SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
    )
    assert [item.request_id for item in service.list_requests()] == [request.request_id]
    assert len(service.list_requests("pending_approval")) == 1
    assert service.list_requests("executed") == []
    assert service.get_request(request.request_id).request_id == request.request_id
    with pytest.raises(HitlNotFound):
        service.get_request("missing")
    audit = service.audit_log()
    assert audit[0]["action"] == "request_created"
    assert audit[0]["actor"] == "client"


async def test_refund_history_queries_rest(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    fake = FakeRest()
    fake.refunds = [_refund_payload()]
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        history = await service.refund_history(PAYMENT_ID, limit=5)
    finally:
        await rest.aclose()

    assert fake.list_queries == [{"limit": "5", "payment_id": PAYMENT_ID}]
    assert history["items"][0]["id"] == "ref-1"
    assert history["next_cursor"] == "cursor-2"


async def test_refund_history_without_rest_is_error(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    service = _service(conn, catalog, carts)
    with pytest.raises(HitlError, match="возвраты не настроены"):
        await service.refund_history(PAYMENT_ID)


# --- регрессии: денежный путь, гонки и уведомления ------------------------


async def test_failed_request_blocks_second_request(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """B1: провалившаяся заявка остаётся открытой — второй денежный путь закрыт.

    Раньше `failed` не считалась открытой, и клиент мог создать вторую заявку
    по тому же заказу; апрув обеих вернул бы деньги дважды.
    """
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    fake.mode = "down"
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        failed = await service.approve_request(request.request_id, "Анна")
        assert failed.status == "failed"
        assert service.get_open_request(ORDER_ID) is not None
        with pytest.raises(HitlConflict, match="незакрытая заявка"):
            await service.request_order_change(
                SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 8}], "ещё меньше"
            )
    finally:
        await rest.aclose()


async def test_approve_stale_request_after_order_changed_is_conflict(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """B1: заказ изменился с момента заявки — апрув не возвращает деньги.

    Заявка устарела (заказ уже отменён), и её исполнение вернуло бы деньги по
    чужому состоянию заказа: вместо этого — `HitlConflict`, без вызова REST.
    """
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
        assert order is not None
        order.status = "cancelled"
        SqliteOrderAdapter(conn).update_order(order)
        with pytest.raises(HitlConflict, match="заказ изменился"):
            await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert fake.refund_calls == 0
    assert service.get_request(request.request_id).status == "pending_approval"


async def test_approve_refund_reuses_existing_refund(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """B1: повтор после неоднозначного сбоя не создаёт второй возврат.

    Прошлый вызов упал таймаутом, но возврат уже создался: сверка по платежу,
    сумме и метке заявки находит его, и `create_refund` не вызывается.
    Сумма из ЮKassa (`"7084.0"`) сравнивается численно с локальной (`"7084.00"`).
    """
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        fake.refunds = [
            _refund_payload(refund_id="ref-existing", value="7084.0")
            | {
                "description": (
                    f"Возврат по заказу {ORDER_ID[:8]}, заявка {request.request_id[:8]}"
                )
            }
        ]
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert approved.status == "executed"
    assert approved.yookassa_refund_id == "ref-existing"
    assert fake.refund_calls == 0
    assert fake.list_queries[0]["payment_id"] == PAYMENT_ID


async def test_approve_extra_payment_reuses_existing_payment(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """B1: повтор доплаты не создаёт второй платёж (сверка по описанию и сумме)."""
    _seed_paid_order(conn, carts)
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = _service(conn, catalog, carts, mcp=mcp)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        description = (
            f"Доплата к заказу {ORDER_ID[:8]}, заявка {request.request_id[:8]}"
        )
        fake.payments = [
            _payment_payload(payment_id="pay-existing", value=f"{request.delta_rub:.2f}")
            | {"description": description}
        ]
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    assert approved.status == "executed"
    assert approved.extra_payment_id == "pay-existing"
    assert fake.create_calls == 0


async def test_approve_extra_payment_matches_amount_numerically(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Сумма сверяется численно: `"7084.0"` из ЮKassa равна локальной `"7084.00"`."""
    _seed_paid_order(conn, carts)
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = _service(conn, catalog, carts, mcp=mcp)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        description = (
            f"Доплата к заказу {ORDER_ID[:8]}, заявка {request.request_id[:8]}"
        )
        fake.payments = [
            _payment_payload(payment_id="pay-existing", value=f"{request.delta_rub:.4f}")
            | {"description": description}
        ]
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    assert approved.status == "executed"
    assert approved.extra_payment_id == "pay-existing"
    assert fake.create_calls == 0


async def test_retry_failed_extra_payment_keeps_failed_when_lookup_down(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Повтор failed-доплаты при недоступной сверке не создаёт платёж вслепую.

    Тот же fail-closed, что и у возврата: исход предыдущего create_payment
    неизвестен, слепое создание могло бы списать деньги дважды, поэтому
    заявка остаётся `failed`, а отклонить её нельзя.
    """
    _seed_paid_order(conn, carts)
    fake = FakeMcp()
    fake.mode = "down"
    mcp = _make_mcp(settings, conn, fake)
    service = _service(conn, catalog, carts, mcp=mcp)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        failed = await service.approve_request(request.request_id, "Анна")
        assert failed.status == "failed"
        create_attempts = fake.create_calls

        fake.mode = "ok"
        fake.list_mode = "down"
        retried = await service.approve_request(request.request_id, "Анна")
        assert retried.status == "failed"
        assert retried.last_error == "сверка платежей недоступна, исход неизвестен"
        assert fake.create_calls == create_attempts

        with pytest.raises(HitlConflict, match="исход денежной операции неизвестен"):
            await service.reject_request(request.request_id, "Борис")
    finally:
        await mcp.aclose()


async def test_reject_races_approve_single_winner(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """B2: параллельные апрув и отказ — ровно один победитель, один возврат.

    Отказ берёт тот же лок заявки, что и апрув, а статус меняется CAS-переходом:
    проигравший получает `HitlConflict` и не перезаписывает решение.
    """
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        results = await asyncio.gather(
            service.approve_request(request.request_id, "Анна"),
            service.reject_request(request.request_id, "Борис"),
            return_exceptions=True,
        )
    finally:
        await rest.aclose()

    winners = [item for item in results if not isinstance(item, BaseException)]
    losers = [item for item in results if isinstance(item, BaseException)]
    assert len(winners) == 1
    assert len(losers) == 1
    assert isinstance(losers[0], HitlConflict)
    final = service.get_request(request.request_id)
    assert final.status in ("executed", "rejected")
    assert fake.refund_calls == (1 if final.status == "executed" else 0)


async def test_failed_request_notifies_client(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """N7: сбой исполнения тоже уведомляет клиента (буфер уведомлений)."""
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    fake.mode = "down"
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    messages = _assistant_messages(conn)
    assert messages
    assert "Не удалось провести изменение заказа" in messages[-1]


async def test_approve_audit_records_refund_status(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Аудит исполненного возврата хранит статус возврата из ответа ЮKassa."""
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    row = conn.execute(
        "SELECT details_json FROM hitl_audit_log WHERE action = 'executed'"
    ).fetchone()
    assert row is not None
    details = json.loads(row["details_json"])
    assert details["refund_status"] == "succeeded"
    assert details["refund_id"] == "ref-1"


async def test_mark_extra_payment_paid_is_idempotent(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Доплата отмечается полученной ровно один раз (второй тик — False)."""
    _seed_paid_order(conn, carts)
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = _service(conn, catalog, carts, mcp=mcp)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    pending = service.list_extra_payments_pending()
    assert [item.request_id for item in pending] == [request.request_id]
    assert service.mark_extra_payment_paid(request.request_id) is True
    assert service.mark_extra_payment_paid(request.request_id) is False
    assert service.list_extra_payments_pending() == []


# --- B-2/N-3/N-4: денежный исход провалившейся заявки ---------------------


async def test_reject_failed_refund_with_side_effect_is_conflict(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """B-2: возврат создан на транспорте, но ответ потерян — отказ запрещён.

    503 на POST после фактического создания: заявка `failed`. Отказ должен
    сверять возврат и требовать повторного апрува, а не отклонять заявку;
    вторая заявка по заказу закрыта, повторный апрув находит возврат.
    Всего транспорт создаёт ОДИН возврат.
    """
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    fake.phantom = True
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        failed = await service.approve_request(request.request_id, "Анна")
        assert failed.status == "failed"
        assert len(fake.refunds) == 1

        with pytest.raises(HitlConflict, match="повторите утверждение"):
            await service.reject_request(request.request_id, "Борис")

        with pytest.raises(HitlConflict, match="незакрытая заявка"):
            await service.request_order_change(
                SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 8}], "ещё меньше"
            )

        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert approved.status == "executed"
    assert approved.yookassa_refund_id == "ref-1"
    # Один успешный возврат на транспорте, повтор апрува не создал второй.
    assert len(fake.refunds) == 1
    assert fake.refund_calls == 3
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.total_rub == pytest.approx(5060.0)


async def test_approve_refund_fails_when_existing_canceled(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Отменённый возврат этой заявки — fail-closed: ручной возврат, без нового.

    Новый `create_refund` по отменённой операции вернул бы деньги повторно,
    поэтому заявка остаётся `failed` с явной ошибкой, клиент уведомлён,
    а отклонить её нельзя — только ручной разбор.
    """
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        fake.refunds = [
            _refund_payload(refund_id="ref-canceled", value="7084.00")
            | {
                "status": "canceled",
                "description": (
                    f"Возврат по заказу {ORDER_ID[:8]}, заявка {request.request_id[:8]}"
                ),
            }
        ]
        approved = await service.approve_request(request.request_id, "Анна")
        assert approved.status == "failed"
        assert approved.last_error == (
            "возврат отменён на стороне ЮKassa — требуется ручной возврат"
        )
        # Новый возврат не создавался вовсе.
        assert fake.refund_calls == 0
        with pytest.raises(HitlConflict, match="ручной возврат"):
            await service.reject_request(request.request_id, "Борис")
    finally:
        await rest.aclose()

    notifications = SqliteDialogStore(conn).drain_notifications(SESSION)
    assert notifications == [FAILED_NOTICE_TEXT.format(short=ORDER_ID[:8])]


async def test_retry_failed_refund_skips_create_when_lookup_down(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """N-4: повтор failed refund без сверки не создаёт возврат вслепую."""
    _seed_paid_order(conn, carts)
    fake = FakeRest()
    fake.mode = "down"
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        failed = await service.approve_request(request.request_id, "Анна")
        assert failed.status == "failed"
        create_attempts = fake.refund_calls

        fake.mode = "ok"
        fake.list_mode = "down"
        retried = await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert retried.status == "failed"
    assert retried.last_error == "сверка возвратов недоступна, исход неизвестен"
    assert fake.refund_calls == create_attempts


async def test_cancel_order_with_executed_extra_payment_is_blocked(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """N-2: отмена заказа с исполненной доплатой закрыта (fail-closed)."""
    _seed_paid_order(conn, carts)
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = _service(conn, catalog, carts, mcp=mcp)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        executed = await service.approve_request(request.request_id, "Анна")
        assert executed.status == "executed"
        with pytest.raises(HitlError, match="доплата"):
            await service.request_order_cancel(SESSION, ORDER_ID, "не нужен")
    finally:
        await mcp.aclose()


# --- депозит и резерв в денежных операциях --------------------------------


def _make_deposit_order(conn: sqlite3.Connection, carts: CartService) -> Order:
    """Оплаченный депозитный заказ: получено 3000 из 12144."""
    order = _seed_paid_order(conn, carts)
    order.paid_rub = 3000.0
    order.remaining_rub = 9144.0
    order.payment_mode = "deposit"
    SqliteOrderAdapter(conn).update_order(order)
    return order


async def test_cancel_refund_capped_by_paid_deposit(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Возврат по депозитному заказу не превышает полученный депозит."""
    _make_deposit_order(conn, carts)
    fake = FakeRest()
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_cancel(SESSION, ORDER_ID, "не нужен")
        assert request.delta_rub == pytest.approx(-12144.0)
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert approved.status == "executed"
    assert fake.bodies[0]["amount"] == {"value": "3000.00", "currency": "RUB"}
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.status == "cancelled"
    assert order.paid_rub == pytest.approx(0.0)
    assert order.remaining_rub == pytest.approx(0.0)
    # Текст клиенту говорит фактическую сумму возврата, а не разницу заявки.
    message = _assistant_messages(conn)[-1]
    assert "3000.00" in message
    assert "12144.00" not in message


async def test_modify_refund_capped_by_paid_deposit(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Частичный возврат по депозиту тоже упирается в оплаченную сумму."""
    _make_deposit_order(conn, carts)
    fake = FakeRest()
    rest = _make_rest(settings, conn, fake)
    service = _service(conn, catalog, carts, rest=rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        assert request.delta_rub == pytest.approx(-7084.0)
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert approved.status == "executed"
    assert fake.bodies[0]["amount"]["value"] == "3000.00"
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.paid_rub == pytest.approx(0.0)
    assert order.remaining_rub == pytest.approx(request.new_total_rub)


def _future_expiry() -> str:
    """Будущий дедлайн резерва: тест не должен протухать по календарю."""
    return (datetime.now(UTC) + timedelta(hours=24)).isoformat()


def _with_reservation(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    rest: YooKassaRestClient,
    pieces: int = 24,
) -> tuple[HitlService, SqliteReservationAdapter]:
    """HITL-сервис с активным резервом эталонного заказа."""
    reservations = SqliteReservationAdapter(conn)
    inventory = SqliteInventoryAdapter(conn)
    reservations.reserve(
        ORDER_ID,
        SESSION,
        [("DECK-45-140", 4000, pieces)],
        _future_expiry(),
        inventory,
    )
    service = HitlService(
        conn, catalog, carts, None, rest, reservations=reservations
    )
    return service, reservations


async def test_cancel_releases_reservation(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Отмена заказа освобождает активный резерв склада."""
    _seed_paid_order(conn, carts)
    rest = _make_rest(settings, conn, FakeRest())
    service, reservations = _with_reservation(conn, catalog, carts, rest)
    try:
        request = await service.request_order_cancel(SESSION, ORDER_ID, "не нужен")
        await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert reservations.active_pieces("DECK-45-140", 4000) == 0


async def test_modify_rebuilds_reservation(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Изменение заказа заменяет резерв новым составом."""
    _seed_paid_order(conn, carts)
    rest = _make_rest(settings, conn, FakeRest())
    service, reservations = _with_reservation(conn, catalog, carts, rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert approved.status == "executed"
    assert reservations.active_pieces("DECK-45-140", 4000) == 10


async def test_extra_payment_updates_paid_amount(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Доплата увеличивает оплаченную сумму и уменьшает остаток."""
    _seed_paid_order(conn, carts)
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = _service(conn, catalog, carts, mcp=mcp)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        await service.approve_request(request.request_id, "Анна")
        service.mark_extra_payment_paid(request.request_id)
    finally:
        await mcp.aclose()

    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.paid_rub == pytest.approx(request.new_total_rub)
    assert order.remaining_rub == pytest.approx(0.0)


# --- чеки 54-ФЗ, фактическая сумма возврата, резерв доплаты ---------------


def test_ensure_tracked_deposit_fallback() -> None:
    """Старый депозитный заказ без paid_rub считается оплаченным на депозит."""
    now = utc_now_iso()
    order = Order(
        order_id="legacy-deposit",
        session_id=SESSION,
        status="paid",
        total_rub=12144.0,
        payment_mode="deposit",
        deposit_rub=3000.0,
        paid_rub=0.0,
        remaining_rub=0.0,
        created_at=now,
        updated_at=now,
    )
    HitlService._ensure_tracked(order)
    assert order.paid_rub == pytest.approx(3000.0)
    assert order.remaining_rub == pytest.approx(9144.0)
    assert HitlService._paid_amount(order) == pytest.approx(3000.0)


def test_ensure_tracked_full_order_legacy() -> None:
    """Полный заказ без paid_rub по-прежнему считается оплаченным полностью."""
    now = utc_now_iso()
    order = Order(
        order_id="legacy-full",
        session_id=SESSION,
        status="paid",
        total_rub=12144.0,
        paid_rub=0.0,
        created_at=now,
        updated_at=now,
    )
    HitlService._ensure_tracked(order)
    assert order.paid_rub == pytest.approx(12144.0)


async def test_deposit_cancel_refund_receipt_matches_refund_amount(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Чек возврата депозита строится от суммы возврата (3000), не от итога.

    Раньше при возврате депозита чек брал зеркальные строки всего заказа
    (12144) и падал в ReceiptValidationError — возврат не проходил вовсе.
    """
    _make_deposit_order(conn, carts)
    SqliteDialogStore(conn).ensure_session(SESSION)
    SqliteDialogStore(conn).set_contact(SESSION, "Иван", "+79001234567")
    fake = FakeRest()
    rest = _make_rest(settings, conn, fake)
    service = HitlService(
        conn,
        catalog,
        carts,
        None,
        rest,
        receipts_enabled=True,
        tax_system_code=2,
    )
    try:
        request = await service.request_order_cancel(SESSION, ORDER_ID, "не нужен")
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert approved.status == "executed"
    receipt = fake.bodies[0]["receipt"]
    assert receipt["tax_system_code"] == 2
    assert receipt["customer"] == {"phone": "79001234567"}
    total = sum(
        Decimal(item["quantity"]) * Decimal(item["amount"]["value"])
        for item in receipt["items"]
    )
    assert total == Decimal("3000.00")
    assert len(receipt["items"]) == 1
    assert receipt["items"][0]["description"] == f"Возврат по заказу {ORDER_ID[:8]}"
    message = _assistant_messages(conn)[-1]
    assert "3000.00" in message
    assert "12144.00" not in message


async def test_extra_payment_reserves_increase_and_syncs(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Апрув увеличения резервирует новый состав заказа сразу при исполнении."""
    _seed_paid_order(conn, carts)
    conn.execute(
        "UPDATE inventory SET stock_qty = 50 "
        "WHERE sku = 'DECK-45-140' AND length_mm = 4000"
    )
    conn.commit()
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        ORDER_ID,
        SESSION,
        [("DECK-45-140", 4000, 24)],
        _future_expiry(),
        SqliteInventoryAdapter(conn),
    )
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = HitlService(
        conn, catalog, carts, mcp, None, reservations=reservations
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    assert approved.status == "executed"
    assert reservations.active_pieces("DECK-45-140", 4000) == 30
    assert fake.create_calls == 1


async def test_extra_payment_reservation_shortfall_blocks_payment(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Нет остатка под увеличение — заявка failed, доплата НЕ создаётся."""
    _seed_paid_order(conn, carts)
    conn.execute(
        "UPDATE inventory SET stock_qty = 50 "
        "WHERE sku = 'DECK-45-140' AND length_mm = 4000"
    )
    conn.commit()
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        ORDER_ID,
        SESSION,
        [("DECK-45-140", 4000, 24)],
        _future_expiry(),
        SqliteInventoryAdapter(conn),
    )
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = HitlService(
        conn, catalog, carts, mcp, None, reservations=reservations
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        # Остаток упал уже после создания заявки: апрув не должен ни
        # зарезервировать, ни создать доплату.
        conn.execute(
            "UPDATE inventory SET stock_qty = 25 "
            "WHERE sku = 'DECK-45-140' AND length_mm = 4000"
        )
        conn.commit()
        failed = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    assert failed.status == "failed"
    assert failed.last_error is not None
    assert "резерв" in failed.last_error
    assert fake.create_calls == 0
    # Прежний резерв восстановлен откатом, новый не выставлен.
    assert reservations.active_pieces("DECK-45-140", 4000) == 24


async def test_extra_payment_shortfall_persists_reserve_expiry(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """C-2: `_mark_failed` при нехватке резерва персистит срок резерва заказа.

    `_future_reserve_expiry` сдвигает срок в памяти, и ветка `_mark_failed`
    обязана записать его в БД вместе со строками резерва: иначе виджет/РОП
    видят протухший/пустой срок при занятом складе. No-op
    `_persist_reserve_expiry` оставил бы `reservation_expires_at` пустым.
    """
    _seed_paid_order(conn, carts)
    conn.execute(
        "UPDATE inventory SET stock_qty = 50 "
        "WHERE sku = 'DECK-45-140' AND length_mm = 4000"
    )
    conn.commit()
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        ORDER_ID,
        SESSION,
        [("DECK-45-140", 4000, 24)],
        _future_expiry(),
        SqliteInventoryAdapter(conn),
    )
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = HitlService(
        conn, catalog, carts, mcp, None, reservations=reservations
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        conn.execute(
            "UPDATE inventory SET stock_qty = 25 "
            "WHERE sku = 'DECK-45-140' AND length_mm = 4000"
        )
        conn.commit()
        failed = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    assert failed.status == "failed"
    active = reservations.active_for_order(ORDER_ID)
    assert active, "прежний резерв восстановлен — срок должен быть записан"
    stored = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert stored is not None
    assert stored.reservation_expires_at is not None
    assert stored.reservation_expires_at == active[0]["expires_at"]


async def test_extra_payment_shortfall_reports_restore_failure(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """C-2: неудачное восстановление прежнего резерва видно в аудите.

    Состав не встаёт и прежний состав тоже (остаток упал) — сообщение
    `_restore_previous_reservation` («НЕ восстановлен») обязано попасть в
    `reservation_shortfall` исполненного аудита, чтобы РОП отличал
    «восстановили» от «склад пуст». Blanking return уронил бы тест.
    """
    _seed_paid_order(conn, carts)
    conn.execute(
        "UPDATE inventory SET stock_qty = 50 "
        "WHERE sku = 'DECK-45-140' AND length_mm = 4000"
    )
    conn.commit()
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        ORDER_ID,
        SESSION,
        [("DECK-45-140", 4000, 24)],
        _future_expiry(),
        SqliteInventoryAdapter(conn),
    )
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = HitlService(
        conn, catalog, carts, mcp, None, reservations=reservations
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 40}], "больше"
        )
        description = (
            f"Доплата к заказу {ORDER_ID[:8]}, заявка {request.request_id[:8]}"
        )
        fake.payments = [
            _payment_payload(
                payment_id="pay-existing", value=f"{request.delta_rub:.2f}"
            )
            | {"description": description}
        ]
        # Остаток упал после создания заявки: ни новый состав (40), ни
        # прежний (24) не встают — восстановление не удаётся.
        conn.execute(
            "UPDATE inventory SET stock_qty = 10 "
            "WHERE sku = 'DECK-45-140' AND length_mm = 4000"
        )
        conn.commit()
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    assert approved.status == "executed"
    row = conn.execute(
        "SELECT details_json FROM hitl_audit_log WHERE action = 'executed'"
    ).fetchone()
    assert row is not None
    details = json.loads(row["details_json"])
    shortfall = details["reservation_shortfall"]
    assert any("НЕ восстановлен" in item for item in shortfall)


# --- раунд 2 ревью: B-2 гонка MS, N-1 резерв повтора, C-3/C-6 тексты/срок --


class _BlockingMsHitl:
    """МойСклад-заглушка HITL: `update_customer_order` висит на событии."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def update_customer_order(self, *args: Any, **kwargs: Any) -> None:
        self.started.set()
        await self.release.wait()

    async def delete_customer_order(self, *args: Any, **kwargs: Any) -> None:
        return None


async def test_ms_sync_after_extra_payment_keeps_paid_rub(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """B-2: синхронизация МС после доплаты не сбрасывает `paid_rub`.

    Пока ждёт `update_customer_order`, воркер подтверждает доплату. Устаревшая
    копия заказа не должна перезаписать оплаченную сумму и статус.
    """
    order = _seed_paid_order(conn, carts)
    order.ms_order_id = "ms-1"
    # ms-колонки пишет только update_ms_fields (update_order их не трогает).
    SqliteOrderAdapter(conn).update_ms_fields(
        ORDER_ID,
        ms_order_id="ms-1",
        ms_order_name=order.ms_order_name,
        ms_sync_status=order.ms_sync_status,
        updated_at=utc_now_iso(),
    )
    ms = _BlockingMsHitl()
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = HitlService(conn, catalog, carts, mcp, None, ms=ms)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        task = asyncio.create_task(
            service.approve_request(request.request_id, "Анна")
        )
        await ms.started.wait()
        # Окно синхронизации: доплата подтверждена воркером.
        assert service.mark_extra_payment_paid(request.request_id) is True
        ms.release.set()
        approved = await task
    finally:
        await mcp.aclose()

    assert approved.status == "executed"
    stored = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert stored is not None
    assert stored.status == "paid"
    assert stored.paid_rub == pytest.approx(request.new_total_rub)
    assert stored.remaining_rub == pytest.approx(0.0)
    # Повторный mark не удваивает сумму, сохранённая сумма не теряется.
    assert service.mark_extra_payment_paid(request.request_id) is False
    again = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert again is not None
    assert again.paid_rub == pytest.approx(request.new_total_rub)


class _BlockingRefundRest:
    """REST-заглушка: `create_refund` висит на событии (окно для проверки)."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def list_refunds(
        self, payment_id: str, *, limit: int = 10
    ) -> dict[str, Any]:
        return {"items": []}

    async def create_refund(
        self,
        payment_id: str,
        amount: str,
        *,
        idempotence_key: str,
        description: str,
        receipt: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.started.set()
        await self.release.wait()
        return _refund_payload(value=amount)


class _CountingMs:
    """МойСклад-заглушка: считает обновления заказа, ничего не делая."""

    def __init__(self) -> None:
        self.updates = 0

    async def update_customer_order(self, *args: Any, **kwargs: Any) -> None:
        self.updates += 1

    async def delete_customer_order(self, *args: Any, **kwargs: Any) -> None:
        return None


class _BlockingMs:
    """МойСклад-заглушка: `create_customer_order` висит на событии."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def create_customer_order(
        self, positions: Any, *, agent_name: str, order_name: str
    ) -> dict[str, Any]:
        self.started.set()
        await self.release.wait()
        return {"id": "ms-1", "name": "DEMO-1"}

    async def update_customer_order(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def delete_customer_order(self, *args: Any, **kwargs: Any) -> None:
        return None


async def test_finish_refund_keeps_ms_fields_and_syncs(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
) -> None:
    """R1: возврат берёт СВЕЖИЕ ms-поля, записанные во время await.

    Копия заказа для апрува загружена до await'ов: пока `create_refund` ждёт
    ответа REST, фоновая `_sync_to_moysklad` успевает записать `ms-1`/`synced`
    в БД. Устаревшая копия видела пустой `ms_order_id` и молча пропускала
    синхронизацию — возврат не доезжал до склада. Фикс перечитывает заказ
    внутри `_sync_ms_after_refund`: МС обновляется по свежему id.
    """
    _seed_paid_order(conn, carts)
    rest = _BlockingRefundRest()
    ms = _CountingMs()
    # Фоновая синхронизация МС на отдельном клиенте: блокируется на событии,
    # чтобы записать ms-поля ровно внутри await возврата.
    blocking_ms = _BlockingMs()
    ms_carts = CartService(conn, catalog, ms=blocking_ms)
    snapshot = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert snapshot is not None
    ms_carts._schedule_ms_sync(snapshot)  # noqa: SLF001 — фоновая задача
    await blocking_ms.started.wait()

    service = HitlService(conn, catalog, carts, None, rest, ms=ms)
    request = await service.request_order_change(
        SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
    )
    task = asyncio.create_task(service.approve_request(request.request_id, "Анна"))
    await rest.started.wait()

    # REST висит: фоновой синхронизации ещё нет — ms-поля пусты.
    before = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert before is not None
    assert before.ms_order_id is None

    # Отпускаем фоновую синхронизацию ВО ВРЕМЯ await возврата.
    blocking_ms.release.set()
    await ms_carts.flush_ms_sync()
    during = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert during is not None
    assert during.ms_order_id == "ms-1"
    assert during.ms_sync_status == "synced"

    rest.release.set()
    approved = await task

    assert approved.status == "executed"
    stored = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert stored is not None
    assert stored.ms_order_id == "ms-1"
    assert stored.ms_sync_status == "synced"
    # МС обновлён по свежему id (на дефектной базе guard умирал на пустом id).
    assert ms.updates == 1


async def test_extra_payment_found_by_lookup_reserves_increase(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """N-1: повтор с найденным сверкой платежом тоже резервирует прирост."""
    _seed_paid_order(conn, carts)
    conn.execute(
        "UPDATE inventory SET stock_qty = 50 "
        "WHERE sku = 'DECK-45-140' AND length_mm = 4000"
    )
    conn.commit()
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        ORDER_ID,
        SESSION,
        [("DECK-45-140", 4000, 24)],
        _future_expiry(),
        SqliteInventoryAdapter(conn),
    )
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = HitlService(
        conn, catalog, carts, mcp, None, reservations=reservations
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 30}], "больше"
        )
        description = (
            f"Доплата к заказу {ORDER_ID[:8]}, заявка {request.request_id[:8]}"
        )
        fake.payments = [
            _payment_payload(
                payment_id="pay-existing", value=f"{request.delta_rub:.2f}"
            )
            | {"description": description}
        ]
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    assert approved.status == "executed"
    assert fake.create_calls == 0
    assert reservations.active_pieces("DECK-45-140", 4000) == 30


async def test_extra_payment_shortfall_restores_previous_reservation(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """N3: нехватка под новый состав восстанавливает прежний резерв заказа.

    40 шт не встают (чужой заказ держит 70 из 100), но прежние 24 шт заказа
    A восстанавливаются — заказ не остаётся совсем без брони. Недостача
    видна в аудите, а найденный сверкой платёж всё равно исполняется.
    """
    _seed_paid_order(conn, carts)
    conn.execute(
        "UPDATE inventory SET stock_qty = 100 "
        "WHERE sku = 'DECK-45-140' AND length_mm = 4000"
    )
    conn.commit()
    reservations = SqliteReservationAdapter(conn)
    inventory = SqliteInventoryAdapter(conn)
    # Чужой заказ держит 70 из 100: на A остаётся 30 шт.
    reservations.reserve(
        "order-other",
        OTHER_SESSION,
        [("DECK-45-140", 4000, 70)],
        _future_expiry(),
        inventory,
    )
    reservations.reserve(
        ORDER_ID,
        SESSION,
        [("DECK-45-140", 4000, 24)],
        _future_expiry(),
        inventory,
    )
    fake = FakeMcp()
    mcp = _make_mcp(settings, conn, fake)
    service = HitlService(
        conn, catalog, carts, mcp, None, reservations=reservations
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 40}], "больше"
        )
        description = (
            f"Доплата к заказу {ORDER_ID[:8]}, заявка {request.request_id[:8]}"
        )
        fake.payments = [
            _payment_payload(
                payment_id="pay-existing", value=f"{request.delta_rub:.2f}"
            )
            | {"description": description}
        ]
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    assert approved.status == "executed"
    # Прежний состав (24 шт) восстановлен, а не пустой резерв.
    active = reservations.active_for_order(ORDER_ID)
    assert sum(row["pieces"] for row in active) == 24
    row = conn.execute(
        "SELECT details_json FROM hitl_audit_log WHERE action = 'executed'"
    ).fetchone()
    assert row is not None
    details = json.loads(row["details_json"])
    assert details["reservation_shortfall"]


def test_cancel_without_payment_notice_has_no_zero_refund() -> None:
    """C-3: нулевой возврат — текст без «Возврат 0.00 руб»."""
    now = utc_now_iso()
    request = ChangeRequest(
        request_id="req-zero",
        order_id="order-hitl-0001",
        session_id=SESSION,
        kind="cancel",
        status="executed",
        resolution_type="no_payment",
        created_at=now,
        updated_at=now,
    )
    message = _client_message(request, None, 0.0)
    assert "Возврат 0.00" not in message
    assert "возврат не требуется" in message


async def test_modify_with_expired_deadline_reserves_future(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """C-6: протухший дедлайн заказа не делает новые резервы «мёртвыми»."""
    order = _seed_paid_order(conn, carts)
    order.reservation_expires_at = "2020-01-01T00:00:00+00:00"
    SqliteOrderAdapter(conn).update_order(order)
    rest = _make_rest(settings, conn, FakeRest())
    service, reservations = _with_reservation(conn, catalog, carts, rest)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await rest.aclose()

    assert approved.status == "executed"
    # Резерв поставлен с будущим сроком, иначе активных штук было бы 0.
    assert reservations.active_pieces("DECK-45-140", 4000) == 10
    # C-c: выбранный fallback-дедлайн записан в заказ, виджет видит живой срок.
    stored = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert stored is not None
    assert stored.reservation_expires_at is not None
    assert stored.reservation_expires_at > utc_now_iso()


# --- возврат через MCP (mcp_refunds_enabled) ------------------------------


def _refund_service(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
    fake_mcp: FakeMcp,
    fake_rest: FakeRest,
) -> tuple[HitlService, YooKassaMcpClient, YooKassaRestClient]:
    mcp = _make_mcp(settings, conn, fake_mcp)
    rest = _make_rest(settings, conn, fake_rest)
    service = HitlService(
        conn, catalog, carts, mcp, rest, mcp_refunds_enabled=True
    )
    return service, mcp, rest


async def test_approve_refund_via_mcp(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """При mcp_refunds_enabled возврат идёт через MCP create_refund, а не REST."""
    _seed_paid_order(conn, carts)
    fake_mcp = FakeMcp()
    fake_rest = FakeRest()
    service, mcp, rest = _refund_service(
        conn, catalog, carts, settings, fake_mcp, fake_rest
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()
        await rest.aclose()

    assert approved.status == "executed"
    assert approved.yookassa_refund_id == "ref-1"
    assert fake_mcp.refund_calls == 1
    assert fake_rest.refund_calls == 0
    assert fake_mcp.refund_arguments[0]["payment_id"] == PAYMENT_ID
    assert fake_mcp.refund_arguments[0]["amount"] == {
        "value": "7084.00",
        "currency": "RUB",
    }


async def test_mcp_refund_forbidden_falls_back_to_rest(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """McpForbiddenError — единственный случай, когда допустим REST-fallback."""
    _seed_paid_order(conn, carts)
    fake_mcp = FakeMcp()
    fake_mcp.refund_mode = "forbidden"
    fake_rest = FakeRest()
    service, mcp, rest = _refund_service(
        conn, catalog, carts, settings, fake_mcp, fake_rest
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()
        await rest.aclose()

    assert approved.status == "executed"
    assert fake_mcp.refund_calls == 1
    assert fake_rest.refund_calls == 1
    assert approved.yookassa_refund_id == "ref-1"


async def test_mcp_refund_unavailable_does_not_fall_back_to_rest(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """McpUnavailableError: без REST-fallback, однако сверка возврата идёт."""
    _seed_paid_order(conn, carts)
    fake_mcp = FakeMcp()
    fake_mcp.refund_mode = "down"
    fake_rest = FakeRest()
    service, mcp, rest = _refund_service(
        conn, catalog, carts, settings, fake_mcp, fake_rest
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()
        await rest.aclose()

    # create_refund отправлен один раз (без повторов), REST POST не вызывался.
    assert fake_mcp.refund_calls == 1
    assert fake_rest.refund_calls == 0
    # Исход неизвестен — заявка остаётся failed, повтор безопасно отвергается.
    assert approved.status == "failed"


# --- MCP-возвраты: сверка, повтор и fallback ------------------------------


def _existing_refund(request_id: str, value: str = "7084.00") -> dict[str, Any]:
    """Возврат этой заявки, якобы созданный прошлым (упавшим) вызовом."""
    return _refund_payload(refund_id="ref-existing", value=value) | {
        "description": (
            f"Возврат по заказу {ORDER_ID[:8]}, заявка {request_id[:8]}"
        )
    }


async def test_retry_failed_mcp_refund_reconciles_without_second_call(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """m3: повтор failed-заявки в MCP-режиме находит возврат сверкой — второго нет."""
    _seed_paid_order(conn, carts)
    fake_mcp = FakeMcp()
    fake_mcp.refund_mode = "down"
    fake_rest = FakeRest()
    mcp = _make_mcp(settings, conn, fake_mcp)
    rest = _make_rest(settings, conn, fake_rest)
    service = _service(
        conn, catalog, carts, mcp=mcp, rest=rest, mcp_refunds_enabled=True
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        failed = await service.approve_request(request.request_id, "Анна")
        assert failed.status == "failed"
        assert fake_mcp.refund_calls == 1

        # На повторе MCP уже «жив», но возврат прошлого раза виден сверкой.
        fake_mcp.refund_mode = "ok"
        fake_rest.refunds = [_existing_refund(request.request_id)]
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()
        await rest.aclose()

    assert approved.status == "executed"
    assert approved.yookassa_refund_id == "ref-existing"
    assert fake_mcp.refund_calls == 1  # второго create_refund нет
    assert fake_rest.refund_calls == 0


async def test_retry_failed_mcp_refund_without_lookup_channel_stays_failed(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """m1: MCP-режим, нет REST-канала сверки — повтор failed остаётся failed."""
    _seed_paid_order(conn, carts)
    fake = FakeMcp()
    fake.refund_mode = "down"
    mcp = _make_mcp(settings, conn, fake)
    service = _service(conn, catalog, carts, mcp=mcp, mcp_refunds_enabled=True)
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        failed = await service.approve_request(request.request_id, "Анна")
        assert failed.status == "failed"

        fake.refund_mode = "ok"
        again = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()

    assert again.status == "failed"
    assert "сверка" in (again.last_error or "")
    assert fake.refund_calls == 1  # слепого повтора нет


async def test_mcp_unavailable_reconciles_existing_without_retry(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """m3: MCP 5xx → сверка находит возврат, повторного create_refund нет."""
    _seed_paid_order(conn, carts)
    fake_mcp = FakeMcp()
    fake_mcp.refund_mode = "down"
    fake_rest = FakeRest()
    mcp = _make_mcp(settings, conn, fake_mcp)
    rest = _make_rest(settings, conn, fake_rest)
    service = _service(
        conn, catalog, carts, mcp=mcp, rest=rest, mcp_refunds_enabled=True
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        # Возврат «создался на транспорте» уже после попытки MCP, но ответ
        # потерян (5xx/таймаут): сверка его находит.
        fake_mcp.on_create = lambda: fake_rest.refunds.append(
            _existing_refund(request.request_id)
        )
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()
        await rest.aclose()

    assert approved.status == "executed"
    assert approved.yookassa_refund_id == "ref-existing"
    assert fake_mcp.refund_calls == 1
    assert fake_rest.refund_calls == 0


async def test_mcp_forbidden_fallback_rechecks_existing_refund(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """m2: перед REST-fallback сверка находит уже созданный возврат — REST не зовём."""
    _seed_paid_order(conn, carts)
    fake_mcp = FakeMcp()
    fake_mcp.refund_mode = "forbidden"
    fake_rest = FakeRest()
    mcp = _make_mcp(settings, conn, fake_mcp)
    rest = _make_rest(settings, conn, fake_rest)
    service = _service(
        conn, catalog, carts, mcp=mcp, rest=rest, mcp_refunds_enabled=True
    )
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        # Возврат появляется «на транспорте» только после попытки MCP:
        # первая сверка его не видит, повторная (перед fallback) — видит.
        fake_mcp.on_create = lambda: fake_rest.refunds.append(
            _existing_refund(request.request_id)
        )
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()
        await rest.aclose()

    assert approved.status == "executed"
    assert approved.yookassa_refund_id == "ref-existing"
    assert fake_mcp.refund_calls == 1
    assert fake_rest.refund_calls == 0


async def test_mcp_forbidden_fallback_is_logged_and_marked(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """m2: фактический fallback логируется и отмечается `fallback_used=True`."""
    _seed_paid_order(conn, carts)
    fake = FakeMcp()
    fake.refund_mode = "forbidden"
    fake_rest = FakeRest()
    mcp = _make_mcp(settings, conn, fake)
    rest = _make_rest(settings, conn, fake_rest)
    service = _service(
        conn, catalog, carts, mcp=mcp, rest=rest, mcp_refunds_enabled=True
    )
    caplog.set_level("WARNING", logger="app.hitl_service")
    try:
        request = await service.request_order_change(
            SESSION, ORDER_ID, [{"sku": "DECK-45-140", "pieces": 10}], "меньше"
        )
        approved = await service.approve_request(request.request_id, "Анна")
    finally:
        await mcp.aclose()
        await rest.aclose()

    assert approved.status == "executed"
    assert fake_rest.refund_calls == 1
    assert "fallback" in caplog.text.lower()
    row = conn.execute(
        "SELECT details_json FROM hitl_audit_log WHERE action = 'executed'"
    ).fetchone()
    details = json.loads(row["details_json"])
    assert details["fallback_used"] is True
