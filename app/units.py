"""Единицы измерения и конвертации количеств/цен для пиломатериалов.

Габариты доски задаются в миллиметрах. Все конвертации идут через штуки:
штуки — единственная «якорная» единица, м² и м³ выводятся из габаритов.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum


class Unit(StrEnum):
    """Единица измерения количества или цены."""

    PI = "pi"  # штуки
    SQ = "sq"  # квадратные метры
    CU = "cu"  # кубические метры


class MissingDimensionsError(ValueError):
    """Не хватает габаритов доски для перевода в м²/м³ или обратно."""


@dataclass(frozen=True)
class Dimensions:
    """Габариты доски в миллиметрах. Любая сторона может отсутствовать."""

    thickness_mm: float | None = None
    width_mm: float | None = None
    length_mm: float | None = None

    def area_m2(self) -> float:
        """Площадь одной доски в м² (ширина × длина)."""
        if self.width_mm is None or self.length_mm is None:
            raise MissingDimensionsError(
                "Для перевода в м² нужны ширина и длина доски (мм)"
            )
        return (self.width_mm / 1000.0) * (self.length_mm / 1000.0)

    def volume_m3(self) -> float:
        """Объём одной доски в м³ (толщина × ширина × длина)."""
        if self.thickness_mm is None or self.width_mm is None or self.length_mm is None:
            raise MissingDimensionsError(
                "Для перевода в м³ нужны толщина, ширина и длина доски (мм)"
            )
        return (
            (self.thickness_mm / 1000.0)
            * (self.width_mm / 1000.0)
            * (self.length_mm / 1000.0)
        )


def ceil_exact(x: float) -> int:
    """Округление вверх с подавлением ulp-шума float перед ceil.

    Точность 9 знаков заведомо ниже физических допусков в миллиметрах,
    поэтому «ровные» значения (например, 24.000000000000004) не превращаются
    в лишнюю штуку. Хвост |x| < 5e-10 считается нулём — нереалистичный
    для миллиметрового масштаба размер.
    """
    return math.ceil(round(x, 9))


def _per_piece_factor(unit: Unit, dims: Dimensions) -> float:
    """Сколько единиц `unit` приходится на одну штуку."""
    if unit is Unit.PI:
        return 1.0
    if unit is Unit.SQ:
        return dims.area_m2()
    return dims.volume_m3()


def convert_amount(value: float, from_unit: Unit, to_unit: Unit, dims: Dimensions) -> float:
    """Перевести количество из одной единицы в другую через штуки."""
    if from_unit is to_unit:
        return value
    pieces = value / _per_piece_factor(from_unit, dims)
    return pieces * _per_piece_factor(to_unit, dims)


def pieces_ceil(value: float, from_unit: Unit, dims: Dimensions) -> int:
    """Количество штук, округлённое вверх (ceil) от значения в любой единице."""
    return ceil_exact(convert_amount(value, from_unit, Unit.PI, dims))


def convert_price(price: float, from_unit: Unit, to_unit: Unit, dims: Dimensions) -> float:
    """Перевести цену из одной единицы в другую через цену за штуку."""
    if from_unit is to_unit:
        return price
    price_pi = price * _per_piece_factor(from_unit, dims)
    return price_pi / _per_piece_factor(to_unit, dims)