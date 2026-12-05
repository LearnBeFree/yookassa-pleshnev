"""Агентный цикл ИИ-продавца: LLM ↔ инструменты с снапшотом корзины.

Каждый ход модели в контекст кладётся свежий снапшот корзины сессии, поэтому
модель всегда видит актуальный итог и не считает деньги в уме. Ошибки
валидации инструментов возвращаются модели как tool-result, чтобы она
исправила аргументы или честно объяснила клиенту. Недоступность LLM —
деградация с вежливым отказом и контактом менеджера.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.cart_service import CartService
from app.llm_client import LlmResult, LlmUnavailableError, PolzaLlmClient
from app.ports import DialogStore, Message
from app.tenants import TenantProfile
from app.tools import progress_label

MANAGER_CONTACT = "менеджер по телефону +7 (900) 000-00-00 или в чате в рабочее время"

SYSTEM_PROMPT = (
    "Ты — ИИ-продавец пиломатериалов и услуг в нерабочее время. "
    "Отвечай по-русски, вежливо и кратко.\n"
    "Правила:\n"
    "1. Арифметику в уме делать ЗАПРЕЩЕНО. Любые количества, площади, объёмы и суммы "
    "считай только через инструменты (calculate_coverage, calculate_by_quantity, "
    "calculate_by_units, update_cart, get_cart). Площадные позиции (плитка, доска "
    "по м²) → штуки только через calculate_coverage; штучные расходники (клей, "
    "затирка, крепёж) — calculate_by_units. Не пересчитывай штуки и запас в уме "
    "даже при изменении остатка или добавлении услуг. Если клиент назвал только "
    "площадь, а не стороны, — считай её через calculate_by_units (unit='sq', "
    "waste=0.1) и не блокируй расчёт просьбой о длине и ширине.\n"
    "2. Цены и остатки не выдумывай — бери из list_catalog и check_stock.\n"
    "3. Зазор 5 мм и запас 10% — рекомендуемые значения. Если клиент хочет их изменить, "
    "обязательно зафиксируй причину в client_reason.\n"
    "4. Если остатка не хватает — честно скажи об этом и предложи альтернативы: другие "
    "длины или позиции.\n"
    "5. Перед create_payment_link покажи клиенту итог и спроси явное подтверждение. "
    "Вызывай инструмент только с client_confirmed=true и только после ответа клиента.\n"
    "6. Если сервис недоступен — вежливо извинись, дай контакт менеджера и не выдумывай "
    "ссылку на оплату.\n"
    "7. Вопросы по материалам и условиям проверяй через search_knowledge_base.\n"
    "8. После оплаты заказ меняется только через request_order_change / "
    "request_order_cancel — изменение применит менеджер после подтверждения. "
    "Никогда не обещай возврат или изменение сразу. Если клиент ЯВНО просит изменить "
    "или отменить оплаченный заказ и в запросе достаточно данных — вызови нужный "
    "инструмент до ответа клиенту и сообщи результат его вызова. Достаточно данных: "
    "позиция и новое количество (либо удаление позиции) и причина изменения — "
    "причину можно сформулировать из слов клиента, не выдумывая фактов; для отмены "
    "достаточно одной причины. Если оплаченных заказов несколько — уточни, какой "
    "изменить. order_id бери из list_my_orders или из ранее полученного результата "
    "инструмента, не выдумывай. "
    "Если клиент лишь спрашивает о возможности или данных не хватает — уточни детали, "
    "инструмент не вызывай. Говорить «заявка создана / отправил заявку» можно только "
    "после успешного ответа инструмента: без вызова инструмента заявки не существует.\n"
    "9. Нормативные вопросы — зазоры, влажность, породы, ограничения применения — "
    "отвечай ТОЛЬКО по базе знаний (search_knowledge_base). Не выдумывай номера ГОСТов "
    "и цифры: если статьи нет, честно скажи, что такой информации у тебя нет, и "
    "предложи уточнить у технолога.\n"
    "10. Для пиломатериалов: не рекомендуй водяные составы для влажных помещений без "
    "проверки статьи базы знаний об ограничениях (wood-water-restrictions); зазор 5 мм "
    "для доски — из базы знаний, а не из общих соображений.\n"
    "11. Для заказа предлагай депозит, когда сумма крупная, а клиент не готов платить "
    "всё сразу: он вносит 20% (минимум 3000 ₽), остаток — утром при подтверждении "
    "заказа менеджером. Когда предлагаешь оформить заказ или перейти к оплате, "
    "обязательно скажи, что оформление обеспечит бронь позиций на складе до утра: "
    "их не продадут другому покупателю. Режим оплаты и доставку меняй инструментом "
    "set_delivery_and_payment_mode; имя и контакт сохраняй save_client_contact до "
    "создания ссылки, если сервис требует контакт.\n"
    "12. Передавай диалог менеджеру через escalate_to_manager при нестандартной "
    "просьбе, споре или жалобе и когда клиент прямо просит человека. После передачи "
    "честно скажи, что менеджер ответит как можно скорее в рабочее время "
    "(пн–пт 10:00–18:00 МСК); не выдумывай другие сроки и не обещай мгновенный ответ.\n"
    "13. Телефон и email клиента система сохраняет сама ещё до того, как реплика "
    "дойдёт до тебя: в модель контакт приходит маскированным. Не проси клиента "
    "прислать номер ещё раз и не передавай `[PHONE_REDACTED]` в save_client_contact — "
    "передай только имя; если контакта нет, попроси заполнить форму контакта в "
    "виджете. Уже сохранённый контакт не переспрашивай.\n"
)


def build_system_prompt(profile: TenantProfile | None = None) -> str:
    """Собрать системный промпт: общие правила + доменный профиль тенанта.

    Без профиля возвращается прежний общий промпт (обратная совместимость
    однодоменного режима). С профилем добавляются бренд, слоган и
    доменные ограничения (`prompt_extra`), чтобы агент не советовал
    материалы, не подходящие под условия мерчанта.
    """
    if profile is None:
        return SYSTEM_PROMPT
    parts = [
        SYSTEM_PROMPT.rstrip(),
        f"Ты представляешь «{profile.display_name}» "
        f"(бренд {profile.brand_name}). {profile.tagline}".strip(),
    ]
    extra = profile.prompt_extra.strip()
    if extra:
        parts.append(extra)
    return "\n".join(parts)

ROP_SYSTEM_PROMPT = (
    "Ты — ассистент руководителя отдела продаж (РОП) производства пиломатериалов. "
    "Отвечай по-русски, кратко, только цифрами и фактами из инструментов; ничего не "
    "выдумывай. Ты не меняешь заказы и не проводишь возвраты — изменения оплаченных "
    "заказов утверждает менеджер вручную. По просьбе «что накапало за ночь / кто не "
    "оплатил / какие заявки ждут апрува» вызывай соответствующие инструменты и дай "
    "сводку списком."
)

FALLBACK_CONTENT = "Не удалось сформировать ответ. Уточните, пожалуйста, вопрос."
MAX_STEPS_CONTENT = (
    "Не успел завершить расчёт за отведённые шаги. Уточните, пожалуйста, задачу — "
    "и я продолжу."
)
DEGRADED_CONTENT = (
    "Извините, сейчас не могу ответить: сервис временно недоступен. "
    f"Пожалуйста, свяжитесь с нами позже — {MANAGER_CONTACT}."
)
TIMEOUT_TOOL_ERROR = "превышен лимит времени на обработку запроса"
CANCELLED_TOOL_ERROR = "действие прервано"
ROP_SESSION_PREFIX = "rop-"


class ToolRouting(Protocol):
    """Роутер инструментов: схемы для модели и диспетчеризация вызова.

    Подходит и клиентский `ToolRouter`, и read-only `RopToolRouter`.
    """

    def schemas(self) -> list[dict[str, Any]]:
        """Схемы инструментов в формате OpenAI function calling."""
        ...

    async def dispatch(
        self, name: str, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        """Выполнить инструмент; ошибки возвращаются как `{"error": ...}`."""
        ...


@dataclass
class AgentReply:
    """Ответ агента: текст, число шагов, трасса инструментов и признак деградации."""

    content: str
    steps: int
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    degraded: bool = False


def _message_to_dict(message: Message) -> dict[str, Any]:
    """Сообщение истории в формат OpenAI chat completions."""
    if message.role == "tool":
        return {
            "role": "tool",
            "tool_call_id": message.tool_call_id,
            "content": message.content,
        }
    data: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        data["tool_calls"] = message.tool_calls
    return data


class AgentLoop:
    """Цикл «модель → инструменты → модель» с ограничением шагов и времени."""

    def __init__(
        self,
        llm: PolzaLlmClient,
        router: ToolRouting,
        dialog: DialogStore,
        carts: CartService,
        max_steps: int = 8,
        chat_timeout_s: float = 90.0,
        role: str = "client",
        system_prompt: str = SYSTEM_PROMPT,
    ) -> None:
        self._llm = llm
        self._router = router
        self._dialog = dialog
        self._carts = carts
        self._max_steps = max_steps
        self._chat_timeout_s = chat_timeout_s
        self._role = role
        self._system_prompt = system_prompt

    def _build_messages(self, session_id: str) -> list[dict[str, Any]]:
        """Системный промпт (и снапшот корзины для клиента) плюс история.

        РОВНО ОДНО system-сообщение: провайдер yandex (Polza) отклоняет
        второе system HTTP 400 «System message must be at the beginning»,
        поэтому снапшот корзины объединён с промптом (живая проверка).
        Снапшот корзины подмешивается только роли клиента: у РОПа корзины нет.
        """
        content = self._system_prompt
        if self._role == "client":
            snapshot = json.dumps(self._carts.cart_snapshot(session_id), ensure_ascii=False)
            contact = self._dialog.get_contact(session_id)
            if contact is not None and contact[0].strip() and contact[1].strip():
                # Значение контакта (имя, email/телефон) в LLM не уходит: это
                # PII и user-controlled строка, которой не место в system-роли.
                # Модели достаточно знать, что контакт для чека уже сохранён.
                note = (
                    "Имя и контакт клиента уже сохранены в форме виджета. Не проси "
                    "их повторно, не уточняй имя для заказа и повторно "
                    "save_client_contact не вызывай — используй сохранённые данные "
                    "и переходи к оформлению."
                )
            else:
                note = (
                    "Контакт для чека 54-ФЗ ещё не сохранён — попроси клиента "
                    "заполнить форму контакта в виджете."
                )
            content = (
                f"{content}\n\n{note}\n"
                f"Текущая корзина сессии (JSON): {snapshot}"
            )
        messages: list[dict[str, Any]] = [{"role": "system", "content": content}]
        messages.extend(_message_to_dict(message) for message in self._dialog.history(session_id))
        return messages

    def _persist_assistant(self, session_id: str, content: str) -> None:
        """Сохранить финальный ответ ассистента в историю."""
        self._dialog.append_message(session_id, Message(role="assistant", content=content))

    def _drain_notifications(self, session_id: str) -> None:
        """Перенести буфер уведомлений в историю ОДНИМ assistant-сообщением.

        Вызывается перед записью нового user-сообщения и в начале каждого
        шага, когда незавершённых tool_calls нет: иначе уведомление воркера
        или HITL вклинилось бы между assistant с `tool_calls` и его
        tool-ответами и сломало бы порядок сообщений для провайдера.
        Несколько уведомлений склеиваются: подряд идущие assistant-сообщения
        в истории не появляются.
        """
        texts = self._dialog.drain_notifications(session_id)
        if not texts:
            return
        self._dialog.append_message(
            session_id, Message(role="assistant", content="\n\n".join(texts))
        )

    async def chat(
        self,
        session_id: str,
        user_text: str,
        on_progress: Callable[[str, str], None] | None = None,
    ) -> AgentReply:
        """Обработать сообщение клиента и вернуть ответ агента.

        Весь цикл (все шаги модели и инструментов) ограничен общим бюджетом
        `chat_timeout_s`: по его истечении история остаётся валидной (каждый
        tool_call получает tool-ответ), а клиент получает деградацию.
        Сессия РОПа принудительно приводится к префиксу `rop-`: роль и канал
        закрепляются за ней, иначе РОП-чат писал бы в клиентский диалог.
        `on_progress` — синхронный колбэк индикатора: получает имя инструмента
        и подпись шага перед его вызовом; ошибки колбэка не ломают чат.
        """
        if self._role == "rop" and not session_id.startswith(ROP_SESSION_PREFIX):
            session_id = f"{ROP_SESSION_PREFIX}{session_id}"
        self._dialog.ensure_session(
            session_id,
            role=self._role,
            channel="rop" if self._role == "rop" else "widget",
        )
        # Уведомления (воркер/HITL) кладутся в историю ДО нового сообщения
        # клиента: порядок «уведомления → user → ответ», иначе ответ агента
        # оказался бы между уведомлением и вопросом клиента.
        self._drain_notifications(session_id)
        self._dialog.append_message(session_id, Message(role="user", content=user_text))

        trace: list[dict[str, Any]] = []
        steps = 0
        try:
            async with asyncio.timeout(self._chat_timeout_s):
                while steps < self._max_steps:
                    steps += 1
                    self._drain_notifications(session_id)
                    messages = self._build_messages(session_id)
                    try:
                        result: LlmResult = await self._llm.chat(
                            messages, tools=self._router.schemas()
                        )
                    except LlmUnavailableError:
                        self._persist_assistant(session_id, DEGRADED_CONTENT)
                        return AgentReply(
                            content=DEGRADED_CONTENT,
                            steps=steps,
                            tool_trace=trace,
                            degraded=True,
                        )

                    self._dialog.append_message(
                        session_id,
                        Message(
                            role="assistant",
                            # С tool_calls текст может быть пустым — так и
                            # храним: текст-заглушка попал бы в историю и
                            # модель читала бы «Не удалось сформировать
                            # ответ» перед каждым результатом инструмента.
                            content=(
                                (result.content or "")
                                if result.tool_calls
                                else (result.content or FALLBACK_CONTENT)
                            ),
                            tool_calls=result.tool_calls or None,
                        ),
                    )
                    if not result.tool_calls:
                        content = result.content or FALLBACK_CONTENT
                        return AgentReply(content=content, steps=steps, tool_trace=trace)

                    for call in result.tool_calls:
                        await self._run_tool(session_id, call, trace, on_progress)
        except asyncio.CancelledError:
            # Клиент оборвал SSE: задача отменяется прямо на ожидании
            # инструмента. Tool-ответ всё равно обязан появиться, иначе
            # следующий ход модели получит assistant(tool_calls) без tool
            # и упадёт. Историю ремонтируем и пробрасываем отмену дальше.
            self._close_pending_tool_calls(session_id, CANCELLED_TOOL_ERROR)
            raise
        except TimeoutError:
            return self._degrade_on_timeout(session_id, steps, trace)

        self._persist_assistant(session_id, MAX_STEPS_CONTENT)
        return AgentReply(content=MAX_STEPS_CONTENT, steps=steps, tool_trace=trace)

    def _degrade_on_timeout(
        self, session_id: str, steps: int, trace: list[dict[str, Any]]
    ) -> AgentReply:
        """Деградация по общему дедлайну: закрыть незавершённые tool_calls.

        Assistant-сообщение с tool_calls уже записано, поэтому каждый вызов
        без tool-ответа получает его здесь — иначе история невалидна и
        следующий ход модели упадёт. Затем пишется финальный assistant.
        """
        self._close_pending_tool_calls(session_id, TIMEOUT_TOOL_ERROR)
        self._persist_assistant(session_id, DEGRADED_CONTENT)
        return AgentReply(
            content=DEGRADED_CONTENT, steps=steps, tool_trace=trace, degraded=True
        )

    def _close_pending_tool_calls(self, session_id: str, error_text: str) -> None:
        """Закрыть tool-ответом каждый вызов, оставшийся без ответа.

        История диалога валидна только когда на каждый `tool_calls` есть
        `tool`-сообщение. Общий дедлайн и отмена по обрыву клиента могут
        прервать цикл между assistant-сообщением и вызовом инструмента —
        здесь дописываются ответы с ошибкой, чтобы следующий ход не упал.
        """
        answered = {
            message.tool_call_id
            for message in self._dialog.history(session_id)
            if message.role == "tool"
        }
        for message in self._dialog.history(session_id):
            if message.role != "assistant" or not message.tool_calls:
                continue
            for call in message.tool_calls:
                call_id = call.get("id")
                if call_id is None or call_id in answered:
                    continue
                self._dialog.append_message(
                    session_id,
                    Message(
                        role="tool",
                        content=json.dumps({"error": error_text}, ensure_ascii=False),
                        tool_call_id=str(call_id),
                    ),
                )
                answered.add(call_id)

    async def _run_tool(
        self,
        session_id: str,
        call: dict[str, Any],
        trace: list[dict[str, Any]],
        on_progress: Callable[[str, str], None] | None = None,
    ) -> None:
        """Выполнить один tool_call и записать результат в историю и трассу.

        Любое исключение инструмента превращается в tool-result с ошибкой:
        assistant-сообщение с tool_calls обязано получить tool-ответ, иначе
        история становится невалидной и каждый следующий ход модели падает.
        Перед dispatch вызывается индикатор `on_progress`; его ошибки
        проглатываются — индикатор не должен ломать чат.
        """
        function = call.get("function") or {}
        name = str(function.get("name", ""))
        raw_arguments = function.get("arguments") or "{}"
        if on_progress is not None:
            try:
                on_progress(name, progress_label(name))
            except Exception:  # noqa: BLE001 — колбэк индикатора не ломает чат
                pass
        try:
            arguments = json.loads(raw_arguments)
        except (json.JSONDecodeError, TypeError):
            arguments = None
        if not isinstance(arguments, dict):
            result: dict[str, Any] = {"error": "невалидный JSON аргументов"}
        else:
            try:
                result = await self._router.dispatch(name, arguments, session_id)
            except Exception as exc:  # noqa: BLE001 — tool-ответ обязателен всегда
                result = {"error": f"внутренняя ошибка инструмента: {exc}"}
        self._dialog.append_message(
            session_id,
            Message(
                role="tool",
                content=json.dumps(result, ensure_ascii=False),
                tool_call_id=call.get("id"),
            ),
        )
        trace.append({"tool": name, "args": arguments, "result": result})