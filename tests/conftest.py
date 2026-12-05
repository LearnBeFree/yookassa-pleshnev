"""Общие фикстуры тестов: каталог из JSON и позиции."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.catalog import Catalog, LumberItem, PieceGood, Service

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "catalog.json"


@pytest.fixture(autouse=True)
def _fast_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Не спать реальные секунды backoff в тестах ретраев.

    Число попыток, fail-closed и dedup-сверка остаются настоящими: обнуляются
    только паузы между попытками (`asyncio.sleep(0)` сохраняет порядок событий
    в event loop). `moysklad_client` не патчим: его тесты сами подменяют sleep
    и проверяют значения backoff.
    """
    from app import llm_client, mcp_client, yookassa_rest

    monkeypatch.setattr(mcp_client, "BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(mcp_client, "DEDUP_LAG_SECONDS", 0.0)
    monkeypatch.setattr(yookassa_rest, "BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(llm_client, "BACKOFF_SECONDS", (0.0,))


@pytest.fixture(scope="session")
def catalog() -> Catalog:
    return Catalog.load(CONFIG_PATH)


@pytest.fixture(scope="session")
def deck(catalog: Catalog) -> LumberItem:
    return catalog.lumber_by_sku("DECK-45-140")


@pytest.fixture(scope="session")
def planed(catalog: Catalog) -> LumberItem:
    return catalog.lumber_by_sku("PLANED-20-90")


@pytest.fixture(scope="session")
def beam(catalog: Catalog) -> LumberItem:
    return catalog.lumber_by_sku("BEAM-100-100")


@pytest.fixture(scope="session")
def paint(catalog: Catalog) -> Service:
    return catalog.service_by_sku("PAINT")


@pytest.fixture(scope="session")
def antiseptic(catalog: Catalog) -> Service:
    return catalog.service_by_sku("ANTISEPTIC")


@pytest.fixture(scope="session")
def screw(catalog: Catalog) -> PieceGood:
    return catalog.piece_good_by_sku("SCREW-5-50-100")