"""Порты ядра и их SQLite-адаптеры.

Порты — Protocol-интерфейсы (остатки, заказы/корзина, база знаний, диалог),
адаптеры работают поверх stdlib sqlite3. Поиск по базе знаний — FTS5/BM25
с нормализацией и префиксами для русских словоформ.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from app.calculator import InvoiceLine
from app.db import utc_now_iso
from app.units import Unit

CartKind = Literal["lumber", "service", "piece"]
OrderStatus = Literal["created", "pending_payment", "paid", "cancelled"]
MessageRole = Literal["user", "assistant", "tool"]
HitlKind = Literal["modify", "cancel"]
HitlStatus = Literal["pending_approval", "rejected", "executed", "failed"]
ResolutionType = Literal["refund", "extra_payment", "no_payment"]

_TOKEN_RE = re.compile(r"[a-zа-я0-9]+")

_STOPWORDS = frozenset(
    {
        "и",
        "в",
        "на",
        "с",
        "по",
        "для",
        "что",
        "как",
        "из",
        "за",
        "под",
        "при",
        "а",
        "но",
        "ли",
        "бы",
        "же",
        "то",
        "не",
        "у",
        "о",
        "об",
        "от",
        "до",
        "без",
        "мне",
        "мой",
        "хочу",
        "можно",
        "пожалуйста",
        "это",
        "у вас",
        "вы",
    }
)


class CartItem(BaseModel):
    """Позиция корзины: вид, SKU, длина/штуки и готовая строка счёта.

    `parent_sku` — SKU доски, от которой посчитана услуга (для lumber/piece
    всегда None). Без него услуга не знает своих габаритов.
    """

    kind: CartKind
    sku: str
    parent_sku: str | None = None
    length_mm: int | None = None
    pieces: int | None = None
    line: InvoiceLine


class CartState(BaseModel):
    """Состояние корзины сессии: параметры расчёта и позиции."""

    session_id: str
    gap_mm: float = 5.0
    waste: float = 0.10
    orientation: str = "auto"
    lengths_mm: list[int] | None = None
    client_reason: str | None = None
    invoice_unit: Unit = Unit.PI
    payment_mode: str = "full"
    delivery_mode: str = "pickup"
    delivery_zone: str = ""
    items: list[CartItem] = Field(default_factory=list)


class Order(BaseModel):
    """Заказ: статус, сумма, комментарии, снимок позиций и данные платежа ЮKassa.

    `items` — снимок позиций корзины на момент создания заказа: заказ
    самодостаточен и не зависит от последующих правок корзины.
    """

    order_id: str
    session_id: str
    status: OrderStatus
    total_rub: float
    full_comment: str = ""
    description_short: str = ""
    yookassa_payment_id: str | None = None
    confirmation_url: str | None = None
    payment_status: str | None = None
    items: list[CartItem] = Field(default_factory=list)
    tenant_id: str = "lumber"
    payment_mode: str = "full"
    deposit_rub: float = 0.0
    paid_rub: float = 0.0
    remaining_rub: float = 0.0
    delivery_mode: str = "pickup"
    delivery_zone: str = ""
    delivery_estimate_rub: float = 0.0
    ms_order_id: str | None = None
    ms_order_name: str | None = None
    ms_sync_status: str = "not_configured"
    reservation_expires_at: str | None = None
    created_at: str
    updated_at: str


class Message(BaseModel):
    """Сообщение диалога: роль, текст и (для tool) вызовы инструментов."""

    role: MessageRole
    content: str = ""
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


class ChangeRequest(BaseModel):
    """Заявка на изменение оплаченного заказа с решением менеджера.

    `old_items` — снимок позиций заказа на момент заявки, `proposed_items` —
    позиции после правки (для отмены — пусто). `delta_rub` — разница
    `new_total_rub - old_total_rub` (для отмены — минус вся сумма заказа).
    Денежные операции выполняются только при апруве менеджера.
    """

    request_id: str
    order_id: str
    session_id: str
    kind: HitlKind
    status: HitlStatus
    reason: str = ""
    old_items: list[CartItem] = Field(default_factory=list)
    proposed_items: list[CartItem] = Field(default_factory=list)
    old_total_rub: float = 0.0
    new_total_rub: float = 0.0
    delta_rub: float = 0.0
    resolution_type: ResolutionType | None = None
    yookassa_refund_id: str | None = None
    extra_payment_id: str | None = None
    extra_confirmation_url: str | None = None
    extra_payment_status: str | None = None
    decided_by: str | None = None
    manager_note: str | None = None
    last_error: str | None = None
    created_at: str
    updated_at: str


class AuditEntry(BaseModel):
    """Запись аудит-лога решений по заявкам (кто, что и когда сделал)."""

    id: int
    ts: str
    request_id: str
    order_id: str
    actor: str
    action: str
    details: dict[str, Any] = Field(default_factory=dict)


class KbArticle(BaseModel):
    """Статья базы знаний с оценкой релевантности (больше — релевантнее)."""

    doc_id: str
    title: str
    body: str
    score: float = 0.0


class Reminder(BaseModel):
    """Отправленное клиенту напоминание об оплате заказа."""

    id: int
    order_id: str
    session_id: str
    sent_at: str
    message: str


class Digest(BaseModel):
    """Сохранённая утренняя сводка: время, данные и готовый текст."""

    id: int
    ts: str
    payload: dict[str, Any] = Field(default_factory=dict)
    summary_text: str


@dataclass(frozen=True)
class Escalation:
    """Заявка на связь с менеджером, созданная агентом или клиентом.

    Хранит причину передачи, краткую сводку диалога и контакт клиента
    (только для менеджера; в tool-result контакт не возвращается). `status`
    — `open` или `resolved`; `resolved_at` заполняется при закрытии.
    """

    escalation_id: str
    tenant_id: str
    session_id: str
    reason: str
    summary: str = ""
    client_contact: str = ""
    status: str = "open"
    created_at: str = ""
    resolved_at: str | None = None
    resolution_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Плоское представление для JSON-ответов HTTP-слоя."""
        return {
            "escalation_id": self.escalation_id,
            "tenant_id": self.tenant_id,
            "session_id": self.session_id,
            "reason": self.reason,
            "summary": self.summary,
            "client_contact": self.client_contact,
            "status": self.status,
            "created_at": self.created_at,
            "resolved_at": self.resolved_at,
            "resolution_note": self.resolution_note,
        }


class InventoryPort(Protocol):
    """Остатки пиломатериалов по (SKU, длина)."""

    def stock(self, sku: str, length_mm: int) -> int:
        """Остаток в штуках; 0, если записи нет."""
        ...

    def stock_by_sku(self, sku: str) -> dict[int, int]:
        """Остатки по всем длинам позиции: {длина: штуки}."""
        ...


class OrderPort(Protocol):
    """Корзина и заказы сессии."""

    def get_cart(self, session_id: str) -> CartState | None:
        """Корзина сессии или None, если её нет."""
        ...

    def save_cart(self, state: CartState) -> None:
        """Сохранить корзину: upsert заголовка и полная замена позиций."""
        ...

    def delete_cart(self, session_id: str) -> None:
        """Удалить корзину и её позиции."""
        ...

    def create_order(self, order: Order, commit: bool = True) -> None:
        """Создать заказ; commit=False — для атомарных составных операций."""
        ...

    def get_order(self, order_id: str) -> Order | None:
        """Заказ по идентификатору или None."""
        ...

    def update_order(self, order: Order, commit: bool = True) -> None:
        """Обновить заказ целиком; commit=False — для атомарных составных операций."""
        ...

    def list_orders(self, session_id: str | None = None) -> list[Order]:
        """Заказы (новые первыми), опционально только по сессии."""
        ...

    def latest_for_cart(
        self, session_id: str, cart_updated_at: str, total_rub: float
    ) -> Order | None:
        """Последний заказ сессии для ЭТОЙ версии корзины или None.

        Версия корзины — `carts.updated_at`: заказ считается созданным по
        текущей версии, если `created_at` строго позже неё (ISO-строки
        сравниваются лексикографически) и сумма совпадает с текущим итогом.
        """
        ...


class KnowledgePort(Protocol):
    """Поиск по базе знаний."""

    def search(self, query: str, limit: int = 3) -> list[KbArticle]:
        """Найти статьи по запросу, отсортированные по релевантности."""
        ...

    def titles(self) -> list[tuple[str, str]]:
        """Список (doc_id, title) всех статей."""
        ...


class DialogStore(Protocol):
    """Хранилище сессий и сообщений диалога.

    Уведомления фоновых процессов (воркер автономности, HITL) не пишутся в
    историю напрямую: они кладутся в буфер `queue_notification`, а агентный
    цикл добавляет их в историю в начале своего шага. Иначе уведомление
    вклинилось бы между assistant с `tool_calls` и его tool-ответами и
    сломало бы порядок сообщений для провайдера LLM.
    """

    def ensure_session(
        self,
        session_id: str,
        role: str = "client",
        channel: str = "widget",
        tenant_id: str = "lumber",
    ) -> None:
        """Создать сессию, если её нет (INSERT OR IGNORE)."""
        ...

    def get_session_tenant(self, session_id: str) -> str:
        """Тенант сессии или `lumber`, если сессии нет."""
        ...

    def append_message(self, session_id: str, message: Message) -> None:
        """Добавить сообщение в историю сессии."""
        ...

    def history(self, session_id: str) -> list[Message]:
        """История сессии в порядке добавления."""
        ...

    def queue_notification(self, session_id: str, text: str) -> None:
        """Положить уведомление в буфер сессии (в историю не пишет)."""
        ...

    def peek_notifications(self, session_id: str) -> list[dict[str, Any]]:
        """Прочитать уведомления сессии, НЕ удаляя их, в порядке добавления.

        Возвращает `[{"id": int, "text": str}]`. Дренит буфер только агентный
        цикл: ему принадлежит инвариант порядка `tool_calls` → `tool`.
        """
        ...

    def drain_notifications(self, session_id: str) -> list[str]:
        """Забрать и удалить уведомления сессии в порядке добавления."""
        ...

    def set_contact(self, session_id: str, name: str, contact: str) -> None:
        """Записать контакт клиента сессии (имя и способ связи)."""
        ...

    def get_contact(self, session_id: str) -> tuple[str, str] | None:
        """Контакт клиента `(имя, связь)` или None, если сессии нет."""
        ...


class ReminderPort(Protocol):
    """Журнал напоминаний об оплате (одно напоминание на заказ)."""

    def was_reminded(self, order_id: str) -> bool:
        """По заказу уже отправлялось напоминание."""
        ...

    def add(self, order_id: str, session_id: str, message: str) -> Reminder | None:
        """Записать напоминание; None — по заказу оно уже было (UNIQUE)."""
        ...

    def list(self, limit: int = 100) -> list[Reminder]:
        """Последние напоминания (новые первыми)."""
        ...


class DigestPort(Protocol):
    """Хранилище утренних сводок."""

    def save(self, payload: dict[str, Any], summary_text: str) -> Digest:
        """Сохранить сводку и вернуть её с идентификатором."""
        ...

    def latest(self) -> Digest | None:
        """Последняя сохранённая сводка или None."""
        ...

    def list(self, limit: int = 20) -> list[Digest]:
        """Последние сводки (новые первыми)."""
        ...


class SqliteInventoryAdapter:
    """Остатки из таблицы inventory."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def stock(self, sku: str, length_mm: int) -> int:
        row = self._conn.execute(
            "SELECT stock_qty FROM inventory WHERE sku = ? AND length_mm = ?",
            (sku, length_mm),
        ).fetchone()
        return int(row["stock_qty"]) if row is not None else 0

    def stock_by_sku(self, sku: str) -> dict[int, int]:
        rows = self._conn.execute(
            "SELECT length_mm, stock_qty FROM inventory WHERE sku = ? ORDER BY length_mm",
            (sku,),
        ).fetchall()
        return {int(row["length_mm"]): int(row["stock_qty"]) for row in rows}


class ReservationError(ValueError):
    """Не хватает остатка для резерва (атомарно ничего не вставлено)."""


class SqliteReservationAdapter:
    """Резервы склада с TTL: активные строки по заказу и позициям.

    `reserve` атомарен: сначала проверяются ВСЕ позиции с учётом чужих
    активных резервов, и только потом вставляются строки. Иначе частичная
    вставка при нехватке на второй позиции «съела» бы остаток первого
    заказа. Коммит управляется вызывающим (`commit=False` — в одной
    транзакции с claim-заказом).
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def reserve(
        self,
        order_id: str,
        session_id: str,
        lumber_items: list[tuple[str, int, int]],
        expires_at: str,
        inventory: InventoryPort,
        *,
        commit: bool = True,
    ) -> None:
        """Зарезервировать позиции `(sku, length_mm, pieces)` или ReservationError."""
        now = utc_now_iso()
        plan: list[tuple[str, int, int]] = []
        for sku, length_mm, pieces in lumber_items:
            if pieces <= 0:
                continue
            available = inventory.stock(sku, length_mm) - self._reserved_by_others(
                sku, length_mm, order_id, now_iso=now
            )
            if pieces > available:
                raise ReservationError(
                    f"не хватает остатка для резерва: {sku} {length_mm} мм — "
                    f"нужно {pieces}, доступно {max(available, 0)}"
                )
            plan.append((sku, length_mm, pieces))
        for sku, length_mm, pieces in plan:
            self._conn.execute(
                "INSERT INTO stock_reservations "
                "(order_id, session_id, sku, length_mm, pieces, status, "
                "created_at, expires_at) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
                (order_id, session_id, sku, length_mm, pieces, now, expires_at),
            )
        if commit:
            self._conn.commit()

    def _reserved_by_others(
        self,
        sku: str,
        length_mm: int,
        order_id: str,
        *,
        now_iso: str | None = None,
    ) -> int:
        """Сумма свежих активных резервов позиции другими заказами.

        Резерв с `expires_at <= now` (просроченный TTL) остатком не занимает:
        помечать такие строки expired обязана фоновая уборка, но чтение
        остатка свежесть проверяет само — иначе «мёртвый» резерв заблокировал
        бы продажу до следующего тика.
        """
        if now_iso is None:
            now_iso = utc_now_iso()
        row = self._conn.execute(
            "SELECT COALESCE(SUM(pieces), 0) AS total FROM stock_reservations "
            "WHERE sku = ? AND length_mm = ? AND status = 'active' "
            "AND expires_at > ? AND order_id != ?",
            (sku, length_mm, now_iso, order_id),
        ).fetchone()
        return int(row["total"]) if row is not None else 0

    def release(self, order_id: str, *, commit: bool = True) -> None:
        """Освободить активные резервы заказа."""
        self._conn.execute(
            "UPDATE stock_reservations SET status = 'released' "
            "WHERE order_id = ? AND status = 'active'",
            (order_id,),
        )
        if commit:
            self._conn.commit()

    def expire_stale(self, now_iso: str, *, commit: bool = True) -> int:
        """Пометить истёкшие активные резервы (`expires_at <= now`); вернуть число."""
        cursor = self._conn.execute(
            "UPDATE stock_reservations SET status = 'expired' "
            "WHERE status = 'active' AND expires_at <= ?",
            (now_iso,),
        )
        if commit:
            self._conn.commit()
        return int(cursor.rowcount)

    def active_pieces(
        self, sku: str, length_mm: int, *, now_iso: str | None = None
    ) -> int:
        """Свежие активные штуки по позиции (все заказы).

        Просроченные по TTL строки не учитываются, пока их не пометила
        фоновая уборка: остаток считается по фактической свежести.
        """
        if now_iso is None:
            now_iso = utc_now_iso()
        row = self._conn.execute(
            "SELECT COALESCE(SUM(pieces), 0) AS total FROM stock_reservations "
            "WHERE sku = ? AND length_mm = ? AND status = 'active' "
            "AND expires_at > ?",
            (sku, length_mm, now_iso),
        ).fetchone()
        return int(row["total"]) if row is not None else 0

    def list_active(
        self, limit: int = 100, *, now_iso: str | None = None
    ) -> list[dict[str, Any]]:
        """Свежие активные резервы (новые первыми) как словари."""
        if now_iso is None:
            now_iso = utc_now_iso()
        rows = self._conn.execute(
            "SELECT * FROM stock_reservations WHERE status = 'active' "
            "AND expires_at > ? ORDER BY id DESC LIMIT ?",
            (now_iso, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def active_for_order(
        self, order_id: str, *, now_iso: str | None = None
    ) -> list[dict[str, Any]]:
        """Свежие активные резервы конкретного заказа."""
        if now_iso is None:
            now_iso = utc_now_iso()
        rows = self._conn.execute(
            "SELECT * FROM stock_reservations WHERE order_id = ? AND status = 'active' "
            "AND expires_at > ? ORDER BY id",
            (order_id, now_iso),
        ).fetchall()
        return [dict(row) for row in rows]


class MoySkladInventoryAdapter:
    """Остатки из МойСклад (кэш) с fallback на локальный SQLite-адаптер.

    `InventoryPort` синхронный, а клиент МойСклад асинхронный: `refresh`
    тянет отчёт остатков целиком и обновляет кэш `{article: stock}`.
    `stock`/`stock_by_sku` читают кэш без IO; промах или пустой кэш уходят
    в fallback (локальный склад). Кэш не требует блокировок: один event-loop.

    В кэш попадает физический остаток (`stock`), а не доступный
    (`quantity = stock − reserve`): доступный остаток считает корзина,
    вычитая собственные активные резервы (`available_stock`). Иначе резерв
    одного и того же заказа вычитался бы дважды — в отчёте МойСклад и в
    локальном адаптере резервов — и позиция выглядела бы распроданной.
    """

    def __init__(self, ms: Any, fallback: InventoryPort) -> None:
        self._ms = ms
        self._fallback = fallback
        self._cache: dict[str, int] = {}

    async def refresh(self) -> None:
        """Обновить кэш из отчёта остатков МойСклад (сеть — на вызывающем).

        Берётся `stock`; если провайдер его не прислал — `quantity` как
        запасной вариант (лучше приблизительная цифра, чем промах кэша).
        """
        report = await self._ms.stock_report()
        cache: dict[str, int] = {}
        for article, row in report.items():
            if not isinstance(row, dict):
                continue
            raw = row.get("stock")
            if raw is None:
                # `quantity` = stock − reserve: кэшировать его нельзя, иначе
                # локальные резервы вычтутся второй раз. Пропуск артикула
                # уводит его в локальный fallback — это честнее, чем
                # показывать распроданную позицию.
                if float(row.get("reserve") or 0):
                    continue
                raw = row.get("quantity")
            cache[article] = int(float(raw or 0))
        self._cache = cache

    def stock(self, sku: str, length_mm: int) -> int:
        key = f"{sku}-{length_mm}"
        if key in self._cache:
            return self._cache[key]
        return self._fallback.stock(sku, length_mm)

    def stock_by_sku(self, sku: str) -> dict[int, int]:
        prefix = f"{sku}-"
        found: dict[int, int] = {}
        for article, qty in self._cache.items():
            if article.startswith(prefix):
                suffix = article[len(prefix) :]
                if suffix.isdigit():
                    found[int(suffix)] = qty
        if found:
            return found
        return self._fallback.stock_by_sku(sku)


def _cart_item_to_row(session_id: str, item: CartItem) -> tuple[Any, ...]:
    """Плоская строка cart_items из позиции корзины."""
    line = item.line
    return (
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
    )


def _row_to_cart_item(row: sqlite3.Row) -> CartItem:
    """Позиция корзины из строки cart_items."""
    line = InvoiceLine(
        quantity=float(row["quantity"]),
        unit=Unit(row["unit"]),
        unit_price=float(row["unit_price"]),
        amount=float(row["amount"]),
        canonical_amount=float(row["canonical_amount"]),
        description=str(row["description"]),
    )
    return CartItem(
        kind=row["kind"],
        sku=row["sku"],
        parent_sku=row["parent_sku"],
        length_mm=row["length_mm"],
        pieces=row["pieces"],
        line=line,
    )


def _items_to_json(items: list[CartItem]) -> str:
    """Снимок позиций заказа в JSON (единица измерения — строкой)."""
    return json.dumps(
        [item.model_dump(mode="json") for item in items], ensure_ascii=False
    )


def _items_from_json(raw: str | None) -> list[CartItem]:
    """Позиции заказа из JSON-снимка; пусто/битый снимок — пустой список."""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [CartItem.model_validate(entry) for entry in data]


def _row_to_order(row: sqlite3.Row) -> Order:
    """Заказ из строки orders."""
    return Order(
        order_id=row["order_id"],
        session_id=row["session_id"],
        status=row["status"],
        total_rub=float(row["total_rub"]),
        full_comment=row["full_comment"],
        description_short=row["description_short"],
        yookassa_payment_id=row["yookassa_payment_id"],
        confirmation_url=row["confirmation_url"],
        payment_status=row["payment_status"],
        items=_items_from_json(row["items_json"]),
        tenant_id=str(row["tenant_id"]),
        payment_mode=str(row["payment_mode"]),
        deposit_rub=float(row["deposit_rub"]),
        paid_rub=float(row["paid_rub"]),
        remaining_rub=float(row["remaining_rub"]),
        delivery_mode=str(row["delivery_mode"]),
        delivery_zone=str(row["delivery_zone"]),
        delivery_estimate_rub=float(row["delivery_estimate_rub"]),
        ms_order_id=row["ms_order_id"],
        ms_order_name=row["ms_order_name"],
        ms_sync_status=str(row["ms_sync_status"]),
        reservation_expires_at=row["reservation_expires_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class SqliteOrderAdapter:
    """Корзина и заказы в SQLite."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def get_cart(self, session_id: str) -> CartState | None:
        row = self._conn.execute(
            "SELECT * FROM carts WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            return None
        item_rows = self._conn.execute(
            "SELECT * FROM cart_items WHERE session_id = ? ORDER BY id", (session_id,)
        ).fetchall()
        lengths_raw = row["lengths_json"]
        lengths_mm = json.loads(lengths_raw) if lengths_raw else None
        return CartState(
            session_id=row["session_id"],
            gap_mm=float(row["gap_mm"]),
            waste=float(row["waste"]),
            orientation=row["orientation"],
            lengths_mm=lengths_mm,
            client_reason=row["client_reason"],
            invoice_unit=Unit(row["invoice_unit"]),
            payment_mode=str(row["payment_mode"]),
            delivery_mode=str(row["delivery_mode"]),
            delivery_zone=str(row["delivery_zone"]),
            items=[_row_to_cart_item(item_row) for item_row in item_rows],
        )

    def save_cart(self, state: CartState) -> None:
        lengths_json = json.dumps(state.lengths_mm) if state.lengths_mm is not None else None
        self._conn.execute(
            """
            INSERT INTO carts (
                session_id, gap_mm, waste, orientation, lengths_json,
                client_reason, invoice_unit, payment_mode, delivery_mode,
                delivery_zone, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                gap_mm = excluded.gap_mm,
                waste = excluded.waste,
                orientation = excluded.orientation,
                lengths_json = excluded.lengths_json,
                client_reason = excluded.client_reason,
                invoice_unit = excluded.invoice_unit,
                payment_mode = excluded.payment_mode,
                delivery_mode = excluded.delivery_mode,
                delivery_zone = excluded.delivery_zone,
                updated_at = excluded.updated_at
            """,
            (
                state.session_id,
                state.gap_mm,
                state.waste,
                state.orientation,
                lengths_json,
                state.client_reason,
                str(state.invoice_unit),
                state.payment_mode,
                state.delivery_mode,
                state.delivery_zone,
                utc_now_iso(),
            ),
        )
        self._conn.execute("DELETE FROM cart_items WHERE session_id = ?", (state.session_id,))
        self._conn.executemany(
            """
            INSERT INTO cart_items (
                session_id, kind, sku, parent_sku, length_mm, pieces, quantity, unit,
                unit_price, amount, canonical_amount, description
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [_cart_item_to_row(state.session_id, item) for item in state.items],
        )
        self._conn.commit()

    def delete_cart(self, session_id: str) -> None:
        self._conn.execute("DELETE FROM cart_items WHERE session_id = ?", (session_id,))
        self._conn.execute("DELETE FROM carts WHERE session_id = ?", (session_id,))
        self._conn.commit()

    def create_order(self, order: Order, commit: bool = True) -> None:
        self._conn.execute(
            """
            INSERT INTO orders (
                order_id, session_id, status, total_rub, full_comment,
                description_short, yookassa_payment_id, confirmation_url,
                payment_status, items_json, tenant_id, payment_mode, deposit_rub,
                paid_rub, remaining_rub, delivery_mode, delivery_zone,
                delivery_estimate_rub, ms_order_id, ms_order_name, ms_sync_status,
                reservation_expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order.order_id,
                order.session_id,
                order.status,
                order.total_rub,
                order.full_comment,
                order.description_short,
                order.yookassa_payment_id,
                order.confirmation_url,
                order.payment_status,
                _items_to_json(order.items),
                order.tenant_id,
                order.payment_mode,
                order.deposit_rub,
                order.paid_rub,
                order.remaining_rub,
                order.delivery_mode,
                order.delivery_zone,
                order.delivery_estimate_rub,
                order.ms_order_id,
                order.ms_order_name,
                order.ms_sync_status,
                order.reservation_expires_at,
                order.created_at,
                order.updated_at,
            ),
        )
        if commit:
            self._conn.commit()

    def get_order(self, order_id: str) -> Order | None:
        row = self._conn.execute(
            "SELECT * FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        return _row_to_order(row) if row is not None else None

    def update_order(self, order: Order, commit: bool = True) -> None:
        """Обновить денежный/статусный срез заказа, НЕ трогая ms-колонки.

        `ms_order_id`/`ms_order_name`/`ms_sync_status` пишет только
        `update_ms_fields`: денежный путь не трогает ms (симметрично тому,
        как ms-путь не трогает деньги). Иначе `update_order` устаревшей
        in-memory копией откатил бы результат фоновой синхронизации.
        """
        self._conn.execute(
            """
            UPDATE orders SET
                session_id = ?, status = ?, total_rub = ?, full_comment = ?,
                description_short = ?, yookassa_payment_id = ?,
                confirmation_url = ?, payment_status = ?, items_json = ?,
                tenant_id = ?, payment_mode = ?, deposit_rub = ?, paid_rub = ?,
                remaining_rub = ?, delivery_mode = ?, delivery_zone = ?,
                delivery_estimate_rub = ?, reservation_expires_at = ?,
                created_at = ?, updated_at = ?
            WHERE order_id = ?
            """,
            (
                order.session_id,
                order.status,
                order.total_rub,
                order.full_comment,
                order.description_short,
                order.yookassa_payment_id,
                order.confirmation_url,
                order.payment_status,
                _items_to_json(order.items),
                order.tenant_id,
                order.payment_mode,
                order.deposit_rub,
                order.paid_rub,
                order.remaining_rub,
                order.delivery_mode,
                order.delivery_zone,
                order.delivery_estimate_rub,
                order.reservation_expires_at,
                order.created_at,
                order.updated_at,
                order.order_id,
            ),
        )
        if commit:
            self._conn.commit()

    def update_ms_fields(
        self,
        order_id: str,
        *,
        ms_order_id: str | None,
        ms_order_name: str | None,
        ms_sync_status: str,
        updated_at: str,
        commit: bool = True,
    ) -> None:
        """Обновить ТОЛЬКО поля синхронизации МойСклад.

        После фонового `await` МС in-memory копия заказа устаревает: воркер
        мог за это время перевести заказ в `paid`/`cancelled` и записать
        деньги. Запись всех колонок (`update_order`) затёрла бы эти статусы
        и суммы. Этот апдейт трогает лишь ms-поля и `updated_at`, поэтому
        результат МС-синхронизации не конфликтует с денежным путём.

        `commit=False` — чтобы записать ms-поля в общей транзакции вызывающего
        (например, вместе с `update_order` в `_finish_order`).
        """
        self._conn.execute(
            "UPDATE orders SET ms_order_id = ?, ms_order_name = ?, "
            "ms_sync_status = ?, updated_at = ? WHERE order_id = ?",
            (ms_order_id, ms_order_name, ms_sync_status, updated_at, order_id),
        )
        if commit:
            self._conn.commit()

    def list_orders(self, session_id: str | None = None) -> list[Order]:
        if session_id is None:
            rows = self._conn.execute(
                "SELECT * FROM orders ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE session_id = ? "
                "ORDER BY created_at DESC, rowid DESC",
                (session_id,),
            ).fetchall()
        return [_row_to_order(row) for row in rows]

    def latest_for_cart(
        self, session_id: str, cart_updated_at: str, total_rub: float
    ) -> Order | None:
        row = self._conn.execute(
            "SELECT * FROM orders WHERE session_id = ? AND created_at > ? "
            "AND abs(total_rub - ?) < 0.005 "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (session_id, cart_updated_at, total_rub),
        ).fetchone()
        return _row_to_order(row) if row is not None else None


def _row_to_change_request(row: sqlite3.Row) -> ChangeRequest:
    """Заявка на изменение заказа из строки order_change_requests."""
    return ChangeRequest(
        request_id=row["request_id"],
        order_id=row["order_id"],
        session_id=row["session_id"],
        kind=row["kind"],
        status=row["status"],
        reason=row["reason"],
        old_items=_items_from_json(row["old_items_json"]),
        proposed_items=_items_from_json(row["proposed_items_json"]),
        old_total_rub=float(row["old_total_rub"]),
        new_total_rub=float(row["new_total_rub"]),
        delta_rub=float(row["delta_rub"]),
        resolution_type=row["resolution_type"],
        yookassa_refund_id=row["yookassa_refund_id"],
        extra_payment_id=row["extra_payment_id"],
        extra_confirmation_url=row["extra_confirmation_url"],
        extra_payment_status=row["extra_payment_status"],
        decided_by=row["decided_by"],
        manager_note=row["manager_note"],
        last_error=row["last_error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class SqliteChangeRequestAdapter:
    """Заявки на изменение оплаченных заказов в SQLite."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def create(self, request: ChangeRequest, commit: bool = True) -> None:
        """Вставить заявку; commit=False — для атомарных составных операций."""
        self._conn.execute(
            """
            INSERT INTO order_change_requests (
                request_id, order_id, session_id, kind, status, reason,
                old_items_json, proposed_items_json, old_total_rub, new_total_rub,
                delta_rub, resolution_type, yookassa_refund_id, extra_payment_id,
                extra_confirmation_url, extra_payment_status, decided_by,
                manager_note, last_error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request.request_id,
                request.order_id,
                request.session_id,
                request.kind,
                request.status,
                request.reason,
                _items_to_json(request.old_items),
                _items_to_json(request.proposed_items),
                request.old_total_rub,
                request.new_total_rub,
                request.delta_rub,
                request.resolution_type,
                request.yookassa_refund_id,
                request.extra_payment_id,
                request.extra_confirmation_url,
                request.extra_payment_status,
                request.decided_by,
                request.manager_note,
                request.last_error,
                request.created_at,
                request.updated_at,
            ),
        )
        if commit:
            self._conn.commit()

    def get(self, request_id: str) -> ChangeRequest | None:
        """Заявка по идентификатору или None."""
        row = self._conn.execute(
            "SELECT * FROM order_change_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        return _row_to_change_request(row) if row is not None else None

    def update(self, request: ChangeRequest, commit: bool = True) -> None:
        """Обновить заявку целиком; commit=False — для атомарных операций."""
        self._conn.execute(
            """
            UPDATE order_change_requests SET
                order_id = ?, session_id = ?, kind = ?, status = ?, reason = ?,
                old_items_json = ?, proposed_items_json = ?, old_total_rub = ?,
                new_total_rub = ?, delta_rub = ?, resolution_type = ?,
                yookassa_refund_id = ?, extra_payment_id = ?,
                extra_confirmation_url = ?, extra_payment_status = ?,
                decided_by = ?, manager_note = ?,
                last_error = ?, created_at = ?, updated_at = ?
            WHERE request_id = ?
            """,
            (
                request.order_id,
                request.session_id,
                request.kind,
                request.status,
                request.reason,
                _items_to_json(request.old_items),
                _items_to_json(request.proposed_items),
                request.old_total_rub,
                request.new_total_rub,
                request.delta_rub,
                request.resolution_type,
                request.yookassa_refund_id,
                request.extra_payment_id,
                request.extra_confirmation_url,
                request.extra_payment_status,
                request.decided_by,
                request.manager_note,
                request.last_error,
                request.created_at,
                request.updated_at,
                request.request_id,
            ),
        )
        if commit:
            self._conn.commit()

    def list_pending(self) -> list[ChangeRequest]:
        """Открытые заявки (`pending_approval`), новые первыми."""
        rows = self._conn.execute(
            "SELECT * FROM order_change_requests WHERE status = 'pending_approval' "
            "ORDER BY created_at DESC, rowid DESC"
        ).fetchall()
        return [_row_to_change_request(row) for row in rows]

    def list_open(self) -> list[ChangeRequest]:
        """Незакрытые заявки (`pending_approval` и `failed`), новые первыми.

        `failed` — тоже открытая заявка: её можно повторить апрувом, поэтому
        новая заявка по тому же заказу создала бы второй денежный путь.
        """
        rows = self._conn.execute(
            "SELECT * FROM order_change_requests "
            "WHERE status IN ('pending_approval', 'failed') "
            "ORDER BY created_at DESC, rowid DESC"
        ).fetchall()
        return [_row_to_change_request(row) for row in rows]

    def transition(
        self,
        request_id: str,
        from_status: HitlStatus,
        to_status: HitlStatus,
        *,
        commit: bool = True,
    ) -> bool:
        """CAS-переход статуса: True, если строка была именно в `from_status`.

        `UPDATE … WHERE request_id = ? AND status = ?` с проверкой
        `rowcount == 1` — второй параллельный переход видит 0 строк и не
        перезаписывает решение первого.
        """
        cursor = self._conn.execute(
            "UPDATE order_change_requests SET status = ?, updated_at = ? "
            "WHERE request_id = ? AND status = ?",
            (to_status, utc_now_iso(), request_id, from_status),
        )
        if commit:
            self._conn.commit()
        return cursor.rowcount == 1

    def list_extra_payments_pending(self) -> list[ChangeRequest]:
        """Исполненные заявки с доплатой, статус которой ещё не подтверждён."""
        rows = self._conn.execute(
            "SELECT * FROM order_change_requests "
            "WHERE status = 'executed' AND extra_payment_id IS NOT NULL "
            "AND (extra_payment_status IS NULL OR extra_payment_status = 'pending') "
            "ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
        return [_row_to_change_request(row) for row in rows]

    def has_executed_extra_payment(self, order_id: str) -> bool:
        """По заказу есть исполненная заявка с доплатой (деньги уже списаны)."""
        row = self._conn.execute(
            "SELECT 1 FROM order_change_requests WHERE order_id = ? "
            "AND status = 'executed' AND extra_payment_id IS NOT NULL LIMIT 1",
            (order_id,),
        ).fetchone()
        return row is not None

    def list_for_session(
        self, session_id: str | None = None
    ) -> list[ChangeRequest]:
        """Заявки (новые первыми), опционально только по сессии."""
        if session_id is None:
            rows = self._conn.execute(
                "SELECT * FROM order_change_requests "
                "ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM order_change_requests WHERE session_id = ? "
                "ORDER BY created_at DESC, rowid DESC",
                (session_id,),
            ).fetchall()
        return [_row_to_change_request(row) for row in rows]

    def list_all(self, tenant_id: str | None = None) -> list[ChangeRequest]:
        """Все заявки, новые первыми; при `tenant_id` — только этого магазина.

        Tenant заявки определяется её заказом (`orders.tenant_id`): так
        панель одного магазина не показывает заявки соседнего.
        """
        if tenant_id is None:
            return self.list_for_session()
        rows = self._conn.execute(
            "SELECT r.* FROM order_change_requests r "
            "JOIN orders o ON o.order_id = r.order_id "
            "WHERE o.tenant_id = ? "
            "ORDER BY r.created_at DESC, r.rowid DESC",
            (tenant_id,),
        ).fetchall()
        return [_row_to_change_request(row) for row in rows]


class SqliteAuditLog:
    """Аудит-лог решений по заявкам: только добавление и чтение."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def append(
        self,
        request_id: str,
        order_id: str,
        actor: str,
        action: str,
        details: dict[str, Any] | None = None,
        commit: bool = True,
    ) -> None:
        """Добавить запись аудита; commit=False — для атомарных операций."""
        self._conn.execute(
            "INSERT INTO hitl_audit_log "
            "(ts, request_id, order_id, actor, action, details_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                utc_now_iso(),
                request_id,
                order_id,
                actor,
                action,
                json.dumps(details or {}, ensure_ascii=False),
            ),
        )
        if commit:
            self._conn.commit()

    def list(self, limit: int = 100) -> list[AuditEntry]:
        """Последние записи аудита (новые первыми)."""
        rows = self._conn.execute(
            "SELECT * FROM hitl_audit_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [
            AuditEntry(
                id=int(row["id"]),
                ts=row["ts"],
                request_id=row["request_id"],
                order_id=row["order_id"],
                actor=row["actor"],
                action=row["action"],
                details=_details_from_json(row["details_json"]),
            )
            for row in rows
        ]


def _details_from_json(raw: str | None) -> dict[str, Any]:
    """Детали записи аудита из JSON; битый/пустой — пустой dict."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def normalize_tokens(text: str) -> list[str]:
    """Нормализовать текст в токены: нижний регистр, ё→е, только буквы/цифры."""
    lowered = text.lower().replace("ё", "е")
    return _TOKEN_RE.findall(lowered)


def query_tokens(query: str) -> list[str]:
    """Значимые токены запроса: без стоп-слов и односимвольных обрывков."""
    return [
        token
        for token in normalize_tokens(query)
        if token not in _STOPWORDS and len(token) >= 2
    ]


def build_match(query: str) -> str | None:
    """FTS5 MATCH-выражение: OR по токенам, префикс для длинных слов."""
    tokens = query_tokens(query)
    if not tokens:
        return None
    return " OR ".join(f"{token}*" if len(token) >= 4 else token for token in tokens)


class SqliteFtsKnowledgeAdapter:
    """Поиск по базе знаний через FTS5/BM25 с фильтром по тенанту."""

    def __init__(self, conn: sqlite3.Connection, tenant_id: str = "lumber") -> None:
        self._conn = conn
        self._tenant_id = tenant_id

    def search(self, query: str, limit: int = 3) -> list[KbArticle]:
        match = build_match(query)
        if match is None:
            return []
        rows = self._conn.execute(
            "SELECT doc_id, title, body, bm25(kb_fts) AS rank "
            "FROM kb_fts WHERE kb_fts MATCH ? AND tenant_id = ? "
            "ORDER BY rank LIMIT ?",
            (match, self._tenant_id, limit),
        ).fetchall()
        return [
            KbArticle(
                doc_id=row["doc_id"],
                title=row["title"],
                body=row["body"],
                score=-float(row["rank"]),
            )
            for row in rows
        ]

    def titles(self) -> list[tuple[str, str]]:
        rows = self._conn.execute(
            "SELECT doc_id, title FROM kb_docs WHERE tenant_id = ? ORDER BY doc_id",
            (self._tenant_id,),
        ).fetchall()
        return [(row["doc_id"], row["title"]) for row in rows]


class SqliteDialogStore:
    """Сессии и сообщения диалога в SQLite."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def ensure_session(
        self,
        session_id: str,
        role: str = "client",
        channel: str = "widget",
        tenant_id: str = "lumber",
    ) -> None:
        """Создать сессию; роль `rop` закрепляется как upsert.

        РОП-сессию мог создать раньше клиентский путь (например, PATCH
        корзины): тогда `INSERT OR IGNORE` оставил бы её клиентским
        диалогом — РОП писал бы в клиентскую историю и попадал в воронку.
        Поэтому `role='rop'` перезаписывает роль и канал даже у существующей
        строки. `tenant_id` фиксируется только при вставке: вызывающий путь
        не должен молча переключать существующую сессию в другой домен.
        """
        if role == "rop":
            self._conn.execute(
                "INSERT INTO sessions (session_id, role, channel, tenant_id, created_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET role = 'rop', channel = 'rop'",
                (session_id, role, channel, tenant_id, utc_now_iso()),
            )
        else:
            self._conn.execute(
                "INSERT OR IGNORE INTO sessions "
                "(session_id, role, channel, tenant_id, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (session_id, role, channel, tenant_id, utc_now_iso()),
            )
        self._conn.commit()

    def get_session_tenant(self, session_id: str) -> str:
        """Тенант сессии; нет сессии или пусто — `lumber` по умолчанию."""
        row = self._conn.execute(
            "SELECT tenant_id FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None or not row["tenant_id"]:
            return "lumber"
        return str(row["tenant_id"])

    def append_message(self, session_id: str, message: Message) -> None:
        tool_calls_json = (
            json.dumps(message.tool_calls, ensure_ascii=False)
            if message.tool_calls is not None
            else None
        )
        self._conn.execute(
            "INSERT INTO messages (session_id, role, content, tool_calls_json, "
            "tool_call_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                session_id,
                message.role,
                message.content,
                tool_calls_json,
                message.tool_call_id,
                utc_now_iso(),
            ),
        )
        self._conn.commit()

    def history(self, session_id: str) -> list[Message]:
        rows = self._conn.execute(
            "SELECT role, content, tool_calls_json, tool_call_id "
            "FROM messages WHERE session_id = ? ORDER BY id",
            (session_id,),
        ).fetchall()
        return [
            Message(
                role=row["role"],
                content=row["content"],
                tool_calls=(
                    json.loads(row["tool_calls_json"])
                    if row["tool_calls_json"] is not None
                    else None
                ),
                tool_call_id=row["tool_call_id"],
            )
            for row in rows
        ]

    def queue_notification(self, session_id: str, text: str) -> None:
        """Положить уведомление в буфер сессии (в историю не пишет).

        Буфер нужен фоновым процессам: писать assistant-сообщение напрямую
        нельзя — оно может вклиниться между assistant с `tool_calls` и его
        tool-ответами и сломать порядок сообщений для провайдера LLM.
        """
        self._conn.execute(
            "INSERT INTO pending_notifications (session_id, message, created_at) "
            "VALUES (?, ?, ?)",
            (session_id, text, utc_now_iso()),
        )
        self._conn.commit()

    def drain_notifications(self, session_id: str) -> list[str]:
        """Забрать и удалить уведомления сессии в порядке добавления.

        SELECT и DELETE идут в одной транзакции без промежуточного коммита,
        поэтому параллельный читатель не увидит уведомление дважды и не
        потеряет его между выборкой и удалением.
        """
        with self._conn:
            rows = self._conn.execute(
                "SELECT id, message FROM pending_notifications "
                "WHERE session_id = ? ORDER BY id",
                (session_id,),
            ).fetchall()
            if rows:
                self._conn.executemany(
                    "DELETE FROM pending_notifications WHERE id = ?",
                    [(int(row["id"]),) for row in rows],
                )
        return [str(row["message"]) for row in rows]

    def peek_notifications(self, session_id: str) -> list[dict[str, Any]]:
        """Прочитать уведомления сессии без удаления (дренит только AgentLoop)."""
        rows = self._conn.execute(
            "SELECT id, message FROM pending_notifications "
            "WHERE session_id = ? ORDER BY id",
            (session_id,),
        ).fetchall()
        return [{"id": int(row["id"]), "text": str(row["message"])} for row in rows]

    def set_contact(self, session_id: str, name: str, contact: str) -> None:
        """Записать контакт клиента сессии; отсутствующая сессия не меняется."""
        self._conn.execute(
            "UPDATE sessions SET client_name = ?, client_contact = ? "
            "WHERE session_id = ?",
            (name, contact, session_id),
        )
        self._conn.commit()

    def get_contact(self, session_id: str) -> tuple[str, str] | None:
        """Контакт клиента `(имя, связь)` или None, если сессии нет."""
        row = self._conn.execute(
            "SELECT client_name, client_contact FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        return str(row["client_name"]), str(row["client_contact"])


def _row_to_reminder(row: sqlite3.Row) -> Reminder:
    """Напоминание из строки reminders."""
    return Reminder(
        id=int(row["id"]),
        order_id=row["order_id"],
        session_id=row["session_id"],
        sent_at=row["sent_at"],
        message=row["message"],
    )


class SqliteReminderAdapter:
    """Напоминания об оплате в SQLite: UNIQUE по заказу защищает от дубля."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def was_reminded(self, order_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM reminders WHERE order_id = ? LIMIT 1", (order_id,)
        ).fetchone()
        return row is not None

    def add(self, order_id: str, session_id: str, message: str) -> Reminder | None:
        """Вставить напоминание; None — по заказу оно уже было (UNIQUE)."""
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO reminders (order_id, session_id, sent_at, message) "
            "VALUES (?, ?, ?, ?)",
            (order_id, session_id, utc_now_iso(), message),
        )
        self._conn.commit()
        if cursor.rowcount == 0:
            return None
        row = self._conn.execute(
            "SELECT * FROM reminders WHERE order_id = ?", (order_id,)
        ).fetchone()
        return _row_to_reminder(row) if row is not None else None

    def list(self, limit: int = 100) -> list[Reminder]:
        rows = self._conn.execute(
            "SELECT * FROM reminders ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [_row_to_reminder(row) for row in rows]


def _row_to_digest(row: sqlite3.Row) -> Digest:
    """Сводка из строки morning_digests."""
    return Digest(
        id=int(row["id"]),
        ts=row["ts"],
        payload=_details_from_json(row["payload_json"]),
        summary_text=row["summary_text"],
    )


class SqliteDigestAdapter:
    """Утренние сводки в SQLite: только добавление и чтение."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def save(self, payload: dict[str, Any], summary_text: str) -> Digest:
        cursor = self._conn.execute(
            "INSERT INTO morning_digests (ts, payload_json, summary_text) VALUES (?, ?, ?)",
            (utc_now_iso(), json.dumps(payload, ensure_ascii=False), summary_text),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM morning_digests WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        if row is None:
            raise RuntimeError("сводка не сохранилась")
        return _row_to_digest(row)

    def latest(self) -> Digest | None:
        row = self._conn.execute(
            "SELECT * FROM morning_digests ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return _row_to_digest(row) if row is not None else None

    def list(self, limit: int = 20) -> list[Digest]:
        rows = self._conn.execute(
            "SELECT * FROM morning_digests ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [_row_to_digest(row) for row in rows]


def _row_to_escalation(row: sqlite3.Row) -> Escalation:
    """Эскалация из строки escalations."""
    return Escalation(
        escalation_id=str(row["escalation_id"]),
        tenant_id=str(row["tenant_id"]),
        session_id=str(row["session_id"]),
        reason=str(row["reason"]),
        summary=str(row["summary"]),
        client_contact=str(row["client_contact"]),
        status=str(row["status"]),
        created_at=str(row["created_at"]),
        resolved_at=(
            str(row["resolved_at"]) if row["resolved_at"] is not None else None
        ),
        resolution_note=str(row["resolution_note"]),
    )


class SqliteEscalationAdapter:
    """Заявки на связь с менеджером в SQLite: дедуп по открытой сессии и причине."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def create(
        self,
        tenant_id: str,
        session_id: str,
        reason: str,
        summary: str = "",
        client_contact: str = "",
    ) -> Escalation:
        """Создать эскалацию; открытая с тем же `reason` по сессии — та же.

        Дедуп не даёт плодить заявки, если агент повторно просит менеджера в
        том же незакрытом диалоге по той же причине: возвращается уже
        существующая открытая эскалация.
        """
        def find_open() -> sqlite3.Row | None:
            """Открытая заявка этой сессии и причины (в рамках тенанта)."""
            return self._conn.execute(
                "SELECT * FROM escalations WHERE tenant_id = ? AND session_id = ? "
                "AND reason = ? AND status = 'open' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (tenant_id, session_id, reason),
            ).fetchone()

        existing = find_open()
        if existing is not None:
            return _row_to_escalation(existing)
        escalation_id = uuid.uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        try:
            self._conn.execute(
                "INSERT INTO escalations (escalation_id, tenant_id, session_id, reason, "
                "summary, client_contact, status, created_at, resolved_at, "
                "resolution_note) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, NULL, '')",
                (
                    escalation_id,
                    tenant_id,
                    session_id,
                    reason,
                    summary,
                    client_contact,
                    created_at,
                ),
            )
            self._conn.commit()
        except sqlite3.IntegrityError:
            # Параллельный запрос успел создать открытую заявку раньше нас:
            # частичный уникальный индекс отклонил вторую вставку, и
            # возвращаем уже существующую строку вместо ошибки клиенту.
            self._conn.rollback()
            raced = find_open()
            if raced is None:
                raise
            return _row_to_escalation(raced)
        created = self.get(escalation_id)
        if created is None:
            raise RuntimeError("эскалация не сохранилась")
        return created

    def get(self, escalation_id: str) -> Escalation | None:
        """Эскалация по идентификатору или None."""
        row = self._conn.execute(
            "SELECT * FROM escalations WHERE escalation_id = ?", (escalation_id,)
        ).fetchone()
        return _row_to_escalation(row) if row is not None else None

    def list_open(self, tenant_id: str | None = None) -> list[Escalation]:
        """Открытые эскалации, свежие сверху; фильтр по тенанту при передаче."""
        if tenant_id is None:
            rows = self._conn.execute(
                "SELECT * FROM escalations WHERE status = 'open' "
                "ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM escalations WHERE status = 'open' AND tenant_id = ? "
                "ORDER BY created_at DESC, rowid DESC",
                (tenant_id,),
            ).fetchall()
        return [_row_to_escalation(row) for row in rows]

    def list_by_status(
        self, status: str, tenant_id: str | None = None
    ) -> list[Escalation]:
        """Эскалации с указанным статусом; при `tenant_id` — одного магазина."""
        if tenant_id is None:
            rows = self._conn.execute(
                "SELECT * FROM escalations WHERE status = ? "
                "ORDER BY created_at DESC, rowid DESC",
                (status,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM escalations WHERE status = ? AND tenant_id = ? "
                "ORDER BY created_at DESC, rowid DESC",
                (status, tenant_id),
            ).fetchall()
        return [_row_to_escalation(row) for row in rows]

    def resolve(self, escalation_id: str, note: str = "") -> Escalation:
        """Закрыть эскалацию идемпотентно; неизвестный id — `KeyError`.

        Повторный resolve уже закрытой заявки не меняет `resolved_at` и
        возвращает текущее состояние (заметку тоже не перезаписывает).
        """
        current = self.get(escalation_id)
        if current is None:
            raise KeyError(f"эскалация {escalation_id!r} не найдена")
        if current.status != "open":
            return current
        self._conn.execute(
            "UPDATE escalations SET status = 'resolved', resolved_at = ?, "
            "resolution_note = ? WHERE escalation_id = ?",
            (datetime.now(UTC).isoformat(), note, escalation_id),
        )
        self._conn.commit()
        resolved = self.get(escalation_id)
        if resolved is None:
            raise RuntimeError("эскалация не сохранилась")
        return resolved
