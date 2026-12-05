"""Клиент REST API ЮKassa: возвраты, история возвратов и просмотр платежа.

Возвраты доступны только через REST API — в MCP-сервере их нет. REST также
служит запасным каналом: историю возвратов и платёж можно прочитать здесь,
если MCP недоступен.

Ключевой инвариант денежного пути: успех никогда не фейкуется. Любой сбой
сети, таймаут, 429 или 5xx после исчерпания повторов поднимает
`RestUnavailableError`; неверный запрос (4xx) — `RestRejectedError` без
повтора. Повтор `create_refund` всегда идёт с тем же `Idempotence-Key`,
поэтому сервер не создаст второй возврат.

Каждый HTTP-вызов пишется в `external_call_logs` через
`observability.log_call`; заголовок Authorization в параметры не попадает.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx

from app.config import Settings
from app.observability import log_call

MAX_DESCRIPTION_LEN = 128
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1.0, 2.0)
DEFAULT_TIMEOUT = 30.0
MAX_ERROR_TEXT_LEN = 300
MIN_REFUND_LIMIT = 1
MAX_REFUND_LIMIT = 100
USER_AGENT = "lumber-backend/0.1"


class RestError(Exception):
    """Базовая ошибка клиента REST API ЮKassa."""


class RestUnavailableError(RestError):
    """Сервис недоступен: сеть, таймаут, 429 или 5xx после исчерпания повторов."""


class RestRejectedError(RestError):
    """Запрос отклонён (4xx): он неверен, повторять бессмысленно."""


class RestNotConfiguredError(RestError):
    """Не заданы shop_id или секрет API — HTTP-вызов не выполняется."""


@dataclass
class RefundResult:
    """Нормализованный возврат ЮKassa из ответа REST API."""

    id: str
    payment_id: str
    status: str
    amount_value: str
    currency: str
    created_at: str
    description: str
    raw: dict[str, Any] = field(default_factory=dict)


def _format_amount(amount_rub: Decimal | str) -> str:
    """Сумма строкой с двумя знаками после точки (как требует REST API)."""
    return f"{Decimal(str(amount_rub)):.2f}"


def _truncate_description(description: str) -> str:
    """Обрезать описание до лимита REST API (128 символов)."""
    return description[:MAX_DESCRIPTION_LEN]


def _parse_refund(payload: dict[str, Any]) -> RefundResult:
    """Собрать RefundResult из ответа REST API; отсутствующие поля терпим."""
    amount = payload.get("amount") or {}
    return RefundResult(
        id=str(payload.get("id", "")),
        payment_id=str(payload.get("payment_id", "")),
        status=str(payload.get("status", "")),
        amount_value=str(amount.get("value", "")),
        currency=str(amount.get("currency", "")),
        created_at=str(payload.get("created_at", "")),
        description=str(payload.get("description", "")),
        raw=payload,
    )


def _error_text(response: httpx.Response) -> str:
    """Текст ошибки из тела ЮKassa `{type, code, description, parameter}`.

    Обрезается до 300 символов; нечитаемое тело заменяется кодом HTTP.
    """
    try:
        payload = response.json()
    except (json.JSONDecodeError, ValueError):
        return f"HTTP {response.status_code}"
    if not isinstance(payload, dict):
        return f"HTTP {response.status_code}"
    parts = [
        str(payload.get(key, "")).strip()
        for key in ("code", "description", "parameter")
        if payload.get(key)
    ]
    text = ": ".join(part for part in parts if part) or f"HTTP {response.status_code}"
    return text[:MAX_ERROR_TEXT_LEN]


class YooKassaRestClient:
    """Клиент REST API ЮKassa: возвраты, история возвратов и платёж."""

    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._conn = conn
        self._shop_id = settings.yookassa_shop_id
        self._secret = settings.yookassa_api_secret
        credentials = f"{self._shop_id}:{self._secret}".encode()
        token = base64.b64encode(credentials).decode("ascii")
        self._client = httpx.AsyncClient(
            base_url=settings.yookassa_api_base_url,
            headers={
                "Authorization": f"Basic {token}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            timeout=DEFAULT_TIMEOUT,
            transport=transport,
        )

    async def aclose(self) -> None:
        """Закрыть HTTP-клиент."""
        await self._client.aclose()

    def _ensure_configured(self) -> None:
        """Проверить реквизиты до HTTP-вызова."""
        if not self._shop_id or not self._secret:
            raise RestNotConfiguredError(
                "Не заданы YOOKASSA_SHOP_ID и YOOKASSA_API_SECRET: "
                "REST API ЮKassa недоступен."
            )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        tool_name: str,
        params: dict[str, Any],
        json_body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Выполнить HTTP-запрос с записью в журнал внешних вызовов."""
        started = time.monotonic()
        status = "ok"
        error_text: str | None = None
        try:
            response = await self._client.request(
                method, path, json=json_body, params=query, headers=headers
            )
            if response.status_code == 429 or response.status_code >= 500:
                raise RestUnavailableError(
                    f"{tool_name}: HTTP {response.status_code}"
                )
            if response.status_code >= 400:
                raise RestRejectedError(f"{tool_name}: {_error_text(response)}")
            return self._decode(response, tool_name)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            status = "unavailable"
            error_text = f"Сеть недоступна: {exc}"
            raise RestUnavailableError(f"{tool_name}: сеть недоступна: {exc}") from exc
        except httpx.HTTPError as exc:
            # Прочие сбои httpx (некорректный URL, обрыв протокола) — тоже
            # недоступность: наружу уходит только RestError, не httpx.
            status = "unavailable"
            error_text = f"Сбой HTTP: {exc}"
            raise RestUnavailableError(f"{tool_name}: сбой HTTP: {exc}") from exc
        except RestUnavailableError as exc:
            status = "unavailable"
            error_text = str(exc)
            raise
        except RestRejectedError as exc:
            status = "rejected"
            error_text = str(exc)
            raise
        except RestError as exc:
            status = "error"
            error_text = str(exc)
            raise
        finally:
            latency_ms = int((time.monotonic() - started) * 1000)
            log_call(
                self._conn,
                service="yookassa_rest",
                tool_name=tool_name,
                params=params,
                latency_ms=latency_ms,
                status=status,
                fallback_used=False,
                error_text=error_text,
            )

    @staticmethod
    def _decode(response: httpx.Response, tool_name: str) -> dict[str, Any]:
        """Разобрать JSON-ответ в dict."""
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise RestError(f"{tool_name}: некорректный JSON в ответе") from exc
        if not isinstance(payload, dict):
            raise RestError(f"{tool_name}: ответ не является объектом")
        return payload

    async def _retry(
        self,
        method: str,
        path: str,
        *,
        tool_name: str,
        params: dict[str, Any],
        json_body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Запрос с повторами на недоступность (1с, 2с); 4xx не повторяется."""
        last_error: RestError | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                return await self._request(
                    method,
                    path,
                    tool_name=tool_name,
                    params=params,
                    json_body=json_body,
                    query=query,
                    headers=headers,
                )
            except RestUnavailableError as exc:
                last_error = exc
                await self._backoff(attempt)
        raise last_error or RestUnavailableError(f"{tool_name} недоступен")

    @staticmethod
    async def _backoff(attempt: int) -> None:
        """Пауза перед повтором: 1с, затем 2с."""
        if attempt < len(BACKOFF_SECONDS):
            await asyncio.sleep(BACKOFF_SECONDS[attempt])

    async def create_refund(
        self,
        payment_id: str,
        amount_rub: Decimal | str,
        idempotence_key: str,
        description: str = "",
        *,
        receipt: dict[str, Any] | None = None,
    ) -> RefundResult:
        """Создать возврат; повтор всегда с тем же `Idempotence-Key`.

        `receipt` попадает в тело только если задан — без него запрос
        побайтно совпадает с прежним.
        """
        self._ensure_configured()
        body: dict[str, Any] = {
            "payment_id": payment_id,
            "amount": {"value": _format_amount(amount_rub), "currency": "RUB"},
            "description": _truncate_description(description),
        }
        if receipt is not None:
            body["receipt"] = receipt
        payload = await self._retry(
            "POST",
            "/refunds",
            tool_name="create_refund",
            params=body,
            json_body=body,
            headers={"Idempotence-Key": idempotence_key},
        )
        return _parse_refund(payload)

    async def list_refunds(
        self, payment_id: str | None = None, limit: int = 20
    ) -> dict[str, Any]:
        """История возвратов; возвращает `{items, next_cursor}`."""
        self._ensure_configured()
        bounded_limit = max(MIN_REFUND_LIMIT, min(MAX_REFUND_LIMIT, limit))
        query: dict[str, Any] = {"limit": bounded_limit}
        if payment_id is not None:
            query["payment_id"] = payment_id
        payload = await self._retry(
            "GET",
            "/refunds",
            tool_name="list_refunds",
            params=query,
            query=query,
        )
        items = payload.get("items")
        next_cursor = payload.get("next_cursor")
        return {
            "items": items if isinstance(items, list) else [],
            "next_cursor": str(next_cursor) if next_cursor else None,
        }

    async def get_payment(self, payment_id: str) -> dict[str, Any]:
        """Получить платёж по идентификатору (запасной канал при сбое MCP)."""
        self._ensure_configured()
        return await self._retry(
            "GET",
            f"/payments/{quote(payment_id, safe='')}",
            tool_name="get_payment",
            params={"payment_id": payment_id},
        )