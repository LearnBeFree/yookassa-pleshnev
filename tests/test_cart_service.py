"""Тесты CartService: расчёты, правки корзины, остатки, гарды оплаты и sync.

Сетевые сбои MCP моделируются `httpx.MockTransport`; живой платёжный путь
проверяется отдельным тестом с маркером `live` (здесь не пишется).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.calculator import price_line, service_lines
from app.cart_service import CartService, CartValidationError
from app.catalog import Catalog
from app.config import Settings
from app.db import connect, init_schema, load_kb_articles, reset_and_seed
from app.mcp_client import YooKassaMcpClient
from app.ports import (
    CartItem,
    Message,
    SqliteDialogStore,
    SqliteReservationAdapter,
)
from app.tenants import TenantProfile, TenantRegistry

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
SESSION = "s-cart"


@pytest.fixture()
def conn(tmp_path: Path, catalog: Catalog) -> sqlite3.Connection:
    connection = connect(tmp_path / "data" / "app.db")
    init_schema(connection)
    reset_and_seed(
        connection, catalog, load_kb_articles(CONFIG_DIR / "tenants" / "lumber" / "kb.json")
    )
    yield connection
    connection.close()


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        polza_api_key="test-polza-key",
        yookassa_mcp_token="test-mcp-token",
        yookassa_mcp_url="https://mcp.test",
        db_path=tmp_path / "data" / "app.db",
        catalog_path=CONFIG_DIR / "catalog.json",
        kb_path=CONFIG_DIR / "tenants" / "lumber" / "kb.json",
    )


@pytest.fixture()
def service(conn: sqlite3.Connection, catalog: Catalog) -> CartService:
    return CartService(conn, catalog)


def _rpc_ok(result: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


def _tool_ok(structured: dict[str, Any]) -> httpx.Response:
    return _rpc_ok(
        {
            "content": [{"type": "text", "text": json.dumps(structured)}],
            "isError": False,
            "structuredContent": structured,
        }
    )


def _payment_payload(
    payment_id: str = "pay-1", status: str = "pending", value: str = "12144.00"
) -> dict[str, Any]:
    return {
        "id": payment_id,
        "status": status,
        "amount": {"value": value, "currency": "RUB"},
        "confirmation_url": f"https://yoomoney.ru/checkout/{payment_id}",
        "description": "Заказ",
        "created_at": "2026-01-15T10:00:00Z",
    }


def _make_mcp(
    settings: Settings,
    conn: sqlite3.Connection,
    handler: Callable[[httpx.Request], httpx.Response],
) -> YooKassaMcpClient:
    return YooKassaMcpClient(settings, conn, transport=httpx.MockTransport(handler))


def _method(request: httpx.Request) -> str:
    return str(json.loads(request.content).get("method", ""))


def _tool_name(request: httpx.Request) -> str:
    return str(json.loads(request.content)["params"]["name"])


def _add_deck(service: CartService) -> None:
    """Эталонная корзина: палубная доска 4×3 м, длина 4000."""
    service.update_cart(
        SESSION, sku="DECK-45-140", length_m=4.0, width_m=3.0, lengths_mm=[4000]
    )


def _confirm(conn: sqlite3.Connection) -> None:
    """Свежее сообщение клиента после последней правки корзины."""
    dialog = SqliteDialogStore(conn)
    dialog.ensure_session(SESSION)
    dialog.append_message(SESSION, Message(role="user", content="Да, оформляйте"))


# --- расчёты --------------------------------------------------------------


def test_calculate_coverage_reference(service: CartService) -> None:
    result = service.calculate_coverage(
        "DECK-45-140", 4.0, 3.0, lengths_mm=[4000], services=["PAINT"]
    )
    assert result["total_pieces"] == 24
    assert result["actual_sq"] == pytest.approx(13.44)
    assert result["length_mm"] == 4000
    assert result["total_rub"] == pytest.approx(12144.0)
    assert result["lines"][0]["amount"] == pytest.approx(10800.0)
    assert result["lines"][1]["amount"] == pytest.approx(1344.0)
    assert result["lines"][0]["unit"] == "pi"
    assert result["stock_qty"] == 100  # сид: DECK 4м = 100 шт


def test_calculate_coverage_requires_reason_for_non_defaults(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="причины клиента"):
        service.calculate_coverage("DECK-45-140", 4.0, 3.0, gap_mm=8.0)
    with pytest.raises(CartValidationError, match="причины клиента"):
        service.calculate_coverage("DECK-45-140", 4.0, 3.0, waste=0.2)
    ok = service.calculate_coverage(
        "DECK-45-140", 4.0, 3.0, gap_mm=8.0, client_reason="хочу вентиляцию"
    )
    assert ok["total_pieces"] > 0


def test_calculate_coverage_unknown_sku(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="не найден"):
        service.calculate_coverage("NOPE", 4.0, 3.0)


def test_calculate_by_quantity_lumber_and_piece(service: CartService) -> None:
    lumber = service.calculate_by_quantity("DECK-45-140", 10, length_mm=4000)
    assert lumber["total_rub"] == pytest.approx(4500.0)
    assert lumber["stock_qty"] == 100  # сид: DECK 4м = 100 шт
    piece = service.calculate_by_quantity("SCREW-5-50-100", 2)
    assert piece["total_rub"] == pytest.approx(700.0)
    assert "stock_qty" not in piece


def test_calculate_by_quantity_rejects_bad_length(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="недоступна"):
        service.calculate_by_quantity("DECK-45-140", 5, length_mm=1234)


# --- L10: calculate_by_units ----------------------------------------------


def test_calculate_by_units_sq_rounds_up(service: CartService) -> None:
    """12 м² доски 4 м: 0.56 м²/шт → 21.43 → 22 шт; корзина не меняется."""
    result = service.calculate_by_units("DECK-45-140", 12, "sq", length_mm=4000)
    assert result["pieces"] == 22
    assert result["input_value"] == 12
    assert result["input_unit"] == "sq"
    assert result["length_mm"] == 4000
    assert result["actual_sq"] == pytest.approx(12.32)
    assert result["actual_cu"] == pytest.approx(0.5544)
    assert result["lines"][0]["amount"] == pytest.approx(9900.0)
    assert result["total_rub"] == pytest.approx(9900.0)
    assert result["stock_qty"] == 100  # сид: DECK 4м = 100 шт
    assert service.cart_snapshot(SESSION)["items"] == []


def test_calculate_by_units_sq_applies_waste(service: CartService) -> None:
    """Площадь без сторон: запас на подрезку применяет сервер, а не модель.

    12 м² доски 4 м: с запасом 10% берётся 13.2 м² → 23.57 → 24 шт
    (одно округление вверх, а не 22 шт + 10%).
    """
    result = service.calculate_by_units("DECK-45-140", 12, "sq", length_mm=4000, waste=0.1)
    assert result["pieces"] == 24
    assert result["actual_sq"] == pytest.approx(13.44)
    assert result["total_rub"] == pytest.approx(10800.0)


def test_calculate_by_units_waste_ignored_for_pieces(service: CartService) -> None:
    """К готовому количеству штук запас на подрезку не применяется."""
    result = service.calculate_by_units("DECK-45-140", 10, "pi", length_mm=4000, waste=0.1)
    assert result["pieces"] == 10


def test_calculate_by_units_rejects_bad_waste(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="запас"):
        service.calculate_by_units("DECK-45-140", 12, "sq", waste=0.9)


def test_calculate_by_units_cu(service: CartService) -> None:
    """0.5 м³ бруса 3 м: 0.03 м³/шт → 16.67 → 17 шт."""
    result = service.calculate_by_units("BEAM-100-100", 0.5, "cu", length_mm=3000)
    assert result["pieces"] == 17
    assert result["actual_cu"] == pytest.approx(0.51)
    assert result["stock_qty"] == 30


def test_calculate_by_units_pieces_and_services(service: CartService) -> None:
    """Штуки + услуга: строки совпадают с calculate_by_quantity."""
    by_units = service.calculate_by_units(
        "BEAM-100-100", 10, "pi", length_mm=3000, services=["PAINT", "ANTISEPTIC"]
    )
    by_quantity = service.calculate_by_quantity(
        "BEAM-100-100", 10, length_mm=3000, services=["PAINT", "ANTISEPTIC"]
    )
    assert by_units["pieces"] == 10
    assert by_units["lines"] == by_quantity["lines"]
    assert by_units["total_rub"] == pytest.approx(by_quantity["total_rub"])


def test_calculate_by_units_invoice_unit(service: CartService) -> None:
    """Единица счёта не меняет канон суммы (только округление цены за единицу)."""
    result = service.calculate_by_units(
        "DECK-45-140", 12, "sq", length_mm=4000, invoice_unit="sq"
    )
    assert result["lines"][0]["unit"] == "sq"
    assert result["lines"][0]["canonical_amount"] == pytest.approx(9900.0)
    assert result["total_rub"] == pytest.approx(9900.0, abs=0.05)


def test_calculate_by_units_default_length_is_first(service: CartService) -> None:
    result = service.calculate_by_units("DECK-45-140", 1, "pi")
    assert result["length_mm"] == 3000
    assert result["pieces"] == 1


def test_calculate_by_units_piece_good(service: CartService) -> None:
    result = service.calculate_by_units("SCREW-5-50-100", 2, "pi")
    assert result["pieces"] == 2
    assert result["total_rub"] == pytest.approx(700.0)
    assert result["length_mm"] is None


@pytest.mark.parametrize(
    ("value", "unit"),
    [(0, "sq"), (-1, "pi"), (0.0, "cu")],
)
def test_calculate_by_units_rejects_non_positive(
    service: CartService, value: float, unit: str
) -> None:
    with pytest.raises(CartValidationError, match="больше 0"):
        service.calculate_by_units("DECK-45-140", value, unit)


def test_calculate_by_units_rejects_unknown_unit(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="единица количества"):
        service.calculate_by_units("DECK-45-140", 1, "kg")


def test_calculate_by_units_rejects_bad_length(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="недоступна"):
        service.calculate_by_units("DECK-45-140", 1, "sq", length_mm=1234)


def test_calculate_by_units_piece_good_only_pieces(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="только в штуках"):
        service.calculate_by_units("SCREW-5-50-100", 1, "sq")


def test_calculate_by_units_unknown_sku(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="не найдена"):
        service.calculate_by_units("NOPE", 1, "pi")


# --- изменение корзины ----------------------------------------------------


def test_update_cart_coverage_mode(service: CartService) -> None:
    state = service.update_cart(
        SESSION, sku="DECK-45-140", length_m=4.0, width_m=3.0, lengths_mm=[4000]
    )
    assert len(state.items) == 1
    item = state.items[0]
    assert item.kind == "lumber"
    assert item.pieces == 24
    assert item.length_mm == 4000
    assert item.line.amount == pytest.approx(10800.0)


def test_update_cart_requires_reason_for_non_defaults(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="причины клиента"):
        service.update_cart(SESSION, sku="DECK-45-140", length_m=4.0, width_m=3.0, gap_mm=8.0)
    state = service.update_cart(
        SESSION,
        sku="DECK-45-140",
        length_m=4.0,
        width_m=3.0,
        gap_mm=8.0,
        client_reason="вентиляция",
    )
    assert state.client_reason == "вентиляция"


def test_update_cart_insufficient_stock_keeps_cart(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="недостаточно остатка"):
        service.update_cart(SESSION, sku="DECK-45-140", pieces=30, length_mm=6000)
    assert service.cart_snapshot(SESSION)["items"] == []


def test_update_cart_quantity_mode(service: CartService) -> None:
    state = service.update_cart(SESSION, sku="DECK-45-140", pieces=5, length_mm=4000)
    assert state.items[0].pieces == 5
    assert state.items[0].line.amount == pytest.approx(2250.0)


def test_service_follows_lumber_on_pieces_change(service: CartService) -> None:
    service.update_cart(
        SESSION, sku="DECK-45-140", pieces=10, length_mm=4000, services=["PAINT"]
    )
    state = service.update_cart(SESSION, sku="DECK-45-140", pieces=20, length_mm=4000)
    paint = next(item for item in state.items if item.sku == "PAINT")
    assert paint.pieces == 20
    assert paint.length_mm == 4000
    # 20 шт × 0.14 × 4 м² × 100 руб = 1120
    assert paint.line.amount == pytest.approx(1120.0)


def test_remove_lumber_removes_bound_service(service: CartService) -> None:
    service.update_cart(
        SESSION, sku="DECK-45-140", pieces=10, length_mm=4000, services=["PAINT"]
    )
    state = service.update_cart(SESSION, sku="DECK-45-140", action="remove")
    assert state.items == []


def test_service_requires_lumber_context(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="parent_sku"):
        service.update_cart(SESSION, sku="PAINT", pieces=10, length_mm=4000)
    with pytest.raises(CartValidationError, match="сначала добавьте доску"):
        service.update_cart(
            SESSION, sku="PAINT", pieces=10, length_mm=4000, parent_sku="DECK-45-140"
        )


def test_patch_cart_recalculates_and_requires_reason(service: CartService) -> None:
    _add_deck(service)
    with pytest.raises(CartValidationError, match="причины клиента"):
        service.patch_cart(SESSION, {"gap_mm": 8.0})
    state = service.patch_cart(
        SESSION, {"gap_mm": 8.0, "client_reason": "вентиляция"}
    )
    assert state.gap_mm == 8.0
    assert state.client_reason == "вентиляция"


def test_patch_cart_item_pieces(service: CartService) -> None:
    _add_deck(service)
    state = service.patch_cart(SESSION, {"items": [{"sku": "DECK-45-140", "pieces": 10}]})
    assert state.items[0].pieces == 10
    assert state.items[0].line.amount == pytest.approx(4500.0)


# --- M1: patch_cart — та же валидация, что у агентного пути ----------------


def test_patch_cart_recalculates_bound_service(service: CartService) -> None:
    """Регрессия M1a: PATCH доски пересчитывает привязанную услугу."""
    _add_deck(service)
    service.update_cart(SESSION, sku="DECK-45-140", pieces=24, length_mm=4000, services=["PAINT"])
    state = service.patch_cart(SESSION, {"items": [{"sku": "DECK-45-140", "pieces": 10}]})
    paint = next(item for item in state.items if item.sku == "PAINT")
    assert paint.pieces == 10
    # 10 шт × 0.56 м² × 100 руб = 560 руб.
    assert paint.line.amount == pytest.approx(560.0)


@pytest.mark.parametrize(
    "changes",
    [
        {"waste": 1.5},
        {"gap_mm": -5},
        {"orientation": "diag"},
        {"lengths_mm": "4000"},
        {"lengths_mm": [4, 0, 0, 0]},
        {"gap_mm": "abc"},
        {"items": [{"sku": "DECK-45-140", "pieces": 0}]},
        {"items": [{"sku": "DECK-45-140", "pieces": -5}]},
        {"items": [{"sku": "DECK-45-140", "pieces": "abc"}]},
    ],
)
def test_patch_cart_rejects_bad_header_and_items(
    service: CartService, changes: dict[str, Any]
) -> None:
    """Регрессия M1b/M1c: мусор в правке — CartValidationError, корзина цела."""
    _add_deck(service)
    before = service.cart_snapshot(SESSION)
    with pytest.raises(CartValidationError):
        service.patch_cart(SESSION, changes)
    assert service.cart_snapshot(SESSION) == before


def test_patch_cart_rejected_edit_keeps_snapshot_valid(service: CartService) -> None:
    """После отклонённой правки снапшот строится без pydantic-ошибок."""
    _add_deck(service)
    with pytest.raises(CartValidationError):
        service.patch_cart(SESSION, {"waste": 1.5})
    snapshot = service.cart_snapshot(SESSION)
    assert snapshot["waste"] == pytest.approx(0.10)
    assert snapshot["items"][0]["pieces"] == 24


# --- второй аудит: patch_cart — один save, атомарность, единицы -----------


def test_patch_cart_remove_lumber_cascades_service(service: CartService) -> None:
    """Регрессия B1: PATCH remove доски удаляет её и привязанную услугу."""
    service.update_cart(
        SESSION, sku="DECK-45-140", pieces=10, length_mm=4000, services=["PAINT"]
    )
    state = service.patch_cart(SESSION, {"items": [{"sku": "DECK-45-140", "remove": True}]})
    assert state.items == []
    snapshot = service.cart_snapshot(SESSION)
    assert snapshot["items"] == []
    assert snapshot["total_rub"] == 0


def test_patch_cart_multi_item_failure_keeps_cart(service: CartService) -> None:
    """Регрессия B2: ошибка на второй позиции не сохраняет первую и заголовок."""
    service.update_cart(SESSION, sku="DECK-45-140", pieces=10, length_mm=4000)
    service.update_cart(SESSION, sku="BEAM-100-100", pieces=10, length_mm=3000)
    before = service.cart_snapshot(SESSION)
    with pytest.raises(CartValidationError):
        service.patch_cart(
            SESSION,
            {
                "waste": 0.2,
                "client_reason": "x",
                "items": [
                    {"sku": "DECK-45-140", "pieces": 3},
                    {"sku": "BEAM-100-100", "pieces": 0},
                ],
            },
        )
    assert service.cart_snapshot(SESSION) == before


def test_patch_cart_invoice_unit_applies_to_items(service: CartService) -> None:
    """Регрессия B3: единица счёта из той же правки применяется к позициям."""
    service.update_cart(SESSION, sku="DECK-45-140", pieces=10, length_mm=4000)
    state = service.patch_cart(
        SESSION, {"invoice_unit": "sq", "items": [{"sku": "DECK-45-140", "pieces": 10}]}
    )
    deck = next(item for item in state.items if item.sku == "DECK-45-140")
    assert deck.line.unit == "sq"

    # Эталон: две последовательные просьбы — сначала единица, потом количество.
    service.update_cart(SESSION, sku="DECK-45-140", pieces=10, length_mm=4000, invoice_unit="sq")
    reference = service.update_cart(SESSION, sku="DECK-45-140", pieces=10, length_mm=4000)
    ref_deck = next(item for item in reference.items if item.sku == "DECK-45-140")
    assert deck.line.amount == pytest.approx(ref_deck.line.amount)
    assert deck.line.quantity == pytest.approx(ref_deck.line.quantity)


def test_update_cart_invoice_unit_sets_header_and_lines(service: CartService) -> None:
    """Регрессия B3: единица из агентной правки — и в заголовке, и в строке."""
    state = service.update_cart(
        SESSION, sku="DECK-45-140", pieces=10, length_mm=4000, invoice_unit="sq"
    )
    assert state.invoice_unit == "sq"
    deck = next(item for item in state.items if item.sku == "DECK-45-140")
    assert deck.line.unit == "sq"

    # Следующая правка без unit сохраняет единицу заголовка.
    state = service.update_cart(SESSION, sku="DECK-45-140", pieces=12, length_mm=4000)
    assert state.invoice_unit == "sq"
    deck = next(item for item in state.items if item.sku == "DECK-45-140")
    assert deck.line.unit == "sq"


def test_patch_cart_invoice_unit_without_items_reprices_lines(
    service: CartService,
) -> None:
    """Регрессия B3: смена единицы заголовка без правки позиций — строки тоже."""
    service.update_cart(SESSION, sku="DECK-45-140", pieces=10, length_mm=4000)
    state = service.patch_cart(SESSION, {"invoice_unit": "cu"})
    assert state.invoice_unit == "cu"
    deck = next(item for item in state.items if item.sku == "DECK-45-140")
    assert deck.line.unit == "cu"


def test_remove_lumber_cascades_orphan_service(service: CartService) -> None:
    """Услуга, поправленная отдельно (другие штуки), не остаётся сиротой."""
    service.update_cart(SESSION, sku="DECK-45-140", pieces=10, length_mm=4000)
    service.update_cart(
        SESSION, sku="PAINT", pieces=5, length_mm=4000, parent_sku="DECK-45-140"
    )
    state = service.update_cart(SESSION, sku="DECK-45-140", action="remove")
    assert state.items == []


@pytest.mark.parametrize("value", ["false", "0", 1, None])
def test_patch_cart_remove_requires_boolean_true(
    service: CartService, value: Any
) -> None:
    """`remove` принимает только boolean true; прочее — ошибка, корзина цела."""
    _add_deck(service)
    before = service.cart_snapshot(SESSION)
    with pytest.raises(CartValidationError, match="remove"):
        service.patch_cart(SESSION, {"items": [{"sku": "DECK-45-140", "remove": value}]})
    assert service.cart_snapshot(SESSION) == before


def test_patch_cart_unknown_item_key_rejected(service: CartService) -> None:
    """Неизвестное поле правки позиции — ошибка, а не молчаливый игнор."""
    _add_deck(service)
    before = service.cart_snapshot(SESSION)
    with pytest.raises(CartValidationError, match="неизвестные поля"):
        service.patch_cart(SESSION, {"items": [{"sku": "DECK-45-140", "qty": 3}]})
    assert service.cart_snapshot(SESSION) == before


def test_patch_cart_remove_missing_position_rejected(
    service: CartService, conn: sqlite3.Connection
) -> None:
    """Удаление отсутствующей позиции — ошибка, БД не меняется."""
    _add_deck(service)
    before = service.cart_snapshot(SESSION)
    updated_before = conn.execute(
        "SELECT updated_at FROM carts WHERE session_id = ?", (SESSION,)
    ).fetchone()[0]
    with pytest.raises(CartValidationError, match="нет в корзине"):
        service.patch_cart(SESSION, {"items": [{"sku": "BEAM-100-100", "remove": True}]})
    assert service.cart_snapshot(SESSION) == before
    updated_after = conn.execute(
        "SELECT updated_at FROM carts WHERE session_id = ?", (SESSION,)
    ).fetchone()[0]
    assert updated_after == updated_before


def test_patch_cart_noop_keeps_cart_version(
    service: CartService, conn: sqlite3.Connection
) -> None:
    """Пустая правка не трогает carts.updated_at — подтверждение не сбрасывается."""
    _add_deck(service)
    updated_before = conn.execute(
        "SELECT updated_at FROM carts WHERE session_id = ?", (SESSION,)
    ).fetchone()[0]
    state = service.patch_cart(SESSION, {"items": [{"sku": "DECK-45-140", "pieces": 24}]})
    assert state.items[0].pieces == 24
    updated_after = conn.execute(
        "SELECT updated_at FROM carts WHERE session_id = ?", (SESSION,)
    ).fetchone()[0]
    assert updated_after == updated_before


# --- второй аудит: N2 — диапазоны заголовка на пустой корзине -------------


def test_patch_cart_empty_cart_rejects_bad_gap(service: CartService) -> None:
    """Регрессия N2: зазор вне диапазона отклоняется и на пустой корзине."""
    with pytest.raises(CartValidationError, match="зазор"):
        service.patch_cart(SESSION, {"gap_mm": 50, "client_reason": "x"})
    assert service.cart_snapshot(SESSION)["items"] == []


def test_patch_cart_empty_cart_rejects_bad_orientation(service: CartService) -> None:
    """Регрессия N2: неизвестная ориентация отклоняется и на пустой корзине."""
    with pytest.raises(CartValidationError, match="ориентация"):
        service.patch_cart(SESSION, {"orientation": "diag"})
    assert service.cart_snapshot(SESSION)["orientation"] == "auto"


def test_patch_cart_empty_cart_accepts_defaults(service: CartService) -> None:
    """Регрессия N2: дефолтные параметры без причины на пустой корзине — ок."""
    state = service.patch_cart(SESSION, {"gap_mm": 5, "waste": 0.1})
    assert state.gap_mm == pytest.approx(5.0)
    assert state.waste == pytest.approx(0.1)


# --- второй аудит: cosmetic ----------------------------------------------


def test_patch_cart_empty_lengths_rejected(service: CartService) -> None:
    """Пустой список длин через PATCH — та же ошибка, что у агентного пути."""
    _add_deck(service)
    with pytest.raises(CartValidationError, match="список длин не может быть пустым"):
        service.patch_cart(SESSION, {"lengths_mm": []})


def test_patch_cart_unknown_lumber_in_cart_is_validation_error(
    service: CartService, conn: sqlite3.Connection
) -> None:
    """Пиломатериал из корзины, пропавший из каталога, — CartValidationError."""
    _add_deck(service)
    conn.execute("UPDATE cart_items SET sku = 'GONE-1' WHERE sku = 'DECK-45-140'")
    conn.commit()
    with pytest.raises(CartValidationError, match="GONE-1"):
        service.patch_cart(SESSION, {"gap_mm": 8.0, "client_reason": "x"})


def test_cart_snapshot_empty(service: CartService) -> None:
    snapshot = service.cart_snapshot(SESSION)
    assert snapshot["items"] == []
    assert snapshot["total_rub"] == 0


# --- H1: услуги считаются от габаритов СВОЕЙ доски ------------------------


def test_services_use_own_board_dimensions(service: CartService) -> None:
    """Регрессия H1: услуги на брусе не считаются по габаритам палубной доски."""
    state = service.update_cart(
        SESSION,
        sku="BEAM-100-100",
        pieces=10,
        length_mm=3000,
        services=["PAINT", "ANTISEPTIC"],
    )
    paint = next(item for item in state.items if item.sku == "PAINT")
    antiseptic = next(item for item in state.items if item.sku == "ANTISEPTIC")
    assert paint.parent_sku == "BEAM-100-100"
    assert antiseptic.parent_sku == "BEAM-100-100"
    # Брус 100×100×3000: 0.3 м²/шт → 3.0 м² × 100 руб = 300 руб.
    assert paint.line.amount == pytest.approx(300.0)
    # 0.03 м³/шт → 0.3 м³ × 3000 руб = 900 руб.
    assert antiseptic.line.amount == pytest.approx(900.0)

    # Превью от количества даёт те же числа — корзина и превью не расходятся.
    preview = service.calculate_by_quantity(
        "BEAM-100-100", 10, length_mm=3000, services=["PAINT", "ANTISEPTIC"]
    )
    preview_amounts = {line["description"]: line["amount"] for line in preview["lines"]}
    assert preview_amounts["Покраска"] == pytest.approx(paint.line.amount)
    assert preview_amounts["Антисептирование"] == pytest.approx(antiseptic.line.amount)


def test_remove_other_board_keeps_service_of_own_board(service: CartService) -> None:
    """Регрессия H1: удаление DECK с той же (длина, штуки) не трогает услуги BEAM."""
    service.update_cart(
        SESSION, sku="BEAM-100-100", pieces=10, length_mm=3000, services=["PAINT"]
    )
    service.update_cart(SESSION, sku="DECK-45-140", pieces=10, length_mm=3000)
    state = service.update_cart(SESSION, sku="DECK-45-140", action="remove")
    paint = next(item for item in state.items if item.sku == "PAINT")
    assert paint.parent_sku == "BEAM-100-100"
    assert paint.line.amount == pytest.approx(300.0)
    assert not any(item.sku == "DECK-45-140" for item in state.items)


def test_service_follows_own_board_on_pieces_change(service: CartService) -> None:
    """Регрессия H1: услуга следует за СВОЕЙ доской при смене штук."""
    service.update_cart(
        SESSION, sku="BEAM-100-100", pieces=10, length_mm=3000, services=["PAINT"]
    )
    service.update_cart(SESSION, sku="DECK-45-140", pieces=10, length_mm=3000)
    state = service.update_cart(SESSION, sku="BEAM-100-100", pieces=20, length_mm=3000)
    paint = next(item for item in state.items if item.sku == "PAINT")
    assert paint.parent_sku == "BEAM-100-100"
    assert paint.pieces == 20
    # 20 шт × 0.3 м² × 100 руб = 600 руб.
    assert paint.line.amount == pytest.approx(600.0)


def test_service_requires_its_own_board_in_cart(service: CartService) -> None:
    """Услуга не привязывается к доске, которой нет в корзине."""
    service.update_cart(SESSION, sku="DECK-45-140", pieces=10, length_mm=3000)
    with pytest.raises(CartValidationError, match="сначала добавьте доску"):
        service.update_cart(
            SESSION, sku="PAINT", pieces=10, length_mm=3000, parent_sku="BEAM-100-100"
        )


# --- гарды оплаты ---------------------------------------------------------


async def test_payment_link_empty_cart(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="корзина пуста"):
        await service.create_payment_link(SESSION, client_confirmed=True)


async def test_payment_link_requires_confirmation(service: CartService) -> None:
    _add_deck(service)
    _confirm(service._conn)  # noqa: SLF001 — тест гарда свежести
    with pytest.raises(CartValidationError, match="явное подтверждение"):
        await service.create_payment_link(SESSION, client_confirmed=False)


async def test_payment_link_stale_confirmation(service: CartService) -> None:
    _confirm(service._conn)  # noqa: SLF001
    _add_deck(service)  # правка корзины ПОСЛЕ сообщения клиента
    with pytest.raises(CartValidationError, match="ещё не подтвердил"):
        await service.create_payment_link(SESSION, client_confirmed=True)


async def test_payment_link_success(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        return _tool_ok(_payment_payload())

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        result = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert result.queued is False
    assert result.confirmation_url == "https://yoomoney.ru/checkout/pay-1"
    assert result.total_rub == pytest.approx(10800.0)
    order = service._orders.get_order(result.order_id)  # noqa: SLF001
    assert order is not None
    assert order.status == "pending_payment"
    assert order.yookassa_payment_id == "pay-1"


async def test_payment_link_unavailable_queues(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "get_payments":
            return _tool_ok({"items": []})
        return httpx.Response(503)

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        result = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert result.queued is True
    assert result.confirmation_url is None
    row = conn.execute(
        "SELECT order_id, amount_rub, status FROM pending_payment_queue WHERE order_id = ?",
        (result.order_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == "queued"
    assert row["amount_rub"] == pytest.approx(10800.0)


async def test_payment_link_rpc_error_queues(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Регрессия M2: истёкший токен (HTTP 401 на initialize) — заказ в очереди."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        result = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert result.queued is True
    assert result.confirmation_url is None
    row = conn.execute(
        "SELECT order_id, status FROM pending_payment_queue WHERE order_id = ?",
        (result.order_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == "queued"
    order = service._orders.get_order(result.order_id)  # noqa: SLF001
    assert order is not None
    # Новый инвариант: claim сразу pending_payment, очередь — отдельная строка.
    assert order.status == "pending_payment"
    assert order.confirmation_url is None
    assert order.payment_status is None


# --- синхронизация платежа ------------------------------------------------


@pytest.mark.parametrize(
    ("payment_status", "expected"),
    [("succeeded", "paid"), ("canceled", "cancelled"), ("pending", "pending_payment")],
)
async def test_sync_payment(
    conn: sqlite3.Connection,
    catalog: Catalog,
    settings: Settings,
    payment_status: str,
    expected: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "create_payment":
            return _tool_ok(_payment_payload())
        return _tool_ok(_payment_payload(status=payment_status))

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        order = await service.sync_payment(created.order_id)
    finally:
        await mcp.aclose()

    assert order.status == expected
    assert order.payment_status == payment_status


async def test_sync_payment_unknown_order(service: CartService) -> None:
    with pytest.raises(CartValidationError, match="не найден"):
        await service.sync_payment("missing")


async def test_sync_payment_notifies_client_once(
    conn: sqlite3.Connection,
    catalog: Catalog,
    settings: Settings,
) -> None:
    """Переход `pending_payment → paid` уведомляет клиента ровно один раз.

    Повторный sync уже оплаченного заказа перехода не делает и второго
    уведомления не кладёт — иначе воркер и ручная проверка дали бы дубль.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "create_payment":
            return _tool_ok(_payment_payload())
        return _tool_ok(_payment_payload(status="succeeded"))

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        await service.sync_payment(created.order_id)
        await service.sync_payment(created.order_id)
    finally:
        await mcp.aclose()

    messages = SqliteDialogStore(conn).drain_notifications(SESSION)
    assert len(messages) == 1
    assert "Оплата получена" in messages[0]


# --- H3: идемпотентность create_payment_link ------------------------------


class _AsyncScriptTransport(httpx.AsyncBaseTransport):
    """Асинхронный транспорт: настоящий suspend в create_payment.

    `httpx.MockTransport` синхронный — `asyncio.gather` на нём не переключает
    задачи, и тест параллельности проходил бы и без лока. Здесь хендлер
    `await asyncio.sleep(...)`, поэтому второй вызов реально стартует, пока
    первый ждёт ответа MCP. Без лока второй вызов не создал бы дубль (его
    держит claim+дедуп), но вернул бы `forming`/url=None вместо готовой
    ссылки — лок нужен, чтобы повтор дождался ссылки, а не отдал «формируется».
    """

    def __init__(self, script: _McpScript, delay: float = 0.05) -> None:
        self._script = script
        self._delay = delay

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if _method(request) == "tools/call" and _tool_name(request) == "create_payment":
            await asyncio.sleep(self._delay)
        return self._script.handler(request)


class _McpScript:
    """MCP-сервер с переключаемым режимом и счётчиком create_payment.

    Режимы: `ok` — платёж создаётся; `down` — HTTP 503; `forbidden` —
    `isError: true` с текстом forbidden; `tool_error` — `isError: true` без
    forbidden (McpToolError); `timeout` — create_payment падает сетевым
    таймаутом, а get_payments отвечает 503 (сверка недоступна). `get_payments`
    отвечает `payments` (по умолчанию пусто) и считает вызовы в
    `get_payments_calls`.
    """

    def __init__(self) -> None:
        self.mode = "ok"
        self.create_calls = 0
        self.get_payments_calls = 0
        self.payment_seq = 0
        self.payments: list[dict[str, Any]] = []
        # Снимок заказа из БД в момент create_payment (claim ДО ответа MCP).
        self.claim_snapshot: dict[str, Any] | None = None
        self._conn: sqlite3.Connection | None = None

    def bind(self, conn: sqlite3.Connection) -> None:
        """Дать скрипту соединение, чтобы читать claim внутри хендлера."""
        self._conn = conn

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "get_payments":
            self.get_payments_calls += 1
            if self.mode == "timeout":
                # Сверка после неоднозначного таймаута тоже недоступна.
                return httpx.Response(503)
            return _tool_ok({"items": list(self.payments)})
        if self.mode == "timeout":
            # Платёж «создался», но ответ потерян: сетевой таймаут.
            raise httpx.ReadTimeout("timeout", request=request)
        if self.mode == "down":
            return httpx.Response(503)
        if self.mode == "forbidden":
            return _rpc_ok(
                {
                    "content": [{"type": "text", "text": "forbidden"}],
                    "isError": True,
                }
            )
        if self.mode == "tool_error":
            return _rpc_ok(
                {
                    "content": [{"type": "text", "text": "внутренняя ошибка инструмента"}],
                    "isError": True,
                }
            )
        self.create_calls += 1
        self.payment_seq += 1
        if self._conn is not None:
            row = self._conn.execute(
                "SELECT status, confirmation_url FROM orders ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                self.claim_snapshot = {
                    "status": row["status"],
                    "confirmation_url": row["confirmation_url"],
                }
        return _tool_ok(_payment_payload(payment_id=f"pay-{self.payment_seq}"))


def _order_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0])


def _queue_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM pending_payment_queue").fetchone()[0])


async def test_payment_link_concurrent_calls_single_order(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Регрессия H3-A: 5 параллельных вызовов — 1 заказ и 1 MCP create_payment.

    Транспорт асинхронный с реальным `await asyncio.sleep` в create_payment:
    без лока второй вызов стартовал бы, пока первый ждёт ответа MCP, и вернул
    бы `forming`/url=None вместо готовой ссылки (дубль заказа держит claim+дедуп,
    но семантика ожидания ломается). Claim проверяется ДО ответа MCP: внутри
    хендлера заказ уже `pending_payment` без ссылки.
    """
    script = _McpScript()
    script.bind(conn)
    mcp = YooKassaMcpClient(settings, conn, transport=_AsyncScriptTransport(script))
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        results = await asyncio.gather(
            *(service.create_payment_link(SESSION, client_confirmed=True) for _ in range(5))
        )
    finally:
        await mcp.aclose()

    assert _order_count(conn) == 1
    assert script.create_calls == 1
    assert len({result.order_id for result in results}) == 1
    # Claim вставлен синхронно до MCP-вызова: в момент create_payment заказ
    # уже pending_payment и ещё без ссылки.
    assert script.claim_snapshot == {"status": "pending_payment", "confirmation_url": None}
    assert sum(1 for result in results if not result.reused) == 1
    assert all(
        result.confirmation_url == "https://yoomoney.ru/checkout/pay-1" for result in results
    )


async def test_payment_link_three_sequential_calls_reuse(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Регрессия H3: три вызова по неизменной корзине — 1 заказ, reused=True."""
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        results = [
            await service.create_payment_link(SESSION, client_confirmed=True) for _ in range(3)
        ]
    finally:
        await mcp.aclose()

    assert _order_count(conn) == 1
    assert script.create_calls == 1
    assert len({result.order_id for result in results}) == 1
    assert results[0].reused is False
    assert results[1].reused is True
    assert results[2].reused is True
    assert results[2].confirmation_url == "https://yoomoney.ru/checkout/pay-1"
    assert "уже создана" in results[2].message


async def test_payment_link_new_order_after_cart_change(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Смена корзины — новая версия: следующий вызов создаёт новый заказ."""
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        first = await service.create_payment_link(SESSION, client_confirmed=True)
        service.patch_cart(SESSION, {"items": [{"sku": "DECK-45-140", "pieces": 10}]})
        _confirm(conn)
        second = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert _order_count(conn) == 2
    assert script.create_calls == 2
    assert first.order_id != second.order_id
    assert second.reused is False


async def test_payment_link_same_composition_after_patch_reuses(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """R4: правка корзины с ТЕМ ЖЕ составом не создаёт вторую оплачиваемую ссылку.

    `patch_cart` сдвигает `updated_at`, поэтому `latest_for_cart` перестаёт
    находить прежний заказ. Без скана по составу создался бы второй claim +
    второй резерв + вторая живая ссылка — обе оплачиваемы (двойное списание).
    Теперь при идентичном составе и тех же режимах отдаётся прежняя ссылка.
    """
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    reservations = SqliteReservationAdapter(conn)
    service = CartService(conn, catalog, mcp=mcp, reservations=reservations)
    try:
        _add_deck(service)
        _confirm(conn)
        first = await service.create_payment_link(SESSION, client_confirmed=True)
        # Правка с тем же составом/итогом (меняется только причина клиента).
        service.patch_cart(SESSION, {"client_reason": "состав подтверждён"})
        _confirm(conn)
        second = await service.create_payment_link(SESSION, client_confirmed=True)
        assert _order_count(conn) == 1
        assert script.create_calls == 1
        assert second.reused is True
        assert second.order_id == first.order_id
        assert second.confirmation_url == first.confirmation_url
        live = conn.execute(
            "SELECT COUNT(*) FROM orders "
            "WHERE status = 'pending_payment' AND confirmation_url IS NOT NULL"
        ).fetchone()[0]
        assert live == 1
        assert reservations.active_pieces("DECK-45-140", 4000) == 24
        # Иной режим оплаты при живой full-ссылке — прежний гард.
        with pytest.raises(CartValidationError, match="режим оплаты"):
            await service.create_payment_link(
                SESSION, client_confirmed=True, payment_mode="deposit"
            )
        # Реальное изменение состава — отдельный заказ (supersede).
        service.patch_cart(
            SESSION, {"items": [{"sku": "DECK-45-140", "pieces": 10}]}
        )
        _confirm(conn)
        third = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert _order_count(conn) == 2
    assert script.create_calls == 2
    assert third.order_id != first.order_id
    assert third.reused is False


async def test_payment_link_reuse_supersedes_stale_queue(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """C-1: reuse живой ссылки после возврата к прежнему составу гасит queue.

    Живая ссылка X (состав A), затем состав B ушёл в очередь Q (MCP лежал),
    затем клиент вернулся к составу A. Повторное подтверждение переиспользует
    X — и обязано погасить заявку Q (`superseded`), иначе менеджер создаст
    платёж по устаревшей сумме, пока клиент платит по ссылке X.
    """
    state = {"down": False}

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "get_payments":
            return _tool_ok({"items": []})
        if state["down"]:
            return httpx.Response(503)
        return _tool_ok(_payment_payload())

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        first = await service.create_payment_link(SESSION, client_confirmed=True)
        assert first.confirmation_url is not None
        # Состав B: правка + апрув при лежащем MCP → заказ Q в очереди.
        service.patch_cart(
            SESSION, {"items": [{"sku": "DECK-45-140", "pieces": 10}]}
        )
        _confirm(conn)
        state["down"] = True
        queued = await service.create_payment_link(SESSION, client_confirmed=True)
        assert queued.queued is True
        # Возврат к составу A; MCP ожил → переиспользуется ссылка X.
        service.patch_cart(
            SESSION, {"items": [{"sku": "DECK-45-140", "pieces": 24}]}
        )
        _confirm(conn)
        state["down"] = False
        third = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert third.reused is True
    assert third.order_id == first.order_id
    assert third.confirmation_url == first.confirmation_url
    assert _order_count(conn) == 2
    row = conn.execute(
        "SELECT status FROM pending_payment_queue WHERE order_id = ?",
        (queued.order_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == "superseded"


async def test_payment_link_already_paid_after_sync(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Регрессия H3-B: оплаченный заказ — already_paid, без нового MCP-вызова."""
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        conn.execute(
            "UPDATE orders SET status = 'paid', payment_status = 'succeeded' "
            "WHERE order_id = ?",
            (created.order_id,),
        )
        conn.commit()
        again = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert _order_count(conn) == 1
    assert script.create_calls == 1
    assert again.already_paid is True
    assert again.reused is True
    assert again.order_id == created.order_id
    assert again.confirmation_url is None


async def test_payment_link_succeeded_unsynced_is_already_paid(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Регрессия H3-B: payment_status=succeeded при status pending — already_paid."""
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        conn.execute(
            "UPDATE orders SET payment_status = 'succeeded' WHERE order_id = ?",
            (created.order_id,),
        )
        conn.commit()
        again = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert _order_count(conn) == 1
    assert script.create_calls == 1
    assert again.already_paid is True


async def test_payment_link_canceled_payment_creates_new_order(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Регрессия H3-C: отменённый платёж не переиспользуется — новый заказ."""
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        conn.execute(
            "UPDATE orders SET payment_status = 'canceled' WHERE order_id = ?",
            (created.order_id,),
        )
        conn.commit()
        again = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert _order_count(conn) == 2
    assert script.create_calls == 2
    assert again.order_id != created.order_id
    assert again.reused is False


async def test_payment_link_degraded_retry_updates_queue(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Регрессия H3-D: MCP лежит — 1 заказ и 1 queue-строка; ожил — url и без очереди."""
    script = _McpScript()
    script.mode = "down"
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        first = await service.create_payment_link(SESSION, client_confirmed=True)
        second = await service.create_payment_link(SESSION, client_confirmed=True)
        assert first.queued is True
        assert second.queued is True
        assert first.order_id == second.order_id
        assert _order_count(conn) == 1
        assert _queue_count(conn) == 1

        script.mode = "ok"
        recovered = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert recovered.queued is False
    assert recovered.order_id == first.order_id
    assert recovered.confirmation_url == "https://yoomoney.ru/checkout/pay-1"
    assert _order_count(conn) == 1
    assert _queue_count(conn) == 0
    order = service._orders.get_order(first.order_id)  # noqa: SLF001
    assert order is not None
    assert order.yookassa_payment_id == "pay-1"


async def test_payment_link_stale_claim_creates_new_order(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Мёртвый claim (старше TTL, без очереди) помечается canceled, создаётся новый."""
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        stale_at = (datetime.now(UTC) - timedelta(seconds=200)).isoformat()
        # Версия корзины строго раньше claim: иначе дедуп не найдёт заказ
        # (created_at > carts.updated_at) и мёртвый claim останется висеть.
        cart_at = (datetime.now(UTC) - timedelta(seconds=201)).isoformat()
        conn.execute(
            "UPDATE orders SET confirmation_url = NULL, yookassa_payment_id = NULL, "
            "payment_status = NULL, created_at = ? WHERE order_id = ?",
            (stale_at, created.order_id),
        )
        conn.commit()
        # Свежесть подтверждения считается от carts.updated_at: сдвигаем и его,
        # чтобы гард не отклонил вызов раньше дедупликации.
        conn.execute(
            "UPDATE carts SET updated_at = ? WHERE session_id = ?", (cart_at, SESSION)
        )
        conn.commit()
        again = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert _order_count(conn) == 2
    assert script.create_calls == 2
    assert again.order_id != created.order_id
    old = service._orders.get_order(created.order_id)  # noqa: SLF001
    assert old is not None
    assert old.payment_status == "canceled"


async def test_payment_link_fresh_claim_reports_forming(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Свежий claim без ссылки и без очереди — forming, без MCP-вызова."""
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        conn.execute(
            "UPDATE orders SET confirmation_url = NULL, yookassa_payment_id = NULL, "
            "payment_status = NULL WHERE order_id = ?",
            (created.order_id,),
        )
        conn.commit()
        again = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert _order_count(conn) == 1
    assert script.create_calls == 1
    assert again.forming is True
    assert again.confirmation_url is None
    assert "формируется" in again.message
    assert again.payable_rub == pytest.approx(again.total_rub)
    assert again.remaining_rub == pytest.approx(0.0)


async def test_payment_link_forbidden_marks_claim_canceled(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Forbidden: claim помечается canceled, следующий вызов создаёт новый заказ."""
    script = _McpScript()
    script.mode = "forbidden"
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        rejected = await service.create_payment_link(SESSION, client_confirmed=True)
        assert rejected.queued is False
        assert rejected.confirmation_url is None
        order = service._orders.get_order(rejected.order_id)  # noqa: SLF001
        assert order is not None
        assert order.payment_status == "canceled"

        script.mode = "ok"
        again = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert again.order_id != rejected.order_id
    assert again.confirmation_url == "https://yoomoney.ru/checkout/pay-1"
    assert _order_count(conn) == 2

# --- раунд 4: сирота-услуга, queue-гигиена, reconcile, cosmetic ------------


def test_remove_lumber_cascades_service_after_length_change(
    service: CartService, conn: sqlite3.Connection
) -> None:
    """BLOCKING 1: услуга, поправленная отдельно, не переживает смену длины доски.

    Сценарий ревьюера: доска 10 шт/4000 + PAINT → PAINT отдельно 5 шт →
    доска 2 шт/6000 (тройка услуги не совпадает) → remove доски. Каскад по
    parent_sku без длины убирает услугу, корзина пуста, оплата отклоняется.
    """
    service.update_cart(
        SESSION, sku="DECK-45-140", pieces=10, length_mm=4000, services=["PAINT"]
    )
    service.patch_cart(SESSION, {"items": [{"sku": "PAINT", "pieces": 5}]})
    service.update_cart(SESSION, sku="DECK-45-140", pieces=2, length_mm=6000)
    state = service.patch_cart(SESSION, {"items": [{"sku": "DECK-45-140", "remove": True}]})
    assert state.items == []
    snapshot = service.cart_snapshot(SESSION)
    assert snapshot["items"] == []
    assert snapshot["total_rub"] == 0
    _confirm(conn)
    with pytest.raises(CartValidationError, match="корзина пуста"):
        asyncio.run(service.create_payment_link(SESSION, client_confirmed=True))


def test_patch_cart_parent_sku_on_lumber_rejected(service: CartService) -> None:
    """COSMETIC: parent_sku у не-service позиции — ошибка, а не молчаливый игнор."""
    _add_deck(service)
    before = service.cart_snapshot(SESSION)
    with pytest.raises(CartValidationError, match="parent_sku"):
        service.patch_cart(
            SESSION,
            {"items": [{"sku": "DECK-45-140", "pieces": 10, "parent_sku": "BEAM-100-100"}]},
        )
    assert service.cart_snapshot(SESSION) == before


def test_patch_cart_unknown_header_key_rejected(service: CartService) -> None:
    """COSMETIC: неизвестное поле заголовка PATCH — CartValidationError."""
    _add_deck(service)
    before = service.cart_snapshot(SESSION)
    with pytest.raises(CartValidationError, match="неизвестные поля"):
        service.patch_cart(SESSION, {"foo": 1})
    assert service.cart_snapshot(SESSION) == before


def test_service_missing_from_catalog_on_reprice_is_validation_error(
    service: CartService, conn: sqlite3.Connection
) -> None:
    """COSMETIC: услуга из корзины, пропавшая из каталога, — CartValidationError."""
    service.update_cart(
        SESSION, sku="DECK-45-140", pieces=10, length_mm=4000, services=["PAINT"]
    )
    conn.execute("UPDATE cart_items SET sku = 'GONE-SVC' WHERE sku = 'PAINT'")
    conn.commit()
    with pytest.raises(CartValidationError, match="GONE-SVC"):
        service.update_cart(SESSION, sku="DECK-45-140", pieces=12, length_mm=4000)


async def test_payment_link_forbidden_marks_queue_failed(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """NOTABLE 3: повтор из очереди отклонён — queue failed, заказ canceled, новый заказ."""
    script = _McpScript()
    script.mode = "down"
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        queued = await service.create_payment_link(SESSION, client_confirmed=True)
        assert queued.queued is True
        assert _queue_count(conn) == 1

        script.mode = "forbidden"
        rejected = await service.create_payment_link(SESSION, client_confirmed=True)
        assert rejected.queued is False
        assert rejected.order_id == queued.order_id
        row = conn.execute(
            "SELECT status, last_error FROM pending_payment_queue WHERE order_id = ?",
            (queued.order_id,),
        ).fetchone()
        assert row is not None
        assert row["status"] == "failed"
        assert "forbidden" in row["last_error"]
        order = service._orders.get_order(queued.order_id)  # noqa: SLF001
        assert order is not None
        assert order.payment_status == "canceled"

        script.mode = "ok"
        again = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert again.order_id != queued.order_id
    assert again.confirmation_url == "https://yoomoney.ru/checkout/pay-1"
    assert _order_count(conn) == 2


async def test_payment_link_tool_error_marks_claim_canceled(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """COSMETIC: isError без forbidden (McpToolError) — claim canceled, error-dict."""
    script = _McpScript()
    script.mode = "tool_error"
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        rejected = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert rejected.queued is False
    assert rejected.confirmation_url is None
    assert rejected.payment_status == "canceled"
    assert "отклонил" in rejected.message
    order = service._orders.get_order(rejected.order_id)  # noqa: SLF001
    assert order is not None
    assert order.payment_status == "canceled"
    assert _queue_count(conn) == 0


async def test_payment_link_tool_error_marks_queue_failed(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """COSMETIC: tool-error на повторе из очереди — queue failed, заказ canceled."""
    script = _McpScript()
    script.mode = "down"
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        queued = await service.create_payment_link(SESSION, client_confirmed=True)
        script.mode = "tool_error"
        rejected = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert rejected.order_id == queued.order_id
    assert rejected.payment_status == "canceled"
    row = conn.execute(
        "SELECT status, last_error FROM pending_payment_queue WHERE order_id = ?",
        (queued.order_id,),
    ).fetchone()
    assert row is not None
    assert row["status"] == "failed"
    assert "внутренняя ошибка" in row["last_error"]


async def test_payment_link_queue_retry_success_clears_queue(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """NOTABLE 3: успех queue-повтора — queue пуста, заказ с url и payment_id."""
    script = _McpScript()
    script.mode = "down"
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        queued = await service.create_payment_link(SESSION, client_confirmed=True)
        assert _queue_count(conn) == 1
        script.mode = "ok"
        recovered = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert recovered.queued is False
    assert recovered.order_id == queued.order_id
    assert recovered.confirmation_url == "https://yoomoney.ru/checkout/pay-1"
    assert _queue_count(conn) == 0
    order = service._orders.get_order(queued.order_id)  # noqa: SLF001
    assert order is not None
    assert order.confirmation_url == recovered.confirmation_url
    assert order.yookassa_payment_id == recovered.payment_id


async def test_payment_link_queue_retry_reconciles_existing_payment(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """NOTABLE 4: неоднозначный таймаут — queue-повтор находит платёж, не создаёт второй.

    create_payment падает таймаутом (платёж реально создан), сверка внутри
    клиента тоже падает (503 на get_payments) → заказ в очереди. Повтор из
    очереди сначала сверяет get_payments, находит платёж и НЕ вызывает
    create_payment второй раз.
    """
    script = _McpScript()
    script.mode = "timeout"
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        queued = await service.create_payment_link(SESSION, client_confirmed=True)
        assert queued.queued is True
        assert _queue_count(conn) == 1
        order = service._orders.get_order(queued.order_id)  # noqa: SLF001
        assert order is not None
        created_calls = script.create_calls

        # Платёж реально создался: он виден в списке, сверка теперь работает.
        script.mode = "ok"
        script.payments = [
            _payment_payload(
                payment_id="pay-existing",
                value=f"{order.total_rub:.2f}",
            )
            | {"description": order.description_short}
        ]
        recovered = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert recovered.queued is False
    assert recovered.order_id == queued.order_id
    assert recovered.payment_id == "pay-existing"
    assert recovered.confirmation_url == "https://yoomoney.ru/checkout/pay-existing"
    assert script.create_calls == created_calls
    assert _queue_count(conn) == 0
    stored = service._orders.get_order(queued.order_id)  # noqa: SLF001
    assert stored is not None
    assert stored.yookassa_payment_id == "pay-existing"


async def test_payment_link_reuse_removes_phantom_queue_row(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """NOTABLE 3: фантомная queue-строка у заказа С ссылкой удаляется при reuse.

    Сценарий краша между коммитами: заказ уже получил url, но queue-строка
    осталась. Повторный вызов переиспользует ссылку (без нового MCP-платежа)
    и убирает заявку, чтобы менеджер не создал второй платёж.
    """
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        assert created.confirmation_url
        # Версия корзины строго раньше claim: иначе дедуп не найдёт заказ
        # (created_at > carts.updated_at). Подтверждение тоже сдвигаем раньше
        # версии — гард свежести не мешает.
        cart_at = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
        conn.execute(
            "UPDATE carts SET updated_at = ? WHERE session_id = ?", (cart_at, SESSION)
        )
        conn.execute(
            "UPDATE messages SET created_at = ? WHERE session_id = ?",
            ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), SESSION),
        )
        conn.execute(
            "INSERT INTO pending_payment_queue "
            "(session_id, order_id, amount_rub, description, created_at, status) "
            "VALUES (?, ?, ?, ?, ?, 'queued')",
            (SESSION, created.order_id, created.total_rub, "фантом", "2026-01-15T10:00:00Z"),
        )
        conn.commit()
        assert _queue_count(conn) == 1
        again = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert again.reused is True
    assert again.forming is False
    assert again.order_id == created.order_id
    assert again.confirmation_url == created.confirmation_url
    assert _queue_count(conn) == 0
    assert script.create_calls == 1


async def test_payment_link_board_length_change_resyncs_service(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """BLOCKING 1 (раунд 5): смена длины доски пересобирает отдельно правленную услугу.

    Услуга, отредактированная отдельно (pieces=5), при смене длины доски
    синхронизируется по parent_sku (длина+штуки), а не остаётся сиротой с
    чужими габаритами. Оплата проходит с согласованной услугой.
    """
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        service.update_cart(
            SESSION, sku="DECK-45-140", pieces=10, length_mm=4000, services=["PAINT"]
        )
        service.patch_cart(SESSION, {"items": [{"sku": "PAINT", "pieces": 5}]})
        service.update_cart(SESSION, sku="DECK-45-140", pieces=2, length_mm=6000)
        state = service._orders.get_cart(SESSION)  # noqa: SLF001
        assert state is not None
        svc = next(i for i in state.items if i.sku == "PAINT")
        assert svc.length_mm == 6000
        assert svc.pieces == 2
        _confirm(conn)
        result = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert result.confirmation_url
    assert script.create_calls == 1


async def test_payment_link_rejects_service_more_pieces_than_board(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """BLOCKING 1 (раунд 5): гард оплаты — услуга не может превышать штуки доски."""
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        service.update_cart(
            SESSION, sku="PAINT", pieces=30, length_mm=4000, parent_sku="DECK-45-140"
        )
        _confirm(conn)
        with pytest.raises(CartValidationError, match="не согласована с доской"):
            await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert script.create_calls == 0


async def test_payment_link_new_cart_version_supersedes_stale_queue(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """NOTABLE 3 (раунд 5): новая версия корзины гасит queued-заявку прежнего заказа."""
    script = _McpScript()
    script.mode = "down"
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        queued = await service.create_payment_link(SESSION, client_confirmed=True)
        assert queued.queued is True
        assert _queue_count(conn) == 1
        service.patch_cart(SESSION, {"items": [{"sku": "DECK-45-140", "pieces": 10}]})
        _confirm(conn)
        script.mode = "ok"
        fresh = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert fresh.order_id != queued.order_id
    assert fresh.confirmation_url
    rows = conn.execute("SELECT order_id, status FROM pending_payment_queue").fetchall()
    stale = [r for r in rows if r["order_id"] == queued.order_id]
    assert stale and stale[0]["status"] == "superseded"
    assert not [r for r in rows if r["order_id"] == fresh.order_id]


async def test_payment_link_paid_order_clears_phantom_queue(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """NOTABLE 4 (раунд 5): фантомная queue-строка у оплаченного заказа удаляется."""
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        conn.execute(
            "UPDATE orders SET status = 'paid', payment_status = 'succeeded' "
            "WHERE order_id = ?",
            (created.order_id,),
        )
        cart_at = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
        conn.execute(
            "UPDATE carts SET updated_at = ? WHERE session_id = ?", (cart_at, SESSION)
        )
        conn.execute(
            "UPDATE messages SET created_at = ? WHERE session_id = ?",
            ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), SESSION),
        )
        conn.execute(
            "INSERT INTO pending_payment_queue "
            "(session_id, order_id, amount_rub, description, created_at, status) "
            "VALUES (?, ?, ?, ?, ?, 'queued')",
            (SESSION, created.order_id, created.total_rub, "фантом", "2026-01-15T10:00:00Z"),
        )
        conn.commit()
        assert _queue_count(conn) == 1
        again = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert again.already_paid is True
    assert _queue_count(conn) == 0
    assert script.create_calls == 1


def test_patch_cart_board_length_change_resyncs_service(
    service: CartService, conn: sqlite3.Connection
) -> None:
    """BLOCKING 1 (раунд 6): REST-смена длины доски тоже пересобирает услугу.

    Dedicated-регрессия REST-пути (агентный покрыт отдельно): patch_cart доски
    с новой длиной синхронизирует отдельно правленную услугу по parent_sku.
    """
    service.update_cart(
        SESSION, sku="DECK-45-140", pieces=10, length_mm=4000, services=["PAINT"]
    )
    service.patch_cart(SESSION, {"items": [{"sku": "PAINT", "pieces": 5}]})
    state = service.patch_cart(
        SESSION, {"items": [{"sku": "DECK-45-140", "pieces": 2, "length_mm": 6000}]}
    )
    svc = next(i for i in state.items if i.sku == "PAINT")
    assert svc.length_mm == 6000
    assert svc.pieces == 2


# --- атомарный claim + supersede, снимок позиций в заказе ------------------


async def test_payment_link_claim_and_supersede_single_commit(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Claim и гашение прежней queued-заявки — один коммит.

    Сбой MCP после claim не должен оставить менеджеру заявку по устаревшей
    сумме: к моменту create_payment прежняя строка уже superseded, а новая
    версия корзины не имеет ни одной queued-строки.
    """
    script = _McpScript()
    script.mode = "down"
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        queued = await service.create_payment_link(SESSION, client_confirmed=True)
        assert queued.queued is True
        service.patch_cart(SESSION, {"items": [{"sku": "DECK-45-140", "pieces": 10}]})
        _confirm(conn)
        script.mode = "ok"
        fresh = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    rows = conn.execute("SELECT order_id, status FROM pending_payment_queue").fetchall()
    assert [r["status"] for r in rows if r["order_id"] == queued.order_id] == ["superseded"]
    assert not [r for r in rows if r["order_id"] == fresh.order_id]
    assert fresh.confirmation_url


async def test_payment_link_order_snapshots_cart_items(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Заказ хранит снимок позиций: правка корзины после оплаты его не меняет."""
    script = _McpScript()
    mcp = _make_mcp(settings, conn, script.handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        service.update_cart(
            SESSION, sku="DECK-45-140", pieces=10, length_mm=4000, services=["PAINT"]
        )
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        service.patch_cart(SESSION, {"items": [{"sku": "DECK-45-140", "pieces": 3}]})
    finally:
        await mcp.aclose()

    order = service._orders.get_order(created.order_id)  # noqa: SLF001
    assert order is not None
    assert [item.sku for item in order.items] == ["DECK-45-140", "PAINT"]
    deck = next(item for item in order.items if item.sku == "DECK-45-140")
    assert deck.pieces == 10
    assert deck.line.amount == pytest.approx(4500.0)
    dumped = order.model_dump()
    assert dumped["items"][0]["sku"] == "DECK-45-140"
    assert dumped["items"][0]["line"]["unit"] == "pi"


# --- регрессии: отмена вызова и гард превью -------------------------------


async def test_payment_link_cancelled_queues_order(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """N3: отмена create_payment (дедлайн) ставит заказ в очередь менеджеру.

    Исход вызова неизвестен: claim без ссылки не виден ни напоминаниям, ни
    polling, поэтому заказ уходит в очередь, а отмена пробрасывается дальше.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "get_payments":
            return _tool_ok({"items": []})
        raise asyncio.CancelledError

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        with pytest.raises(asyncio.CancelledError):
            await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    row = conn.execute(
        "SELECT amount_rub, status, last_error FROM pending_payment_queue"
    ).fetchone()
    assert row is not None
    assert row["status"] == "queued"
    assert row["amount_rub"] == pytest.approx(10800.0)
    assert "исход create_payment неизвестен" in row["last_error"]


def test_preview_order_change_rejects_orphan_service(
    service: CartService, catalog: Catalog
) -> None:
    """N11: превью правки оплаченного заказа fail-closed по услугам.

    В снимке заказа услуга рассогласована с доской (покраска 40 шт при
    24 досках). Правка касается другой позиции, но превью всё равно
    отклоняется: иначе после апрува заказ не пройдёт собственный гард
    оплаты корзины.
    """
    deck = catalog.lumber_by_sku("DECK-45-140")
    paint = catalog.service_by_sku("PAINT")
    screw = catalog.piece_good_by_sku("SCREW-5-50-100")
    dims = deck.dimensions(4000)
    board = CartItem(
        kind="lumber",
        sku=deck.sku,
        length_mm=4000,
        pieces=24,
        line=price_line(deck, 24, "pi", 4000),
    )
    orphan_paint = CartItem(
        kind="service",
        sku=paint.sku,
        parent_sku=deck.sku,
        length_mm=4000,
        pieces=40,
        line=service_lines(dims, 40, [paint])[0],
    )
    screws = CartItem(
        kind="piece",
        sku=screw.sku,
        length_mm=None,
        pieces=5,
        line=price_line(screw, 5, "pi"),
    )

    with pytest.raises(CartValidationError, match="не согласована"):
        service.preview_order_change(
            [board, orphan_paint, screws], [{"sku": screw.sku, "pieces": 6}]
        )


def test_preview_order_change_removing_board_cascades_services(
    service: CartService, catalog: Catalog
) -> None:
    """Удаление доски в превью удаляет и её услуги — сироты не остаётся."""
    deck = catalog.lumber_by_sku("DECK-45-140")
    paint = catalog.service_by_sku("PAINT")
    dims = deck.dimensions(4000)
    board = CartItem(
        kind="lumber",
        sku=deck.sku,
        length_mm=4000,
        pieces=2,
        line=price_line(deck, 2, "pi", 4000),
    )
    paint_item = CartItem(
        kind="service",
        sku=paint.sku,
        parent_sku=deck.sku,
        length_mm=4000,
        pieces=2,
        line=service_lines(dims, 2, [paint])[0],
    )
    beam = catalog.lumber_by_sku("BEAM-100-100")
    beam_item = CartItem(
        kind="lumber",
        sku=beam.sku,
        length_mm=beam.lengths_mm[0],
        pieces=1,
        line=price_line(beam, 1, "pi", beam.lengths_mm[0]),
    )

    state = service.preview_order_change(
        [board, paint_item, beam_item], [{"sku": deck.sku, "remove": True}]
    )

    assert [item.sku for item in state.items] == [beam.sku]


# --- депозит, контакт, резерв, МойСклад, чеки -----------------------------


def _profile(**overrides: Any) -> TenantProfile:
    """Профиль тенанта с депозитом 20% / 3000 и зонами доставки."""
    base: dict[str, Any] = {
        "tenant_id": "lumber",
        "display_name": "Лесобаза",
        "brand_name": "Лесобаза",
        "tagline": "Пиломатериалы",
        "default_gap_mm": 5.0,
        "default_waste": 0.10,
        "delivery_zones": [
            {"zone_id": "pickup", "name": "Самовывоз", "estimate_rub": 0},
            {"zone_id": "spb", "name": "СПб", "estimate_rub": 3500},
        ],
    }
    base.update(overrides)
    return TenantProfile.model_validate(base)


def _success_handler(seen: list[dict[str, Any]]) -> Callable[[httpx.Request], httpx.Response]:
    """MCP-заглушка: initialize + успешный create_payment, тела в `seen`."""

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        seen.append(json.loads(request.content))
        return _tool_ok(_payment_payload(value="3000.00"))

    return handler


async def test_deposit_payment_splits_amount(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Депозит — максимум из 20% и 3000 ₽; остаток сохраняется в заказе."""
    seen: list[dict[str, Any]] = []
    mcp = _make_mcp(settings, conn, _success_handler(seen))
    service = CartService(conn, catalog, mcp=mcp, tenant_profile=_profile())
    try:
        _add_deck(service)
        _confirm(conn)
        result = await service.create_payment_link(
            SESSION, client_confirmed=True, payment_mode="deposit"
        )
    finally:
        await mcp.aclose()

    assert result.total_rub == pytest.approx(10800.0)
    order = service._orders.get_order(result.order_id)  # noqa: SLF001
    assert order is not None
    assert order.payment_mode == "deposit"
    assert order.deposit_rub == pytest.approx(3000.0)
    assert order.remaining_rub == pytest.approx(7800.0)
    assert order.paid_rub == pytest.approx(0.0)
    # В create_payment ушёл именно депозит.
    arguments = seen[-1]["params"]["arguments"]
    assert arguments["amount"]["value"] == "3000.00"
    # payable_rub — ровно сумма вызова, а не «20%» (минимум 3000 важнее).
    assert result.deposit_rub == pytest.approx(3000.0)
    assert result.payable_rub == pytest.approx(3000.0)
    assert result.remaining_rub == pytest.approx(7800.0)


async def test_deposit_percent_above_minimum(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Большая корзина: депозит = 20% итога, если это больше минимума."""
    seen: list[dict[str, Any]] = []
    mcp = _make_mcp(settings, conn, _success_handler(seen))
    service = CartService(
        conn, catalog, mcp=mcp, tenant_profile=_profile(deposit_min_rub=1000)
    )
    try:
        # 24 доски ≈ 10800 ₽ → 20% = 2160 ₽ (больше минимума 1000 ₽).
        _add_deck(service)
        _confirm(conn)
        result = await service.create_payment_link(
            SESSION, client_confirmed=True, payment_mode="deposit"
        )
    finally:
        await mcp.aclose()

    order = service._orders.get_order(result.order_id)  # noqa: SLF001
    assert order is not None
    assert order.deposit_rub == pytest.approx(round(result.total_rub * 0.20, 2))
    assert order.remaining_rub == pytest.approx(
        round(result.total_rub - order.deposit_rub, 2)
    )


async def test_full_payment_has_no_deposit(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Полная оплата: депозит 0, остаток 0, режим full."""
    mcp = _make_mcp(settings, conn, _success_handler([]))
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        result = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    order = service._orders.get_order(result.order_id)  # noqa: SLF001
    assert order is not None
    assert order.payment_mode == "full"
    assert order.deposit_rub == pytest.approx(0.0)
    assert order.remaining_rub == pytest.approx(0.0)
    assert result.payable_rub == pytest.approx(result.total_rub)
    assert result.remaining_rub == pytest.approx(0.0)


async def test_dedup_separates_payment_modes(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Смена режима оплаты до живой ссылки — новый заказ, не переиспользование.

    Заказ в очереди (ссылки ещё нет, `confirmation_url is None`) не блокирует
    смену режима: `deposit` создаёт отдельный заказ. После ЖИВОЙ ссылки смена
    режима запрещена (см. тест N-2 ниже) — это другой, более строгий гард.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "get_payments":
            return _tool_ok({"items": []})
        return httpx.Response(503)

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp, tenant_profile=_profile())
    try:
        _add_deck(service)
        _confirm(conn)
        full = await service.create_payment_link(SESSION, client_confirmed=True)
        assert full.queued is True
        assert full.confirmation_url is None
        deposit = await service.create_payment_link(
            SESSION, client_confirmed=True, payment_mode="deposit"
        )
    finally:
        await mcp.aclose()

    assert full.order_id != deposit.order_id
    count = conn.execute(
        "SELECT COUNT(*) FROM orders WHERE session_id = ?", (SESSION,)
    ).fetchone()[0]
    assert count == 2


async def test_contact_required_guard(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """При включённом флаге заказ без контакта не создаётся и MCP не зовётся."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _rpc_ok({"protocolVersion": "2025-03-26"})

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp, require_contact=True)
    try:
        _add_deck(service)
        _confirm(conn)
        with pytest.raises(CartValidationError, match="имя и телефон"):
            await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert calls == []
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


async def test_reservation_holds_stock(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Успешный заказ создаёт активный резерв с дедлайном."""
    reservations = SqliteReservationAdapter(conn)
    mcp = _make_mcp(settings, conn, _success_handler([]))
    service = CartService(conn, catalog, mcp=mcp, reservations=reservations)
    try:
        _add_deck(service)
        _confirm(conn)
        result = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    rows = reservations.active_for_order(result.order_id)
    assert len(rows) == 1
    assert rows[0]["pieces"] == 24
    order = service._orders.get_order(result.order_id)  # noqa: SLF001
    assert order is not None
    assert order.reservation_expires_at is not None
    assert datetime.fromisoformat(order.reservation_expires_at).tzinfo is not None


async def test_reservation_shortage_blocks_payment(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Нехватка склада — понятная ошибка, заказ не остаётся в базе."""
    reservations = SqliteReservationAdapter(conn)
    mcp = _make_mcp(settings, conn, _success_handler([]))
    service = CartService(conn, catalog, mcp=mcp, reservations=reservations)
    try:
        _add_deck(service)
        conn.execute(
            "UPDATE inventory SET stock_qty = 3 "
            "WHERE sku = 'DECK-45-140' AND length_mm = 4000"
        )
        conn.commit()
        _confirm(conn)
        with pytest.raises(CartValidationError, match="не хватает остатка"):
            await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    assert reservations.list_active() == []


class _FailingMs:
    """МойСклад-заглушка: любой вызов заказа падает."""

    async def create_customer_order(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("МойСклад недоступен")


async def test_moysklad_failure_does_not_fail_payment(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Сбой МойСклад помечается failed, но ссылка на оплату остаётся."""
    mcp = _make_mcp(settings, conn, _success_handler([]))
    service = CartService(conn, catalog, mcp=mcp, ms=_FailingMs())
    try:
        _add_deck(service)
        _confirm(conn)
        result = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert result.confirmation_url == "https://yoomoney.ru/checkout/pay-1"
    # Синхронизация МойСклад уходит в фоновую задачу вне бюджета чата:
    # ждём её и проверяем, что сбой помечен failed, а платёж уцелел.
    await service.flush_ms_sync()
    order = service._orders.get_order(result.order_id)  # noqa: SLF001
    assert order is not None
    assert order.ms_sync_status == "failed"
    assert order.yookassa_payment_id == "pay-1"


async def test_receipt_without_contact_fails_closed(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Чек включён, контакта нет — заказ не создаётся, MCP не вызывается."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _rpc_ok({"protocolVersion": "2025-03-26"})

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp, receipts_enabled=True)
    try:
        _add_deck(service)
        _confirm(conn)
        with pytest.raises(CartValidationError, match="чек не собрался"):
            await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert calls == []
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


# --- ночное ревью: M2 идемпотентность, M6 гард, M8 дефолты, M9c фон, minor9 --


async def test_sync_cancelled_order_not_resurrected(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """M2: succeeded после cancelled НЕ воскрешает заказ и не шлёт уведомление.

    Раньше sync безусловно переводил заказ в paid: отменённый заказ «оживал»
    с восстановленным paid_rub. Теперь финальный статус не переписывается.
    """
    statuses = ["canceled", "succeeded"]

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "create_payment":
            return _tool_ok(_payment_payload())
        return _tool_ok(_payment_payload(status=statuses.pop(0)))

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        cancelled = await service.sync_payment(created.order_id)
        assert cancelled.status == "cancelled"
        revived = await service.sync_payment(created.order_id)
    finally:
        await mcp.aclose()

    assert revived.status == "cancelled"
    assert revived.paid_rub == pytest.approx(0.0)
    stored = service._orders.get_order(created.order_id)  # noqa: SLF001
    assert stored is not None and stored.status == "cancelled"
    notes = SqliteDialogStore(conn).drain_notifications(SESSION)
    # Ровно одно уведомление — об отмене; «Оплата получена» после воскрешения нет.
    assert len(notes) == 1
    assert "Оплата получена" not in notes[0]


async def test_sync_pending_to_cancelled_releases_reservation(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """M2: pending → cancelled освобождает резерв и чистит дедлайн в заказе."""
    reservations = SqliteReservationAdapter(conn)

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "create_payment":
            return _tool_ok(_payment_payload())
        return _tool_ok(_payment_payload(status="canceled"))

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp, reservations=reservations)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        assert reservations.active_for_order(created.order_id)
        order = await service.sync_payment(created.order_id)
    finally:
        await mcp.aclose()

    assert order.status == "cancelled"
    assert order.reservation_expires_at is None
    assert reservations.active_for_order(created.order_id) == []


async def test_sync_cancelled_update_error_rolls_back_reservation(
    conn: sqlite3.Connection,
    catalog: Catalog,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C-a: сбой записи отмены откатывает и освобождение резерва.

    `release(commit=False)` + `update_order` + commit — одна транзакция.
    Неожиданная sqlite-ошибка не оставляет открытую транзакцию, а резерв
    не теряется: освобождение откатывается вместе с записью.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "create_payment":
            return _tool_ok(_payment_payload())
        return _tool_ok(_payment_payload(status="canceled"))

    reservations = SqliteReservationAdapter(conn)
    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp, reservations=reservations)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        await service.flush_ms_sync()
        assert reservations.active_for_order(created.order_id)

        def _boom(*args: Any, **kwargs: Any) -> None:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(service._orders, "update_order", _boom)  # noqa: SLF001
        with pytest.raises(sqlite3.OperationalError):
            await service.sync_payment(created.order_id)
    finally:
        await mcp.aclose()

    assert conn.in_transaction is False
    stored = service._orders.get_order(created.order_id)  # noqa: SLF001
    assert stored is not None and stored.status == "pending_payment"
    assert reservations.active_for_order(created.order_id)


async def test_mode_change_blocked_after_live_link(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """M6: после живой ссылки режим оплаты/доставки менять нельзя.

    Повтор того же значения (no-op) разрешён; новых заказов правка не создаёт.
    """
    mcp = _make_mcp(settings, conn, _success_handler([]))
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        await service.create_payment_link(SESSION, client_confirmed=True)
        before = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        # No-op по current значению (full) — не отклоняется.
        service.patch_cart(SESSION, {"payment_mode": "full"})
        with pytest.raises(CartValidationError, match="Ссылка на оплату"):
            service.patch_cart(SESSION, {"payment_mode": "deposit"})
        with pytest.raises(CartValidationError, match="Ссылка на оплату"):
            service.patch_cart(SESSION, {"delivery_mode": "delivery"})
    finally:
        await mcp.aclose()

    after = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    assert after == before


def test_mode_change_before_link_allowed(service: CartService) -> None:
    """M6: до создания ссылки смена режима оплаты/доставки разрешена."""
    _add_deck(service)
    state = service.patch_cart(
        SESSION, {"payment_mode": "deposit", "delivery_mode": "delivery"}
    )
    assert state.payment_mode == "deposit"
    assert state.delivery_mode == "delivery"


def test_tiles_tenant_defaults_and_description(tmp_path: Path) -> None:
    """M8: дефолт зазора — из профиля (2 мм), описание без «пиломатериалов»."""
    tiles_dir = CONFIG_DIR / "tenants" / "tiles"
    tiles_catalog = Catalog.load(tiles_dir / "catalog.json")
    conn = connect(tmp_path / "tiles.db")
    init_schema(conn)
    reset_and_seed(
        conn, tiles_catalog, load_kb_articles(tiles_dir / "kb.json")
    )
    profile = TenantRegistry.load(CONFIG_DIR / "tenants").get("tiles")
    service = CartService(conn, tiles_catalog, tenant_profile=profile)
    try:
        state = service.update_cart(
            "s-tiles", sku="TILE-600-600", length_m=3.0, width_m=3.0
        )
        assert state.gap_mm == pytest.approx(2.0)
        assert state.waste == pytest.approx(0.10)
        desc = service._order_description(  # noqa: SLF001
            "abcdef123456", 5000.0, "full", 0.0, 0.0
        )
        assert "пиломатериалы" not in desc
        assert "товары и услуги" in desc
        # Зазор 5 мм — уже не дефолт домена, нужна причина клиента.
        with pytest.raises(CartValidationError, match="причины клиента"):
            service.calculate_coverage("TILE-600-600", 3.0, 3.0, gap_mm=5.0)
    finally:
        conn.close()


class _OkMs:
    """МойСклад-заглушка: успешно создаёт заказ покупателя."""

    def __init__(self) -> None:
        self.calls = 0

    async def create_customer_order(
        self, positions: Any, *, agent_name: str, order_name: str | None = None
    ) -> dict[str, Any]:
        self.calls += 1
        return {"id": "ms-9", "name": "DEMO-9"}


async def test_flush_ms_sync_waits_for_synced(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """M9c: синхронизация МС идёт фоном, flush дожидается статуса synced."""
    ms = _OkMs()
    mcp = _make_mcp(settings, conn, _success_handler([]))
    service = CartService(conn, catalog, mcp=mcp, ms=ms)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        order = service._orders.get_order(created.order_id)  # noqa: SLF001
        assert order is not None
        assert order.ms_sync_status == "pending"
        await service.flush_ms_sync()
    finally:
        await mcp.aclose()

    order = service._orders.get_order(created.order_id)  # noqa: SLF001
    assert order is not None
    assert order.ms_sync_status == "synced"
    assert order.ms_order_id == "ms-9"


class _ExplodingReservations:
    """Адаптер резервов, падающий НЕ ошибкой валидации (эмуляция sqlite-сбоя)."""

    def reserve(self, *args: Any, **kwargs: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    def release(self, *args: Any, **kwargs: Any) -> None:
        return None

    def active_pieces(self, sku: str, length_mm: int) -> int:
        return 0


async def test_unexpected_sqlite_error_rolls_back_claim(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """minor9: неожиданный сбой при claim не оставляет заказ и транзакцию."""
    mcp = _make_mcp(settings, conn, _success_handler([]))
    service = CartService(
        conn, catalog, mcp=mcp, reservations=_ExplodingReservations()
    )
    try:
        _add_deck(service)
        _confirm(conn)
        with pytest.raises(sqlite3.OperationalError):
            await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0
    assert conn.in_transaction is False


# --- раунд 2 ревью: B-1 гонка MS-синхронизации, N-2 гард режима ----------


class _BlockingMs:
    """МойСклад-заглушка: `create_customer_order` висит на событии.

    Даёт окно, пока фоновая синхронизация ждёт ответа МС, чтобы денежный
    путь успел перевести заказ в `paid` и записать `paid_rub`.
    """

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def create_customer_order(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.started.set()
        await self.release.wait()
        return {"id": "ms-1", "name": "DEMO-1"}


async def test_ms_sync_does_not_overwrite_paid_status(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """B-1: фоновая синхронизация МС не затирает статус `paid` и сумму.

    Пока `create_customer_order` ждёт ответа, клиент оплачивает заказ через
    `sync_payment`. Копия заказа внутри фоновой задачи устарела, но по
    завершении пишутся только ms-поля — статус и деньги остаются `paid`.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "create_payment":
            return _tool_ok(_payment_payload())
        return _tool_ok(_payment_payload(status="succeeded"))

    ms = _BlockingMs()
    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp, ms=ms)
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        await ms.started.wait()
        # Окно синхронизации: заказ оплачивается воркером/sync-путём.
        paid = await service.sync_payment(created.order_id)
        assert paid.status == "paid"
        ms.release.set()
        await service.flush_ms_sync()
    finally:
        await mcp.aclose()

    order = service._orders.get_order(created.order_id)  # noqa: SLF001
    assert order is not None
    assert order.status == "paid"
    assert order.paid_rub == pytest.approx(order.total_rub)
    assert order.remaining_rub == pytest.approx(0.0)
    assert order.ms_sync_status == "synced"
    notes = SqliteDialogStore(conn).drain_notifications(SESSION)
    assert len(notes) == 1
    assert "Оплата получена" in notes[0]


class _GatedGetPayment:
    """MCP-обёртка: `get_payment` висит на событии, остальное — делегирует."""

    def __init__(self, inner: Any, started: asyncio.Event, release: asyncio.Event) -> None:
        self._inner = inner
        self.started = started
        self.release = release

    async def get_payment(self, payment_id: str) -> Any:
        self.started.set()
        await self.release.wait()
        return await self._inner.get_payment(payment_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def test_ms_sync_during_payment_poll_keeps_synced(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """N1: пока `get_payment` ждёт ответа, фоновая MS-задача пишет ms-поля.

    Синхронизация МС успевает завершиться (`synced`/`ms-1`), затем
    `sync_payment` пишет денежный путь через `update_order`, который
    ms-колонок не трогает. Итог: статус/сумма корректны, ms-поля уцелели.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "create_payment":
            return _tool_ok(_payment_payload())
        return _tool_ok(_payment_payload(status="succeeded"))

    ms = _BlockingMs()
    started = asyncio.Event()
    release = asyncio.Event()
    inner = _make_mcp(settings, conn, handler)
    mcp = _GatedGetPayment(inner, started, release)
    service = CartService(conn, catalog, mcp=mcp, ms=ms)  # type: ignore[arg-type]
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(SESSION, client_confirmed=True)
        await ms.started.wait()
        sync_task = asyncio.create_task(service.sync_payment(created.order_id))
        await started.wait()
        # Фоновая MS-задача завершается ровно во время ожидания get_payment.
        ms.release.set()
        await service.flush_ms_sync()
        during = service._orders.get_order(created.order_id)  # noqa: SLF001
        assert during is not None
        assert during.ms_sync_status == "synced"
        assert during.ms_order_id == "ms-1"
        release.set()
        paid = await sync_task
    finally:
        await inner.aclose()

    assert paid.status == "paid"
    stored = service._orders.get_order(created.order_id)  # noqa: SLF001
    assert stored is not None
    assert stored.status == "paid"
    assert stored.paid_rub == pytest.approx(stored.total_rub)
    assert stored.ms_sync_status == "synced"
    assert stored.ms_order_id == "ms-1"


async def test_create_payment_link_blocks_mode_change_after_live_link(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """N-2: со живого `full`-ссылки нельзя создать `deposit`-ссылку.

    Гард тот же, что в `patch_cart`: иначе клиент оплатил бы старую ссылку
    с новой схемой. Дубля заказа и удвоения резерва быть не должно.
    """
    reservations = SqliteReservationAdapter(conn)
    mcp = _make_mcp(settings, conn, _success_handler([]))
    service = CartService(conn, catalog, mcp=mcp, reservations=reservations)
    try:
        _add_deck(service)
        _confirm(conn)
        first = await service.create_payment_link(SESSION, client_confirmed=True)
        assert first.confirmation_url is not None
        pieces_before = reservations.active_pieces("DECK-45-140", 4000)
        with pytest.raises(CartValidationError, match="Ссылка на оплату"):
            await service.create_payment_link(
                SESSION, client_confirmed=True, payment_mode="deposit"
            )
    finally:
        await mcp.aclose()

    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    assert reservations.active_pieces("DECK-45-140", 4000) == pieces_before


async def test_create_payment_link_blocks_mode_change_after_cart_patch(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """N2: гард сканирует ВСЕ заказы сессии, а не только latest_for_cart.

    Правка корзины (не меняющая итог) сдвигает `updated_at`, и заказ с
    живой `full`-ссылкой перестаёт быть «последним для этой версии». Раньше
    гард смотрел только `latest_for_cart` и пропускал создание `deposit`-
    ссылки. Теперь сканируется вся сессия: дубля заказа и резерва нет.
    """
    reservations = SqliteReservationAdapter(conn)
    mcp = _make_mcp(settings, conn, _success_handler([]))
    service = CartService(conn, catalog, mcp=mcp, reservations=reservations)
    try:
        _add_deck(service)
        _confirm(conn)
        first = await service.create_payment_link(SESSION, client_confirmed=True)
        assert first.confirmation_url is not None
        pieces_before = reservations.active_pieces("DECK-45-140", 4000)
        # Правка, не меняющая итог, но обновляющая версию корзины.
        service.patch_cart(SESSION, {"client_reason": "уточнение"})
        # Корзина изменилась — нужно свежее подтверждение клиента, чтобы
        # дойти до гарда режима (иначе сработает гард устаревшего согласия).
        _confirm(conn)
        with pytest.raises(CartValidationError, match="Ссылка на оплату"):
            await service.create_payment_link(
                SESSION, client_confirmed=True, payment_mode="deposit"
            )
    finally:
        await mcp.aclose()

    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
    assert reservations.active_pieces("DECK-45-140", 4000) == pieces_before


async def test_reused_link_reports_payable_deposit(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Переиспользованная ссылка тоже отдаёт payable/remaining, а не нули.

    `already_paid`/`reused`-ветки не вызывают create_payment, поэтому суммы
    нужно брать из заказа: иначе LLM назовёт клиенту 0 ₽.
    """
    seen: list[dict[str, Any]] = []
    mcp = _make_mcp(settings, conn, _success_handler(seen))
    service = CartService(conn, catalog, mcp=mcp, tenant_profile=_profile())
    try:
        _add_deck(service)
        _confirm(conn)
        first = await service.create_payment_link(
            SESSION, client_confirmed=True, payment_mode="deposit"
        )
        _confirm(conn)
        again = await service.create_payment_link(
            SESSION, client_confirmed=True, payment_mode="deposit"
        )
    finally:
        await mcp.aclose()

    assert again.reused is True
    assert again.payable_rub == pytest.approx(3000.0)
    assert again.deposit_rub == pytest.approx(3000.0)
    assert again.remaining_rub == pytest.approx(first.total_rub - 3000.0)


async def test_queued_link_reports_payable_deposit(
    conn: sqlite3.Connection,
    catalog: Catalog,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Очередь по недоступному MCP: сумма к оплате известна и не равна нулю."""
    from app import mcp_client as mcp_module

    monkeypatch.setattr(mcp_module, "DEDUP_LAG_SECONDS", 0)

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if _tool_name(request) == "get_payments":
            return _tool_ok({"items": []})
        return httpx.Response(500)

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp, tenant_profile=_profile())
    try:
        _add_deck(service)
        _confirm(conn)
        result = await service.create_payment_link(
            SESSION, client_confirmed=True, payment_mode="deposit"
        )
    finally:
        await mcp.aclose()

    assert result.queued is True
    assert result.deposit_rub == pytest.approx(3000.0)
    assert result.payable_rub == pytest.approx(3000.0)
    assert result.remaining_rub == pytest.approx(result.total_rub - 3000.0)


async def test_already_paid_deposit_reports_remaining(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Оплаченный депозит: remaining_rub берётся из заказа, а не обнуляется.

    Ветка `already_paid` не вызывает create_payment; если поля не заполнить,
    LLM скажет клиенту «осталось 0 ₽» вместо реального остатка к утру.
    """
    seen: list[dict[str, Any]] = []
    mcp = _make_mcp(settings, conn, _success_handler(seen))
    service = CartService(conn, catalog, mcp=mcp, tenant_profile=_profile())
    try:
        _add_deck(service)
        _confirm(conn)
        created = await service.create_payment_link(
            SESSION, client_confirmed=True, payment_mode="deposit"
        )
        conn.execute(
            "UPDATE orders SET status = 'paid', payment_status = 'succeeded' "
            "WHERE order_id = ?",
            (created.order_id,),
        )
        conn.commit()
        again = await service.create_payment_link(
            SESSION, client_confirmed=True, payment_mode="deposit"
        )
    finally:
        await mcp.aclose()

    assert again.already_paid is True
    assert again.deposit_rub == pytest.approx(3000.0)
    assert again.payable_rub == pytest.approx(0.0)
    assert again.remaining_rub == pytest.approx(created.total_rub - 3000.0)


async def test_queued_retry_reconciles_with_lag_before_create(
    conn: sqlite3.Connection, catalog: Catalog, settings: Settings
) -> None:
    """Повтор из очереди сверяется дважды: список отстаёт ~10 с.

    Первый листинг пуст (кэш), второй видит созданный ранее платёж — повтор
    не должен вызвать create_payment ещё раз (иначе второй pending-платёж).
    """
    state: dict[str, Any] = {"down": True, "creates": 0, "retry_lists": -1}
    existing: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        method = _method(request)
        if method == "initialize":
            return _rpc_ok({"protocolVersion": "2025-03-26"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        name = _tool_name(request)
        if name == "create_payment":
            state["creates"] += 1
            return httpx.Response(503)
        if name == "get_payments":
            if state["down"]:
                return _tool_ok({"items": []})
            state["retry_lists"] += 1
            if state["retry_lists"] == 0:
                return _tool_ok({"items": []})
            return _tool_ok({"items": [existing]})
        raise AssertionError(name)

    mcp = _make_mcp(settings, conn, handler)
    service = CartService(conn, catalog, mcp=mcp)
    try:
        _add_deck(service)
        _confirm(conn)
        queued = await service.create_payment_link(SESSION, client_confirmed=True)
        assert queued.queued is True
        row = conn.execute(
            "SELECT description_short FROM orders WHERE order_id = ?",
            (queued.order_id,),
        ).fetchone()
        assert row is not None
        existing.update(
            _payment_payload(payment_id="pay-lag", value="10800.00"),
            description=row["description_short"],
            confirmation_url="https://yoomoney.ru/checkout/pay-lag",
        )
        creates_while_down = state["creates"]
        state["down"] = False
        state["retry_lists"] = -1

        recovered = await service.create_payment_link(SESSION, client_confirmed=True)
    finally:
        await mcp.aclose()

    assert recovered.queued is False
    assert recovered.payment_id == "pay-lag"
    assert recovered.confirmation_url == "https://yoomoney.ru/checkout/pay-lag"
    assert state["creates"] == creates_while_down  # без нового create_payment
    assert state["retry_lists"] == 1  # ровно две сверки: пусто → найдено
    assert _queue_count(conn) == 0
    assert _order_count(conn) == 1
