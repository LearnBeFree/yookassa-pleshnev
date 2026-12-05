"""Тесты слоя данных: подключение, схема, идемпотентный сид."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.catalog import Catalog
from app.db import (
    connect,
    init_schema,
    load_kb_articles,
    next_reserve_expiry,
    reset_and_seed,
    reset_and_seed_all,
)

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    connection = connect(tmp_path / "data" / "app.db")
    init_schema(connection)
    yield connection
    connection.close()


@pytest.fixture(scope="session")
def kb_articles() -> list[dict[str, str]]:
    return load_kb_articles(CONFIG_DIR / "tenants" / "lumber" / "kb.json")


def _snapshot(conn: sqlite3.Connection) -> dict[str, list[tuple[object, ...]]]:
    """Снимок содержимого всех таблиц для проверки идемпотентности."""
    tables = (
        "inventory",
        "kb_docs",
        "kb_fts",
        "sessions",
        "messages",
        "carts",
        "cart_items",
        "orders",
        "external_call_logs",
        "pending_payment_queue",
        "order_change_requests",
        "hitl_audit_log",
        "reminders",
        "morning_digests",
    )
    return {
        table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
        for table in tables
    }


def test_connect_creates_file_and_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "dir" / "app.db"
    connection = connect(db_path)
    try:
        assert db_path.exists()
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.row_factory is sqlite3.Row
    finally:
        connection.close()


def test_init_schema_is_idempotent(conn: sqlite3.Connection) -> None:
    init_schema(conn)
    init_schema(conn)
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    expected = {
        "inventory",
        "kb_docs",
        "kb_fts",
        "sessions",
        "messages",
        "carts",
        "cart_items",
        "orders",
        "external_call_logs",
        "pending_payment_queue",
        "order_change_requests",
        "hitl_audit_log",
    }
    assert expected <= tables


def test_init_schema_migrates_cart_items_parent_sku(tmp_path: Path) -> None:
    """Старая схема без `cart_items.parent_sku` мигрирует, данные сохраняются."""
    connection = connect(tmp_path / "data" / "app.db")
    try:
        connection.execute(
            """
            CREATE TABLE cart_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                sku TEXT NOT NULL,
                length_mm INTEGER,
                pieces INTEGER,
                quantity REAL NOT NULL,
                unit TEXT NOT NULL,
                unit_price REAL NOT NULL,
                amount REAL NOT NULL,
                canonical_amount REAL NOT NULL,
                description TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO cart_items (session_id, kind, sku, quantity, unit, "
            "unit_price, amount, canonical_amount, description) "
            "VALUES ('s1', 'lumber', 'DECK-45-140', 1, 'pi', 450, 450, 450, 'доска')"
        )
        connection.commit()
        init_schema(connection)
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(cart_items)")
        }
        assert "parent_sku" in columns
        row = connection.execute(
            "SELECT sku, parent_sku FROM cart_items WHERE session_id = 's1'"
        ).fetchone()
        assert row is not None
        assert row["sku"] == "DECK-45-140"
        assert row["parent_sku"] is None
    finally:
        connection.close()


def test_reset_and_seed_is_idempotent(
    conn: sqlite3.Connection, catalog: Catalog, kb_articles: list[dict[str, str]]
) -> None:
    reset_and_seed(conn, catalog, kb_articles)
    first = _snapshot(conn)
    reset_and_seed(conn, catalog, kb_articles)
    second = _snapshot(conn)
    assert first == second


def test_reset_and_seed_clears_existing_rows(
    conn: sqlite3.Connection, catalog: Catalog, kb_articles: list[dict[str, str]]
) -> None:
    reset_and_seed(conn, catalog, kb_articles)
    conn.execute(
        "INSERT INTO sessions (session_id, created_at) VALUES ('s1', 'now')"
    )
    conn.commit()
    reset_and_seed(conn, catalog, kb_articles)
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_inventory_seed(
    conn: sqlite3.Connection, catalog: Catalog, kb_articles: list[dict[str, str]]
) -> None:
    reset_and_seed(conn, catalog, kb_articles)

    def stock(sku: str, length_mm: int) -> int:
        row = conn.execute(
            "SELECT stock_qty FROM inventory WHERE sku = ? AND length_mm = ?",
            (sku, length_mm),
        ).fetchone()
        return int(row[0])

    assert stock("DECK-45-140", 4000) == 100
    assert stock("DECK-45-140", 6000) == 2
    assert stock("PLANED-20-90", 3000) == 0
    assert stock("PLANED-20-90", 2000) == 30
    # Остатки только для пиломатериалов: штучных товаров и услуг нет.
    assert conn.execute(
        "SELECT COUNT(*) FROM inventory WHERE sku = 'SCREW-5-50-100'"
    ).fetchone()[0] == 0
    expected_rows = sum(len(item.lengths_mm) for item in catalog.lumber)
    assert conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0] == expected_rows


def test_kb_seed(
    conn: sqlite3.Connection, catalog: Catalog, kb_articles: list[dict[str, str]]
) -> None:
    reset_and_seed(conn, catalog, kb_articles)
    # Состав БЗ растёт (ГОСТ-гарды, депозит/резерв/доставка) — только нижняя граница.
    assert len(kb_articles) >= 13
    assert conn.execute("SELECT COUNT(*) FROM kb_docs").fetchone()[0] == len(kb_articles)
    assert conn.execute("SELECT COUNT(*) FROM kb_fts").fetchone()[0] == len(kb_articles)
    doc_ids = {row[0] for row in conn.execute("SELECT doc_id FROM kb_docs")}
    assert doc_ids == {article["doc_id"] for article in kb_articles}

def test_init_schema_migrates_orders_items_json(tmp_path: Path) -> None:
    """Старая схема без `orders.items_json` мигрирует, данные сохраняются."""
    connection = connect(tmp_path / "data" / "app.db")
    try:
        connection.execute(
            """
            CREATE TABLE orders (
                order_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                status TEXT NOT NULL,
                total_rub REAL NOT NULL,
                full_comment TEXT NOT NULL DEFAULT '',
                description_short TEXT NOT NULL DEFAULT '',
                yookassa_payment_id TEXT,
                confirmation_url TEXT,
                payment_status TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO orders (order_id, session_id, status, total_rub, created_at, "
            "updated_at) VALUES ('ord-1', 's1', 'created', 100, 'now', 'now')"
        )
        connection.commit()
        init_schema(connection)
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(orders)")}
        assert "items_json" in columns
        row = connection.execute(
            "SELECT order_id, items_json FROM orders WHERE order_id = 'ord-1'"
        ).fetchone()
        assert row is not None
        assert row["items_json"] == "[]"
        # Повторная миграция идемпотентна.
        init_schema(connection)
    finally:
        connection.close()


def test_hitl_tables_cleared_by_reset(
    conn: sqlite3.Connection, catalog: Catalog, kb_articles: list[dict[str, str]]
) -> None:
    """Сброс демо-данных очищает заявки и аудит (FK на orders не мешает)."""
    reset_and_seed(conn, catalog, kb_articles)
    conn.execute("INSERT INTO sessions (session_id, created_at) VALUES ('s1', 'now')")
    conn.execute(
        "INSERT INTO orders (order_id, session_id, status, total_rub, created_at, "
        "updated_at) VALUES ('o1', 's1', 'paid', 100, 'now', 'now')"
    )
    conn.execute(
        "INSERT INTO order_change_requests (request_id, order_id, session_id, kind, "
        "status, created_at, updated_at) VALUES ('r1', 'o1', 's1', 'modify', "
        "'pending_approval', 'now', 'now')"
    )
    conn.execute(
        "INSERT INTO hitl_audit_log (ts, request_id, order_id, actor, action) "
        "VALUES ('now', 'r1', 'o1', 'client', 'request_created')"
    )
    conn.commit()

    reset_and_seed(conn, catalog, kb_articles)

    assert conn.execute("SELECT COUNT(*) FROM order_change_requests").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM hitl_audit_log").fetchone()[0] == 0


def test_autonomy_tables_cleared_by_reset(
    conn: sqlite3.Connection, catalog: Catalog, kb_articles: list[dict[str, str]]
) -> None:
    """Сброс демо-данных очищает напоминания и утренние сводки."""
    reset_and_seed(conn, catalog, kb_articles)
    conn.execute("INSERT INTO sessions (session_id, created_at) VALUES ('s1', 'now')")
    conn.execute(
        "INSERT INTO orders (order_id, session_id, status, total_rub, created_at, "
        "updated_at) VALUES ('o1', 's1', 'pending_payment', 100, 'now', 'now')"
    )
    conn.execute(
        "INSERT INTO reminders (order_id, session_id, sent_at, message) "
        "VALUES ('o1', 's1', 'now', 'напоминание')"
    )
    conn.execute(
        "INSERT INTO morning_digests (ts, payload_json, summary_text) "
        "VALUES ('now', '{}', 'сводка')"
    )
    conn.commit()

    reset_and_seed(conn, catalog, kb_articles)

    assert conn.execute("SELECT COUNT(*) FROM reminders").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM morning_digests").fetchone()[0] == 0


def test_next_reserve_expiry_before_and_after_cutoff() -> None:
    """Дедлайн резерва — ближайшие 11:00 МСК (08:00 UTC), иначе завтра."""
    from datetime import UTC, datetime

    morning = datetime(2026, 12, 5, 5, 30, tzinfo=UTC)  # 08:30 МСК
    assert next_reserve_expiry(morning).startswith("2026-12-05T08:00:00")

    evening = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)  # 15:00 МСК
    assert next_reserve_expiry(evening).startswith("2026-12-06T08:00:00")

    exact = datetime(2026, 12, 5, 8, 0, tzinfo=UTC)  # ровно 11:00 МСК
    assert next_reserve_expiry(exact).startswith("2026-12-06T08:00:00")


def test_next_reserve_expiry_custom_hour() -> None:
    """Час дедлайна берётся из профиля тенанта."""
    from datetime import UTC, datetime

    now = datetime(2026, 12, 5, 6, 0, tzinfo=UTC)  # 09:00 МСК
    assert next_reserve_expiry(now, until_hour=12).startswith("2026-12-05T09:00:00")


def test_reset_and_seed_all_splits_tenants(
    conn: sqlite3.Connection, catalog: Catalog, kb_articles: list[dict[str, str]]
) -> None:
    """Сийд двух доменов: статьи разложены по tenant_id, FTS тоже."""
    empty = Catalog()
    reset_and_seed_all(
        conn,
        [
            (catalog, kb_articles, "lumber"),
            (empty, [{"doc_id": "t1", "title": "Плитка", "body": "керамогранит"}], "tiles"),
        ],
    )

    lumber_docs = conn.execute(
        "SELECT COUNT(*) FROM kb_docs WHERE tenant_id = 'lumber'"
    ).fetchone()[0]
    tiles_docs = conn.execute(
        "SELECT COUNT(*) FROM kb_docs WHERE tenant_id = 'tiles'"
    ).fetchone()[0]
    assert lumber_docs == len(kb_articles)
    assert tiles_docs == 1
    fts_tiles = conn.execute(
        "SELECT COUNT(*) FROM kb_fts WHERE tenant_id = 'tiles'"
    ).fetchone()[0]
    assert fts_tiles == 1

    # Повторный сийд идемпотентен: дублей нет.
    reset_and_seed_all(
        conn,
        [
            (catalog, kb_articles, "lumber"),
            (empty, [{"doc_id": "t1", "title": "Плитка", "body": "керамогранит"}], "tiles"),
        ],
    )
    assert conn.execute("SELECT COUNT(*) FROM kb_docs").fetchone()[0] == len(
        kb_articles
    ) + 1


def test_stock_reservations_table_accepts_rows(conn: sqlite3.Connection) -> None:
    """Таблица резервов существует и хранит активные строки по позиции."""
    conn.execute(
        "INSERT INTO stock_reservations "
        "(order_id, session_id, sku, length_mm, pieces, status, created_at, expires_at) "
        "VALUES ('o1', 's1', 'DECK-45-140', 4000, 3, 'active', 'now', 'later')"
    )
    row = conn.execute(
        "SELECT sku, length_mm, pieces, status FROM stock_reservations"
    ).fetchone()
    assert (row["sku"], row["length_mm"], row["pieces"], row["status"]) == (
        "DECK-45-140",
        4000,
        3,
        "active",
    )



def test_kb_docs_composite_key_allows_same_doc_id_per_tenant(
    conn: sqlite3.Connection,
) -> None:
    """Составной ключ (tenant_id, doc_id): одинаковый doc_id у двух тенантов.

    Документы сосуществуют независимо, а выборка по тенанту не видит
    документ чужого тенанта. Префикс в doc_id не используется.
    """
    conn.execute(
        "INSERT INTO kb_docs (doc_id, tenant_id, title, body) "
        "VALUES ('shared', 'lumber', 'Лес', 'сосна')"
    )
    conn.execute(
        "INSERT INTO kb_docs (doc_id, tenant_id, title, body) "
        "VALUES ('shared', 'tiles', 'Плитка', 'керамогранит')"
    )
    conn.commit()

    rows = conn.execute(
        "SELECT tenant_id, title FROM kb_docs WHERE doc_id = 'shared' "
        "ORDER BY tenant_id"
    ).fetchall()
    assert [(row["tenant_id"], row["title"]) for row in rows] == [
        ("lumber", "Лес"),
        ("tiles", "Плитка"),
    ]
    # Изоляция по тенанту: свой документ виден, чужой — нет.
    lumber_title = conn.execute(
        "SELECT title FROM kb_docs WHERE tenant_id = 'lumber' AND doc_id = 'shared'"
    ).fetchone()[0]
    assert lumber_title == "Лес"
    assert conn.execute(
        "SELECT COUNT(*) FROM kb_docs WHERE tenant_id = 'lumber' AND title = 'Плитка'"
    ).fetchone()[0] == 0


def test_seed_stores_doc_id_as_is_for_each_tenant(
    conn: sqlite3.Connection, catalog: Catalog, kb_articles: list[dict[str, str]]
) -> None:
    """Сид не склеивает doc_id с тенантом: идентификатор хранится как есть."""
    reset_and_seed_all(
        conn,
        [
            (catalog, kb_articles, "lumber"),
            (
                Catalog(),
                [{"doc_id": "shared", "title": "Плитка", "body": "керамогранит"}],
                "tiles",
            ),
        ],
    )
    tiles_doc = conn.execute(
        "SELECT doc_id FROM kb_docs WHERE tenant_id = 'tiles'"
    ).fetchone()[0]
    assert tiles_doc == "shared"
    assert conn.execute(
        "SELECT COUNT(*) FROM kb_docs WHERE tenant_id = 'lumber' AND doc_id = 'shared'"
    ).fetchone()[0] == 0


def test_night_seed_reserves_leave_room_for_client(
    conn: sqlite3.Connection, catalog: Catalog, kb_articles: list[dict[str, str]]
) -> None:
    """Ночной сид резервирует склад A и B, но клиент 4×3 (24 шт) ещё проходит.

    Регрессия: раньше заказ A забирал все 4 м доски, а заказ B оставался без
    резерва — клиент на той же БД не мог купить даже 24 шт. Теперь обе ночные
    заявки держат свои позиции, а свободного остатка хватает на демо-корзину.
    """
    from app.autonomy import NIGHT_SEED_PENDING_ORDER, build_night_seed
    from app.ports import SqliteInventoryAdapter, SqliteReservationAdapter

    tiles_catalog = Catalog.load(CONFIG_DIR / "tenants" / "tiles" / "catalog.json")
    tiles_kb = load_kb_articles(CONFIG_DIR / "tenants" / "tiles" / "kb.json")
    profiles = [(catalog, kb_articles, "lumber"), (tiles_catalog, tiles_kb, "tiles")]

    build_night_seed(conn, catalog, kb_articles, profiles=profiles)

    reservations = SqliteReservationAdapter(conn)
    stock_4000 = conn.execute(
        "SELECT stock_qty FROM inventory "
        "WHERE sku = 'DECK-45-140' AND length_mm = 4000"
    ).fetchone()[0]
    reserved_4000 = reservations.active_pieces("DECK-45-140", 4000)
    assert stock_4000 - reserved_4000 >= 31
    # Заказ B (ожидание оплаты) действительно держит резервы своих позиций.
    assert reservations.active_for_order(NIGHT_SEED_PENDING_ORDER)

    # Клиентская корзина 4×3 = 24 шт проходит резерв-гейт на свободный остаток.
    reservations.reserve(
        "client-4x3",
        "s-client",
        [("DECK-45-140", 4000, 24)],
        "2999-01-01T00:00:00+00:00",
        SqliteInventoryAdapter(conn),
    )
