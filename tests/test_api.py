"""API-тесты HTTP-слоя: механика эндпоинтов, коды ошибок и журнал вызовов.

LLM и MCP подменяются `httpx.MockTransport` со скриптованными ответами —
проверяется только механика API и маппинг ошибок. Живой путь (реальный
Polza + реальный MCP → confirmation_url) покрыт `tests/test_live_e2e.py`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.catalog import Catalog
from app.config import Settings
from app.db import utc_now_iso
from app.main import create_app
from app.ports import Order, SqliteDialogStore, SqliteOrderAdapter

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
POLZA_KEY = "test-polza-key-secret"
MCP_TOKEN = "test-mcp-token-secret"
PRIMARY = "qwen/qwen3.6-35b-a3b"
SESSION = "s-api"
ADMIN_KEY = "test-admin-key-secret"
ADMIN_HEADERS = {"X-Admin-Key": ADMIN_KEY}


# --- скриптованные ответы внешних сервисов --------------------------------


def _completion(
    content: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Ответ OpenAI-compatible /chat/completions."""
    message: dict[str, Any] = {"content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "choices": [{"message": message}],
        "usage": {"cost_rub": 0.01},
        "model": PRIMARY,
    }


def _tool_call(name: str, arguments: dict[str, Any], call_id: str = "call-1") -> dict[str, Any]:
    """Один tool_call в формате OpenAI."""
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _rpc_ok(result: dict[str, Any]) -> httpx.Response:
    """Успешный JSON-RPC-ответ."""
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


def _tool_ok(structured: dict[str, Any]) -> httpx.Response:
    """Успешный ответ tools/call со structuredContent."""
    return _rpc_ok(
        {
            "content": [{"type": "text", "text": json.dumps(structured)}],
            "isError": False,
            "structuredContent": structured,
        }
    )


def _payment_payload(payment_id: str = "pay-1", value: str = "10.00") -> dict[str, Any]:
    """Платёж ЮKassa в формате MCP."""
    return {
        "id": payment_id,
        "status": "pending",
        "amount": {"value": value, "currency": "RUB"},
        "confirmation_url": f"https://yoomoney.ru/checkout/{payment_id}",
        "description": "Заказ",
        "created_at": "2026-01-15T10:00:00Z",
    }


def _mcp_method(request: httpx.Request) -> str:
    """Метод JSON-RPC из тела запроса MCP."""
    return str(json.loads(request.content).get("method", ""))


def _mcp_handler(request: httpx.Request) -> httpx.Response:
    """MCP-сервер: initialize, notifications и create_payment."""
    method = _mcp_method(request)
    if method == "initialize":
        return _rpc_ok({"protocolVersion": "2025-03-26", "capabilities": {}})
    if method == "notifications/initialized":
        return httpx.Response(202)
    if method == "tools/call":
        return _tool_ok(_payment_payload())
    raise AssertionError(method)


def _llm_handler(script: list[dict[str, Any]]) -> Callable[[httpx.Request], httpx.Response]:
    """LLM-сервер, отдающий ответы из скрипта по порядку."""
    remaining = list(script)

    def handler(request: httpx.Request) -> httpx.Response:
        if not remaining:
            raise AssertionError("LLM вызван больше раз, чем задано в скрипте")
        return httpx.Response(200, json=remaining.pop(0))

    return handler


# --- фикстуры -------------------------------------------------------------


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    """Тестовые настройки: секреты-заглушки и временная БД."""
    return Settings(
        polza_api_key=POLZA_KEY,
        polza_base_url="https://polza.test/api/v1",
        llm_primary_model=PRIMARY,
        llm_fallback_model="deepseek/deepseek-v3.2",
        yookassa_mcp_token=MCP_TOKEN,
        yookassa_mcp_url="https://mcp.test",
        yookassa_shop_id="123456",
        yookassa_api_secret="test-rest-secret",
        yookassa_api_base_url="https://api.test/v3",
        autonomy_enabled=False,
        admin_api_key=ADMIN_KEY,
        db_path=tmp_path / "data" / "app.db",
        catalog_path=CONFIG_DIR / "catalog.json",
        kb_path=CONFIG_DIR / "kb.json",
    )


def _rest_handler(request: httpx.Request) -> httpx.Response:
    """REST API ЮKassa: возврат и история возвратов."""
    if request.method == "POST" and request.url.path.endswith("/refunds"):
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "id": "ref-1",
                "payment_id": body["payment_id"],
                "status": "succeeded",
                "amount": body["amount"],
                "created_at": "2026-01-15T10:00:00Z",
                "description": body.get("description", ""),
            },
        )
    if request.method == "GET" and request.url.path.endswith("/refunds"):
        return httpx.Response(200, json={"items": [{"id": "ref-1"}], "next_cursor": None})
    raise AssertionError(f"{request.method} {request.url}")


def _make_app(
    settings: Settings,
    llm_script: list[dict[str, Any]] | None = None,
    mcp_handler: Callable[[httpx.Request], httpx.Response] = _mcp_handler,
    rest_handler: Callable[[httpx.Request], httpx.Response] = _rest_handler,
) -> FastAPI:
    """Приложение с моками транспортов; LLM по умолчанию отвечает текстом."""
    script = llm_script if llm_script is not None else [_completion("Здравствуйте!")]
    return create_app(
        settings,
        mcp_transport=httpx.MockTransport(mcp_handler),
        llm_transport=httpx.MockTransport(_llm_handler(script)),
        rest_transport=httpx.MockTransport(rest_handler),
    )


async def _client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """Клиент поверх ASGI с поднятым lifespan приложения.

    По умолчанию несёт заголовок администратора: большинство тестов ходят в
    управляющие эндпоинты, а негативные кейсы переопределяют заголовок явно.
    """
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=ADMIN_HEADERS
        ) as client:
            yield client


@pytest.fixture()
async def client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    """Клиент приложения с дефолтным скриптом LLM."""
    async for value in _client(_make_app(settings)):
        yield value


def _conn(app: FastAPI) -> sqlite3.Connection:
    """Соединение приложения для проверок SQL."""
    conn: sqlite3.Connection = app.state.conn
    return conn


# --- тесты ----------------------------------------------------------------


async def test_health_ok(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_demo_reset_seeds_inventory(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        conn = _conn(app)
        conn.execute("UPDATE inventory SET stock_qty = 0")
        conn.commit()

        response = await client.post("/api/demo/reset")

        assert response.status_code == 200
        assert response.json() == {"status": "ok", "seeded_sessions": []}
        row = conn.execute(
            "SELECT stock_qty FROM inventory WHERE sku = ? AND length_mm = ?",
            ("DECK-45-140", 6000),
        ).fetchone()
        assert row is not None
        assert int(row["stock_qty"]) == 2
        planed = conn.execute(
            "SELECT stock_qty FROM inventory WHERE sku = ? AND length_mm = ?",
            ("PLANED-20-90", 3000),
        ).fetchone()
        assert planed is not None
        assert int(planed["stock_qty"]) == 0


async def test_empty_cart_snapshot(client: httpx.AsyncClient) -> None:
    response = await client.get(f"/api/sessions/{SESSION}/cart")
    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["total_rub"] == 0
    assert body["session_id"] == SESSION


async def test_patch_cart_recalculates_line_and_total(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        carts = app.state.cart_service
        carts.update_cart(SESSION, sku="DECK-45-140", length_m=4.0, width_m=3.0)
        before = (await client.get(f"/api/sessions/{SESSION}/cart")).json()
        assert before["items"][0]["pieces"] == 24

        response = await client.patch(
            f"/api/sessions/{SESSION}/cart",
            json={"changes": {"items": [{"sku": "DECK-45-140", "pieces": 10}]}},
        )

        assert response.status_code == 200
        body = response.json()
        assert body["items"][0]["pieces"] == 10
        assert body["items"][0]["line"]["quantity"] == 10
        assert body["total_rub"] < before["total_rub"]
        assert body["total_rub"] == pytest.approx(body["items"][0]["line"]["amount"])


async def test_patch_cart_unknown_sku_is_400(client: httpx.AsyncClient) -> None:
    response = await client.patch(
        f"/api/sessions/{SESSION}/cart",
        json={"changes": {"items": [{"sku": "NOPE-1", "pieces": 1}]}},
    )
    assert response.status_code == 400
    assert "NOPE-1" in response.json()["detail"]


async def test_patch_cart_gap_without_reason_is_400(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        app.state.cart_service.update_cart(SESSION, sku="DECK-45-140", length_m=4.0, width_m=3.0)
        response = await client.patch(
            f"/api/sessions/{SESSION}/cart", json={"changes": {"gap_mm": 8.0}}
        )
        assert response.status_code == 400
        assert "client_reason" in response.json()["detail"]


@pytest.mark.parametrize(
    "changes",
    [
        {"waste": 1.5},
        {"gap_mm": -5},
        {"orientation": "diag"},
        {"lengths_mm": "4000"},
        {"gap_mm": "abc"},
        {"items": [{"sku": "DECK-45-140", "pieces": 0}]},
        {"items": [{"sku": "DECK-45-140", "pieces": "abc"}]},
    ],
)
async def test_patch_cart_bad_changes_are_400_and_cart_intact(
    settings: Settings, changes: dict[str, Any]
) -> None:
    """Регрессия M1b/M1c: мусор в PATCH — 400, корзина не изменена, GET жив."""
    app = _make_app(settings)
    async for client in _client(app):
        app.state.cart_service.update_cart(SESSION, sku="DECK-45-140", length_m=4.0, width_m=3.0)
        before = (await client.get(f"/api/sessions/{SESSION}/cart")).json()

        response = await client.patch(
            f"/api/sessions/{SESSION}/cart", json={"changes": changes}
        )

        assert response.status_code == 400
        after = await client.get(f"/api/sessions/{SESSION}/cart")
        assert after.status_code == 200
        assert after.json() == before


async def test_patch_cart_recalculates_bound_service(settings: Settings) -> None:
    """Регрессия M1a: PATCH доски пересчитывает привязанную услугу."""
    app = _make_app(settings)
    async for client in _client(app):
        carts = app.state.cart_service
        carts.update_cart(SESSION, sku="DECK-45-140", length_m=4.0, width_m=3.0)
        carts.update_cart(
            SESSION, sku="DECK-45-140", pieces=24, length_mm=4000, services=["PAINT"]
        )

        response = await client.patch(
            f"/api/sessions/{SESSION}/cart",
            json={"changes": {"items": [{"sku": "DECK-45-140", "pieces": 10}]}},
        )

        assert response.status_code == 200
        body = response.json()
        paint = next(item for item in body["items"] if item["sku"] == "PAINT")
        assert paint["pieces"] == 10
        assert paint["line"]["amount"] == pytest.approx(560.0)


async def test_chat_returns_content_and_trace(settings: Settings) -> None:
    script = [
        _completion(
            tool_calls=[
                _tool_call(
                    "calculate_coverage",
                    {"sku": "DECK-45-140", "length_m": 4.0, "width_m": 3.0},
                )
            ]
        ),
        _completion("Для террасы 4×3 м нужно 24 доски 4 м."),
    ]
    app = _make_app(settings, llm_script=script)
    async for client in _client(app):
        response = await client.post(
            "/api/chat", json={"message": "Терраса 4×3 м, доска палубная 45×140"}
        )

        assert response.status_code == 200
        body = response.json()
        assert body["session_id"]
        assert body["content"] == "Для террасы 4×3 м нужно 24 доски 4 м."
        assert body["degraded"] is False
        assert body["steps"] == 2
        assert [entry["tool"] for entry in body["tool_trace"]] == ["calculate_coverage"]
        assert body["tool_trace"][0]["result"]["total_pieces"] == 24


async def test_chat_continues_history_with_same_session(settings: Settings) -> None:
    script = [
        _completion("Первый ответ"),
        _completion("Второй ответ"),
    ]
    app = _make_app(settings, llm_script=script)
    async for client in _client(app):
        first = await client.post("/api/chat", json={"message": "Привет"})
        session_id = first.json()["session_id"]
        second = await client.post(
            "/api/chat", json={"session_id": session_id, "message": "Ещё вопрос"}
        )

        assert second.status_code == 200
        assert second.json()["session_id"] == session_id
        assert second.json()["content"] == "Второй ответ"
        rows = (
            _conn(app)
            .execute(
                "SELECT role, content FROM messages WHERE session_id = ? ORDER BY id",
                (session_id,),
            )
            .fetchall()
        )
        contents = [row["content"] for row in rows]
        assert contents == ["Привет", "Первый ответ", "Ещё вопрос", "Второй ответ"]


async def test_chat_captures_contact_before_masking(settings: Settings) -> None:
    """Телефон из чата сохраняется до маскирования и попадает в сессию.

    В LLM реплика уходит с `[PHONE_REDACTED]`, поэтому модель не может
    передать номер тулом: контакт перехватывается на входе эндпоинта.
    """
    script = [_completion("Первый ответ"), _completion("Контакт принят")]
    app = _make_app(settings, llm_script=script)
    async for client in _client(app):
        first = await client.post("/api/chat", json={"message": "Привет"})
        session_id = first.json()["session_id"]
        second = await client.post(
            "/api/chat",
            json={
                "session_id": session_id,
                "message": "Иван, телефон +7 916 555-12-34",
            },
        )

        assert second.status_code == 200
        row = (
            _conn(app)
            .execute(
                "SELECT client_contact FROM sessions WHERE session_id = ?",
                (session_id,),
            )
            .fetchone()
        )
        assert row["client_contact"] == "+79165551234"


async def test_chat_llm_not_allowed_hides_internals(settings: Settings) -> None:
    """Ответ 500 на отклонение по allowlist не раскрывает модель/провайдера."""
    payload = _completion("не должно дойти")
    payload["provider"] = "other"
    app = _make_app(settings, llm_script=[payload])
    async for client in _client(app):
        response = await client.post("/api/chat", json={"message": "Привет"})

        assert response.status_code == 500
        detail = response.json()["detail"]
        assert PRIMARY not in detail
        assert "qwen" not in detail
        assert "other" not in detail
        assert "yandex" not in detail
        # Детали остались в журнале внешних вызовов.
        logs = (await client.get("/api/logs/external")).json()
        llm_logs = [entry for entry in logs if entry["service"] == "llm"]
        assert llm_logs[0]["status"] == "error"


async def test_chat_empty_message_is_400(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/chat", json={"message": "   "})
    assert response.status_code == 400
    missing = await client.post("/api/chat", json={})
    assert missing.status_code == 400


async def test_get_order_404(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/orders/does-not-exist")
    assert response.status_code == 404


async def test_sync_payment_without_payment_id_is_400(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        conn = _conn(app)
        conn.execute(
            "INSERT INTO sessions (session_id, role, channel, created_at) VALUES (?, ?, ?, ?)",
            (SESSION, "client", "widget", utc_now_iso()),
        )
        conn.commit()
        now = utc_now_iso()
        SqliteOrderAdapter(conn).create_order(
            Order(
                order_id="order-no-payment",
                session_id=SESSION,
                status="created",
                total_rub=100.0,
                created_at=now,
                updated_at=now,
            )
        )

        response = await client.post("/api/orders/order-no-payment/sync-payment")

        assert response.status_code == 400
        assert "платежа" in response.json()["detail"]


async def test_external_logs_contain_llm_without_secrets(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        await client.post("/api/chat", json={"message": "Привет"})

        response = await client.get("/api/logs/external")

        assert response.status_code == 200
        logs = response.json()
        llm_logs = [entry for entry in logs if entry["service"] == "llm"]
        assert llm_logs
        dumped = json.dumps(llm_logs, ensure_ascii=False)
        assert POLZA_KEY not in dumped
        assert MCP_TOKEN not in dumped
        assert "token" not in llm_logs[0]["params"]


async def test_catalog_fixture_matches_seed() -> None:
    """Сид-кейс нехватки длины существует в каталоге (иначе reset бессмыслен)."""
    catalog = Catalog.load(CONFIG_DIR / "catalog.json")
    assert 6000 in catalog.lumber_by_sku("DECK-45-140").lengths_mm
    assert 3000 in catalog.lumber_by_sku("PLANED-20-90").lengths_mm


# --- HITL: заявки на изменение оплаченного заказа -------------------------

HITL_ORDER = "order-hitl-api"
HITL_PAYMENT = "pay-hitl-api"


def _seed_paid_order(app: FastAPI) -> None:
    """Оплаченный заказ сессии SESSION: доска 4×3 м + покраска."""
    carts = app.state.cart_service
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
    SqliteOrderAdapter(_conn(app)).create_order(
        Order(
            order_id=HITL_ORDER,
            session_id=SESSION,
            status="paid",
            total_rub=12144.0,
            paid_rub=12144.0,
            yookassa_payment_id=HITL_PAYMENT,
            payment_status="succeeded",
            items=[item.model_copy(deep=True) for item in state.items],
            created_at=now,
            updated_at=now,
        )
    )


async def _create_request(client: httpx.AsyncClient) -> str:
    """Создать заявку через сервис и вернуть её идентификатор."""
    hitl = client._transport.app.state.hitl  # type: ignore[attr-defined]
    request = await hitl.request_order_change(
        SESSION, HITL_ORDER, [{"sku": "DECK-45-140", "pieces": 10}], "меньше досок"
    )
    return str(request.request_id)


async def test_hitl_list_and_get_request(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        _seed_paid_order(app)
        request_id = await _create_request(client)

        listing = await client.get("/api/hitl/requests")
        assert listing.status_code == 200
        assert [item["request_id"] for item in listing.json()] == [request_id]
        pending = await client.get("/api/hitl/requests", params={"status": "pending_approval"})
        assert len(pending.json()) == 1
        empty = await client.get("/api/hitl/requests", params={"status": "executed"})
        assert empty.json() == []

        single = await client.get(f"/api/hitl/requests/{request_id}")
        assert single.status_code == 200
        assert single.json()["resolution_type"] == "refund"
        assert single.json()["delta_rub"] == pytest.approx(-7084.0)


async def test_hitl_requests_include_client_and_payment(settings: Settings) -> None:
    """Заявка несёт клиента из сессии и оплату из заказа."""
    app = _make_app(settings)
    async for client in _client(app):
        _seed_paid_order(app)
        conn = _conn(app)
        conn.execute(
            "INSERT INTO sessions (session_id, role, channel, client_name, "
            "client_contact, created_at) VALUES (?, 'client', 'widget', ?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET "
            "client_name = excluded.client_name, "
            "client_contact = excluded.client_contact",
            (SESSION, "Пётр Иванов", "+7 900 000-00-03", utc_now_iso()),
        )
        conn.commit()
        request_id = await _create_request(client)

        listing = await client.get("/api/hitl/requests")

    assert listing.status_code == 200
    items = listing.json()
    assert len(items) == 1
    item = items[0]
    assert item["request_id"] == request_id
    assert item["client_name"] == "Пётр Иванов"
    assert item["client_contact"] == "+7 900 000-00-03"
    assert item["paid_rub"] == pytest.approx(12144.0)
    assert item["order_total_rub"] == pytest.approx(12144.0)


async def test_hitl_get_request_404(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        response = await client.get("/api/hitl/requests/missing")
        assert response.status_code == 404


async def test_hitl_approve_refund(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        _seed_paid_order(app)
        request_id = await _create_request(client)

        response = await client.post(
            f"/api/hitl/requests/{request_id}/approve",
            json={"manager_name": "Анна", "note": "ок"},
            headers=ADMIN_HEADERS,
        )

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "executed"
        assert body["yookassa_refund_id"] == "ref-1"
        order = (await client.get(f"/api/orders/{HITL_ORDER}")).json()
        assert order["total_rub"] == pytest.approx(5060.0)
        audit = (await client.get("/api/hitl/audit")).json()
        assert [entry["action"] for entry in audit] == ["executed", "request_created"]


async def test_hitl_approve_after_reject_is_409(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        _seed_paid_order(app)
        request_id = await _create_request(client)

        rejected = await client.post(
            f"/api/hitl/requests/{request_id}/reject",
            json={"manager_name": "Анна", "note": "не согласовано"},
            headers=ADMIN_HEADERS,
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "rejected"

        response = await client.post(
            f"/api/hitl/requests/{request_id}/approve",
            json={"manager_name": "Анна"},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 409


async def test_hitl_approve_without_manager_is_400(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        _seed_paid_order(app)
        request_id = await _create_request(client)

        response = await client.post(
            f"/api/hitl/requests/{request_id}/approve",
            json={"manager_name": "  "},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 400


async def test_hitl_approve_missing_request_404(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        response = await client.post(
            "/api/hitl/requests/missing/approve",
            json={"manager_name": "Анна"},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 404


async def test_order_refunds_history(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        _seed_paid_order(app)

        response = await client.get(f"/api/orders/{HITL_ORDER}/refunds")

        assert response.status_code == 200
        body = response.json()
        assert body["payment_id"] == HITL_PAYMENT
        assert body["items"] == [{"id": "ref-1"}]
        assert body["next_cursor"] is None


async def test_order_refunds_unknown_order_404(settings: Settings) -> None:
    app = _make_app(settings)
    async for client in _client(app):
        response = await client.get("/api/orders/missing/refunds")
        assert response.status_code == 404


async def test_order_refunds_unavailable_is_503(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    app = _make_app(settings, rest_handler=handler)
    async for client in _client(app):
        _seed_paid_order(app)

        response = await client.get(f"/api/orders/{HITL_ORDER}/refunds")

        assert response.status_code == 503
        assert "Возвраты" in response.json()["detail"]


# --- роль РОП: чат, дашборд, сессии, сводки, автономность -----------------


async def test_rop_chat_returns_reply(settings: Settings) -> None:
    """Чат РОПа идёт через read-only агент и возвращает ответ."""
    app = _make_app(settings, llm_script=[_completion("Диалогов за сутки: 0")])
    async for client in _client(app):
        response = await client.post("/api/rop/chat", json={"message": "Сколько диалогов?"})

    assert response.status_code == 200
    body = response.json()
    assert body["content"] == "Диалогов за сутки: 0"
    assert body["session_id"]
    assert body["degraded"] is False


async def test_rop_chat_rejects_empty_message(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/rop/chat", json={"message": "   "})
    assert response.status_code == 400


async def test_rop_chat_session_is_rop_role(settings: Settings) -> None:
    app = _make_app(settings, llm_script=[_completion("Готово")])
    async for client in _client(app):
        response = await client.post(
            "/api/rop/chat", json={"message": "Привет", "session_id": "rop-s1"}
        )
        assert response.status_code == 200
        row = _conn(app).execute(
            "SELECT role, channel FROM sessions WHERE session_id = 'rop-s1'"
        ).fetchone()

    assert row is not None
    assert row["role"] == "rop"
    assert row["channel"] == "rop"


async def test_rop_dashboard_shape(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/rop/dashboard")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "funnel",
        "unpaid",
        "queue",
        "pending_hitl",
        "escalations",
        "escalations_open",
        "call_stats",
        "latest_digest",
    }
    assert body["funnel"]["dialogs"] == 0
    assert body["unpaid"] == []
    assert body["latest_digest"]["summary_text"]


async def test_rop_sessions_lists_client_sessions(settings: Settings) -> None:
    app = _make_app(settings, llm_script=[_completion("Здравствуйте!")])
    async for client in _client(app):
        await client.post("/api/chat", json={"message": "Привет", "session_id": "c-1"})
        response = await client.get("/api/rop/sessions")

    assert response.status_code == 200
    rows = response.json()
    assert [row["session_id"] for row in rows] == ["c-1"]
    assert rows[0]["channel"] == "widget"
    assert rows[0]["messages"] == 2
    assert rows[0]["orders_count"] == 0
    assert rows[0]["orders_total_rub"] == 0.0
    assert rows[0]["orders_paid_rub"] == 0.0


async def test_rop_session_detail(settings: Settings) -> None:
    app = _make_app(settings, llm_script=[_completion("Здравствуйте!")])
    async for client in _client(app):
        await client.post("/api/chat", json={"message": "Привет", "session_id": "c-2"})
        response = await client.get("/api/rop/sessions/c-2")

    assert response.status_code == 200
    body = response.json()
    assert body["session_id"] == "c-2"
    assert body["role"] == "client"
    assert [message["role"] for message in body["messages"]] == ["user", "assistant"]
    assert body["orders"] == []


async def test_rop_session_detail_404(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/rop/sessions/missing")
    assert response.status_code == 404


async def test_digests_latest_builds_on_demand(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/digests/latest")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] is not None
    assert "Сводка за последние 24 ч" in body["summary_text"]


async def test_digests_list_after_tick(client: httpx.AsyncClient) -> None:
    tick = await client.post("/api/autonomy/tick", json={"force_reminders": False})
    assert tick.status_code == 200
    assert tick.json()["digest_id"] is not None

    response = await client.get("/api/digests")

    assert response.status_code == 200
    digests = response.json()
    assert len(digests) == 1
    assert digests[0]["id"] == tick.json()["digest_id"]


async def test_autonomy_tick_reports_shape(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/autonomy/tick", json={})

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "polled",
        "paid_now",
        "cancelled_now",
        "poll_fallback",
        "poll_errors",
        "reminders_sent",
        "extra_payments_paid",
        "digest_id",
        "timed_out",
        "inventory_refresh_error",
    }


async def test_demo_reset_with_night_seed(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/demo/reset", params={"seed_night": True})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert len(body["seeded_sessions"]) == 4


async def test_rop_agent_has_no_write_tools(settings: Settings) -> None:
    """У РОПа нет инструментов, меняющих заказы или деньги."""
    app = _make_app(settings)
    async for _ in _client(app):
        schemas = app.state.rop_router.schemas()

    names = [schema["function"]["name"] for schema in schemas]
    assert len(names) == 9
    assert "get_order_receipts" in names
    assert all(name.startswith(("get_", "reconcile_")) for name in names)
    for forbidden in ("approve", "reject", "create", "update", "cancel", "delete"):
        assert not any(forbidden in name for name in names)


# --- регрессии: админ-ключ, таймаут чата, возвраты, тик без тела ----------


async def test_hitl_approve_requires_admin_key(settings: Settings) -> None:
    """N6: без `X-Admin-Key` апрув возврата недоступен (401), заявка цела."""
    app = _make_app(settings)
    async for client in _client(app):
        _seed_paid_order(app)
        request_id = await _create_request(client)

        missing = await client.post(
            f"/api/hitl/requests/{request_id}/approve",
            json={"manager_name": "Анна"},
            headers={"X-Admin-Key": ""},
        )
        wrong = await client.post(
            f"/api/hitl/requests/{request_id}/approve",
            json={"manager_name": "Анна"},
            headers={"X-Admin-Key": "wrong-key"},
        )
        status = (await client.get(f"/api/hitl/requests/{request_id}")).json()

    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert status["status"] == "pending_approval"


async def test_hitl_reject_requires_admin_key(settings: Settings) -> None:
    """N6: отказ тоже управляющий эндпоинт — без ключа 401."""
    app = _make_app(settings)
    async for client in _client(app):
        _seed_paid_order(app)
        request_id = await _create_request(client)

        response = await client.post(
            f"/api/hitl/requests/{request_id}/reject",
            json={"manager_name": "Анна"},
            headers={"X-Admin-Key": ""},
        )

    assert response.status_code == 401


async def test_hitl_admin_endpoints_closed_without_configured_key(
    settings: Settings,
) -> None:
    """N6: ключ не задан — управляющие эндпоинты закрыты (fail-closed, 503)."""
    settings.admin_api_key = ""
    app = _make_app(settings)
    async for client in _client(app):
        _seed_paid_order(app)
        request_id = await _create_request(client)

        response = await client.post(
            f"/api/hitl/requests/{request_id}/approve",
            json={"manager_name": "Анна"},
            headers={"X-Admin-Key": "any"},
        )

    assert response.status_code == 503


async def test_chat_timeout_from_settings_reaches_agents(settings: Settings) -> None:
    """N4: бюджет чата из настроек доходит до обоих агентов (клиент и РОП)."""
    settings.chat_timeout_s = 12.5
    app = _make_app(settings)
    async for _client_ctx in _client(app):
        assert app.state.agent._chat_timeout_s == pytest.approx(12.5)  # noqa: SLF001
        assert app.state.rop_agent._chat_timeout_s == pytest.approx(12.5)  # noqa: SLF001


async def test_order_refunds_without_payment_is_409(settings: Settings) -> None:
    """N9: у заказа нет платежа — 409, а не пустая история возвратов."""
    app = _make_app(settings)
    async for client in _client(app):
        carts = app.state.cart_service
        carts.update_cart(SESSION, sku="DECK-45-140", pieces=2, length_mm=4000)
        state = carts._orders.get_cart(SESSION)  # noqa: SLF001 — снимок корзины
        assert state is not None
        now = utc_now_iso()
        SqliteOrderAdapter(_conn(app)).create_order(
            Order(
                order_id="order-no-payment",
                session_id=SESSION,
                status="pending_payment",
                total_rub=900.0,
                items=[item.model_copy(deep=True) for item in state.items],
                created_at=now,
                updated_at=now,
            )
        )

        response = await client.get("/api/orders/order-no-payment/refunds")

    assert response.status_code == 409


async def test_autonomy_tick_without_body(client: httpx.AsyncClient) -> None:
    """Тело тика необязательно: POST без JSON не падает на валидации."""
    response = await client.post("/api/autonomy/tick")

    assert response.status_code == 200
    assert response.json()["digest_id"] is not None


async def test_rop_session_detail_hides_rop_sessions(settings: Settings) -> None:
    """N6: сессия РОПа не отдаётся как клиентская (404)."""
    app = _make_app(settings, llm_script=[_completion("Готово")])
    async for client in _client(app):
        await client.post("/api/rop/chat", json={"message": "Привет"})
        session_id = _conn(app).execute(
            "SELECT session_id FROM sessions WHERE role = 'rop'"
        ).fetchone()["session_id"]
        response = await client.get(f"/api/rop/sessions/{session_id}")

    assert response.status_code == 404


# --- B-1: авторизация всех управляющих эндпоинтов -------------------------


ADMIN_ROUTE_CASES = [
    "rop_chat",
    "rop_dashboard",
    "rop_sessions",
    "rop_session_detail",
    "hitl_list",
    "hitl_detail",
    "hitl_approve",
    "hitl_reject",
    "hitl_audit",
    "order_refunds",
    "external_logs",
    "digests",
    "digest_latest",
    "autonomy_tick",
    "demo_reset",
]


def _seed_admin_client_session(app: FastAPI) -> None:
    """Клиентская сессия для GET /api/rop/sessions/{id}."""
    conn = _conn(app)
    conn.execute(
        "INSERT INTO sessions (session_id, role, channel, created_at) VALUES (?, ?, ?, ?)",
        ("c-admin", "client", "widget", utc_now_iso()),
    )
    conn.commit()


async def _prepare_admin_case(
    client: httpx.AsyncClient, app: FastAPI, case: str
) -> tuple[str, str, dict[str, Any] | None]:
    """Подготовить ресурсы под маршрут и вернуть (метод, путь, json)."""
    if case == "rop_chat":
        return "POST", "/api/rop/chat", {"message": "привет"}
    if case == "rop_dashboard":
        return "GET", "/api/rop/dashboard", None
    if case == "rop_sessions":
        return "GET", "/api/rop/sessions", None
    if case == "rop_session_detail":
        _seed_admin_client_session(app)
        return "GET", "/api/rop/sessions/c-admin", None
    if case == "hitl_list":
        return "GET", "/api/hitl/requests", None
    if case == "hitl_detail":
        _seed_paid_order(app)
        request_id = await _create_request(client)
        return "GET", f"/api/hitl/requests/{request_id}", None
    if case == "hitl_approve":
        _seed_paid_order(app)
        request_id = await _create_request(client)
        return "POST", f"/api/hitl/requests/{request_id}/approve", {"manager_name": "Анна"}
    if case == "hitl_reject":
        _seed_paid_order(app)
        request_id = await _create_request(client)
        return "POST", f"/api/hitl/requests/{request_id}/reject", {"manager_name": "Анна"}
    if case == "hitl_audit":
        return "GET", "/api/hitl/audit", None
    if case == "order_refunds":
        _seed_paid_order(app)
        return "GET", f"/api/orders/{HITL_ORDER}/refunds", None
    if case == "external_logs":
        return "GET", "/api/logs/external", None
    if case == "digests":
        return "GET", "/api/digests", None
    if case == "digest_latest":
        return "GET", "/api/digests/latest", None
    if case == "autonomy_tick":
        return "POST", "/api/autonomy/tick", {}
    if case == "demo_reset":
        return "POST", "/api/demo/reset", None
    raise AssertionError(case)


@pytest.mark.parametrize("case", ADMIN_ROUTE_CASES)
async def test_admin_endpoints_require_key(settings: Settings, case: str) -> None:
    """B-1: каждый управляющий маршрут — 200 с ключом, 401 без, 503 без настройки."""
    app = _make_app(settings)
    async for client in _client(app):
        method, path, body = await _prepare_admin_case(client, app, case)

        ok = await client.request(method, path, json=body)
        wrong = await client.request(
            method, path, json=body, headers={"X-Admin-Key": "wrong-key"}
        )
        app.state.settings.admin_api_key = ""
        closed = await client.request(
            method, path, json=body, headers={"X-Admin-Key": "any"}
        )
        app.state.settings.admin_api_key = ADMIN_KEY

    assert ok.status_code == 200, ok.text
    assert wrong.status_code == 401
    assert closed.status_code == 503


async def test_admin_key_non_ascii_header_is_401_not_500(settings: Settings) -> None:
    """Cosmetic: не-ASCII заголовок — неверный ключ (401), а не 500."""
    app = _make_app(settings)
    async for client in _client(app):
        response = await client.get(
            "/api/rop/dashboard",
            headers={"X-Admin-Key": "café".encode("latin-1")},
        )

    assert response.status_code == 401


async def test_client_endpoints_open_without_admin_key(settings: Settings) -> None:
    """Клиентские маршруты открыты без ключа администратора."""
    app = _make_app(settings)
    async for client in _client(app):
        health = await client.get("/health")
        chat = await client.post(
            "/api/chat", json={"message": "Привет"}, headers={"X-Admin-Key": ""}
        )
        order = await client.get(
            "/api/orders/missing", headers={"X-Admin-Key": ""}
        )

    assert health.status_code == 200
    assert chat.status_code == 200
    assert order.status_code == 404


# --- N-1: изоляция сессий РОПа --------------------------------------------


async def test_rop_chat_rejects_client_session_id(settings: Settings) -> None:
    """N-1: вопрос РОПа с клиентским id — 400, история клиента не изменилась."""
    app = _make_app(settings)
    async for client in _client(app):
        first = await client.post(
            "/api/chat", json={"message": "Привет", "session_id": "c-iso"}
        )
        assert first.status_code == 200
        conn = _conn(app)
        before = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = 'c-iso'"
        ).fetchone()[0]

        response = await client.post(
            "/api/rop/chat", json={"message": "Сколько?", "session_id": "c-iso"}
        )
        after = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = 'c-iso'"
        ).fetchone()[0]

    assert response.status_code == 400
    assert "rop-" in response.json()["detail"]
    assert after == before


async def test_client_chat_rejects_rop_session_id(client: httpx.AsyncClient) -> None:
    """N-1: клиент с rop-id — 409, чужая история не трогается."""
    response = await client.post(
        "/api/chat", json={"message": "Привет", "session_id": "rop-abc"}
    )

    assert response.status_code == 409


@pytest.mark.parametrize(
    "session_id",
    ["bad id!", "a/b", "x" * 129, "sess."],
    ids=["space", "slash", "too-long", "dot"],
)
async def test_chat_rejects_invalid_session_id(
    client: httpx.AsyncClient, session_id: str
) -> None:
    """Невалидный id сессии режется валидацией запроса (422), а не пишется в БД."""
    response = await client.post(
        "/api/chat", json={"message": "Привет", "session_id": session_id}
    )

    assert response.status_code == 422


async def test_rop_chat_upgrades_existing_client_session(settings: Settings) -> None:
    """РОП-чат переводит уже существующую клиентскую сессию в роль rop (upsert)."""
    app = _make_app(settings, llm_script=[_completion("Готово")])
    async for client in _client(app):
        SqliteDialogStore(_conn(app)).ensure_session(
            "rop-pre", role="client", channel="widget"
        )
        response = await client.post(
            "/api/rop/chat", json={"message": "Привет", "session_id": "rop-pre"}
        )
        assert response.status_code == 200
        row = _conn(app).execute(
            "SELECT role, channel FROM sessions WHERE session_id = 'rop-pre'"
        ).fetchone()

    assert row is not None
    assert row["role"] == "rop"
    assert row["channel"] == "rop"


# --- безопасность публичного стенда: сброс демо и operator-secret ----------


async def test_demo_reset_open_dashboard_without_secret_is_forbidden(
    settings: Settings,
) -> None:
    """Открытый дашборд без секрета оператора: сброс запрещён (fail-closed 403)."""
    settings.demo_open_dashboard = True
    settings.operator_secret = ""
    app = _make_app(settings)
    async for client in _client(app):
        response = await client.post("/api/demo/reset")

    assert response.status_code == 403


async def test_demo_reset_with_secret_requires_header(settings: Settings) -> None:
    """Секрет задан: без заголовка X-Operator-Secret сброс не проходит."""
    settings.demo_open_dashboard = True
    settings.operator_secret = "operator-secret-test"
    app = _make_app(settings)
    async for client in _client(app):
        response = await client.post("/api/demo/reset")

    assert response.status_code in (401, 403)


async def test_demo_reset_with_wrong_secret_is_forbidden(settings: Settings) -> None:
    """Секрет задан: неверный X-Operator-Secret — 403."""
    settings.demo_open_dashboard = True
    settings.operator_secret = "operator-secret-test"
    app = _make_app(settings)
    async for client in _client(app):
        response = await client.post(
            "/api/demo/reset", headers={"X-Operator-Secret": "wrong"}
        )

    assert response.status_code in (401, 403)


async def test_demo_reset_with_valid_operator_secret_succeeds(
    settings: Settings,
) -> None:
    """Верный X-Operator-Secret разрешает сброс даже при открытом дашборде."""
    settings.demo_open_dashboard = True
    settings.operator_secret = "operator-secret-test"
    app = _make_app(settings)
    async for client in _client(app):
        response = await client.post(
            "/api/demo/reset",
            headers={"X-Operator-Secret": "operator-secret-test"},
        )

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "seeded_sessions": []}


async def test_demo_reset_closed_dashboard_uses_admin_key(settings: Settings) -> None:
    """Дашборд закрыт и секрета нет — прежняя проверка X-Admin-Key."""
    settings.demo_open_dashboard = False
    settings.operator_secret = ""
    app = _make_app(settings)
    async for client in _client(app):
        ok = await client.post("/api/demo/reset")
        bad = await client.post(
            "/api/demo/reset", headers={"X-Admin-Key": "wrong-key"}
        )

    assert ok.status_code == 200
    assert bad.status_code == 401


async def test_demo_reset_secret_set_closed_dashboard_admin_key_passes(
    settings: Settings,
) -> None:
    """Секрет задан, дашборд закрыт: валидный X-Admin-Key тоже проходит."""
    settings.demo_open_dashboard = False
    settings.operator_secret = "operator-secret-test"
    app = _make_app(settings)
    async for client in _client(app):
        response = await client.post("/api/demo/reset")

    assert response.status_code == 200


async def test_demo_reset_secret_set_closed_dashboard_wrong_admin_denied(
    settings: Settings,
) -> None:
    """Секрет задан, дашборд закрыт: неверный X-Admin-Key — 403."""
    settings.demo_open_dashboard = False
    settings.operator_secret = "operator-secret-test"
    app = _make_app(settings)
    async for client in _client(app):
        response = await client.post(
            "/api/demo/reset", headers={"X-Admin-Key": "wrong-key"}
        )

    assert response.status_code == 403


async def test_demo_reset_secret_set_open_dashboard_admin_key_denied(
    settings: Settings,
) -> None:
    """Секрет задан, дашборд открыт: только X-Operator-Secret, ключ админа не годится."""
    settings.demo_open_dashboard = True
    settings.operator_secret = "operator-secret-test"
    app = _make_app(settings)
    async for client in _client(app):
        response = await client.post("/api/demo/reset")

    assert response.status_code == 401


async def test_rate_limit_429_carries_cors_headers(settings: Settings) -> None:
    """N6: 429 проходит через CORS — браузер видит заголовок allow-origin."""
    settings.rate_limit_enabled = True
    settings.allowed_origins = ["http://example.test"]
    app = _make_app(settings)
    origin = {"Origin": "http://example.test"}
    async for client in _client(app):
        last = None
        for _ in range(61):
            last = await client.get("/api/rop/dashboard", headers=origin)

    assert last is not None
    assert last.status_code == 429
    assert last.headers["access-control-allow-origin"] == "http://example.test"


async def test_session_state_includes_require_contact(settings: Settings) -> None:
    """/state отдаёт булев флаг require_contact для микро-UX виджета."""
    settings.require_contact = True
    app = _make_app(settings)
    async for client in _client(app):
        SqliteDialogStore(_conn(app)).ensure_session(
            "c-contact", role="client", channel="widget"
        )
        response = await client.get("/api/sessions/c-contact/state")

    assert response.status_code == 200
    assert response.json()["require_contact"] is True
