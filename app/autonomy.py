"""Автономность: фоновый polling статусов, напоминания об оплате и утренняя сводка.

Один тик (`run_tick`) делает три вещи и никогда не падает целиком из-за
одного заказа:

1. **Polling.** Для каждого заказа в ожидании оплаты статус сверяется через
   MCP `get_payment` (`CartService.sync_payment`). Если MCP недоступен, а
   REST API ЮKassa настроен — статус читается через REST (fallback), и это
   честно пишется в журнал внешних вызовов (`fallback_used=1`). Прочие
   ошибки MCP попадают в отчёт, заказ не трогается. Успех платежа никогда
   не фейкуется: статус берётся только из ответа сервиса.
2. **Напоминания.** Неоплаченный заказ старше порога (или все при
   `force_reminders=True`) получает детерминированное напоминание в историю
   клиента и строку в `reminders`; UNIQUE по заказу защищает от дубля.
3. **Сводка.** Детерминированный русский текст по воронке, неоплаченным
   заказам, заявкам на утверждение, очереди и ошибкам внешних вызовов
   сохраняется в `morning_digests`. Сводка пишется не чаще раза в
   `DIGEST_MIN_INTERVAL_S`: тик каждые 30 секунд не должен плодить дубли.

4. **Доплаты.** Исполненные заявки с доплатой поллятся через MCP
   `get_payment`; при `succeeded` клиент получает уведомление «Доплата
   получена» ровно один раз (статус доплаты пишется в заявку).

Тик сериализован локом: параллельные вызовы (эндпоинт и фоновый цикл) не
должны одновременно поллить один заказ и слать дубли уведомлений.
Уведомления клиенту кладутся в буфер `DialogStore.queue_notification` и
попадают в историю только в начале шага агентного цикла.

Ночной сид (`build_night_seed`) создаёт синтетику с метками времени в
прошлом для демо утренней сводки; синтетические `demo-*` платежи в
песочнице не существуют, поэтому polling их пропускает (без MCP-вызова и
без ложной ошибки в KPI).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app import analytics
from app.calculator import order_total, price_line, service_lines
from app.cart_service import CartService, _round2
from app.catalog import Catalog
from app.db import next_reserve_expiry, reset_and_seed, reset_and_seed_all, utc_now_iso
from app.hitl_service import HitlService
from app.mcp_client import McpError, McpUnavailableError, YooKassaMcpClient
from app.notifications import PAYMENT_CANCELLED_TEXT, PAYMENT_RECEIVED_TEXT
from app.observability import log_call
from app.ports import (
    CartItem,
    DigestPort,
    MoySkladInventoryAdapter,
    Order,
    OrderStatus,
    ReminderPort,
    SqliteDialogStore,
    SqliteEscalationAdapter,
    SqliteInventoryAdapter,
    SqliteOrderAdapter,
    SqliteReservationAdapter,
)
from app.yookassa_rest import RestError, YooKassaRestClient

DEFAULT_REMINDER_AFTER_MINUTES = 30.0
DEFAULT_POLL_INTERVAL_S = 30.0
DEFAULT_TICK_TIMEOUT_S = 25.0
DEFAULT_DIGEST_HOURS = 24.0
DEFAULT_NIGHT_SEED_HOURS = 6.0
# Минимальный интервал между сводками: тик каждые 30 с не плодит дубли.
DIGEST_MIN_INTERVAL_S = 600.0
INVENTORY_REFRESH_INTERVAL_S = 300.0
# Жёсткий дедлайн обновления остатков: сбой/таймаут не должен вешать тик.
INVENTORY_REFRESH_TIMEOUT_S = 8.0

REMINDER_MESSAGE = (
    "Напоминаем: заказ {short} на {total:.2f} руб ждёт оплаты. Оплатить: {url}. "
    "Цена зафиксирована, менеджер свяжется с вами утром."
)
REMINDER_NO_URL_MESSAGE = (
    "Напоминаем: заказ {short} на {total:.2f} руб ждёт оплаты. Ссылка на оплату "
    "пока недоступна — свяжитесь с менеджером, он поможет с оплатой."
)
EXTRA_PAYMENT_MESSAGE = (
    "Доплата получена — спасибо! Заказ {short} обновлён, сумма {total:.2f} руб."
)


def _parse_iso(value: str) -> datetime | None:
    """Разобрать ISO-строку в aware datetime UTC; битая — None."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _age_minutes(created_at: str, now: datetime) -> float:
    """Возраст заказа в минутах; нечитаемая дата — бесконечность (напоминаем)."""
    created = _parse_iso(created_at)
    if created is None:
        return float("inf")
    return (now - created).total_seconds() / 60.0


def _short(order_id: str) -> str:
    """Короткий идентификатор заказа для текста клиенту."""
    return order_id[:8]


def reminder_text(order: Order) -> str:
    """Детерминированный текст напоминания об оплате (без LLM)."""
    if order.confirmation_url:
        return REMINDER_MESSAGE.format(
            short=_short(order.order_id),
            total=order.total_rub,
            url=order.confirmation_url,
        )
    return REMINDER_NO_URL_MESSAGE.format(
        short=_short(order.order_id), total=order.total_rub
    )


def _paid_text(order: Order) -> str:
    """Текст клиенту о полученной оплате."""
    return PAYMENT_RECEIVED_TEXT(order.order_id)


def _cancelled_text(order: Order) -> str:
    """Текст клиенту об отменённом платеже."""
    return PAYMENT_CANCELLED_TEXT(order.order_id, order.confirmation_url)


class AutonomyWorker:
    """Фоновый воркер: polling платежей, напоминания и утренняя сводка."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        cart_service: CartService,
        mcp: YooKassaMcpClient | None,
        rest: YooKassaRestClient | None,
        reminders: ReminderPort,
        digests: DigestPort,
        hitl: HitlService,
        *,
        reminder_after_minutes: float = DEFAULT_REMINDER_AFTER_MINUTES,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        tick_timeout_s: float = DEFAULT_TICK_TIMEOUT_S,
        inventory: MoySkladInventoryAdapter | None = None,
        reservations: SqliteReservationAdapter | None = None,
    ) -> None:
        self._conn = conn
        self._cart = cart_service
        self._mcp = mcp
        self._rest = rest
        self._reminders = reminders
        self._digests = digests
        self._hitl = hitl
        self._inventory = inventory
        self._reservations = reservations
        self._last_inventory_refresh = float("-inf")
        self._reminder_after_minutes = reminder_after_minutes
        self._poll_interval_s = poll_interval_s
        self._tick_timeout_s = tick_timeout_s
        self._orders = SqliteOrderAdapter(conn)
        self._dialog = SqliteDialogStore(conn)
        self._tick_lock = asyncio.Lock()

    # --- тик --------------------------------------------------------------

    async def run_tick(self, force_reminders: bool = False) -> dict[str, Any]:
        """Один проход: polling, доплаты, напоминания и сводка.

        Тик сериализован локом: параллельный вызов (эндпоинт и фоновый цикл)
        ждёт завершения текущего, иначе один заказ поллился бы дважды и
        клиент получил бы дубль уведомления. Ошибки одного заказа не
        прерывают тик.
        """
        async with self._tick_lock:
            report: dict[str, Any] = {
                "polled": 0,
                "paid_now": [],
                "cancelled_now": [],
                "poll_fallback": False,
                "poll_errors": [],
                "reminders_sent": [],
                "extra_payments_paid": [],
                "digest_id": None,
                "timed_out": False,
                "inventory_refresh_error": None,
            }
            try:
                async with asyncio.timeout(self._tick_timeout_s):
                    # Сначала уборка просроченных резервов: иначе «мёртвый»
                    # резерв держал бы остаток до отдельного тика.
                    if self._reservations is not None:
                        self._reservations.expire_stale(utc_now_iso())
                    await self._poll_payments(report)
                    await self._poll_extra_payments(report)
            except TimeoutError:
                # Общий дедлайн тика: лежащие MCP/REST не должны вешать тик.
                # Заказ, не успевший быть опрошенным, остаётся как был; в
                # отчёт идёт одна строка, напоминания и сводка выполняются.
                report["timed_out"] = True
                report["poll_errors"].append(
                    {
                        "order_id": None,
                        "error": f"тик превысил дедлайн {self._tick_timeout_s:g} с",
                    }
                )
            await self._refresh_inventory_safely(report)
            self._send_reminders(report, force_reminders)
            digest = self.build_summary()
            report["digest_id"] = digest["id"]
            return report

    async def _refresh_inventory(self) -> None:
        """Best-effort обновить кэш остатков МойСклад.

        Сеть дёргается не чаще `INVENTORY_REFRESH_INTERVAL_S`: тик каждые
        30 секунд не должен превращаться в поток отчётов остатков. Ошибки
        пробрасываются вызывающему: обёртка `_refresh_inventory_safely`
        не даёт им уронить тик и пишет причину в отчёт.
        """
        if self._inventory is None:
            return
        now = time.monotonic()
        if now - self._last_inventory_refresh < INVENTORY_REFRESH_INTERVAL_S:
            return
        self._last_inventory_refresh = now
        await self._inventory.refresh()

    async def _refresh_inventory_safely(self, report: dict[str, Any]) -> None:
        """Обновить остатки с дедлайном: сбой/таймаут не роняет тик.

        Ошибка попадает в отдельное поле отчёта, а не в `poll_errors`:
        склад — не платёжный путь, его сбой не должен выглядеть как ошибка
        сверки платежей.
        """
        try:
            async with asyncio.timeout(INVENTORY_REFRESH_TIMEOUT_S):
                await self._refresh_inventory()
        except TimeoutError:
            report["inventory_refresh_error"] = (
                f"таймаут обновления остатков {INVENTORY_REFRESH_TIMEOUT_S:g} с"
            )
            logging.warning("Таймаут обновления остатков МойСклад")
        except Exception as exc:  # noqa: BLE001 — кэш остатков не должен ронять тик
            report["inventory_refresh_error"] = str(exc)
            logging.exception("Не удалось обновить остатки МойСклад")

    async def _poll_payments(self, report: dict[str, Any]) -> None:
        """Сверить статусы всех заказов в ожидании оплаты.

        Синтетические `demo-*` платежи ночного сида в песочнице не
        существуют: их не поллим и не считаем ошибкой, иначе каждый тик
        демо писал бы ложную ошибку в KPI.
        """
        rows = self._conn.execute(
            "SELECT order_id, yookassa_payment_id FROM orders "
            "WHERE status = 'pending_payment' "
            "AND yookassa_payment_id IS NOT NULL ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
        for row in rows:
            if str(row["yookassa_payment_id"] or "").startswith("demo-"):
                continue
            order_id = str(row["order_id"])
            try:
                await self._poll_one(order_id, report)
            except Exception as exc:  # noqa: BLE001 — один заказ не роняет тик
                report["poll_errors"].append({"order_id": order_id, "error": str(exc)})
                continue
            # Считаем только фактически обработанные заказы: при дожде
            # дедлайна заказ, до которого не дошли, в `polled` не попадает.
            report["polled"] += 1

    async def _poll_one(self, order_id: str, report: dict[str, Any]) -> None:
        """Сверить один заказ: MCP, при недоступности — REST fallback.

        `CartService.sync_payment` меняет объект заказа на месте, поэтому
        прежний статус запоминается строкой до вызова — иначе переход
        paid/cancelled не отличить от «уже был оплачен». Уведомление о
        переходе кладёт сам `sync_payment`; воркер уведомляет только на
        REST-fallback, иначе клиент получил бы дубль.
        """
        before = self._orders.get_order(order_id)
        if before is None:
            return
        previous_status = before.status
        notify = True
        order: Order | None
        try:
            order = await self._cart.sync_payment(order_id)
            # Уведомление о переходе уже поставлено внутри sync_payment.
            notify = False
        except McpUnavailableError as exc:
            order = await self._poll_via_rest(before, exc, report)
        except McpError as exc:
            report["poll_errors"].append({"order_id": order_id, "error": str(exc)})
            return
        if order is None:
            return
        # Отмена без оплаты обязана освободить склад (резерв мог остаться
        # от попытки оплаты). Проверяем активные строки, чтобы не дублировать
        # освобождение, если его уже сделал REST-путь или sync_payment.
        if (
            self._reservations is not None
            and order.status == "cancelled"
            and previous_status != "cancelled"
            and (
                order.reservation_expires_at is not None
                or self._reservations.active_for_order(order.order_id)
            )
        ):
            self._release_on_cancel(order)
            self._orders.update_order(order)
        self._record_transition(previous_status, order, report, notify=notify)

    async def _poll_via_rest(
        self, order: Order, exc: McpUnavailableError, report: dict[str, Any]
    ) -> Order | None:
        """Запасной канал: статус платежа через REST API ЮKassa."""
        if self._rest is None or not order.yookassa_payment_id:
            report["poll_errors"].append({"order_id": order.order_id, "error": str(exc)})
            return None
        payment_id = order.yookassa_payment_id
        try:
            payload = await self._rest.get_payment(payment_id)
        except RestError as rest_exc:
            report["poll_errors"].append(
                {"order_id": order.order_id, "error": f"{exc}; REST: {rest_exc}"}
            )
            return None
        status = str(payload.get("status", ""))
        updated = order.model_copy(deep=True)
        updated.payment_status = status
        if status == "succeeded":
            updated.status = "paid"
            # Фактически списанная сумма — из платежа, не с потолка. Для
            # deposit это депозит, для full — итог; остаток пересчитываем.
            amount = payload.get("amount")
            value = amount.get("value") if isinstance(amount, dict) else None
            if value is not None:
                paid = _round2(float(value))
                updated.paid_rub = paid
                updated.remaining_rub = _round2(
                    max(0.0, updated.total_rub - paid)
                )
        elif status == "canceled":
            updated.status = "cancelled"
            self._release_on_cancel(updated)
        updated.updated_at = utc_now_iso()
        self._orders.update_order(updated)
        report["poll_fallback"] = True
        log_call(
            self._conn,
            service="mcp",
            tool_name="get_payment",
            params={"id": payment_id},
            latency_ms=0,
            status="fallback",
            fallback_used=True,
            error_text=str(exc),
        )
        return updated

    def _release_on_cancel(self, order: Order) -> None:
        """Освободить резервы отменённого заказа и снять дедлайн резерва.

        Без этого отмена без оплаты оставляла бы активный резерв: остаток
        держался бы до TTL, а клиентское демо не смогло бы купить эти доски.
        """
        if self._reservations is None:
            return
        self._reservations.release(order.order_id)
        order.reservation_expires_at = None

    def _record_transition(
        self,
        previous_status: str,
        after: Order,
        report: dict[str, Any],
        *,
        notify: bool = True,
    ) -> None:
        """Записать переход в paid/cancelled и (если нужно) уведомить клиента.

        `notify=False` — переход уже уведомил `CartService.sync_payment`:
        воркер только фиксирует его в отчёте, дубля уведомления не будет.
        """
        if after.status == "paid" and previous_status != "paid":
            report["paid_now"].append(after.order_id)
            if notify:
                self._notify(after.session_id, _paid_text(after))
        elif after.status == "cancelled" and previous_status != "cancelled":
            report["cancelled_now"].append(after.order_id)
            if notify:
                self._notify(after.session_id, _cancelled_text(after))

    def _notify(self, session_id: str, text: str) -> None:
        """Положить клиенту уведомление в буфер (в историю пишет агентный цикл).

        Писать assistant-сообщение напрямую нельзя: оно может вклиниться
        между assistant с `tool_calls` и его tool-ответами и сломать порядок
        сообщений для провайдера LLM.
        """
        self._dialog.ensure_session(session_id)
        self._dialog.queue_notification(session_id, text)

    # --- доплаты ----------------------------------------------------------

    async def _poll_extra_payments(self, report: dict[str, Any]) -> None:
        """Сверить доплаты исполненных заявок и уведомить клиента один раз."""
        if self._mcp is None:
            return
        for request in self._hitl.list_extra_payments_pending():
            payment_id = request.extra_payment_id
            if not payment_id or payment_id.startswith("demo-"):
                continue
            try:
                payment = await self._mcp.get_payment(payment_id)
            except McpError as exc:
                report["poll_errors"].append(
                    {"order_id": request.order_id, "error": str(exc)}
                )
                continue
            if payment.status != "succeeded":
                continue
            if not self._hitl.mark_extra_payment_paid(request.request_id):
                continue
            report["extra_payments_paid"].append(request.request_id)
            self._notify(
                request.session_id,
                EXTRA_PAYMENT_MESSAGE.format(
                    short=_short(request.order_id), total=request.new_total_rub
                ),
            )

    # --- напоминания ------------------------------------------------------

    def _send_reminders(self, report: dict[str, Any], force: bool) -> None:
        """Напомнить об оплате заказам старше порога (или всем при force)."""
        now = datetime.now(UTC)
        for entry in analytics.unpaid_orders(self._conn):
            order_id = str(entry["order_id"])
            if self._reminders.was_reminded(order_id):
                continue
            if not force and _age_minutes(str(entry["created_at"]), now) < (
                self._reminder_after_minutes
            ):
                continue
            order = self._orders.get_order(order_id)
            if order is None:
                continue
            text = reminder_text(order)
            reminder = self._reminders.add(order_id, order.session_id, text)
            if reminder is None:
                continue
            self._notify(order.session_id, text)
            report["reminders_sent"].append(order_id)

    # --- сводка -----------------------------------------------------------

    def build_summary(self) -> dict[str, Any]:
        """Собрать сводку за сутки, сохранить её и вернуть с идентификатором.

        Если последняя сводка моложе `DIGEST_MIN_INTERVAL_S`, возвращается
        она: тик каждые 30 секунд не должен плодить дубли сводок.
        """
        latest = self._digests.latest()
        if latest is not None and self._digest_is_fresh(latest.ts):
            return {
                "id": latest.id,
                "ts": latest.ts,
                "payload": latest.payload,
                "summary_text": latest.summary_text,
            }
        payload = self._summary_payload()
        text = summary_text(payload)
        digest = self._digests.save(payload, text)
        return {
            "id": digest.id,
            "ts": digest.ts,
            "payload": digest.payload,
            "summary_text": digest.summary_text,
        }

    @staticmethod
    def _digest_is_fresh(ts: str) -> bool:
        """Сводка моложе минимального интервала (нечитаемая дата — не свежая)."""
        created = _parse_iso(ts)
        if created is None:
            return False
        age = (datetime.now(UTC) - created).total_seconds()
        return age < DIGEST_MIN_INTERVAL_S

    def _summary_payload(self) -> dict[str, Any]:
        """Данные сводки: воронка, неоплаченные, заявки, очередь, вызовы."""
        pending = [
            item.model_dump(mode="json")
            for item in self._hitl.list_requests("pending_approval")
        ]
        return {
            "generated_at": utc_now_iso(),
            "funnel": analytics.funnel_metrics(self._conn, DEFAULT_DIGEST_HOURS),
            "unpaid": analytics.unpaid_orders(self._conn),
            "pending_hitl": pending,
            "queue": analytics.queue_rows(self._conn),
            "call_stats": analytics.external_call_stats(self._conn, DEFAULT_DIGEST_HOURS),
        }

    def latest_summary(self) -> dict[str, Any]:
        """Последняя сохранённая сводка; если её нет — собрать и сохранить."""
        digest = self._digests.latest()
        if digest is None:
            return self.build_summary()
        return {
            "id": digest.id,
            "ts": digest.ts,
            "payload": digest.payload,
            "summary_text": digest.summary_text,
        }

    # --- цикл -------------------------------------------------------------

    async def run_forever(self) -> None:
        """Бесконечный цикл тиков с паузой; корректно завершается по отмене."""
        try:
            while True:
                try:
                    await self.run_tick()
                except Exception:  # noqa: BLE001 — цикл не должен умирать от тика
                    logging.exception("Тик автономности завершился ошибкой")
                await asyncio.sleep(self._poll_interval_s)
        except asyncio.CancelledError:
            raise


def _unpaid_label(item: dict[str, Any]) -> str:
    """Строка неоплаченного заказа: id, сумма и контакт клиента (если есть).

    Контакт добавляется в скобках «(Имя, связь)»; пустое имя или связь не
    оставляют лишних запятых, полный пустой контакт не даёт скобок вовсе.
    """
    label = (
        f"{str(item.get('order_id', ''))[:8]} "
        f"на {float(item.get('total_rub', 0.0)):.2f} руб"
    )
    name = str(item.get("client_name") or "").strip()
    contact = str(item.get("client_contact") or "").strip()
    parts = ", ".join(part for part in (name, contact) if part)
    if parts:
        label += f" ({parts})"
    return label


def summary_text(payload: dict[str, Any]) -> str:
    """Детерминированный русский текст сводки списком (без LLM)."""
    funnel = payload.get("funnel") or {}
    conversion = funnel.get("conversion") or {}
    dialogs = int(funnel.get("dialogs", 0))
    with_cart = int(funnel.get("with_cart", 0))
    orders = int(funnel.get("orders", 0))
    paid_orders = int(funnel.get("paid_orders", 0))
    paid_total = float(funnel.get("paid_total_rub", 0.0))
    lines = [
        f"Сводка за последние {int(funnel.get('period_hours', DEFAULT_DIGEST_HOURS))} ч",
        (
            f"Диалогов: {dialogs} (воронка: корзина {with_cart}, заказы {orders}, "
            f"оплачено {paid_orders} на {paid_total:.2f} руб; конверсия диалог→заказ "
            f"{float(conversion.get('dialog_to_order', 0.0)):.0%}, заказ→оплата "
            f"{float(conversion.get('order_to_paid', 0.0)):.0%})"
        ),
    ]
    unpaid = payload.get("unpaid") or []
    if unpaid:
        items = ", ".join(_unpaid_label(item) for item in unpaid)
        lines.append(f"Ждут оплаты: {len(unpaid)} — {items}")
    else:
        lines.append("Ждут оплаты: нет")
    pending = payload.get("pending_hitl") or []
    if pending:
        items = ", ".join(
            f"{str(item.get('order_id', ''))[:8]} ({float(item.get('delta_rub', 0.0)):+.2f} руб)"
            for item in pending
        )
        lines.append(f"Заявки на утверждение: {len(pending)} — {items}")
    else:
        lines.append("Заявки на утверждение: нет")
    queue = payload.get("queue") or []
    if queue:
        items = ", ".join(
            f"{str(item.get('order_id', ''))[:8]} на {float(item.get('amount_rub', 0.0)):.2f} руб"
            for item in queue
        )
        lines.append(f"Нужна помощь с оплатой (очередь): {len(queue)} — {items}")
    else:
        lines.append("Нужна помощь с оплатой (очередь): нет")
    stats = payload.get("call_stats") or {}
    by_status = stats.get("by_status") or {}
    errors = int(sum(count for status, count in by_status.items() if status != "ok"))
    fallbacks = int(stats.get("fallback_used", 0))
    lines.append(f"Ошибки/fallback: ошибок {errors}, fallback {fallbacks}")
    return "\n".join(lines)


# --- ночной сид -----------------------------------------------------------

NIGHT_SEED_PAID_ORDER = "demo-order-paid-0001"
NIGHT_SEED_PENDING_ORDER = "demo-order-pending-0002"
NIGHT_SEED_PAID_PAYMENT = "demo-paid-0001"
NIGHT_SEED_PENDING_PAYMENT = "demo-pending-0002"
NIGHT_SEED_PENDING_URL = "https://demo.example/pay/0002"

# Синтетика второго магазина (керамогранит «ГранитПро»). Префикс `demo-`
# в payment_id держит платёжный воркер от ложных MCP-вызовов по несуществующему
# платежу песочницы.
TILES_SEED_PAID_ORDER = "demo-tiles-paid-0001"
TILES_SEED_PENDING_ORDER = "demo-tiles-pending-0002"
TILES_SEED_PENDING_URL = "https://demo.example/pay/tiles-0002"


def _seed_session(
    conn: sqlite3.Connection,
    session_id: str,
    created_at: str,
    channel: str = "widget",
    client_name: str = "",
    client_contact: str = "",
    tenant_id: str = "lumber",
) -> None:
    """Клиентская сессия с меткой времени в прошлом и (опционально) контактом."""
    conn.execute(
        "INSERT INTO sessions (session_id, role, channel, client_name, client_contact, "
        "tenant_id, created_at) VALUES (?, 'client', ?, ?, ?, ?, ?)",
        (session_id, channel, client_name, client_contact, tenant_id, created_at),
    )


def _seed_messages(
    conn: sqlite3.Connection, session_id: str, created_at: str, texts: list[tuple[str, str]]
) -> None:
    """Сообщения диалога с метками времени в прошлом (по порядку)."""
    for role, content in texts:
        conn.execute(
            "INSERT INTO messages (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (session_id, role, content, created_at),
        )


def _seed_cart(
    conn: sqlite3.Connection, session_id: str, items: list[CartItem], created_at: str
) -> None:
    """Корзина сессии с позициями (заголовок и строки)."""
    conn.execute(
        "INSERT INTO carts (session_id, updated_at) VALUES (?, ?)",
        (session_id, created_at),
    )
    for item in items:
        line = item.line
        conn.execute(
            "INSERT INTO cart_items (session_id, kind, sku, parent_sku, length_mm, pieces, "
            "quantity, unit, unit_price, amount, canonical_amount, description) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                item.kind,
                item.sku,
                item.parent_sku,
                item.length_mm,
                item.pieces,
                line.quantity,
                str(line.unit),
                line.unit_price,
                line.amount,
                line.canonical_amount,
                line.description,
            ),
        )


def _seed_order(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    session_id: str,
    status: OrderStatus,
    items: list[CartItem],
    created_at: str,
    payment_id: str | None = None,
    confirmation_url: str | None = None,
    payment_status: str | None = None,
    payment_mode: str = "full",
    deposit_rub: float = 0.0,
    paid_rub: float = 0.0,
    remaining_rub: float = 0.0,
    reservation_expires_at: str | None = None,
    tenant_id: str = "lumber",
) -> Order:
    """Заказ со снимком позиций и меткой времени в прошлом.

    Денежные поля (режим оплаты, депозит, оплачено/остаток) и дедлайн
    резерва задаются явно, чтобы демо-сводка показывала реалистичную
    картину, а не нули.
    """
    total = order_total([item.line for item in items])
    order = Order(
        order_id=order_id,
        session_id=session_id,
        status=status,
        total_rub=total,
        full_comment="Демо-заказ ночного сида",
        description_short=f"Заказ {order_id[:8]}: пиломатериалы и услуги, {total:.2f} руб",
        yookassa_payment_id=payment_id,
        confirmation_url=confirmation_url,
        payment_status=payment_status,
        payment_mode=payment_mode,
        deposit_rub=deposit_rub,
        paid_rub=paid_rub,
        remaining_rub=remaining_rub,
        reservation_expires_at=reservation_expires_at,
        items=[item.model_copy(deep=True) for item in items],
        tenant_id=tenant_id,
        created_at=created_at,
        updated_at=created_at,
    )
    SqliteOrderAdapter(conn).create_order(order, commit=False)
    return order


def _seed_tiles_night(
    conn: sqlite3.Connection,
    catalog: Catalog,
    stamp: str,
    reserve_expiry: str,
) -> list[str]:
    """Синтетика второго магазина: оплаченный заказ и заказ в ожидании.

    Возвращает `session_id` созданных сессий. Данные керамогранита строятся
    тем же калькулятором, что и корзина клиента, поэтому суммы и услуги
    раскроя совпадают с расчётом витрины.
    """
    tile = catalog.lumber_by_sku("TILE-600-600")
    tile_long = catalog.lumber_by_sku("TILE-600-1200")
    cut = catalog.service_by_sku("TILE-CUT")
    glue = catalog.piece_good_by_sku("GLUE-25")
    grout = catalog.piece_good_by_sku("GROUT-2")

    def tile_items(length_mm: int, pieces: int) -> list[CartItem]:
        """Керамогранит с услугой резки от его габаритов."""
        board = CartItem(
            kind="lumber",
            sku=tile.sku,
            length_mm=length_mm,
            pieces=pieces,
            line=price_line(tile, pieces, "pi", length_mm),
        )
        cut_item = CartItem(
            kind="service",
            sku=cut.sku,
            parent_sku=tile.sku,
            length_mm=length_mm,
            pieces=pieces,
            line=service_lines(tile.dimensions(length_mm), pieces, [cut])[0],
        )
        return [board, cut_item]

    def long_tile_items(pieces: int) -> list[CartItem]:
        """Керамогранит крупного формата без услуги."""
        return [
            CartItem(
                kind="lumber",
                sku=tile_long.sku,
                length_mm=1200,
                pieces=pieces,
                line=price_line(tile_long, pieces, "pi", 1200),
            )
        ]

    def piece_item(sku: str, pieces: int) -> CartItem:
        """Штучный товар (клей, затирка) в нужном количестве."""
        good = glue if sku == glue.sku else grout
        return CartItem(
            kind="piece",
            sku=good.sku,
            pieces=pieces,
            line=price_line(good, pieces),
        )

    session_paid = f"night-tiles-{uuid.uuid4().hex[:12]}"
    session_pending = f"night-tiles-{uuid.uuid4().hex[:12]}"

    # (A) оплаченный депозит: 40 плиток 60×60, резка и 4 мешка клея.
    paid_items = (
        tile_items(600, 40) + [piece_item(glue.sku, 4)]
    )
    paid_total = order_total([item.line for item in paid_items])
    deposit = min(paid_total, max(3000.0, _round2(paid_total * 0.20)))
    remaining = _round2(paid_total - deposit)
    _seed_session(
        conn,
        session_paid,
        stamp,
        client_name="Сергей М.",
        client_contact="+7 999 000-11-22",
        tenant_id="tiles",
    )
    _seed_messages(
        conn,
        session_paid,
        stamp,
        [
            (
                "user",
                "Нужен керамогранит 60×60 на санузел, с резкой и клеем",
            ),
            (
                "assistant",
                "Подобрал 40 плиток 60×60, резку под 45° и клей. "
                "Депозит получен, заказ передан в сборку и доставку.",
            ),
            ("user", "Оплатил депозит, спасибо"),
        ],
    )
    _seed_cart(conn, session_paid, paid_items, stamp)
    _seed_order(
        conn,
        order_id=TILES_SEED_PAID_ORDER,
        session_id=session_paid,
        status="paid",
        items=paid_items,
        created_at=stamp,
        payment_id=TILES_SEED_PAID_ORDER,
        payment_status="succeeded",
        payment_mode="deposit",
        deposit_rub=deposit,
        paid_rub=deposit,
        remaining_rub=remaining,
        reservation_expires_at=reserve_expiry,
        tenant_id="tiles",
    )
    # Открытая заявка: клиент просит 36 плиток вместо 40.
    proposed = tile_items(600, 36) + [piece_item(glue.sku, 4)]
    old_total = order_total([item.line for item in paid_items])
    new_total = order_total([item.line for item in proposed])
    conn.execute(
        "INSERT INTO order_change_requests (request_id, order_id, session_id, kind, status, "
        "reason, old_items_json, proposed_items_json, old_total_rub, new_total_rub, "
        "delta_rub, resolution_type, created_at, updated_at) "
        "VALUES (?, ?, ?, 'modify', 'pending_approval', ?, ?, ?, ?, ?, ?, 'refund', ?, ?)",
        (
            f"night-tiles-req-{uuid.uuid4().hex[:12]}",
            TILES_SEED_PAID_ORDER,
            session_paid,
            "клиент просит уменьшить плитку с 40 до 36",
            _items_json(paid_items),
            _items_json(proposed),
            old_total,
            new_total,
            _round2(new_total - old_total),
            stamp,
            stamp,
        ),
    )

    # (B) неоплаченный заказ со ссылкой: 20 плиток 60×120 и затирка.
    pending_items = long_tile_items(20) + [piece_item(grout.sku, 2)]
    pending_total = order_total([item.line for item in pending_items])
    _seed_session(
        conn,
        session_pending,
        stamp,
        client_name="Анна К.",
        client_contact="+7 999 000-22-11",
        tenant_id="tiles",
    )
    _seed_messages(
        conn,
        session_pending,
        stamp,
        [
            ("user", "Сколько стоит керамогранит 60×120 и затирка?"),
            ("assistant", "Сформировал ссылку на оплату, жду оплаты."),
        ],
    )
    _seed_cart(conn, session_pending, pending_items, stamp)
    _seed_order(
        conn,
        order_id=TILES_SEED_PENDING_ORDER,
        session_id=session_pending,
        status="pending_payment",
        items=pending_items,
        created_at=stamp,
        payment_id=TILES_SEED_PENDING_ORDER,
        confirmation_url=TILES_SEED_PENDING_URL,
        payment_status="pending",
        remaining_rub=pending_total,
        reservation_expires_at=reserve_expiry,
        tenant_id="tiles",
    )
    # Активная ночная бронь на заказ в ожидании оплаты (крупный формат):
    # остаток ходового керамогранита 60×60 остаётся доступен демо-клиенту.
    SqliteReservationAdapter(conn).reserve(
        TILES_SEED_PENDING_ORDER,
        session_pending,
        [("TILE-600-1200", 1200, 20)],
        reserve_expiry,
        SqliteInventoryAdapter(conn),
        commit=False,
    )

    # Открытая эскалация второго магазина: видна на вкладке при переключении.
    SqliteEscalationAdapter(conn).create(
        "tiles",
        session_paid,
        "custom-layout-discount",
        "Клиент просит нестандартную раскладку со скидкой на объём.",
        client_contact="+7 999 000-11-22",
    )
    conn.commit()
    return [session_paid, session_pending]


def build_night_seed(
    conn: sqlite3.Connection,
    catalog: Catalog,
    kb_articles: list[dict[str, str]],
    hours_ago: float = DEFAULT_NIGHT_SEED_HOURS,
    profiles: list[tuple[Catalog, list[dict[str, str]], str]] | None = None,
) -> list[str]:
    """Создать синтетику ночи для демо сводки; вернуть session_id.

    После обычного сида добавляются четыре клиентские сессии с метками
    времени в прошлом: (A) оплаченный заказ с открытой заявкой на правку,
    (B) заказ в ожидании оплаты со ссылкой, (C) корзина без заказа,
    (D) только диалог. Строки журнала внешних вызовов не добавляются.

    `profiles` — мультитенантный сид: один wipe не должен стирать остатки
    и БЗ других доменов; без него — legacy-сид одного тенанта.
    """
    if profiles is not None:
        reset_and_seed_all(conn, profiles)
    else:
        reset_and_seed(conn, catalog, kb_articles)
    stamp = (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()
    deck = catalog.lumber_by_sku("DECK-45-140")
    beam = catalog.lumber_by_sku("BEAM-100-100")
    paint = catalog.service_by_sku("PAINT")

    def deck_items(length_mm: int, pieces: int) -> list[CartItem]:
        """Позиция палубной доски с покраской от её габаритов."""
        dims = deck.dimensions(length_mm)
        board = CartItem(
            kind="lumber",
            sku=deck.sku,
            length_mm=length_mm,
            pieces=pieces,
            line=price_line(deck, pieces, "pi", length_mm),
        )
        paint_item = CartItem(
            kind="service",
            sku=paint.sku,
            parent_sku=deck.sku,
            length_mm=length_mm,
            pieces=pieces,
            line=service_lines(dims, pieces, [paint])[0],
        )
        return [board, paint_item]

    def beam_items(length_mm: int, pieces: int) -> list[CartItem]:
        """Позиция бруса (цена за м³, линия считается от габаритов)."""
        return [
            CartItem(
                kind="lumber",
                sku=beam.sku,
                length_mm=length_mm,
                pieces=pieces,
                line=price_line(beam, pieces, "pi", length_mm),
            )
        ]

    # (A) крупный заказ ~60k в режиме депозита: доски 4 м и 3 м с покраской
    # плюс брус 6 м. Остатки этих длин достаточны для активного резерва.
    paid_items = (
        deck_items(4000, 30)
        + deck_items(3000, 30)
        + beam_items(6000, 20)
    )
    paid_total = order_total([item.line for item in paid_items])
    deposit = min(paid_total, max(3000.0, _round2(paid_total * 0.20)))
    remaining = _round2(paid_total - deposit)
    reserve_expiry = next_reserve_expiry(datetime.now(UTC), 11)

    session_a = f"night-{uuid.uuid4().hex[:12]}"
    session_b = f"night-{uuid.uuid4().hex[:12]}"
    session_c = f"night-{uuid.uuid4().hex[:12]}"
    session_d = f"night-{uuid.uuid4().hex[:12]}"

    # (A) оплаченный депозит + открытая заявка на правку (меньше досок 4 м).
    _seed_session(
        conn,
        session_a,
        stamp,
        client_name="Иван Петров",
        client_contact="+7 900 000-00-01",
    )
    _seed_messages(
        conn,
        session_a,
        stamp,
        [
            (
                "user",
                "Нужны доски 4 м и 3 м с покраской и брус 6 м — всего около 60 тысяч",
            ),
            (
                "assistant",
                "Крупный заказ: предлагаю оплатить депозит 20%, остаток — при "
                "подтверждении после расчёта доставки. Зафиксировал резерв.",
            ),
            ("user", "Оплатил депозит, спасибо"),
        ],
    )
    _seed_cart(conn, session_a, paid_items, stamp)
    _seed_order(
        conn,
        order_id=NIGHT_SEED_PAID_ORDER,
        session_id=session_a,
        status="paid",
        items=paid_items,
        created_at=stamp,
        payment_id=NIGHT_SEED_PAID_PAYMENT,
        payment_status="succeeded",
        payment_mode="deposit",
        deposit_rub=deposit,
        paid_rub=deposit,
        remaining_rub=remaining,
        reservation_expires_at=reserve_expiry,
    )
    SqliteReservationAdapter(conn).reserve(
        NIGHT_SEED_PAID_ORDER,
        session_a,
        [
            ("DECK-45-140", 4000, 30),
            ("DECK-45-140", 3000, 30),
            ("BEAM-100-100", 6000, 20),
        ],
        reserve_expiry,
        SqliteInventoryAdapter(conn),
        commit=False,
    )
    proposed = (
        deck_items(4000, 20)
        + deck_items(3000, 30)
        + beam_items(6000, 20)
    )
    old_total = order_total([item.line for item in paid_items])
    new_total = order_total([item.line for item in proposed])
    conn.execute(
        "INSERT INTO order_change_requests (request_id, order_id, session_id, kind, status, "
        "reason, old_items_json, proposed_items_json, old_total_rub, new_total_rub, "
        "delta_rub, resolution_type, created_at, updated_at) "
        "VALUES (?, ?, ?, 'modify', 'pending_approval', ?, ?, ?, ?, ?, ?, 'refund', ?, ?)",
        (
            f"night-req-{uuid.uuid4().hex[:12]}",
            NIGHT_SEED_PAID_ORDER,
            session_a,
            "клиент просит меньше досок 4 м",
            _items_json(paid_items),
            _items_json(proposed),
            old_total,
            new_total,
            _round2(new_total - old_total),
            stamp,
            stamp,
        ),
    )

    # (B) заказ ~48k в ожидании оплаты со ссылкой и контактом клиента.
    pending_items = deck_items(4000, 30) + beam_items(6000, 22)
    pending_total = order_total([item.line for item in pending_items])
    _seed_session(
        conn,
        session_b,
        stamp,
        client_name="Иван",
        client_contact="+7 900 000-00-02",
    )
    _seed_messages(
        conn,
        session_b,
        stamp,
        [
            ("user", "Сколько стоит брус 6 м и доски 4 м с покраской?"),
            ("assistant", "Сформировал ссылку на оплату, жду оплаты."),
        ],
    )
    _seed_cart(conn, session_b, pending_items, stamp)
    _seed_order(
        conn,
        order_id=NIGHT_SEED_PENDING_ORDER,
        session_id=session_b,
        status="pending_payment",
        items=pending_items,
        created_at=stamp,
        payment_id=NIGHT_SEED_PENDING_PAYMENT,
        confirmation_url=NIGHT_SEED_PENDING_URL,
        payment_status="pending",
        remaining_rub=pending_total,
        reservation_expires_at=reserve_expiry,
    )
    # B тоже держит склад до TTL: два ночных клиента не должны «забронировать»
    # одни и те же доски. Суммы строк/итого B не меняются — резерв лишь
    # занимает остаток, но оплата за него не требуется.
    SqliteReservationAdapter(conn).reserve(
        NIGHT_SEED_PENDING_ORDER,
        session_b,
        [
            ("DECK-45-140", 4000, 30),
            ("BEAM-100-100", 6000, 22),
        ],
        reserve_expiry,
        SqliteInventoryAdapter(conn),
        commit=False,
    )

    # (C) корзина без заказа ~75k: брус 6 м и 3 м плюс доски 4 м с покраской.
    cart_items = beam_items(6000, 30) + beam_items(3000, 20) + deck_items(4000, 30)
    _seed_session(conn, session_c, stamp)
    _seed_messages(
        conn,
        session_c,
        stamp,
        [
            ("user", "Подберите доски и брус для террасы 4×3 м, около 75 тысяч"),
            ("assistant", "Добавил доски и брус в корзину, итог посчитан."),
        ],
    )
    _seed_cart(conn, session_c, cart_items, stamp)

    # (D) только диалог.
    _seed_session(conn, session_d, stamp)
    _seed_messages(
        conn,
        session_d,
        stamp,
        [
            ("user", "Какая влажность у палубной доски?"),
            ("assistant", "Палубная доска — сухая, влажность в норме."),
        ],
    )

    conn.commit()
    # Второй магазин сидится только при мультитенантном профиле: legacy-вызов
    # без `profiles` остаётся одним тенантом с прежними четырьмя сессиями.
    tiles_catalog: Catalog | None = None
    if profiles is not None:
        for profile_catalog, _, profile_tenant in profiles:
            if profile_tenant == "tiles":
                tiles_catalog = profile_catalog
                break
    if tiles_catalog is not None:
        _seed_tiles_night(conn, tiles_catalog, stamp, reserve_expiry)
    return [session_a, session_b, session_c, session_d]


def _items_json(items: list[CartItem]) -> str:
    """Снимок позиций в JSON (единица измерения — строкой)."""
    return json.dumps(
        [item.model_dump(mode="json") for item in items], ensure_ascii=False
    )