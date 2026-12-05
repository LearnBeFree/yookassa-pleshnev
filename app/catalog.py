"""Синтетический каталог пиломатериалов, услуг и штучных товаров."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, Field

from app.units import Dimensions, Unit


class LumberItem(BaseModel):
    """Позиция каталога — пиломатериал с габаритами и набором длин."""

    sku: str
    name: str
    thickness_mm: float = Field(gt=0)
    width_mm: float = Field(gt=0)
    lengths_mm: list[Annotated[int, Field(gt=0)]] = Field(min_length=1)
    grade: str
    moisture: str
    price_rub: int = Field(gt=0)
    price_unit: Unit

    def dimensions(self, length_mm: int | None = None) -> Dimensions:
        """Габариты позиции; длина по умолчанию — первая из списка."""
        length = length_mm if length_mm is not None else self.lengths_mm[0]
        return Dimensions(
            thickness_mm=self.thickness_mm,
            width_mm=self.width_mm,
            length_mm=float(length),
        )


class Service(BaseModel):
    """Услуга с ценой за единицу (м², м³ или штуку)."""

    sku: str
    name: str
    price_rub: int = Field(gt=0)
    price_unit: Unit


class PieceGood(BaseModel):
    """Штучный товар без габаритов — продаётся только в штуках."""

    sku: str
    name: str
    price_rub: int = Field(gt=0)


class Catalog(BaseModel):
    """Полный каталог: пиломатериалы, услуги, штучные товары и метаданные."""

    lumber: list[LumberItem] = Field(default_factory=list)
    services: list[Service] = Field(default_factory=list)
    piece_goods: list[PieceGood] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path) -> Catalog:
        """Загрузить каталог из JSON-файла."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(raw)

    def lumber_by_sku(self, sku: str) -> LumberItem:
        """Найти пиломатериал по SKU."""
        for item in self.lumber:
            if item.sku == sku:
                return item
        raise KeyError(f"Пиломатериал с SKU {sku!r} не найден")

    def service_by_sku(self, sku: str) -> Service:
        """Найти услугу по SKU."""
        for service in self.services:
            if service.sku == sku:
                return service
        raise KeyError(f"Услуга с SKU {sku!r} не найдена")

    def piece_good_by_sku(self, sku: str) -> PieceGood:
        """Найти штучный товар по SKU."""
        for good in self.piece_goods:
            if good.sku == sku:
                return good
        raise KeyError(f"Штучный товар с SKU {sku!r} не найден")