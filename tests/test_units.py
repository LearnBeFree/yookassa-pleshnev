"""Тесты единиц измерения и конвертаций."""

from __future__ import annotations

import itertools

import pytest

from app.units import (
    Dimensions,
    MissingDimensionsError,
    Unit,
    convert_amount,
    convert_price,
    pieces_ceil,
)

TOL = 1e-9
DIMS = Dimensions(thickness_mm=45, width_mm=140, length_mm=3000)
ALL_UNITS = list(Unit)


@pytest.mark.parametrize(("src", "dst"), list(itertools.permutations(ALL_UNITS, 2)))
def test_amount_round_trip(src: Unit, dst: Unit) -> None:
    value = 7.5
    there = convert_amount(value, src, dst, DIMS)
    back = convert_amount(there, dst, src, DIMS)
    assert back == pytest.approx(value, abs=TOL)


@pytest.mark.parametrize(("src", "dst"), list(itertools.permutations(ALL_UNITS, 2)))
def test_price_round_trip(src: Unit, dst: Unit) -> None:
    price = 1234.5
    there = convert_price(price, src, dst, DIMS)
    back = convert_price(there, dst, src, DIMS)
    assert back == pytest.approx(price, abs=TOL)


@pytest.mark.parametrize("unit", ALL_UNITS)
def test_same_unit_identity(unit: Unit) -> None:
    assert convert_amount(3.25, unit, unit, DIMS) == 3.25
    assert convert_price(999.0, unit, unit, DIMS) == 999.0


def test_price_chain_cu_to_pi_to_sq() -> None:
    price_pi = convert_price(1000.0, Unit.CU, Unit.PI, DIMS)
    assert price_pi == pytest.approx(18.9, abs=TOL)
    price_sq = convert_price(price_pi, Unit.PI, Unit.SQ, DIMS)
    assert price_sq == pytest.approx(45.0, abs=TOL)


def test_pieces_ceil_from_sq() -> None:
    assert pieces_ceil(10.0, Unit.SQ, DIMS) == 24


def test_pieces_ceil_from_cu() -> None:
    # 0.4536 м³ / 0.0189 м³ = 24 ровно
    assert pieces_ceil(0.4536, Unit.CU, DIMS) == 24


def test_missing_dimensions_raise() -> None:
    no_dims = Dimensions()
    with pytest.raises(MissingDimensionsError):
        convert_amount(1.0, Unit.SQ, Unit.PI, no_dims)
    with pytest.raises(MissingDimensionsError):
        convert_price(1.0, Unit.CU, Unit.PI, no_dims)
    with pytest.raises(MissingDimensionsError):
        pieces_ceil(1.0, Unit.SQ, no_dims)


def test_missing_thickness_blocks_volume() -> None:
    no_thickness = Dimensions(width_mm=140, length_mm=3000)
    # м² считается, м³ — нет
    assert convert_amount(1.0, Unit.SQ, Unit.PI, no_thickness) == pytest.approx(
        1.0 / 0.42, abs=TOL
    )
    with pytest.raises(MissingDimensionsError):
        convert_amount(1.0, Unit.CU, Unit.PI, no_thickness)