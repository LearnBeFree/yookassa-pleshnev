"""Тесты бэкенда для виджета, дашборда РОПа и демо-витрины.

Покрывают: миграцию контакта в `sessions`, `peek_notifications` и контакт
в `SqliteDialogStore`, публичный `/api/catalog`, `/api/sessions/{id}/state`
(включая 409/404), `PATCH /api/sessions/{id}/contact` (400/409/успех),
дедлайн тика автономности на медленном транспорте, origins из окружения и
статические маршруты (404/200/307).
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app import analytics
from app.autonomy import AutonomyWorker, build_night_seed, summary_text
from app.cart_service import CartService
from app.catalog import Catalog
from app.config import Settings, load_settings
from app.db import connect, init_schema, load_kb_articles, reset_and_seed
from app.hitl_service import HitlService
from app.main import create_app
from app.mcp_client import YooKassaMcpClient
from app.ports import (
    ChangeRequest,
    Message,
    Order,
    SqliteChangeRequestAdapter,
    SqliteDialogStore,
    SqliteDigestAdapter,
    SqliteInventoryAdapter,
    SqliteOrderAdapter,
    SqliteReminderAdapter,
    SqliteReservationAdapter,
)

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
REPO_ROOT = Path(__file__).resolve().parent.parent
ADMIN_KEY = "test-admin-key"
SESSION = "s-ui"
ROP_SESSION = "rop-test"


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    """Настройки с временной БД и заглушками секретов."""
    base: dict[str, Any] = dict(
        polza_api_key="test-polza-key",
        polza_base_url="https://polza.test/api/v1",
        yookassa_mcp_token="test-mcp-token",
        yookassa_mcp_url="https://mcp.test",
        yookassa_shop_id="123456",
        yookassa_api_secret="test-rest-secret",
        yookassa_api_base_url="https://api.test/v3",
        autonomy_enabled=False,
        admin_api_key=ADMIN_KEY,
        db_path=tmp_path / "data" / "app.db",
        catalog_path=CONFIG_DIR / "catalog.json",
        kb_path=CONFIG_DIR / "kb.json",
        static_dir=tmp_path / "static",
        demo_site_dir=tmp_path / "demo_site",
    )
    base.update(overrides)
    return Settings(**base)


def _app(settings: Settings) -> FastAPI:
    return create_app(settings)


async def _client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"X-Admin-Key": ADMIN_KEY},
        ) as client:
            yield client


# --- миграция контакта ----------------------------------------------------


def test_init_schema_migrates_sessions_contact(tmp_path: Path) -> None:
    """Старая схема без контакта мигрирует, данные сохраняются."""
    connection = connect(tmp_path / "data" / "app.db")
    try:
        connection.execute(
            """
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                role TEXT NOT NULL DEFAULT 'client',
                channel TEXT NOT NULL DEFAULT 'widget',
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO sessions (session_id, created_at) VALUES ('s1', 'now')"
        )
        connection.commit()

        init_schema(connection)

        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(sessions)")
        }
        assert {"client_name", "client_contact"} <= columns
        row = connection.execute(
            "SELECT client_name, client_contact FROM sessions WHERE session_id = 's1'"
        ).fetchone()
        assert row is not None
        assert row["client_name"] == ""
        assert row["client_contact"] == ""
        # Повторная миграция идемпотентна.
        init_schema(connection)
    finally:
        connection.close()


# --- dialog store: peek и контакт ----------------------------------------


def test_peek_notifications_does_not_drain(tmp_path: Path) -> None:
    connection = connect(tmp_path / "data" / "app.db")
    try:
        init_schema(connection)
        store = SqliteDialogStore(connection)
        store.ensure_session(SESSION)
        store.queue_notification(SESSION, "первое")
        store.queue_notification(SESSION, "второе")

        peeked = store.peek_notifications(SESSION)
        assert [entry["text"] for entry in peeked] == ["первое", "второе"]
        assert all(isinstance(entry["id"], int) for entry in peeked)
        # peek не удаляет: повторный peek отдаёт те же уведомления.
        assert store.peek_notifications(SESSION) == peeked
        # Дренит только агентный цикл.
        assert store.drain_notifications(SESSION) == ["первое", "второе"]
        assert store.peek_notifications(SESSION) == []
    finally:
        connection.close()


def test_set_and_get_contact(tmp_path: Path) -> None:
    connection = connect(tmp_path / "data" / "app.db")
    try:
        init_schema(connection)
        store = SqliteDialogStore(connection)
        store.ensure_session(SESSION)
        assert store.get_contact(SESSION) == ("", "")

        store.set_contact(SESSION, "Иван", "+7 900 000-00-02")
        assert store.get_contact(SESSION) == ("Иван", "+7 900 000-00-02")

        # `ensure_session` (в т.ч. повторный) не теряет контакт.
        store.ensure_session(SESSION)
        assert store.get_contact(SESSION) == ("Иван", "+7 900 000-00-02")
        assert store.get_contact("нет-такой") is None
    finally:
        connection.close()


# --- публичный каталог ----------------------------------------------------


async def test_api_catalog_returns_stock(tmp_path: Path) -> None:
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        response = await client.get("/api/catalog")
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"meta", "lumber", "services", "piece_goods"}
        assert body["meta"]["synthetic"] is True

        lumber = {item["sku"]: item for item in body["lumber"]}
        # DECK-45-140: 80 + 100 + 2 по длинам (сид под ночной демо-резерв).
        assert lumber["DECK-45-140"]["stock_pieces"] == 182
        assert lumber["PLANED-20-90"]["stock_pieces"] == 30
        # Услуги и штучные товары остатка не имеют — 0.
        assert {item["sku"] for item in body["services"]} >= {"PAINT"}
        screw = {item["sku"]: item for item in body["piece_goods"]}
        assert screw["SCREW-5-50-100"]["stock_pieces"] == 0


# --- состояние сессии -----------------------------------------------------


def _seed_session_state(app: FastAPI) -> None:
    """Сессия с историей, буфером уведомлений и заказом."""
    conn: sqlite3.Connection = app.state.conn
    store = SqliteDialogStore(conn)
    store.ensure_session(SESSION)
    store.append_message(SESSION, Message(role="user", content="Нужны доски"))
    store.append_message(SESSION, Message(role="assistant", content="Посчитал"))
    store.append_message(SESSION, Message(role="tool", content="", tool_call_id="c1"))
    store.queue_notification(SESSION, "Оплата получена")
    order = Order(
        order_id="ord-ui-1",
        session_id=SESSION,
        status="pending_payment",
        total_rub=900.0,
        created_at="2026-11-20T00:00:00+00:00",
        updated_at="2026-11-20T00:00:00+00:00",
    )
    SqliteOrderAdapter(conn).create_order(order)


async def test_session_state_shape(tmp_path: Path) -> None:
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        _seed_session_state(app)
        response = await client.get(f"/api/sessions/{SESSION}/state")
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {
            "session_id",
            "tenant_id",
            "client_name",
            "client_contact",
            "require_contact",
            "messages",
            "notifications",
            "cart",
            "orders",
            "change_requests",
        }
        # Только user/assistant с текстом; tool и пустые отброшены.
        assert body["messages"] == [
            {"role": "user", "content": "Нужны доски"},
            {"role": "assistant", "content": "Посчитал"},
        ]
        assert [item["text"] for item in body["notifications"]] == ["Оплата получена"]
        assert body["cart"]["session_id"] == SESSION
        assert [order["order_id"] for order in body["orders"]] == ["ord-ui-1"]
        assert body["change_requests"] == []
        # peek не дренит: агентный цикл по-прежнему увидит уведомление.
        assert SqliteDialogStore(app.state.conn).peek_notifications(SESSION)


async def test_session_state_rejects_rop_and_missing(tmp_path: Path) -> None:
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        rop = await client.get(f"/api/sessions/{ROP_SESSION}/state")
        assert rop.status_code == 409
        missing = await client.get("/api/sessions/нет-такой/state")
        assert missing.status_code == 404


async def test_session_state_change_requests_are_whitelisted(
    tmp_path: Path,
) -> None:
    """Клиент видит заявку в урезанном виде: без решений и денежных id."""
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        _seed_session_state(app)
        SqliteChangeRequestAdapter(app.state.conn).create(
            ChangeRequest(
                request_id="req-ui-1",
                order_id="ord-ui-1",
                session_id=SESSION,
                kind="modify",
                status="pending_approval",
                reason="клиент просит меньше",
                old_total_rub=1200.0,
                new_total_rub=900.0,
                delta_rub=-300.0,
                resolution_type="refund",
                yookassa_refund_id="refund-internal",
                extra_payment_id="extra-internal",
                extra_confirmation_url="https://demo.example/pay/extra",
                extra_payment_status="pending",
                decided_by="внутренний менеджер",
                manager_note="внутренняя заметка",
                last_error="внутренняя ошибка",
                created_at="2026-11-20T00:00:00+00:00",
                updated_at="2026-11-20T00:00:00+00:00",
            )
        )

        response = await client.get(f"/api/sessions/{SESSION}/state")
        assert response.status_code == 200
        requests = response.json()["change_requests"]
        assert requests == [
            {
                "request_id": "req-ui-1",
                "order_id": "ord-ui-1",
                "kind": "modify",
                "status": "pending_approval",
                "delta_rub": -300.0,
                "new_total_rub": 900.0,
                "created_at": "2026-11-20T00:00:00+00:00",
                "extra_confirmation_url": "https://demo.example/pay/extra",
                "extra_payment_status": "pending",
            }
        ]
        # Внутренние поля наружу не уходят.
        leaked = {
            "session_id",
            "reason",
            "old_items",
            "proposed_items",
            "old_total_rub",
            "resolution_type",
            "yookassa_refund_id",
            "extra_payment_id",
            "decided_by",
            "manager_note",
            "last_error",
            "updated_at",
        }
        assert leaked.isdisjoint(requests[0])


async def test_session_state_change_requests_are_session_scoped(
    tmp_path: Path,
) -> None:
    """`/state` отдаёт заявки только своей сессии; SQL-фильтр не тянет чужие."""
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        _seed_session_state(app)
        SqliteDialogStore(app.state.conn).ensure_session("s-other")
        adapter = SqliteChangeRequestAdapter(app.state.conn)
        for request_id, session_id in (
            ("req-own", SESSION),
            ("req-foreign", "s-other"),
        ):
            adapter.create(
                ChangeRequest(
                    request_id=request_id,
                    order_id="ord-ui-1",
                    session_id=session_id,
                    kind="modify",
                    status="pending_approval",
                    created_at="2026-11-20T00:00:00+00:00",
                    updated_at="2026-11-20T00:00:00+00:00",
                )
            )

        assert [
            item.request_id
            for item in adapter.list_for_session(session_id=SESSION)
        ] == ["req-own"]
        assert len(adapter.list_for_session()) == 2

        response = await client.get(f"/api/sessions/{SESSION}/state")
        assert response.status_code == 200
        assert [
            item["request_id"] for item in response.json()["change_requests"]
        ] == ["req-own"]


# --- контакт через API ----------------------------------------------------


async def test_patch_contact_success_and_validation(tmp_path: Path) -> None:
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        SqliteDialogStore(app.state.conn).ensure_session(SESSION)

        # Имя отдельно, затем связь: незаданное поле сохраняется.
        first = await client.patch(
            f"/api/sessions/{SESSION}/contact", json={"client_name": "  Иван  "}
        )
        assert first.status_code == 200
        assert first.json()["client_name"] == "Иван"
        assert first.json()["client_contact"] == ""

        second = await client.patch(
            f"/api/sessions/{SESSION}/contact",
            json={"client_contact": " +7 900 000-00-02 "},
        )
        assert second.json() == {
            "session_id": SESSION,
            "client_name": "Иван",
            "client_contact": "+7 900 000-00-02",
        }

        # Пустая строка очищает поле.
        cleared = await client.patch(
            f"/api/sessions/{SESSION}/contact", json={"client_contact": ""}
        )
        assert cleared.json()["client_contact"] == ""
        assert cleared.json()["client_name"] == "Иван"

        # Оба поля отсутствуют — 400.
        empty = await client.patch(f"/api/sessions/{SESSION}/contact", json={})
        assert empty.status_code == 400

        # Слишком длинное значение — 400.
        too_long = await client.patch(
            f"/api/sessions/{SESSION}/contact", json={"client_name": "я" * 101}
        )
        assert too_long.status_code == 400


async def test_patch_contact_rop_and_missing(tmp_path: Path) -> None:
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        rop = await client.patch(
            f"/api/sessions/{ROP_SESSION}/contact", json={"client_name": "x"}
        )
        assert rop.status_code == 409
        missing = await client.patch(
            "/api/sessions/нет-такой/contact", json={"client_name": "x"}
        )
        assert missing.status_code == 404


# --- дедлайн тика ---------------------------------------------------------


def _pending_order(conn: sqlite3.Connection) -> Order:
    SqliteDialogStore(conn).ensure_session(SESSION)
    order = Order(
        order_id="ord-slow-1",
        session_id=SESSION,
        status="pending_payment",
        total_rub=900.0,
        yookassa_payment_id="pay-slow-1",
        confirmation_url="https://demo.example/pay/slow",
        payment_status="pending",
        created_at="2026-11-20T00:00:00+00:00",
        updated_at="2026-11-20T00:00:00+00:00",
    )
    SqliteOrderAdapter(conn).create_order(order)
    return order


async def test_tick_deadline_stops_slow_poll(
    tmp_path: Path, catalog: Catalog
) -> None:
    """Лежащий транспорт не вешает тик: дедлайн пишет ошибку, тик завершается.

    Это unit-тест с transport-заглушкой httpx (медленный обработчик), а не
    мок платёжного пути: статус платежа по-прежнему берётся только из ответа.
    """
    conn = connect(tmp_path / "data" / "app.db")
    try:
        init_schema(conn)
        reset_and_seed(conn, catalog, load_kb_articles(CONFIG_DIR / "kb.json"))
        _pending_order(conn)

        async def slow_handler(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(5.0)
            raise AssertionError("медленный транспорт не должен отвечать")

        settings = _settings(tmp_path)
        mcp = YooKassaMcpClient(
            settings, conn, transport=httpx.MockTransport(slow_handler)
        )
        carts = CartService(conn, catalog, mcp=mcp)
        hitl = HitlService(conn, catalog, carts, mcp, None)
        worker = AutonomyWorker(
            conn,
            carts,
            mcp,
            None,
            SqliteReminderAdapter(conn),
            SqliteDigestAdapter(conn),
            hitl,
            reminder_after_minutes=30.0,
            poll_interval_s=0.01,
            tick_timeout_s=0.05,
        )
        try:
            report = await worker.run_tick(force_reminders=True)
        finally:
            await mcp.aclose()

        assert report["timed_out"] is True
        # Заказ, до которого не дошёл поллинг, не считается обработанным.
        assert report["polled"] == 0
        assert {"order_id": None, "error": "тик превысил дедлайн 0.05 с"} in report[
            "poll_errors"
        ]
        # Дедлайн не отменяет напоминания и сводку.
        assert report["reminders_sent"] == ["ord-slow-1"]
        assert report["digest_id"] is not None
        # Заказ не получил фальшивый статус оплаты.
        order = SqliteOrderAdapter(conn).get_order("ord-slow-1")
        assert order is not None
        assert order.status == "pending_payment"
    finally:
        conn.close()


# --- контакт в аналитике и сводке ----------------------------------------


def test_night_seed_contact_in_unpaid_and_summary(
    tmp_path: Path, catalog: Catalog
) -> None:
    conn = connect(tmp_path / "data" / "app.db")
    try:
        init_schema(conn)
        build_night_seed(conn, catalog, load_kb_articles(CONFIG_DIR / "kb.json"))
        unpaid = analytics.unpaid_orders(conn)
        assert len(unpaid) == 1
        assert unpaid[0]["client_name"] == "Иван"
        assert unpaid[0]["client_contact"] == "+7 900 000-00-02"

        text = summary_text({"unpaid": unpaid})
        assert "Иван" in text
        assert "+7 900 000-00-02" in text
    finally:
        conn.close()


# --- origins и статика ----------------------------------------------------


def test_allowed_origins_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_POLZA_API_KEY", "k")
    monkeypatch.setenv("YOOKASSA_MCP_TOKEN", "t")
    monkeypatch.setenv("APP_ALLOWED_ORIGINS", "http://a.test, http://b.test")
    active = load_settings(tmp_path / "missing.env")
    assert active.allowed_origins == ["http://a.test", "http://b.test"]

    monkeypatch.delenv("APP_ALLOWED_ORIGINS")
    default = load_settings(tmp_path / "missing.env")
    assert "http://localhost:8080" in default.allowed_origins
    assert "http://127.0.0.1:8080" in default.allowed_origins


async def test_cors_uses_settings_origins(tmp_path: Path) -> None:
    app = _app(_settings(tmp_path, allowed_origins=["http://custom.test"]))
    async for client in _client(app):
        response = await client.options(
            "/api/chat",
            headers={
                "Origin": "http://custom.test",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert response.headers.get("access-control-allow-origin") == "http://custom.test"


async def test_static_routes_and_demo_redirect(tmp_path: Path) -> None:
    static_dir = tmp_path / "static"
    demo_dir = tmp_path / "demo_site"
    static_dir.mkdir()
    demo_dir.mkdir()
    (static_dir / "widget.js").write_text("// widget", encoding="utf-8")
    (demo_dir / "index.html").write_text("<html>demo</html>", encoding="utf-8")

    app = _app(_settings(tmp_path))
    async for client in _client(app):
        widget = await client.get("/widget.js")
        assert widget.status_code == 200
        assert widget.headers["content-type"].startswith("application/javascript")
        assert widget.headers["cache-control"] == "no-store"

        # Без слеша — редирект: относительные site.css/site.js иначе резолвятся в корень.
        demo = await client.get("/demo", follow_redirects=False)
        assert demo.status_code == 307
        assert demo.headers["location"] == "/demo/"
        demo_index = await client.get("/demo/")
        assert demo_index.status_code == 200
        assert "demo" in demo_index.text

        # Файла нет — 404, а не падение при старте.
        assert (await client.get("/rop")).status_code == 404
        assert (await client.get("/widget.css")).status_code == 404

        root = await client.get("/", follow_redirects=False)
        assert root.status_code == 307
        assert root.headers["location"] == "/demo/"


async def test_favicon_routes(tmp_path: Path) -> None:
    """Иконки сайта отдаются из static с правильным типом, отсутствие — 404."""
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "favicon.ico").write_bytes(b"ico")
    (static_dir / "apple-touch-icon.png").write_bytes(b"png")

    app = _app(_settings(tmp_path))
    async for client in _client(app):
        ico = await client.get("/favicon.ico")
        assert ico.status_code == 200
        assert ico.headers["content-type"].startswith("image/x-icon")

        touch = await client.get("/apple-touch-icon.png")
        assert touch.status_code == 200
        assert touch.headers["content-type"] == "image/png"

    missing = tmp_path / "empty-static"
    missing.mkdir()
    app = _app(_settings(tmp_path, static_dir=missing))
    async for client in _client(app):
        assert (await client.get("/favicon.ico")).status_code == 404


# --- мультитенантные роуты корзины и резервы ------------------------------


async def test_patch_cart_uses_session_tenant(tmp_path: Path) -> None:
    """PATCH корзины сессии `tiles` считается по каталогу плитки (200), не lumber."""
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        dialog = SqliteDialogStore(app.state.conn)
        dialog.ensure_session("s-tiles", tenant_id="tiles")

        response = await client.patch(
            "/api/sessions/s-tiles/cart", json={"changes": {"payment_mode": "deposit"}}
        )
        assert response.status_code == 200, response.text
        saved = SqliteOrderAdapter(app.state.conn).get_cart("s-tiles")
        assert saved is not None
        assert saved.payment_mode == "deposit"


async def test_delivery_zone_validated_against_session_tenant(tmp_path: Path) -> None:
    """Зона `lenobl` есть у плитки, но не у пиломатериалов: чужая зона — 400."""
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        dialog = SqliteDialogStore(app.state.conn)
        dialog.ensure_session("s-tiles-zone", tenant_id="tiles")
        dialog.ensure_session("s-lumber-zone", tenant_id="lumber")

        ok = await client.patch(
            "/api/sessions/s-tiles-zone/cart",
            json={"changes": {"delivery_mode": "delivery", "delivery_zone": "lenobl"}},
        )
        assert ok.status_code == 200, ok.text
        saved = SqliteOrderAdapter(app.state.conn).get_cart("s-tiles-zone")
        assert saved is not None
        assert saved.delivery_zone == "lenobl"

        bad = await client.patch(
            "/api/sessions/s-lumber-zone/cart",
            json={"changes": {"delivery_mode": "delivery", "delivery_zone": "lenobl"}},
        )
        assert bad.status_code == 400


async def test_catalog_stock_pieces_subtracts_reservations(tmp_path: Path) -> None:
    """/api/catalog отдаёт доступный остаток минус свежие активные резервы."""
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        reservations = SqliteReservationAdapter(app.state.conn)
        reservations.reserve(
            "o-tiles",
            "s-tiles-stock",
            [("TILE-600-600", 600, 5)],
            "2999-01-01T00:00:00+00:00",
            SqliteInventoryAdapter(app.state.conn),
        )

        response = await client.get("/api/catalog", params={"tenant": "tiles"})

        assert response.status_code == 200
        tile = next(
            item for item in response.json()["lumber"] if item["sku"] == "TILE-600-600"
        )
        # Сид 30 шт, зарезервировано 5 → доступно 25.
        assert tile["stock_pieces"] == 25


class _SlowMs:
    """МойСклад-заглушка: отвечает медленнее дедлайна эндпоинта."""

    async def health_check(self) -> bool:
        await asyncio.sleep(0.2)
        return True

    async def list_recent_orders(self, limit: int = 5) -> list[dict[str, Any]]:
        return []


async def test_moysklad_status_timeout_is_honest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Таймаут МойСклад отдаёт healthy=false с текстом ошибки и HTTP 200."""
    monkeypatch.setattr("app.main.MOYSKLAD_STATUS_TIMEOUT_S", 0.01)
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        app.state.ms = _SlowMs()
        response = await client.get("/api/moysklad/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["configured"] is True
    assert payload["healthy"] is False
    assert payload["error"]


async def test_demo_images_served_and_traversal_blocked(tmp_path: Path) -> None:
    """Картинки витрины раздаются по имени; слэш/`..` в имени — 404."""
    images = tmp_path / "demo_site" / "images"
    images.mkdir(parents=True)
    (images / "ok.jpg").write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")

    app = _app(_settings(tmp_path))
    async for client in _client(app):
        served = await client.get("/demo/images/ok.jpg")
        assert served.status_code == 200
        assert served.headers["content-type"].startswith("image/jpeg")

        assert (await client.get("/demo/images/missing.jpg")).status_code == 404
        assert (await client.get("/demo/images/.hidden.jpg")).status_code == 404
        traversal = await client.get("/demo/images/..%2Fapp.db")
        assert traversal.status_code == 404


# --- финальная полировка UI (демо-стенд) ----------------------------------


def _repo_settings(tmp_path: Path) -> Settings:
    """Настройки с реальными каталогами статики и витрины из репозитория."""
    return _settings(
        tmp_path,
        static_dir=REPO_ROOT / "app" / "static",
        demo_site_dir=REPO_ROOT / "demo_site",
    )


async def test_demo_catalog_images_served(tmp_path: Path) -> None:
    """Фото каталога отдаются с image/jpeg; traversal и отсутствие — 404."""
    app = _app(_repo_settings(tmp_path))
    async for client in _client(app):
        served = await client.get("/demo/images/01-lumber-deck.jpg")
        assert served.status_code == 200
        assert served.headers["content-type"].startswith("image/jpeg")

        traversal = await client.get("/demo/images/..%2Fapp.db")
        assert traversal.status_code == 404
        assert (await client.get("/demo/images/nope.jpg")).status_code == 404


async def test_demo_page_has_stand_bar_and_branding(tmp_path: Path) -> None:
    """Витрина: чёрная полоса с единственным переключателем, бренд, часы."""
    app = _app(_repo_settings(tmp_path))
    async for client in _client(app):
        response = await client.get("/demo/")
        assert response.status_code == 200
        html = response.text
        assert "stand-bar" in html
        assert "stand-tenant-switch" in html
        assert "Овернайт" in html
        # Старый переключатель в шапке убран, фиктивное время — тоже.
        assert "site-tenant-switch" not in html
        assert "23:40" not in html


async def test_widget_page_has_no_switch_and_has_escalation(
    tmp_path: Path,
) -> None:
    """Виджет: нет внутреннего переключателя, есть кнопка эскалации."""
    app = _app(_repo_settings(tmp_path))
    async for client in _client(app):
        response = await client.get("/widget")
        assert response.status_code == 200
        html = response.text
        assert 'id="tenant-switch"' not in html
        assert "tenant-bar" not in html
        assert "escalate-btn" in html
        assert "Овернайт" in html


async def test_rop_page_has_stand_bar_and_escalations(tmp_path: Path) -> None:
    """Панель: чёрная полоса с переключателем магазинов и вкладка «Эскалации»."""
    app = _app(_repo_settings(tmp_path))
    async for client in _client(app):
        response = await client.get("/rop")
        assert response.status_code == 200
        html = response.text
        assert "stand-bar" in html
        assert "stand-tenant-switch" in html
        assert "Эскалации" in html
        assert "Овернайт" in html

# --- tenant-scoped панель /rop --------------------------------------------


async def test_rop_dashboard_isolates_tenants(tmp_path: Path) -> None:
    """Дашборд магазина не показывает заявки/сессии/воронку соседнего домена."""
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        reset = await client.post("/api/demo/reset", params={"seed_night": "true"})
        assert reset.status_code == 200

        lumber = await client.get("/api/rop/dashboard", params={"tenant": "lumber"})
        tiles = await client.get("/api/rop/dashboard", params={"tenant": "tiles"})
        both = await client.get("/api/rop/dashboard")

    assert lumber.status_code == 200
    assert tiles.status_code == 200
    lumber_body = lumber.json()
    tiles_body = tiles.json()
    assert {
        item["order_id"] for item in lumber_body["pending_hitl"]
    } == {"demo-order-paid-0001"}
    assert {
        item["order_id"] for item in tiles_body["pending_hitl"]
    } == {"demo-tiles-paid-0001"}
    assert lumber_body["escalations"] == []
    assert len(tiles_body["escalations"]) == 1
    assert tiles_body["escalations"][0]["tenant_id"] == "tiles"
    # Без tenant — прежнее поведение: данные обоих магазинов вместе.
    assert {
        item["order_id"] for item in both.json()["pending_hitl"]
    } == {"demo-order-paid-0001", "demo-tiles-paid-0001"}

    lumber_request = lumber_body["pending_hitl"][0]
    assert lumber_request["client_name"] == "Иван Петров"
    assert lumber_request["client_contact"] == "+7 900 000-00-01"
    assert lumber_request["paid_rub"] > 0
    assert lumber_request["order_total_rub"] > lumber_request["paid_rub"]


async def test_rop_sessions_isolates_tenants(tmp_path: Path) -> None:
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        await client.post("/api/demo/reset", params={"seed_night": "true"})
        lumber = await client.get("/api/rop/sessions", params={"tenant": "lumber"})
        tiles = await client.get("/api/rop/sessions", params={"tenant": "tiles"})
        both = await client.get("/api/rop/sessions")

    lumber_rows = lumber.json()
    tiles_rows = tiles.json()
    assert len(lumber_rows) == 4
    assert all(row["tenant_id"] == "lumber" for row in lumber_rows)
    assert len(tiles_rows) == 2
    assert all(row["tenant_id"] == "tiles" for row in tiles_rows)
    assert len(both.json()) == 6
    # Заказы сессии: у сессий с заказом ненулевой счётчик и суммы.
    counted = [row for row in lumber_rows if row["orders_count"] > 0]
    assert len(counted) == 2
    assert all(row["orders_total_rub"] > 0 for row in counted)
    paid = [row for row in counted if row["orders_paid_rub"] > 0]
    assert len(paid) == 1
    assert paid[0]["orders_paid_rub"] > 0


async def test_rop_escalations_isolates_tenants(tmp_path: Path) -> None:
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        await client.post("/api/demo/reset", params={"seed_night": "true"})
        lumber = await client.get("/api/rop/escalations", params={"tenant": "lumber"})
        tiles = await client.get("/api/rop/escalations", params={"tenant": "tiles"})

    assert lumber.json()["items"] == []
    tiles_items = tiles.json()["items"]
    assert len(tiles_items) == 1
    assert tiles_items[0]["tenant_id"] == "tiles"


async def test_moysklad_status_isolates_tenants(tmp_path: Path) -> None:
    """Счётчики МойСклад и активные резервы фильтруются по магазину."""
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        await client.post("/api/demo/reset", params={"seed_night": "true"})
        lumber = await client.get("/api/moysklad/status", params={"tenant": "lumber"})
        tiles = await client.get("/api/moysklad/status", params={"tenant": "tiles"})
        unknown = await client.get("/api/moysklad/status", params={"tenant": "nope"})

    assert lumber.status_code == 200
    assert tiles.status_code == 200
    assert unknown.status_code == 400
    assert "неизвестный тенант" in unknown.json()["detail"]
    # Резервы обоих магазинов не смешиваются, а аккаунт честно помечен общим.
    assert tiles.json()["active_reservations"] == 1
    assert lumber.json()["active_reservations"] > tiles.json()["active_reservations"]
    assert tiles.json()["shared_account"] is True
    # Синтетические демо-заказы не считаются «не отправленными на склад»:
    # их платёжные id в МойСклад не уходят по замыслу, а склад настроен.
    assert lumber.json()["orders"]["not_configured"] == 0
    assert tiles.json()["orders"]["not_configured"] == 0


async def test_tenant_endpoints_reject_unknown_tenant(tmp_path: Path) -> None:
    """Неизвестный tenant → 400 на всех tenant-scoped маршрутах."""
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        unknown = {"tenant": "nope"}
        dashboard = await client.get("/api/rop/dashboard", params=unknown)
        sessions = await client.get("/api/rop/sessions", params=unknown)
        escalations = await client.get("/api/rop/escalations", params=unknown)
        hitl = await client.get("/api/hitl/requests", params=unknown)
        chat = await client.post(
            "/api/rop/chat", json={"message": "Привет", "tenant": "nope"}
        )

    for response in (dashboard, sessions, escalations, hitl, chat):
        assert response.status_code == 400
        assert "неизвестный тенант" in response.json()["detail"]


async def test_rop_chat_uses_tenant_agent(tmp_path: Path) -> None:
    """Чат с tenant=tiles идёт через агента этого магазина."""
    from types import SimpleNamespace

    class FakeAgent:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        async def chat(self, session_id: str, message: str) -> Any:
            self.calls.append((session_id, message))
            return SimpleNamespace(
                content="ответ магазина tiles",
                steps=[],
                degraded=False,
                tool_trace=[],
            )

    app = _app(_settings(tmp_path))
    async for client in _client(app):
        fake = FakeAgent()
        app.state.rop_agents["tiles"] = fake
        response = await client.post(
            "/api/rop/chat",
            json={"message": "Сколько заказов?", "tenant": "tiles"},
        )

    assert response.status_code == 200
    assert response.json()["content"] == "ответ магазина tiles"
    assert len(fake.calls) == 1
    assert fake.calls[0][1] == "Сколько заказов?"


async def test_demo_reset_night_seeds_both_tenants(tmp_path: Path) -> None:
    """Ночной сброс создаёт синтетику обоих магазинов; платежи — с demo-."""
    app = _app(_settings(tmp_path))
    async for client in _client(app):
        reset = await client.post("/api/demo/reset", params={"seed_night": "true"})
        assert reset.status_code == 200
        conn = app.state.conn
        for tenant_id in ("lumber", "tiles"):
            rows = conn.execute(
                "SELECT yookassa_payment_id FROM orders WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchall()
            assert rows
            assert all(str(row[0]).startswith("demo-") for row in rows)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM escalations WHERE tenant_id = 'tiles'"
            ).fetchone()[0]
            == 1
        )


def test_escalation_unique_index_migrates_with_tenant(tmp_path: Path) -> None:
    """Старый индекс без tenant пересоздаётся; миграция идемпотентна."""
    connection = connect(tmp_path / "data" / "app.db")
    try:
        init_schema(connection)
        # Имитируем прежнюю базу: уникальность только по сессии и причине.
        connection.execute("DROP INDEX idx_escalations_open_unique")
        connection.execute(
            "CREATE UNIQUE INDEX idx_escalations_open_unique "
            "ON escalations(session_id, reason) WHERE status = 'open'"
        )
        connection.execute(
            "INSERT INTO escalations (escalation_id, tenant_id, session_id, reason, "
            "status, created_at) VALUES ('e-lumber', 'lumber', 's1', 'r1', "
            "'open', '2026-01-01T00:00:00+00:00')"
        )
        connection.commit()

        init_schema(connection)
        # После миграции та же причина у другого магазина — отдельная заявка.
        connection.execute(
            "INSERT INTO escalations (escalation_id, tenant_id, session_id, reason, "
            "status, created_at) VALUES ('e-tiles', 'tiles', 's1', 'r1', "
            "'open', '2026-01-01T00:00:00+00:00')"
        )
        connection.commit()
        assert (
            connection.execute("SELECT COUNT(*) FROM escalations").fetchone()[0] == 2
        )

        # Повторная миграция не рушится и не теряет строки.
        init_schema(connection)
        info = {
            row["name"]
            for row in connection.execute(
                "PRAGMA index_info(idx_escalations_open_unique)"
            )
        }
        assert info == {"tenant_id", "session_id", "reason"}
        assert (
            connection.execute("SELECT COUNT(*) FROM escalations").fetchone()[0] == 2
        )
    finally:
        connection.close()
