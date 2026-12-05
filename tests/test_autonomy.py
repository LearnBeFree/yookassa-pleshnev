"""Тесты автономности: polling статусов, напоминания и утренняя сводка.

MCP и REST подменяются `httpx.MockTransport` со скриптованными ответами:
проверяется механика тика, fallback на REST, изоляция ошибок одного заказа,
дедупликация напоминаний и сохранение сводки. Успех платежа никогда не
фейкуется — статус берётся только из ответа сервиса.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.autonomy import AutonomyWorker, build_night_seed
from app.cart_service import CartService
from app.catalog import Catalog
from app.config import Settings
from app.db import connect, init_schema, load_kb_articles, reset_and_seed, utc_now_iso
from app.hitl_service import HitlService
from app.mcp_client import YooKassaMcpClient
from app.ports import (
    Order,
    SqliteDialogStore,
    SqliteDigestAdapter,
    SqliteInventoryAdapter,
    SqliteOrderAdapter,
    SqliteReminderAdapter,
    SqliteReservationAdapter,
)
from app.yookassa_rest import YooKassaRestClient

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
SESSION = "s-auto"
ORDER_ID = "order-auto-0001"
PAYMENT_ID = "pay-auto-1"
URL = "https://demo.example/pay/auto"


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


def _payment(
    status: str, payment_id: str = PAYMENT_ID, amount: str = "100.00"
) -> dict[str, Any]:
    return {
        "id": payment_id,
        "status": status,
        "amount": {"value": amount, "currency": "RUB"},
        "confirmation_url": URL,
        "description": "Заказ",
        "created_at": "2026-01-15T10:00:00Z",
    }


class FakeMcp:
    """MCP-сервер: initialize, notifications и get_payment по статусу."""

    def __init__(self, status: str = "succeeded") -> None:
        self.status = status
        self.mode = "ok"
        self.calls = 0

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
                {"content": [{"type": "text", "text": "bad request"}], "isError": True}
            )
        self.calls += 1
        return _tool_ok(_payment(self.status))


class FakeRest:
    """REST API ЮKassa: GET /payments/{id}."""

    def __init__(self, status: str = "succeeded", amount: str = "100.00") -> None:
        self.status = status
        self.amount = amount
        self.calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/payments/" in request.url.path:
            self.calls += 1
            return httpx.Response(200, json=_payment(self.status, amount=self.amount))
        raise AssertionError(f"{request.method} {request.url}")


class _BlockingPollRest:
    """REST-заглушка: `get_payment` висит на событии (окно для проверки)."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def get_payment(self, payment_id: str) -> dict[str, Any]:
        self.started.set()
        await self.release.wait()
        return _payment("succeeded", amount="300.00")


def _make_mcp(
    settings: Settings, conn: sqlite3.Connection, fake: FakeMcp
) -> YooKassaMcpClient:
    return YooKassaMcpClient(settings, conn, transport=httpx.MockTransport(fake.handler))


def _make_rest(
    settings: Settings, conn: sqlite3.Connection, fake: FakeRest
) -> YooKassaRestClient:
    return YooKassaRestClient(settings, conn, transport=httpx.MockTransport(fake.handler))


def _worker(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    mcp: YooKassaMcpClient | None = None,
    rest: YooKassaRestClient | None = None,
    *,
    reminder_after_minutes: float = 30.0,
    reservations: Any = None,
    inventory: Any = None,
) -> AutonomyWorker:
    hitl = HitlService(conn, catalog, carts, mcp, rest)
    # sync_payment идёт через CartService, поэтому MCP нужен и ему.
    carts._mcp = mcp  # noqa: SLF001 — тест подменяет транспорт
    return AutonomyWorker(
        conn,
        carts,
        mcp,
        rest,
        SqliteReminderAdapter(conn),
        SqliteDigestAdapter(conn),
        hitl,
        reminder_after_minutes=reminder_after_minutes,
        poll_interval_s=0.01,
        reservations=reservations,
        inventory=inventory,
    )


def _seed_pending_order(
    conn: sqlite3.Connection,
    carts: CartService,
    *,
    order_id: str = ORDER_ID,
    payment_id: str = PAYMENT_ID,
    url: str | None = URL,
    minutes_ago: float = 0.0,
) -> Order:
    """Заказ в ожидании оплаты с меткой времени в прошлом."""
    carts.update_cart(SESSION, sku="DECK-45-140", pieces=2, length_mm=4000)
    state = carts._orders.get_cart(SESSION)  # noqa: SLF001 — снимок корзины
    assert state is not None
    stamp = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
    order = Order(
        order_id=order_id,
        session_id=SESSION,
        status="pending_payment",
        total_rub=900.0,
        yookassa_payment_id=payment_id,
        confirmation_url=url,
        payment_status="pending",
        items=[item.model_copy(deep=True) for item in state.items],
        created_at=stamp,
        updated_at=stamp,
    )
    SqliteOrderAdapter(conn).create_order(order)
    return order


def _assistant_messages(conn: sqlite3.Connection, session_id: str = SESSION) -> list[str]:
    """Уведомления клиенту: буфер уведомлений (в историю пишет агентный цикл)."""
    return SqliteDialogStore(conn).drain_notifications(session_id)


# --- polling --------------------------------------------------------------


async def test_poll_marks_paid_and_notifies_client(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_pending_order(conn, carts)
    mcp = _make_mcp(settings, conn, FakeMcp("succeeded"))
    worker = _worker(conn, catalog, carts, mcp=mcp)

    report = await worker.run_tick()

    assert report["polled"] == 1
    assert report["paid_now"] == [ORDER_ID]
    assert report["poll_fallback"] is False
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.status == "paid"
    assert order.payment_status == "succeeded"
    messages = _assistant_messages(conn)
    assert any("Оплата получена" in text for text in messages)


async def test_poll_does_not_duplicate_sync_notification(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Уведомление о переходе кладёт `sync_payment`; воркер не дублирует его."""
    _seed_pending_order(conn, carts)
    mcp = _make_mcp(settings, conn, FakeMcp("succeeded"))
    worker = _worker(conn, catalog, carts, mcp=mcp)

    report = await worker.run_tick()

    assert report["paid_now"] == [ORDER_ID]
    messages = _assistant_messages(conn)
    assert len(messages) == 1
    assert "Оплата получена" in messages[0]


async def test_poll_cancelled_notifies_client(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_pending_order(conn, carts)
    mcp = _make_mcp(settings, conn, FakeMcp("canceled"))
    worker = _worker(conn, catalog, carts, mcp=mcp)

    report = await worker.run_tick()

    assert report["cancelled_now"] == [ORDER_ID]
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.status == "cancelled"
    assert any("отменён" in text for text in _assistant_messages(conn))


async def test_poll_falls_back_to_rest(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_pending_order(conn, carts)
    fake_mcp = FakeMcp()
    fake_mcp.mode = "down"
    fake_rest = FakeRest("succeeded")
    worker = _worker(
        conn,
        catalog,
        carts,
        mcp=_make_mcp(settings, conn, fake_mcp),
        rest=_make_rest(settings, conn, fake_rest),
    )

    report = await worker.run_tick()

    assert report["poll_fallback"] is True
    assert report["paid_now"] == [ORDER_ID]
    assert fake_rest.calls == 1
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.status == "paid"
    row = conn.execute(
        "SELECT status, fallback_used FROM external_call_logs "
        "WHERE tool_name = 'get_payment' AND fallback_used = 1"
    ).fetchone()
    assert row is not None
    assert row["status"] == "fallback"


async def test_poll_tool_error_keeps_order(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_pending_order(conn, carts)
    fake_mcp = FakeMcp()
    fake_mcp.mode = "tool_error"
    worker = _worker(conn, catalog, carts, mcp=_make_mcp(settings, conn, fake_mcp))

    report = await worker.run_tick()

    assert report["poll_errors"]
    assert report["poll_errors"][0]["order_id"] == ORDER_ID
    assert report["paid_now"] == []
    order = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert order is not None
    assert order.status == "pending_payment"


async def test_poll_unavailable_without_rest_is_error(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_pending_order(conn, carts)
    fake_mcp = FakeMcp()
    fake_mcp.mode = "down"
    worker = _worker(conn, catalog, carts, mcp=_make_mcp(settings, conn, fake_mcp), rest=None)

    report = await worker.run_tick()

    assert report["poll_errors"]
    assert report["poll_fallback"] is False


# --- напоминания ----------------------------------------------------------


async def test_reminder_by_age(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_pending_order(conn, carts, minutes_ago=60.0)
    worker = _worker(conn, catalog, carts, reminder_after_minutes=30.0)

    report = await worker.run_tick()

    assert report["reminders_sent"] == [ORDER_ID]
    messages = _assistant_messages(conn)
    assert any("Напоминаем" in text and URL in text for text in messages)
    row = conn.execute("SELECT COUNT(*) AS total FROM reminders").fetchone()
    assert int(row["total"]) == 1


async def test_reminder_skips_young_order(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_pending_order(conn, carts, minutes_ago=1.0)
    worker = _worker(conn, catalog, carts, reminder_after_minutes=30.0)

    report = await worker.run_tick()

    assert report["reminders_sent"] == []


async def test_force_reminders_ignores_age(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_pending_order(conn, carts, minutes_ago=1.0)
    worker = _worker(conn, catalog, carts, reminder_after_minutes=30.0)

    report = await worker.run_tick(force_reminders=True)

    assert report["reminders_sent"] == [ORDER_ID]


async def test_reminder_not_duplicated(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_pending_order(conn, carts, minutes_ago=60.0)
    worker = _worker(conn, catalog, carts, reminder_after_minutes=30.0)

    first = await worker.run_tick()
    second = await worker.run_tick(force_reminders=True)

    assert first["reminders_sent"] == [ORDER_ID]
    assert second["reminders_sent"] == []
    row = conn.execute("SELECT COUNT(*) AS total FROM reminders").fetchone()
    assert int(row["total"]) == 1


def test_reminder_unique_constraint(conn: sqlite3.Connection) -> None:
    adapter = SqliteReminderAdapter(conn)
    assert adapter.add("o1", "s1", "текст") is not None
    assert adapter.add("o1", "s1", "другой текст") is None
    assert adapter.was_reminded("o1") is True
    assert len(adapter.list()) == 1


async def test_reminder_without_url_asks_manager(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_pending_order(conn, carts, url=None, minutes_ago=60.0)
    worker = _worker(conn, catalog, carts, reminder_after_minutes=30.0)

    await worker.run_tick()

    messages = _assistant_messages(conn)
    assert any("свяжитесь с менеджером" in text for text in messages)


# --- сводка ---------------------------------------------------------------


async def test_summary_saved_with_key_numbers(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    _seed_pending_order(conn, carts, minutes_ago=60.0)
    worker = _worker(conn, catalog, carts)

    report = await worker.run_tick()

    assert report["digest_id"] is not None
    digest = SqliteDigestAdapter(conn).latest()
    assert digest is not None
    assert "Сводка за последние 24 ч" in digest.summary_text
    assert "Диалогов: 1" in digest.summary_text
    assert "Ждут оплаты: 1" in digest.summary_text
    assert digest.payload["funnel"]["dialogs"] == 1
    assert digest.payload["unpaid"][0]["order_id"] == ORDER_ID


async def test_latest_summary_builds_when_empty(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    worker = _worker(conn, catalog, carts)

    summary = worker.latest_summary()

    assert summary["id"] is not None
    assert "Сводка за последние 24 ч" in summary["summary_text"]
    assert SqliteDigestAdapter(conn).latest() is not None


# --- ночной сид -----------------------------------------------------------


async def test_tick_on_night_seed_does_not_crash(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    kb = load_kb_articles(CONFIG_DIR / "kb.json")
    sessions = build_night_seed(conn, catalog, kb)
    assert len(sessions) == 4
    fake_mcp = FakeMcp()
    worker = _worker(conn, catalog, carts, mcp=_make_mcp(settings, conn, fake_mcp))

    report = await worker.run_tick()

    # Синтетический demo-* платёж не поллится и не даёт ложной ошибки.
    assert report["polled"] == 0
    assert report["poll_errors"] == []
    assert fake_mcp.calls == 0
    assert report["digest_id"] is not None


def test_night_seed_creates_expected_rows(
    conn: sqlite3.Connection, catalog: Catalog
) -> None:
    kb = load_kb_articles(CONFIG_DIR / "kb.json")
    sessions = build_night_seed(conn, catalog, kb, hours_ago=6.0)

    assert len(sessions) == 4
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 4
    paid = conn.execute(
        "SELECT status, yookassa_payment_id FROM orders WHERE order_id = 'demo-order-paid-0001'"
    ).fetchone()
    assert paid is not None
    assert paid["status"] == "paid"
    assert paid["yookassa_payment_id"] == "demo-paid-0001"
    pending = conn.execute(
        "SELECT status, confirmation_url FROM orders WHERE order_id = 'demo-order-pending-0002'"
    ).fetchone()
    assert pending is not None
    assert pending["status"] == "pending_payment"
    assert pending["confirmation_url"] == "https://demo.example/pay/0002"
    request = conn.execute(
        "SELECT kind, status, delta_rub FROM order_change_requests"
    ).fetchone()
    assert request is not None
    assert request["kind"] == "modify"
    assert request["status"] == "pending_approval"
    assert float(request["delta_rub"]) < 0
    # Журнал внешних вызовов сид не трогает.
    assert conn.execute("SELECT COUNT(*) FROM external_call_logs").fetchone()[0] == 0
    # Повторный сид пересоздаёт сессии.
    again = build_night_seed(conn, catalog, kb)
    assert len(again) == 4
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 4


def test_night_seed_timestamps_in_past(conn: sqlite3.Connection, catalog: Catalog) -> None:
    kb = load_kb_articles(CONFIG_DIR / "kb.json")
    build_night_seed(conn, catalog, kb, hours_ago=6.0)
    row = conn.execute("SELECT MIN(created_at) AS ts FROM sessions").fetchone()
    assert row is not None
    created = datetime.fromisoformat(str(row["ts"]))
    assert datetime.now(UTC) - created >= timedelta(hours=5)


def test_utc_now_iso_is_iso() -> None:
    """Метки времени сида и напоминаний — ISO-8601 UTC."""
    assert datetime.fromisoformat(utc_now_iso()).tzinfo is not None

# --- регрессии: сериализация тика, сводка, доплаты, буфер уведомлений -----


async def test_concurrent_ticks_are_serialized(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """N5: параллельные тики не поллят один заказ дважды и не шлют дубль.

    Без лока два тика одновременно видели заказ `pending_payment` и оба
    уведомляли клиента об оплате.
    """
    _seed_pending_order(conn, carts)
    fake = FakeMcp(status="succeeded")
    mcp = _make_mcp(settings, conn, fake)
    worker = _worker(conn, catalog, carts, mcp=mcp)
    try:
        reports = await asyncio.gather(worker.run_tick(), worker.run_tick())
    finally:
        await mcp.aclose()

    paid = [order_id for report in reports for order_id in report["paid_now"]]
    assert paid == [ORDER_ID]
    messages = _assistant_messages(conn)
    assert sum("Оплата получена" in text for text in messages) == 1


async def test_digest_not_duplicated_within_interval(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """N8: тик каждые 30 с не плодит дубли сводок (интервал 10 минут)."""
    worker = _worker(conn, catalog, carts)

    first = await worker.run_tick()
    second = await worker.run_tick()

    assert first["digest_id"] == second["digest_id"]
    assert len(SqliteDigestAdapter(conn).list(10)) == 1


async def test_extra_payment_poll_notifies_once(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Доплата: `succeeded` в MCP → одно уведомление «Доплата получена»."""
    carts.update_cart(SESSION, sku="DECK-45-140", pieces=2, length_mm=4000)
    state = carts._orders.get_cart(SESSION)  # noqa: SLF001 — снимок корзины
    assert state is not None
    stamp = utc_now_iso()
    order = Order(
        order_id=ORDER_ID,
        session_id=SESSION,
        status="paid",
        total_rub=900.0,
        yookassa_payment_id=PAYMENT_ID,
        payment_status="succeeded",
        items=[item.model_copy(deep=True) for item in state.items],
        created_at=stamp,
        updated_at=stamp,
    )
    SqliteOrderAdapter(conn).create_order(order)
    conn.execute(
        "INSERT INTO order_change_requests (request_id, order_id, session_id, kind, "
        "status, reason, old_items_json, proposed_items_json, old_total_rub, "
        "new_total_rub, delta_rub, resolution_type, extra_payment_id, "
        "extra_payment_status, created_at, updated_at) "
        "VALUES ('req-extra-1', ?, ?, 'modify', 'executed', 'больше', '[]', '[]', "
        "900.0, 1000.0, 100.0, 'extra_payment', 'pay-extra-1', 'pending', ?, ?)",
        (ORDER_ID, SESSION, stamp, stamp),
    )
    conn.commit()
    fake = FakeMcp(status="succeeded")
    mcp = _make_mcp(settings, conn, fake)
    worker = _worker(conn, catalog, carts, mcp=mcp)
    try:
        first = await worker.run_tick()
        second = await worker.run_tick()
    finally:
        await mcp.aclose()

    assert first["extra_payments_paid"] == ["req-extra-1"]
    assert second["extra_payments_paid"] == []
    messages = _assistant_messages(conn)
    assert sum("Доплата получена" in text for text in messages) == 1


async def test_notifications_go_to_buffer_not_history(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Уведомление воркера не пишется в историю напрямую (порядок tool_calls).

    В историю его добавляет агентный цикл в начале шага; воркер только
    кладёт текст в буфер.
    """
    _seed_pending_order(conn, carts)
    fake = FakeMcp(status="succeeded")
    mcp = _make_mcp(settings, conn, fake)
    worker = _worker(conn, catalog, carts, mcp=mcp)
    try:
        await worker.run_tick()
    finally:
        await mcp.aclose()

    history = SqliteDialogStore(conn).history(SESSION)
    assert not any("Оплата получена" in message.content for message in history)
    assert any("Оплата получена" in text for text in _assistant_messages(conn))


def test_night_seed_amounts_and_deposit_consistency(
    conn: sqlite3.Connection, catalog: Catalog
) -> None:
    kb = load_kb_articles(CONFIG_DIR / "kb.json")
    sessions = build_night_seed(conn, catalog, kb)
    session_c = sessions[2]

    paid = conn.execute(
        "SELECT total_rub, payment_mode, deposit_rub, paid_rub, remaining_rub, "
        "reservation_expires_at, ms_sync_status FROM orders "
        "WHERE order_id = 'demo-order-paid-0001'"
    ).fetchone()
    assert paid is not None
    total = float(paid["total_rub"])
    assert 45000.0 <= total <= 85000.0
    assert paid["payment_mode"] == "deposit"
    assert float(paid["paid_rub"]) == pytest.approx(float(paid["deposit_rub"]))
    assert float(paid["paid_rub"]) + float(paid["remaining_rub"]) == pytest.approx(total)
    assert float(paid["deposit_rub"]) == pytest.approx(round(total * 0.20, 2))
    assert paid["reservation_expires_at"]
    assert paid["ms_sync_status"] == "not_configured"

    active = conn.execute(
        "SELECT COUNT(*) AS total FROM stock_reservations "
        "WHERE order_id = 'demo-order-paid-0001' AND status = 'active'"
    ).fetchone()
    assert active is not None
    assert int(active["total"]) >= 1

    pending = conn.execute(
        "SELECT total_rub FROM orders WHERE order_id = 'demo-order-pending-0002'"
    ).fetchone()
    assert pending is not None
    assert 45000.0 <= float(pending["total_rub"]) <= 85000.0

    cart_total = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS total FROM cart_items WHERE session_id = ?",
        (session_c,),
    ).fetchone()
    assert cart_total is not None
    assert 45000.0 <= float(cart_total["total"]) <= 85000.0


async def test_demo_payments_are_not_polled(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    kb = load_kb_articles(CONFIG_DIR / "kb.json")
    build_night_seed(conn, catalog, kb)
    fake = FakeMcp(status="succeeded")
    mcp = _make_mcp(settings, conn, fake)
    worker = _worker(conn, catalog, carts, mcp=mcp)
    try:
        report = await worker.run_tick()
    finally:
        await mcp.aclose()

    assert fake.calls == 0
    assert report["polled"] == 0
    assert report["paid_now"] == []
    assert report["poll_errors"] == []
    assert report["digest_id"] is not None


def test_night_seed_profiles_preserve_other_tenants(
    conn: sqlite3.Connection, catalog: Catalog
) -> None:
    """Мультитенантный ночной сид не стирает остатки и БЗ второго домена."""
    tiles_catalog = Catalog.load(CONFIG_DIR / "tenants" / "tiles" / "catalog.json")
    lumber_kb = load_kb_articles(CONFIG_DIR / "kb.json")
    tiles_kb = [
        {**article, "doc_id": f"tiles:{article['doc_id']}"}
        for article in load_kb_articles(CONFIG_DIR / "tenants" / "tiles" / "kb.json")
    ]
    profiles = [(catalog, lumber_kb, "lumber"), (tiles_catalog, tiles_kb, "tiles")]
    build_night_seed(conn, catalog, lumber_kb, profiles=profiles)
    assert (
        conn.execute(
            "SELECT stock_qty FROM inventory "
            "WHERE sku = 'TILE-600-600' AND length_mm = 600"
        ).fetchone()[0]
        == 30
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM kb_docs WHERE tenant_id = 'tiles'"
        ).fetchone()[0]
        == len(tiles_kb)
    )


def test_night_seed_profiles_seeds_second_tenant(
    conn: sqlite3.Connection, catalog: Catalog
) -> None:
    """С профилем второго магазина ночной сид наполняет оба тенанта."""
    tiles_catalog = Catalog.load(CONFIG_DIR / "tenants" / "tiles" / "catalog.json")
    lumber_kb = load_kb_articles(CONFIG_DIR / "kb.json")
    tiles_kb = load_kb_articles(CONFIG_DIR / "tenants" / "tiles" / "kb.json")
    profiles = [(catalog, lumber_kb, "lumber"), (tiles_catalog, tiles_kb, "tiles")]

    legacy = build_night_seed(conn, catalog, lumber_kb)
    assert len(legacy) == 4
    # Legacy-вызов без профиля сидит только lumber.
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE tenant_id = 'tiles'"
        ).fetchone()[0]
        == 0
    )

    sessions = build_night_seed(conn, catalog, lumber_kb, profiles=profiles)
    assert len(sessions) == 4
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE tenant_id = 'tiles'"
        ).fetchone()[0]
        == 2
    )
    # У обоих магазинов есть заказы; все синтетические платежи — с `demo-`.
    for tenant_id in ("lumber", "tiles"):
        orders = conn.execute(
            "SELECT yookassa_payment_id FROM orders WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        assert orders
        for row in orders:
            assert str(row[0]).startswith("demo-")
    tiles_paid = conn.execute(
        "SELECT status, payment_mode, total_rub FROM orders "
        "WHERE order_id = 'demo-tiles-paid-0001' AND tenant_id = 'tiles'"
    ).fetchone()
    assert tiles_paid is not None
    assert tiles_paid["status"] == "paid"
    assert tiles_paid["payment_mode"] == "deposit"
    tiles_pending = conn.execute(
        "SELECT status FROM orders WHERE order_id = 'demo-tiles-pending-0002' "
        "AND tenant_id = 'tiles'"
    ).fetchone()
    assert tiles_pending is not None
    assert tiles_pending["status"] == "pending_payment"
    # Открытая заявка и эскалация второго магазина видны панели.
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM order_change_requests r JOIN orders o "
            "ON o.order_id = r.order_id WHERE o.tenant_id = 'tiles' "
            "AND r.status = 'pending_approval'"
        ).fetchone()[0]
        == 1
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM escalations WHERE tenant_id = 'tiles' "
            "AND status = 'open'"
        ).fetchone()[0]
        == 1
    )


# --- резервы: уборка, освобождение и деньги из REST ------------------------

FAR_FUTURE = "2999-01-01T00:00:00+00:00"
PAST = "2000-01-01T00:00:00+00:00"


class _SlowInventory:
    """Склад-заглушка: `refresh` занимает `delay` и отмечает факт вызова."""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.refreshed = False

    async def refresh(self) -> None:
        self.refreshed = True
        await asyncio.sleep(self.delay)


def test_worker_defaults_to_no_reservations(conn: sqlite3.Connection) -> None:
    """Без адаптера резервов воркер работает как раньше (guard на None)."""
    worker = AutonomyWorker(
        conn,
        None,  # type: ignore[arg-type] — cart не нужен для проверки конструктора
        None,
        None,
        SqliteReminderAdapter(conn),
        SqliteDigestAdapter(conn),
        HitlService(conn, None, None, None, None),  # type: ignore[arg-type]
    )
    assert worker._reservations is None  # noqa: SLF001 — проверяем дефолт


@pytest.mark.asyncio
async def test_tick_expires_stale_reservations(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Тик в начале вызывает expire_stale: просроченный резерв становится expired."""
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        "o-old", "s1", [("DECK-45-140", 4000, 2)], PAST, SqliteInventoryAdapter(conn)
    )
    mcp = _make_mcp(settings, conn, FakeMcp("succeeded"))
    worker = _worker(conn, catalog, carts, mcp=mcp, reservations=reservations)

    await worker.run_tick()

    status = conn.execute(
        "SELECT status FROM stock_reservations WHERE order_id = 'o-old'"
    ).fetchone()[0]
    assert status == "expired"


@pytest.mark.asyncio
async def test_rest_cancelled_releases_reservation(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Отмена через REST освобождает резерв и снимает дедлайн резерва."""
    order = _seed_pending_order(conn, carts)
    order.reservation_expires_at = FAR_FUTURE
    SqliteOrderAdapter(conn).update_order(order)
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        ORDER_ID, SESSION, [("DECK-45-140", 4000, 2)], FAR_FUTURE,
        SqliteInventoryAdapter(conn),
    )
    fake_mcp = FakeMcp()
    fake_mcp.mode = "down"
    worker = _worker(
        conn,
        catalog,
        carts,
        mcp=_make_mcp(settings, conn, fake_mcp),
        rest=_make_rest(settings, conn, FakeRest("canceled")),
        reservations=reservations,
    )

    report = await worker.run_tick()

    assert report["cancelled_now"] == [ORDER_ID]
    updated = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert updated is not None
    assert updated.status == "cancelled"
    assert updated.reservation_expires_at is None
    assert reservations.active_for_order(ORDER_ID) == []


@pytest.mark.asyncio
async def test_rest_succeeded_sets_paid_from_payload(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """REST succeeded фиксирует оплату по фактической сумме платежа, не ноль."""
    order = _seed_pending_order(conn, carts)  # total_rub == 900.0
    assert order.total_rub == pytest.approx(900.0)
    fake_mcp = FakeMcp()
    fake_mcp.mode = "down"
    worker = _worker(
        conn,
        catalog,
        carts,
        mcp=_make_mcp(settings, conn, fake_mcp),
        rest=_make_rest(settings, conn, FakeRest("succeeded", amount="300.00")),
    )

    report = await worker.run_tick()

    assert report["paid_now"] == [ORDER_ID]
    updated = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert updated is not None
    assert updated.status == "paid"
    assert updated.paid_rub == pytest.approx(300.0)
    assert updated.remaining_rub == pytest.approx(600.0)


@pytest.mark.asyncio
async def test_rest_poll_keeps_ms_fields(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """R2: REST-fallback оплаты не затирает ms-поля заказа.

    `_poll_via_rest` пишет денежный срез через `update_order`, который
    ms-колонок не касается. Пока `get_payment` ждёт ответа REST, фоновая
    синхронизация МС записывает `ms-1`/`synced` — после poll они остаются,
    а деньги берутся из payload.
    """
    _seed_pending_order(conn, carts)
    fake_mcp = FakeMcp()
    fake_mcp.mode = "down"
    rest = _BlockingPollRest()
    worker = _worker(
        conn,
        catalog,
        carts,
        mcp=_make_mcp(settings, conn, fake_mcp),
        rest=rest,
    )

    task = asyncio.create_task(worker.run_tick())
    await rest.started.wait()
    # ВО ВРЕМЯ await REST фоновая синхронизация пишет ms-поля.
    SqliteOrderAdapter(conn).update_ms_fields(
        ORDER_ID,
        ms_order_id="ms-1",
        ms_order_name="DEMO-1",
        ms_sync_status="synced",
        updated_at=utc_now_iso(),
    )
    rest.release.set()
    report = await task

    assert report["paid_now"] == [ORDER_ID]
    updated = SqliteOrderAdapter(conn).get_order(ORDER_ID)
    assert updated is not None
    assert updated.status == "paid"
    assert updated.paid_rub == pytest.approx(300.0)
    assert updated.ms_order_id == "ms-1"
    assert updated.ms_order_name == "DEMO-1"
    assert updated.ms_sync_status == "synced"


@pytest.mark.asyncio
async def test_tick_refreshes_inventory_after_polling(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    settings: Settings,
) -> None:
    """Остатки обновляются после polling (не раньше) и без ошибки."""
    _seed_pending_order(conn, carts)
    inventory = _SlowInventory(delay=0.0)
    worker = _worker(
        conn,
        catalog,
        carts,
        mcp=_make_mcp(settings, conn, FakeMcp("succeeded")),
        inventory=inventory,
    )

    report = await worker.run_tick()

    assert inventory.refreshed is True
    assert report["paid_now"] == [ORDER_ID]
    assert report["inventory_refresh_error"] is None


@pytest.mark.asyncio
async def test_inventory_refresh_timeout_does_not_crash_tick(
    conn: sqlite3.Connection,
    catalog: Catalog,
    carts: CartService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Таймаут обновления остатков пишется в отдельное поле и не роняет тик."""
    monkeypatch.setattr("app.autonomy.INVENTORY_REFRESH_TIMEOUT_S", 0.01)
    inventory = _SlowInventory(delay=0.5)
    worker = _worker(conn, catalog, carts, inventory=inventory)

    report = await worker.run_tick()

    assert report["inventory_refresh_error"]
    assert report["poll_errors"] == []
    assert report["digest_id"] is not None
