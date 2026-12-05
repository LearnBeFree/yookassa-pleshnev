"""Тесты загрузки синтетического каталога."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.catalog import Catalog, LumberItem
from app.units import Unit
from tests.conftest import CONFIG_PATH


def test_catalog_loads_from_json(catalog: Catalog) -> None:
    assert len(catalog.lumber) == 3
    assert len(catalog.services) == 4
    assert len(catalog.piece_goods) == 1


def test_catalog_meta_is_synthetic(catalog: Catalog) -> None:
    assert catalog.meta["synthetic"] is True


def test_deck_item_fields(catalog: Catalog) -> None:
    deck = catalog.lumber_by_sku("DECK-45-140")
    assert deck.thickness_mm == 45
    assert deck.width_mm == 140
    assert deck.lengths_mm == [3000, 4000, 6000]
    assert deck.grade == "АБ"
    assert deck.moisture == "сух"
    assert deck.price_rub == 450
    assert deck.price_unit is Unit.PI


def test_beam_item_fields(catalog: Catalog) -> None:
    beam = catalog.lumber_by_sku("BEAM-100-100")
    assert beam.name == "Брус"
    assert beam.thickness_mm == 100
    assert beam.width_mm == 100
    assert beam.lengths_mm == [3000, 6000]
    assert beam.grade == "А"
    assert beam.moisture == "сух"
    assert beam.price_rub == 25000
    assert beam.price_unit is Unit.CU


def test_services_units(catalog: Catalog) -> None:
    assert catalog.service_by_sku("PAINT").price_unit is Unit.SQ
    assert catalog.service_by_sku("BRUSHING").price_unit is Unit.SQ
    assert catalog.service_by_sku("ANTISEPTIC").price_unit is Unit.CU
    assert catalog.service_by_sku("THERMO").price_unit is Unit.CU


def test_piece_good(catalog: Catalog) -> None:
    screw = catalog.piece_good_by_sku("SCREW-5-50-100")
    assert screw.price_rub == 350
    assert "Саморез" in screw.name


def test_load_path_is_config() -> None:
    assert CONFIG_PATH.exists()
    assert Catalog.load(CONFIG_PATH).meta["synthetic"] is True


_BASE_ITEM = {
    "sku": "X",
    "name": "Тест",
    "thickness_mm": 45,
    "width_mm": 140,
    "lengths_mm": [3000],
    "grade": "А",
    "moisture": "сух",
    "price_rub": 450,
    "price_unit": "pi",
}


@pytest.mark.parametrize(
    "override",
    [
        {"width_mm": 0},
        {"thickness_mm": 0},
        {"price_rub": 0},
        {"lengths_mm": []},
        {"lengths_mm": [0]},
        {"lengths_mm": [-3000]},
    ],
)
def test_lumber_item_validation(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        LumberItem.model_validate({**_BASE_ITEM, **override})