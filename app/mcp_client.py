"""Тонкий клиент MCP-сервера ЮKassa поверх httpx (Streamable HTTP, JSON-RPC 2.0).

Сервер stateless: `initialize` отвечает HTTP 200 без `mcp-session-id`, но
клиент обрабатывает session-id защитно (если сервер его вернёт — сохраняет
и шлёт в `Mcp-Session-Id`). Ошибка операции приходит как `isError: true`
внутри `result` при HTTP 200 — HTTP-код не говорит об успехе.

Ключевой инвариант денежного пути: при неоднозначном сбое `create_payment`
(таймаут, сеть, 5xx) платёж мог уже создаться, поэтому перед повтором
клиент сверяет `get_payments` по `description` и сумме и возвращает
найденный платёж вместо создания второго.

Каждый вызов инструмента пишется в `external_call_logs` через
`observability.log_call`; токен живёт только в заголовке и в лог не попадает.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx

from app.config import Settings
from app.observability import log_call

PROTOCOL_VERSION = "2025-03-26"
CLIENT_INFO = {"name": "lumber-backend", "version": "0.1"}
MAX_DESCRIPTION_LEN = 128
# Основание возврата: MCP допускает до 250 символов (в отличие от 128 у платежа).
MAX_REFUND_DESCRIPTION_LEN = 250
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1.0, 2.0)
# Проверено на тестовом магазине: `get_payments` отдаёт созданные платежи
# с задержкой около 10 с (серверное кэширование списка). После неоднозначного сбоя
# create_payment ждём этот лаг и сверяемся ещё раз, иначе повтор создал бы
# второй платёж, которого пока нет в выдаче.
DEDUP_LAG_SECONDS = 10.0
DEFAULT_TIMEOUT = 30.0


class McpError(Exception):
    """Базовая ошибка клиента MCP."""


class McpForbiddenError(McpError):
    """Операция запрещена сервером (`forbidden`); повторять бессмысленно."""


class McpToolError(McpError):
    """Инструмент вернул `isError: true` по иной причине, чем forbidden."""


class McpUnavailableError(McpError):
    """Сервис недоступен: сеть, таймаут или 5xx после исчерпания повторов."""


class McpRateLimitedError(McpUnavailableError):
    """HTTP 429: запрос точно не обработан, повтор безопасен без сверки.

    Для `create_payment` это значит «повторять без листинга»; для
    `create_refund` вызывающий (HITL) всё равно идёт сверкой без повтора —
    консервативно, потому что идемпотентности у возврата нет.
    """


class McpRpcError(McpError):
    """JSON-RPC-ошибка на уровне протокола (поле `error` в ответе)."""


@dataclass
class PaymentResult:
    """Нормализованный платёж ЮKassa из ответа MCP."""

    id: str
    status: str
    amount_value: str
    currency: str
    confirmation_url: str | None
    description: str
    created_at: str
    raw: dict[str, Any] = field(default_factory=dict)
    payment_method_id: str | None = None


@dataclass
class RefundResult:
    """Нормализованный возврат ЮKassa из ответа MCP create_refund."""

    id: str
    payment_id: str
    status: str
    amount_value: str
    currency: str
    created_at: str
    description: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


def _format_amount(amount_rub: Decimal | float | str) -> str:
    """Сумма строкой с двумя знаками после точки (как требует MCP)."""
    return f"{Decimal(str(amount_rub)):.2f}"


def _same_amount(left: Any, right: Any) -> bool:
    """Суммы равны численно, с точностью до копейки.

    ЮKassa отдаёт сумму строкой (`"7084.0"`), сверка приходит из локального
    расчёта (`"7084.00"` или число `7084`), поэтому сравнивать строки нельзя:
    значения приводятся к Decimal и квантуются до двух знаков.
    """
    try:
        return Decimal(str(left)).quantize(Decimal("0.01")) == Decimal(
            str(right)
        ).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return False


def _truncate_description(description: str) -> str:
    """Обрезать описание до лимита MCP (128 символов)."""
    return description[:MAX_DESCRIPTION_LEN]


def _parse_payment(payload: dict[str, Any]) -> PaymentResult:
    """Собрать PaymentResult из structuredContent; отсутствующие поля терпим."""
    amount = payload.get("amount") or {}
    payment_method = payload.get("payment_method") or {}
    method_id = payment_method.get("id") if isinstance(payment_method, dict) else None
    return PaymentResult(
        id=str(payload.get("id", "")),
        status=str(payload.get("status", "")),
        amount_value=str(amount.get("value", "")),
        currency=str(amount.get("currency", "")),
        confirmation_url=payload.get("confirmation_url"),
        description=str(payload.get("description", "")),
        created_at=str(payload.get("created_at", "")),
        raw=payload,
        payment_method_id=str(method_id) if method_id else None,
    )


def _parse_refund(payload: dict[str, Any]) -> RefundResult:
    """Собрать RefundResult из structuredContent; отсутствующие поля терпим."""
    amount = payload.get("amount") or {}
    description = payload.get("description")
    return RefundResult(
        id=str(payload.get("id", "")),
        payment_id=str(payload.get("payment_id", "")),
        status=str(payload.get("status", "")),
        amount_value=str(amount.get("value", "")),
        currency=str(amount.get("currency", "")),
        created_at=str(payload.get("created_at", "")),
        description=str(description) if description is not None else None,
        raw=payload,
    )


def _extract_sse_data(text: str) -> str:
    """Извлечь полезную нагрузку из SSE-потока: последняя строка `data:`."""
    data_lines = [
        line[len("data:") :].strip()
        for line in text.splitlines()
        if line.startswith("data:")
    ]
    if not data_lines:
        raise McpRpcError("SSE-ответ без строк data:")
    return data_lines[-1]


def _is_forbidden(text: str) -> bool:
    """Текст ошибки инструмента означает запрет операции."""
    return "forbidden" in text.lower()


class YooKassaMcpClient:
    """Клиент MCP ЮKassa: initialize, tools/list и три платёжных инструмента."""

    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._conn = conn
        # URL хранится целиком и шлётся как есть: `base_url` в httpx добавляет
        # завершающий слэш (`/hackathon` → `/hackathon/`), а сервер ЮKassa
        # отвечает на такой путь 404.
        self._url = settings.yookassa_mcp_url.rstrip("/")
        self._client = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {settings.yookassa_mcp_token}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            timeout=DEFAULT_TIMEOUT,
            transport=transport,
        )
        self._initialized = False
        self._session_id: str | None = None
        self._rpc_id = 0

    async def aclose(self) -> None:
        """Закрыть HTTP-клиент."""
        await self._client.aclose()

    # --- протокол ---------------------------------------------------------

    def _next_id(self) -> int:
        """Следующий идентификатор JSON-RPC-запроса."""
        self._rpc_id += 1
        return self._rpc_id

    def _headers(self) -> dict[str, str]:
        """Заголовки запроса; session-id добавляется, если сервер его выдал."""
        if self._session_id:
            return {"Mcp-Session-Id": self._session_id}
        return {}

    def _remember_session(self, response: httpx.Response) -> None:
        """Сохранить session-id из ответа, если сервер его прислал."""
        session_id = response.headers.get("mcp-session-id")
        if session_id:
            self._session_id = session_id

    async def _ensure_initialized(self) -> None:
        """Один раз выполнить initialize и notifications/initialized."""
        if self._initialized:
            return
        await self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        )
        await self._notify("notifications/initialized")
        self._initialized = True

    async def _notify(self, method: str) -> None:
        """Отправить JSON-RPC-уведомление (без id); ответ не разбираем."""
        try:
            response = await self._client.post(
                self._url,
                json={"jsonrpc": "2.0", "method": method},
                headers=self._headers(),
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise McpUnavailableError(f"Сеть недоступна при {method}: {exc}") from exc
        self._remember_session(response)
        if response.status_code >= 500:
            raise McpUnavailableError(f"{method}: HTTP {response.status_code}")

    async def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Выполнить JSON-RPC-запрос и вернуть поле `result`."""
        body = {"jsonrpc": "2.0", "id": self._next_id(), "method": method, "params": params}
        try:
            response = await self._client.post(
                self._url, json=body, headers=self._headers()
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise McpUnavailableError(f"Сеть недоступна при {method}: {exc}") from exc
        self._remember_session(response)
        if response.status_code >= 500:
            raise McpUnavailableError(f"{method}: HTTP {response.status_code}")
        if response.status_code == 429:
            raise McpRateLimitedError(f"{method}: HTTP 429")
        if response.status_code >= 400:
            raise McpRpcError(f"{method}: HTTP {response.status_code}")
        payload = self._decode(response)
        if "error" in payload and payload["error"] is not None:
            error = payload["error"]
            message = error.get("message", "") if isinstance(error, dict) else str(error)
            raise McpRpcError(f"{method}: {message}")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise McpRpcError(f"{method}: ответ без result")
        return result

    @staticmethod
    def _decode(response: httpx.Response) -> dict[str, Any]:
        """Разобрать JSON-ответ или SSE-поток в dict."""
        content_type = response.headers.get("content-type", "")
        text = response.text
        if "text/event-stream" in content_type:
            text = _extract_sse_data(text)
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise McpRpcError(f"Некорректный JSON в ответе: {exc}") from exc
        if not isinstance(payload, dict):
            raise McpRpcError("Ответ JSON-RPC не является объектом")
        return payload

    # --- инструменты ------------------------------------------------------

    async def _call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Вызвать инструмент, разобрать isError и вернуть полезный результат."""
        await self._ensure_initialized()
        result = await self._rpc("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            text = self._content_text(result)
            if _is_forbidden(text):
                raise McpForbiddenError(text or "forbidden")
            raise McpToolError(text or "Ошибка инструмента MCP")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        text = self._content_text(result)
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise McpToolError(f"Не удалось разобрать content инструмента {name}") from exc
        if not isinstance(parsed, dict):
            raise McpToolError(f"content инструмента {name} не является объектом")
        return parsed

    @staticmethod
    def _content_text(result: dict[str, Any]) -> str:
        """Склеить текстовые блоки content ответа инструмента."""
        content = result.get("content") or []
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "\n".join(parts)

    async def _logged_call(
        self, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Вызвать инструмент с записью в журнал внешних вызовов.

        Отмена (дедлайн чата) пишется статусом `cancelled` и пробрасывается
        дальше: исход вызова неизвестен, и вызывающий обязан это учесть.
        """
        started = time.monotonic()
        status = "ok"
        error_text: str | None = None
        try:
            return await self._call_tool(name, arguments)
        except asyncio.CancelledError:
            # Дедлайн чата оборвал вызов: исход неизвестен, но вызов был.
            status, error_text = "cancelled", "вызов отменён (дедлайн)"
            raise
        except McpForbiddenError as exc:
            status, error_text = "forbidden", str(exc)
            raise
        except McpUnavailableError as exc:
            status, error_text = "unavailable", str(exc)
            raise
        except McpError as exc:
            status, error_text = "error", str(exc)
            raise
        finally:
            latency_ms = int((time.monotonic() - started) * 1000)
            log_call(
                self._conn,
                service="mcp",
                tool_name=name,
                params=arguments,
                latency_ms=latency_ms,
                status=status,
                fallback_used=False,
                error_text=error_text,
            )

    async def list_tools(self) -> list[dict[str, Any]]:
        """Список инструментов сервера (`tools/list`)."""
        await self._ensure_initialized()
        last_error: McpError | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                result = await self._rpc("tools/list", {})
            except McpUnavailableError as exc:
                last_error = exc
                await self._backoff(attempt)
                continue
            tools = result.get("tools")
            return tools if isinstance(tools, list) else []
        raise last_error or McpUnavailableError("tools/list недоступен")

    async def create_payment(
        self,
        amount_rub: Decimal | str,
        description: str,
        *,
        receipt: dict[str, Any] | None = None,
        save_payment_method: Literal["required", "optional", "none"] | None = None,
    ) -> PaymentResult:
        """Создать платёж; при неоднозначном сбое сверять существующие платежи.

        `receipt` и `save_payment_method` попадают в arguments только если
        заданы: без них тело запроса побайтно совпадает с прежним.
        """
        value = _format_amount(amount_rub)
        short_description = _truncate_description(description)
        arguments: dict[str, Any] = {
            "amount": {"value": value, "currency": "RUB"},
            "description": short_description,
        }
        if receipt is not None:
            arguments["receipt"] = receipt
        if save_payment_method is not None:
            arguments["save_payment_method"] = save_payment_method
        last_error: McpError | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                payload = await self._logged_call("create_payment", arguments)
                return _parse_payment(payload)
            except (McpForbiddenError, McpToolError, McpRpcError):
                raise
            except McpRateLimitedError as exc:
                # 429: сервер запрос не обработал — повтор без сверки списка.
                last_error = exc
                await self._backoff(attempt)
            except McpUnavailableError as exc:
                last_error = exc
                existing = await self.reconcile_with_lag(short_description, value)
                if existing is not None:
                    return existing
                await self._backoff(attempt)
        raise last_error or McpUnavailableError("create_payment недоступен")

    async def reconcile_with_lag(
        self, description: str, value: str, *, strict: bool = False
    ) -> PaymentResult | None:
        """Найти платёж с учётом лага листинга (повторный поиск после паузы).

        Проверено на тестовом магазине: `get_payments` отдаёт только что
        созданные платежи с задержкой ~10 с. Одиночная сверка сразу после
        неоднозначного сбоя может их не увидеть, и повтор создаст второй
        платёж. Поэтому результат «не найдено» перепроверяется после паузы
        `DEDUP_LAG_SECONDS`. Ошибка сверки при `strict=True` пробрасывается
        сразу, без паузы: исход проверить нельзя.
        """
        existing = await self.find_existing_payment(description, value, strict=strict)
        if existing is None:
            await asyncio.sleep(DEDUP_LAG_SECONDS)
            existing = await self.find_existing_payment(
                description, value, strict=strict
            )
        return existing

    async def find_existing_payment(
        self, description: str, value: str, *, strict: bool = False
    ) -> PaymentResult | None:
        """Найти уже созданный платёж по описанию и сумме (защита от дубля).

        `strict=True` — ошибка сверки (MCP недоступен) пробрасывается как
        `McpError`, а не глотается: вызывающему в денежном пути важно знать,
        что исход проверить нельзя. Сумма сравнивается численно (`_same_amount`).
        """
        try:
            listing = await self.get_payments(limit=20)
        except McpError:
            if strict:
                raise
            return None
        items = listing.get("items") or []
        for item in items:
            if not isinstance(item, dict):
                continue
            amount = item.get("amount") or {}
            if item.get("description") == description and _same_amount(
                amount.get("value", ""), value
            ):
                return _parse_payment(item)
        return None

    async def get_payment(self, payment_id: str) -> PaymentResult:
        """Получить платёж по идентификатору."""
        payload = await self._retry_tool("get_payment", {"id": payment_id})
        return _parse_payment(payload)

    async def get_payments(
        self, status: str | None = None, limit: int = 10, **filters: Any
    ) -> dict[str, Any]:
        """Список платежей с фильтрами; возвращает `{items, next_cursor?}`."""
        arguments: dict[str, Any] = {"limit": limit}
        if status is not None:
            arguments["status"] = status
        arguments.update(filters)
        return await self._retry_tool("get_payments", arguments)

    async def create_refund(
        self,
        payment_id: str,
        amount_rub: Decimal | float,
        description: str | None = None,
        *,
        receipt: dict[str, Any] | None = None,
    ) -> RefundResult:
        """Создать полный или частичный возврат платежа.

        Возврат денег не идемпотентен, поэтому метод НЕ повторяет вызов
        вслепую: `McpForbiddenError`/`McpToolError`/`McpUnavailableError`
        пробрасываются как есть (единственный вызов инструмента, без retry).
        Вызывающий сам решает, сверять ли уже созданный возврат.
        """
        value = _format_amount(amount_rub)
        arguments: dict[str, Any] = {
            "payment_id": payment_id,
            "amount": {"value": value, "currency": "RUB"},
        }
        if description is not None:
            arguments["description"] = description[:MAX_REFUND_DESCRIPTION_LEN]
        if receipt is not None:
            arguments["receipt"] = receipt
        payload = await self._logged_call("create_refund", arguments)
        return _parse_refund(payload)

    async def get_receipts(
        self,
        *,
        payment_id: str | None = None,
        refund_id: str | None = None,
        status: str | None = None,
        limit: int = 10,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Список чеков с фильтрами; возвращает `{items, next_cursor?}`.

        Схема MCP допускает только один идентификатор: `payment_id` ИЛИ
        `refund_id`. Оба сразу — ошибка валидации до HTTP-вызова. `limit` —
        от 1 до 100; `cursor` — `next_cursor` из предыдущего ответа (фильтры
        должны совпадать), иначе снова первый фрагмент.
        """
        if payment_id is not None and refund_id is not None:
            raise ValueError(
                "get_receipts: передайте только payment_id или refund_id, не оба сразу"
            )
        if not 1 <= limit <= 100:
            raise ValueError("get_receipts: limit должен быть в диапазоне 1..100")
        arguments: dict[str, Any] = {"limit": limit}
        if payment_id is not None:
            arguments["payment_id"] = payment_id
        if refund_id is not None:
            arguments["refund_id"] = refund_id
        if status is not None:
            arguments["status"] = status
        if cursor is not None:
            arguments["cursor"] = cursor
        return await self._retry_tool("get_receipts", arguments)

    async def _retry_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Вызов инструмента с повторами на сеть/429/5xx (без сверки)."""
        last_error: McpError | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                return await self._logged_call(name, arguments)
            except McpUnavailableError as exc:
                last_error = exc
                await self._backoff(attempt)
        raise last_error or McpUnavailableError(f"{name} недоступен")

    @staticmethod
    async def _backoff(attempt: int) -> None:
        """Пауза перед повтором: 1с, затем 2с."""
        if attempt < len(BACKOFF_SECONDS):
            await asyncio.sleep(BACKOFF_SECONDS[attempt])
