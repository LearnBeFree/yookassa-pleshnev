"""Тесты AgentLoop: механика цикла, ошибки тулов, лимит шагов и деградация.

LLM подменяется скриптованным стабом — проверяется механика цикла, а не
платёжный путь. Снапшот корзины в контексте каждого хода перехватывается
стабом через сохранённые аргументы `chat`.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from app.agent import (
    FALLBACK_CONTENT,
    ROP_SYSTEM_PROMPT,
    AgentLoop,
    AgentReply,
    build_system_prompt,
)
from app.cart_service import CartService
from app.catalog import Catalog
from app.db import connect, init_schema, load_kb_articles, reset_and_seed
from app.hitl_service import HitlService
from app.llm_client import LlmResult, LlmUnavailableError
from app.ports import SqliteDialogStore, SqliteFtsKnowledgeAdapter, SqliteInventoryAdapter
from app.tenants import TenantRegistry
from app.tools import ToolRouter

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
SESSION = "s-agent"


class StubLlm:
    """Скриптованная LLM: отдаёт заранее заданные ответы и пишет вызовы."""

    def __init__(self, results: list[LlmResult | Exception]) -> None:
        self._results = list(results)
        self.calls: list[list[dict[str, Any]]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.5,
        max_tokens: int = 4000,
    ) -> LlmResult:
        self.calls.append(messages)
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _result(content: str = "", tool_calls: list[dict[str, Any]] | None = None) -> LlmResult:
    return LlmResult(
        content=content,
        tool_calls=tool_calls or [],
        model="stub",
        provider="stub",
    )


def _tool_call(name: str, arguments: dict[str, Any], call_id: str = "call-1") -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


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
def router(conn: sqlite3.Connection, catalog: Catalog, carts: CartService) -> ToolRouter:
    return ToolRouter(
        carts,
        SqliteFtsKnowledgeAdapter(conn),
        SqliteInventoryAdapter(conn),
        catalog,
        HitlService(conn, catalog, carts, None, None),
    )


def _loop(
    llm: StubLlm, router: ToolRouter, conn: sqlite3.Connection, carts: CartService, **kwargs: Any
) -> AgentLoop:
    return AgentLoop(llm, router, SqliteDialogStore(conn), carts, **kwargs)  # type: ignore[arg-type]


async def test_tool_call_then_final(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    llm = StubLlm(
        [
            _result(
                tool_calls=[
                    _tool_call(
                        "update_cart",
                        {"sku": "DECK-45-140", "pieces": 5, "length_mm": 4000},
                    )
                ]
            ),
            _result(content="Добавил 5 досок, итого 2250 руб."),
        ]
    )
    reply = await _loop(llm, router, conn, carts).chat(SESSION, "Нужно 5 досок 4 м")

    assert isinstance(reply, AgentReply)
    assert reply.steps == 2
    assert reply.degraded is False
    assert reply.content == "Добавил 5 досок, итого 2250 руб."
    assert reply.tool_trace[0]["tool"] == "update_cart"
    assert reply.tool_trace[0]["result"]["total_rub"] == pytest.approx(2250.0)


async def test_validation_error_returned_to_llm(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    llm = StubLlm(
        [
            _result(
                tool_calls=[
                    _tool_call(
                        "update_cart",
                        {"sku": "DECK-45-140", "pieces": 30, "length_mm": 6000},
                    )
                ]
            ),
            _result(content="По длине 6 м осталось только 2 доски."),
        ]
    )
    reply = await _loop(llm, router, conn, carts).chat(SESSION, "30 досок по 6 м")

    assert "error" in reply.tool_trace[0]["result"]
    # Второй ход модели видит tool-result с ошибкой.
    second_messages = llm.calls[1]
    tool_messages = [message for message in second_messages if message["role"] == "tool"]
    assert tool_messages
    assert "недостаточно остатка" in tool_messages[-1]["content"]


async def test_cancel_closes_pending_tool_calls(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    """Отмена на ожидании инструмента не оставляет tool_calls без ответа.

    После обрыва SSE следующий ход модели должен получить валидную историю:
    на каждый assistant.tool_calls есть tool-сообщение, иначе провайдер
    отклонит диалог.
    """
    llm = StubLlm(
        [_result(tool_calls=[_tool_call("get_cart", {}, call_id="call-cancel")])]
    )
    loop = _loop(llm, router, conn, carts)

    async def hang(*args: Any, **kwargs: Any) -> Any:
        await asyncio.Event().wait()

    router.dispatch = hang  # type: ignore[method-assign]
    task = asyncio.create_task(loop.chat(SESSION, "Покажи корзину"))
    dialog = SqliteDialogStore(conn)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if any(message.tool_calls for message in dialog.history(SESSION)):
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    history = dialog.history(SESSION)
    answered = {message.tool_call_id for message in history if message.role == "tool"}
    assert "call-cancel" in answered
    assert any(
        message.role == "tool" and "прервано" in str(message.content)
        for message in history
    )


async def test_max_steps_exhausted(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    looping = [
        _result(tool_calls=[_tool_call("get_cart", {}, call_id=f"call-{index}")])
        for index in range(3)
    ]
    llm = StubLlm(looping)
    reply = await _loop(llm, router, conn, carts, max_steps=3).chat(SESSION, "Покажи корзину")

    assert reply.steps == 3
    assert "Не успел завершить" in reply.content
    history = SqliteDialogStore(conn).history(SESSION)
    assert history[-1].role == "assistant"
    assert "Не успел завершить" in history[-1].content


async def test_llm_unavailable_degrades(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    llm = StubLlm([LlmUnavailableError("down")])
    reply = await _loop(llm, router, conn, carts).chat(SESSION, "Привет")

    assert reply.degraded is True
    assert "менеджер" in reply.content
    history = SqliteDialogStore(conn).history(SESSION)
    assert history[-1].role == "assistant"


async def test_cart_snapshot_in_every_turn(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    carts.update_cart(SESSION, sku="DECK-45-140", pieces=5, length_mm=4000)
    llm = StubLlm(
        [
            _result(tool_calls=[_tool_call("get_cart", {})]),
            _result(content="Готово"),
        ]
    )
    await _loop(llm, router, conn, carts).chat(SESSION, "Что в корзине?")

    for messages in llm.calls:
        snapshot_messages = [
            message
            for message in messages
            if message["role"] == "system" and "Текущая корзина" in message["content"]
        ]
        assert snapshot_messages
        assert "DECK-45-140" in snapshot_messages[0]["content"]


async def test_single_system_message(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    """Регрессия: yandex отклоняет второе system-сообщение (HTTP 400)."""
    llm = StubLlm(
        [
            _result(tool_calls=[_tool_call("get_cart", {})]),
            _result(content="Готово"),
        ]
    )
    await _loop(llm, router, conn, carts).chat(SESSION, "Что в корзине?")

    for messages in llm.calls:
        system_messages = [m for m in messages if m["role"] == "system"]
        assert len(system_messages) == 1
        assert messages[0]["role"] == "system"


async def test_history_persisted(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    llm = StubLlm(
        [
            _result(tool_calls=[_tool_call("get_cart", {})]),
            _result(content="Корзина пуста"),
        ]
    )
    await _loop(llm, router, conn, carts).chat(SESSION, "Что в корзине?")

    roles = [message.role for message in SqliteDialogStore(conn).history(SESSION)]
    assert roles == ["user", "assistant", "tool", "assistant"]


# --- M3: исключение инструмента не отравляет сессию -----------------------


class ExplodingRouter:
    """Роутер, чей dispatch бросает необработанное исключение."""

    def schemas(self) -> list[dict[str, Any]]:
        return []

    async def dispatch(
        self, name: str, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        raise OverflowError("int too large to convert to float")


async def test_tool_exception_becomes_tool_message(
    conn: sqlite3.Connection, carts: CartService
) -> None:
    """Регрессия M3: исключение инструмента → tool-ответ с ошибкой, история валидна."""
    llm = StubLlm(
        [
            _result(tool_calls=[_tool_call("calculate_coverage", {"length_m": 1e400})]),
            _result(content="Не удалось посчитать, уточните размеры."),
        ]
    )
    loop = AgentLoop(
        llm,  # type: ignore[arg-type]
        ExplodingRouter(),  # type: ignore[arg-type]
        SqliteDialogStore(conn),
        carts,
    )
    reply = await loop.chat(SESSION, "Посчитай покрытие")

    assert reply.content == "Не удалось посчитать, уточните размеры."
    assert "error" in reply.tool_trace[0]["result"]
    assert "внутренняя ошибка" in reply.tool_trace[0]["result"]["error"]
    # Второй ход модели видит tool-ответ на каждый tool_call.
    tool_messages = [m for m in llm.calls[1] if m["role"] == "tool"]
    assert tool_messages
    assert "внутренняя ошибка" in tool_messages[-1]["content"]
    roles = [message.role for message in SqliteDialogStore(conn).history(SESSION)]
    assert roles == ["user", "assistant", "tool", "assistant"]


async def test_empty_content_without_tool_calls_persists_fallback(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    """Регрессия L6: пустой ответ без tool_calls не оставляет пустого assistant."""
    llm = StubLlm([_result(content="")])
    reply = await _loop(llm, router, conn, carts).chat(SESSION, "Привет")

    assert reply.content
    history = SqliteDialogStore(conn).history(SESSION)
    assert history[-1].role == "assistant"
    assert history[-1].content == reply.content
    assert history[-1].content.strip()

# --- L3: общий дедлайн чата ------------------------------------------------


class SlowLlm:
    """LLM, который отвечает дольше бюджета чата."""

    def __init__(self, delay: float) -> None:
        self._delay = delay

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.5,
        max_tokens: int = 4000,
    ) -> LlmResult:
        await asyncio.sleep(self._delay)
        return _result(content="поздно")


class SlowRouter:
    """Роутер, чей инструмент висит дольше бюджета чата."""

    def schemas(self) -> list[dict[str, Any]]:
        return []

    async def dispatch(
        self, name: str, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        await asyncio.sleep(10.0)
        return {"ok": True}


async def test_chat_timeout_on_llm_degrades(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    """LLM дольше бюджета — деградация, история заканчивается assistant."""
    loop = AgentLoop(
        SlowLlm(10.0),  # type: ignore[arg-type]
        router,
        SqliteDialogStore(conn),
        carts,
        chat_timeout_s=0.05,
    )
    started = time.monotonic()
    reply = await loop.chat(SESSION, "Привет")
    elapsed = time.monotonic() - started

    assert elapsed < 2.0
    assert reply.degraded is True
    assert "менеджер" in reply.content
    history = SqliteDialogStore(conn).history(SESSION)
    assert [message.role for message in history] == ["user", "assistant"]
    assert history[-1].content == reply.content


async def test_chat_timeout_on_tool_closes_tool_calls(
    conn: sqlite3.Connection, carts: CartService
) -> None:
    """Таймаут на инструменте: каждый tool_call получает tool-ответ, история валидна."""
    llm = StubLlm(
        [
            _result(
                tool_calls=[
                    _tool_call("get_cart", {}, call_id="call-a"),
                    _tool_call("get_cart", {}, call_id="call-b"),
                ]
            )
        ]
    )
    loop = AgentLoop(
        llm,  # type: ignore[arg-type]
        SlowRouter(),  # type: ignore[arg-type]
        SqliteDialogStore(conn),
        carts,
        chat_timeout_s=0.05,
    )
    started = time.monotonic()
    reply = await loop.chat(SESSION, "Покажи корзину")
    elapsed = time.monotonic() - started

    assert elapsed < 2.0
    assert reply.degraded is True
    assert reply.steps == 1
    history = SqliteDialogStore(conn).history(SESSION)
    assert [message.role for message in history] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "assistant",
    ]
    tool_messages = [message for message in history if message.role == "tool"]
    assert {message.tool_call_id for message in tool_messages} == {"call-a", "call-b"}
    for message in tool_messages:
        assert json.loads(message.content) == {
            "error": "превышен лимит времени на обработку запроса"
        }
    assert history[-1].content == reply.content


# --- роль РОП: read-only промпт и канал сессии ----------------------------


class StubRopRouter:
    """Read-only роутер РОПа: схемы и диспетчеризация без записи."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "get_funnel_metrics",
                    "description": "Воронка",
                    "parameters": {"type": "object", "properties": {}, "required": []},
                },
            }
        ]

    async def dispatch(
        self, name: str, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        self.calls.append((name, arguments))
        return {"funnel": {"dialogs": 3}}


async def test_contact_note_has_no_pii(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    """Факт сохранённого контакта виден модели, но имя/канал — нет (PII).

    Контакт — user-controlled строка из формы: в system-роль она не попадает
    (prompt injection), а email/телефон не должны уходить провайдеру LLM.
    """
    llm = StubLlm([_result(content="Здравствуйте."), _result(content="Оформляю.")])
    loop = _loop(llm, router, conn, carts)
    # Сессия появляется первым ходом: контакт пишется в существующую строку.
    await loop.chat(SESSION, "Здравствуйте")
    SqliteDialogStore(conn).set_contact(
        SESSION, "Иван Тестов", "ivan.probe@example.com"
    )
    await loop.chat(SESSION, "Да, оформляйте")

    system = " ".join(m["content"] for m in llm.calls[1] if m["role"] == "system")
    assert "Контакт для чека 54-ФЗ сохранён" in system
    assert "не переспрашивай" in system
    assert "Иван Тестов" not in system
    assert "ivan.probe@example.com" not in system


async def test_partial_contact_is_not_reported_as_saved(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    """Только имя без канала — контакт не считается сохранённым.

    `create_payment_link` требует и имя, и email/телефон; если сказать модели
    «сохранён», она не переспросит и упрётся в гард оплаты.
    """
    llm = StubLlm([_result(content="Здравствуйте."), _result(content="Уточните контакт.")])
    loop = _loop(llm, router, conn, carts)
    await loop.chat(SESSION, "Здравствуйте")
    SqliteDialogStore(conn).set_contact(SESSION, "Иван Тестов", "")
    await loop.chat(SESSION, "Да, оформляйте")

    system = " ".join(m["content"] for m in llm.calls[1] if m["role"] == "system")
    assert "ещё не сохранён" in system
    assert "Иван Тестов" not in system


async def test_rop_role_uses_rop_prompt_and_no_cart_snapshot(
    conn: sqlite3.Connection, carts: CartService
) -> None:
    """РОП получает свой промпт и не видит корзину клиента."""
    carts.update_cart(SESSION, sku="DECK-45-140", pieces=5, length_mm=4000)
    llm = StubLlm([_result(content="Диалогов за сутки: 3")])
    rop_router = StubRopRouter()
    loop = AgentLoop(
        llm,  # type: ignore[arg-type]
        rop_router,  # type: ignore[arg-type]
        SqliteDialogStore(conn),
        carts,
        role="rop",
        system_prompt=ROP_SYSTEM_PROMPT,
    )

    await loop.chat(SESSION, "Сколько диалогов?")

    system_messages = [m for m in llm.calls[0] if m["role"] == "system"]
    assert len(system_messages) == 1
    assert system_messages[0]["content"] == ROP_SYSTEM_PROMPT
    assert "Текущая корзина" not in system_messages[0]["content"]
    assert "DECK-45-140" not in system_messages[0]["content"]


async def test_rop_role_dispatches_read_only_tool(
    conn: sqlite3.Connection, carts: CartService
) -> None:
    llm = StubLlm(
        [
            _result(tool_calls=[_tool_call("get_funnel_metrics", {"since_hours": 24})]),
            _result(content="Диалогов: 3"),
        ]
    )
    rop_router = StubRopRouter()
    loop = AgentLoop(
        llm,  # type: ignore[arg-type]
        rop_router,  # type: ignore[arg-type]
        SqliteDialogStore(conn),
        carts,
        role="rop",
        system_prompt=ROP_SYSTEM_PROMPT,
    )

    reply = await loop.chat(SESSION, "Сколько диалогов?")

    assert reply.content == "Диалогов: 3"
    assert rop_router.calls == [("get_funnel_metrics", {"since_hours": 24})]
    assert llm.calls[0][0]["role"] == "system"


async def test_rop_session_channel_is_rop(
    conn: sqlite3.Connection, carts: CartService
) -> None:
    """Сессия РОПа пишется с ролью rop и каналом rop."""
    llm = StubLlm([_result(content="Готово")])
    loop = AgentLoop(
        llm,  # type: ignore[arg-type]
        StubRopRouter(),  # type: ignore[arg-type]
        SqliteDialogStore(conn),
        carts,
        role="rop",
        system_prompt=ROP_SYSTEM_PROMPT,
    )

    await loop.chat(SESSION, "Привет")

    # РОП-сессия принудительно приводится к префиксу rop-.
    row = conn.execute(
        "SELECT role, channel FROM sessions WHERE session_id = ?",
        (f"rop-{SESSION}",),
    ).fetchone()
    assert row is not None
    assert row["role"] == "rop"
    assert row["channel"] == "rop"


async def test_client_session_channel_is_widget(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    llm = StubLlm([_result(content="Готово")])
    await _loop(llm, router, conn, carts).chat(SESSION, "Привет")

    row = conn.execute(
        "SELECT role, channel FROM sessions WHERE session_id = ?", (SESSION,)
    ).fetchone()
    assert row is not None
    assert row["role"] == "client"
    assert row["channel"] == "widget"



async def test_assistant_message_with_tool_calls_has_no_fallback_text(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    """Сообщение агента с tool_calls хранится с пустым текстом, без заглушки.

    Иначе «Не удалось сформировать ответ» попадает в историю и модель читает
    его перед каждым результатом инструмента.
    """
    llm = StubLlm(
        [
            _result(tool_calls=[_tool_call("get_cart", {})]),
            _result(content="Корзина пуста"),
        ]
    )

    reply = await _loop(llm, router, conn, carts).chat(SESSION, "Что в корзине?")

    assert reply.content == "Корзина пуста"
    history = SqliteDialogStore(conn).history(SESSION)
    with_calls = [message for message in history if message.tool_calls]
    assert len(with_calls) == 1 and with_calls[0].content == ""
    assert all(FALLBACK_CONTENT not in message.content for message in history)


async def test_notifications_drained_before_user_message(
    conn: sqlite3.Connection, router: ToolRouter, carts: CartService
) -> None:
    """Уведомления попадают в историю ДО нового user-сообщения."""
    dialog = SqliteDialogStore(conn)
    dialog.ensure_session(SESSION)
    dialog.queue_notification(SESSION, "Уведомление менеджера")
    dialog.queue_notification(SESSION, "Второе уведомление")

    llm = StubLlm([_result(content="Ответ")])
    await _loop(llm, router, conn, carts).chat(SESSION, "Вопрос")

    history = dialog.history(SESSION)
    # Несколько уведомлений склеиваются в ОДНО assistant-сообщение.
    assert [message.role for message in history] == ["assistant", "user", "assistant"]
    assert history[0].content == "Уведомление менеджера\n\nВторое уведомление"
    assert history[1].content == "Вопрос"


# --- ГОСТ-гарды и тенант-параметризация промпта ---------------------------


def test_system_prompt_has_gost_guards() -> None:
    prompt = build_system_prompt()
    assert "ГОСТ" in prompt
    assert "search_kb" in prompt or "search_knowledge_base" in prompt
    assert "wood-water-restrictions" in prompt
    assert "технолог" in prompt


def test_tiles_agent_prompt_contains_tenant_extra() -> None:
    registry = TenantRegistry.load(CONFIG_DIR / "tenants")
    profile = registry.get("tiles")
    prompt = build_system_prompt(profile)

    assert profile.prompt_extra in prompt
    assert profile.display_name in prompt
    assert profile.brand_name in prompt
    # Доменный гард плитки не протекает в lumber-промпт.
    assert profile.prompt_extra not in build_system_prompt()


async def test_agent_uses_tenant_prompt(
    conn: sqlite3.Connection, catalog: Catalog, carts: CartService
) -> None:
    profile = TenantRegistry.load(CONFIG_DIR / "tenants").get("tiles")
    llm = StubLlm([_result(content="Здравствуйте!")])
    loop = AgentLoop(
        llm,  # type: ignore[arg-type]
        ExplodingRouter(),  # type: ignore[arg-type]
        SqliteDialogStore(conn),
        carts,
        system_prompt=build_system_prompt(profile),
    )

    await loop.chat(SESSION, "Привет")

    system_messages = [m for m in llm.calls[0] if m["role"] == "system"]
    assert len(system_messages) == 1
    assert profile.display_name in system_messages[0]["content"]
    assert profile.prompt_extra in system_messages[0]["content"]
