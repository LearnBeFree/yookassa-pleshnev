"""Тесты мультитенантности: реестр профилей, второй домен в схеме каталога."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.calculator import CoverageParams, plan_coverage, price_line
from app.catalog import Catalog
from app.tenants import TenantProfile, TenantRegistry
from app.units import Unit

TENANTS_DIR = Path(__file__).resolve().parent.parent / "config" / "tenants"
TOL = 1e-9

_BASE_PROFILE: dict[str, object] = {
    "tenant_id": "test",
    "display_name": "Тест",
    "brand_name": "Тест",
    "tagline": "Тестовый профиль",
    "default_gap_mm": 5,
    "default_waste": 0.10,
}


@pytest.fixture(scope="session")
def registry() -> TenantRegistry:
    return TenantRegistry.load(TENANTS_DIR)


def test_registry_loads_both_profiles(registry: TenantRegistry) -> None:
    assert registry.ids() == ["lumber", "tiles"]


def test_registry_default_is_lumber(registry: TenantRegistry) -> None:
    assert registry.default_tenant_id == "lumber"
    assert registry.get(registry.default_tenant_id).tenant_id == "lumber"


def test_unknown_tenant_raises_key_error(registry: TenantRegistry) -> None:
    with pytest.raises(KeyError, match="Неизвестный профиль мерчанта"):
        registry.get("unknown")


def test_profile_paths_exist(registry: TenantRegistry) -> None:
    for tenant_id in registry.ids():
        assert registry.catalog_path(tenant_id).is_file()
        assert registry.kb_path(tenant_id).is_file()


def test_lumber_profile_defaults(registry: TenantRegistry) -> None:
    profile = registry.get("lumber")
    assert profile.display_name == "Лесобаза Север"
    assert profile.default_gap_mm == 5
    assert profile.default_waste == pytest.approx(0.10, abs=TOL)
    assert profile.deposit_percent == pytest.approx(0.20, abs=TOL)
    assert profile.deposit_min_rub == 3000
    assert profile.reserve_until_hour == 11
    zone_ids = [zone.zone_id for zone in profile.delivery_zones]
    assert zone_ids == ["pickup", "spb", "lenobl-50"]
    assert profile.delivery_zones[0].estimate_rub == 0


def test_tiles_profile_defaults(registry: TenantRegistry) -> None:
    profile = registry.get("tiles")
    assert "ГранитПро" in profile.display_name
    assert profile.default_gap_mm == 2
    assert profile.default_waste == pytest.approx(0.10, abs=TOL)
    assert [zone.zone_id for zone in profile.delivery_zones] == [
        "pickup",
        "spb",
        "lenobl",
    ]


def test_tiles_catalog_validates_with_existing_schema(
    registry: TenantRegistry,
) -> None:
    catalog = Catalog.load(registry.catalog_path("tiles"))
    assert catalog.meta["synthetic"] is True
    tile = catalog.lumber_by_sku("TILE-600-600")
    assert tile.width_mm == 600
    assert tile.lengths_mm == [600]
    assert tile.thickness_mm == 10
    assert tile.price_rub == 504
    assert tile.price_unit is Unit.PI
    assert catalog.lumber_by_sku("TILE-600-1200").price_rub == 1008
    assert catalog.service_by_sku("TILE-CUT").price_unit is Unit.SQ
    assert catalog.piece_good_by_sku("GLUE-25").price_rub == 550


def test_tile_coverage_with_existing_calculator(
    registry: TenantRegistry,
) -> None:
    """Smoke масштабируемости: 4×3 м, шов 2 мм, запас 10% на существующем API.

    Формула калькулятора (плитка 60×60 см, 0.6 м):
    «вдоль ширины»: ряды = ceil((4 + 0.002) / (0.6 + 0.002)) = 7,
    плиток в ряду = ceil(3 / 0.6) = 5 → base = 35, остаток 0;
    «вдоль длины»: base = 35, но остаток 1. Выбирается вариант с меньшим
    остатком, поэтому base = 35 и итог = ceil(35 * 1.1) = 39 штук.
    """
    catalog = Catalog.load(registry.catalog_path("tiles"))
    tile = catalog.lumber_by_sku("TILE-600-600")
    plan = plan_coverage(
        4.0,
        3.0,
        tile,
        CoverageParams(gap_mm=2.0, waste=0.10),
    )
    assert plan.orientation == "along_width"
    assert plan.total_pieces == 39
    assert plan.actual_sq == pytest.approx(14.04, abs=TOL)
    # 39 штук × 504 ₽/шт = 19 656 ₽, детерминированно тем же price_line.
    line = price_line(tile, plan.total_pieces, Unit.PI, length_mm=600)
    assert line.unit is Unit.PI
    assert line.quantity == 39
    assert line.amount == 19656.00
    assert line.canonical_amount == 19656.00


@pytest.mark.parametrize("deposit_percent", [0.0, -0.1, 1.5])
def test_deposit_percent_out_of_range_raises(deposit_percent: float) -> None:
    with pytest.raises(ValidationError):
        TenantProfile.model_validate(
            {**_BASE_PROFILE, "deposit_percent": deposit_percent}
        )


def test_deposit_percent_upper_bound_accepted() -> None:
    profile = TenantProfile.model_validate({**_BASE_PROFILE, "deposit_percent": 1.0})
    assert profile.deposit_percent == pytest.approx(1.0, abs=TOL)


def test_deposit_min_rub_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        TenantProfile.model_validate({**_BASE_PROFILE, "deposit_min_rub": 0})