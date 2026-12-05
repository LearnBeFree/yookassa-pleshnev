"""Read-only аналитика для роли РОП: воронка, внешние вызовы, неоплаченные заказы.

Все функции — чистые SQL-запросы над `sqlite3.Connection` без побочных
эффектов: ничего не пишут, не вызывают внешние сервисы и не бросают
исключений на пустой базе. Время хранится ISO-8601 UTC, поэтому граница
периода сравнивается лексикографически с ISO-строкой.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from app.db import utc_now_iso

# Сколько последних ошибок внешних вызовов отдавать в статистике.
RECENT_ERRORS_LIMIT = 10


def _since_iso(since_hours: float) -> str:
    """ISO-строка границы периода: `сейчас − since_hours` в UTC."""
    return (datetime.now(UTC) - timedelta(hours=since_hours)).isoformat()


def _ratio(numerator: int, denominator: int) -> float:
    """Доля 0..1 с округлением до трёх знаков; нулевой знаменатель — 0.0."""
    if denominator <= 0:
        return 0.0
    return round(numerator / denominator, 3)


def funnel_metrics(
    conn: sqlite3.Connection,
    since_hours: float = 24,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Воронка за период: диалоги → корзина → заказ → оплата.

    Диалоги — клиентские сессии, созданные за период (с разбивкой по каналу).
    «С корзиной» — сессии с непустой корзиной или хотя бы одним заказом.
    Заказы и оплаты считаются по заказам, созданным за период. Отменённый
    через HITL заказ с исполненным возвратом тоже считается оплатой: деньги
    реально пришли, а сумма — исходная (`old_total_rub` из заявки), иначе
    воронка занижала бы выручку на отменённые заказы.

    `paid_total_rub` — сумма оплаченных заказов по их полной сумме
    (`old_total`), это НЕ нетто-выручка: возвраты и доплаты здесь не
    вычитаются и не прибавляются.

    `tenant_id` ограничивает воронку локальными данными одного магазина:
    сессии и заказы фильтруются по своему `tenant_id`. `None` — прежнее
    поведение (все магазины вместе).
    """
    since = _since_iso(since_hours)
    tenant_sessions = " AND tenant_id = ?" if tenant_id is not None else ""
    tenant_orders = " AND tenant_id = ?" if tenant_id is not None else ""
    sessions_params: list[Any] = [since]
    orders_params: list[Any] = [since]
    if tenant_id is not None:
        sessions_params.append(tenant_id)
        orders_params.append(tenant_id)
    dialogs = int(
        conn.execute(
            "SELECT COUNT(*) AS total FROM sessions WHERE role = 'client' "
            f"AND created_at >= ?{tenant_sessions}",
            tuple(sessions_params),
        ).fetchone()["total"]
    )
    by_channel = {
        str(row["channel"]): int(row["total"])
        for row in conn.execute(
            "SELECT channel, COUNT(*) AS total FROM sessions "
            f"WHERE role = 'client' AND created_at >= ?{tenant_sessions} "
            "GROUP BY channel ORDER BY channel",
            tuple(sessions_params),
        ).fetchall()
    }
    with_cart = int(
        conn.execute(
            "SELECT COUNT(*) AS total FROM sessions s WHERE s.role = 'client' "
            "AND s.created_at >= ? "
            f"{'AND s.tenant_id = ? ' if tenant_id is not None else ''}AND ("
            "EXISTS (SELECT 1 FROM cart_items ci WHERE ci.session_id = s.session_id) "
            "OR EXISTS (SELECT 1 FROM orders o WHERE o.session_id = s.session_id"
            f"{' AND o.tenant_id = ?' if tenant_id is not None else ''}))",
            tuple(sessions_params + ([tenant_id] if tenant_id is not None else [])),
        ).fetchone()["total"]
    )
    orders = int(
        conn.execute(
            "SELECT COUNT(*) AS total FROM orders "
            f"WHERE created_at >= ?{tenant_orders}",
            tuple(orders_params),
        ).fetchone()["total"]
    )
    paid_row = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(total_rub), 0) AS amount "
        "FROM orders WHERE created_at >= ? AND status = 'paid'"
        f"{tenant_orders}",
        tuple(orders_params),
    ).fetchone()
    # Отменённые через HITL заказы с исполненным возвратом: деньги пришли,
    # сумма — исходная (до отмены), из заявки.
    cancelled_row = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(r.old_total_rub), 0) AS amount "
        "FROM orders o JOIN order_change_requests r ON r.order_id = o.order_id "
        "WHERE o.created_at >= ? AND o.status = 'cancelled' "
        "AND r.kind = 'cancel' AND r.status = 'executed' "
        "AND r.yookassa_refund_id IS NOT NULL"
        f"{' AND o.tenant_id = ?' if tenant_id is not None else ''}",
        tuple(orders_params),
    ).fetchone()
    paid_orders = int(paid_row["total"]) + int(cancelled_row["total"])
    deposits_row = conn.execute(
        "SELECT COALESCE(SUM(paid_rub), 0) AS amount FROM orders "
        "WHERE created_at >= ? AND payment_mode = 'deposit'"
        f"{tenant_orders}",
        tuple(orders_params),
    ).fetchone()
    remaining_row = conn.execute(
        "SELECT COALESCE(SUM(remaining_rub), 0) AS amount FROM orders "
        "WHERE created_at >= ? AND status = 'paid'"
        f"{tenant_orders}",
        tuple(orders_params),
    ).fetchone()
    pending_orders = int(
        conn.execute(
            "SELECT COUNT(*) AS total FROM orders "
            "WHERE created_at >= ? AND status = 'pending_payment'"
            f"{tenant_orders}",
            tuple(orders_params),
        ).fetchone()["total"]
    )
    return {
        "period_hours": since_hours,
        "dialogs": dialogs,
        "by_channel": by_channel,
        "with_cart": with_cart,
        "orders": orders,
        "paid_orders": paid_orders,
        "paid_total_rub": round(
            float(paid_row["amount"]) + float(cancelled_row["amount"]), 2
        ),
        "pending_orders": pending_orders,
        "deposits_received_rub": round(float(deposits_row["amount"]), 2),
        "remaining_due_rub": round(float(remaining_row["amount"]), 2),
        "conversion": {
            "dialog_to_cart": _ratio(with_cart, dialogs),
            "dialog_to_order": _ratio(orders, dialogs),
            "order_to_paid": _ratio(paid_orders, orders),
        },
    }


def external_call_stats(conn: sqlite3.Connection, since_hours: float = 24) -> dict[str, Any]:
    """Статистика внешних вызовов за период: по сервису и статусу.

    Возвращает число вызовов, среднюю латентность и число fallback по
    каждому сервису, разбивку по статусам и последние ошибки.
    """
    since = _since_iso(since_hours)
    by_service: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT service, COUNT(*) AS calls, AVG(latency_ms) AS avg_latency, "
        "COALESCE(SUM(fallback_used), 0) AS fallbacks FROM external_call_logs "
        "WHERE ts >= ? GROUP BY service ORDER BY service",
        (since,),
    ).fetchall():
        by_service[str(row["service"])] = {
            "calls": int(row["calls"]),
            "avg_latency_ms": round(float(row["avg_latency"] or 0.0), 1),
            "fallback_used": int(row["fallbacks"]),
        }
    by_status = {
        str(row["status"]): int(row["total"])
        for row in conn.execute(
            "SELECT status, COUNT(*) AS total FROM external_call_logs "
            "WHERE ts >= ? GROUP BY status ORDER BY status",
            (since,),
        ).fetchall()
    }
    fallback_total = int(
        conn.execute(
            "SELECT COALESCE(SUM(fallback_used), 0) AS total FROM external_call_logs "
            "WHERE ts >= ?",
            (since,),
        ).fetchone()["total"]
    )
    recent_errors = [
        {
            "ts": row["ts"],
            "service": row["service"],
            "tool_name": row["tool_name"],
            "status": row["status"],
            "error_text": row["error_text"],
        }
        for row in conn.execute(
            "SELECT ts, service, tool_name, status, error_text FROM external_call_logs "
            "WHERE ts >= ? AND status != 'ok' ORDER BY id DESC LIMIT ?",
            (since, RECENT_ERRORS_LIMIT),
        ).fetchall()
    ]
    return {
        "period_hours": since_hours,
        "by_service": by_service,
        "by_status": by_status,
        "fallback_used": fallback_total,
        "recent_errors": recent_errors,
    }


def unpaid_orders(
    conn: sqlite3.Connection, tenant_id: str | None = None
) -> list[dict[str, Any]]:
    """Заказы в ожидании оплаты с платежом ЮKassa и признаком напоминания.

    `tenant_id` ограничивает список заказами одного магазина.
    """
    tenant_clause = " AND o.tenant_id = ?" if tenant_id is not None else ""
    params: tuple[Any, ...] = (tenant_id,) if tenant_id is not None else ()
    rows = conn.execute(
        "SELECT o.order_id, o.session_id, o.total_rub, o.created_at, "
        "o.confirmation_url, o.payment_status, r.sent_at AS last_reminder_at, "
        "s.client_name AS client_name, s.client_contact AS client_contact "
        "FROM orders o LEFT JOIN reminders r ON r.order_id = o.order_id "
        "LEFT JOIN sessions s ON s.session_id = o.session_id "
        "WHERE o.status = 'pending_payment' AND o.yookassa_payment_id IS NOT NULL"
        f"{tenant_clause} "
        "ORDER BY o.created_at ASC, o.rowid ASC",
        params,
    ).fetchall()
    return [
        {
            "order_id": row["order_id"],
            "session_id": row["session_id"],
            "total_rub": round(float(row["total_rub"]), 2),
            "created_at": row["created_at"],
            "confirmation_url": row["confirmation_url"],
            "payment_status": row["payment_status"],
            "reminded": row["last_reminder_at"] is not None,
            "last_reminder_at": row["last_reminder_at"],
            "client_name": row["client_name"] or "",
            "client_contact": row["client_contact"] or "",
        }
        for row in rows
    ]


def queue_rows(
    conn: sqlite3.Connection, tenant_id: str | None = None
) -> list[dict[str, Any]]:
    """Строки очереди платежей, где менеджер должен помочь со ссылкой.

    `tenant_id` ограничивает очередь одним магазином: заказ или сессия
    строки должны принадлежать этому тенанту.
    """
    if tenant_id is None:
        rows = conn.execute(
            "SELECT id, session_id, order_id, amount_rub, description, created_at, "
            "status, last_error FROM pending_payment_queue WHERE status = 'queued' "
            "ORDER BY created_at ASC, id ASC"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT q.id, q.session_id, q.order_id, q.amount_rub, q.description, "
            "q.created_at, q.status, q.last_error "
            "FROM pending_payment_queue q "
            "LEFT JOIN orders o ON o.order_id = q.order_id "
            "LEFT JOIN sessions s ON s.session_id = q.session_id "
            "WHERE q.status = 'queued' "
            "AND COALESCE(o.tenant_id, s.tenant_id) = ? "
            "ORDER BY q.created_at ASC, q.id ASC",
            (tenant_id,),
        ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "session_id": row["session_id"],
            "order_id": row["order_id"],
            "amount_rub": round(float(row["amount_rub"]), 2),
            "description": row["description"],
            "created_at": row["created_at"],
            "status": row["status"],
            "last_error": row["last_error"],
        }
        for row in rows
    ]


def reconcile_orders_with_yookassa(
    conn: sqlite3.Connection,
    payments_items: list[dict[str, Any]] | None,
    since_hours: float = 24,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Сверка локальных заказов с выборкой платежей MCP для РОПа.

    `payments_items=None` — сверка недоступна (MCP не отдал список), и это
    честно отражается в `payments_available=False`: отсутствующие платежи
    тогда не считаются «потерянными». Платёж с локальным id, которого нет
    в выборке, помечается `payment_missing_in_list` — «не найден в выборке»,
    а не «потерян». Платежи без локального заказа — `unlinked_payments`.

    Суммы: `deposits_received_rub` — полученные депозиты (`paid_rub`
    депозитных заказов), `remaining_due_rub` — остатки к доплате у
    оплаченных заказов. Активные резервы — из `stock_reservations`.
    """
    since = _since_iso(since_hours)
    tenant_clause = " AND tenant_id = ?" if tenant_id is not None else ""
    orders_params: tuple[Any, ...] = (since, tenant_id) if tenant_id is not None else (since,)
    rows = conn.execute(
        "SELECT order_id, yookassa_payment_id, status, payment_mode, paid_rub, "
        f"remaining_rub, ms_sync_status FROM orders WHERE created_at >= ?{tenant_clause}",
        orders_params,
    ).fetchall()
    local_by_payment: dict[str, dict[str, Any]] = {}
    local_without_payment: list[str] = []
    payment_missing: list[str] = []
    deposits_received = 0.0
    remaining_due = 0.0
    ms_sync = {"synced": 0, "failed": 0, "not_configured": 0, "pending": 0}
    for row in rows:
        payment_id = row["yookassa_payment_id"]
        status = str(row["status"])
        if payment_id:
            local_by_payment[str(payment_id)] = dict(row)
        elif status == "pending_payment":
            local_without_payment.append(str(row["order_id"]))
        if str(row["payment_mode"]) == "deposit":
            deposits_received += float(row["paid_rub"])
        if status == "paid":
            remaining_due += float(row["remaining_rub"])
        sync_status = str(row["ms_sync_status"])
        if sync_status in ms_sync:
            ms_sync[sync_status] += 1

    matched: list[str] = []
    unlinked: list[dict[str, Any]] = []
    if payments_items is not None:
        # Аккаунт ЮKassa общий на демо-стенд: платёж соседнего магазина —
        # не «платёж без заказа» этого магазина. Исключаем чужие id, иначе
        # счётчик вводил бы РОПа в заблуждение.
        foreign_payments: set[str] = set()
        if tenant_id is not None:
            foreign_payments = {
                str(row["yookassa_payment_id"])
                for row in conn.execute(
                    "SELECT yookassa_payment_id FROM orders "
                    "WHERE tenant_id IS NOT ? AND yookassa_payment_id IS NOT NULL",
                    (tenant_id,),
                ).fetchall()
            }
        seen: set[str] = set()
        for item in payments_items:
            if not isinstance(item, dict):
                continue
            payment_id = str(item.get("id", ""))
            if payment_id in local_by_payment:
                matched.append(payment_id)
                seen.add(payment_id)
            elif payment_id not in foreign_payments:
                unlinked.append(item)
        payment_missing = [
            payment_id
            for payment_id in local_by_payment
            if payment_id not in seen
        ]

    reservation_filter = ""
    reservation_params: tuple[Any, ...] = (utc_now_iso(),)
    if tenant_id is not None:
        reservation_filter = (
            " AND EXISTS (SELECT 1 FROM orders o "
            "WHERE o.order_id = r.order_id AND o.tenant_id = ?)"
        )
        reservation_params = (utc_now_iso(), tenant_id)
    reservations = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(pieces), 0) AS pieces "
        "FROM stock_reservations r "
        f"WHERE r.status = 'active' AND r.expires_at > ?{reservation_filter}",
        reservation_params,
    ).fetchone()
    return {
        "period_hours": since_hours,
        "payments_available": payments_items is not None,
        "matched": matched,
        "local_without_payment": local_without_payment,
        "payment_missing_in_list": payment_missing,
        "unlinked_payments": unlinked,
        "totals": {
            "deposits_received_rub": round(deposits_received, 2),
            "remaining_due_rub": round(remaining_due, 2),
            "active_reservations": {
                "count": int(reservations["total"]),
                "pieces": int(reservations["pieces"]),
            },
        },
        "ms_sync": ms_sync,
    }