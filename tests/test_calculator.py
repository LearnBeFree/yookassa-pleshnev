"""Тесты калькулятора: покрытие, строки счёта, итог, комментарий."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.calculator import (
    ORIENTATION_ALONG_LENGTH,
    CoverageParams,
    CoveragePlan,
    invoice_comment,
    order_total,
    plan_coverage,
    price_line,
    round2,
    rows_count,
    service_lines,
)
from app.catalog import LumberItem, PieceGood, Service
from app.units import Dimensions, MissingDimensionsError, Unit, pieces_ceil

TOL = 1e-9


@pytest.fixture
def terrace_plan(deck: LumberItem) -> CoveragePlan:
    params = CoverageParams(gap_mm=5.0, waste=0.10, lengths_mm=[3000, 4000, 6000])
    return plan_coverage(4.0, 3.0, deck, params)


def test_coverage_orientation_and_length(terrace_plan: CoveragePlan) -> None:
    assert terrace_plan.orientation == ORIENTATION_ALONG_LENGTH
    assert terrace_plan.pieces_by_length == {4000: 24}


def test_coverage_pieces(terrace_plan: CoveragePlan) -> None:
    assert terrace_plan.total_pieces == 24


def test_coverage_actual_areas(terrace_plan: CoveragePlan) -> None:
    assert terrace_plan.actual_sq == pytest.approx(13.44, abs=TOL)
    assert terrace_plan.actual_cu == pytest.approx(0.6048, abs=TOL)


def test_coverage_default_params(deck: LumberItem) -> None:
    plan = plan_coverage(4.0, 3.0, deck)
    assert plan.params_used.gap_mm == 5.0
    assert plan.params_used.waste == 0.10
    assert plan.total_pieces == 24


def test_coverage_forced_orientation(deck: LumberItem) -> None:
    params = CoverageParams(orientation="along_width")
    plan = plan_coverage(4.0, 3.0, deck, params)
    assert plan.orientation == "along_width"
    # вдоль ширины: 4 м / 0.14 м = 28 рядов, 3 м / 4 м → 1 доска в ряду,
    # base = 28, с запасом 10% → ceil(28 * 1.1) = 31
    assert plan.total_pieces == 31


def test_coverage_zero_area(deck: LumberItem) -> None:
    plan = plan_coverage(0.0, 0.0, deck)
    assert plan.total_pieces == 0
    line = price_line(deck, plan.total_pieces, Unit.PI, length_mm=4000)
    assert line.quantity == 0.0
    assert line.amount == 0.0


def test_coverage_negative_size_raises(deck: LumberItem) -> None:
    with pytest.raises(ValueError):
        plan_coverage(-1.0, 3.0, deck)
    with pytest.raises(ValueError):
        plan_coverage(4.0, -3.0, deck)


def test_material_line_canonical(deck: LumberItem) -> None:
    line = price_line(deck, 24, Unit.PI, length_mm=4000)
    assert line.quantity == 24
    assert line.unit is Unit.PI
    assert line.unit_price == 450.0
    assert line.amount == 10800.00
    assert line.canonical_amount == 10800.00
    assert "45*140*4000" in line.description
    assert "АБ" in line.description


def test_material_line_in_sq(deck: LumberItem) -> None:
    line = price_line(deck, 24, Unit.SQ, length_mm=4000)
    assert line.quantity == pytest.approx(13.44, abs=TOL)
    assert line.unit_price == 803.57
    assert line.amount == 10799.98
    assert line.canonical_amount == 10800.00


def test_material_line_in_cu(deck: LumberItem) -> None:
    line = price_line(deck, 24, Unit.CU, length_mm=4000)
    assert line.quantity == pytest.approx(0.6048, abs=TOL)
    assert line.unit_price == 17857.14
    assert line.amount == 10800.00
    assert line.canonical_amount == 10800.00


@pytest.mark.parametrize("unit", [Unit.PI, Unit.SQ, Unit.CU])
def test_line_drift_within_tolerance(deck: LumberItem, unit: Unit) -> None:
    canonical = price_line(deck, 24, Unit.PI, length_mm=4000).amount
    line = price_line(deck, 24, unit, length_mm=4000)
    assert line.canonical_amount == canonical
    assert abs(line.amount - canonical) <= 0.005 * line.quantity + 0.005 + 1e-9


@pytest.mark.parametrize("unit", [Unit.PI, Unit.SQ, Unit.CU])
def test_cu_priced_item_all_units(beam: LumberItem, unit: Unit) -> None:
    # Брус 100×100×3000: 0.03 м³/шт, 25000 ₽/м³ → 750 ₽/шт
    canonical = price_line(beam, 10, Unit.PI, length_mm=3000).amount
    assert canonical == 7500.00
    line = price_line(beam, 10, unit, length_mm=3000)
    assert line.unit is unit
    assert line.canonical_amount == canonical
    assert abs(line.amount - canonical) <= 0.005 * line.quantity + 0.005 + 1e-9
    assert line.amount == round2(line.quantity * line.unit_price)


@pytest.mark.parametrize("unit", [Unit.PI, Unit.SQ, Unit.CU])
def test_fractional_price_pi_cart_invariant(unit: Unit) -> None:
    # NF1: дробная цена за штуку (12345 ₽/м³ × 0.0081 м³ = 99.9945):
    # amount обязан равняться round(qty × unit_price) — так посчитает MCP.
    item = LumberItem(
        sku="TEST-45-90",
        name="Доска тестовая",
        thickness_mm=45,
        width_mm=90,
        lengths_mm=[2000],
        grade="А",
        moisture="сух",
        price_rub=12345,
        price_unit=Unit.CU,
    )
    line = price_line(item, 100, unit, length_mm=2000)
    if unit is Unit.PI:
        assert line.unit_price == 99.99
        assert line.amount == 9999.00
        assert line.canonical_amount == 9999.45
    assert line.amount == round2(line.quantity * line.unit_price)
    assert abs(line.amount - line.canonical_amount) <= 0.005 * line.quantity + 0.005 + 1e-9


def test_canonical_decimal_half_kopeck() -> None:
    # C-a: 361 × 80.505 = 29062.305 ровно; float-произведение даёт 29062.304999…
    # и потеряло бы полукопейку. Канон — Decimal half-up → 29062.31.
    item = LumberItem(
        sku="TEST-100-150",
        name="Брус тестовый",
        thickness_mm=100,
        width_mm=150,
        lengths_mm=[3000],
        grade="А",
        moisture="сух",
        price_rub=1789,
        price_unit=Unit.CU,
    )
    line = price_line(item, 361, Unit.PI, length_mm=3000)
    assert line.canonical_amount == 29062.31
    assert line.amount == round2(line.quantity * line.unit_price)


def test_lengths_and_prices_validation() -> None:
    with pytest.raises(ValidationError):
        CoverageParams(lengths_mm=[0])
    with pytest.raises(ValidationError):
        CoverageParams(lengths_mm=[4000, -3000])
    with pytest.raises(ValidationError):
        Service(sku="X", name="X", price_rub=-1, price_unit=Unit.SQ)
    with pytest.raises(ValidationError):
        PieceGood(sku="X", name="X", price_rub=-1)


def test_price_line_negative_length_raises(deck: LumberItem) -> None:
    with pytest.raises(ValueError):
        price_line(deck, 1, Unit.SQ, length_mm=-4000)


def test_service_lines_negative_pieces_raises(
    deck: LumberItem, paint: Service
) -> None:
    dims = deck.dimensions(4000)
    with pytest.raises(ValueError):
        service_lines(dims, -3, [paint])


def test_zero_piece_good_unit_price(screw: PieceGood) -> None:
    line = price_line(screw, 0)
    assert line.unit_price == 0.0
    assert line.amount == 0.0


@pytest.mark.parametrize(("unit", "expected_unit"), [("sq", Unit.SQ), ("cu", Unit.CU)])
def test_invoice_unit_accepts_str(
    deck: LumberItem, unit: str, expected_unit: Unit
) -> None:
    line = price_line(deck, 24, unit, length_mm=4000)
    assert line.unit is expected_unit
    assert line.canonical_amount == 10800.00
    assert abs(line.amount - 10800.00) <= 0.005 * line.quantity + 0.005 + 1e-9


def test_negative_pieces_raise(deck: LumberItem) -> None:
    with pytest.raises(ValueError):
        price_line(deck, -3, Unit.PI, length_mm=4000)


def test_zero_pieces_zero_line(deck: LumberItem) -> None:
    line = price_line(deck, 0, Unit.SQ, length_mm=4000)
    assert line.quantity == 0.0
    assert line.unit_price == 0.0
    assert line.amount == 0.0
    assert line.canonical_amount == 0.0


def test_paint_from_actual_pieces(deck: LumberItem, paint: Service) -> None:
    plan = plan_coverage(4.0, 3.0, deck, CoverageParams(lengths_mm=[3000, 4000, 6000]))
    dims = deck.dimensions(4000)
    lines = service_lines(dims, plan.total_pieces, [paint])
    assert len(lines) == 1
    assert lines[0].quantity == pytest.approx(13.44, abs=TOL)
    assert lines[0].unit_price == 100.0
    assert lines[0].amount == 1344.00


def test_antiseptic_from_actual_pieces(deck: LumberItem, antiseptic: Service) -> None:
    plan = plan_coverage(4.0, 3.0, deck, CoverageParams(lengths_mm=[3000, 4000, 6000]))
    dims = deck.dimensions(4000)
    lines = service_lines(dims, plan.total_pieces, [antiseptic])
    assert lines[0].unit is Unit.CU
    assert lines[0].quantity == pytest.approx(0.6048, abs=TOL)
    assert lines[0].amount == 1814.40


def test_planed_item_line(planed: LumberItem) -> None:
    line = price_line(planed, 10, Unit.PI, length_mm=2000)
    assert line.amount == 1200.00
    assert "20*90*2000" in line.description


def test_order_total(deck: LumberItem, paint: Service) -> None:
    plan = plan_coverage(4.0, 3.0, deck, CoverageParams(lengths_mm=[3000, 4000, 6000]))
    dims = deck.dimensions(4000)
    lines = [price_line(deck, plan.total_pieces, Unit.PI, length_mm=4000)]
    lines += service_lines(dims, plan.total_pieces, [paint])
    assert order_total(lines) == 12144.00


def test_piece_good_pi_only(screw: PieceGood) -> None:
    line = price_line(screw, 3)
    assert line.quantity == 3
    assert line.unit is Unit.PI
    assert line.amount == 1050.00
    assert line.canonical_amount == 1050.00
    assert line.description == screw.name


@pytest.mark.parametrize("unit", [Unit.SQ, Unit.CU])
def test_piece_good_rejects_area_units(screw: PieceGood, unit: Unit) -> None:
    with pytest.raises(MissingDimensionsError):
        price_line(screw, 3, unit)


def test_service_without_dims_raises(paint: Service) -> None:
    with pytest.raises(MissingDimensionsError):
        service_lines(None, 24, [paint])


def test_service_pi_unit_ok_without_dims() -> None:
    service = Service(sku="ASSEMBLY", name="Сборка", price_rub=500, price_unit=Unit.PI)
    lines = service_lines(None, 4, [service])
    assert lines[0].quantity == 4
    assert lines[0].amount == 2000.00


def test_invoice_comment_contains_params(deck: LumberItem) -> None:
    params = CoverageParams(gap_mm=5.0, waste=0.10, lengths_mm=[4000])
    plan = plan_coverage(4.0, 3.0, deck, params)
    comment = invoice_comment(
        plan.params_used,
        plan.orientation,
        length_mm=4000,
        total_pieces=plan.total_pieces,
    )
    assert "5 мм" in comment
    assert "10%" in comment
    assert "4000" in comment
    assert "вдоль длины" in comment
    assert "Выбранная длина доски: 4000 мм" in comment
    assert f"Итого к отгрузке: {plan.total_pieces} шт" in comment


def test_invoice_comment_with_client_reason(deck: LumberItem) -> None:
    params = CoverageParams(gap_mm=8.0, waste=0.15, lengths_mm=[6000])
    plan = plan_coverage(4.0, 3.0, deck, params)
    comment = invoice_comment(
        plan.params_used,
        plan.orientation,
        "хочу шире зазор",
        length_mm=6000,
        total_pieces=plan.total_pieces,
    )
    assert "8 мм" in comment
    assert "15%" in comment
    assert "хочу шире зазор" in comment
    assert "Выбранная длина доски: 6000 мм" in comment
    assert f"Итого к отгрузке: {plan.total_pieces} шт" in comment


# --- B1: подавление ulp-шума float перед ceil ---


@pytest.mark.parametrize("length_mm", [2000, 3000, 4000, 6000])
@pytest.mark.parametrize("width_mm", [90, 140])
@pytest.mark.parametrize("n", range(1, 51))
def test_pieces_ceil_exact_sq(length_mm: int, width_mm: int, n: int) -> None:
    dims = Dimensions(thickness_mm=45, width_mm=width_mm, length_mm=length_mm)
    assert pieces_ceil(n * dims.area_m2(), Unit.SQ, dims) == n


@pytest.mark.parametrize("length_mm", [2000, 3000, 4000, 6000])
@pytest.mark.parametrize("width_mm", [90, 140])
@pytest.mark.parametrize("n", range(1, 51))
def test_pieces_ceil_exact_cu(length_mm: int, width_mm: int, n: int) -> None:
    dims = Dimensions(thickness_mm=45, width_mm=width_mm, length_mm=length_mm)
    assert pieces_ceil(n * dims.volume_m3(), Unit.CU, dims) == n


@pytest.mark.parametrize(
    ("length_m", "width_m", "base"),
    [(5.0, 3.62, 50), (9.0, 4.345, 90), (13.0, 3.62, 100)],
)
def test_waste_ceil_no_float_noise(
    deck: LumberItem, length_m: float, width_m: float, base: int
) -> None:
    # Принудительная ориентация «вдоль длины»: ряды по ширине = ceil((W+gap)/(w+gap)):
    # W=3.62 → 25 рядов, W=4.345 → 30; досок в ряду = ceil(L/4): 2/3/4.
    # base = 50/90/100 кратны 10 → base*1.1 «ровное» с ulp-шумом (55.00000000000001).
    params = CoverageParams(
        gap_mm=5.0, waste=0.10, lengths_mm=[4000], orientation="along_length"
    )
    plan = plan_coverage(length_m, width_m, deck, params)
    assert plan.total_pieces == base * 11 // 10


def test_rows_count_even_width() -> None:
    # (0.28 + 0.005) / (0.09 + 0.005) = 3 ровно
    assert rows_count(0.28, 0.09, 0.005) == 3


# --- C5: half-up округление денег ---


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0.005, 0.01), (2.675, 2.68), (1.004, 1.0), (1.005, 1.01), (10799.985, 10799.99)],
)
def test_round2_half_up(value: float, expected: float) -> None:
    assert round2(value) == expected


# --- N2: валидация параметров ---


@pytest.mark.parametrize(
    "kwargs",
    [{"waste": -0.5}, {"gap_mm": -20.0}, {"waste": 1.5}],
)
def test_coverage_params_validation(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValidationError):
        CoverageParams(**kwargs)