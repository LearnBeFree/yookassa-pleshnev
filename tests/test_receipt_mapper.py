"""Тесты детерминированного маппера чека 54-ФЗ.

Семантика: `items.amount` — цена единицы (тег 1079), `items.quantity` —
целое количество; сумма чека = Σ(quantity×amount). Дробная услуга идёт
строкой quantity=1, amount=итог строки.

Покрывают полный платёж (товар+услуга), депозит-аванс, полный/частичный
возврат, дробную услугу, растрирование суммы, отсутствие покупателя,
обрезку описания, формат денег и валидность enum-значений.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.receipt_mapper import (
    PAYMENT_MODES,
    PAYMENT_SUBJECTS,
    TAX_SYSTEM_CODES,
    VAT_CODES,
    ReceiptLine,
    ReceiptValidationError,
    build_deposit_receipt,
    build_payment_receipt,
    build_refund_receipt,
    receipt_lines_from_cart,
)

EMAIL = "buyer@example.com"
TAX = 2


def _charge_total(receipt: dict) -> Decimal:
    """Сумма чека: Σ(quantity × amount.value) по всем items."""
    total = Decimal("0")
    for item in receipt["items"]:
        total += Decimal(item["quantity"]) * Decimal(item["amount"]["value"])
    return total


def test_full_payment_commodity_and_service() -> None:
    lines = [
        ReceiptLine("Доска террасная", 10, 12144),
        ReceiptLine("Покраска", 2.5, 5000, kind="service"),
    ]
    receipt = build_payment_receipt(
        lines, 17144, customer_email=EMAIL, vat_code=1, tax_system_code=2
    )

    assert receipt["customer"] == {"email": EMAIL}
    assert receipt["internet"] is True
    assert receipt["tax_system_code"] == 2

    commodity, service = receipt["items"]
    assert commodity["payment_subject"] == "commodity"
    assert commodity["payment_mode"] == "full_payment"
    assert commodity["quantity"] == 10
    # amount — цена единицы: 12144 / 10.
    assert commodity["amount"] == {"value": "1214.40", "currency": "RUB"}
    assert commodity["vat_code"] == 1
    assert commodity["measure"] == "piece"

    assert service["payment_subject"] == "service"
    # Дробная услуга нормализуется в quantity=1, amount=итог строки.
    assert service["quantity"] == 1
    assert service["amount"]["value"] == "5000.00"

    assert _charge_total(receipt) == Decimal("17144.00")


def test_integer_quantity_uses_unit_price() -> None:
    """27 досок × 450 ₽ → quantity=27, amount=450.00, сумма 12150."""
    receipt = build_payment_receipt(
        [ReceiptLine("Доска", 27, 12150, unit_price=450)], 12150,
        customer_email=EMAIL,
        tax_system_code=TAX,
    )
    item = receipt["items"][0]
    assert item["quantity"] == 27
    assert item["amount"]["value"] == "450.00"
    assert _charge_total(receipt) == Decimal("12150.00")


def test_integer_quantity_derives_unit_price_from_total() -> None:
    """Без unit_price цена единицы выводится как итог / количество."""
    receipt = build_payment_receipt(
        [ReceiptLine("Доска", 27, 12150)], 12150, customer_email=EMAIL, tax_system_code=TAX
    )
    item = receipt["items"][0]
    assert item["quantity"] == 27
    assert item["amount"]["value"] == "450.00"
    assert _charge_total(receipt) == Decimal("12150.00")


def test_fractional_service_collapses_to_single_unit() -> None:
    """14.04 м² × 100 ₽ = 1404 ₽ → quantity=1, amount=1404.00."""
    receipt = build_payment_receipt(
        [ReceiptLine("Покраска", Decimal("14.04"), 1404, kind="service")],
        1404,
        customer_email=EMAIL,
        tax_system_code=TAX,
    )
    item = receipt["items"][0]
    assert item["payment_subject"] == "service"
    assert item["quantity"] == 1
    assert item["amount"]["value"] == "1404.00"
    assert _charge_total(receipt) == Decimal("1404.00")


def test_mixed_cart_reconciles_to_kopeck() -> None:
    """Товар+услуга: 27×450 + 14.04×100 сходится до копейки."""
    lines = [
        ReceiptLine("Доска", 27, 12150, unit_price=450),
        ReceiptLine("Покраска", Decimal("14.04"), 1404, kind="service"),
    ]
    receipt = build_payment_receipt(lines, 13554, customer_email=EMAIL, tax_system_code=TAX)
    assert _charge_total(receipt) == Decimal("13554.00")
    assert [item["quantity"] for item in receipt["items"]] == [27, 1]


def test_deposit_receipt_advance() -> None:
    receipt = build_deposit_receipt(
        "Аванс по заказу №123", 5000, customer_phone="+79001234567", tax_system_code=TAX
    )
    item = receipt["items"][0]

    assert receipt["customer"] == {"phone": "79001234567"}
    assert len(receipt["items"]) == 1
    assert item["payment_mode"] == "advance"
    assert item["payment_subject"] == "payment"
    assert item["quantity"] == 1
    assert item["amount"] == {"value": "5000.00", "currency": "RUB"}
    assert _charge_total(receipt) == Decimal("5000.00")


def test_full_refund_mirrors_original_lines() -> None:
    original = [
        ReceiptLine("Доска террасная", 10, 12144),
        ReceiptLine("Покраска", 1, 5000, kind="service"),
    ]
    receipt = build_refund_receipt(
        original, 17144, customer_email=EMAIL, tax_system_code=TAX, full_refund=True
    )
    items = receipt["items"]

    assert [item["quantity"] for item in items] == [10, 1]
    assert [item["amount"]["value"] for item in items] == ["1214.40", "5000.00"]
    assert items[0]["payment_subject"] == "commodity"
    assert items[1]["payment_subject"] == "service"
    assert _charge_total(receipt) == Decimal("17144.00")


def test_partial_refund_single_line() -> None:
    original = [ReceiptLine("Доска террасная", 10, 12144)]
    receipt = build_refund_receipt(
        original, 500, customer_email=EMAIL, tax_system_code=TAX, full_refund=False
    )
    items = receipt["items"]

    assert len(items) == 1
    assert items[0]["amount"]["value"] == "500.00"
    assert items[0]["quantity"] == 1
    assert items[0]["payment_subject"] == "commodity"
    assert items[0]["payment_mode"] == "full_payment"
    assert _charge_total(receipt) == Decimal("500.00")


def test_charge_total_mismatch_rejected() -> None:
    """Σ(quantity×amount) ≠ сумма операции → ошибка."""
    lines = [ReceiptLine("Доска", 2, 900, unit_price=400)]  # 2×400 = 800
    with pytest.raises(ReceiptValidationError):
        build_payment_receipt(lines, 900, customer_email=EMAIL, tax_system_code=TAX)


def test_amount_mismatch_rejected() -> None:
    with pytest.raises(ReceiptValidationError):
        build_payment_receipt(
            [ReceiptLine("Доска", 1, 100)], 200, customer_email=EMAIL, tax_system_code=TAX
        )


def test_missing_customer_rejected() -> None:
    with pytest.raises(ReceiptValidationError):
        build_payment_receipt(
            [ReceiptLine("Доска", 1, 100)], 100, tax_system_code=TAX
        )


def test_non_positive_quantity_rejected() -> None:
    with pytest.raises(ReceiptValidationError):
        build_payment_receipt(
            [ReceiptLine("Доска", 0, 100)], 100, customer_email=EMAIL, tax_system_code=TAX
        )


def test_description_truncated_to_128() -> None:
    long_description = "ж" * 200
    receipt = build_payment_receipt(
        [ReceiptLine(long_description, 1, 100)], 100, customer_email=EMAIL, tax_system_code=TAX
    )
    assert len(receipt["items"][0]["description"]) == 128


def test_money_rounding_half_up() -> None:
    receipt = build_payment_receipt(
        [ReceiptLine("Позиция", 1, Decimal("99.999"))],
        Decimal("100.00"),
        customer_email=EMAIL,
        tax_system_code=TAX,
    )
    assert receipt["items"][0]["amount"]["value"] == "100.00"


def test_zero_amount_rejected() -> None:
    with pytest.raises(ReceiptValidationError):
        build_payment_receipt(
            [ReceiptLine("Ноль", 1, 0)],
            0,
            customer_email=EMAIL,
            tax_system_code=TAX,
        )


def test_vat_and_tax_system_enums() -> None:
    for code in VAT_CODES:
        receipt = build_payment_receipt(
            [ReceiptLine("Позиция", 1, 100)],
            100,
            customer_email=EMAIL,
            vat_code=code,
            tax_system_code=TAX,
        )
        assert receipt["items"][0]["vat_code"] == code
    with pytest.raises(ReceiptValidationError):
        build_payment_receipt(
            [ReceiptLine("Позиция", 1, 100)],
            100,
            customer_email=EMAIL,
            vat_code=13,
            tax_system_code=TAX,
        )

    assert TAX_SYSTEM_CODES == frozenset(range(1, 7))
    for code in TAX_SYSTEM_CODES:
        receipt = build_payment_receipt(
            [ReceiptLine("Позиция", 1, 100)],
            100,
            customer_email=EMAIL,
            tax_system_code=code,
        )
        assert receipt["tax_system_code"] == code
    with pytest.raises(ReceiptValidationError):
        build_payment_receipt(
            [ReceiptLine("Позиция", 1, 100)],
            100,
            customer_email=EMAIL,
            tax_system_code=7,
        )


def test_tax_system_code_is_required() -> None:
    """tax_system_code обязателен: None — fail-closed, а не чек без тега."""
    with pytest.raises(ReceiptValidationError, match="tax_system_code"):
        build_payment_receipt(
            [ReceiptLine("Позиция", 1, 100)],
            100,
            customer_email=EMAIL,
            tax_system_code=None,
        )
    # Параметр обязателен и на уровне сигнатуры: без него — TypeError.
    with pytest.raises(TypeError):
        build_payment_receipt(  # type: ignore[call-arg]
            [ReceiptLine("Позиция", 1, 100)], 100, customer_email=EMAIL
        )


def test_enum_values_match_reference() -> None:
    receipt = build_payment_receipt(
        [ReceiptLine("Позиция", 1, 100)], 100, customer_email=EMAIL, tax_system_code=TAX
    )
    item = receipt["items"][0]
    assert item["payment_subject"] in PAYMENT_SUBJECTS
    assert item["payment_mode"] in PAYMENT_MODES
    assert item["vat_code"] in VAT_CODES


def test_receipt_lines_from_cart_adapter() -> None:
    class _Line:
        description = "Доска террасная"
        quantity = 10.0
        amount = 12144.0
        unit_price = 1214.4

    class _Item:
        kind = "lumber"
        line = _Line()

    lines = receipt_lines_from_cart([_Item()])
    assert len(lines) == 1
    assert lines[0].kind == "lumber"
    assert lines[0].description == "Доска террасная"

    receipt = build_payment_receipt(lines, 12144, customer_email=EMAIL, tax_system_code=TAX)
    assert receipt["items"][0]["payment_subject"] == "commodity"
    assert receipt["items"][0]["quantity"] == 10
    assert receipt["items"][0]["amount"]["value"] == "1214.40"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+7 (900) 123-45-67", "79001234567"),
        ("8-900-123-45-67", "79001234567"),
        ("79001234567", "79001234567"),
        ("89001234567", "79001234567"),
    ],
)
def test_phone_normalized_to_e164(raw: str, expected: str) -> None:
    """Телефон в чеке — E.164 без плюса (формат справочника хакатонного MCP)."""
    receipt = build_payment_receipt(
        [ReceiptLine("Позиция", 1, 100)],
        100,
        customer_phone=raw,
        tax_system_code=TAX,
    )
    assert receipt["customer"]["phone"] == expected


@pytest.mark.parametrize("raw", ["12345", "абв", "9001234567", "+1 202 555 0143"])
def test_invalid_phone_fails_closed(raw: str) -> None:
    """Неприводимый телефон — чек не строится (ReceiptValidationError)."""
    with pytest.raises(ReceiptValidationError):
        build_payment_receipt(
            [ReceiptLine("Позиция", 1, 100)],
            100,
            customer_phone=raw,
            tax_system_code=TAX,
        )


def test_partial_refund_custom_description() -> None:
    """Частичный возврат может нести своё описание («Возврат по заказу …»)."""
    original = [ReceiptLine("Доска", 10, 12144)]
    receipt = build_refund_receipt(
        original,
        3000,
        customer_email=EMAIL,
        tax_system_code=TAX,
        full_refund=False,
        partial_description="Возврат по заказу order-hi",
    )
    assert receipt["items"][0]["description"] == "Возврат по заказу order-hi"
    assert receipt["items"][0]["amount"]["value"] == "3000.00"
    assert _charge_total(receipt) == Decimal("3000.00")