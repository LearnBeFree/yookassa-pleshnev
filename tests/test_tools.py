"""Тесты ToolRouter: схемы, диспетчеризация и возврат ошибок как tool-result."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import httpx
import pytest

from app.cart_service import CartService
from app.catalog import Catalog
from app.config import Settings
from app.db import connect, init_schema, load_kb_articles, reset_and_seed, utc_now_iso
from app.hitl_service import HitlService
from app.llm_client import _mask_messages
from app.mcp_client import YooKassaMcpClient
from app.ports import (
    Message,
    Order,
    SqliteFtsKnowledgeAdapter,
    SqliteInventoryAdapter,
    SqliteOrderAdapter,
    SqliteReservationAdapter,
)
from app.receipt_mapper import ReceiptValidationError, normalize_phone
from app.tenants import TenantProfile, TenantRegistry
from app.tools import ToolRouter, _contact_is_valid, extract_contact

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
TENANTS_DIR = CONFIG_DIR / "tenants"
SESSION = "s-tools"


@pytest.fixture()
def conn(tmp_path: Path, catalog: Catalog) -> sqlite3.Connection:
    connection = connect(tmp_path / "data" / "app.db")
    init_schema(connection)
    reset_and_seed(connection, catalog, load_kb_articles(CONFIG_DIR / "kb.json"))
    yield connection
    connection.close()


@pytest.fixture()
def carts(conn: sqlite3.Connection, catalog: Catalog) -> CartService:
    return CartService(conn, catalog)


@pytest.fixture()
def hitl(conn: sqlite3.Connection, catalog: Catalog, carts: CartService) -> HitlService:
    return HitlService(conn, catalog, carts, None, None)


@pytest.fixture()
def router(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService, hitl: HitlService
) -> ToolRouter:
    return ToolRouter(
        carts,
        SqliteFtsKnowledgeAdapter(conn),
        SqliteInventoryAdapter(conn),
        catalog,
        hitl,
    )


def test_sixteen_schemas(router: ToolRouter) -> None:
    schemas = router.schemas()
    names = [schema["function"]["name"] for schema in schemas]
    assert names == [
        "list_catalog",
        "check_stock",
        "search_knowledge_base",
        "calculate_coverage",
        "calculate_by_quantity",
        "calculate_by_units",
        "update_cart",
        "get_cart",
        "create_payment_link",
        "set_delivery_and_payment_mode",
        "save_client_contact",
        "check_payment_status",
        "list_my_orders",
        "request_order_change",
        "request_order_cancel",
        "escalate_to_manager",
    ]
    for schema in schemas:
        assert schema["type"] == "function"
        assert schema["function"]["parameters"]["type"] == "object"
    update_cart = next(s for s in schemas if s["function"]["name"] == "update_cart")
    assert "parent_sku" in update_cart["function"]["parameters"]["properties"]
    by_units = next(s for s in schemas if s["function"]["name"] == "calculate_by_units")
    parameters = by_units["function"]["parameters"]
    assert parameters["required"] == ["sku", "value", "unit"]
    assert parameters["properties"]["unit"]["enum"] == ["pi", "sq", "cu"]
    assert "м²" in by_units["function"]["description"]


async def test_unknown_tool_returns_error(router: ToolRouter) -> None:
    result = await router.dispatch("nope", {}, SESSION)
    assert "error" in result
    assert "неизвестный" in result["error"]


async def test_missing_arguments_returns_error(router: ToolRouter) -> None:
    result = await router.dispatch("calculate_coverage", {"sku": "DECK-45-140"}, SESSION)
    assert "error" in result


async def test_calculate_coverage_reference(router: ToolRouter) -> None:
    result = await router.dispatch(
        "calculate_coverage",
        {"sku": "DECK-45-140", "length_m": 4.0, "width_m": 3.0, "lengths_mm": [4000]},
        SESSION,
    )
    assert result["total_pieces"] == 24
    assert result["total_rub"] == pytest.approx(10800.0)


async def test_update_then_get_cart(router: ToolRouter) -> None:
    updated = await router.dispatch(
        "update_cart",
        {"sku": "DECK-45-140", "length_m": 4.0, "width_m": 3.0, "lengths_mm": [4000]},
        SESSION,
    )
    assert updated["total_rub"] == pytest.approx(10800.0)
    snapshot = await router.dispatch("get_cart", {}, SESSION)
    assert snapshot["items"][0]["pieces"] == 24


async def test_create_payment_link_without_confirmation(router: ToolRouter) -> None:
    await router.dispatch(
        "update_cart",
        {"sku": "DECK-45-140", "pieces": 5, "length_mm": 4000},
        SESSION,
    )
    result = await router.dispatch(
        "create_payment_link", {"client_confirmed": False}, SESSION
    )
    assert "error" in result
    assert "подтверждение" in result["error"]


@pytest.mark.parametrize("confirmed", ["false", "0", 1, "true", None])
async def test_create_payment_link_strict_confirmation(
    router: ToolRouter, confirmed: object
) -> None:
    """Регрессия H2: только литерал True открывает платёж; заказ не создаётся."""
    await router.dispatch(
        "update_cart",
        {"sku": "DECK-45-140", "pieces": 5, "length_mm": 4000},
        SESSION,
    )
    arguments: dict[str, object] = {}
    if confirmed is not None:
        arguments["client_confirmed"] = confirmed
    result = await router.dispatch("create_payment_link", arguments, SESSION)
    assert "error" in result
    assert "подтверждение" in result["error"]
    conn: sqlite3.Connection = router._cart._conn  # noqa: SLF001 — проверка БД
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


async def test_update_cart_coerces_numeric_strings(router: ToolRouter) -> None:
    """Регрессия L5: числовые строки приводятся, а не падают голым TypeError."""
    result = await router.dispatch(
        "update_cart",
        {"sku": "DECK-45-140", "pieces": "5", "length_mm": "4000"},
        SESSION,
    )
    assert result["items"][0]["pieces"] == 5
    assert result["total_rub"] == pytest.approx(2250.0)


@pytest.mark.parametrize(
    "arguments",
    [
        {"sku": "DECK-45-140", "pieces": "abc"},
        {"sku": "DECK-45-140", "length_m": "abc", "width_m": 3.0},
        {"sku": "DECK-45-140", "pieces": 5, "gap_mm": "abc"},
        {"sku": "DECK-45-140", "pieces": 5, "lengths_mm": "4000"},
    ],
)
async def test_update_cart_bad_numbers_return_error(
    router: ToolRouter, arguments: dict[str, object]
) -> None:
    """Регрессия L5: нечисловые аргументы — понятная ошибка, не исключение."""
    result = await router.dispatch("update_cart", arguments, SESSION)
    assert "error" in result
    assert "должно быть" in result["error"]


async def test_check_stock(router: ToolRouter) -> None:
    by_length = await router.dispatch("check_stock", {"sku": "DECK-45-140"}, SESSION)
    assert by_length["available_by_length"][6000] == 2
    assert by_length["note"] == "доступно с учётом резервов"
    single = await router.dispatch(
        "check_stock", {"sku": "DECK-45-140", "length_mm": 6000}, SESSION
    )
    assert single["available_qty"] == 2
    assert single["note"] == "доступно с учётом резервов"


async def test_search_knowledge_base(router: ToolRouter) -> None:
    result = await router.dispatch(
        "search_knowledge_base", {"query": "палубная доска"}, SESSION
    )
    assert result["articles"]
    assert {"doc_id", "title", "body", "score"} <= set(result["articles"][0])


async def test_list_catalog(router: ToolRouter) -> None:
    result = await router.dispatch("list_catalog", {}, SESSION)
    assert result["lumber"]
    assert result["services"]
    assert result["piece_goods"]


# --- L10: calculate_by_units ----------------------------------------------


async def test_calculate_by_units_sq(router: ToolRouter) -> None:
    """12 м² палубной доски 4 м → 22 шт (ceil), корзина не меняется."""
    result = await router.dispatch(
        "calculate_by_units",
        {"sku": "DECK-45-140", "value": 12, "unit": "sq", "length_mm": 4000},
        SESSION,
    )
    assert result["pieces"] == 22
    assert result["input_value"] == 12
    assert result["input_unit"] == "sq"
    assert result["length_mm"] == 4000
    assert result["actual_sq"] == pytest.approx(12.32)
    assert result["total_rub"] == pytest.approx(9900.0)
    assert result["stock_qty"] == 100  # сид: DECK 4м = 100 шт
    snapshot = await router.dispatch("get_cart", {}, SESSION)
    assert snapshot["items"] == []


async def test_calculate_by_units_pieces_with_services(router: ToolRouter) -> None:
    """Штуки + услуга: строки как у calculate_by_quantity."""
    result = await router.dispatch(
        "calculate_by_units",
        {"sku": "DECK-45-140", "value": 10, "unit": "pi", "services": ["PAINT"]},
        SESSION,
    )
    assert result["pieces"] == 10
    assert result["length_mm"] == 3000
    assert result["total_rub"] == pytest.approx(4500.0 + 420.0)


async def test_calculate_by_units_piece_good(router: ToolRouter) -> None:
    result = await router.dispatch(
        "calculate_by_units", {"sku": "SCREW-5-50-100", "value": 2, "unit": "pi"}, SESSION
    )
    assert result["pieces"] == 2
    assert result["total_rub"] == pytest.approx(700.0)


@pytest.mark.parametrize(
    "arguments",
    [
        {"sku": "DECK-45-140", "value": 0, "unit": "sq"},
        {"sku": "DECK-45-140", "value": -1, "unit": "pi"},
        {"sku": "DECK-45-140", "value": 12, "unit": "kg"},
        {"sku": "DECK-45-140", "value": 12, "unit": "sq", "length_mm": 1234},
        {"sku": "SCREW-5-50-100", "value": 2, "unit": "sq"},
        {"sku": "NOPE", "value": 2, "unit": "pi"},
        {"sku": "DECK-45-140", "value": "abc", "unit": "sq"},
    ],
)
async def test_calculate_by_units_rejects_bad_arguments(
    router: ToolRouter, arguments: dict[str, object]
) -> None:
    result = await router.dispatch("calculate_by_units", arguments, SESSION)
    assert "error" in result

# --- HITL: заказы клиента и заявки на изменение ---------------------------

HITL_ORDER = "order-tools-hitl"


def _seed_paid_order(conn: sqlite3.Connection, carts: CartService) -> None:
    """Оплаченный заказ сессии SESSION: доска 4×3 м + покраска."""
    carts.update_cart(
        SESSION,
        sku="DECK-45-140",
        length_m=4.0,
        width_m=3.0,
        lengths_mm=[4000],
        services=["PAINT"],
    )
    state = carts._orders.get_cart(SESSION)  # noqa: SLF001 — снимок корзины
    assert state is not None
    now = utc_now_iso()
    SqliteOrderAdapter(conn).create_order(
        Order(
            order_id=HITL_ORDER,
            session_id=SESSION,
            status="paid",
            total_rub=12144.0,
            yookassa_payment_id="pay-tools-1",
            payment_status="succeeded",
            items=[item.model_copy(deep=True) for item in state.items],
            created_at=now,
            updated_at=now,
        )
    )


async def test_list_my_orders(
    conn: sqlite3.Connection, carts: CartService, router: ToolRouter
) -> None:
    _seed_paid_order(conn, carts)
    result = await router.dispatch("list_my_orders", {}, SESSION)
    assert len(result["orders"]) == 1
    order = result["orders"][0]
    assert order["order_id"] == HITL_ORDER
    assert order["status"] == "paid"
    assert order["total_rub"] == pytest.approx(12144.0)
    assert order["payment_status"] == "succeeded"
    assert order["open_request_id"] is None
    skus = {item["sku"] for item in order["items"]}
    assert skus == {"DECK-45-140", "PAINT"}
    assert {"sku", "pieces", "description", "amount"} <= set(order["items"][0])


async def test_request_order_change_tool(
    conn: sqlite3.Connection, carts: CartService, router: ToolRouter
) -> None:
    _seed_paid_order(conn, carts)
    result = await router.dispatch(
        "request_order_change",
        {
            "order_id": HITL_ORDER,
            "changes": [{"sku": "DECK-45-140", "pieces": 10}],
            "reason": "меньше досок",
        },
        SESSION,
    )
    assert result["status"] == "pending_approval"
    assert result["resolution_type"] == "refund"
    assert result["delta_rub"] == pytest.approx(-7084.0)
    assert "менеджер" in result["message"]
    listing = await router.dispatch("list_my_orders", {}, SESSION)
    assert listing["orders"][0]["open_request_id"] == result["request_id"]


async def test_request_order_cancel_tool(
    conn: sqlite3.Connection, carts: CartService, router: ToolRouter
) -> None:
    _seed_paid_order(conn, carts)
    result = await router.dispatch(
        "request_order_cancel",
        {"order_id": HITL_ORDER, "reason": "не нужен"},
        SESSION,
    )
    assert result["status"] == "pending_approval"
    assert result["resolution_type"] == "refund"
    assert result["delta_rub"] == pytest.approx(-12144.0)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        (
            "request_order_change",
            {
                "order_id": "missing",
                "changes": [{"sku": "DECK-45-140", "pieces": 1}],
                "reason": "x",
            },
        ),
        (
            "request_order_change",
            {"order_id": HITL_ORDER, "changes": "nope", "reason": "x"},
        ),
        ("request_order_cancel", {"order_id": HITL_ORDER, "reason": "  "}),
    ],
)
async def test_hitl_tools_return_errors(
    conn: sqlite3.Connection,
    carts: CartService,
    router: ToolRouter,
    name: str,
    arguments: dict[str, object],
) -> None:
    _seed_paid_order(conn, carts)
    result = await router.dispatch(name, arguments, SESSION)
    assert "error" in result


# --- режим оплаты, доставка и контакт -------------------------------------


@pytest.fixture()
def lumber_profile() -> TenantProfile:
    return TenantRegistry.load(TENANTS_DIR).get("lumber")


@pytest.fixture()
def tenant_carts(
    conn: sqlite3.Connection, catalog: Catalog, lumber_profile: TenantProfile
) -> CartService:
    return CartService(conn, catalog, tenant_profile=lumber_profile)


@pytest.fixture()
def tenant_router(
    conn: sqlite3.Connection,
    catalog: Catalog,
    tenant_carts: CartService,
    lumber_profile: TenantProfile,
) -> ToolRouter:
    return ToolRouter(
        tenant_carts,
        SqliteFtsKnowledgeAdapter(conn),
        SqliteInventoryAdapter(conn),
        catalog,
        HitlService(conn, catalog, tenant_carts, None, None),
        tenant_profile=lumber_profile,
    )


async def test_set_delivery_and_payment_mode_updates_cart(
    tenant_router: ToolRouter,
) -> None:
    await tenant_router.dispatch(
        "update_cart", {"sku": "DECK-45-140", "pieces": 5, "length_mm": 4000}, SESSION
    )

    result = await tenant_router.dispatch(
        "set_delivery_and_payment_mode",
        {"payment_mode": "deposit", "delivery_mode": "delivery", "delivery_zone": "spb"},
        SESSION,
    )

    assert result["payment_mode"] == "deposit"
    assert result["delivery_mode"] == "delivery"
    assert result["delivery_zone"] == "spb"
    assert result["delivery_estimate_rub"] == pytest.approx(3500.0)


async def test_set_delivery_without_zone_is_pickup_estimate(
    tenant_router: ToolRouter,
) -> None:
    await tenant_router.dispatch(
        "update_cart", {"sku": "DECK-45-140", "pieces": 5, "length_mm": 4000}, SESSION
    )

    result = await tenant_router.dispatch(
        "set_delivery_and_payment_mode",
        {"payment_mode": "full", "delivery_mode": "pickup"},
        SESSION,
    )

    assert result["delivery_mode"] == "pickup"
    assert result["delivery_estimate_rub"] == 0.0


async def test_set_delivery_unknown_zone_is_error(tenant_router: ToolRouter) -> None:
    await tenant_router.dispatch(
        "update_cart", {"sku": "DECK-45-140", "pieces": 5, "length_mm": 4000}, SESSION
    )

    result = await tenant_router.dispatch(
        "set_delivery_and_payment_mode",
        {"payment_mode": "full", "delivery_mode": "delivery", "delivery_zone": "mars"},
        SESSION,
    )

    assert "error" in result
    assert "зона" in result["error"]


@pytest.mark.parametrize(
    "contact",
    ["+7 900 123-45-67", "8 (900) 123-45-67", "client@example.com"],
)
async def test_save_client_contact_accepts_valid(
    conn: sqlite3.Connection, router: ToolRouter, contact: str
) -> None:
    result = await router.dispatch(
        "save_client_contact", {"name": "Иван", "contact": contact}, "s-contact-ok"
    )

    assert result["client_name"] == "Иван"
    assert contact not in result["client_contact"]
    assert "REDACTED" in result["client_contact"]
    row = conn.execute(
        "SELECT client_name, client_contact FROM sessions WHERE session_id = ?",
        ("s-contact-ok",),
    ).fetchone()
    assert row is not None
    assert row["client_name"] == "Иван"


@pytest.mark.parametrize(
    "raw",
    [
        "Иван, телефон +7 916 555-12-34",
        "тел.: 8 (916) 555-12-34",
        "+79165551234 доб. 5",
    ],
)
async def test_save_client_contact_extracts_phone_from_sentence(
    conn: sqlite3.Connection, router: ToolRouter, raw: str
) -> None:
    """Телефон вытаскивается из реплики с пояснением, а не отклоняется.

    Живой прогон: модель передала «Иван, телефон +7 …» целиком, и строгая
    проверка «вся строка — телефон» роняла сохранение контакта, блокируя
    оформление заказа и оплату.
    """
    result = await router.dispatch(
        "save_client_contact", {"name": "Иван", "contact": raw}, "s-contact-sentence"
    )

    assert "error" not in result
    row = conn.execute(
        "SELECT client_contact FROM sessions WHERE session_id = ?",
        ("s-contact-sentence",),
    ).fetchone()
    assert row is not None
    assert re.sub(r"\D", "", row["client_contact"]) == "79165551234"


async def test_save_client_contact_updates_name_with_saved_contact(
    conn: sqlite3.Connection, router: ToolRouter
) -> None:
    """Повторный вызов без контакта обновляет имя, если контакт уже сохранён.

    В модель телефон приходит маскированным: если контакт сохранён
    автоперехватом из чата, тул не должен требовать его заново.
    """
    first = await router.dispatch(
        "save_client_contact",
        {"name": "Клиент", "contact": "+7 916 555-12-34"},
        "s-contact-name",
    )
    assert "error" not in first

    second = await router.dispatch(
        "save_client_contact",
        {"name": "Иван", "contact": "[PHONE_REDACTED]"},
        "s-contact-name",
    )

    assert "error" not in second
    row = conn.execute(
        "SELECT client_name, client_contact FROM sessions WHERE session_id = ?",
        ("s-contact-name",),
    ).fetchone()
    assert row["client_name"] == "Иван"
    assert re.sub(r"\D", "", row["client_contact"]) == "79165551234"


async def test_save_client_contact_result_is_masked(
    router: ToolRouter,
) -> None:
    """R3: tool-result контакта не эхоит сырой номер в payload LLM.

    Результат тула уходит в role='tool' и дальше в Polza; контакт должен
    быть замаскирован уже в ответе тула, а сообщение роли `tool` — тоже
    безопасно пройти через `_mask_messages`.
    """
    result = await router.dispatch(
        "save_client_contact",
        {"name": "Иван", "contact": "79001234567"},
        "s-contact-mask",
    )

    assert result["client_contact"] == "[PHONE_REDACTED]"
    messages = [
        {"role": "tool", "content": json.dumps(result, ensure_ascii=False)}
    ]
    masked, _ = _mask_messages(messages)
    payload = json.dumps(masked, ensure_ascii=False)
    assert "79001234567" not in payload


@pytest.mark.parametrize(
    "text",
    [
        "нужно 7 досок, длина 6000, ширина 150, цена 450 руб",
        "8 досок по 2500 итого 20000 плюс 7 крепежей",
        "7 шт артикул 1234567890",
        "7 6000 150 450",
        "артикул 8 123 456 78 90",
        "12 м², 8 600 150 45 67",
    ],
)
def test_extract_contact_ignores_plain_numbers(text: str) -> None:
    """Набор чисел из реплики — не телефон: контакт не подменяется молча."""
    assert extract_contact(text) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Иван, телефон +7 916 555-12-34", "+79165551234"),
        ("тел.: 8 (916) 555-12-34", "+79165551234"),
        ("+79165551234 доб. 5", "+79165551234"),
        ("8 916 555 12 34 (ватсап)", "+79165551234"),
        ("8 916 555-12-34 или 8 916 555-12-35", "+79165551234"),
        ("+7 (812) 555-12-34", "+78125551234"),
        ("почта ivan@mail.ru,", "ivan@mail.ru"),
        ("почта (ivan@mail.ru)", "ivan@mail.ru"),
    ],
)
def test_extract_contact_finds_contact_in_sentence(text: str, expected: str) -> None:
    assert extract_contact(text) == expected


@pytest.mark.parametrize(
    "contact", ["абракадабра", "", "123", "почта@без-точки", "[PHONE_REDACTED]"]
)
async def test_save_client_contact_rejects_garbage(
    router: ToolRouter, contact: str
) -> None:
    result = await router.dispatch(
        "save_client_contact", {"name": "Иван", "contact": contact}, "s-contact-bad"
    )

    assert "error" in result
    assert "контакт" in result["error"]


def _mcp_settings(tmp_path: Path) -> Settings:
    return Settings(
        polza_api_key="test-polza-key",
        yookassa_mcp_token="test-mcp-token",
        yookassa_mcp_url="https://mcp.test",
        autonomy_enabled=False,
        db_path=tmp_path / "data" / "app.db",
        catalog_path=CONFIG_DIR / "catalog.json",
        kb_path=CONFIG_DIR / "kb.json",
    )


def _payment_handler(request: httpx.Request) -> httpx.Response:
    payload = json.loads(request.content)
    method = payload.get("method", "")
    if method == "initialize":
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "x"}}
        )
    if method == "notifications/initialized":
        return httpx.Response(202)
    structured = {
        "id": "pay-dep-1",
        "status": "pending",
        "amount": {"value": "3000.00", "currency": "RUB"},
        "confirmation_url": "https://pay.test/dep",
        "description": "Депозит",
        "created_at": "2026-01-15T10:00:00Z",
    }
    return httpx.Response(
        200,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": json.dumps(structured)}],
                "isError": False,
                "structuredContent": structured,
            },
        },
    )


async def test_create_payment_link_with_deposit_mode(
    tmp_path: Path, conn: sqlite3.Connection, catalog: Catalog
) -> None:
    profile = TenantRegistry.load(TENANTS_DIR).get("lumber")
    mcp = YooKassaMcpClient(
        _mcp_settings(tmp_path), conn, transport=httpx.MockTransport(_payment_handler)
    )
    carts = CartService(conn, catalog, mcp=mcp, tenant_profile=profile)
    hitl = HitlService(conn, catalog, carts, mcp, None)
    router = ToolRouter(
        carts,
        SqliteFtsKnowledgeAdapter(conn),
        SqliteInventoryAdapter(conn),
        catalog,
        hitl,
        tenant_profile=profile,
    )
    carts.update_cart(SESSION, sku="DECK-45-140", pieces=30, length_mm=4000)
    carts.append_message(SESSION, Message(role="user", content="Оформляю на депозит"))
    try:
        result = await router.dispatch(
            "create_payment_link",
            {"client_confirmed": True, "payment_mode": "deposit"},
            SESSION,
        )
    finally:
        await mcp.aclose()

    assert "error" not in result
    assert result["payment_id"] == "pay-dep-1"
    order = SqliteOrderAdapter(conn).get_order(result["order_id"])
    assert order is not None
    assert order.payment_mode == "deposit"
    assert order.deposit_rub == pytest.approx(3000.0)
    assert order.remaining_rub == pytest.approx(order.total_rub - 3000.0)


# --- ночное ревью: M11b доступный остаток и M8 дефолт тенанта ---------------


async def test_check_stock_excludes_active_reservations(
    conn: sqlite3.Connection, catalog: Catalog, lumber_profile: TenantProfile
) -> None:
    """M11b: check_stock отдаёт available = склад − активные резервы."""
    reservations = SqliteReservationAdapter(conn)
    inventory = SqliteInventoryAdapter(conn)
    reservations.reserve(
        "order-other",
        "s-other",
        [("DECK-45-140", 4000, 24)],
        "2099-01-01T00:00:00+00:00",
        inventory,
    )
    carts = CartService(
        conn, catalog, reservations=reservations, tenant_profile=lumber_profile
    )
    router = ToolRouter(
        carts,
        SqliteFtsKnowledgeAdapter(conn),
        inventory,
        catalog,
        HitlService(conn, catalog, carts, None, None),
        tenant_profile=lumber_profile,
    )

    single = await router.dispatch(
        "check_stock", {"sku": "DECK-45-140", "length_mm": 4000}, SESSION
    )
    # Сид 4 м = 100 шт, зарезервировано 24 → доступно 76.
    assert single["available_qty"] == 76
    assert single["note"] == "доступно с учётом резервов"
    by_length = await router.dispatch("check_stock", {"sku": "DECK-45-140"}, SESSION)
    assert by_length["available_by_length"][4000] == 76


async def test_calculate_coverage_uses_tenant_gap_default(tmp_path: Path) -> None:
    """M8: без gap_mm тул берёт дефолт профиля (2 мм у керамогранита)."""
    tiles_dir = TENANTS_DIR / "tiles"
    tiles_catalog = Catalog.load(tiles_dir / "catalog.json")
    connection = connect(tmp_path / "tiles.db")
    init_schema(connection)
    reset_and_seed(
        connection, tiles_catalog, load_kb_articles(tiles_dir / "kb.json")
    )
    profile = TenantRegistry.load(TENANTS_DIR).get("tiles")
    carts = CartService(connection, tiles_catalog, tenant_profile=profile)
    router = ToolRouter(
        carts,
        SqliteFtsKnowledgeAdapter(connection),
        SqliteInventoryAdapter(connection),
        tiles_catalog,
        HitlService(connection, tiles_catalog, carts, None, None),
        tenant_profile=profile,
    )
    try:
        ok = await router.dispatch(
            "calculate_coverage",
            {"sku": "TILE-600-600", "length_m": 3.0, "width_m": 3.0},
            "s-tiles",
        )
        assert "error" not in ok
        # 5 мм — не дефолт домена (2 мм), значит нужна причина клиента.
        bad = await router.dispatch(
            "calculate_coverage",
            {"sku": "TILE-600-600", "length_m": 3.0, "width_m": 3.0, "gap_mm": 5.0},
            "s-tiles",
        )
        assert "error" in bad
        assert "причины клиента" in bad["error"]
        schema = next(
            item for item in router.schemas()
            if item["function"]["name"] == "calculate_coverage"
        )
        assert "2 мм" in schema["function"]["description"]
    finally:
        connection.close()


# --- раунд 2 ревью: N-3 источник остатка, C-7 контакт = маппер чека -------


class _MsCacheInventory:
    """Инвентарь-заглушка «MS-кэш»: остаток отличается от локального склада."""

    def __init__(self, stock: dict[tuple[str, int], int]) -> None:
        self._stock = stock

    def stock(self, sku: str, length_mm: int) -> int:
        return self._stock.get((sku, length_mm), 0)

    def stock_by_sku(self, sku: str) -> dict[int, int]:
        return {
            length: qty
            for (item_sku, length), qty in self._stock.items()
            if item_sku == sku
        }


async def test_check_stock_uses_router_inventory(
    conn: sqlite3.Connection, catalog: Catalog
) -> None:
    """N-3: check_stock считает по инвентарю роутера (MS-кэш), не по локальному.

    Локальный склад сида: 4000→100, 6000→2. MS-кэш: 4000→7, 6000→0. Ответ
    должен строиться из MS-кэша (минус резервы), а ключи «по длинам» — из
    того же источника.
    """
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        "order-ms",
        "s-ms",
        [("DECK-45-140", 4000, 3)],
        "2099-01-01T00:00:00+00:00",
        SqliteInventoryAdapter(conn),
    )
    carts = CartService(conn, catalog, reservations=reservations)
    ms_inventory = _MsCacheInventory(
        {("DECK-45-140", 4000): 7, ("DECK-45-140", 6000): 0}
    )
    router = ToolRouter(
        carts,
        SqliteFtsKnowledgeAdapter(conn),
        ms_inventory,
        catalog,
        HitlService(conn, catalog, carts, None, None),
    )

    single = await router.dispatch(
        "check_stock", {"sku": "DECK-45-140", "length_mm": 4000}, SESSION
    )
    assert single["available_qty"] == 4  # 7 − 3, не 100 − 3

    by_length = await router.dispatch(
        "check_stock", {"sku": "DECK-45-140"}, SESSION
    )
    assert by_length["available_by_length"] == {4000: 4, 6000: 0}


@pytest.mark.parametrize(
    "phone", ["+7 900 123-45-67", "8 (900) 123-45-67", "79001234567"]
)
def test_contact_phone_valid_matches_receipt_normalizer(phone: str) -> None:
    """C-7: принятый телефон приводится маппером чека к E.164 (11 цифр)."""
    assert _contact_is_valid(phone)
    normalized = normalize_phone(phone)
    assert len(normalized) == 11
    assert normalized.startswith("7")


@pytest.mark.parametrize(
    "phone",
    ["+799912345", "9001234567", "+1 202 555 0143", "8900123456", "+7 900 123-456"],
)
def test_contact_phone_rejected_matches_receipt_normalizer(phone: str) -> None:
    """C-7: телефон, который маппер чека отклоняет, отклоняется и гардом."""
    assert not _contact_is_valid(phone)
    with pytest.raises(ReceiptValidationError):
        normalize_phone(phone)
