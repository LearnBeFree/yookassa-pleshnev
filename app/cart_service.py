"""Единая точка изменения корзины и создания заказа/платежа.

Инвариант денежного пути: LLM не считает деньги. Любая сумма и любая строка
счёта рождаются только в `app/calculator.py`; сервис лишь выбирает параметры,
проверяет остатки и сохраняет результат. Агент и REST-правка идут через один
и тот же `CartService`, поэтому правила (причина клиента, остатки, гард
подтверждения) невозможно обойти в обход.

Эвристика привязки услуг (демо-скоуп): услуга привязана к тройке
(SKU доски, длина, число штук) той пиломатериальной позиции, от которой она
посчитана. Габариты услуги берутся только от СВОЕЙ доски (`parent_sku`),
поэтому услуга на брусе не считается по габаритам палубной доски. При
изменении тройки услуга пересчитывается автоматически; при удалении доски —
удаляется вместе с ней.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from app.calculator import (
    CoverageParams,
    InvoiceLine,
    invoice_comment,
    order_total,
    plan_coverage,
    price_line,
    service_lines,
)
from app.catalog import Catalog, LumberItem, PieceGood, Service
from app.db import next_reserve_expiry, utc_now_iso
from app.mcp_client import (
    McpForbiddenError,
    McpRpcError,
    McpToolError,
    McpUnavailableError,
    PaymentResult,
    YooKassaMcpClient,
)
from app.moysklad_client import MoySkladClient, MSOrderPosition
from app.ports import (
    CartItem,
    CartState,
    DialogStore,
    InventoryPort,
    Message,
    Order,
    ReservationError,
    SqliteDialogStore,
    SqliteInventoryAdapter,
    SqliteOrderAdapter,
    SqliteReservationAdapter,
)
from app.receipt_mapper import (
    ReceiptValidationError,
    build_deposit_receipt,
    build_payment_receipt,
    receipt_lines_from_cart,
)
from app.tenants import TenantProfile
from app.units import Unit, ceil_exact, pieces_ceil

DEFAULT_GAP_MM = 5.0
DEFAULT_WASTE = 0.10
MAX_GAP_MM = 20.0
MAX_WASTE = 0.5
MAX_SIDE_M = 100.0
MAX_PIECES = 1000
MAX_DESCRIPTION_LEN = 128
VALID_ORIENTATIONS = ("auto", "along_length", "along_width")
VALID_PAYMENT_MODES = ("full", "deposit")
VALID_DELIVERY_MODES = ("pickup", "delivery")
# Дефолты депозита, если профиль тенанта не передан (20% и минимум 3000 ₽).
DEPOSIT_PERCENT = 0.20
DEPOSIT_MIN_RUB = 3000.0
CATALOG_DOMAIN_TEXT = "пиломатериалы и услуги"

# Тексты уведомлений клиенту о статусе оплаты. Один источник для
# синхронного пути `sync_payment`: переход статуса заказа видит ровно один
# путь, поэтому дублей нет, а текст у клиента не зависит от того, кто
# первым заметил оплату.
PAID_MESSAGE = (
    "Оплата получена — спасибо! Заказ {short} передан в работу. "
    "Изменения согласуйте здесь, их подтвердит менеджер."
)
CANCELLED_MESSAGE = (
    "Платёж по заказу {short} отменён. Заказ можно оплатить заново: {url}"
)
CANCELLED_NO_URL_MESSAGE = (
    "Платёж по заказу {short} отменён. Свяжитесь с менеджером, чтобы оплатить заказ заново."
)


def PAYMENT_RECEIVED_TEXT(order_id: str) -> str:
    """Текст клиенту о полученной оплате заказа."""
    return PAID_MESSAGE.format(short=order_id[:8])


def PAYMENT_CANCELLED_TEXT(order_id: str, url: str | None) -> str:
    """Текст клиенту об отменённом платеже; без ссылки — просьба к менеджеру."""
    if url:
        return CANCELLED_MESSAGE.format(short=order_id[:8], url=url)
    return CANCELLED_NO_URL_MESSAGE.format(short=order_id[:8])


_log = logging.getLogger(__name__)


def _round2(value: float) -> float:
    """Деньги: округление половины вверх до копеек."""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

REASON_REQUIRED_TEXT = "изменение рекомендуемых параметров требует причины клиента (client_reason)"
CONFIRM_REQUIRED_TEXT = "нужно явное подтверждение клиента"
STALE_CONFIRM_TEXT = (
    "клиент ещё не подтвердил текущую версию корзины — покажи итог и спроси подтверждение"
)
MCP_NOT_CONFIGURED_TEXT = "платёжный клиент не настроен"
# Сколько секунд заказ без ссылки считается «в полёте» (claim живого вызова).
CLAIM_TTL_SECONDS = 100.0
# Допустимые ключи правки одной позиции в REST-патче.
PATCH_ITEM_KEYS = frozenset({"sku", "pieces", "length_mm", "parent_sku", "remove"})


class CartValidationError(ValueError):
    """Понятная клиенту/LLM ошибка правки корзины или оплаты."""


@dataclass
class PaymentLinkResult:
    """Итог попытки создать ссылку на оплату.

    `reused` — заказ переиспользован (повтор по той же версии корзины);
    `already_paid` — заказ уже оплачен, ссылка не нужна; `forming` — ссылку
    прямо сейчас создаёт параллельный вызов, нужно повторить чуть позже.
    """

    order_id: str
    total_rub: float
    confirmation_url: str | None
    payment_id: str | None
    payment_status: str | None
    queued: bool
    message: str
    reused: bool = False
    already_paid: bool = False
    forming: bool = False
    # Денежная разбивка: модель не должна сама считать «20%», потому что
    # депозит ограничен минимумом (3000 ₽) — иначе она назовёт клиенту
    # неверную сумму (живая проверка 05.12: сказала 2428.80 вместо 3000).
    deposit_rub: float = 0.0
    payable_rub: float = 0.0
    remaining_rub: float = 0.0


def _line_dump(line: InvoiceLine) -> dict[str, Any]:
    """Строка счёта как dict с единицей измерения строкой."""
    data = line.model_dump()
    data["unit"] = str(line.unit)
    return data


def _item_dump(item: CartItem) -> dict[str, Any]:
    """Позиция корзины как dict для снапшота."""
    return {
        "kind": item.kind,
        "sku": item.sku,
        "parent_sku": item.parent_sku,
        "length_mm": item.length_mm,
        "pieces": item.pieces,
        "line": _line_dump(item.line),
    }


def _as_float(value: Any, field: str) -> float:
    """Привести значение к float; нечисло — понятная ошибка валидации."""
    if isinstance(value, bool):
        raise CartValidationError(f"поле {field} должно быть числом, получено {value!r}")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise CartValidationError(f"поле {field} должно быть числом, получено {value!r}") from exc


def _as_int(value: Any, field: str) -> int:
    """Привести значение к int; нечисло — понятная ошибка валидации."""
    if isinstance(value, bool):
        raise CartValidationError(f"поле {field} должно быть целым числом, получено {value!r}")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise CartValidationError(
            f"поле {field} должно быть целым числом, получено {value!r}"
        ) from exc


def _as_lengths(value: Any) -> list[int] | None:
    """Список положительных длин из правки заголовка; пусто — ошибка.

    Пустой список отклоняется так же, как в агентном пути: «список длин не
    может быть пустым» — иначе правка молча сбрасывала бы ограничение длин.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise CartValidationError(f"lengths_mm должен быть списком длин, получено {value!r}")
    if not value:
        raise CartValidationError("список длин не может быть пустым")
    lengths = [_as_int(length, "lengths_mm") for length in value]
    if any(length <= 0 for length in lengths):
        raise CartValidationError(f"длины должны быть положительными, получено {lengths}")
    return lengths


class CartService:
    """Корзина сессии: расчёты, правки, заказ и платёж через MCP."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        catalog: Catalog,
        mcp: YooKassaMcpClient | None = None,
        *,
        reservations: SqliteReservationAdapter | None = None,
        ms: MoySkladClient | None = None,
        tenant_profile: TenantProfile | None = None,
        require_contact: bool = False,
        receipts_enabled: bool = False,
        tax_system_code: int | None = None,
        dialog: DialogStore | None = None,
        save_payment_method: Literal["required", "optional", "none"] | None = None,
    ) -> None:
        self._conn = conn
        self._catalog = catalog
        self._mcp = mcp
        self._inventory = SqliteInventoryAdapter(conn)
        self._orders = SqliteOrderAdapter(conn)
        self._dialog: DialogStore = dialog or SqliteDialogStore(conn)
        self._reservations = reservations
        self._ms = ms
        self._tenant = tenant_profile
        self._require_contact = require_contact
        self._receipts_enabled = receipts_enabled
        self._tax_system_code = tax_system_code
        self._save_payment_method = save_payment_method
        # Лок на сессию: create_payment_link держит его на всём методе, поэтому
        # параллельные вызовы одной сессии не создают второй заказ/платёж.
        # Лок живёт в словаре всё время процесса (демо-масштаб): удалять его
        # не нужно, а гонка «удалил-создал» породила бы два разных лока.
        self._payment_locks: dict[str, asyncio.Lock] = {}
        # Фоновые синхронизации МойСклад: держим ссылки на задачи, чтобы они
        # не собирались GC и чтобы тесты/e2e могли дождаться их `flush_ms_sync`.
        self._ms_tasks: set[asyncio.Task[None]] = set()

    @property
    def conn(self) -> sqlite3.Connection:
        """Соединение SQLite сервиса (для адаптеров соседних сервисов)."""
        return self._conn

    def _payment_lock(self, session_id: str) -> asyncio.Lock:
        """Лок сессии для create_payment_link (создаётся лениво)."""
        lock = self._payment_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._payment_locks[session_id] = lock
        return lock

    # --- валидация --------------------------------------------------------

    @staticmethod
    def _validate_ranges(gap_mm: float, waste: float, orientation: str) -> None:
        """Диапазоны зазора/запаса и допустимость ориентации — без позиции.

        Проверяются всегда, даже на пустой корзине: иначе нестандартный
        заголовок сохранится и первый же агентный расчёт упадёт.
        """
        if not 0.0 <= gap_mm <= MAX_GAP_MM:
            raise CartValidationError(
                f"зазор должен быть от 0 до {MAX_GAP_MM:g} мм, получено {gap_mm:g}"
            )
        if not 0.0 <= waste <= MAX_WASTE:
            raise CartValidationError(
                f"запас на подрезку должен быть от 0 до {MAX_WASTE * 100:g}%, "
                f"получено {waste * 100:g}%"
            )
        if orientation not in VALID_ORIENTATIONS:
            raise CartValidationError(
                f"неизвестная ориентация {orientation!r}; допустимо: "
                f"{', '.join(VALID_ORIENTATIONS)}"
            )

    def _default_gap_mm(self) -> float:
        """Рекомендуемый зазор домена (5 мм без профиля тенанта)."""
        return self._tenant.default_gap_mm if self._tenant is not None else DEFAULT_GAP_MM

    def _default_waste(self) -> float:
        """Рекомендуемый запас на подрезку домена (10% без профиля тенанта)."""
        return self._tenant.default_waste if self._tenant is not None else DEFAULT_WASTE

    def _is_default_params(self, gap_mm: float, waste: float) -> bool:
        """Параметры совпадают с рекомендуемыми доменом (причина не нужна)."""
        return gap_mm == self._default_gap_mm() and waste == self._default_waste()

    def _catalog_domain_text(self) -> str:
        """Доменная формулировка для описания заказа/платежа.

        Для пиломатериалов — прежний текст; для иного домена (керамогранит)
        не выдаём «пиломатериалы», а используем нейтральное «товары и услуги».
        """
        if self._tenant is None or self._tenant.tenant_id == "lumber":
            return CATALOG_DOMAIN_TEXT
        return "товары и услуги"

    def _validate_coverage_params(
        self,
        item: LumberItem,
        gap_mm: float,
        waste: float,
        lengths_mm: list[int] | None,
        orientation: str,
        client_reason: str | None,
    ) -> None:
        """Проверить параметры покрытия и обязательность причины клиента."""
        self._validate_ranges(gap_mm, waste, orientation)
        if lengths_mm is not None:
            if not lengths_mm:
                raise CartValidationError("список длин не может быть пустым")
            unknown = [length for length in lengths_mm if length not in item.lengths_mm]
            if unknown:
                raise CartValidationError(
                    f"длины {unknown} недоступны для {item.sku}; "
                    f"доступные: {item.lengths_mm}"
                )
        if not self._is_default_params(gap_mm, waste) and not (client_reason or "").strip():
            raise CartValidationError(REASON_REQUIRED_TEXT)

    def _resolve_services(self, services: list[str]) -> list[Service]:
        """Найти услуги каталога по SKU; неизвестная — ошибка валидации."""
        resolved: list[Service] = []
        for sku in services:
            try:
                resolved.append(self._catalog.service_by_sku(sku))
            except KeyError as exc:
                raise CartValidationError(f"услуга {sku!r} не найдена в каталоге") from exc
        return resolved

    def _check_stock(self, sku: str, length_mm: int, pieces: int) -> None:
        """Остаток должен покрывать требуемое число штук по длине."""
        available = self.available_stock(sku, length_mm)
        if pieces > available:
            raise CartValidationError(
                f"недостаточно остатка: нужно {pieces}, есть {available} шт по длине "
                f"{length_mm}; доступные длины: {self._inventory.stock_by_sku(sku)}"
            )

    def available_stock(
        self,
        sku: str,
        length_mm: int,
        inventory: InventoryPort | None = None,
    ) -> int:
        """Доступный остаток: склад минус активные резервы (не меньше нуля).

        `inventory` — источник остатка; по умолчанию локальный склад сервиса.
        Caller может передать инвентарь роутера (MS-кэш при настроенном
        МойСклад), чтобы доступное считалось по тому же источнику, что и
        проверка остатка в tool-слое. Адаптер резервов не подключён —
        возвращается сырой остаток склада.
        """
        source = self._inventory if inventory is None else inventory
        raw = source.stock(sku, length_mm)
        if self._reservations is None:
            return raw
        return max(0, raw - self._reservations.active_pieces(sku, length_mm))

    # --- расчёты (корзину не меняют) --------------------------------------

    def calculate_coverage(
        self,
        sku: str,
        length_m: float,
        width_m: float,
        gap_mm: float | None = None,
        waste: float | None = None,
        lengths_mm: list[int] | None = None,
        orientation: str = "auto",
        services: list[str] | None = None,
        client_reason: str | None = None,
    ) -> dict[str, Any]:
        """Чистый расчёт покрытия прямоугольника досками позиции `sku`."""
        try:
            item = self._catalog.lumber_by_sku(sku)
        except KeyError as exc:
            raise CartValidationError(f"пиломатериал {sku!r} не найден в каталоге") from exc
        if not 0.0 < length_m <= MAX_SIDE_M or not 0.0 < width_m <= MAX_SIDE_M:
            raise CartValidationError(
                f"размеры покрытия должны быть больше 0 и не больше {MAX_SIDE_M:g} м"
            )
        gap_mm = self._default_gap_mm() if gap_mm is None else gap_mm
        waste = self._default_waste() if waste is None else waste
        self._validate_coverage_params(
            item, gap_mm, waste, lengths_mm, orientation, client_reason
        )
        service_items = self._resolve_services(list(services or []))

        params = CoverageParams(
            gap_mm=gap_mm,
            waste=waste,
            lengths_mm=lengths_mm,
            orientation=orientation,
        )
        try:
            plan = plan_coverage(length_m, width_m, item, params)
        except ValueError as exc:
            raise CartValidationError(str(exc)) from exc
        length_mm = next(iter(plan.pieces_by_length))
        dims = item.dimensions(length_mm)
        lines = [price_line(item, plan.total_pieces, Unit.PI, length_mm)]
        lines.extend(service_lines(dims, plan.total_pieces, service_items))
        comment = invoice_comment(
            plan.params_used,
            plan.orientation,
            client_reason,
            length_mm,
            plan.total_pieces,
        )
        return {
            "total_pieces": plan.total_pieces,
            "pieces_by_length": plan.pieces_by_length,
            "actual_sq": round(plan.actual_sq, 4),
            "actual_cu": round(plan.actual_cu, 4),
            "orientation": plan.orientation,
            "length_mm": length_mm,
            "lines": [_line_dump(line) for line in lines],
            "total_rub": order_total(lines),
            "comment": comment,
            "stock_qty": self.available_stock(sku, length_mm),
        }

    def calculate_by_quantity(
        self,
        sku: str,
        pieces: int,
        length_mm: int | None = None,
        services: list[str] | None = None,
        invoice_unit: str = "pi",
    ) -> dict[str, Any]:
        """Превью счёта от количества штук; остаток не блокирует (информативно)."""
        if not 1 <= pieces <= MAX_PIECES:
            raise CartValidationError(
                f"количество должно быть от 1 до {MAX_PIECES} шт, получено {pieces}"
            )
        try:
            unit = Unit(invoice_unit)
        except ValueError as exc:
            raise CartValidationError(f"неизвестная единица счёта {invoice_unit!r}") from exc
        service_items = self._resolve_services(list(services or []))

        try:
            item = self._catalog.lumber_by_sku(sku)
        except KeyError:
            item = None
        if item is not None:
            length = length_mm if length_mm is not None else item.lengths_mm[0]
            if length not in item.lengths_mm:
                raise CartValidationError(
                    f"длина {length} недоступна для {sku}; доступные: {item.lengths_mm}"
                )
            lines = [price_line(item, pieces, unit, length)]
            lines.extend(service_lines(item.dimensions(length), pieces, service_items))
            return {
                "lines": [_line_dump(line) for line in lines],
                "total_rub": order_total(lines),
                "stock_qty": self.available_stock(sku, length),
            }

        try:
            good: PieceGood = self._catalog.piece_good_by_sku(sku)
        except KeyError as exc:
            raise CartValidationError(f"позиция {sku!r} не найдена в каталоге") from exc
        if unit is not Unit.PI:
            raise CartValidationError(f"штучный товар {sku!r} продаётся только в штуках")
        lines = [price_line(good, pieces, Unit.PI)]
        return {"lines": [_line_dump(line) for line in lines], "total_rub": order_total(lines)}

    def calculate_by_units(
        self,
        sku: str,
        value: float,
        unit: str,
        length_mm: int | None = None,
        services: list[str] | None = None,
        invoice_unit: str = "pi",
    ) -> dict[str, Any]:
        """Перевести количество из м²/м³/штук в штуки и посчитать счёт.

        Площадь/объём клиента переводятся в штуки округлением вверх по
        габаритам выбранной длины; дальше строки считаются ровно как в
        `calculate_by_quantity`. Корзину не меняет, остаток не блокирует
        (возвращается информативно).
        """
        if value <= 0:
            raise CartValidationError(f"количество должно быть больше 0, получено {value:g}")
        try:
            from_unit = Unit(unit)
        except ValueError as exc:
            raise CartValidationError(f"неизвестная единица количества {unit!r}") from exc
        try:
            bill_unit = Unit(invoice_unit)
        except ValueError as exc:
            raise CartValidationError(f"неизвестная единица счёта {invoice_unit!r}") from exc
        service_items = self._resolve_services(list(services or []))

        try:
            item = self._catalog.lumber_by_sku(sku)
        except KeyError:
            item = None
        if item is not None:
            length = length_mm if length_mm is not None else item.lengths_mm[0]
            if length not in item.lengths_mm:
                raise CartValidationError(
                    f"длина {length} недоступна для {sku}; доступные: {item.lengths_mm}"
                )
            dims = item.dimensions(length)
            if from_unit is Unit.PI:
                pieces = ceil_exact(value)
            else:
                pieces = pieces_ceil(value, from_unit, dims)
            if not 1 <= pieces <= MAX_PIECES:
                raise CartValidationError(
                    f"количество должно быть от 1 до {MAX_PIECES} шт, получено {pieces}"
                )
            lines = [price_line(item, pieces, bill_unit, length)]
            lines.extend(service_lines(dims, pieces, service_items))
            return {
                "pieces": pieces,
                "input_value": value,
                "input_unit": str(from_unit),
                "actual_sq": round(pieces * dims.area_m2(), 4),
                "actual_cu": round(pieces * dims.volume_m3(), 4),
                "length_mm": length,
                "lines": [_line_dump(line) for line in lines],
                "total_rub": order_total(lines),
                "stock_qty": self.available_stock(sku, length),
            }

        try:
            good: PieceGood = self._catalog.piece_good_by_sku(sku)
        except KeyError as exc:
            raise CartValidationError(f"позиция {sku!r} не найдена в каталоге") from exc
        if from_unit is not Unit.PI:
            raise CartValidationError(f"штучный товар {sku!r} продаётся только в штуках")
        if bill_unit is not Unit.PI:
            raise CartValidationError(f"штучный товар {sku!r} продаётся только в штуках")
        pieces = ceil_exact(value)
        if not 1 <= pieces <= MAX_PIECES:
            raise CartValidationError(
                f"количество должно быть от 1 до {MAX_PIECES} шт, получено {pieces}"
            )
        lines = [price_line(good, pieces, Unit.PI)]
        return {
            "pieces": pieces,
            "input_value": value,
            "input_unit": str(from_unit),
            "actual_sq": 0.0,
            "actual_cu": 0.0,
            "length_mm": None,
            "lines": [_line_dump(line) for line in lines],
            "total_rub": order_total(lines),
            "stock_qty": None,
        }

    # --- изменение корзины ------------------------------------------------

    def _load_cart(self, session_id: str) -> CartState:
        """Корзина сессии или пустая новая (сессия гарантированно существует)."""
        self._dialog.ensure_session(session_id)
        state = self._orders.get_cart(session_id)
        if state is not None:
            return state
        if self._tenant is not None:
            return CartState(
                session_id=session_id,
                gap_mm=self._tenant.default_gap_mm,
                waste=self._tenant.default_waste,
            )
        return CartState(session_id=session_id)

    @staticmethod
    def _upsert(items: list[CartItem], new_item: CartItem) -> list[CartItem]:
        """Заменить позицию с тем же SKU или добавить новую."""
        result = [item for item in items if item.sku != new_item.sku]
        result.append(new_item)
        return result

    def _remove_item(self, state: CartState, sku: str) -> None:
        """Удалить позицию; для доски — и все услуги, привязанные к её SKU.

        В корзине ровно одна доска каждого SKU (`_upsert` ключует по SKU),
        поэтому каскад идёт по `parent_sku` БЕЗ длины: услугу могли править
        отдельно, а доске потом сменить длину — тогда пара (SKU, длина) не
        совпала бы и услуга осталась бы сиротой, проходя гарды оплаты.
        """
        target = next((item for item in state.items if item.sku == sku), None)
        if target is None:
            raise CartValidationError(f"позиции {sku!r} нет в корзине")
        remaining = [item for item in state.items if item.sku != sku]
        if target.kind == "lumber":
            remaining = [
                item
                for item in remaining
                if not (item.kind == "service" and item.parent_sku == target.sku)
            ]
        state.items = remaining

    def _reprice_lumber(self, state: CartState, unit: Unit) -> None:
        """Пересобрать строки ВСЕХ пиломатериальных позиций в единице `unit`.

        Услуги не трогаются: у них своя единица цены. Позиция, пропавшая из
        каталога, — понятная ошибка валидации, а не KeyError наружу.
        """
        repriced: list[CartItem] = []
        for entry in state.items:
            if entry.kind != "lumber":
                repriced.append(entry)
                continue
            try:
                lumber = self._catalog.lumber_by_sku(entry.sku)
            except KeyError as exc:
                raise CartValidationError(
                    f"пиломатериал {entry.sku!r} из корзины не найден в каталоге"
                ) from exc
            repriced.append(
                entry.model_copy(
                    update={
                        "line": price_line(
                            lumber, entry.pieces or 0, unit, entry.length_mm
                        )
                    }
                )
            )
        state.items = repriced

    def _service_line(
        self, service: Service, parent_sku: str, length_mm: int, pieces: int
    ) -> InvoiceLine:
        """Строка услуги от габаритов СВОЕЙ доски (`parent_sku`) этой длины."""
        try:
            lumber = self._catalog.lumber_by_sku(parent_sku)
        except KeyError as exc:
            raise CartValidationError(
                f"для услуги {service.sku!r} доска {parent_sku!r} не найдена в каталоге"
            ) from exc
        if length_mm not in lumber.lengths_mm:
            raise CartValidationError(
                f"для услуги {service.sku!r} длина {length_mm} мм недоступна для "
                f"{parent_sku}; доступные: {lumber.lengths_mm}"
            )
        return service_lines(lumber.dimensions(length_mm), pieces, [service])[0]

    def _apply_lumber(
        self,
        state: CartState,
        item: LumberItem,
        *,
        length_m: float | None,
        width_m: float | None,
        pieces: int | None,
        length_mm: int | None,
        lengths_mm: list[int] | None,
        gap_mm: float | None,
        waste: float | None,
        orientation: str | None,
        services: list[str] | None,
        client_reason: str | None,
        invoice_unit: Unit | None,
    ) -> None:
        """Обновить пиломатериальную позицию (покрытие или количество)."""
        old = next((entry for entry in state.items if entry.sku == item.sku), None)
        old_key = (item.sku, old.length_mm, old.pieces) if old is not None else None

        if length_m is not None or width_m is not None:
            if length_m is None or width_m is None:
                raise CartValidationError(
                    "для расчёта покрытия нужны оба размера: length_m и width_m"
                )
            gap = gap_mm if gap_mm is not None else state.gap_mm
            waste_value = waste if waste is not None else state.waste
            lengths = lengths_mm if lengths_mm is not None else state.lengths_mm
            orient = orientation if orientation is not None else state.orientation
            reason = client_reason if client_reason is not None else state.client_reason
            self._validate_coverage_params(item, gap, waste_value, lengths, orient, reason)
            params = CoverageParams(
                gap_mm=gap, waste=waste_value, lengths_mm=lengths, orientation=orient
            )
            try:
                plan = plan_coverage(length_m, width_m, item, params)
            except ValueError as exc:
                raise CartValidationError(str(exc)) from exc
            new_length = next(iter(plan.pieces_by_length))
            new_pieces = plan.total_pieces
            state.gap_mm = gap
            state.waste = waste_value
            state.orientation = plan.orientation
            state.lengths_mm = lengths
            if client_reason is not None:
                state.client_reason = client_reason
        else:
            if pieces is None:
                raise CartValidationError(
                    "укажите размеры покрытия (length_m, width_m) или количество (pieces)"
                )
            if not 1 <= pieces <= MAX_PIECES:
                raise CartValidationError(
                    f"количество должно быть от 1 до {MAX_PIECES} шт, получено {pieces}"
                )
            new_length = length_mm if length_mm is not None else item.lengths_mm[0]
            if new_length not in item.lengths_mm:
                raise CartValidationError(
                    f"длина {new_length} недоступна для {item.sku}; "
                    f"доступные: {item.lengths_mm}"
                )
            new_pieces = pieces

        self._check_stock(item.sku, new_length, new_pieces)
        unit = invoice_unit if invoice_unit is not None else state.invoice_unit
        if invoice_unit is not None:
            # Единица из правки становится единицей заголовка: иначе следующая
            # правка без unit вернула бы строку в старую единицу.
            state.invoice_unit = invoice_unit
        line = price_line(item, new_pieces, unit, new_length)
        state.items = self._upsert(
            state.items,
            CartItem(
                kind="lumber",
                sku=item.sku,
                length_mm=new_length,
                pieces=new_pieces,
                line=line,
            ),
        )
        if invoice_unit is not None:
            # Заголовок сменился — строки всех досок должны быть в новой единице.
            self._reprice_lumber(state, unit)

        # Автопересчёт ВСЕХ услуг этой доски (по parent_sku, без длины/штук):
        # услугу могли править отдельно, и точная тройка уже не совпадает —
        # иначе при смене длины доски услуга осталась бы с чужими габаритами.
        if old_key is not None and old_key != (item.sku, new_length, new_pieces):
            for index, entry in enumerate(state.items):
                if entry.kind != "service" or entry.parent_sku != item.sku:
                    continue
                try:
                    service = self._catalog.service_by_sku(entry.sku)
                except KeyError as exc:
                    raise CartValidationError(
                        f"услуга {entry.sku!r} из корзины не найдена в каталоге"
                    ) from exc
                state.items[index] = CartItem(
                    kind="service",
                    sku=entry.sku,
                    parent_sku=item.sku,
                    length_mm=new_length,
                    pieces=new_pieces,
                    line=self._service_line(service, item.sku, new_length, new_pieces),
                )

        if services:
            for service in self._resolve_services(services):
                state.items = self._upsert(
                    state.items,
                    CartItem(
                        kind="service",
                        sku=service.sku,
                        parent_sku=item.sku,
                        length_mm=new_length,
                        pieces=new_pieces,
                        line=self._service_line(service, item.sku, new_length, new_pieces),
                    ),
                )

    def _apply_order_prefs(
        self,
        state: CartState,
        *,
        payment_mode: str | None = None,
        delivery_mode: str | None = None,
        delivery_zone: str | None = None,
    ) -> None:
        """Применить режим оплаты и доставку к заголовку с валидацией.

        Зона доставки проверяется по зонам профиля тенанта; неизвестная зона
        — понятная ошибка, чтобы клиент не оплатил доставку в никуда.
        """
        if payment_mode is not None:
            if payment_mode not in VALID_PAYMENT_MODES:
                raise CartValidationError(
                    f"неизвестный режим оплаты {payment_mode!r}; допустимо: "
                    f"{', '.join(VALID_PAYMENT_MODES)}"
                )
            state.payment_mode = payment_mode
        if delivery_mode is not None:
            if delivery_mode not in VALID_DELIVERY_MODES:
                raise CartValidationError(
                    f"неизвестный способ доставки {delivery_mode!r}; допустимо: "
                    f"{', '.join(VALID_DELIVERY_MODES)}"
                )
            state.delivery_mode = delivery_mode
        if delivery_zone is not None:
            zone = str(delivery_zone).strip()
            if zone and self._tenant is not None:
                known = {z.zone_id for z in self._tenant.delivery_zones}
                if zone not in known:
                    raise CartValidationError(
                        f"неизвестная зона доставки {zone!r}; доступно: "
                        f"{', '.join(sorted(known)) or '—'}"
                    )
            state.delivery_zone = zone

    def _delivery_estimate(self, zone: str) -> float:
        """Ориентир стоимости доставки по зоне профиля (0 для самовывоза)."""
        if self._tenant is None or not zone:
            return 0.0
        for entry in self._tenant.delivery_zones:
            if entry.zone_id == zone:
                return float(entry.estimate_rub)
        return 0.0

    def _apply_to_state(
        self,
        state: CartState,
        *,
        sku: str,
        action: str = "set",
        length_m: float | None = None,
        width_m: float | None = None,
        pieces: int | None = None,
        length_mm: int | None = None,
        lengths_mm: list[int] | None = None,
        gap_mm: float | None = None,
        waste: float | None = None,
        orientation: str | None = None,
        services: list[str] | None = None,
        client_reason: str | None = None,
        invoice_unit: str | None = None,
        parent_sku: str | None = None,
        payment_mode: str | None = None,
        delivery_mode: str | None = None,
        delivery_zone: str | None = None,
    ) -> None:
        """Применить одну правку к state в памяти; БД не трогает.

        Единственное место правил изменения позиции: агентный `update_cart`
        и REST-`patch_cart` вызывают его на уже загруженном state, а
        сохранение делает вызывающий — один раз, после всех правок.
        Режим оплаты и доставка применяются к заголовку, если заданы.
        """
        if action not in ("set", "remove"):
            raise CartValidationError(f"неизвестное действие {action!r}; допустимо: set, remove")

        self._apply_order_prefs(
            state,
            payment_mode=payment_mode,
            delivery_mode=delivery_mode,
            delivery_zone=delivery_zone,
        )

        if action == "remove":
            self._remove_item(state, sku)
            return

        try:
            unit = Unit(invoice_unit) if invoice_unit is not None else None
        except ValueError as exc:
            raise CartValidationError(f"неизвестная единица счёта {invoice_unit!r}") from exc

        try:
            lumber = self._catalog.lumber_by_sku(sku)
        except KeyError:
            lumber = None
        if lumber is not None:
            self._apply_lumber(
                state,
                lumber,
                length_m=length_m,
                width_m=width_m,
                pieces=pieces,
                length_mm=length_mm,
                lengths_mm=lengths_mm,
                gap_mm=gap_mm,
                waste=waste,
                orientation=orientation,
                services=services,
                client_reason=client_reason,
                invoice_unit=unit,
            )
            return

        try:
            service = self._catalog.service_by_sku(sku)
        except KeyError:
            service = None
        if service is not None:
            if pieces is None or pieces <= 0:
                raise CartValidationError(f"для услуги {sku!r} нужно положительное количество")
            if parent_sku is None:
                raise CartValidationError(
                    f"для услуги {sku!r} укажите parent_sku — SKU доски, "
                    "от которой считается услуга"
                )
            if length_mm is None:
                raise CartValidationError(
                    f"для услуги {sku!r} укажите length_mm — длину доски, "
                    "от которой считается услуга"
                )
            if not any(
                item.kind == "lumber"
                and item.sku == parent_sku
                and item.length_mm == length_mm
                for item in state.items
            ):
                raise CartValidationError(
                    f"для услуги {sku!r} сначала добавьте доску {parent_sku} "
                    f"длиной {length_mm} мм в корзину"
                )
            state.items = self._upsert(
                state.items,
                CartItem(
                    kind="service",
                    sku=sku,
                    parent_sku=parent_sku,
                    length_mm=length_mm,
                    pieces=pieces,
                    line=self._service_line(service, parent_sku, length_mm, pieces),
                ),
            )
            return

        try:
            good = self._catalog.piece_good_by_sku(sku)
        except KeyError as exc:
            raise CartValidationError(f"позиция {sku!r} не найдена в каталоге") from exc
        if pieces is None or not 1 <= pieces <= MAX_PIECES:
            raise CartValidationError(
                f"для штучного товара {sku!r} укажите количество от 1 до {MAX_PIECES}"
            )
        state.items = self._upsert(
            state.items,
            CartItem(
                kind="piece",
                sku=sku,
                length_mm=None,
                pieces=pieces,
                line=price_line(good, pieces, Unit.PI),
            ),
        )

    def update_cart(
        self,
        session_id: str,
        *,
        sku: str,
        action: str = "set",
        length_m: float | None = None,
        width_m: float | None = None,
        pieces: int | None = None,
        length_mm: int | None = None,
        lengths_mm: list[int] | None = None,
        gap_mm: float | None = None,
        waste: float | None = None,
        orientation: str | None = None,
        services: list[str] | None = None,
        client_reason: str | None = None,
        invoice_unit: str | None = None,
        parent_sku: str | None = None,
    ) -> CartState:
        """Единственная точка изменения корзины (агент и REST).

        Режимы для пиломатериала: покрытие (length_m+width_m — штуки считает
        сервер) или количество (pieces). Услуга требует `parent_sku` доски и
        её `length_mm`: в корзине должна быть эта доска с этой длиной, иначе
        услуга не знает своих габаритов. Остаток проверяется до сохранения:
        при нехватке корзина не меняется.
        """
        state = self._load_cart(session_id)
        self._apply_to_state(
            state,
            sku=sku,
            action=action,
            length_m=length_m,
            width_m=width_m,
            pieces=pieces,
            length_mm=length_mm,
            lengths_mm=lengths_mm,
            gap_mm=gap_mm,
            waste=waste,
            orientation=orientation,
            services=services,
            client_reason=client_reason,
            invoice_unit=invoice_unit,
            parent_sku=parent_sku,
        )
        self._orders.save_cart(state)
        return state

    def _guard_live_link_mode_change(
        self, session_id: str, state: CartState, changes: dict[str, Any]
    ) -> None:
        """Гард M6: не менять режим оплаты/доставки после живой ссылки.

        Если у сессии есть заказ `pending_payment` с непустым confirmation_url,
        смена payment_mode/delivery_mode/delivery_zone на другое значение
        отклоняется: иначе клиент оплатил бы старую ссылку с новой доставкой.
        Повтор того же значения (no-op) и смена ДО создания ссылки разрешены.
        """
        guarded = {
            key: str(changes[key])
            for key in ("payment_mode", "delivery_mode", "delivery_zone")
            if key in changes
        }
        if not guarded:
            return
        if all(value == str(getattr(state, key, "")) for key, value in guarded.items()):
            return
        for order in self._orders.list_orders(session_id):
            if order.status == "pending_payment" and order.confirmation_url:
                raise CartValidationError(
                    "Ссылка на оплату уже создана: режим оплаты и доставки нельзя "
                    "менять до оплаты или отмены заказа менеджером."
                )

    def patch_cart(self, session_id: str, changes: dict[str, Any]) -> CartState:
        """Ручная правка корзины (REST): параметры и позиции.

        Заголовок проходит ту же валидацию, что и агентный путь
        (`_validate_coverage_params`), а позиции применяются к загруженному
        state через `_apply_to_state` — тот же код, что у `update_cart`,
        поэтому пересчёт строки, автопересчёт привязанных услуг и проверка
        остатка совпадают с агентными. Все правки идут в памяти, и только
        после успешного применения всех позиций корзина сохраняется ОДИН раз
        (обновляя `carts.updated_at`, что сбрасывает «подтверждённость» для
        гарда оплаты). При ошибке на любой позиции или заголовке исключение
        прорывается до сохранения — БД остаётся прежней.
        """
        state = self._load_cart(session_id)
        before = state.model_dump()
        allowed = {
            "gap_mm",
            "waste",
            "orientation",
            "lengths_mm",
            "client_reason",
            "invoice_unit",
            "payment_mode",
            "delivery_mode",
            "delivery_zone",
            "items",
        }
        unknown = set(changes) - allowed
        if unknown:
            raise CartValidationError(f"неизвестные поля правки: {sorted(unknown)}")

        self._guard_live_link_mode_change(session_id, state, changes)

        self._apply_order_prefs(
            state,
            payment_mode=(
                str(changes["payment_mode"])
                if "payment_mode" in changes
                else None
            ),
            delivery_mode=(
                str(changes["delivery_mode"])
                if "delivery_mode" in changes
                else None
            ),
            delivery_zone=(
                str(changes["delivery_zone"])
                if "delivery_zone" in changes
                else None
            ),
        )
        if "gap_mm" in changes:
            state.gap_mm = _as_float(changes["gap_mm"], "gap_mm")
        if "waste" in changes:
            state.waste = _as_float(changes["waste"], "waste")
        if "orientation" in changes:
            state.orientation = str(changes["orientation"])
        if "lengths_mm" in changes:
            state.lengths_mm = _as_lengths(changes["lengths_mm"])
        if "client_reason" in changes:
            reason = changes["client_reason"]
            state.client_reason = str(reason) if reason else None
        if "invoice_unit" in changes:
            try:
                state.invoice_unit = Unit(str(changes["invoice_unit"]))
            except ValueError as exc:
                raise CartValidationError(
                    f"неизвестная единица счёта {changes['invoice_unit']!r}"
                ) from exc

        self._validate_header(state)

        for change in changes.get("items") or []:
            if not isinstance(change, dict) or "sku" not in change:
                raise CartValidationError("каждая правка позиции требует поле sku")
            self._patch_item(state, str(change["sku"]), change)

        if "invoice_unit" in changes:
            # Смена единицы заголовка без правки позиций тоже пересобирает
            # строки всех досок — заголовок и строки не расходятся.
            self._reprice_lumber(state, state.invoice_unit)

        if state.model_dump() == before:
            # Пустая правка или правка без фактических изменений не трогает
            # carts.updated_at — подтверждённость клиента не сбрасывается.
            return state

        self._orders.save_cart(state)
        return state

    def _validate_header(self, state: CartState) -> None:
        """Проверить параметры заголовка корзины по правилам покрытия.

        Диапазоны зазора/запаса и ориентация проверяются всегда — даже на
        пустой корзине, иначе нестандартный заголовок сохранится и первый
        агентный расчёт упадёт. Длины и причина клиента проверяются на каждой
        пиломатериальной позиции: длины должны быть доступны для неё, а
        нестандартные зазор/запас требуют причины клиента.
        """
        self._validate_ranges(state.gap_mm, state.waste, state.orientation)
        lumber_items = [item for item in state.items if item.kind == "lumber"]
        if not lumber_items:
            if not self._is_default_params(state.gap_mm, state.waste) and not (
                state.client_reason or ""
            ).strip():
                raise CartValidationError(REASON_REQUIRED_TEXT)
            return
        for entry in lumber_items:
            try:
                item = self._catalog.lumber_by_sku(entry.sku)
            except KeyError as exc:
                raise CartValidationError(
                    f"пиломатериал {entry.sku!r} из корзины не найден в каталоге"
                ) from exc
            self._validate_coverage_params(
                item,
                state.gap_mm,
                state.waste,
                state.lengths_mm,
                state.orientation,
                state.client_reason,
            )

    def _patch_item(self, state: CartState, sku: str, change: dict[str, Any]) -> None:
        """Применить одну правку позиции REST к state в памяти (без сохранения).

        Доска пересчитывается в режиме количества (с автопересчётом услуг и
        проверкой остатка), услуга — от своей доски (`parent_sku`), штучный
        товар — по количеству. `remove` удаляет позицию вместе с услугами.
        Правила те же, что у агентного пути: `_apply_to_state`.
        """
        existing = next((item for item in state.items if item.sku == sku), None)
        if existing is None:
            raise CartValidationError(f"позиции {sku!r} нет в корзине")
        unknown = set(change) - PATCH_ITEM_KEYS
        if unknown:
            raise CartValidationError(
                f"неизвестные поля правки позиции {sku!r}: {sorted(unknown)}"
            )
        if "remove" in change:
            if change["remove"] is not True:
                raise CartValidationError("remove должен быть boolean true")
            self._apply_to_state(state, sku=sku, action="remove")
            return

        pieces = _as_int(change.get("pieces", existing.pieces), "pieces")
        if pieces < 1:
            raise CartValidationError(
                f"количество позиции {sku!r} должно быть не меньше 1, получено {pieces}"
            )
        length_mm = change.get("length_mm", existing.length_mm)
        if length_mm is not None:
            length_mm = _as_int(length_mm, "length_mm")

        if existing.kind == "service":
            parent_sku = change.get("parent_sku", existing.parent_sku)
            if parent_sku is None:
                raise CartValidationError(f"для услуги {sku!r} не задана доска (parent_sku)")
            self._apply_to_state(
                state,
                sku=sku,
                pieces=pieces,
                length_mm=length_mm,
                parent_sku=str(parent_sku),
            )
            return

        if "parent_sku" in change:
            # parent_sku есть только у услуги: у доски/штучного товара это
            # ошибка, а не молчаливый игнор (иначе правка «прилипает» к чужой доске).
            raise CartValidationError(
                f"поле parent_sku применимо только к услуге, а {sku!r} — {existing.kind}"
            )

        self._apply_to_state(state, sku=sku, pieces=pieces, length_mm=length_mm)

    # --- снапшот ----------------------------------------------------------

    def preview_order_change(
        self, items: list[CartItem], changes: list[dict[str, Any]]
    ) -> CartState:
        """Превью правки оплаченного заказа: новый состав позиций без сохранения.

        Строит временный `CartState` из глубоких копий позиций заказа и
        применяет каждую правку `{sku, pieces}` или `{sku, remove: true}`
        через `_apply_to_state` — те же правила, что у корзины: доска
        пересчитывается в режиме количества с автопересчётом привязанных
        услуг и проверкой остатка, услуга — от своей доски, штучный товар —
        по количеству. После правок действует тот же fail-closed гард, что и
        в оплате: услуга без согласованной доски (та же длина, штук не
        больше) — ошибка валидации. Корзину не сохраняет, в БД не пишет,
        MCP не вызывает.
        """
        if not isinstance(changes, list) or not changes:
            raise CartValidationError("список изменений не может быть пустым")
        state = CartState(
            session_id="hitl",
            items=[item.model_copy(deep=True) for item in items],
        )
        for change in changes:
            if not isinstance(change, dict) or "sku" not in change:
                raise CartValidationError("каждая правка позиции требует поле sku")
            unknown = set(change) - PATCH_ITEM_KEYS
            if unknown:
                raise CartValidationError(
                    f"неизвестные поля правки позиции {change['sku']!r}: {sorted(unknown)}"
                )
            self._patch_item(state, str(change["sku"]), change)
        self._ensure_services_consistent(state.items)
        return state

    def cart_snapshot(self, session_id: str) -> dict[str, Any]:
        """Снапшот корзины для контекста LLM и REST: позиции, итог, комментарий."""
        state = self._orders.get_cart(session_id) or CartState(session_id=session_id)
        lines = [item.line for item in state.items]
        lumber = next((item for item in state.items if item.kind == "lumber"), None)
        params = CoverageParams(
            gap_mm=state.gap_mm,
            waste=state.waste,
            lengths_mm=state.lengths_mm,
            orientation=state.orientation,
        )
        comment = invoice_comment(
            params,
            state.orientation,
            state.client_reason,
            lumber.length_mm if lumber is not None else None,
            lumber.pieces if lumber is not None else None,
        )
        return {
            "session_id": state.session_id,
            "gap_mm": state.gap_mm,
            "waste": state.waste,
            "orientation": state.orientation,
            "lengths_mm": state.lengths_mm,
            "client_reason": state.client_reason,
            "invoice_unit": str(state.invoice_unit),
            "items": [_item_dump(item) for item in state.items],
            "total_rub": order_total(lines),
            "comment": comment,
        }

    # --- заказ и платёж ---------------------------------------------------

    def _last_user_message_at(self, session_id: str) -> str | None:
        """Время последнего сообщения клиента (ISO UTC) или None."""
        row = self._conn.execute(
            "SELECT MAX(created_at) AS last_at FROM messages "
            "WHERE session_id = ? AND role = 'user'",
            (session_id,),
        ).fetchone()
        return str(row["last_at"]) if row is not None and row["last_at"] is not None else None

    def _cart_updated_at(self, session_id: str) -> str | None:
        """Время последнего изменения корзины (ISO UTC) или None."""
        row = self._conn.execute(
            "SELECT updated_at FROM carts WHERE session_id = ?", (session_id,)
        ).fetchone()
        return str(row["updated_at"]) if row is not None else None

    def _build_full_comment(self, state: CartState) -> str:
        """Полный комментарий заказа: параметры расчёта и перечень строк."""
        lumber = next((item for item in state.items if item.kind == "lumber"), None)
        params = CoverageParams(
            gap_mm=state.gap_mm,
            waste=state.waste,
            lengths_mm=state.lengths_mm,
            orientation=state.orientation,
        )
        header = invoice_comment(
            params,
            state.orientation,
            state.client_reason,
            lumber.length_mm if lumber is not None else None,
            lumber.pieces if lumber is not None else None,
        )
        rows = [
            f"{item.line.description}: {item.line.quantity:g} {item.line.unit} "
            f"× {item.line.unit_price:.2f} = {item.line.amount:.2f} руб"
            for item in state.items
        ]
        return header + "\n" + "\n".join(rows)

    async def create_payment_link(
        self, session_id: str, client_confirmed: bool, *, payment_mode: str | None = None
    ) -> PaymentLinkResult:
        """Создать заказ и ссылку на оплату после явного подтверждения клиента.

        Гарды по порядку: непустая корзина с положительным итогом (сумма
        берётся только из сохранённых строк), явное подтверждение, свежесть
        (последнее сообщение клиента строго позже последней правки корзины),
        контакт клиента (если включён), локальный резерв склада с TTL,
        настроенный MCP. Затем — дедупликация: повторный вызов по той же
        версии корзины, а также правка корзины с ИДЕНТИЧНЫМ составом и теми же
        режимами оплаты/доставки после touch переиспользует прежнюю живую
        ссылку (а не создаёт вторую оплачиваемую).

        `payment_mode` — явный режим оплаты (`full`/`deposit`); без него
        используется режим корзины. Депозит — 20% (минимум 3000 ₽) от итога,
        остальное клиент платит утром.

        Весь метод держит лок сессии (single-process демо): параллельные
        вызовы одной сессии сериализуются, поэтому второй видит claim первого.
        Claim — заказ `pending_payment` без ссылки, вставленный синхронно до
        MCP-вызова; резерв склада вставляется ОДНИМ коммитом с claim.
        """
        async with self._payment_lock(session_id):
            return await self._create_payment_link_locked(
                session_id, client_confirmed, payment_mode=payment_mode
            )

    def _ensure_services_consistent(self, items: list[CartItem]) -> None:
        """Fail-closed гард: услуга согласована с доской из тех же позиций.

        Услуга должна быть посчитана для доски, которая реально есть в
        позициях (та же длина, штук не больше). Иначе клиент оплатит услугу
        по материалу, которого в заказе нет (сирота после смены длины).
        Общий гард оплаты и превью изменения оплаченного заказа.
        """
        boards = {(i.sku, i.length_mm): i for i in items if i.kind == "lumber"}
        for item in items:
            if item.kind != "service":
                continue
            parent = item.parent_sku
            if parent is None:
                raise CartValidationError(f"у услуги {item.sku!r} не задана доска (parent_sku)")
            board = boards.get((parent, item.length_mm))
            if board is None or (item.pieces or 0) > (board.pieces or 0):
                raise CartValidationError(
                    f"услуга {item.sku!r} не согласована с доской {parent} "
                    f"{item.length_mm} мм (штук {item.pieces}) — "
                    "пересоберите услугу для текущей доски"
                )

    async def _create_payment_link_locked(
        self, session_id: str, client_confirmed: bool, *, payment_mode: str | None = None
    ) -> PaymentLinkResult:
        """Тело create_payment_link под локом сессии: гарды, дедуп, claim, MCP."""
        state = self._orders.get_cart(session_id)
        if state is None or not state.items:
            raise CartValidationError("корзина пуста — нечего оплачивать")
        total = order_total([item.line for item in state.items])
        if total <= 0:
            raise CartValidationError("итог корзины нулевой — нечего оплачивать")
        # Fail-closed: услуга должна быть посчитана для доски, которая реально
        # есть в корзине (та же длина, штук не больше). Иначе клиент оплатит
        # услугу по материалу, которого в заказе нет (сирота после смены длины).
        self._ensure_services_consistent(state.items)
        if client_confirmed is not True:
            raise CartValidationError(CONFIRM_REQUIRED_TEXT)

        mode = payment_mode or state.payment_mode
        if mode not in VALID_PAYMENT_MODES:
            raise CartValidationError(
                f"неизвестный режим оплаты {mode!r}; допустимо: "
                f"{', '.join(VALID_PAYMENT_MODES)}"
            )
        deposit_rub, payable, remaining = self._split_payment(total, mode)

        self._check_contact(session_id)

        last_user_at = self._last_user_message_at(session_id)
        cart_updated_at = self._cart_updated_at(session_id)
        if last_user_at is None or cart_updated_at is None or not last_user_at > cart_updated_at:
            raise CartValidationError(STALE_CONFIRM_TEXT)

        if self._mcp is None:
            raise CartValidationError(MCP_NOT_CONFIGURED_TEXT)

        existing = self._orders.latest_for_cart(session_id, cart_updated_at, total)
        # Снимок заказов сессии — один запрос на оба скана (гард режима и
        # поиск идентичного состава ниже).
        session_orders = self._orders.list_orders(session_id)
        # Гард тот же, что в patch_cart: живая ссылка на другой режим
        # оплаты означала бы оплату старой ссылки по новой схеме. Сканируем
        # ВСЕ заказы сессии, а не только latest_for_cart: правка корзины
        # сдвигает updated_at, и заказ с живой ссылкой перестаёт быть
        # «последним для этой версии», но остаётся действующим.
        for order_row in session_orders:
            if (
                order_row.status == "pending_payment"
                and order_row.confirmation_url
                and order_row.payment_mode != mode
            ):
                raise CartValidationError(
                    "Ссылка на оплату уже создана: режим оплаты и доставки нельзя "
                    "менять до оплаты или отмены заказа менеджером."
                )
        # Идемпотентность при правке корзины с ТЕМ ЖЕ итогом: patch_cart
        # сдвигает updated_at, поэтому latest_for_cart перестаёт находить
        # прежний заказ и создался бы второй claim/резерв/ссылка — двойное
        # списание (обе ссылки оплачиваемы). Если у сессии уже есть живая
        # ссылка с ИДЕНТИЧНЫМ составом и теми же режимами — переиспользуем её
        # тем же путём, что и latest_for_cart (с очисткой queue-строк и
        # обработкой already_paid/canceled). Реальное изменение состава
        # остаётся supersede (документированное ограничение).
        current_items = [_item_dump(item) for item in state.items]
        for order_row in session_orders:
            if (
                order_row.status == "pending_payment"
                and order_row.confirmation_url
                and order_row.payment_mode == mode
                and order_row.delivery_mode == state.delivery_mode
                and order_row.delivery_zone == state.delivery_zone
                and abs(order_row.total_rub - total) < 0.005
                and [_item_dump(item) for item in order_row.items] == current_items
            ):
                existing = order_row
                break
        if existing is not None and existing.payment_mode == mode:
            reused = await self._reuse_order(existing, total)
            if reused is not None:
                # Живую ссылку отдаём прежнюю, но заявки менеджеру иного
                # состава (queue-строки прежних версий корзины) гасим и здесь:
                # иначе он создаст платёж по устаревшей сумме, пока клиент
                # платит по переиспользованной ссылке.
                self._supersede_stale_queue_rows(session_id, existing.order_id)
                return reused

        now = utc_now_iso()
        order_id = uuid.uuid4().hex
        description = self._order_description(order_id, total, mode, deposit_rub, remaining)
        expires_at = (
            next_reserve_expiry(datetime.now(UTC), self._reserve_until_hour())
            if self._has_lumber(state)
            else None
        )
        order = Order(
            order_id=order_id,
            session_id=session_id,
            status="pending_payment",
            total_rub=total,
            full_comment=self._build_full_comment(state),
            description_short=description[:MAX_DESCRIPTION_LEN],
            items=[item.model_copy(deep=True) for item in state.items],
            tenant_id=self._session_tenant(session_id),
            payment_mode=mode,
            deposit_rub=deposit_rub,
            remaining_rub=remaining,
            delivery_mode=state.delivery_mode,
            delivery_zone=state.delivery_zone,
            delivery_estimate_rub=self._delivery_estimate(state.delivery_zone),
            reservation_expires_at=expires_at,
            created_at=now,
            updated_at=now,
        )
        # Чек собирается ДО claim: ошибка чека (нет контакта, плохая позиция)
        # обязана провалиться без MCP-вызова и без «висящего» заказа.
        receipt = self._build_receipt(order, state, payable)
        # Claim вставляется синхронно, без await до MCP-вызова: параллельный
        # вызов (или повтор после сбоя) увидит заказ и не создаст второй.
        # Claim, резерв и гашение прежних queued-заявок — ОДИН коммит.
        self._orders.create_order(order, commit=False)
        self._supersede_stale_queue_rows(session_id, order_id, commit=False)
        if expires_at is not None:
            try:
                self._reserve_stock(order, state, expires_at, commit=False)
            except BaseException:
                # Любой сбой (не только валидации) не оставляет открытую
                # транзакцию claim: неожиданный sqlite-ошибка тоже откатывается.
                self._conn.rollback()
                raise
        self._conn.commit()
        return await self._request_payment(
            order, total, payable=payable, receipt=receipt
        )

    def _split_payment(self, total: float, mode: str) -> tuple[float, float, float]:
        """Разложить итог на (депозит, к оплате сейчас, остаток к утру)."""
        if mode == "full":
            return 0.0, total, 0.0
        percent = self._tenant.deposit_percent if self._tenant is not None else DEPOSIT_PERCENT
        minimum = (
            float(self._tenant.deposit_min_rub)
            if self._tenant is not None
            else DEPOSIT_MIN_RUB
        )
        deposit = min(total, max(minimum, _round2(total * percent)))
        return deposit, deposit, _round2(total - deposit)

    def _reserve_until_hour(self) -> int:
        """Час дедлайна резерва из профиля тенанта (11 по умолчанию)."""
        return self._tenant.reserve_until_hour if self._tenant is not None else 11

    @staticmethod
    def _has_lumber(state: CartState) -> bool:
        """В корзине есть пиломатериал (резервировать есть что)."""
        return any(item.kind == "lumber" and (item.pieces or 0) > 0 for item in state.items)

    def _session_tenant(self, session_id: str) -> str:
        """Тенант сессии из диалога (lumber по умолчанию)."""
        try:
            return self._dialog.get_session_tenant(session_id)
        except AttributeError:
            return "lumber"

    def _reserve_stock(
        self, order: Order, state: CartState, expires_at: str, *, commit: bool
    ) -> None:
        """Зарезервировать склад под lumber-позиции заказа (атомарно)."""
        if self._reservations is None:
            return
        items = [
            (item.sku, int(item.length_mm or 0), int(item.pieces or 0))
            for item in state.items
            if item.kind == "lumber" and (item.pieces or 0) > 0
        ]
        try:
            self._reservations.reserve(
                order.order_id,
                order.session_id,
                items,
                expires_at,
                self._inventory,
                commit=commit,
            )
        except ReservationError as exc:
            raise CartValidationError(str(exc)) from exc

    def _check_contact(self, session_id: str) -> None:
        """Гард контакта клиента: имя и телефон/email обязательны при флаге."""
        if not self._require_contact:
            return
        contact = self._dialog.get_contact(session_id)
        name, channel = contact if contact is not None else ("", "")
        if not name.strip() or not channel.strip():
            raise CartValidationError(
                "укажите имя и телефон/email для заказа и чека"
            )

    def _order_description(
        self, order_id: str, total: float, mode: str, deposit: float, remaining: float
    ) -> str:
        """Короткое описание заказа/платежа (депозит — с остатком к утру)."""
        domain = self._catalog_domain_text()
        if mode == "deposit":
            return (
                f"Заказ {order_id[:8]}: депозит {deposit:.2f} руб "
                f"(остаток {remaining:.2f} утром), {domain}"
            )
        return f"Заказ {order_id[:8]}: {domain}, {total:.2f} руб"

    def _build_receipt(
        self, order: Order, state: CartState, payable: float
    ) -> dict[str, Any] | None:
        """Объект чека для платежа (None — если чеки выключены)."""
        if not self._receipts_enabled:
            return None
        contact = self._dialog.get_contact(order.session_id)
        _, channel = contact if contact is not None else ("", "")
        email = channel if "@" in channel else None
        phone = None if email else (channel or None)
        try:
            if order.payment_mode == "deposit":
                return build_deposit_receipt(
                    order.description_short,
                    payable,
                    customer_email=email,
                    customer_phone=phone,
                    tax_system_code=self._tax_system_code,
                )
            return build_payment_receipt(
                receipt_lines_from_cart(state.items),
                payable,
                customer_email=email,
                customer_phone=phone,
                tax_system_code=self._tax_system_code,
            )
        except ReceiptValidationError as exc:
            raise CartValidationError(f"чек не собрался: {exc}") from exc

    async def _reuse_order(self, order: Order, total: float) -> PaymentLinkResult | None:
        """Результат переиспользования заказа или None — создавать новый.

        Оплаченный заказ — ссылка не нужна; живой claim с ссылкой — отдаём
        сохранённую ссылку; claim без ссылки — повтор MCP (queue-строка) или
        «формируется» (свежий) / мёртвый claim (старый, помечается canceled).
        """
        # Фантомная queue-строка (краш между коммитами / старая БД): заказ уже
        # не нуждается в ручном создании ссылки — убираем заявку менеджеру.
        # Активную очередь (pending без url, не canceled) не трогаем: она нужна
        # для degraded-повтора.
        needs_manual = (
            order.status == "pending_payment"
            and not order.confirmation_url
            and order.payment_status not in ("succeeded", "canceled")
        )
        if not needs_manual and self._queue_row(order.order_id) is not None:
            self._delete_queue_rows(order.order_id)
            self._conn.commit()
        if order.status == "paid" or order.payment_status == "succeeded":
            return PaymentLinkResult(
                order_id=order.order_id,
                total_rub=order.total_rub,
                confirmation_url=None,
                payment_id=order.yookassa_payment_id,
                payment_status=order.payment_status,
                queued=False,
                reused=True,
                already_paid=True,
                message="заказ уже оплачен, ссылка не требуется",
                deposit_rub=order.deposit_rub,
                payable_rub=0.0,
                remaining_rub=order.remaining_rub,
            )
        if order.payment_status == "canceled":
            # Мёртвый claim/платёж: не переиспользуем, создаём новый заказ.
            return None
        if order.status != "pending_payment":
            return None
        if order.confirmation_url and order.yookassa_payment_id:
            return PaymentLinkResult(
                order_id=order.order_id,
                total_rub=order.total_rub,
                confirmation_url=order.confirmation_url,
                payment_id=order.yookassa_payment_id,
                payment_status=order.payment_status,
                queued=False,
                reused=True,
                message="ссылка на оплату уже создана ранее",
                deposit_rub=order.deposit_rub,
                payable_rub=self._payable(order),
                remaining_rub=order.remaining_rub,
            )
        if self._queue_row(order.order_id) is not None:
            # Degraded-повтор: тот же заказ, queue-строка обновляется, не дублируется.
            return await self._retry_queued_order(order, total)
        if self._claim_is_fresh(order):
            # Свежий claim без ссылки и без очереди: ссылку прямо сейчас создаёт
            # параллельный вызов — повторять MCP не нужно, клиент подождёт.
            return PaymentLinkResult(
                order_id=order.order_id,
                total_rub=order.total_rub,
                confirmation_url=None,
                payment_id=None,
                payment_status=order.payment_status,
                queued=False,
                reused=True,
                forming=True,
                message="ссылка формируется, повторите запрос через несколько секунд",
                deposit_rub=order.deposit_rub,
                payable_rub=self._payable(order),
                remaining_rub=order.remaining_rub,
            )
        # Claim старше TTL и без очереди — мёртвый: помечаем и создаём новый.
        order.payment_status = "canceled"
        order.updated_at = utc_now_iso()
        self._orders.update_order(order)
        return None

    @staticmethod
    def _claim_is_fresh(order: Order) -> bool:
        """Claim создан недавно (в пределах TTL) — вызов ещё в полёте."""
        try:
            created = datetime.fromisoformat(order.created_at)
        except ValueError:
            return False
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - created).total_seconds()
        return age < CLAIM_TTL_SECONDS

    def _queue_row(self, order_id: str) -> sqlite3.Row | None:
        """Активная (queued) строка очереди платежей для заказа или None."""
        row = self._conn.execute(
            "SELECT id FROM pending_payment_queue WHERE order_id = ? AND status = 'queued' "
            "ORDER BY id DESC LIMIT 1",
            (order_id,),
        ).fetchone()
        return row if isinstance(row, sqlite3.Row) else None

    def _delete_queue_rows(self, order_id: str) -> None:
        """Удалить все queue-строки заказа (без commit — его делает вызывающий)."""
        self._conn.execute(
            "DELETE FROM pending_payment_queue WHERE order_id = ?", (order_id,)
        )

    async def _retry_queued_order(self, order: Order, total: float) -> PaymentLinkResult:
        """Повторить MCP create_payment для заказа из очереди (тот же order_id).

        Перед созданием — сверка `get_payments` по описанию и сумме: если
        прошлый вызов упал неоднозначным таймаутом, платёж мог уже создаться,
        и повтор без сверки породил бы второй. Найденный платёж записывается
        в заказ, queue-строка удаляется, create_payment не вызывается. Сверка
        упала — продолжаем create_payment (внутри клиента сверка повторится).
        """
        if self._mcp is not None:
            payable = self._payable(order)
            # Сверка с паузой: список платежей отстаёт от создания ~10 с,
            # одиночная проверка может не увидеть прошлый платёж.
            existing = await self._mcp.reconcile_with_lag(
                order.description_short, f"{payable:.2f}"
            )
            if existing is not None:
                return await self._finish_order(order, total, existing)
        return await self._request_payment(
            order, total, payable=self._payable(order), queued_retry=True
        )

    @staticmethod
    def _payable(order: Order) -> float:
        """Сумма к оплате сейчас: депозит для депозитного заказа, иначе итог."""
        if order.payment_mode == "deposit":
            return order.deposit_rub
        return order.total_rub

    async def _request_payment(
        self,
        order: Order,
        total: float,
        *,
        payable: float | None = None,
        queued_retry: bool = False,
        receipt: dict[str, Any] | None = None,
    ) -> PaymentLinkResult:
        """Вызвать MCP create_payment и разложить исход по заказу и очереди.

        Успех — ссылка и payment_id в заказе, queue-строка удаляется (один
        commit на оба изменения). Forbidden/tool-error — claim помечается
        `payment_status='canceled'`, резерв освобождается, а queue-строка
        (если была) — `failed` с причиной. Unavailable/rpc — заказ в очереди
        (INSERT или UPDATE той же строки). Отмена (дедлайн чата) — исход
        create_payment неизвестен: заказ ставится в очередь менеджеру
        синхронно, резерв освобождается, затем отмена пробрасывается.
        """
        if self._mcp is None:
            raise CartValidationError(MCP_NOT_CONFIGURED_TEXT)
        amount = payable if payable is not None else self._payable(order)
        state = CartState(
            session_id=order.session_id, items=list(order.items)
        )
        if receipt is None:
            receipt = self._build_receipt(order, state, amount)
        try:
            payment = await self._mcp.create_payment(
                f"{amount:.2f}",
                order.description_short,
                receipt=receipt,
                save_payment_method=self._save_payment_method,
            )
        except asyncio.CancelledError:
            # Дедлайн чата оборвал вызов: платёж мог создаться. Claim без
            # ссылки не виден ни напоминаниям, ни polling — заказ уходит в
            # очередь менеджеру, чтобы ссылка не потерялась. Резерв больше
            # не держим: исход неизвестен, менеджер разберётся.
            self._release_reservation(order, commit=False)
            self._enqueue(
                order,
                amount,
                "исход create_payment неизвестен: превышен дедлайн",
                update=queued_retry,
            )
            raise
        except (McpForbiddenError, McpToolError) as exc:
            order.payment_status = "canceled"
            order.updated_at = utc_now_iso()
            # Один коммит: заказ canceled + резерв освобождён + queue failed
            # атомарно, иначе краш между ними оставит менеджеру queued-заявку
            # по отклонённому заказу или «мёртвый» резерв.
            self._orders.update_order(order, commit=False)
            self._release_reservation(order, commit=False)
            self._mark_queue_failed(order.order_id, str(exc), commit=False)
            self._conn.commit()
            return PaymentLinkResult(
                order_id=order.order_id,
                total_rub=total,
                confirmation_url=None,
                payment_id=None,
                payment_status="canceled",
                queued=False,
                message=(
                    "Платёжный сервис отклонил создание ссылки "
                    f"({exc}). Заказ сохранён, менеджер свяжется с вами."
                ),
                deposit_rub=order.deposit_rub,
                payable_rub=0.0,
                remaining_rub=order.remaining_rub,
            )
        except (McpUnavailableError, McpRpcError) as exc:
            self._enqueue(order, amount, str(exc), update=queued_retry)
            return PaymentLinkResult(
                order_id=order.order_id,
                total_rub=total,
                confirmation_url=None,
                payment_id=None,
                payment_status=None,
                queued=True,
                message=(
                    "Платёжный сервис временно недоступен. Заказ сохранён в очередь — "
                    "менеджер создаст ссылку вручную."
                ),
                deposit_rub=order.deposit_rub,
                payable_rub=self._payable(order),
                remaining_rub=order.remaining_rub,
            )

        return await self._finish_order(order, total, payment)

    def _release_reservation(self, order: Order, *, commit: bool = True) -> None:
        """Освободить резерв заказа (если адаптер подключён)."""
        if self._reservations is not None:
            self._reservations.release(order.order_id, commit=commit)

    async def _finish_order(
        self, order: Order, total: float, payment: PaymentResult
    ) -> PaymentLinkResult:
        """Записать платёж, убрать queue-строку и запустить синхронизацию МойСклад.

        Платёж и queue — ОДНИМ коммитом. Синхронизация МойСклад уходит в
        фоновую задачу вне бюджета чата (90с): ошибка МС не валит оплату,
        локальный резерв уже держит товар, а в ответе заказа статус `pending`,
        который затем станет `synced`/`failed` для сверки РОПа.
        """
        order.status = "pending_payment"
        order.yookassa_payment_id = payment.id
        order.confirmation_url = payment.confirmation_url
        order.payment_status = payment.status
        order.ms_sync_status = "pending"
        order.updated_at = utc_now_iso()
        # Один коммит на успех: UPDATE заказа + DELETE queue-строки + ms-поля
        # атомарно, иначе краш между ними оставит заказ с url И фантомную
        # заявку менеджеру (или ms-статус `pending` без денежного среза).
        self._orders.update_order(order, commit=False)
        self._delete_queue_rows(order.order_id)
        # ms-колонки пишет только update_ms_fields: денежный путь берёт значения
        # ms_order_id/ms_order_name из in-memory копии заказа и пишет их вместе с
        # pending в той же транзакции (commit=False). Это безопасно, потому что
        # MS-синк планируется только в конце _finish_order — до этого момента
        # конкурентного писателя ms-полей по этому заказу нет.
        self._orders.update_ms_fields(
            order.order_id,
            ms_order_id=order.ms_order_id,
            ms_order_name=order.ms_order_name,
            ms_sync_status="pending",
            updated_at=order.updated_at,
            commit=False,
        )
        self._conn.commit()
        self._schedule_ms_sync(order)
        return PaymentLinkResult(
            order_id=order.order_id,
            total_rub=total,
            confirmation_url=payment.confirmation_url,
            payment_id=payment.id,
            payment_status=payment.status,
            queued=False,
            message="Ссылка на оплату готова",
            deposit_rub=order.deposit_rub,
            # Ровно та сумма, что ушла в create_payment (для депозита —
            # deposit_rub с учётом минимума тенанта).
            payable_rub=self._payable(order),
            remaining_rub=order.remaining_rub,
        )

    def _schedule_ms_sync(self, order: Order) -> None:
        """Запустить синхронизацию с МойСклад фоновой задачей (не await)."""
        task = asyncio.create_task(self._sync_to_moysklad(order))
        self._ms_tasks.add(task)
        task.add_done_callback(self._ms_tasks.discard)
        task.add_done_callback(lambda t: self._on_ms_task_done(t, order))

    def _on_ms_task_done(
        self, task: asyncio.Task[None], order: Order
    ) -> None:
        """Не терять необработанное исключение фоновой синхронизации.

        `_sync_to_moysklad` ловит сбои МС сам, но неожиданная ошибка вне
        его try (сборка позиций, контакт) осталась бы невостребованной и
        «тихо» уронила задачу. Здесь исключение извлекается (снимая
        warning «exception was never retrieved») и статус честно пишется
        `failed` в те же ms-поля, не трогая деньги и статус заказа.
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        _log.warning(
            "МойСклад: фоновая синхронизация заказа %s упала: %s",
            order.order_id,
            exc,
            exc_info=exc,
        )
        try:
            self._orders.update_ms_fields(
                order.order_id,
                ms_order_id=order.ms_order_id,
                ms_order_name=order.ms_order_name,
                ms_sync_status="failed",
                updated_at=utc_now_iso(),
            )
        except Exception:  # noqa: BLE001 — колбэк не должен бросать
            _log.exception(
                "МойСклад: не удалось пометить заказ %s как failed",
                order.order_id,
            )

    async def flush_ms_sync(self) -> None:
        """Дождаться всех фоновых синхронизаций МойСклад (для тестов и e2e)."""
        await asyncio.gather(*tuple(self._ms_tasks), return_exceptions=True)

    async def aclose_ms_sync(self) -> None:
        """Отменить незавершённые синхронизации МойСклад при остановке.

        Штатный shutdown не должен терять задачи, но и ждать медленный МС
        бесконечно нельзя: отменяем и дожидаемся с `return_exceptions`.
        Отменённая задача не помечается `failed` (см. `_on_ms_task_done`).
        """
        tasks = tuple(self._ms_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _sync_to_moysklad(self, order: Order) -> None:
        """Завести заказ покупателя в МойСклад с резервом (best-effort).

        Синхронизация идёт отдельным коммитом после оплаты: ошибка МойСклад
        не отменяет платёж и не снимает локальный резерв, а помечается
        `ms_sync_status='failed'` для сверки РОПа. За это время заказ мог
        измениться (воркер перевёл его в `paid`/`cancelled`, записал деньги),
        поэтому по завершении пишутся ТОЛЬКО ms-поля (`update_ms_fields`), а
        не вся устаревшая копия заказа.
        """
        if self._ms is None:
            self._orders.update_ms_fields(
                order.order_id,
                ms_order_id=order.ms_order_id,
                ms_order_name=order.ms_order_name,
                ms_sync_status="not_configured",
                updated_at=utc_now_iso(),
            )
            return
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
        contact = self._dialog.get_contact(order.session_id)
        name, _ = contact if contact is not None else ("", "")
        agent_name = name.strip() or f"Демо-клиент {order.session_id[:8]}"
        try:
            result = await self._ms.create_customer_order(
                positions,
                agent_name=agent_name,
                order_name=f"DEMO-{order.order_id[:8]}",
            )
        except Exception as exc:  # noqa: BLE001 — любой сбой МС не валит платёж
            _log.warning("МойСклад: заказ %s не синхронизирован: %s", order.order_id, exc)
            self._orders.update_ms_fields(
                order.order_id,
                ms_order_id=order.ms_order_id,
                ms_order_name=order.ms_order_name,
                ms_sync_status="failed",
                updated_at=utc_now_iso(),
            )
            return
        ms_order_id = str(result.get("id", "")) or None
        ms_order_name = str(result.get("name", "")) or None
        order.ms_order_id = ms_order_id
        order.ms_order_name = ms_order_name
        order.ms_sync_status = "synced"
        self._orders.update_ms_fields(
            order.order_id,
            ms_order_id=ms_order_id,
            ms_order_name=ms_order_name,
            ms_sync_status="synced",
            updated_at=utc_now_iso(),
        )

    def _enqueue(self, order: Order, total: float, error: str, *, update: bool) -> None:
        """Поставить заказ в очередь платежей: UPDATE существующей строки или INSERT."""
        if update:
            self._conn.execute(
                "UPDATE pending_payment_queue SET amount_rub = ?, description = ?, "
                "created_at = ?, status = 'queued', last_error = ? WHERE order_id = ?",
                (total, order.description_short, utc_now_iso(), error, order.order_id),
            )
        else:
            self._conn.execute(
                "INSERT INTO pending_payment_queue "
                "(session_id, order_id, amount_rub, description, created_at, status, last_error) "
                "VALUES (?, ?, ?, ?, ?, 'queued', ?)",
                (
                    order.session_id,
                    order.order_id,
                    total,
                    order.description_short,
                    utc_now_iso(),
                    error,
                ),
            )
        self._conn.commit()

    def _supersede_stale_queue_rows(
        self, session_id: str, keep_order_id: str, *, commit: bool = True
    ) -> None:
        """Погасить queued-строки прежних версий корзины этой сессии.

        Клиент изменил корзину → создан новый заказ; старая заявка менеджеру
        больше не актуальна (иначе он создаст платёж по устаревшей сумме).
        Строки текущего заказа не трогаем — он мог сам уйти в очередь.
        commit=False — для атомарной вставки claim вместе с гашением.
        """
        self._conn.execute(
            "UPDATE pending_payment_queue SET status = 'superseded' "
            "WHERE session_id = ? AND order_id != ? AND status = 'queued'",
            (session_id, keep_order_id),
        )
        if commit:
            self._conn.commit()

    def _mark_queue_failed(self, order_id: str, error: str, commit: bool = True) -> None:
        """Пометить queue-строки заказа `failed` с причиной (аудит, без удаления)."""
        self._conn.execute(
            "UPDATE pending_payment_queue SET status = 'failed', last_error = ? "
            "WHERE order_id = ?",
            (error, order_id),
        )
        if commit:
            self._conn.commit()

    async def sync_payment(self, order_id: str) -> Order:
        """Синхронизировать статус платежа заказа через MCP get_payment.

        При переходе `pending_payment → paid/cancelled` клиенту кладётся
        уведомление в буфер — тем же текстом, что у воркера автономности.
        Воркер при этом второй раз не уведомляет: переход видит ровно один
        из путей, поэтому дублей нет.
        """
        order = self._orders.get_order(order_id)
        if order is None:
            raise CartValidationError(f"заказ {order_id!r} не найден")
        if not order.yookassa_payment_id:
            raise CartValidationError(f"у заказа {order_id!r} нет платежа для проверки")
        if self._mcp is None:
            raise CartValidationError(MCP_NOT_CONFIGURED_TEXT)

        payment = await self._mcp.get_payment(order.yookassa_payment_id)
        previous_status = order.status
        if payment.status == "succeeded":
            if previous_status == "pending_payment":
                order.status = "paid"
                payable = self._payable(order)
                order.paid_rub = payable
                order.remaining_rub = _round2(max(0.0, order.total_rub - payable))
            elif previous_status != "paid":
                # Отменённый (или иной финальный) заказ НЕ воскрешаем: платёж
                # успел пройти, но сумму/статус не восстанавливаем и клиента
                # не уведомляем — этим разбирается менеджер.
                order.payment_status = payment.status
                order.updated_at = utc_now_iso()
                self._orders.update_order(order)
                return order
            # previous == "paid": идемпотентный no-op по сумме и статусу.
        elif payment.status == "canceled":
            if previous_status == "pending_payment":
                order.status = "cancelled"
                order.payment_status = payment.status
                order.updated_at = utc_now_iso()
                # Освобождение резерва и запись заказа — ОДНИМ коммитом:
                # иначе краш между ними оставил бы «висящий» резерв
                # отменённого заказа. Любой сбой (не только валидации)
                # откатывает транзакцию, не оставляя открытой.
                try:
                    self._release_reservation(order, commit=False)
                    order.reservation_expires_at = None
                    self._orders.update_order(order, commit=False)
                    self._conn.commit()
                except BaseException:
                    self._conn.rollback()
                    raise
                self._queue_payment_notification(order)
                return order
            # previous paid/cancelled — статус заказа не меняем.
        order.payment_status = payment.status
        order.updated_at = utc_now_iso()
        self._orders.update_order(order, commit=False)
        self._conn.commit()
        if order.status != previous_status:
            self._queue_payment_notification(order)
        return order

    def _queue_payment_notification(self, order: Order) -> None:
        """Положить клиенту уведомление о переходе статуса оплаты (ровно один раз)."""
        self._dialog.ensure_session(order.session_id)
        if order.status == "paid":
            self._dialog.queue_notification(
                order.session_id, PAYMENT_RECEIVED_TEXT(order.order_id)
            )
        elif order.status == "cancelled":
            self._dialog.queue_notification(
                order.session_id,
                PAYMENT_CANCELLED_TEXT(order.order_id, order.confirmation_url),
            )

    def append_message(self, session_id: str, message: Message) -> None:
        """Записать сообщение в историю сессии (для гарда свежести)."""
        self._dialog.ensure_session(session_id)
        self._dialog.append_message(session_id, message)
