"""Заполнение тестового демо-аккаунта МойСклад синтетическими товарами.

Создаёт товары по каталогу (пиломатериалы по паре sku+длина, штучные товары),
доводит физические остатки до целевых значений документами оприходования и
списания. Услуги не заводятся: у них нет остатков.

Запуск: .venv/bin/python scripts/seed_moysklad.py [--reset] [--tenant all]
Токен берётся из `MS_API_KEY` (`.env`), в вывод не попадает.

Финал печатает таблицу article / stock / reserve / quantity по артикулам —
это живой сигнал фактического состояния аккаунта.

Важно: отчёт остатков МойСклад обновляется с задержкой (секунды–десятки
секунд). Повторный запуск сразу после предыдущего может увидеть устаревшие
остатки и создать лишние документы; для стабильной идемпотентности дайте
отчёту «устояться».
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

from app.catalog import Catalog, LumberItem  # noqa: E402
from app.db import (  # noqa: E402
    DEFAULT_STOCK_QTY,
    SEED_OVERRIDES,
    init_schema,
)
from app.moysklad_client import (  # noqa: E402
    MoySkladClient,
    MoySkladError,
    MSOrderPosition,
    rub_to_kopeks,
)
from app.units import Unit  # noqa: E402

CATALOGS = {
    "lumber": PROJECT_ROOT / "config" / "tenants" / "lumber" / "catalog.json",
    "tiles": PROJECT_ROOT / "config" / "tenants" / "tiles" / "catalog.json",
}
PIECE_STOCK_QTY = 100
DEMO_ORDER_PREFIX = "DEMO-"


@dataclass(frozen=True)
class Fixture:
    """Целевой товар: артикул, имя, цена за штуку и целевой остаток."""

    article: str
    name: str
    price_rub: float
    target_stock: int


def _piece_price(item: LumberItem, length_mm: int) -> float:
    """Цена за штуку: `pi` — как есть, `cu` — цена м³ × объём штуки."""
    price_rub = float(item.price_rub)
    if item.price_unit is Unit.PI:
        return price_rub
    volume = item.dimensions(length_mm).volume_m3()
    return round(price_rub * volume, 2)


def _lumber_fixtures(catalog: Catalog) -> list[Fixture]:
    """Товар на каждую пару (sku, длина) с целевым остатком из сида."""
    fixtures: list[Fixture] = []
    for item in catalog.lumber:
        for length_mm in item.lengths_mm:
            target = SEED_OVERRIDES.get((item.sku, length_mm), DEFAULT_STOCK_QTY)
            fixtures.append(
                Fixture(
                    article=f"{item.sku}-{length_mm}",
                    name=f"{item.name} {length_mm / 1000:g} м",
                    price_rub=_piece_price(item, length_mm),
                    target_stock=target,
                )
            )
    return fixtures


def _piece_fixtures(catalog: Catalog) -> list[Fixture]:
    """Штучные товары: остаток фиксирован, услуги не заводятся."""
    return [
        Fixture(
            article=good.sku,
            name=good.name,
            price_rub=float(good.price_rub),
            target_stock=PIECE_STOCK_QTY,
        )
        for good in catalog.piece_goods
    ]


def build_fixtures(tenants: list[str]) -> list[Fixture]:
    """Собрать фикстуры по выбранным тенантам."""
    fixtures: list[Fixture] = []
    for tenant in tenants:
        catalog = Catalog.load(CATALOGS[tenant])
        fixtures.extend(_lumber_fixtures(catalog))
        fixtures.extend(_piece_fixtures(catalog))
    return fixtures


async def _reset_demo_orders(client: MoySkladClient) -> int:
    """Удалить демо-заказы покупателя (имя с префиксом DEMO-), освободив резерв."""
    removed = 0
    for order in await client.list_recent_orders(limit=100):
        name = str(order.get("name") or "")
        order_id = str(order.get("id") or "")
        if order_id and name.startswith(DEMO_ORDER_PREFIX):
            await client.delete_customer_order(order_id)
            removed += 1
    return removed


async def _ensure_product(client: MoySkladClient, fixture: Fixture) -> None:
    """Find-or-create товара; цену обновляем при расхождении."""
    product = await client.find_product_by_article(fixture.article)
    expected = rub_to_kopeks(fixture.price_rub)
    if product is None:
        await client.create_product(fixture.name, fixture.article, fixture.price_rub)
        return
    sale_prices = product.get("salePrices")
    current: int | None = None
    if isinstance(sale_prices, list) and sale_prices:
        value = sale_prices[0].get("value") if isinstance(sale_prices[0], dict) else None
        if value is not None:
            current = int(float(value))
    if current != expected:
        await client.update_product_price(str(product["id"]), fixture.price_rub)


async def _sync_stock(
    client: MoySkladClient,
    fixtures: list[Fixture],
    *,
    reset: bool,
) -> int:
    """Довести физический остаток до цели; surplus списываем только при reset."""
    report = await client.stock_report()
    documents = 0
    for fixture in fixtures:
        row = report.get(fixture.article)
        stock = int(float(row.get("stock") or 0)) if row is not None else 0
        diff = fixture.target_stock - stock
        if diff > 0:
            await client.create_enter(
                [
                    MSOrderPosition(
                        fixture.article, diff, fixture.price_rub
                    )
                ]
            )
            documents += 1
        elif diff < 0 and reset:
            await client.create_loss(
                [
                    MSOrderPosition(
                        fixture.article, -diff, fixture.price_rub
                    )
                ]
            )
            documents += 1
    return documents


async def _print_report(
    client: MoySkladClient, fixtures: list[Fixture]
) -> None:
    """Напечатать фактическое состояние остатков по нашим артикулам."""
    report = await client.stock_report()
    header = f"{'article':<24}{'stock':>8}{'reserve':>10}{'quantity':>10}"
    print(header)
    print("-" * len(header))
    for fixture in fixtures:
        row = report.get(fixture.article) or {}
        stock = int(float(row.get("stock") or 0))
        reserve = int(float(row.get("reserve") or 0))
        quantity = int(float(row.get("quantity") or 0))
        print(
            f"{fixture.article:<24}{stock:>8}{reserve:>10}{quantity:>10}"
        )


async def run(argv: list[str] | None = None) -> int:
    """Точка входа: разобрать аргументы, засидить, напечатать отчёт."""
    parser = argparse.ArgumentParser(
        description="Заполнить тестовый демо-аккаунт МойСклад"
    )
    parser.add_argument(
        "--reset", action="store_true", help="удалить DEMO-заказы и срезать лишний остаток"
    )
    parser.add_argument(
        "--tenant",
        choices=["lumber", "tiles", "all"],
        default="all",
        help="какой каталог засидить (по умолчанию all)",
    )
    args = parser.parse_args(argv)

    token = os.environ.get("MS_API_KEY", "").strip()
    if not token:
        print(
            "Ошибка: не задан MS_API_KEY. Добавьте токен в .env "
            "как MS_API_KEY=<токен>.",
            file=sys.stderr,
        )
        return 1

    tenants = ["lumber", "tiles"] if args.tenant == "all" else [args.tenant]
    fixtures = build_fixtures(tenants)

    connection: sqlite3.Connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    init_schema(connection)
    client = MoySkladClient(token, connection)
    try:
        if not await client.health_check():
            print(
                "Ошибка: МойСклад недоступен или токен неверен "
                "(нет ответа на health_check).",
                file=sys.stderr,
            )
            return 1

        if args.reset:
            removed = await _reset_demo_orders(client)
            print(f"Удалено демо-заказов: {removed}")

        for fixture in fixtures:
            await _ensure_product(client, fixture)
        print(f"Товаров подготовлено: {len(fixtures)}")

        documents = await _sync_stock(client, fixtures, reset=args.reset)
        print(f"Документов движения остатков: {documents}")

        await _print_report(client, fixtures)
        print("сид завершён")
        return 0
    except MoySkladError as exc:
        print(f"Ошибка МойСклад: {exc}", file=sys.stderr)
        return 1
    finally:
        await client.aclose()
        connection.close()


def main() -> int:
    """Синхронная обёртка над async-прогоном."""
    import asyncio

    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())