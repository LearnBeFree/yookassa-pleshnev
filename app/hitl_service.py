"""HITL-сервис: изменение оплаченного заказа с апрувом менеджера.

Инвариант денежного пути: LLM и клиент могут только СОЗДАТЬ заявку
`pending_approval`. Любая денежная операция (частичный возврат через REST
API ЮKassa или доплата через MCP) выполняется только внутри
`approve_request` после явного решения менеджера. Каждое решение и каждый
исход исполнения пишутся в аудит-лог; клиент получает уведомление в историю
диалога.

Суммы считаются только калькулятором (`order_total`): сервис берёт снимок
позиций заказа, применяет правки через `CartService.preview_order_change`
и сравнивает итоги. Сбой внешнего вызова не бросается наружу: заявка
переходит в `failed` с причиной, заказ не меняется, повторный апрув идёт с
тем же `Idempotence-Key` и перед вызовом сверяет уже созданный возврат или
платёж, поэтому двойного возврата/доплаты не бывает.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.calculator import order_total
from app.cart_service import CartService, CartValidationError
from app.catalog import Catalog
from app.db import next_reserve_expiry, utc_now_iso
from app.mcp_client import (
    McpError,
    McpForbiddenError,
    McpUnavailableError,
    YooKassaMcpClient,
    _same_amount,
)
from app.moysklad_client import MoySkladClient, MSOrderPosition
from app.ports import (
    ChangeRequest,
    HitlKind,
    HitlStatus,
    Order,
    ReservationError,
    ResolutionType,
    SqliteAuditLog,
    SqliteChangeRequestAdapter,
    SqliteDialogStore,
    SqliteOrderAdapter,
    SqliteReservationAdapter,
)
from app.receipt_mapper import (
    ReceiptLine,
    ReceiptValidationError,
    build_payment_receipt,
    build_refund_receipt,
    receipt_lines_from_cart,
)
from app.yookassa_rest import RestError, YooKassaRestClient

# Понятные клиенту/менеджеру тексты отказов.
ORDER_NOT_FOUND_TEXT = "заказ не найден"
FOREIGN_ORDER_TEXT = "заказ принадлежит другой сессии"
NOT_PAID_TEXT = "изменять можно только оплаченный заказ"
NO_PAYMENT_TEXT = "у заказа нет платежа ЮKassa — возврат невозможен"
SNAPSHOT_MISMATCH_TEXT = (
    "снимок позиций заказа не совпадает с его суммой — изменение невозможно, "
    "свяжитесь с менеджером"
)
EMPTY_CHANGES_TEXT = "список изменений не может быть пустым"
REASON_REQUIRED_TEXT = "укажите причину изменения"
EMPTY_RESULT_TEXT = "для отмены используйте request_order_cancel"
REST_NOT_CONFIGURED_TEXT = "возвраты не настроены: не заданы реквизиты REST API ЮKassa"
MCP_NOT_CONFIGURED_TEXT = "платёжный клиент не настроен — доплата невозможна"
MANAGER_REQUIRED_TEXT = "укажите имя менеджера"
NOT_PENDING_TEXT = "заявка уже обработана"
REJECT_REQUIRES_PENDING_TEXT = "отклонить можно только незакрытую заявку"
ORDER_CHANGED_TEXT = "заказ изменился с момента заявки — создайте новую"
FAILED_NOTICE_TEXT = (
    "Не удалось провести изменение заказа {short}: менеджер свяжется с вами."
)
REFUND_LOOKUP_UNAVAILABLE_ERROR = "сверка возвратов недоступна, исход неизвестен"
REFUND_CANCELLED_ERROR = (
    "возврат отменён на стороне ЮKassa — требуется ручной возврат"
)
EXTRA_PAYMENT_LOOKUP_UNAVAILABLE_ERROR = (
    "сверка платежей недоступна, исход неизвестен"
)
REJECT_REFUND_CREATED_TEXT = (
    "возврат уже создан — повторите утверждение, а не отклоняйте заявку"
)
REJECT_EXTRA_PAYMENT_CREATED_TEXT = (
    "доплата уже создана — повторите утверждение, а не отклоняйте заявку"
)
REJECT_OUTCOME_UNKNOWN_TEXT = (
    "исход денежной операции неизвестен — повторите утверждение позже"
)
CANCEL_BLOCKED_BY_EXTRA_PAYMENT_TEXT = (
    "по заказу есть доплата — отмена с частичным возвратом недоступна, "
    "верните доплату вручную"
)
EXTRA_PAYMENT_RECEIVED_TEXT = (
    "Доплата получена — спасибо! Заказ {short} обновлён, сумма {total:.2f} руб."
)
# Сколько последних возвратов сверять перед повтором (лимит REST API).
REFUND_LOOKUP_LIMIT = 100

_log = logging.getLogger(__name__)


def _round2(value: float) -> float:
    """Деньги: округление половины вверх до копеек."""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


class HitlError(ValueError):
    """Понятная ошибка заявки на изменение заказа."""


class HitlNotFound(HitlError):
    """Заявка или заказ не найдены."""


class HitlConflict(HitlError):
    """Заявка уже обработана или по заказу уже есть открытая заявка."""


class _RefundLookupUnavailable(Exception):
    """Сверка возвратов через REST недоступна — исход операции неизвестен."""


class _RefundCancelled(Exception):
    """Найден отменённый возврат этой заявки — нужен ручной возврат (fail-closed)."""


def _resolution_type(delta: float) -> ResolutionType:
    """Тип денежного решения по разнице сумм: возврат, доплата или без оплаты."""
    if delta < 0:
        return "refund"
    if delta > 0:
        return "extra_payment"
    return "no_payment"


def _items_dump(items: list[Any]) -> list[dict[str, Any]]:
    """Позиции как JSON-совместимые dict для деталей аудита."""
    return [item.model_dump(mode="json") for item in items]


class HitlService:
    """Заявки на изменение оплаченного заказа и их исполнение после апрува."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        catalog: Catalog,
        cart_service: CartService,
        mcp: YooKassaMcpClient | None,
        rest: YooKassaRestClient | None,
        *,
        reservations: SqliteReservationAdapter | None = None,
        ms: MoySkladClient | None = None,
        receipts_enabled: bool = False,
        tax_system_code: int | None = None,
        mcp_refunds_enabled: bool = False,
    ) -> None:
        self._conn = conn
        self._catalog = catalog
        self._cart = cart_service
        self._mcp = mcp
        self._rest = rest
        self._reservations = reservations
        self._ms = ms
        self._receipts_enabled = receipts_enabled
        self._tax_system_code = tax_system_code
        self._mcp_refunds_enabled = mcp_refunds_enabled
        self._requests = SqliteChangeRequestAdapter(conn)
        self._audit = SqliteAuditLog(conn)
        self._orders = SqliteOrderAdapter(conn)
        self._dialog = SqliteDialogStore(conn)
        # Лок на заявку: параллельные апрувы одной заявки сериализуются,
        # поэтому второй видит уже исполненную и не повторяет денежный вызов.
        # Лок живёт в словаре всё время процесса (демо-масштаб): удалять его
        # не нужно, а гонка «удалил-создал» породила бы два разных лока.
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, request_id: str) -> asyncio.Lock:
        """Лок заявки (создаётся лениво и живёт до конца процесса)."""
        lock = self._locks.get(request_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[request_id] = lock
        return lock

    # --- чтение -----------------------------------------------------------

    def get_request(self, request_id: str) -> ChangeRequest:
        """Заявка по идентификатору; нет — HitlNotFound."""
        request = self._requests.get(request_id)
        if request is None:
            raise HitlNotFound(f"заявка {request_id!r} не найдена")
        return request

    def get_open_request(self, order_id: str) -> ChangeRequest | None:
        """Незакрытая заявка (`pending_approval` или `failed`) по заказу или None."""
        for request in self._requests.list_open():
            if request.order_id == order_id:
                return request
        return None

    def list_requests(
        self, status: str | None = None, tenant_id: str | None = None
    ) -> list[ChangeRequest]:
        """Заявки (новые первыми), опционально только с указанным статусом.

        `tenant_id` ограничивает выборку заявками магазина: тенант заявки
        берётся из её заказа.
        """
        requests = self._requests.list_all(tenant_id=tenant_id)
        if status is None:
            return requests
        return [request for request in requests if request.status == status]

    def audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        """Последние записи аудит-лога (новые первыми)."""
        return [entry.model_dump(mode="json") for entry in self._audit.list(limit)]

    def list_extra_payments_pending(self) -> list[ChangeRequest]:
        """Исполненные заявки с доплатой, статус которой ещё не подтверждён."""
        return self._requests.list_extra_payments_pending()

    def mark_extra_payment_paid(self, request_id: str) -> bool:
        """Отметить доплату полученной; True — если отметил именно этот вызов.

        CAS по `extra_payment_status`: параллельный тик или повторный вызов
        получает False и не шлёт клиенту второе «Доплата получена».
        """
        request = self._requests.get(request_id)
        if request is None:
            return False
        if request.extra_payment_status == "succeeded":
            return False
        request.extra_payment_status = "succeeded"
        request.updated_at = utc_now_iso()
        order = self._orders.get_order(request.order_id)
        if order is not None:
            # Старый заказ мог не хранить оплаченную сумму (paid_rub=0):
            # тогда базой считается прежний итог = новый итог − доплата.
            base = order.paid_rub
            if base <= 0:
                base = _round2(max(0.0, order.total_rub - request.delta_rub))
            order.paid_rub = _round2(base + request.delta_rub)
            order.remaining_rub = _round2(max(0.0, order.total_rub - order.paid_rub))
            order.updated_at = utc_now_iso()
            self._orders.update_order(order, commit=False)
        self._requests.update(request, commit=False)
        self._audit.append(
            request.request_id,
            request.order_id,
            "worker",
            "extra_payment_succeeded",
            {"payment_id": request.extra_payment_id},
            commit=False,
        )
        self._conn.commit()
        return True

    async def refund_history(
        self, payment_id: str | None, limit: int = 20
    ) -> dict[str, Any]:
        """История возвратов ЮKassa через REST API (без REST — HitlError)."""
        if self._rest is None:
            raise HitlError(REST_NOT_CONFIGURED_TEXT)
        try:
            return await self._rest.list_refunds(payment_id, limit=limit)
        except RestError as exc:
            raise HitlError(f"история возвратов недоступна: {exc}") from exc

    # --- создание заявок --------------------------------------------------

    def _load_paid_order(self, session_id: str, order_id: str) -> Order:
        """Заказ сессии, оплаченный и с платежом; иначе понятная ошибка."""
        order = self._orders.get_order(order_id)
        if order is None:
            raise HitlNotFound(f"{ORDER_NOT_FOUND_TEXT}: {order_id!r}")
        if order.session_id != session_id:
            raise HitlError(FOREIGN_ORDER_TEXT)
        if order.status != "paid":
            raise HitlError(NOT_PAID_TEXT)
        if not order.yookassa_payment_id:
            raise HitlError(NO_PAYMENT_TEXT)
        return order

    @staticmethod
    def _ensure_tracked(order: Order) -> None:
        """Досчитать оплаченную сумму у «старых» заказов (paid_rub=0).

        У заказов до учёта оплаты `paid_rub=0`. Для полной оплаты оплачено
        ровно `total_rub`. Для депозитного заказа это неверно: клиент внёс
        только депозит, а `paid_rub` потерялось (например, после fallback на
        REST-возврат). Легаси-эвристика «paid_rub=0 ⇒ оплачено полностью»
        раздула бы возврат до всей суммы, поэтому депозитный заказ считается
        оплаченным на `deposit_rub`, а остаток — `total − deposit`.
        """
        if order.paid_rub <= 0 and order.status in ("paid", "cancelled"):
            if order.payment_mode == "deposit" and order.deposit_rub > 0:
                order.paid_rub = _round2(order.deposit_rub)
                order.remaining_rub = _round2(
                    max(0.0, order.total_rub - order.paid_rub)
                )
            else:
                order.paid_rub = order.total_rub

    @staticmethod
    def _paid_amount(order: Order) -> float:
        """Фактически оплачено по заказу (старые заказы — без ловушки депозита)."""
        if order.paid_rub > 0:
            return order.paid_rub
        if order.payment_mode == "deposit" and order.deposit_rub > 0:
            return order.deposit_rub
        return order.total_rub

    def _check_snapshot(self, order: Order) -> float:
        """Сумма снимка позиций должна совпадать с суммой заказа (инвариант)."""
        snapshot_total = order_total([item.line for item in order.items])
        if abs(snapshot_total - order.total_rub) >= 0.005:
            raise HitlError(SNAPSHOT_MISMATCH_TEXT)
        return snapshot_total

    def _ensure_no_open_request(self, order_id: str) -> None:
        """По заказу не должно быть второй незакрытой заявки.

        Незакрытая — и `pending_approval`, и `failed`: провалившуюся заявку
        можно повторить апрувом, поэтому новая заявка по тому же заказу
        создала бы второй денежный путь (двойной возврат).
        """
        existing = self.get_open_request(order_id)
        if existing is not None:
            raise HitlConflict(
                f"по заказу уже есть незакрытая заявка: {existing.request_id} "
                f"(статус {existing.status})"
            )

    def _validate_reason(self, reason: str) -> str:
        """Причина клиента обязательна и не может быть пустой."""
        text = (reason or "").strip()
        if not text:
            raise HitlError(REASON_REQUIRED_TEXT)
        return text

    def _create_request(
        self,
        order: Order,
        *,
        kind: HitlKind,
        reason: str,
        old_total: float,
        proposed_items: list[Any],
        new_total: float,
        changes: list[dict[str, Any]],
    ) -> ChangeRequest:
        """Записать заявку и аудит `request_created` одним коммитом."""
        now = utc_now_iso()
        delta = round(new_total - old_total, 2)
        request = ChangeRequest(
            request_id=uuid.uuid4().hex,
            order_id=order.order_id,
            session_id=order.session_id,
            kind=kind,
            status="pending_approval",
            reason=reason,
            old_items=[item.model_copy(deep=True) for item in order.items],
            proposed_items=[item.model_copy(deep=True) for item in proposed_items],
            old_total_rub=old_total,
            new_total_rub=new_total,
            delta_rub=delta,
            resolution_type=_resolution_type(delta),
            created_at=now,
            updated_at=now,
        )
        self._requests.create(request, commit=False)
        self._audit.append(
            request.request_id,
            order.order_id,
            "client",
            "request_created",
            {
                "kind": kind,
                "changes": changes,
                "old_total_rub": old_total,
                "new_total_rub": new_total,
                "delta_rub": delta,
                "resolution_type": request.resolution_type,
            },
            commit=False,
        )
        self._conn.commit()
        return request

    async def request_order_change(
        self,
        session_id: str,
        order_id: str,
        changes: list[dict[str, Any]],
        reason: str,
    ) -> ChangeRequest:
        """Создать заявку на изменение оплаченного заказа (без денежных операций).

        Проверки: заказ сессии, оплачен и с платежом, нет открытой заявки,
        снимок позиций сходится с суммой, правки и причина непустые, после
        правок остаётся хотя бы одна позиция. Итог и разница считаются
        калькулятором; тип решения — по знаку разницы.
        """
        order = self._load_paid_order(session_id, order_id)
        self._ensure_no_open_request(order_id)
        old_total = self._check_snapshot(order)
        if not isinstance(changes, list) or not changes:
            raise HitlError(EMPTY_CHANGES_TEXT)
        text = self._validate_reason(reason)
        try:
            new_state = self._cart.preview_order_change(order.items, changes)
        except CartValidationError as exc:
            raise HitlError(str(exc)) from exc
        if not new_state.items:
            raise HitlError(EMPTY_RESULT_TEXT)
        new_total = order_total([item.line for item in new_state.items])
        return self._create_request(
            order,
            kind="modify",
            reason=text,
            old_total=old_total,
            proposed_items=new_state.items,
            new_total=new_total,
            changes=changes,
        )

    async def request_order_cancel(
        self, session_id: str, order_id: str, reason: str
    ) -> ChangeRequest:
        """Создать заявку на отмену оплаченного заказа (возврат всей суммы).

        Отмена возвращает только текущую сумму заказа, поэтому по заказу с
        уже исполненной доплатой она недоступна (fail-closed): доплату нужно
        вернуть вручную, иначе деньги клиента остались бы у магазина.
        """
        order = self._load_paid_order(session_id, order_id)
        if self._requests.has_executed_extra_payment(order_id):
            raise HitlError(CANCEL_BLOCKED_BY_EXTRA_PAYMENT_TEXT)
        self._ensure_no_open_request(order_id)
        old_total = self._check_snapshot(order)
        text = self._validate_reason(reason)
        return self._create_request(
            order,
            kind="cancel",
            reason=text,
            old_total=old_total,
            proposed_items=[],
            new_total=0.0,
            changes=[],
        )

    # --- решения менеджера ------------------------------------------------

    async def approve_request(
        self, request_id: str, manager_name: str, manager_note: str = ""
    ) -> ChangeRequest:
        """Исполнить заявку после апрува менеджера (единственная денежная точка).

        Под локом заявки: статус должен быть `pending_approval` или `failed`.
        Перед внешним вызовом заказ пересверяется с заявкой (статус `paid`,
        та же сумма, тот же снимок позиций) — иначе `HitlConflict`: заявка
        устарела и её исполнение вернуло бы деньги по чужому заказу.
        Возврат в MCP-режиме (`mcp_refunds_enabled`) идёт через MCP
        `create_refund` с чеком; fallback на REST `create_refund` с ключом
        `hitl-<request_id>` допустим ТОЛЬКО при `McpForbiddenError`, а при
        недоступности MCP исход сверяется по истории возвратов (неизвестность
        оставляет заявку `failed`, а не повторяет списание). Доплата — MCP
        `create_payment`; без оплаты — только обновление заказа. Сбой
        внешнего вызова переводит заявку в `failed` (заказ не меняется) и не
        бросается наружу; повтор идёт с тем же ключом идемпотентности и
        сверяет уже созданный возврат/платёж.
        """
        name = (manager_name or "").strip()
        if not name:
            raise HitlError(MANAGER_REQUIRED_TEXT)
        lock = self._lock(request_id)
        async with lock:
            request = self.get_request(request_id)
            if request.status not in ("pending_approval", "failed"):
                raise HitlConflict(NOT_PENDING_TEXT)
            order = self._orders.get_order(request.order_id)
            if order is None:
                raise HitlNotFound(f"{ORDER_NOT_FOUND_TEXT}: {request.order_id!r}")
            self._ensure_order_matches(request, order)
            if request.resolution_type == "refund":
                return await self._execute_refund(request, order, name, manager_note)
            if request.resolution_type == "extra_payment":
                return await self._execute_extra_payment(
                    request, order, name, manager_note
                )
            return self._execute_no_payment(request, order, name, manager_note)

    def _ensure_order_matches(self, request: ChangeRequest, order: Order) -> None:
        """Заказ не изменился с момента заявки (иначе исполнение устарело).

        Проверяются статус `paid`, сумма и снимок позиций: если заказ уже
        изменён другой заявкой или отменён, повтор этой заявки вернул бы
        деньги по чужому состоянию заказа.
        """
        if order.status != "paid":
            raise HitlConflict(ORDER_CHANGED_TEXT)
        if abs(order.total_rub - request.old_total_rub) >= 0.005:
            raise HitlConflict(ORDER_CHANGED_TEXT)
        if _items_dump(order.items) != _items_dump(request.old_items):
            raise HitlConflict(ORDER_CHANGED_TEXT)

    async def _execute_refund(
        self, request: ChangeRequest, order: Order, manager: str, note: str
    ) -> ChangeRequest:
        """Возврат в пределах фактически оплаченной суммы.

        По умолчанию — REST API ЮKassa. При `mcp_refunds_enabled` и живом
        MCP-клиенте возврат идёт через MCP `create_refund` с чеком; fallback
        на REST допустим ТОЛЬКО при явном `McpForbiddenError`. При
        `McpUnavailableError`/таймауте повторять (в т.ч. через REST) нельзя —
        возврат мог уже создаться, поэтому исход сверяется по истории
        возвратов, а неизвестность оставляет заявку `failed`.

        Для депозитного заказа возвращается не больше полученного депозита:
        остаток клиент ещё не платил. Нулевой возврат (депозита нет) —
        исполнение как `no_payment` без денежной операции.
        """
        use_mcp = self._mcp_refunds_enabled and self._mcp is not None
        if not use_mcp and self._rest is None:
            raise HitlError(REST_NOT_CONFIGURED_TEXT)
        if not order.yookassa_payment_id:
            raise HitlError(NO_PAYMENT_TEXT)
        refund_amount = min(abs(request.delta_rub), self._paid_amount(order))
        if refund_amount <= 0:
            request.resolution_type = "no_payment"
            return await self._finish_refund(
                request, order, manager, note, None, refund_amount=0.0
            )
        if use_mcp and self._rest is None and request.status == "failed":
            # Повтор провалившейся заявки в MCP-режиме, а канала сверки нет:
            # возврат мог уже создаться в прошлый раз, и слепой create_refund
            # вернул бы деньги дважды. Оставляем заявку failed.
            return self._mark_failed(
                request, manager, note, REFUND_LOOKUP_UNAVAILABLE_ERROR
            )
        amount = f"{refund_amount:.2f}"
        description = (
            f"Возврат по заказу {order.order_id[:8]}, заявка {request.request_id[:8]}"
        )
        try:
            existing = await self._find_existing_refund(
                order.yookassa_payment_id, amount, request.request_id
            )
        except _RefundLookupUnavailable:
            if request.status == "failed":
                # Повтор провалившейся заявки, а сверка недоступна: исход
                # неизвестен, поэтому слепой create_refund мог бы вернуть
                # деньги дважды. Оставляем заявку failed.
                return self._mark_failed(
                    request, manager, note, REFUND_LOOKUP_UNAVAILABLE_ERROR
                )
            existing = None
        except _RefundCancelled:
            # Возврат этой заявки отменён на стороне ЮKassa: новый create_refund
            # вернул бы деньги по отменённой операции — нужен ручной возврат.
            return self._mark_failed(request, manager, note, REFUND_CANCELLED_ERROR)
        if existing is not None:
            return await self._finish_refund(
                request, order, manager, note, existing, refund_amount=refund_amount
            )
        try:
            receipt = self._build_refund_receipt(order, refund_amount, request)
        except ReceiptValidationError as exc:
            return self._mark_failed(request, manager, note, f"чек возврата: {exc}")
        if use_mcp:
            return await self._create_refund_via_mcp(
                request,
                order,
                manager,
                note,
                amount=amount,
                description=description,
                receipt=receipt,
                refund_amount=refund_amount,
            )
        assert self._rest is not None  # гарантирован проверкой выше
        try:
            refund = await self._rest.create_refund(
                order.yookassa_payment_id,
                amount,
                idempotence_key=f"hitl-{request.request_id}",
                description=description,
                receipt=receipt,
            )
        except RestError as exc:
            return self._mark_failed(request, manager, note, str(exc))
        return await self._finish_refund(
            request, order, manager, note, refund, refund_amount=refund_amount
        )

    async def _create_refund_via_mcp(
        self,
        request: ChangeRequest,
        order: Order,
        manager: str,
        note: str,
        *,
        amount: str,
        description: str,
        receipt: dict[str, Any] | None,
        refund_amount: float,
    ) -> ChangeRequest:
        """Создать возврат через MCP; REST-fallback только при `forbidden`.

        `McpUnavailableError` означает, что возврат мог уже создаться: пустой
        повтор (в том числе через REST) рискует вернуть деньги дважды, поэтому
        исход сверяется по истории, а неизвестность оставляет заявку `failed`.
        """
        assert self._mcp is not None  # гарантирован `use_mcp` у вызывающего
        try:
            refund = await self._mcp.create_refund(
                order.yookassa_payment_id or "",
                Decimal(amount),
                description,
                receipt=receipt,
            )
        except McpForbiddenError:
            # Единственный случай, когда допустим fallback на REST: инструмент
            # возврата не поддержан или запрещён сервером. Но вызов всё равно
            # мог создать возврат до отказа: перед REST повторяем сверку и
            # не создаём второй возврат, если он уже есть.
            if self._rest is None:
                return self._mark_failed(
                    request, manager, note, REST_NOT_CONFIGURED_TEXT
                )
            try:
                existing = await self._find_existing_refund(
                    order.yookassa_payment_id or "", amount, request.request_id
                )
            except _RefundCancelled:
                return self._mark_failed(
                    request, manager, note, REFUND_CANCELLED_ERROR
                )
            except _RefundLookupUnavailable:
                return self._mark_failed(
                    request, manager, note, REFUND_LOOKUP_UNAVAILABLE_ERROR
                )
            if existing is not None:
                return await self._finish_refund(
                    request, order, manager, note, existing,
                    refund_amount=refund_amount,
                )
            _log.warning(
                "MCP create_refund forbidden — fallback на REST API (заявка %s)",
                request.request_id[:8],
            )
            try:
                rest_refund = await self._rest.create_refund(
                    order.yookassa_payment_id or "",
                    amount,
                    idempotence_key=f"hitl-{request.request_id}",
                    description=description,
                    receipt=receipt,
                )
            except RestError as exc:
                return self._mark_failed(request, manager, note, str(exc))
            return await self._finish_refund(
                request, order, manager, note, rest_refund,
                refund_amount=refund_amount, fallback_used=True,
            )
        except McpUnavailableError:
            # Исход неизвестен: повторять (и REST-fallback) нельзя — сверяем.
            try:
                existing = await self._find_existing_refund(
                    order.yookassa_payment_id or "", amount, request.request_id
                )
            except _RefundCancelled:
                return self._mark_failed(
                    request, manager, note, REFUND_CANCELLED_ERROR
                )
            except _RefundLookupUnavailable:
                return self._mark_failed(
                    request, manager, note, REFUND_LOOKUP_UNAVAILABLE_ERROR
                )
            if existing is not None:
                return await self._finish_refund(
                    request, order, manager, note, existing, refund_amount=refund_amount
                )
            return self._mark_failed(
                request, manager, note, REFUND_LOOKUP_UNAVAILABLE_ERROR
            )
        except McpError as exc:
            return self._mark_failed(request, manager, note, str(exc))
        return await self._finish_refund(
            request, order, manager, note, refund, refund_amount=refund_amount
        )

    def _build_refund_receipt(
        self, order: Order, refund_amount: float, request: ChangeRequest
    ) -> dict[str, Any] | None:
        """Объект чека возврата (None — если чеки выключены или контакта нет).

        Чек строится ОТ СУММЫ ВОЗВРАТА, а не от суммы заказа: у депозитного
        заказа возврат меньше итога, и зеркальный чек не сошёлся бы с суммой
        операции (ReceiptValidationError). Зеркальные строки исходного чека
        допустимы только при возврате всей суммы заказа; иначе — одна строка
        «Возврат по заказу <short>» на сумму возврата.
        """
        if not self._receipts_enabled:
            return None
        email, phone = self._receipt_contact(order)
        refund = _round2(refund_amount)
        full_refund = abs(refund - _round2(order.total_rub)) < 0.005
        return build_refund_receipt(
            receipt_lines_from_cart(order.items),
            refund,
            customer_email=email,
            customer_phone=phone,
            tax_system_code=self._tax_system_code,
            full_refund=full_refund,
            partial_description=f"Возврат по заказу {order.order_id[:8]}",
        )

    def _receipt_contact(self, order: Order) -> tuple[str | None, str | None]:
        """Контакт покупателя из диалога: (email, телефон) или (None, None).

        Чек без tax_system_code провайдер отклонит: при включённых чеках
        отсутствие кода — fail-closed до HTTP-вызова.
        """
        if self._tax_system_code is None:
            raise ReceiptValidationError(
                "tax_system_code не задан при включённых чеках"
            )
        contact = self._dialog.get_contact(order.session_id)
        _, channel = contact if contact is not None else ("", "")
        email = channel if "@" in channel else None
        phone = None if email else (channel or None)
        return email, phone

    async def _find_existing_refund(
        self, payment_id: str, amount: str, request_id: str
    ) -> Any | None:
        """Уже созданный возврат этой заявки (повтор после неоднозначного сбоя).

        Сверка по платежу, сумме и метке заявки в описании: если прошлый
        вызов упал таймаутом, возврат мог уже создаться, и повтор без сверки
        вернул бы деньги дважды. Сумма сравнивается численно (`_same_amount`).
        Отменённый (`canceled`) возврат с меткой заявки — `_RefundCancelled`:
        новый возврат по отменённой операции создавать нельзя, нужен ручной
        разбор. Отменённые возвраты без нашей метки пропускаются: денег по
        ним нет, к заявке они не относятся. Сверка недоступна —
        `_RefundLookupUnavailable`, вызывающий сам решает, что делать.
        """
        if self._rest is None:
            return None
        try:
            listing = await self._rest.list_refunds(
                payment_id, limit=REFUND_LOOKUP_LIMIT
            )
        except RestError as exc:
            raise _RefundLookupUnavailable(str(exc)) from exc
        marker = request_id[:8]
        for item in listing.get("items") or []:
            if not isinstance(item, dict):
                continue
            item_amount = item.get("amount") or {}
            if not (
                str(item.get("payment_id", "")) == payment_id
                and _same_amount(item_amount.get("value", ""), amount)
                and marker in str(item.get("description", ""))
            ):
                continue
            if str(item.get("status", "")) == "canceled":
                raise _RefundCancelled(str(item.get("id", "")))
            return item
        return None

    async def _finish_refund(
        self,
        request: ChangeRequest,
        order: Order,
        manager: str,
        note: str,
        refund: Any,
        *,
        refund_amount: float,
        fallback_used: bool = False,
    ) -> ChangeRequest:
        """Записать исполненный возврат (новый или найденный сверкой)."""
        refund_id = ""
        refund_status = "no_payment"
        if isinstance(refund, dict):
            refund_id = str(refund.get("id", ""))
            refund_status = str(refund.get("status", ""))
        elif refund is not None:
            refund_id = refund.id
            refund_status = refund.status
        request.yookassa_refund_id = refund_id or None
        self._ensure_tracked(order)
        order.paid_rub = _round2(max(0.0, order.paid_rub - refund_amount))
        if request.kind == "cancel":
            order.status = "cancelled"
            new_total = 0.0
        else:
            order.items = [item.model_copy(deep=True) for item in request.proposed_items]
            order.total_rub = request.new_total_rub
            new_total = request.new_total_rub
        order.remaining_rub = _round2(max(0.0, new_total - order.paid_rub))
        order.updated_at = utc_now_iso()
        # Резерв склада приводится к новому составу (отмена — освобождение).
        shortfall = self._adjust_reservation(order, request)
        details: dict[str, Any] = {
            "resolution_type": "no_payment" if refund_amount <= 0 else "refund",
            "refund_id": refund_id,
            "refund_status": refund_status,
            "amount_rub": refund_amount,
            "old_total_rub": request.old_total_rub,
            "new_total_rub": request.new_total_rub,
        }
        if shortfall:
            details["reservation_shortfall"] = shortfall
        if fallback_used:
            details["fallback_used"] = True
        result = self._finish(
            request, order, manager, note, details, notice_amount=refund_amount
        )
        await self._sync_ms_after_refund(request, order)
        return result

    def _future_reserve_expiry(self, order: Order) -> str:
        """Срок резерва заказа, если он ещё в будущем; иначе ближайший дедлайн.

        Дедлайн заказа мог протухнуть, пока заявка ждала апрува: резерв с
        прошедшим `expires_at` мгновенно считается «мёртвым» и не занимает
        остаток, поэтому новые строки получают ближайший дедлайн резерва.
        Выбранный fallback записывается в заказ: `_finish` персистит
        `reservation_expires_at`, и виджет/РОП видят живой срок, а не
        протухший.
        """
        expiry = order.reservation_expires_at
        if expiry is not None and expiry > utc_now_iso():
            return expiry
        fallback = next_reserve_expiry(
            datetime.now(UTC), self._cart._reserve_until_hour()  # noqa: SLF001
        )
        order.reservation_expires_at = fallback
        return fallback

    def _persist_reserve_expiry(self, order: Order) -> None:
        """Точечно записать `reservation_expires_at` заказа (без коммита).

        Ветки `_mark_failed` после `_future_reserve_expiry` мутируют срок в
        памяти, но денежная копия заказа устарела: `update_order` затёр бы
        деньги, записанные за время await. Пишем только срок, коммит — у
        вызывающего (вместе со строками резерва).
        """
        self._conn.execute(
            "UPDATE orders SET reservation_expires_at = ? WHERE order_id = ?",
            (order.reservation_expires_at, order.order_id),
        )

    def _restore_previous_reservation(
        self,
        order: Order,
        request: ChangeRequest,
        expires_at: str,
        inventory: Any,
    ) -> str:
        """Best-effort вернуть резерв к прежнему составу заявки.

        Вызывается, когда резерв НОВОГО состава не встал целиком: заказ не
        должен остаться совсем без резерва, иначе склад «освобождён» под
        чужую продажу. Позиции берутся из `request.old_items` — снимка на
        момент заявки, а не из уже мутированного `order.items`. Если и
        прежний состав не встаёт, остаётся только предупреждение: деньги
        уже исполнены, недостачу видно в аудите.

        Возвращает строку-итог для аудита, чтобы РОП отличал «прежний
        состав восстановлен» от «НЕ восстановлен» (иначе обе ситуации
        выглядели бы одинаковой недостачей).
        """
        positions = [
            (item.sku, int(item.length_mm or 0), int(item.pieces or 0))
            for item in request.old_items
            if item.kind == "lumber" and (item.pieces or 0) > 0
        ]
        if not positions:
            return "прежний состав не содержал пиломатериала — восстанавливать нечего"
        try:
            self._reservations.reserve(  # type: ignore[union-attr]
                order.order_id,
                order.session_id,
                positions,
                expires_at,
                inventory,
                commit=False,
            )
        except ReservationError as exc:
            _log.warning(
                "Резерв заявки %s не восстановлен к прежнему составу: %s",
                request.request_id,
                exc,
            )
            return f"прежний состав НЕ восстановлен: {exc}"
        return "прежний состав восстановлен"

    def _adjust_reservation(self, order: Order, request: ChangeRequest) -> list[str]:
        """Перестроить резерв склада под новый состав или освободить при отмене.

        Отмена — освобождение всех активных строк заказа. Изменение —
        сначала освобождаем прежние строки, затем best-effort резервируем
        новый состав ОДНИМ вызовом (атомарно по всем изменённым позициям:
        частичная вставка при нехватке на второй позиции «съела» бы остаток
        первого заказа). Срок — срок резерва заказа, иначе ближайший дедлайн
        резерва (11:00 МСК), тот же, что у claim. Нехватка остатка не валит
        уже возвращённые деньги, недостача честно пишется в детали аудита.
        Если новый состав не встал, прежний резерв восстанавливается
        best-effort: заказ не остаётся без брони.
        """
        if self._reservations is None:
            return []
        self._reservations.release(order.order_id, commit=False)
        shortfall: list[str] = []
        if request.kind != "cancel":
            inventory = self._cart._inventory  # noqa: SLF001 — общий порт остатков
            positions = [
                (item.sku, int(item.length_mm or 0), int(item.pieces or 0))
                for item in request.proposed_items
                if item.kind == "lumber" and (item.pieces or 0) > 0
            ]
            if positions:
                expires_at = self._future_reserve_expiry(order)
                try:
                    self._reservations.reserve(
                        order.order_id,
                        order.session_id,
                        positions,
                        expires_at,
                        inventory,
                        commit=False,
                    )
                except ReservationError as exc:
                    shortfall.append(str(exc))
                    restore_note = self._restore_previous_reservation(
                        order, request, expires_at, inventory
                    )
                    if restore_note:
                        shortfall.append(restore_note)
        if shortfall:
            _log.warning(
                "Резерв заявки %s неполный: %s", request.request_id, "; ".join(shortfall)
            )
        return shortfall

    async def _sync_ms_after_refund(
        self, request: ChangeRequest, order: Order
    ) -> None:
        """Синхронизировать изменение/отмену с МойСклад (best-effort).

        Ошибка МойСклад не отменяет возврат: платёж уже исполнен, а статус
        `failed` виден РОПу для ручной сверки.
        """
        if self._ms is None:
            return
        # `order` загружен до await'ов денежного пути: фоновая синхронизация
        # МС могла успеть записать ms-поля за это время. Берём свежую копию,
        # иначе guard `not order.ms_order_id` вышел бы молча, хотя заказ уже
        # в МС, и возврат/правка не доехали бы до склада.
        fresh = self._orders.get_order(order.order_id)
        if fresh is None:
            return
        order.ms_order_id = fresh.ms_order_id
        order.ms_order_name = fresh.ms_order_name
        order.ms_sync_status = fresh.ms_sync_status
        if not fresh.ms_order_id:
            return
        try:
            if request.kind == "cancel":
                await self._ms.delete_customer_order(fresh.ms_order_id)
            else:
                positions = [
                    MSOrderPosition(
                        article=f"{item.sku}-{item.length_mm}",
                        quantity=int(item.pieces or 0),
                        price_rub=item.line.unit_price,
                        reserve=int(item.pieces or 0),
                    )
                    for item in order.items
                    if item.kind == "lumber" and (item.pieces or 0) > 0
                ]
                await self._ms.update_customer_order(fresh.ms_order_id, positions)
        except Exception as exc:  # noqa: BLE001 — сбой МС не валит заявку
            _log.warning("МойСклад: заказ %s не обновлён: %s", order.order_id, exc)
            order.ms_sync_status = "failed"
            self._orders.update_ms_fields(
                order.order_id,
                ms_order_id=fresh.ms_order_id,
                ms_order_name=fresh.ms_order_name,
                ms_sync_status="failed",
                updated_at=utc_now_iso(),
            )
            return
        order.ms_sync_status = "synced"
        self._orders.update_ms_fields(
            order.order_id,
            ms_order_id=fresh.ms_order_id,
            ms_order_name=fresh.ms_order_name,
            ms_sync_status="synced",
            updated_at=utc_now_iso(),
        )

    async def _execute_extra_payment(
        self, request: ChangeRequest, order: Order, manager: str, note: str
    ) -> ChangeRequest:
        """Доплата через MCP create_payment; заказ остаётся оплаченным.

        Сверка перед созданием идёт в строгом режиме: если она упала, повтор
        `failed`-заявки остаётся `failed` без `create_payment` (исход
        неизвестен — слепое создание могло бы списать деньги дважды).
        """
        if self._mcp is None:
            raise HitlError(MCP_NOT_CONFIGURED_TEXT)
        amount = f"{request.delta_rub:.2f}"
        description = (
            f"Доплата к заказу {order.order_id[:8]}, заявка {request.request_id[:8]}"
        )
        try:
            existing = await self._mcp.find_existing_payment(
                description, amount, strict=True
            )
        except McpError:
            if request.status == "failed":
                return self._mark_failed(
                    request, manager, note, EXTRA_PAYMENT_LOOKUP_UNAVAILABLE_ERROR
                )
            existing = None
        if existing is not None:
            return await self._finish_extra_payment(
                request, order, manager, note, existing
            )
        # Резерв под увеличение делается ДО денежного вызова: если склада не
        # хватает, заявка честно `failed`, а доплата не создаётся (клиент не
        # платит за то, что магазин не зарезервировал).
        shortfall = self._adjust_reservation(order, request)
        if shortfall:
            self._restore_reservation(order)
            # _future_reserve_expiry мог сдвинуть срок резерва в памяти;
            # персистим его вместе с живыми строками резерва, иначе в БД
            # останется протухший срок при занятом складе. Точечный UPDATE:
            # устаревшая копия заказа не должна затирать деньги после await.
            self._persist_reserve_expiry(order)
            self._conn.commit()
            return self._mark_failed(
                request, manager, note, "резерв: " + "; ".join(shortfall)
            )
        self._conn.commit()
        try:
            receipt = self._build_extra_payment_receipt(order, request)
            payment = await self._mcp.create_payment(
                amount, description, receipt=receipt
            )
        except ReceiptValidationError as exc:
            self._restore_reservation(order)
            self._persist_reserve_expiry(order)
            self._conn.commit()
            return self._mark_failed(request, manager, note, f"чек доплаты: {exc}")
        except McpError as exc:
            self._restore_reservation(order)
            self._persist_reserve_expiry(order)
            self._conn.commit()
            return self._mark_failed(request, manager, note, str(exc))
        return await self._finish_extra_payment(request, order, manager, note, payment)

    def _build_extra_payment_receipt(
        self, order: Order, request: ChangeRequest
    ) -> dict[str, Any] | None:
        """Чек на сумму доплаты (None — если чеки выключены).

        Одна строка quantity=1 на сумму доплаты: 54-ФЗ требует, чтобы
        Σ(quantity×amount) совпала с суммой операции, а делить доплату по
        позициям нельзя — она не привязана к конкретному товару.
        """
        if not self._receipts_enabled:
            return None
        email, phone = self._receipt_contact(order)
        line = ReceiptLine(
            f"Доплата по заказу {order.order_id[:8]}", 1, request.delta_rub
        )
        return build_payment_receipt(
            [line],
            request.delta_rub,
            customer_email=email,
            customer_phone=phone,
            tax_system_code=self._tax_system_code,
        )

    def _restore_reservation(self, order: Order) -> None:
        """Вернуть резерв к прежнему составу заказа (best-effort откат).

        Вызывается, когда резерв под увеличение уже поставлен, но денежная
        операция не состоялась: освобождаем новый состав и заново ставим
        прежние позиции заказа, чтобы склад не остался «занятым» отменённой
        доплатой.
        """
        if self._reservations is None:
            return
        self._reservations.release(order.order_id, commit=False)
        inventory = self._cart._inventory  # noqa: SLF001 — общий порт остатков
        positions = [
            (item.sku, int(item.length_mm or 0), int(item.pieces or 0))
            for item in order.items
            if item.kind == "lumber" and (item.pieces or 0) > 0
        ]
        if not positions:
            return
        expires_at = self._future_reserve_expiry(order)
        try:
            self._reservations.reserve(
                order.order_id,
                order.session_id,
                positions,
                expires_at,
                inventory,
                commit=False,
            )
        except ReservationError as exc:
            _log.warning(
                "Резерв заказа %s не восстановлен после сбоя доплаты: %s",
                order.order_id,
                exc,
            )

    async def _finish_extra_payment(
        self,
        request: ChangeRequest,
        order: Order,
        manager: str,
        note: str,
        payment: Any,
    ) -> ChangeRequest:
        """Записать доплату (новую или найденную сверкой) и обновить заказ."""
        request.extra_payment_id = payment.id
        request.extra_confirmation_url = payment.confirmation_url
        request.extra_payment_status = payment.status or "pending"
        order.items = [item.model_copy(deep=True) for item in request.proposed_items]
        order.total_rub = request.new_total_rub
        order.updated_at = utc_now_iso()
        # Резерв приводится к новому составу для ОБЕИХ веток: новая доплата
        # резервировала прирост ДО денежного вызова, а найденный сверкой
        # платёж (повтор) — нет. Нехватка склада не валит уже зафиксированную
        # доплату, недостача пишется в детали аудита (как у возврата).
        shortfall = self._adjust_reservation(order, request)
        details = {
            "resolution_type": "extra_payment",
            "payment_id": payment.id,
            "payment_status": payment.status,
            "confirmation_url": payment.confirmation_url,
            "amount_rub": request.delta_rub,
            "old_total_rub": request.old_total_rub,
            "new_total_rub": request.new_total_rub,
        }
        if shortfall:
            details["reservation_shortfall"] = shortfall
        result = self._finish(request, order, manager, note, details)
        await self._sync_ms_after_refund(request, order)
        return result

    def _execute_no_payment(
        self, request: ChangeRequest, order: Order, manager: str, note: str
    ) -> ChangeRequest:
        """Изменение без денежной операции: только обновление заказа."""
        order.items = [item.model_copy(deep=True) for item in request.proposed_items]
        order.total_rub = request.new_total_rub
        order.updated_at = utc_now_iso()
        details = {
            "resolution_type": "no_payment",
            "old_total_rub": request.old_total_rub,
            "new_total_rub": request.new_total_rub,
        }
        return self._finish(request, order, manager, note, details)

    def _transition(self, request: ChangeRequest, to_status: HitlStatus) -> None:
        """CAS-переход статуса заявки; проигранная гонка — HitlConflict.

        `UPDATE … WHERE status = <текущий>` с проверкой `rowcount == 1`:
        параллельный апрув/отказ, успевший сменить статус, не будет
        перезаписан, а второй вызов получит понятный конфликт.
        """
        if not self._requests.transition(
            request.request_id, request.status, to_status, commit=False
        ):
            raise HitlConflict(NOT_PENDING_TEXT)
        request.status = to_status

    def _finish(
        self,
        request: ChangeRequest,
        order: Order,
        manager: str,
        note: str,
        details: dict[str, Any],
        *,
        notice_amount: float | None = None,
    ) -> ChangeRequest:
        """Успех: заявка `executed`, заказ и аудит — ОДНИМ коммитом.

        `notice_amount` — фактическая сумма возврата для текста клиенту
        (может быть меньше разницы заявки из-за потолка `paid_rub`).
        """
        self._transition(request, "executed")
        request.decided_by = manager
        request.manager_note = note
        request.last_error = None
        request.updated_at = utc_now_iso()
        self._orders.update_order(order, commit=False)
        self._requests.update(request, commit=False)
        self._audit.append(
            request.request_id,
            request.order_id,
            f"manager:{manager}",
            "executed",
            details,
            commit=False,
        )
        self._conn.commit()
        self._notify_client(request, order, notice_amount=notice_amount)
        return request

    def _mark_failed(
        self, request: ChangeRequest, manager: str, note: str, error: str
    ) -> ChangeRequest:
        """Сбой внешнего вызова: заявка `failed`, заказ не меняется."""
        self._transition(request, "failed")
        request.decided_by = manager
        request.manager_note = note
        request.last_error = error
        request.updated_at = utc_now_iso()
        self._requests.update(request, commit=False)
        self._audit.append(
            request.request_id,
            request.order_id,
            f"manager:{manager}",
            "execution_failed",
            {"error": error, "resolution_type": request.resolution_type},
            commit=False,
        )
        self._conn.commit()
        self._notify_client(request, None)
        return request

    async def _ensure_no_money_side_effect(self, request: ChangeRequest) -> None:
        """Перед отказом `failed`-заявки убедиться, что деньги не ушли.

        Возврат или доплата могли создаться на транспорте, хотя ответ
        потерялся. Найденная операция → `HitlConflict`: надо повторить
        утверждение (апрув), а не отклонять заявку. Недоступная сверка →
        `HitlConflict`: исход денежной операции неизвестен.
        """
        order = self._orders.get_order(request.order_id)
        if order is None:
            return
        if request.resolution_type == "refund":
            if not order.yookassa_payment_id:
                return
            refund_amount = min(abs(request.delta_rub), self._paid_amount(order))
            if refund_amount <= 0:
                return
            amount = f"{refund_amount:.2f}"
            try:
                existing = await self._find_existing_refund(
                    order.yookassa_payment_id, amount, request.request_id
                )
            except _RefundLookupUnavailable as exc:
                raise HitlConflict(REJECT_OUTCOME_UNKNOWN_TEXT) from exc
            except _RefundCancelled as exc:
                raise HitlConflict(REFUND_CANCELLED_ERROR) from exc
            if existing is not None:
                raise HitlConflict(REJECT_REFUND_CREATED_TEXT)
            return
        # resolution_type == "extra_payment"
        if self._mcp is None:
            return
        description = (
            f"Доплата к заказу {order.order_id[:8]}, заявка {request.request_id[:8]}"
        )
        amount = f"{request.delta_rub:.2f}"
        try:
            existing_payment = await self._mcp.find_existing_payment(
                description, amount, strict=True
            )
        except (McpError, RestError) as exc:
            raise HitlConflict(REJECT_OUTCOME_UNKNOWN_TEXT) from exc
        if existing_payment is not None:
            raise HitlConflict(REJECT_EXTRA_PAYMENT_CREATED_TEXT)

    async def reject_request(
        self, request_id: str, manager_name: str, manager_note: str = ""
    ) -> ChangeRequest:
        """Отклонить незакрытую заявку (`pending_approval` или `failed`).

        Берёт тот же лок заявки, что и апрув: отказ не может вклиниться в
        исполнение, пока идёт внешний вызов. Статус меняется CAS-переходом,
        поэтому проигравший гонку вызов получает `HitlConflict`, а не
        перезаписывает решение победителя. Заказ не меняется.
        """
        name = (manager_name or "").strip()
        if not name:
            raise HitlError(MANAGER_REQUIRED_TEXT)
        lock = self._lock(request_id)
        async with lock:
            request = self.get_request(request_id)
            if request.status not in ("pending_approval", "failed"):
                raise HitlConflict(REJECT_REQUIRES_PENDING_TEXT)
            if request.status == "failed" and request.resolution_type in (
                "refund",
                "extra_payment",
            ):
                # Провалившаяся заявка могла успеть провести деньги на
                # транспорте (ответ потерян): отказ без сверки оставил бы
                # возврат/доплату без заявки.
                await self._ensure_no_money_side_effect(request)
            self._transition(request, "rejected")
            request.decided_by = name
            request.manager_note = manager_note
            request.updated_at = utc_now_iso()
            self._requests.update(request, commit=False)
            self._audit.append(
                request.request_id,
                request.order_id,
                f"manager:{name}",
                "rejected",
                {"note": manager_note, "resolution_type": request.resolution_type},
                commit=False,
            )
            self._conn.commit()
        order = self._orders.get_order(request.order_id)
        if order is not None:
            self._notify_client(request, order)
        return request

    # --- уведомление клиента ----------------------------------------------

    def _notify_client(
        self,
        request: ChangeRequest,
        order: Order | None,
        *,
        notice_amount: float | None = None,
    ) -> None:
        """Положить клиенту в буфер уведомление по итогу решения менеджера.

        В историю диалога пишет только агентный цикл: он добавляет буфер в
        начало своего шага, поэтому уведомление не вклинится между assistant
        с `tool_calls` и его tool-ответами.
        """
        self._dialog.ensure_session(request.session_id)
        self._dialog.queue_notification(
            request.session_id, _client_message(request, order, notice_amount)
        )


def _client_message(
    request: ChangeRequest, order: Order | None, notice_amount: float | None = None
) -> str:
    """Текст уведомления клиенту по итогу решения менеджера.

    `notice_amount` — фактически возвращённая сумма; без неё (не денежный
    путь) используются суммы заявки.
    """
    short = request.order_id[:8]
    if request.status == "failed":
        return FAILED_NOTICE_TEXT.format(short=short)
    if request.status == "rejected":
        note = f" Комментарий менеджера: {request.manager_note}." if request.manager_note else ""
        return (
            f"Менеджер рассмотрел заявку по заказу {short} и отклонил её — "
            f"заказ остаётся без изменений.{note}"
        )
    refund_amount = (
        notice_amount if notice_amount is not None else abs(request.delta_rub)
    )
    if notice_amount == 0.0:
        # Нулевой возврат (оплаты не было): текст без «Возврат 0.00 руб».
        if request.kind == "cancel":
            return (
                f"Менеджер подтвердил отмену заказа {short}. "
                "Оплаты не было — возврат не требуется."
            )
        return (
            f"Менеджер подтвердил изменение заказа {short}. Оплаты не было — "
            f"возврат не требуется; новая сумма заказа — "
            f"{request.new_total_rub:.2f} руб."
        )
    if request.kind == "cancel":
        return (
            f"Менеджер подтвердил отмену заказа {short}. Возврат "
            f"{refund_amount:.2f} руб отправлен на исходный способ оплаты."
        )
    if request.resolution_type == "refund":
        return (
            f"Менеджер подтвердил изменение заказа {short}. Возврат "
            f"{refund_amount:.2f} руб отправлен на исходный способ оплаты; "
            f"новая сумма заказа — {request.new_total_rub:.2f} руб."
        )
    if request.resolution_type == "extra_payment":
        link = request.extra_confirmation_url or ""
        return (
            f"Менеджер подтвердил изменение заказа {short}. Нужна доплата "
            f"{request.delta_rub:.2f} руб: {link}"
        )
    return (
        f"Менеджер подтвердил изменение заказа {short}. Сумма заказа не изменилась — "
        f"{request.new_total_rub:.2f} руб."
    )
