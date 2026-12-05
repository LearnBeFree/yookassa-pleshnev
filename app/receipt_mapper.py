"""Детерминированный маппер объекта `receipt` (54-ФЗ) для MCP ЮKassa.

Чистый модуль без ввода-вывода: принимает позиции как данные и собирает
объект `receipt` для `create_payment` / `create_refund`.

Семантика денег строго по справке (`references/receipt-object.md`, 57–61):
`items.amount` — ЦЕНА ЕДИНИЦЫ товара/услуги (тег 54-ФЗ 1079), а
`items.quantity` — целое положительное количество (тег 1023).
Сумма чека = Σ (quantity × amount) и обязана совпасть с суммой операции
(допуск 0.005 ₽), иначе `ReceiptValidationError` — молча собрать чек с
рассинхроном нельзя.

Правило owner для дробных позиций (услуги за м²/м³): если количество
позиции не целое, строка чека идёт как quantity=1, а в amount кладётся
ИТОГ строки — иначе дробное количество в чек не пройдёт (54-ФЗ требует
целое quantity).

Все деньги — Decimal с округлением half-up до копеек; строки сумм
форматируются так, как требует ЮKassa (`"N.NN"`). Перечни `vat_code`,
`payment_subject`, `payment_mode`, `tax_system_code` взяты из
`references/receipt-enums.md`, значения не выдумываются.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

_CENT = Decimal("0.01")
_TOLERANCE = Decimal("0.005")
_CURRENCY = "RUB"
_MAX_DESCRIPTION = 128

# Перечни значений — строго по references/receipt-enums.md.
VAT_CODES: frozenset[int] = frozenset(range(1, 13))
TAX_SYSTEM_CODES: frozenset[int] = frozenset(range(1, 7))
PAYMENT_SUBJECTS: frozenset[str] = frozenset(
    {
        "commodity",
        "excise",
        "job",
        "service",
        "payment",
        "casino",
        "gambling_bet",
        "gambling_prize",
        "lottery",
        "lottery_prize",
        "intellectual_activity",
        "agent_commission",
        "property_right",
        "non_operating_gain",
        "insurance_premium",
        "sales_tax",
        "resort_fee",
        "another",
        "marked",
        "non_marked",
        "marked_excise",
        "non_marked_excise",
        "fine",
        "tax",
        "lien",
        "cost",
        "agent_withdrawals",
        "pension_insurance_without_payouts",
        "pension_insurance_with_payouts",
        "health_insurance_without_payouts",
        "health_insurance_with_payouts",
        "health_insurance",
    }
)
PAYMENT_MODES: frozenset[str] = frozenset(
    {
        "full_prepayment",
        "partial_prepayment",
        "advance",
        "full_payment",
        "partial_payment",
        "credit",
        "credit_payment",
    }
)

# Демо-продавец на УСН без НДС (см. рекомендацию в receipt-enums.md).
DEFAULT_VAT_CODE = 1


class ReceiptValidationError(ValueError):
    """Данные чека не проходят fail-closed валидацию."""


@dataclass(frozen=True)
class ReceiptLine:
    """Позиция чека: описание, количество и ИТОГ строки в рублях.

    `kind` — вид позиции: `lumber`/`piece` → товар, `service` → услуга.
    `amount` — ИТОГ строки (quantity × цена единицы), а не цена единицы.
    `unit_price` — цена за единицу, если известна (из `InvoiceLine`); иначе
    вычисляется как `amount / quantity` для целого количества.
    """

    description: str
    quantity: Decimal | int | float | str
    amount: Decimal | int | float | str
    kind: str = "commodity"
    unit_price: Decimal | int | float | str | None = None


def _to_decimal(value: Decimal | int | float | str) -> Decimal:
    """Привести число к Decimal через строку (без float-шума)."""
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _money(value: Decimal | int | float | str) -> Decimal:
    """Округлить деньги до копеек (half-up)."""
    return _to_decimal(value).quantize(_CENT, rounding=ROUND_HALF_UP)


def _money_str(value: Decimal | int | float | str) -> str:
    """Денежная строка ЮKassa: фиксированные 2 знака, точка-разделитель."""
    return format(_money(value), "f")


def _quantity_value(value: Decimal) -> int:
    """Количество как JSON-число: целое без дробной части.

    Живой `tools/list` хакатонного MCP объявляет `quantity` типом `number`;
    строка `"2"` отклоняется на входной валидации сервера, поэтому в чек
    уходит именно int.
    """
    return int(value)


def _truncate(text: str, limit: int = _MAX_DESCRIPTION) -> str:
    """Обрезать описание до лимита 54-ФЗ (128 символов)."""
    return text[:limit]


def _payment_subject(kind: str) -> str:
    """Признак предмета расчёта по виду позиции."""
    return "service" if kind == "service" else "commodity"


def normalize_phone(phone: str) -> str:
    """Привести телефон к E.164 без плюса (`79000000000`), иначе ошибка.

    Справочник хакатонного MCP ждёт телефон в `customer.contact` как
    `79000000000`: 11 цифр, ведущая 8 заменяется на 7. Произвольные цифры
    без телефонного рисунка чеком не считаются — `ReceiptValidationError`
    (fail-closed: чек с битым контактом провайдер всё равно отклонит).
    """
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) != 11 or digits[0] not in ("7", "8"):
        raise ReceiptValidationError(
            f"телефон покупателя не приводится к E.164: {phone!r}"
        )
    if digits[0] == "8":
        digits = "7" + digits[1:]
    return digits


def _customer(email: str | None, phone: str | None) -> dict[str, str]:
    """Объект `customer`: email как есть, телефон — в E.164 без плюса."""
    customer: dict[str, str] = {}
    if email:
        customer["email"] = email
    if phone:
        customer["phone"] = normalize_phone(phone)
    return customer


def _normalize(line: ReceiptLine) -> tuple[Decimal, Decimal]:
    """Нормализовать позицию в (целое quantity, цена единицы).

    Целое количество → amount = цена единицы (`unit_price`, иначе
    `итог / quantity`). Дробное количество → quantity=1, amount=итог строки
    (правило owner: дробные услуги одной единицей). Количество <= 0 и
    нечисло — `ReceiptValidationError`.
    """
    quantity = _to_decimal(line.quantity)
    if quantity <= 0:
        raise ReceiptValidationError(
            f"количество позиции должно быть > 0, получено {quantity}"
        )
    if quantity == quantity.to_integral_value():
        if line.unit_price is not None:
            unit_amount = _money(line.unit_price)
        else:
            unit_amount = _money(_to_decimal(line.amount) / quantity)
        return quantity, unit_amount
    # Дробное количество: одна единица, сумма строки целиком.
    return Decimal("1"), _money(line.amount)


def _build_item(
    description: str,
    quantity: Decimal,
    unit_amount: Decimal,
    *,
    payment_subject: str,
    payment_mode: str,
    vat_code: int,
) -> dict[str, Any]:
    """Одна позиция чека: quantity целое, amount — цена единицы (тег 1079)."""
    return {
        "description": _truncate(description),
        "quantity": _quantity_value(quantity),
        "amount": {"value": _money_str(unit_amount), "currency": _CURRENCY},
        "vat_code": vat_code,
        "payment_subject": payment_subject,
        "payment_mode": payment_mode,
        "measure": "piece",
    }


def _validate_normalize(
    lines: Sequence[ReceiptLine],
    total_rub: Decimal | int | float | str,
    *,
    customer_email: str | None,
    customer_phone: str | None,
    vat_code: int,
    tax_system_code: int | None,
) -> list[tuple[ReceiptLine, Decimal, Decimal]]:
    """Проверить инвариант Σ(quantity×amount) == суммы операции.

    Возвращает нормализованные строки `(line, quantity, unit_amount)`.
    """
    if not lines:
        raise ReceiptValidationError("чек не может быть без позиций")
    normalized: list[tuple[ReceiptLine, Decimal, Decimal]] = []
    running = Decimal("0")
    for line in lines:
        if not line.description or not line.description.strip():
            raise ReceiptValidationError("описание позиции не может быть пустым")
        quantity, unit_amount = _normalize(line)
        if unit_amount < 0:
            raise ReceiptValidationError(
                f"цена единицы не может быть отрицательной: {unit_amount}"
            )
        running += quantity * unit_amount
        normalized.append((line, quantity, unit_amount))
    amount = _to_decimal(total_rub)
    if amount <= 0:
        raise ReceiptValidationError(f"сумма чека должна быть > 0, получено {amount}")
    if abs(running - amount) > _TOLERANCE:
        raise ReceiptValidationError(
            f"Σ(quantity×amount) = {running} не совпадает с суммой операции {amount}"
        )
    if not customer_email and not customer_phone:
        raise ReceiptValidationError(
            "нужен email или телефон покупателя для отправки чека"
        )
    if vat_code not in VAT_CODES:
        raise ReceiptValidationError(f"недопустимый vat_code: {vat_code}")
    # Справочник хакатонного MCP требует tax_system_code в каждом чеке:
    # пропуск значения — отказ провайдера, поэтому падаем fail-closed здесь.
    if tax_system_code is None:
        raise ReceiptValidationError("tax_system_code обязателен для чека")
    if tax_system_code not in TAX_SYSTEM_CODES:
        raise ReceiptValidationError(
            f"недопустимый tax_system_code: {tax_system_code}"
        )
    return normalized


def _finalize(
    items: list[dict[str, Any]],
    *,
    customer_email: str | None,
    customer_phone: str | None,
    tax_system_code: int | None,
) -> dict[str, Any]:
    """Собрать объект `receipt` из готовых позиций и покупателя."""
    return {
        "customer": _customer(customer_email, customer_phone),
        "items": items,
        "internet": True,
        "tax_system_code": tax_system_code,
    }


def receipt_lines_from_cart(items: Sequence[Any]) -> list[ReceiptLine]:
    """Адаптер позиций корзины (`CartItem`) в строки чека.

    Берёт `item.kind`, `item.line.description`, `item.line.quantity`,
    `item.line.amount` (итог строки) и `item.line.unit_price` (если есть).
    Дактайпинг, чтобы модуль не зависел от слоя портов.
    """
    result: list[ReceiptLine] = []
    for item in items:
        line = item.line
        result.append(
            ReceiptLine(
                description=str(line.description),
                quantity=line.quantity,
                amount=line.amount,
                kind=str(item.kind),
                unit_price=getattr(line, "unit_price", None),
            )
        )
    return result


def build_payment_receipt(
    lines: Sequence[ReceiptLine],
    amount_rub: Decimal | int | float | str,
    *,
    customer_email: str | None = None,
    customer_phone: str | None = None,
    tax_system_code: int | None,
    vat_code: int = DEFAULT_VAT_CODE,
) -> dict[str, Any]:
    """Объект `receipt` для `create_payment`: полная оплата онлайн.

    `tax_system_code` обязателен (справочник хакатонного MCP): None —
    `ReceiptValidationError`. `payment_mode` — `full_payment` (полный
    расчёт), `payment_subject` — `commodity` для товара и `service` для
    услуги. Для целого количества `amount` — цена единицы; для дробной
    услуги — quantity=1, amount=итог строки. Инвариант
    Σ(quantity×amount) == `amount_rub`.
    """
    normalized = _validate_normalize(
        lines,
        amount_rub,
        customer_email=customer_email,
        customer_phone=customer_phone,
        vat_code=vat_code,
        tax_system_code=tax_system_code,
    )
    items = [
        _build_item(
            line.description,
            quantity,
            unit_amount,
            payment_subject=_payment_subject(line.kind),
            payment_mode="full_payment",
            vat_code=vat_code,
        )
        for line, quantity, unit_amount in normalized
    ]
    return _finalize(
        items,
        customer_email=customer_email,
        customer_phone=customer_phone,
        tax_system_code=tax_system_code,
    )


def build_deposit_receipt(
    description: str,
    deposit_rub: Decimal | int | float | str,
    *,
    customer_email: str | None = None,
    customer_phone: str | None = None,
    tax_system_code: int | None,
    vat_code: int = DEFAULT_VAT_CODE,
) -> dict[str, Any]:
    """Объект `receipt` для депозита/аванса: одна строка, `payment_mode=advance`.

    `tax_system_code` обязателен (как и у остальных билдеров).
    `payment_subject` — `payment` («Платеж» по receipt-enums.md): в перечне
    нет отдельного значения «аванс», а `payment` описывает приём денег без
    конкретного товара/услуги — ближайшая по смыслу семантика для депозита.
    Количество — 1, `amount` (цена единицы) равна сумме депозита.
    """
    line = ReceiptLine(description=description, quantity=1, amount=deposit_rub)
    _validate_normalize(
        [line],
        deposit_rub,
        customer_email=customer_email,
        customer_phone=customer_phone,
        vat_code=vat_code,
        tax_system_code=tax_system_code,
    )
    item = _build_item(
        description,
        Decimal("1"),
        _money(deposit_rub),
        payment_subject="payment",
        payment_mode="advance",
        vat_code=vat_code,
    )
    return _finalize(
        [item],
        customer_email=customer_email,
        customer_phone=customer_phone,
        tax_system_code=tax_system_code,
    )


def build_refund_receipt(
    original_lines: Sequence[ReceiptLine],
    refund_rub: Decimal | int | float | str,
    *,
    customer_email: str | None = None,
    customer_phone: str | None = None,
    tax_system_code: int | None,
    vat_code: int = DEFAULT_VAT_CODE,
    full_refund: bool,
    partial_description: str | None = None,
) -> dict[str, Any]:
    """Объект `receipt` для `create_refund`.

    Полный возврат (`refund_rub == итог исходного чека`) — зеркальные строки
    исходного чека (то же целое quantity и та же цена единицы). Частичный —
    одна строка quantity=1, amount=сумма возврата; описание по умолчанию
    «Возврат: <первая позиция>», `partial_description` задаёт своё (HITL
    передаёт «Возврат по заказу <short>»). Инвариант
    Σ(quantity×amount) == `refund_rub` сохраняется fail-closed.
    """
    if not original_lines:
        raise ReceiptValidationError("исходный чек пуст — нечего возвращать")

    if full_refund:
        normalized = _validate_normalize(
            original_lines,
            refund_rub,
            customer_email=customer_email,
            customer_phone=customer_phone,
            vat_code=vat_code,
            tax_system_code=tax_system_code,
        )
        items = [
            _build_item(
                line.description,
                quantity,
                unit_amount,
                payment_subject=_payment_subject(line.kind),
                payment_mode="full_payment",
                vat_code=vat_code,
            )
            for line, quantity, unit_amount in normalized
        ]
    else:
        first = original_lines[0]
        description = (
            partial_description
            if partial_description is not None
            else f"Возврат: {first.description}"
        )
        partial_line = ReceiptLine(
            description=description,
            quantity=1,
            amount=refund_rub,
            kind=first.kind,
        )
        _validate_normalize(
            [partial_line],
            refund_rub,
            customer_email=customer_email,
            customer_phone=customer_phone,
            vat_code=vat_code,
            tax_system_code=tax_system_code,
        )
        item = _build_item(
            description,
            Decimal("1"),
            _money(refund_rub),
            payment_subject=_payment_subject(first.kind),
            payment_mode="full_payment",
            vat_code=vat_code,
        )
        items = [item]

    return _finalize(
        items,
        customer_email=customer_email,
        customer_phone=customer_phone,
        tax_system_code=tax_system_code,
    )