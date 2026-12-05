"""Тесты портов и SQLite-адаптеров: остатки, корзина, заказы, диалог, FTS."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.calculator import InvoiceLine, price_line
from app.cart_service import CartService
from app.catalog import Catalog
from app.db import (
    connect,
    init_schema,
    load_kb_articles,
    reset_and_seed,
    reset_and_seed_all,
    utc_now_iso,
)
from app.ports import (
    CartItem,
    CartState,
    Message,
    MoySkladInventoryAdapter,
    Order,
    ReservationError,
    SqliteDialogStore,
    SqliteFtsKnowledgeAdapter,
    SqliteInventoryAdapter,
    SqliteOrderAdapter,
    SqliteReservationAdapter,
)
from app.units import Unit

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


@pytest.fixture()
def conn(tmp_path: Path, catalog: Catalog) -> sqlite3.Connection:
    connection = connect(tmp_path / "app.db")
    init_schema(connection)
    reset_and_seed(
        connection,
        catalog,
        load_kb_articles(CONFIG_DIR / "tenants" / "lumber" / "kb.json"),
    )
    # Корзины и заказы ссылаются на сессию — создаём её для тестов.
    connection.execute(
        "INSERT INTO sessions (session_id, created_at) VALUES ('s1', '2026-12-05T09:00:00+00:00')"
    )
    connection.commit()
    yield connection
    connection.close()


def _line(quantity: float = 24.0, amount: float = 10800.0) -> InvoiceLine:
    return InvoiceLine(
        quantity=quantity,
        unit=Unit.PI,
        unit_price=450.0,
        amount=amount,
        canonical_amount=amount,
        description="Доска палубная 45*140*4000мм, сорт АБ, сух",
    )


def _order(order_id: str = "ord-1", created_at: str = "2026-12-05T10:00:00+00:00") -> Order:
    return Order(
        order_id=order_id,
        session_id="s1",
        status="created",
        total_rub=10800.0,
        full_comment="Полный комментарий",
        description_short="Терраса 4×3",
        created_at=created_at,
        updated_at=created_at,
    )


# --- Inventory -------------------------------------------------------------


def test_inventory_stock(conn: sqlite3.Connection) -> None:
    inventory = SqliteInventoryAdapter(conn)
    assert inventory.stock("DECK-45-140", 4000) == 100
    assert inventory.stock("DECK-45-140", 6000) == 2
    assert inventory.stock("PLANED-20-90", 3000) == 0
    assert inventory.stock("UNKNOWN", 1000) == 0


def test_inventory_stock_by_sku(conn: sqlite3.Connection) -> None:
    inventory = SqliteInventoryAdapter(conn)
    assert inventory.stock_by_sku("DECK-45-140") == {3000: 80, 4000: 100, 6000: 2}
    assert inventory.stock_by_sku("UNKNOWN") == {}


# --- Cart ------------------------------------------------------------------


def test_cart_round_trip(conn: sqlite3.Connection) -> None:
    orders = SqliteOrderAdapter(conn)
    assert orders.get_cart("s1") is None

    state = CartState(
        session_id="s1",
        gap_mm=6.0,
        waste=0.15,
        orientation="along_length",
        lengths_mm=[4000],
        client_reason="хочу шире зазор",
        invoice_unit=Unit.SQ,
        items=[
            CartItem(kind="lumber", sku="DECK-45-140", length_mm=4000, pieces=24, line=_line()),
            CartItem(
                kind="service",
                sku="PAINT",
                line=InvoiceLine(
                    quantity=13.44,
                    unit=Unit.SQ,
                    unit_price=100.0,
                    amount=1344.0,
                    canonical_amount=1344.0,
                    description="Покраска",
                ),
            ),
        ],
    )
    orders.save_cart(state)
    loaded = orders.get_cart("s1")
    assert loaded is not None
    assert loaded.gap_mm == 6.0
    assert loaded.waste == 0.15
    assert loaded.orientation == "along_length"
    assert loaded.lengths_mm == [4000]
    assert loaded.client_reason == "хочу шире зазор"
    assert loaded.invoice_unit is Unit.SQ
    assert len(loaded.items) == 2
    assert loaded.items[0].kind == "lumber"
    assert loaded.items[0].length_mm == 4000
    assert loaded.items[0].pieces == 24
    assert loaded.items[0].line == _line()
    assert loaded.items[1].kind == "service"
    assert loaded.items[1].line.unit is Unit.SQ


def test_cart_save_replaces_items(conn: sqlite3.Connection) -> None:
    orders = SqliteOrderAdapter(conn)
    orders.save_cart(
        CartState(
            session_id="s1",
            items=[
                CartItem(kind="lumber", sku="DECK-45-140", length_mm=4000, pieces=24, line=_line()),
                CartItem(kind="lumber", sku="DECK-45-140", length_mm=3000, pieces=5, line=_line()),
            ],
        )
    )
    orders.save_cart(
        CartState(
            session_id="s1",
            items=[
                CartItem(kind="lumber", sku="DECK-45-140", length_mm=6000, pieces=3, line=_line()),
            ],
        )
    )
    loaded = orders.get_cart("s1")
    assert loaded is not None
    assert len(loaded.items) == 1
    assert loaded.items[0].length_mm == 6000
    assert conn.execute("SELECT COUNT(*) FROM cart_items").fetchone()[0] == 1


def test_cart_delete(conn: sqlite3.Connection) -> None:
    orders = SqliteOrderAdapter(conn)
    orders.save_cart(
        CartState(
            session_id="s1",
            items=[
                CartItem(kind="lumber", sku="DECK-45-140", length_mm=4000, pieces=24, line=_line())
            ],
        )
    )
    orders.delete_cart("s1")
    assert orders.get_cart("s1") is None
    assert conn.execute("SELECT COUNT(*) FROM cart_items").fetchone()[0] == 0
    # Повторное удаление не падает.
    orders.delete_cart("s1")


def test_cart_with_catalog_line(conn: sqlite3.Connection, catalog: Catalog) -> None:
    orders = SqliteOrderAdapter(conn)
    line = price_line(catalog.lumber_by_sku("DECK-45-140"), 24, Unit.PI, 4000)
    orders.save_cart(
        CartState(
            session_id="s1",
            items=[
                CartItem(kind="lumber", sku="DECK-45-140", length_mm=4000, pieces=24, line=line)
            ],
        )
    )
    loaded = orders.get_cart("s1")
    assert loaded is not None
    assert loaded.items[0].line == line


# --- Orders ----------------------------------------------------------------


def test_order_create_get_update(conn: sqlite3.Connection) -> None:
    orders = SqliteOrderAdapter(conn)
    assert orders.get_order("ord-1") is None

    orders.create_order(_order())
    loaded = orders.get_order("ord-1")
    assert loaded == _order()

    updated = _order().model_copy(
        update={
            "status": "pending_payment",
            "yookassa_payment_id": "pay-1",
            "confirmation_url": "https://example.test/pay",
            "payment_status": "pending",
            "updated_at": "2026-12-05T11:00:00+00:00",
        }
    )
    orders.update_order(updated)
    assert orders.get_order("ord-1") == updated


def test_update_ms_fields_touches_only_sync_columns(
    conn: sqlite3.Connection,
) -> None:
    """B-1/B-2: апдейт МС пишет только ms-поля, не затирая деньги/статус.

    Устаревшая копия заказа после await не должна откатывать `paid_rub` и
    статус, которые выставил воркер за это время.
    """
    orders = SqliteOrderAdapter(conn)
    orders.create_order(_order())
    # Денежный путь успел обновить заказ, пока шла синхронизация МС.
    paid = _order().model_copy(
        update={
            "status": "paid",
            "paid_rub": 12144.0,
            "remaining_rub": 0.0,
            "updated_at": "2026-12-05T11:00:00+00:00",
        }
    )
    orders.update_order(paid)

    orders.update_ms_fields(
        "ord-1",
        ms_order_id="ms-1",
        ms_order_name="DEMO-1",
        ms_sync_status="synced",
        updated_at="2026-12-05T12:00:00+00:00",
    )

    loaded = orders.get_order("ord-1")
    assert loaded is not None
    assert loaded.status == "paid"
    assert loaded.paid_rub == pytest.approx(12144.0)
    assert loaded.remaining_rub == pytest.approx(0.0)
    assert loaded.ms_order_id == "ms-1"
    assert loaded.ms_order_name == "DEMO-1"
    assert loaded.ms_sync_status == "synced"
    assert loaded.updated_at == "2026-12-05T12:00:00+00:00"


def test_update_order_does_not_touch_ms_fields(conn: sqlite3.Connection) -> None:
    """N1: денежный путь (`update_order`) не меняет ms-колонки.

    `reservation_expires_at` — часть денежного/складского среза и обновляется,
    а `ms_order_id`/`ms_order_name`/`ms_sync_status` пишет только
    `update_ms_fields`.
    """
    orders = SqliteOrderAdapter(conn)
    base = _order().model_copy(
        update={
            "ms_order_id": "ms-1",
            "ms_order_name": "DEMO-1",
            "ms_sync_status": "synced",
            "reservation_expires_at": "2099-01-01T00:00:00+00:00",
        }
    )
    orders.create_order(base)
    updated = base.model_copy(
        update={
            "status": "paid",
            "paid_rub": 12144.0,
            "remaining_rub": 0.0,
            "ms_order_id": "wrong",
            "ms_order_name": "WRONG",
            "ms_sync_status": "failed",
            "reservation_expires_at": "2099-02-01T00:00:00+00:00",
            "updated_at": "2026-12-05T11:00:00+00:00",
        }
    )
    orders.update_order(updated)

    loaded = orders.get_order("ord-1")
    assert loaded is not None
    assert loaded.status == "paid"
    assert loaded.paid_rub == pytest.approx(12144.0)
    assert loaded.ms_order_id == "ms-1"
    assert loaded.ms_order_name == "DEMO-1"
    assert loaded.ms_sync_status == "synced"
    assert loaded.reservation_expires_at == "2099-02-01T00:00:00+00:00"


def test_order_list_newest_first(conn: sqlite3.Connection) -> None:
    orders = SqliteOrderAdapter(conn)
    orders.create_order(_order("ord-1", "2026-12-05T10:00:00+00:00"))
    orders.create_order(_order("ord-2", "2026-12-05T12:00:00+00:00"))
    orders.create_order(_order("ord-3", "2026-12-05T11:00:00+00:00"))

    assert [order.order_id for order in orders.list_orders()] == ["ord-2", "ord-3", "ord-1"]
    assert [order.order_id for order in orders.list_orders("s1")] == [
        "ord-2",
        "ord-3",
        "ord-1",
    ]
    assert orders.list_orders("other") == []


# --- Dialog ----------------------------------------------------------------


def test_dialog_ensure_append_history(conn: sqlite3.Connection) -> None:
    store = SqliteDialogStore(conn)
    store.ensure_session("s1")
    # role='rop' — upsert: роль и канал закрепляются за существующей сессией.
    store.ensure_session("s1", role="rop", channel="dashboard")

    row = conn.execute("SELECT role, channel FROM sessions WHERE session_id = 's1'").fetchone()
    assert (row["role"], row["channel"]) == ("rop", "rop")

    store.append_message("s1", Message(role="user", content="Нужна терраса 4×3"))
    store.append_message(
        "s1",
        Message(
            role="assistant",
            content="",
            tool_calls=[{"id": "call-1", "name": "calculate_coverage", "arguments": {"a": 1}}],
        ),
    )
    store.append_message(
        "s1",
        Message(role="tool", content='{"pieces": 24}', tool_call_id="call-1"),
    )

    history = store.history("s1")
    assert [message.role for message in history] == ["user", "assistant", "tool"]
    assert history[0].content == "Нужна терраса 4×3"
    assert history[1].tool_calls == [
        {"id": "call-1", "name": "calculate_coverage", "arguments": {"a": 1}}
    ]
    assert history[2].tool_call_id == "call-1"
    assert store.history("unknown") == []


# --- Knowledge (FTS5) ------------------------------------------------------


def test_fts_terrace_query(conn: sqlite3.Connection) -> None:
    kb = SqliteFtsKnowledgeAdapter(conn)
    results = kb.search("доска для террасной зоны")
    assert results
    assert results[0].doc_id in {"deck-vs-terrace", "gap"}
    assert results[0].score > 0


def test_fts_species_query(conn: sqlite3.Connection) -> None:
    kb = SqliteFtsKnowledgeAdapter(conn)
    results = kb.search("лиственницы")
    assert results
    assert results[0].doc_id == "wood-species"


def test_fts_gap_query(conn: sqlite3.Connection) -> None:
    kb = SqliteFtsKnowledgeAdapter(conn)
    results = kb.search("какой зазор оставлять")
    assert results
    assert results[0].doc_id == "gap"


def test_fts_painting_query(conn: sqlite3.Connection) -> None:
    kb = SqliteFtsKnowledgeAdapter(conn)
    results = kb.search("покраска")
    assert results
    assert results[0].doc_id == "painting"


def test_fts_limit(conn: sqlite3.Connection) -> None:
    kb = SqliteFtsKnowledgeAdapter(conn)
    assert len(kb.search("доска", limit=2)) <= 2


def test_fts_empty_and_stopwords(conn: sqlite3.Connection) -> None:
    kb = SqliteFtsKnowledgeAdapter(conn)
    assert kb.search("") == []
    assert kb.search("   ") == []
    assert kb.search("и в на с по для") == []
    assert kb.search("а") == []


def test_fts_garbage_query(conn: sqlite3.Connection) -> None:
    kb = SqliteFtsKnowledgeAdapter(conn)
    assert kb.search("квантовый хроматизм") == []


def test_fts_titles(conn: sqlite3.Connection) -> None:
    kb = SqliteFtsKnowledgeAdapter(conn)
    titles = kb.titles()
    # Состав БЗ растёт (ГОСТ-гарды, депозит/резерв/доставка) — сверяем с конфигом.
    assert len(titles) == len(load_kb_articles(CONFIG_DIR / "tenants" / "lumber" / "kb.json"))
    assert ("gap", "Зазор между досками: зачем нужен 5 мм") in titles

# --- latest_for_cart: границы версии корзины и суммы -----------------------


def test_latest_for_cart_created_at_equal_cart_version_is_none(
    conn: sqlite3.Connection,
) -> None:
    """Заказ, созданный ровно в момент правки корзины, — не по этой версии."""
    orders = SqliteOrderAdapter(conn)
    orders.create_order(_order(created_at="2026-12-05T10:00:00+00:00"))
    assert orders.latest_for_cart("s1", "2026-12-05T10:00:00+00:00", 10800.0) is None


def test_latest_for_cart_small_amount_diff_found(conn: sqlite3.Connection) -> None:
    """Разница суммы 0.004 руб — округление, заказ считается тем же."""
    orders = SqliteOrderAdapter(conn)
    orders.create_order(_order(created_at="2026-12-05T10:00:01+00:00"))
    found = orders.latest_for_cart("s1", "2026-12-05T10:00:00+00:00", 10800.004)
    assert found is not None
    assert found.order_id == "ord-1"


def test_latest_for_cart_large_amount_diff_is_none(conn: sqlite3.Connection) -> None:
    """Разница суммы 0.008 руб — уже другая корзина, заказ не переиспользуется."""
    orders = SqliteOrderAdapter(conn)
    orders.create_order(_order(created_at="2026-12-05T10:00:01+00:00"))
    assert orders.latest_for_cart("s1", "2026-12-05T10:00:00+00:00", 10800.008) is None


def test_update_order_commit_false_defers_persistence(conn: sqlite3.Connection) -> None:
    """COSMETIC 7: commit=False не сохраняет до явного commit (атомарные операции).

    Без коммита изменение откатывается rollback; с явным commit — сохраняется.
    Это механизм атомарного `_finish_order` (UPDATE заказа + DELETE queue).
    """
    orders = SqliteOrderAdapter(conn)
    orders.create_order(_order())
    order = orders.get_order("ord-1")
    assert order is not None
    order.status = "paid"
    orders.update_order(order, commit=False)
    conn.rollback()
    rolled = orders.get_order("ord-1")
    assert rolled is not None
    assert rolled.status == "created"
    rolled.status = "paid"
    orders.update_order(rolled, commit=False)
    conn.commit()
    committed = orders.get_order("ord-1")
    assert committed is not None
    assert committed.status == "paid"


# --- снимок позиций в заказе ----------------------------------------------


def _order_with_items() -> Order:
    """Заказ со снимком позиций: доска и услуга."""
    return _order().model_copy(
        update={
            "items": [
                CartItem(
                    kind="lumber",
                    sku="DECK-45-140",
                    length_mm=4000,
                    pieces=24,
                    line=_line(),
                ),
                CartItem(
                    kind="service",
                    sku="PAINT",
                    parent_sku="DECK-45-140",
                    length_mm=4000,
                    pieces=24,
                    line=InvoiceLine(
                        quantity=13.44,
                        unit=Unit.SQ,
                        unit_price=100.0,
                        amount=1344.0,
                        canonical_amount=1344.0,
                        description="Покраска",
                    ),
                ),
            ]
        }
    )


def test_order_items_round_trip(conn: sqlite3.Connection) -> None:
    """Снимок позиций переживает create/get/update с единицей строкой."""
    orders = SqliteOrderAdapter(conn)
    order = _order_with_items()
    orders.create_order(order)
    loaded = orders.get_order("ord-1")
    assert loaded is not None
    assert loaded.items == order.items
    assert loaded.items[1].line.unit is Unit.SQ

    updated = loaded.model_copy(update={"status": "pending_payment"})
    orders.update_order(updated)
    again = orders.get_order("ord-1")
    assert again is not None
    assert again.items == order.items


def test_order_without_items_defaults_to_empty(conn: sqlite3.Connection) -> None:
    orders = SqliteOrderAdapter(conn)
    orders.create_order(_order())
    loaded = orders.get_order("ord-1")
    assert loaded is not None
    assert loaded.items == []
    assert loaded.model_dump()["items"] == []


def test_create_order_commit_false_defers_persistence(conn: sqlite3.Connection) -> None:
    """commit=False не сохраняет заказ до явного commit (атомарный claim)."""
    orders = SqliteOrderAdapter(conn)
    orders.create_order(_order(), commit=False)
    conn.rollback()
    assert orders.get_order("ord-1") is None
    orders.create_order(_order(), commit=False)
    conn.commit()
    assert orders.get_order("ord-1") is not None


# --- расширенные поля заказа и корзины -------------------------------------


def test_order_extended_fields_round_trip(conn: sqlite3.Connection) -> None:
    """Депозит, доставка, МойСклад и резерв сохраняются и читаются."""
    orders = SqliteOrderAdapter(conn)
    order = _order().model_copy(
        update={
            "tenant_id": "lumber",
            "payment_mode": "deposit",
            "deposit_rub": 3000.0,
            "paid_rub": 3000.0,
            "remaining_rub": 7800.0,
            "delivery_mode": "delivery",
            "delivery_zone": "spb",
            "delivery_estimate_rub": 3500.0,
            "ms_order_id": "ms-1",
            "ms_order_name": "DEMO-1",
            "ms_sync_status": "synced",
            "reservation_expires_at": "2026-12-06T08:00:00+00:00",
        }
    )
    orders.create_order(order)
    loaded = orders.get_order("ord-1")
    assert loaded is not None
    assert loaded.payment_mode == "deposit"
    assert loaded.deposit_rub == pytest.approx(3000.0)
    assert loaded.paid_rub == pytest.approx(3000.0)
    assert loaded.remaining_rub == pytest.approx(7800.0)
    assert loaded.delivery_mode == "delivery"
    assert loaded.delivery_zone == "spb"
    assert loaded.delivery_estimate_rub == pytest.approx(3500.0)
    assert (loaded.ms_order_id, loaded.ms_order_name) == ("ms-1", "DEMO-1")
    assert loaded.ms_sync_status == "synced"
    assert loaded.reservation_expires_at == "2026-12-06T08:00:00+00:00"


def test_cart_payment_and_delivery_round_trip(conn: sqlite3.Connection) -> None:
    """Режим оплаты и доставка переживают сохранение корзины."""
    orders = SqliteOrderAdapter(conn)
    state = CartState(
        session_id="s1",
        payment_mode="deposit",
        delivery_mode="delivery",
        delivery_zone="lenobl-50",
    )
    orders.save_cart(state)
    loaded = orders.get_cart("s1")
    assert loaded is not None
    assert loaded.payment_mode == "deposit"
    assert loaded.delivery_mode == "delivery"
    assert loaded.delivery_zone == "lenobl-50"


# --- резервы склада --------------------------------------------------------


def test_reservation_reserve_and_release(conn: sqlite3.Connection) -> None:
    """Резерв вставляет активные строки и освобождается одной операцией."""
    inventory = SqliteInventoryAdapter(conn)
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        "ord-1", "s1", [("DECK-45-140", 4000, 5)], "later", inventory
    )
    assert reservations.active_pieces("DECK-45-140", 4000) == 5
    assert len(reservations.active_for_order("ord-1")) == 1

    reservations.release("ord-1")
    assert reservations.active_pieces("DECK-45-140", 4000) == 0


def test_reservation_is_atomic_on_shortage(conn: sqlite3.Connection) -> None:
    """Нехватка на второй позиции не оставляет частичного резерва первой."""
    inventory = SqliteInventoryAdapter(conn)
    reservations = SqliteReservationAdapter(conn)
    with pytest.raises(ReservationError, match="не хватает"):
        reservations.reserve(
            "ord-1",
            "s1",
            [("DECK-45-140", 4000, 5), ("DECK-45-140", 6000, 3)],
            "later",
            inventory,
        )
    assert reservations.active_pieces("DECK-45-140", 4000) == 0


def test_reservation_counts_other_orders(conn: sqlite3.Connection) -> None:
    """Чужой активный резерв уменьшает доступный остаток."""
    inventory = SqliteInventoryAdapter(conn)
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        "ord-1", "s1", [("DECK-45-140", 6000, 2)], "later", inventory
    )
    with pytest.raises(ReservationError):
        reservations.reserve(
            "ord-2", "s2", [("DECK-45-140", 6000, 1)], "later", inventory
        )


def test_reservation_expire_stale(conn: sqlite3.Connection) -> None:
    """Истёкшие активные резервы помечаются expired и освобождают склад."""
    inventory = SqliteInventoryAdapter(conn)
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        "ord-1", "s1", [("DECK-45-140", 4000, 5)], "2026-12-05T08:00:00+00:00", inventory
    )
    assert (
        reservations.expire_stale("2026-12-05T09:00:00+00:00") == 1
    )
    assert reservations.active_pieces("DECK-45-140", 4000) == 0


def test_reservation_expired_does_not_block_fresh_reserve(
    conn: sqlite3.Connection,
) -> None:
    """Резерв с истёкшим TTL не занимает остаток и не блокирует новый."""
    inventory = SqliteInventoryAdapter(conn)
    reservations = SqliteReservationAdapter(conn)
    past = "2000-01-01T00:00:00+00:00"
    far_future = "2999-01-01T00:00:00+00:00"
    reservations.reserve("old", "s1", [("DECK-45-140", 4000, 100)], past, inventory)

    # Просроченный резерв не считается активным остатком и не попадает в списки.
    assert reservations.active_pieces("DECK-45-140", 4000) == 0
    assert reservations.list_active() == []
    assert reservations.active_for_order("old") == []

    # Новый заказ может занять весь остаток (100): старый «мёртвый» резерв не мешает.
    reservations.reserve(
        "new", "s1", [("DECK-45-140", 4000, 100)], far_future, inventory
    )
    assert reservations.active_pieces("DECK-45-140", 4000) == 100


def test_reservation_expire_stale_marks_only_expired(conn: sqlite3.Connection) -> None:
    """expire_stale возвращает число помеченных и не трогает свежие резервы."""
    inventory = SqliteInventoryAdapter(conn)
    reservations = SqliteReservationAdapter(conn)
    reservations.reserve(
        "o-old", "s1", [("DECK-45-140", 4000, 3)], "2000-01-01T00:00:00+00:00", inventory
    )
    reservations.reserve(
        "o-new", "s1", [("DECK-45-140", 4000, 4)], "2999-01-01T00:00:00+00:00", inventory
    )

    marked = reservations.expire_stale(utc_now_iso())

    assert marked == 1
    statuses = {
        row["order_id"]: row["status"]
        for row in conn.execute("SELECT order_id, status FROM stock_reservations")
    }
    assert statuses["o-old"] == "expired"
    assert statuses["o-new"] == "active"
    assert len(reservations.list_active()) == 1


class _FakeMs:
    """Клиент МойСклад-заглушка: отдаёт отчёт остатков."""

    def __init__(self, report: dict[str, dict[str, object]]) -> None:
        self.report = report

    async def stock_report(self) -> dict[str, dict[str, object]]:
        return self.report


@pytest.mark.asyncio
async def test_moysklad_inventory_adapter_overrides_cache(
    conn: sqlite3.Connection,
) -> None:
    """Кэш МойСклад перекрывает локальный остаток, промах — fallback."""
    local = SqliteInventoryAdapter(conn)
    ms = _FakeMs(
        {
            "DECK-45-140-4000": {"quantity": 7},
            "DECK-45-140-6000": {"quantity": 0},
        }
    )
    inventory = MoySkladInventoryAdapter(ms, local)
    await inventory.refresh()

    assert inventory.stock("DECK-45-140", 4000) == 7
    assert inventory.stock("DECK-45-140", 6000) == 0
    assert inventory.stock_by_sku("DECK-45-140") == {4000: 7, 6000: 0}
    # Промах кэша — локальный склад.
    assert inventory.stock("DECK-45-140", 3000) == 80


@pytest.mark.asyncio
async def test_moysklad_inventory_uses_physical_stock_not_quantity(
    conn: sqlite3.Connection, catalog: Catalog
) -> None:
    """В кэш идёт физический остаток: резерв вычитает корзина, а не дважды.

    Отчёт МойСклад отдаёт `quantity = stock − reserve`. Если кэшировать
    `quantity`, локальный адаптер резервов вычтет тот же резерв второй раз
    и позиция выглядит распроданной.
    """
    local = SqliteInventoryAdapter(conn)
    ms = _FakeMs(
        {
            "DECK-45-140-4000": {"stock": 100, "reserve": 68, "quantity": 32},
            "DECK-45-140-6000": {"stock": 2, "reserve": 0, "quantity": 2},
        }
    )
    inventory = MoySkladInventoryAdapter(ms, local)
    await inventory.refresh()

    assert inventory.stock("DECK-45-140", 4000) == 100
    assert inventory.stock_by_sku("DECK-45-140") == {4000: 100, 6000: 2}

    # Корзина вычитает активный резерв ровно один раз.
    reservations = SqliteReservationAdapter(conn)
    conn.execute(
        "INSERT INTO stock_reservations "
        "(order_id, session_id, sku, length_mm, pieces, status, created_at, expires_at) "
        "VALUES ('o-1', 's-1', 'DECK-45-140', 4000, 24, 'active', ?, ?)",
        (utc_now_iso(), "2999-01-01T00:00:00+00:00"),
    )
    conn.commit()
    assert reservations.active_pieces("DECK-45-140", 4000) == 24
    carts = CartService(conn, catalog, reservations=reservations)
    assert carts.available_stock("DECK-45-140", 4000, inventory=inventory) == 76


# --- тенантность FTS -------------------------------------------------------


def test_fts_search_is_tenant_scoped(conn: sqlite3.Connection) -> None:
    """Поиск не отдаёт статьи чужого тенанта."""
    conn.execute(
        "INSERT INTO kb_docs (doc_id, tenant_id, title, keywords, body) "
        "VALUES ('t1', 'tiles', 'Керамогранит', 'плитка', 'керамогранит для улицы')"
    )
    conn.execute(
        "INSERT INTO kb_fts (doc_id, tenant_id, title, keywords, body) "
        "VALUES ('t1', 'tiles', 'Керамогранит', 'плитка', 'керамогранит для улицы')"
    )
    conn.commit()

    lumber = SqliteFtsKnowledgeAdapter(conn, "lumber")
    tiles = SqliteFtsKnowledgeAdapter(conn, "tiles")
    assert all(article.doc_id != "t1" for article in lumber.search("керамогранит"))
    assert [article.doc_id for article in tiles.search("керамогранит")] == ["t1"]
    assert all(doc_id != "t1" for doc_id, _ in lumber.titles())
    assert [doc_id for doc_id, _ in tiles.titles()] == ["t1"]


def test_fts_same_doc_id_coexists_across_tenants(
    conn: sqlite3.Connection, catalog: Catalog
) -> None:
    """Одинаковый doc_id у двух тенантов: составной ключ, без префиксов.

    Документы сосуществуют независимо; поиск и список заголовков по тенанту
    не отдают чужой документ, а doc_id хранится как есть.
    """
    kb = load_kb_articles(CONFIG_DIR / "tenants" / "lumber" / "kb.json")
    tiles_catalog = Catalog.load(CONFIG_DIR / "tenants" / "tiles" / "catalog.json")
    tiles_kb = load_kb_articles(CONFIG_DIR / "tenants" / "tiles" / "kb.json")
    reset_and_seed_all(
        conn, [(catalog, kb, "lumber"), (tiles_catalog, tiles_kb, "tiles")]
    )

    shared = "shared-doc"
    conn.execute(
        "INSERT INTO kb_docs (doc_id, tenant_id, title, keywords, body) "
        "VALUES (?, 'lumber', 'Лес', 'lumbersecret', 'lumbersecret тело')",
        (shared,),
    )
    conn.execute(
        "INSERT INTO kb_docs (doc_id, tenant_id, title, keywords, body) "
        "VALUES (?, 'tiles', 'Плитка', 'tilessecret', 'tilessecret тело')",
        (shared,),
    )
    conn.execute(
        "INSERT INTO kb_fts (doc_id, tenant_id, title, keywords, body) "
        "VALUES (?, 'lumber', 'Лес', 'lumbersecret', 'lumbersecret тело')",
        (shared,),
    )
    conn.execute(
        "INSERT INTO kb_fts (doc_id, tenant_id, title, keywords, body) "
        "VALUES (?, 'tiles', 'Плитка', 'tilessecret', 'tilessecret тело')",
        (shared,),
    )
    conn.commit()

    lumber = SqliteFtsKnowledgeAdapter(conn, "lumber")
    tiles = SqliteFtsKnowledgeAdapter(conn, "tiles")

    # doc_id хранится как есть — без префикса тенанта.
    lumber_docs = dict(lumber.titles())
    tiles_docs = dict(tiles.titles())
    assert lumber_docs[shared] == "Лес"
    assert tiles_docs[shared] == "Плитка"

    # Поиск изолирован: тенант не видит документ чужого тенанта.
    assert [article.doc_id for article in tiles.search("lumbersecret")] == []
    assert [article.doc_id for article in lumber.search("tilessecret")] == []
    assert [article.doc_id for article in lumber.search("lumbersecret")] == [shared]
    assert [article.doc_id for article in tiles.search("tilessecret")] == [shared]
