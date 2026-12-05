"""Детерминированный калькулятор заказа пиломатериалов.

Покрытие (терраса/пол) считается по формулам с зазором и запасом на подрезку;
цены строк счёта канонизируются в штуках, чтобы сумма не зависела от единицы счёта.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated

from pydantic import BaseModel, Field

from app.catalog import LumberItem, PieceGood, Service
from app.units import Dimensions, MissingDimensionsError, Unit, ceil_exact, convert_price

ORIENTATION_ALONG_LENGTH = "along_length"
ORIENTATION_ALONG_WIDTH = "along_width"

_CENT = Decimal("0.01")


class CoverageParams(BaseModel):
    """Параметры расчёта покрытия. Дефолты — рекомендуемые, клиент может менять."""

    gap_mm: float = Field(default=5.0, ge=0)
    waste: float = Field(default=0.10, ge=0, le=1)
    lengths_mm: list[Annotated[int, Field(gt=0)]] | None = None
    orientation: str = "auto"


@dataclass(frozen=True)
class CoveragePlan:
    """Результат расчёта покрытия."""

    pieces_by_length: dict[int, int]
    total_pieces: int
    actual_sq: float
    actual_cu: float
    params_used: CoverageParams
    orientation: str


class InvoiceLine(BaseModel):
    """Строка счёта.

    `canonical_amount` — сумма строки, посчитанная через штуки (канон),
    не зависящая от выбранной единицы счёта.
    """

    quantity: float
    unit: Unit
    unit_price: float
    amount: float
    canonical_amount: float
    description: str


def round2(value: float) -> float:
    """Округление готового значения до копеек (2 знака), half-up."""
    return float(Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP))


def _canonical_amount(pieces: int, price_pi: float) -> float:
    """Канон строки: точное Decimal-произведение штук на цену за штуку, half-up.

    Float-произведение теряет полукопейку на «ровных» тай-ках (361×80.505),
    поэтому аудит-эталон считаем в Decimal, а не через round2(float).
    """
    product = Decimal(str(pieces)) * Decimal(str(price_pi))
    return float(product.quantize(_CENT, rounding=ROUND_HALF_UP))


def rows_count(side_m: float, board_width_m: float, gap_m: float) -> int:
    """Число рядов досок по стороне: зазор после последнего ряда не считаем."""
    return ceil_exact((side_m + gap_m) / (board_width_m + gap_m))


def _pieces_in_row(side_m: float, board_length_m: float) -> int:
    """Число досок в ряду по стороне вдоль доски."""
    return ceil_exact(side_m / board_length_m)


def _evaluate_orientation(
    length_m: float,
    width_m: float,
    item: LumberItem,
    params: CoverageParams,
    orientation: str,
    lengths_mm: list[int],
) -> tuple[int, float, int, int]:
    """Оценить одну ориентацию: (base-штуки, остаток длины, ряды, длина доски)."""
    gap_m = params.gap_mm / 1000.0
    board_width_m = item.width_mm / 1000.0
    if orientation == ORIENTATION_ALONG_LENGTH:
        rows = rows_count(width_m, board_width_m, gap_m)
        side_along = length_m
    else:
        rows = rows_count(length_m, board_width_m, gap_m)
        side_along = width_m

    best: tuple[int, float, int, int] | None = None
    for length in lengths_mm:
        board_length_m = length / 1000.0
        per_row = _pieces_in_row(side_along, board_length_m)
        base = rows * per_row
        # Остаток плана: суммарная длина досок минус покрываемая сторона.
        remainder = base * board_length_m - rows * side_along
        candidate = (base, remainder, rows, length)
        if best is None or candidate[:2] < best[:2]:
            best = candidate
    if best is None:
        raise ValueError("Не заданы длины досок для расчёта покрытия")
    return best


def plan_coverage(
    length_m: float,
    width_m: float,
    item: LumberItem,
    params: CoverageParams | None = None,
) -> CoveragePlan:
    """Рассчитать покрытие прямоугольника досками позиции `item`."""
    if length_m < 0 or width_m < 0:
        raise ValueError(
            f"Размеры покрытия не могут быть отрицательными: {length_m}×{width_m} м"
        )
    params = params or CoverageParams()
    lengths_mm = params.lengths_mm or item.lengths_mm
    if not lengths_mm:
        raise ValueError("Не заданы длины досок для расчёта покрытия")

    if params.orientation == "auto":
        orientations = [ORIENTATION_ALONG_LENGTH, ORIENTATION_ALONG_WIDTH]
    elif params.orientation in (ORIENTATION_ALONG_LENGTH, ORIENTATION_ALONG_WIDTH):
        orientations = [params.orientation]
    else:
        raise ValueError(f"Неизвестная ориентация: {params.orientation!r}")

    best: tuple[int, float, int, int, str] | None = None
    for orientation in orientations:
        base, remainder, rows, length = _evaluate_orientation(
            length_m, width_m, item, params, orientation, lengths_mm
        )
        candidate = (base, remainder, rows, length, orientation)
        if best is None or candidate[:2] < best[:2]:
            best = candidate
    if best is None:
        raise RuntimeError("Не удалось выбрать ориентацию покрытия")
    base, _remainder, _rows, length, orientation = best

    total_pieces = ceil_exact(base * (1.0 + params.waste))
    dims = item.dimensions(length)
    actual_sq = total_pieces * dims.area_m2()
    actual_cu = total_pieces * dims.volume_m3()

    return CoveragePlan(
        pieces_by_length={length: total_pieces},
        total_pieces=total_pieces,
        actual_sq=actual_sq,
        actual_cu=actual_cu,
        params_used=params,
        orientation=orientation,
    )


def _lumber_description(item: LumberItem, length_mm: int) -> str:
    """Составное описание доски: имя, габариты, сорт, влажность."""
    return (
        f"{item.name} {item.thickness_mm:g}*{item.width_mm:g}*{length_mm}мм, "
        f"сорт {item.grade}, {item.moisture}"
    )


def _item_price_pi(item: LumberItem | PieceGood, dims: Dimensions | None) -> float:
    """Цена за штуку для позиции каталога."""
    if isinstance(item, PieceGood):
        return float(item.price_rub)
    if dims is None:
        raise MissingDimensionsError("Для перевода цены нужны габариты доски")
    return convert_price(float(item.price_rub), item.price_unit, Unit.PI, dims)


def price_line(
    item: LumberItem | PieceGood,
    pieces: int,
    invoice_unit: Unit | str = Unit.PI,
    length_mm: int | None = None,
) -> InvoiceLine:
    """Строка счёта для позиции каталога в выбранной единице.

    Канон суммы — `pieces * цена_за_штуку`; в альтернативной единице
    количество берётся полной точности, а цена за единицу округляется до копеек.
    """
    invoice_unit = Unit(invoice_unit)
    if pieces < 0:
        raise ValueError(f"Количество штук не может быть отрицательным: {pieces}")

    if isinstance(item, PieceGood):
        if invoice_unit is not Unit.PI:
            raise MissingDimensionsError(
                f"Штучный товар {item.sku!r} продаётся только в штуках"
            )
        canonical = _canonical_amount(pieces, float(item.price_rub))
        return InvoiceLine(
            quantity=float(pieces),
            unit=Unit.PI,
            unit_price=round2(float(item.price_rub)) if pieces else 0.0,
            amount=canonical,
            canonical_amount=canonical,
            description=item.name,
        )

    length = length_mm if length_mm is not None else item.lengths_mm[0]
    if length <= 0:
        raise ValueError(f"Длина доски должна быть положительной: {length} мм")
    dims = item.dimensions(length)
    price_pi = _item_price_pi(item, dims)
    canonical = _canonical_amount(pieces, price_pi)
    description = _lumber_description(item, length)

    if pieces == 0:
        return InvoiceLine(
            quantity=0.0,
            unit=invoice_unit,
            unit_price=0.0,
            amount=0.0,
            canonical_amount=0.0,
            description=description,
        )

    if invoice_unit is Unit.PI:
        unit_price = round2(price_pi)
        return InvoiceLine(
            quantity=float(pieces),
            unit=Unit.PI,
            unit_price=unit_price,
            amount=round2(pieces * unit_price),
            canonical_amount=canonical,
            description=description,
        )

    if invoice_unit is Unit.SQ:
        quantity = pieces * dims.area_m2()
    else:
        quantity = pieces * dims.volume_m3()
    unit_price = round2(canonical / quantity)
    amount = round2(quantity * unit_price)
    return InvoiceLine(
        quantity=quantity,
        unit=invoice_unit,
        unit_price=unit_price,
        amount=amount,
        canonical_amount=canonical,
        description=description,
    )


def service_lines(
    dims: Dimensions | None,
    pieces: int,
    services: list[Service],
) -> list[InvoiceLine]:
    """Строки счёта по услугам — считаются от фактических (ceil) штук."""
    if pieces < 0:
        raise ValueError(f"Количество штук не может быть отрицательным: {pieces}")
    lines: list[InvoiceLine] = []
    for service in services:
        if service.price_unit is Unit.PI:
            quantity = float(pieces)
        elif service.price_unit is Unit.SQ:
            if dims is None:
                raise MissingDimensionsError(
                    f"Услуга {service.sku!r} считается в м², нужны габариты доски"
                )
            quantity = pieces * dims.area_m2()
        else:
            if dims is None:
                raise MissingDimensionsError(
                    f"Услуга {service.sku!r} считается в м³, нужны габариты доски"
                )
            quantity = pieces * dims.volume_m3()
        unit_price = round2(float(service.price_rub))
        amount = round2(quantity * unit_price)
        lines.append(
            InvoiceLine(
                quantity=quantity,
                unit=service.price_unit,
                unit_price=unit_price,
                amount=amount,
                canonical_amount=amount,
                description=service.name,
            )
        )
    return lines


def order_total(lines: list[InvoiceLine]) -> float:
    """Итог заказа: сумма строк, округлённая до копеек."""
    return round2(sum(line.amount for line in lines))


_ORIENTATION_LABELS = {
    ORIENTATION_ALONG_LENGTH: "доска вдоль длины",
    ORIENTATION_ALONG_WIDTH: "доска вдоль ширины",
}


def invoice_comment(
    params_used: CoverageParams,
    orientation: str,
    client_reason: str | None = None,
    length_mm: int | None = None,
    total_pieces: int | None = None,
) -> str:
    """Человекочитаемый комментарий к счёту с параметрами расчёта.

    Если переданы выбранная длина и итоговое число штук, они попадают в текст —
    ровно то, что клиент видит в строке счёта.
    """
    lengths = params_used.lengths_mm
    lengths_text = ", ".join(str(length) for length in lengths) if lengths else "из каталога"
    waste_pct = params_used.waste * 100
    orientation_text = _ORIENTATION_LABELS.get(orientation, orientation)
    comment = (
        f"Количество посчитано исходя из зазора {params_used.gap_mm:g} мм, "
        f"запаса {waste_pct:g}%, длины {lengths_text} мм, ориентации «{orientation_text}»."
    )
    if length_mm is not None:
        comment += f" Выбранная длина доски: {length_mm} мм."
    if total_pieces is not None:
        comment += f" Итого к отгрузке: {total_pieces} шт."
    if client_reason:
        comment += f" Клиент изменил параметры расчёта, потому что: {client_reason}."
    return comment