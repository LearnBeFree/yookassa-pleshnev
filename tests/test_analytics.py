"""Тесты read-only аналитики: воронка, статистика вызовов, неоплаченные заказы.

Данные кладутся напрямую в SQLite с известными метками времени, поэтому
числа воронки и конверсий проверяются точно, без внешних сервисов.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import analytics
from app.catalog import Catalog
from app.db import connect, init_schema, load_kb_articles, reset_and_seed, utc_now_iso

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


@pytest.fixture()
def conn(tmp_path: Path, catalog: Catalog) -> sqlite3.Connection:
    connection = connect(tmp_path / "data" / "app.db")
    init_schema(connection)
    reset_and_seed(connection, catalog, load_kb_articles(CONFIG_DIR / "kb.json"))
    yield connection
    connection.close()


def _iso(hours_ago: float) -> str:
    """ISO-метка времени в прошлом."""
    return (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()


def _session(conn: sqlite3.Connection, session_id: str, hours_ago: float, channel: str) -> None:
    conn.execute(
        "INSERT INTO sessions (session_id, role, channel, created_at) VALUES (?, 'client', ?, ?)",
        (session_id, channel, _iso(hours_ago)),
    )


def _order(
    conn: sqlite3.Connection,
    order_id: str,
    session_id: str,
    status: str,
    total: float,
    hours_ago: float,
    payment_id: str | None = None,
    url: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO orders (order_id, session_id, status, total_rub, yookassa_payment_id, "
        "confirmation_url, payment_status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            order_id,
            session_id,
            status,
            total,
            payment_id,
            url,
            "succeeded" if status == "paid" else "pending",
            _iso(hours_ago),
            _iso(hours_ago),
        ),
    )


def _cart_item(conn: sqlite3.Connection, session_id: str) -> None:
    conn.execute(
        "INSERT INTO carts (session_id, updated_at) VALUES (?, ?)",
        (session_id, utc_now_iso()),
    )
    conn.execute(
        "INSERT INTO cart_items (session_id, kind, sku, quantity, unit, unit_price, "
        "amount, canonical_amount, description) "
        "VALUES (?, 'lumber', 'DECK-45-140', 2, 'pi', 450, 900, 900, 'доска')",
        (session_id,),
    )


def _seed_funnel(conn: sqlite3.Connection) -> None:
    """Известная воронка: 4 диалога, 3 с корзиной, 2 заказа, 1 оплачен."""
    _session(conn, "s1", 1, "widget")
    _session(conn, "s2", 2, "widget")
    _session(conn, "s3", 3, "rop")
    _session(conn, "s4", 4, "widget")
    # Старая сессия вне периода — не считается.
    _session(conn, "old", 48, "widget")
    _cart_item(conn, "s1")
    _cart_item(conn, "s2")
    _order(conn, "o1", "s1", "paid", 1000.0, 1, payment_id="pay-1")
    _order(conn, "o2", "s2", "pending_payment", 500.0, 2, payment_id="pay-2")
    # s3 — только заказ без корзины (тоже «с корзиной»).
    _order(conn, "o3", "s3", "pending_payment", 300.0, 3)
    conn.commit()


def test_funnel_metrics_counts_and_conversions(conn: sqlite3.Connection) -> None:
    _seed_funnel(conn)

    metrics = analytics.funnel_metrics(conn, since_hours=24)

    assert metrics["period_hours"] == 24
    assert metrics["dialogs"] == 4
    assert metrics["by_channel"] == {"rop": 1, "widget": 3}
    assert metrics["with_cart"] == 3
    assert metrics["orders"] == 3
    assert metrics["paid_orders"] == 1
    assert metrics["paid_total_rub"] == pytest.approx(1000.0)
    assert metrics["pending_orders"] == 2
    assert metrics["conversion"] == {
        "dialog_to_cart": 0.75,
        "dialog_to_order": 0.75,
        "order_to_paid": 0.333,
    }


def test_funnel_metrics_empty_db(conn: sqlite3.Connection) -> None:
    metrics = analytics.funnel_metrics(conn)
    assert metrics["dialogs"] == 0
    assert metrics["orders"] == 0
    assert metrics["conversion"] == {
        "dialog_to_cart": 0.0,
        "dialog_to_order": 0.0,
        "order_to_paid": 0.0,
    }


def test_external_call_stats(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO external_call_logs (ts, service, tool_name, params_json, latency_ms, "
        "status, fallback_used, error_text) VALUES (?, 'mcp', 'get_payment', '{}', 100, "
        "'ok', 0, NULL)",
        (_iso(1),),
    )
    conn.execute(
        "INSERT INTO external_call_logs (ts, service, tool_name, params_json, latency_ms, "
        "status, fallback_used, error_text) VALUES (?, 'mcp', 'get_payment', '{}', 300, "
        "'fallback', 1, 'сеть')",
        (_iso(2),),
    )
    conn.execute(
        "INSERT INTO external_call_logs (ts, service, tool_name, params_json, latency_ms, "
        "status, fallback_used, error_text) VALUES (?, 'llm', 'chat', '{}', 50, "
        "'error', 0, 'boom')",
        (_iso(3),),
    )
    conn.commit()

    stats = analytics.external_call_stats(conn, since_hours=24)

    assert stats["by_service"]["mcp"] == {
        "calls": 2,
        "avg_latency_ms": 200.0,
        "fallback_used": 1,
    }
    assert stats["by_service"]["llm"]["calls"] == 1
    assert stats["by_status"] == {"error": 1, "fallback": 1, "ok": 1}
    assert stats["fallback_used"] == 1
    assert len(stats["recent_errors"]) == 2
    assert stats["recent_errors"][0]["service"] == "llm"
    assert stats["recent_errors"][0]["error_text"] == "boom"


def test_unpaid_orders_with_reminded_flag(conn: sqlite3.Connection) -> None:
    _session(conn, "s1", 1, "widget")
    _order(conn, "o1", "s1", "pending_payment", 500.0, 2, payment_id="pay-1", url="https://x/1")
    _order(conn, "o2", "s1", "pending_payment", 700.0, 3, payment_id="pay-2")
    # Без платежа — не попадает в список.
    _order(conn, "o3", "s1", "pending_payment", 100.0, 4)
    conn.execute(
        "INSERT INTO reminders (order_id, session_id, sent_at, message) VALUES (?, ?, ?, ?)",
        ("o1", "s1", utc_now_iso(), "напоминание"),
    )
    conn.commit()

    rows = analytics.unpaid_orders(conn)

    # Старые заказы первыми: o2 создан раньше o1.
    assert [row["order_id"] for row in rows] == ["o2", "o1"]
    reminded = rows[1]
    assert reminded["reminded"] is True
    assert reminded["last_reminder_at"] is not None
    assert reminded["confirmation_url"] == "https://x/1"
    assert reminded["total_rub"] == pytest.approx(500.0)
    assert rows[0]["reminded"] is False
    assert rows[0]["last_reminder_at"] is None


def test_queue_rows_only_queued(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO pending_payment_queue (session_id, order_id, amount_rub, description, "
        "created_at, status) VALUES ('s1', 'o1', 100, 'd', ?, 'queued')",
        (utc_now_iso(),),
    )
    conn.execute(
        "INSERT INTO pending_payment_queue (session_id, order_id, amount_rub, description, "
        "created_at, status) VALUES ('s1', 'o2', 200, 'd', ?, 'failed')",
        (utc_now_iso(),),
    )
    conn.commit()

    rows = analytics.queue_rows(conn)

    assert [row["order_id"] for row in rows] == ["o1"]
    assert rows[0]["amount_rub"] == pytest.approx(100.0)

# --- депозиты и сверка с ЮKassa -------------------------------------------


def test_funnel_reports_deposits_and_remaining(conn: sqlite3.Connection) -> None:
    """Воронка отдельно показывает полученные депозиты и остатки к доплате."""
    _session(conn, "s1", 1, "widget")
    conn.execute(
        "INSERT INTO orders (order_id, session_id, status, total_rub, payment_mode, "
        "paid_rub, remaining_rub, created_at, updated_at) "
        "VALUES ('o1', 's1', 'paid', 10800, 'deposit', 3000, 7800, ?, ?)",
        (_iso(1), _iso(1)),
    )
    conn.commit()

    metrics = analytics.funnel_metrics(conn, since_hours=24)
    assert metrics["deposits_received_rub"] == pytest.approx(3000.0)
    assert metrics["remaining_due_rub"] == pytest.approx(7800.0)


def test_funnel_empty_has_zero_deposits(conn: sqlite3.Connection) -> None:
    metrics = analytics.funnel_metrics(conn)
    assert metrics["deposits_received_rub"] == pytest.approx(0.0)
    assert metrics["remaining_due_rub"] == pytest.approx(0.0)


def test_reconcile_matches_and_reports(conn: sqlite3.Connection) -> None:
    """Сверка: локальный платёж найден, лишний платёж помечен, суммы сходятся."""
    _session(conn, "s1", 1, "widget")
    conn.execute(
        "INSERT INTO orders (order_id, session_id, status, total_rub, "
        "yookassa_payment_id, payment_mode, paid_rub, remaining_rub, "
        "ms_sync_status, created_at, updated_at) "
        "VALUES ('o1', 's1', 'paid', 10800, 'pay-1', 'deposit', 3000, 7800, "
        "'synced', ?, ?)",
        (_iso(1), _iso(1)),
    )
    conn.execute(
        "INSERT INTO orders (order_id, session_id, status, total_rub, created_at, updated_at) "
        "VALUES ('o2', 's1', 'pending_payment', 500, ?, ?)",
        (_iso(1), _iso(1)),
    )
    conn.commit()

    result = analytics.reconcile_orders_with_yookassa(
        conn, [{"id": "pay-1"}, {"id": "pay-stranger"}], since_hours=24
    )

    assert result["payments_available"] is True
    assert result["matched"] == ["pay-1"]
    assert result["local_without_payment"] == ["o2"]
    assert result["payment_missing_in_list"] == []
    assert [item["id"] for item in result["unlinked_payments"]] == ["pay-stranger"]
    assert result["totals"]["deposits_received_rub"] == pytest.approx(3000.0)
    assert result["totals"]["remaining_due_rub"] == pytest.approx(7800.0)
    assert result["ms_sync"]["synced"] == 1


def test_reconcile_unavailable_list_is_honest(conn: sqlite3.Connection) -> None:
    """MCP не отдал список — не считаем платежи потерянными."""
    _session(conn, "s1", 1, "widget")
    conn.execute(
        "INSERT INTO orders (order_id, session_id, status, total_rub, "
        "yookassa_payment_id, created_at, updated_at) "
        "VALUES ('o1', 's1', 'paid', 100, 'pay-1', ?, ?)",
        (_iso(1), _iso(1)),
    )
    conn.commit()

    result = analytics.reconcile_orders_with_yookassa(conn, None, since_hours=24)
    assert result["payments_available"] is False
    assert result["matched"] == []
    assert result["payment_missing_in_list"] == []
    assert result["unlinked_payments"] == []


def test_reconcile_flags_missing_local_payment(conn: sqlite3.Connection) -> None:
    """Локальный платёж, которого нет в выборке, помечен как не найденный."""
    _session(conn, "s1", 1, "widget")
    conn.execute(
        "INSERT INTO orders (order_id, session_id, status, total_rub, "
        "yookassa_payment_id, created_at, updated_at) "
        "VALUES ('o1', 's1', 'paid', 100, 'pay-1', ?, ?)",
        (_iso(1), _iso(1)),
    )
    conn.commit()

    result = analytics.reconcile_orders_with_yookassa(conn, [], since_hours=24)
    assert result["payment_missing_in_list"] == ["pay-1"]


# --- раунд 2 ревью: C-4 сверка знает pending, активные резервы по TTL ------


def test_reconcile_counts_pending_ms_sync(conn: sqlite3.Connection) -> None:
    """C-4: заказ в `pending` МС-синхронизации не выпадает из сверки."""
    _session(conn, "s1", 1, "widget")
    conn.execute(
        "INSERT INTO orders (order_id, session_id, status, total_rub, "
        "yookassa_payment_id, ms_sync_status, created_at, updated_at) "
        "VALUES ('o1', 's1', 'pending_payment', 500, 'pay-1', 'pending', ?, ?)",
        (_iso(1), _iso(1)),
    )
    conn.commit()

    result = analytics.reconcile_orders_with_yookassa(
        conn, [{"id": "pay-1"}], since_hours=24
    )

    assert result["ms_sync"]["pending"] == 1
    assert result["ms_sync"]["synced"] == 0


def test_reconcile_active_reservations_exclude_expired(
    conn: sqlite3.Connection,
) -> None:
    """C-4: сверка считает активные резервы только со свежим `expires_at`."""
    now = utc_now_iso()
    conn.execute(
        "INSERT INTO stock_reservations (order_id, session_id, sku, length_mm, "
        "pieces, status, created_at, expires_at) "
        "VALUES ('o1', 's1', 'DECK-45-140', 4000, 5, 'active', ?, "
        "'2099-01-01T00:00:00+00:00')",
        (now,),
    )
    conn.execute(
        "INSERT INTO stock_reservations (order_id, session_id, sku, length_mm, "
        "pieces, status, created_at, expires_at) "
        "VALUES ('o2', 's1', 'DECK-45-140', 4000, 7, 'active', ?, "
        "'2020-01-01T00:00:00+00:00')",
        (now,),
    )
    conn.commit()

    result = analytics.reconcile_orders_with_yookassa(conn, [], since_hours=24)

    active = result["totals"]["active_reservations"]
    assert active["count"] == 1
    assert active["pieces"] == 5

# --- фильтрация по tenant_id ----------------------------------------------


def _session_tenant(
    conn: sqlite3.Connection,
    session_id: str,
    tenant_id: str,
    hours_ago: float = 1,
) -> None:
    """Клиентская сессия конкретного магазина."""
    conn.execute(
        "INSERT INTO sessions (session_id, role, channel, tenant_id, created_at) "
        "VALUES (?, 'client', 'widget', ?, ?)",
        (session_id, tenant_id, _iso(hours_ago)),
    )


def _order_tenant(
    conn: sqlite3.Connection,
    order_id: str,
    session_id: str,
    tenant_id: str,
    status: str = "pending_payment",
    total: float = 100.0,
    payment_id: str | None = "pay-x",
    hours_ago: float = 1,
) -> None:
    """Заказ конкретного магазина."""
    conn.execute(
        "INSERT INTO orders (order_id, session_id, status, total_rub, tenant_id, "
        "yookassa_payment_id, payment_status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (
            order_id,
            session_id,
            status,
            total,
            tenant_id,
            payment_id,
            _iso(hours_ago),
            _iso(hours_ago),
        ),
    )


def test_funnel_metrics_filters_by_tenant(conn: sqlite3.Connection) -> None:
    """Воронка магазина не смешивает сессии и заказы соседнего домена."""
    _session_tenant(conn, "l1", "lumber")
    _session_tenant(conn, "t1", "tiles")
    _order_tenant(conn, "lo1", "l1", "lumber", status="paid", total=1000.0)
    _order_tenant(conn, "to1", "t1", "tiles", status="paid", total=2000.0)
    conn.commit()

    lumber = analytics.funnel_metrics(conn, since_hours=24, tenant_id="lumber")
    tiles = analytics.funnel_metrics(conn, since_hours=24, tenant_id="tiles")
    both = analytics.funnel_metrics(conn, since_hours=24)

    assert lumber["dialogs"] == 1
    assert lumber["orders"] == 1
    assert lumber["paid_total_rub"] == pytest.approx(1000.0)
    assert tiles["dialogs"] == 1
    assert tiles["paid_total_rub"] == pytest.approx(2000.0)
    assert both["dialogs"] == 2
    assert both["paid_total_rub"] == pytest.approx(3000.0)


def test_unpaid_orders_filter_by_tenant(conn: sqlite3.Connection) -> None:
    _session_tenant(conn, "l1", "lumber")
    _session_tenant(conn, "t1", "tiles")
    _order_tenant(conn, "lo1", "l1", "lumber", payment_id="pay-l")
    _order_tenant(conn, "to1", "t1", "tiles", payment_id="pay-t")
    conn.commit()

    assert [row["order_id"] for row in analytics.unpaid_orders(conn)] == ["lo1", "to1"]
    lumber = analytics.unpaid_orders(conn, tenant_id="lumber")
    assert [row["order_id"] for row in lumber] == ["lo1"]
    tiles = analytics.unpaid_orders(conn, tenant_id="tiles")
    assert [row["order_id"] for row in tiles] == ["to1"]


def test_queue_rows_filter_by_tenant(conn: sqlite3.Connection) -> None:
    _session_tenant(conn, "l1", "lumber")
    _session_tenant(conn, "t1", "tiles")
    _order_tenant(conn, "lo1", "l1", "lumber")
    _order_tenant(conn, "to1", "t1", "tiles")
    now = utc_now_iso()
    conn.execute(
        "INSERT INTO pending_payment_queue (session_id, order_id, amount_rub, "
        "description, created_at, status) VALUES ('l1', 'lo1', 100, 'd', ?, 'queued')",
        (now,),
    )
    conn.execute(
        "INSERT INTO pending_payment_queue (session_id, order_id, amount_rub, "
        "description, created_at, status) VALUES ('t1', 'to1', 200, 'd', ?, 'queued')",
        (now,),
    )
    conn.commit()

    lumber = analytics.queue_rows(conn, tenant_id="lumber")
    tiles = analytics.queue_rows(conn, tenant_id="tiles")
    assert [row["order_id"] for row in lumber] == ["lo1"]
    assert [row["order_id"] for row in tiles] == ["to1"]
    assert len(analytics.queue_rows(conn)) == 2


def test_reconcile_tenant_excludes_foreign_payments(conn: sqlite3.Connection) -> None:
    """Платёж соседнего магазина не считается «платежом без заказа»."""
    _session_tenant(conn, "l1", "lumber")
    _session_tenant(conn, "t1", "tiles")
    _order_tenant(
        conn, "lo1", "l1", "lumber", status="paid", total=1000.0, payment_id="pay-l"
    )
    _order_tenant(
        conn, "to1", "t1", "tiles", status="paid", total=2000.0, payment_id="pay-t"
    )
    conn.commit()

    payments = [{"id": "pay-l"}, {"id": "pay-t"}, {"id": "pay-stranger"}]
    lumber = analytics.reconcile_orders_with_yookassa(
        conn, payments, since_hours=24, tenant_id="lumber"
    )
    tiles = analytics.reconcile_orders_with_yookassa(
        conn, payments, since_hours=24, tenant_id="tiles"
    )

    # Чужой платёж исключён, но действительно неопознанный остаётся видимым.
    assert [item["id"] for item in lumber["unlinked_payments"]] == ["pay-stranger"]
    assert [item["id"] for item in tiles["unlinked_payments"]] == ["pay-stranger"]
    assert lumber["matched"] == ["pay-l"]
    assert tiles["matched"] == ["pay-t"]
    # Без фильтра оба платежа остаются «лишними» ровно так же, как раньше.
    both = analytics.reconcile_orders_with_yookassa(conn, payments, since_hours=24)
    assert [item["id"] for item in both["unlinked_payments"]] == ["pay-stranger"]
