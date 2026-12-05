"""Клиент Polza LLM (OpenAI-compatible) с жёстким RU-allowlist провайдеров.

152-ФЗ: персональные данные клиентов не должны уходить за пределы РФ.
Флаг RU на уровне модели в каталоге Polza НЕ гарантирует маршрутизацию —
только `provider.only` с `allow_fallbacks: false` фиксирует провайдера.
Поэтому модель, которой нет в `RU_ALLOWLIST`, отклоняется до запроса:
тихий уход в не-RU провайдер в коде невозможен.

В журнал внешних вызовов пишутся только метаданные (модель, провайдер,
гиперпараметры, число сообщений, имена инструментов) — никогда не
содержимое сообщений и не ключ API.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import Settings
from app.observability import log_call
from app.pii import mask_obj_strings, mask_pii

# Модель → RU-провайдер Polza. gpt-oss-120b сюда не входит: RU-провайдера нет.
RU_ALLOWLIST: dict[str, str] = {
    "qwen/qwen3.6-35b-a3b": "yandex",
    "deepseek/deepseek-v3.2": "yandex",
}

DEFAULT_PRIMARY_MODEL = "qwen/qwen3.6-35b-a3b"
DEFAULT_FALLBACK_MODEL = "deepseek/deepseek-v3.2"
DEFAULT_TEMPERATURE = 0.5
DEFAULT_MAX_TOKENS = 4000
MAX_ATTEMPTS = 2
BACKOFF_SECONDS = (1.0,)
DEFAULT_TIMEOUT = 60.0


class LlmError(Exception):
    """Базовая ошибка клиента LLM."""


class LlmNotAllowedError(LlmError):
    """Модель не входит в RU-allowlist; запрос не отправляется."""


class LlmUnavailableError(LlmError):
    """Primary и backup недоступны."""


@dataclass
class LlmResult:
    """Ответ модели: текст, tool_calls и метаданные вызова."""

    content: str
    tool_calls: list[dict[str, Any]]
    model: str
    provider: str
    usage: dict[str, Any] = field(default_factory=dict)
    cost_rub: float = 0.0
    fallback_used: bool = False


def _merge_counts(target: dict[str, int], source: dict[str, int]) -> None:
    """Прибавить счётчики маскирования по категориям."""
    for category, amount in source.items():
        target[category] = target.get(category, 0) + amount


def _mask_tool_arg_strings(obj: Any) -> tuple[Any, dict[str, int]]:
    """Замаскировать аргументы tool_calls / content роли `tool`.

    Голый 11-значный телефон включается только под PII-подобными ключами
    (`contact`, `phone`, …), поэтому hex-id/order_id/uuid4().hex в аргументах
    не портятся. JSON-строка аргументов разбирается и маскируется по ключам,
    затем собирается обратно; не-JSON строка маскируется дефолтом
    (свободный текст: голый телефон не трогаем).
    """
    counts: dict[str, int] = {}
    if isinstance(obj, str):
        try:
            parsed = json.loads(obj)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            masked, found = mask_obj_strings(parsed, include_bare=True)
            _merge_counts(counts, found)
            return json.dumps(masked, ensure_ascii=False), counts
        masked, found = mask_pii(obj)
        _merge_counts(counts, found)
        return masked, counts
    masked, found = mask_obj_strings(obj, include_bare=True)
    _merge_counts(counts, found)
    return masked, counts


def _mask_messages(
    messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Замаскировать исходящие сообщения, не меняя исходную историю.

    Маскируется `content` и строковые аргументы `tool_calls` (структура
    tool_calls остаётся валидной), возвращаются счётчики по категориям.
    Голый 11-значный телефон включается ТОЛЬКО под PII-подобными ключами
    (`contact`, `phone`, …) — и в аргументах `tool_calls`, и в JSON-содержимом
    сообщения роли `tool` (снапшот результата инструмента разбирается и
    маскируется по ключам). Свободный `content` — дефолт: голый рисунок не
    трогаем, чтобы не испортить hex-id/order_id/uuid; форматированный телефон,
    email, ИНН и паспорт маскируются везде.
    """
    counts: dict[str, int] = {}
    result: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            result.append(message)
            continue
        masked_message = dict(message)
        content = masked_message.get("content")
        if isinstance(content, str):
            # Снапшот tool-результата — JSON: голый телефон маскируем по
            # PII-ключам (`client_contact`), hex-id не трогаем. Свободный
            # текст остаётся на дефолте.
            if masked_message.get("role") == "tool":
                masked_content, found = _mask_tool_arg_strings(content)
            else:
                masked_content, found = mask_pii(content)
            masked_message["content"] = masked_content
            _merge_counts(counts, found)
        tool_calls = masked_message.get("tool_calls")
        if isinstance(tool_calls, list):
            masked_calls: list[Any] = []
            for call in tool_calls:
                if not isinstance(call, dict):
                    masked_calls.append(call)
                    continue
                masked_call = dict(call)
                function = masked_call.get("function")
                if isinstance(function, dict):
                    masked_function = dict(function)
                    arguments = masked_function.get("arguments")
                    if arguments is not None:
                        masked_args, found = _mask_tool_arg_strings(arguments)
                        masked_function["arguments"] = masked_args
                        _merge_counts(counts, found)
                    masked_call["function"] = masked_function
                masked_calls.append(masked_call)
            masked_message["tool_calls"] = masked_calls
        result.append(masked_message)
    return result, counts


def _sanitized_params(
    model: str,
    provider: str,
    temperature: float,
    max_tokens: int,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    pii_masked: dict[str, int],
) -> dict[str, Any]:
    """Метаданные запроса для лога без PD: без messages/content и ключа.

    Из данных о маскировании пишутся только счётчики категорий — никакого
    содержимого сообщений.
    """
    tool_names: list[str] = []
    for tool in tools or []:
        function = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(function, dict) and "name" in function:
            tool_names.append(str(function["name"]))
    return {
        "model": model,
        "provider": provider,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "message_count": len(messages),
        "tool_names": tool_names,
        "pii_masked": dict(pii_masked),
    }


class PolzaLlmClient:
    """Клиент Polza: primary → backup, только RU-провайдеры."""

    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._conn = conn
        self._primary = settings.llm_primary_model or DEFAULT_PRIMARY_MODEL
        self._backup = settings.llm_fallback_model or DEFAULT_FALLBACK_MODEL
        self._client = httpx.AsyncClient(
            base_url=settings.polza_base_url,
            headers={
                "Authorization": f"Bearer {settings.polza_api_key}",
                "Content-Type": "application/json",
            },
            timeout=DEFAULT_TIMEOUT,
            transport=transport,
        )

    async def aclose(self) -> None:
        """Закрыть HTTP-клиент."""
        await self._client.aclose()

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = DEFAULT_TEMPERATURE,
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ) -> LlmResult:
        """Выполнить чат-запрос: primary, при сбое — backup, иначе ошибка."""
        # ПД маскируются один раз на исходящий payload; исходная история
        # (аргумент `messages`) не меняется — в БД остаётся оригинал.
        masked_messages, pii_masked = _mask_messages(messages)
        last_error: LlmError | None = None
        for model in (self._primary, self._backup):
            provider = RU_ALLOWLIST.get(model)
            if provider is None:
                message = f"Модель {model} не входит в RU-allowlist; запрос отклонён."
                # Отказ до HTTP-вызова тоже виден в журнале: иначе fail-closed
                # ответ выглядел бы как успешный вызов без записи.
                log_call(
                    self._conn,
                    service="llm",
                    tool_name=model,
                    params={"model": model, "provider": None},
                    latency_ms=0,
                    status="error",
                    fallback_used=model != self._primary,
                    error_text=message,
                )
                raise LlmNotAllowedError(message)
            try:
                return await self._chat_once(
                    model,
                    provider,
                    masked_messages,
                    tools,
                    temperature,
                    max_tokens,
                    pii_masked,
                )
            except LlmUnavailableError as exc:
                last_error = exc
                continue
        raise last_error or LlmUnavailableError("Все RU-модели недоступны")

    async def _chat_once(
        self,
        model: str,
        provider: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
        pii_masked: dict[str, int],
    ) -> LlmResult:
        """Один вызов модели с повторами на сеть/429/5xx и записью в лог."""
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "provider": {"only": [provider], "allow_fallbacks": False},
        }
        if tools:
            body["tools"] = tools
        params = _sanitized_params(
            model, provider, temperature, max_tokens, messages, tools, pii_masked
        )
        fallback_used = model != self._primary
        started = time.monotonic()
        status = "ok"
        error_text: str | None = None
        try:
            payload = await self._post_with_retry(body)
            result = self._parse(payload, model, provider, fallback_used)
            return result
        except (LlmUnavailableError, LlmNotAllowedError) as exc:
            # Отклонение по RU-allowlist — тоже сбой вызова: в журнале error,
            # иначе fail-closed ответ выглядел бы как успешный.
            status, error_text = "error", str(exc)
            raise
        finally:
            latency_ms = int((time.monotonic() - started) * 1000)
            log_call(
                self._conn,
                service="llm",
                tool_name=model,
                params=params,
                latency_ms=latency_ms,
                status=status,
                fallback_used=fallback_used,
                error_text=error_text,
            )

    @staticmethod
    def _error_detail(response: httpx.Response) -> str:
        """Краткая диагностика ошибки Polza для лога: только `error.message`.

        Тело ответа и `metadata.raw` не логируются: они могут эхом нести
        фрагменты запроса (PD клиента). Пустое сообщение — пустая строка.
        """
        try:
            data = response.json()
        except ValueError:
            return ""
        if not isinstance(data, dict):
            return ""
        error = data.get("error")
        if not isinstance(error, dict):
            return ""
        message = str(error.get("message") or "").strip()
        return message[:300]

    async def _post_with_retry(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST /chat/completions с повторами на сеть/429/5xx; 402 — сразу сбой."""
        last_error: LlmUnavailableError | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                response = await self._client.post("/chat/completions", json=body)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = LlmUnavailableError(f"Сеть недоступна: {exc}")
                await self._backoff(attempt)
                continue
            if response.status_code == 402:
                raise LlmUnavailableError("Polza: недостаточно средств (HTTP 402)")
            if response.status_code == 429 or response.status_code >= 500:
                last_error = LlmUnavailableError(
                    f"Polza: HTTP {response.status_code}: {self._error_detail(response)}"
                )
                await self._backoff(attempt)
                continue
            if response.status_code >= 400:
                raise LlmUnavailableError(
                    f"Polza: HTTP {response.status_code}: {self._error_detail(response)}"
                )
            data = response.json()
            if not isinstance(data, dict):
                raise LlmUnavailableError("Polza: ответ не является объектом")
            return data
        raise last_error or LlmUnavailableError("Polza недоступен")

    @staticmethod
    def _parse(
        payload: dict[str, Any], model: str, provider: str, fallback_used: bool
    ) -> LlmResult:
        """Разобрать ответ OpenAI-совместимого API в LlmResult.

        Defense-in-depth по 152-ФЗ: если Polza вернула поле `provider` и оно
        не совпадает с запрошенным RU-провайдером — fail-closed, ответ
        отклоняется. Пока поля нет, поведение не меняется.
        """
        actual_provider = payload.get("provider")
        if actual_provider is not None and str(actual_provider) != provider:
            raise LlmNotAllowedError(
                f"Polza ответила провайдером {actual_provider!r} вместо {provider!r}; "
                "ответ отклонён (RU-allowlist)."
            )
        choices = payload.get("choices") or []
        if not choices:
            raise LlmUnavailableError("Polza: пустой список choices")
        message = choices[0].get("message") or {}
        usage = payload.get("usage") or {}
        cost = usage.get("cost_rub", 0.0)
        try:
            cost_rub = float(cost)
        except (TypeError, ValueError):
            cost_rub = 0.0
        return LlmResult(
            content=str(message.get("content") or ""),
            tool_calls=list(message.get("tool_calls") or []),
            model=model,
            provider=provider,
            usage=usage,
            cost_rub=cost_rub,
            fallback_used=fallback_used,
        )

    @staticmethod
    async def _backoff(attempt: int) -> None:
        """Пауза перед повтором."""
        if attempt < len(BACKOFF_SECONDS):
            await asyncio.sleep(BACKOFF_SECONDS[attempt])