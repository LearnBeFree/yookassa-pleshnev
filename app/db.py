"""Слой данных на stdlib sqlite3: подключение, схема и сид данных.

Соединение синхронное (WAL, внешние ключи включены). Схема создаётся
идемпотентно, а `reset_and_seed` приводит базу к детерминированному
состоянию: остатки по каталогу и статьи базы знаний в FTS5.

Изоляция тенантов обеспечена составным первичным ключом `kb_docs`
`(tenant_id, doc_id)`: одинаковый `doc_id` у разных тенантов существует
независимо, а выборка всегда фильтруется по `tenant_id`.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from app.catalog import Catalog
from app.observability import utc_now_iso as utc_now_iso  # явный реэкспорт

DEFAULT_STOCK_QTY = 30

# Сид нехватки: длинная палубная доска почти кончилась, строганая 3 м — нет.
# Остаток 4 м/3 м палубной доски поднят под ночной сид: оплаченный заказ (A)
# и заказ в ожидании (B) резервируют по 30 шт каждой длины, а клиентское демо
# на той же БД должно свободно купить ещё 4×3 (24 шт) — 100/80 это позволяют.
# Брус 6 м — 60 шт: A резервирует 20, B 22, остаток остаётся клиенту.
SEED_OVERRIDES: dict[tuple[str, int], int] = {
    ("DECK-45-140", 6000): 2,
    ("PLANED-20-90", 3000): 0,
    ("DECK-45-140", 4000): 100,
    ("DECK-45-140", 3000): 80,
    ("BEAM-100-100", 6000): 60,
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS inventory (
    sku TEXT NOT NULL,
    length_mm INTEGER NOT NULL,
    stock_qty INTEGER NOT NULL CHECK (stock_qty >= 0),
    PRIMARY KEY (sku, length_mm)
);

CREATE TABLE IF NOT EXISTS kb_docs (
    doc_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'lumber',
    title TEXT NOT NULL,
    keywords TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    PRIMARY KEY (tenant_id, doc_id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(
    doc_id UNINDEXED,
    tenant_id UNINDEXED,
    title,
    keywords,
    body,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    role TEXT NOT NULL DEFAULT 'client' CHECK (role IN ('client', 'rop')),
    channel TEXT NOT NULL DEFAULT 'widget',
    client_name TEXT NOT NULL DEFAULT '',
    client_contact TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT 'lumber',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool')),
    content TEXT NOT NULL DEFAULT '',
    tool_calls_json TEXT,
    tool_call_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS carts (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id),
    gap_mm REAL NOT NULL DEFAULT 5.0,
    waste REAL NOT NULL DEFAULT 0.10,
    orientation TEXT NOT NULL DEFAULT 'auto',
    lengths_json TEXT,
    client_reason TEXT,
    invoice_unit TEXT NOT NULL DEFAULT 'pi',
    payment_mode TEXT NOT NULL DEFAULT 'full',
    delivery_mode TEXT NOT NULL DEFAULT 'pickup',
    delivery_zone TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cart_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES carts(session_id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('lumber', 'service', 'piece')),
    sku TEXT NOT NULL,
    parent_sku TEXT,
    length_mm INTEGER,
    pieces INTEGER,
    quantity REAL NOT NULL,
    unit TEXT NOT NULL,
    unit_price REAL NOT NULL,
    amount REAL NOT NULL,
    canonical_amount REAL NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    status TEXT NOT NULL CHECK (status IN ('created', 'pending_payment', 'paid', 'cancelled')),
    total_rub REAL NOT NULL,
    full_comment TEXT NOT NULL DEFAULT '',
    description_short TEXT NOT NULL DEFAULT '',
    yookassa_payment_id TEXT,
    confirmation_url TEXT,
    payment_status TEXT,
    items_json TEXT NOT NULL DEFAULT '[]',
    tenant_id TEXT NOT NULL DEFAULT 'lumber',
    payment_mode TEXT NOT NULL DEFAULT 'full',
    deposit_rub REAL NOT NULL DEFAULT 0,
    paid_rub REAL NOT NULL DEFAULT 0,
    remaining_rub REAL NOT NULL DEFAULT 0,
    delivery_mode TEXT NOT NULL DEFAULT 'pickup',
    delivery_zone TEXT NOT NULL DEFAULT '',
    delivery_estimate_rub REAL NOT NULL DEFAULT 0,
    ms_order_id TEXT,
    ms_order_name TEXT,
    ms_sync_status TEXT NOT NULL DEFAULT 'not_configured',
    reservation_expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stock_reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    length_mm INTEGER NOT NULL,
    pieces INTEGER NOT NULL CHECK (pieces > 0),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'released', 'expired')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stock_reservations_active
    ON stock_reservations (sku, length_mm, status);

CREATE TABLE IF NOT EXISTS external_call_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    service TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    params_json TEXT NOT NULL DEFAULT '{}',
    latency_ms INTEGER NOT NULL,
    status TEXT NOT NULL,
    fallback_used INTEGER NOT NULL DEFAULT 0,
    error_text TEXT
);

CREATE TABLE IF NOT EXISTS pending_payment_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    amount_rub REAL NOT NULL,
    description TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS order_change_requests (
    request_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(order_id),
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('modify', 'cancel')),
    status TEXT NOT NULL CHECK (
        status IN ('pending_approval', 'rejected', 'executed', 'failed')
    ),
    reason TEXT NOT NULL DEFAULT '',
    old_items_json TEXT NOT NULL DEFAULT '[]',
    proposed_items_json TEXT NOT NULL DEFAULT '[]',
    old_total_rub REAL NOT NULL DEFAULT 0,
    new_total_rub REAL NOT NULL DEFAULT 0,
    delta_rub REAL NOT NULL DEFAULT 0,
    resolution_type TEXT CHECK (
        resolution_type IS NULL
        OR resolution_type IN ('refund', 'extra_payment', 'no_payment')
    ),
    yookassa_refund_id TEXT,
    extra_payment_id TEXT,
    extra_confirmation_url TEXT,
    extra_payment_status TEXT,
    decided_by TEXT,
    manager_note TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hitl_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    request_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS morning_digests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    summary_text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS escalations (
    escalation_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    client_contact TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution_note TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_escalations_tenant_status
    ON escalations(tenant_id, status);
"""

# Порядок очистки: сначала зависимые таблицы, затем родительские.
_TABLES_IN_DELETE_ORDER = (
    "cart_items",
    "carts",
    "messages",
    "pending_notifications",
    "escalations",
    "hitl_audit_log",
    "order_change_requests",
    "stock_reservations",
    "orders",
    "pending_payment_queue",
    "external_call_logs",
    "reminders",
    "morning_digests",
    "sessions",
    "inventory",
    "kb_docs",
)


MSK = timezone(timedelta(hours=3))


def next_reserve_expiry(now_utc: datetime, until_hour: int = 11) -> str:
    """Ближайший дедлайн резерва `until_hour:00` МСК (возврат в UTC ISO).

    Если текущее время МСК строго раньше `until_hour:00` — дедлайн сегодня,
    иначе завтра. Возвращается тот же момент в UTC, чтобы сравнивать его
    с остальными метками проекта (`expires_at <= now_iso`) как ISO-строки.
    """
    now_msk = now_utc.astimezone(MSK)
    if (now_msk.hour, now_msk.minute) < (until_hour, 0):
        target_msk = now_msk.replace(
            hour=until_hour, minute=0, second=0, microsecond=0
        )
    else:
        next_day = now_msk.date() + timedelta(days=1)
        target_msk = datetime.combine(
            next_day, time(hour=until_hour), tzinfo=MSK
        )
    return target_msk.astimezone(UTC).isoformat()


def connect(db_path: Path) -> sqlite3.Connection:
    """Открыть соединение с БД: WAL, внешние ключи, строки как sqlite3.Row.

    Родительский каталог файла создаётся при необходимости.
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Создать все таблицы и FTS5-индекс, если их ещё нет (идемпотентно).

    После создания схемы догоняются колонки, добавленные позже: база,
    созданная старой версией, получает их через `ALTER TABLE`, а не падает
    на `SELECT parent_sku`.
    """
    conn.executescript(_SCHEMA_SQL)
    _migrate_sessions(conn)
    _migrate_cart_items(conn)
    _migrate_orders(conn)
    _migrate_change_requests(conn)
    _migrate_carts(conn)
    _migrate_kb_docs(conn)
    _migrate_kb_fts(conn)
    _migrate_escalations(conn)
    conn.commit()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Имена колонок таблицы (пустое множество, если таблицы ещё нет)."""
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_sessions(conn: sqlite3.Connection) -> None:
    """Добавить контакт клиента в `sessions`, если старой схеме его не хватает.

    `client_name` и `client_contact` введены позже: база, созданная прежней
    версией, получает их через `ALTER TABLE` с пустым значением по умолчанию.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
    if "client_name" not in columns:
        conn.execute(
            "ALTER TABLE sessions ADD COLUMN client_name TEXT NOT NULL DEFAULT ''"
        )
    if "client_contact" not in columns:
        conn.execute(
            "ALTER TABLE sessions ADD COLUMN client_contact TEXT NOT NULL DEFAULT ''"
        )
    if "tenant_id" not in columns:
        conn.execute(
            "ALTER TABLE sessions ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'lumber'"
        )


def _migrate_cart_items(conn: sqlite3.Connection) -> None:
    """Добавить `cart_items.parent_sku`, если старая схема её не содержит."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(cart_items)")}
    if "parent_sku" not in columns:
        conn.execute("ALTER TABLE cart_items ADD COLUMN parent_sku TEXT")


def _migrate_orders(conn: sqlite3.Connection) -> None:
    """Добавить колонки заказов, введённые позже (депозит, доставка, МойСклад).

    База, созданная прежней версией, получает их через `ALTER TABLE` с
    безопадными значениями по умолчанию: старые заказы читаются как полная
    оплата без доставки и без синхронизации с МойСклад.
    """
    columns = _table_columns(conn, "orders")
    additions = {
        "items_json": "TEXT NOT NULL DEFAULT '[]'",
        "tenant_id": "TEXT NOT NULL DEFAULT 'lumber'",
        "payment_mode": "TEXT NOT NULL DEFAULT 'full'",
        "deposit_rub": "REAL NOT NULL DEFAULT 0",
        "paid_rub": "REAL NOT NULL DEFAULT 0",
        "remaining_rub": "REAL NOT NULL DEFAULT 0",
        "delivery_mode": "TEXT NOT NULL DEFAULT 'pickup'",
        "delivery_zone": "TEXT NOT NULL DEFAULT ''",
        "delivery_estimate_rub": "REAL NOT NULL DEFAULT 0",
        "ms_order_id": "TEXT",
        "ms_order_name": "TEXT",
        "ms_sync_status": "TEXT NOT NULL DEFAULT 'not_configured'",
        "reservation_expires_at": "TEXT",
    }
    for name, ddl in additions.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {name} {ddl}")


def _migrate_carts(conn: sqlite3.Connection) -> None:
    """Добавить режим оплаты и доставку в `carts`, если их нет."""
    columns = _table_columns(conn, "carts")
    if "payment_mode" not in columns:
        conn.execute(
            "ALTER TABLE carts ADD COLUMN payment_mode TEXT NOT NULL DEFAULT 'full'"
        )
    if "delivery_mode" not in columns:
        conn.execute(
            "ALTER TABLE carts ADD COLUMN delivery_mode TEXT NOT NULL DEFAULT 'pickup'"
        )
    if "delivery_zone" not in columns:
        conn.execute(
            "ALTER TABLE carts ADD COLUMN delivery_zone TEXT NOT NULL DEFAULT ''"
        )


def _migrate_escalations(conn: sqlite3.Connection) -> None:
    """Схлопнуть дубли открытых эскалаций и включить атомарный дедуп.

    Уникальность открытой заявки держится на частичном индексе, а не на
    SELECT→INSERT в адаптере: два одновременных запроса не создадут две
    строки. Прежний индекс без `tenant_id` пересоздаётся: одинаковая
    причина у разных магазинов — разные заявки, а дубли внутри одного
    магазина схлопываются до самой свежей строки, иначе `CREATE UNIQUE
    INDEX` упал бы на старте.
    """
    conn.execute("DROP INDEX IF EXISTS idx_escalations_open_unique")
    conn.execute(
        "DELETE FROM escalations WHERE status = 'open' AND rowid NOT IN ("
        "SELECT MAX(rowid) FROM escalations WHERE status = 'open' "
        "GROUP BY tenant_id, session_id, reason)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_escalations_open_unique "
        "ON escalations(tenant_id, session_id, reason) WHERE status = 'open'"
    )


def _migrate_kb_docs(conn: sqlite3.Connection) -> None:
    """Добавить `kb_docs.tenant_id`, если старой схеме его не хватает."""
    columns = _table_columns(conn, "kb_docs")
    if columns and "tenant_id" not in columns:
        conn.execute(
            "ALTER TABLE kb_docs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'lumber'"
        )


def _migrate_kb_fts(conn: sqlite3.Connection) -> None:
    """Пересоздать FTS5-индекс с колонкой tenant_id, сохранив статьи.

    Старая схема индекса не знает тенанта. Индекс пересоздаётся из
    `kb_docs` (там tenant_id уже есть после `_migrate_kb_docs`), поэтому
    существующие статьи остаются доступными поиску как lumber.
    """
    columns = _table_columns(conn, "kb_fts")
    if not columns or "tenant_id" in columns:
        return
    conn.execute("DROP TABLE kb_fts")
    conn.execute(
        "CREATE VIRTUAL TABLE kb_fts USING fts5("
        "doc_id UNINDEXED, tenant_id UNINDEXED, title, keywords, body, "
        "tokenize='unicode61 remove_diacritics 2')"
    )
    conn.execute(
        "INSERT INTO kb_fts (doc_id, tenant_id, title, keywords, body) "
        "SELECT doc_id, tenant_id, title, keywords, body FROM kb_docs"
    )


def _migrate_change_requests(conn: sqlite3.Connection) -> None:
    """Добавить `order_change_requests.extra_payment_status`, если её нет.

    Колонка хранит статус доплаты (`pending`/`succeeded`/`canceled`), чтобы
    воркер автономности поллил её и уведомил клиента один раз. Старая база
    получает колонку через `ALTER TABLE`; CHECK статуса заявки не трогаем —
    переходов в `approved` нет, поэтому старые базы остаются рабочими.
    """
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(order_change_requests)")
    }
    if "extra_payment_status" not in columns:
        conn.execute(
            "ALTER TABLE order_change_requests ADD COLUMN extra_payment_status TEXT"
        )


def _seed_inventory(
    conn: sqlite3.Connection, catalog: Catalog, *, apply_overrides: bool = True
) -> None:
    """Остатки только для пиломатериалов: по строке на каждую длину.

    `apply_overrides=False` — сид другого домена: демо-кейсы нехватки
    (`SEED_OVERRIDES`) относятся к lumber-артикулам и не применяются.
    """
    rows: list[tuple[str, int, int]] = []
    for item in catalog.lumber:
        for length_mm in item.lengths_mm:
            qty = (
                SEED_OVERRIDES.get((item.sku, length_mm), DEFAULT_STOCK_QTY)
                if apply_overrides
                else DEFAULT_STOCK_QTY
            )
            rows.append((item.sku, length_mm, qty))
    conn.executemany(
        "INSERT INTO inventory (sku, length_mm, stock_qty) VALUES (?, ?, ?)",
        rows,
    )


def _seed_knowledge(
    conn: sqlite3.Connection,
    kb_articles: list[dict[str, str]],
    tenant_id: str = "lumber",
) -> None:
    """Статьи базы знаний: основная таблица и FTS5-индекс.

    `doc_id` хранится как есть: изоляция тенантов обеспечивается составным
    ключом `kb_docs (tenant_id, doc_id)`, а не префиксом в идентификаторе.
    """
    for article in kb_articles:
        doc_id = article["doc_id"]
        title = article["title"]
        keywords = article.get("keywords", "")
        body = article["body"]
        conn.execute(
            "INSERT INTO kb_docs (doc_id, tenant_id, title, keywords, body) "
            "VALUES (?, ?, ?, ?, ?)",
            (doc_id, tenant_id, title, keywords, body),
        )
        conn.execute(
            "INSERT INTO kb_fts (doc_id, tenant_id, title, keywords, body) "
            "VALUES (?, ?, ?, ?, ?)",
            (doc_id, tenant_id, title, keywords, body),
        )


def _wipe_and_recreate(conn: sqlite3.Connection) -> None:
    """Очистить все таблицы и пересоздать FTS5-индекс с tenant_id."""
    for table in _TABLES_IN_DELETE_ORDER:
        conn.execute(f"DELETE FROM {table}")  # noqa: S608 — имена из константы
    conn.execute("DROP TABLE IF EXISTS kb_fts")
    conn.execute(
        "CREATE VIRTUAL TABLE kb_fts USING fts5("
        "doc_id UNINDEXED, tenant_id UNINDEXED, title, keywords, body, "
        "tokenize='unicode61 remove_diacritics 2')"
    )


def reset_and_seed(
    conn: sqlite3.Connection,
    catalog: Catalog,
    kb_articles: list[dict[str, str]],
    tenant_id: str = "lumber",
) -> None:
    """Очистить все таблицы и заново засидить остатки и базу знаний.

    Идемпотентен: повторный вызов даёт то же состояние. FTS5-таблица
    пересоздаётся целиком, чтобы не осталось «теневых» записей. `tenant_id`
    по умолчанию `lumber` — обратная совместимость однодоменного сида.

    ВНИМАНИЕ: wipe стирает остатки и БЗ ВСЕХ тенантов. Для мультитенантного
    сида используй `reset_and_seed_all` или `build_night_seed(profiles=...)`.
    """
    init_schema(conn)
    _wipe_and_recreate(conn)
    _seed_inventory(conn, catalog)
    _seed_knowledge(conn, kb_articles, tenant_id)
    conn.commit()


def reset_and_seed_all(
    conn: sqlite3.Connection,
    profiles: list[tuple[Catalog, list[dict[str, str]], str]],
) -> None:
    """Один wipe и сид остатков/БЗ для каждого тенанта независимо.

    `profiles` — список троек (каталог, статьи БЗ, tenant_id). Остатки
    запускаются для каждого каталога (включая штучные товары второго
    домена), `SEED_OVERRIDES` применяются только к артикулам lumber: для
    других тенантов дефолтный остаток остаётся `DEFAULT_STOCK_QTY`.
    """
    init_schema(conn)
    _wipe_and_recreate(conn)
    for catalog, kb_articles, tenant_id in profiles:
        if tenant_id == "lumber":
            _seed_inventory(conn, catalog)
        else:
            _seed_inventory(conn, catalog, apply_overrides=False)
        _seed_knowledge(conn, kb_articles, tenant_id)
    conn.commit()


def load_kb_articles(path: Path) -> list[dict[str, str]]:
    """Прочитать статьи базы знаний из JSON-файла `{"articles": [...]}`."""
    raw: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
    articles: list[dict[str, str]] = raw.get("articles", [])
    return articles