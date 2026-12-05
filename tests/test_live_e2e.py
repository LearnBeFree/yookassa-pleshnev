"""Живой e2e: реальный LLM (Polza) + реальный MCP ЮKassa → confirmation_url.

Тест помечен `live` и по умолчанию не запускается: он требует `.env` с
ключами и сетевой доступ к песочнице. При отсутствии ключей тест
пропускается с понятной причиной. Оплата картой и `sync-payment → paid`
проверяются вручную через браузер, а не здесь. Сессия — отдельная uuid,
демо-данные не сбрасываются.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.config import Settings, load_settings
from app.main import create_app
from app.observability import recent_calls
from app.ports import SqliteOrderAdapter

TERRACE_QUESTION = (
    "Терраса 4×3 м, доска палубная 45×140, длина 4 м, с покраской. "
    "Посчитайте заказ. И почему зазор 5 мм?"
)
CONFIRM = "Да, подтверждаю заказ, оформи ссылку на оплату."
FORCE_COVERAGE = "Посчитай через инструмент calculate_coverage."
FORCE_PAYMENT = "Вызови create_payment_link с client_confirmed=true."


def _tool_names(trace: list[dict[str, Any]]) -> list[str]:
    """Имена инструментов из трассы ответа агента."""
    return [str(entry.get("tool", "")) for entry in trace]


def _has_payment_link(trace: list[dict[str, Any]]) -> bool:
    """Агент получил непустую ссылку на оплату (не поставил в очередь)."""
    for entry in trace:
        if entry.get("tool") != "create_payment_link":
            continue
        result = entry.get("result") or {}
        if isinstance(result, dict) and result.get("confirmation_url"):
            return True
    return False


def _live_settings() -> Settings:
    """Настройки из `.env`; при отсутствии ключей — skip с причиной."""
    try:
        return load_settings()
    except ValueError as exc:
        pytest.skip(f"живой e2e требует заполненного .env: {exc}")


@pytest.fixture()
async def live_app() -> AsyncIterator[FastAPI]:
    """Приложение с реальными настройками и реальными клиентами (без моков)."""
    app = create_app(_live_settings())
    async with app.router.lifespan_context(app):
        yield app


@pytest.mark.live
async def test_live_dialog_to_confirmation_url(live_app: FastAPI) -> None:
    """Диалог до ссылки на оплату: расчёт, подтверждение, create_payment_link.

    Контакт пишется через PATCH (как форма виджета): при
    `APP_REQUIRE_CONTACT=1` без него ссылка не создаётся, а через чат контакт
    не сохранить — он маскируется до попадания в LLM (PII-контур).
    """
    session_id = uuid.uuid4().hex
    transport = httpx.ASGITransport(app=live_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://live") as client:
        first = await client.post(
            "/api/chat", json={"session_id": session_id, "message": TERRACE_QUESTION}
        )
        assert first.status_code == 200
        first_body = first.json()
        assert first_body["content"].strip()
        trace = list(first_body["tool_trace"])
        if "calculate_coverage" not in _tool_names(trace):
            hint = await client.post(
                "/api/chat", json={"session_id": session_id, "message": FORCE_COVERAGE}
            )
            assert hint.status_code == 200
            trace.extend(hint.json()["tool_trace"])
        assert "calculate_coverage" in _tool_names(trace)

        contact = await client.patch(
            f"/api/sessions/{session_id}/contact",
            json={"client_name": "Живой тест", "client_contact": "live-e2e@example.com"},
        )
        assert contact.status_code == 200

        second = await client.post("/api/chat", json={"session_id": session_id, "message": CONFIRM})
        assert second.status_code == 200
        trace = list(second.json()["tool_trace"])
        # LLM недетерминирован: до трёх явных попыток довести до вызова
        # create_payment_link, иначе живой тест падал бы на капризе модели.
        for _ in range(3):
            if _has_payment_link(trace):
                break
            forced = await client.post(
                "/api/chat", json={"session_id": session_id, "message": FORCE_PAYMENT}
            )
            assert forced.status_code == 200
            trace.extend(forced.json()["tool_trace"])

    conn: sqlite3.Connection = live_app.state.conn
    orders = SqliteOrderAdapter(conn).list_orders(session_id)
    paid_orders = [
        order for order in orders if order.status == "pending_payment" and order.confirmation_url
    ]
    assert paid_orders or _has_payment_link(trace), (
        "агент не создал ссылку на оплату: "
        f"orders={[order.status for order in orders]}, tools={_tool_names(trace)}"
    )

    logs = recent_calls(conn, limit=200)
    services = {entry["service"] for entry in logs}
    assert "llm" in services
    assert "mcp" in services
    dumped = json.dumps(logs, ensure_ascii=False)
    settings = live_app.state.settings
    leaked = [
        name
        for name, value in (
            ("polza_api_key", settings.polza_api_key),
            ("yookassa_mcp_token", settings.yookassa_mcp_token),
        )
        if value and value in dumped
    ]
    if leaked:
        pytest.fail(f"в журнале внешних вызовов найдены секреты: {', '.join(leaked)}")