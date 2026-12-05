"""Адаптер JSON API МойСклад (remap 1.2): товары, остатки, заказы, документы.

Клиент thin-слой над httpx, в стиле `yookassa_rest.py`: те же повторы на
429/5xx/сеть, те же гарантии денежного пути (успех не фейкуется) и запись
каждого вызова в `external_call_logs` через `observability.log_call`.

Особенности API МойСклад, зашитые здесь:
- `Accept-Encoding` ровно `gzip`: сервер отвечает 415 на `gzip, deflate`.
- Все цены — в копейках: `salePrices.value` и `price` позиций отправляются
  умноженными на 100 и читаются обратно делением на 100.
- Товар в позиции заказа — поле `assortment` (`type: product`), не `product`.
- Остаток `report/stock/all` отдаёт `quantity` как уже доступный (stock−reserve):
  пересчитывать нельзя, берём как есть.
- При 429 сервер шлёт `X-Lognex-Retry-After` в миллисекундах, стандартного
  `Retry-After` нет.

Токен живёт только в заголовке Authorization и в лог не попадает.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import quote

import httpx

from app.observability import log_call

DEFAULT_BASE_URL = "https://api.moysklad.ru/api/remap/1.2"
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1.0, 2.0)
MAX_ERROR_TEXT_LEN = 300
CONNECT_TIMEOUT = 10.0
READ_TIMEOUT = 60.0
STOCK_PAGE_LIMIT = 1000


class MoySkladError(Exception):
    """Базовая ошибка клиента МойСклад."""


class MoySkladNotConfiguredError(MoySkladError):
    """Не задан токен API — HTTP-вызов не выполняется."""


class MoySkladApiError(MoySkladError):
    """Запрос отклонён (4xx): тело `errors` без токена, повтор бессмыслен."""


class MoySkladUnavailableError(MoySkladError):
    """Сервис недоступен: сеть, таймаут, 429 или 5xx после исчерпания повторов."""

    def __init__(self, message: str, retry_after_ms: int | None = None) -> None:
        super().__init__(message)
        self.retry_after_ms = retry_after_ms


@dataclass(frozen=True)
class MSOrderPosition:
    """Позиция заказа: артикул, количество, цена за штуку в рублях и резерв."""

    article: str
    quantity: int
    price_rub: Decimal | float | int
    reserve: int = 0


def rub_to_kopeks(value: Decimal | float | int) -> int:
    """Перевести рубли в копейки (округление половины вверх)."""
    return int(
        (Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )


def _row_list(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Список `rows` из ответа API; отсутствующие/битые строки отбрасываются."""
    rows = payload.get("rows")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _next_href(payload: dict[str, Any]) -> str | None:
    """Ссылка на следующую страницу (`meta.nextHref`) или None."""
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        return None
    href = meta.get("nextHref")
    return str(href) if href else None


def _object_href(obj: dict[str, Any], fallback: str) -> str:
    """href объекта из его `meta`, иначе собранный по шаблону."""
    meta = obj.get("meta")
    if isinstance(meta, dict):
        href = meta.get("href")
        if href:
            return str(href)
    return fallback


def _meta(href: str, type_: str) -> dict[str, Any]:
    """Полный meta-объект МойСклад для ссылки на сущность."""
    return {
        "meta": {"href": href, "type": type_, "mediaType": "application/json"}
    }


def _error_text(response: httpx.Response) -> str:
    """Текст ошибки из тела `{"errors":[{error, code, error_message}]}`."""
    try:
        payload = response.json()
    except (json.JSONDecodeError, ValueError):
        return f"HTTP {response.status_code}"
    if not isinstance(payload, dict):
        return f"HTTP {response.status_code}"
    errors = payload.get("errors")
    if not isinstance(errors, list) or not errors:
        return f"HTTP {response.status_code}"
    parts: list[str] = []
    for item in errors:
        if not isinstance(item, dict):
            continue
        chunk = " ".join(
            str(item.get(key, "")).strip()
            for key in ("error", "code", "error_message")
            if item.get(key)
        )
        if chunk:
            parts.append(chunk)
    text = "; ".join(parts) or f"HTTP {response.status_code}"
    return text[:MAX_ERROR_TEXT_LEN]


class MoySkladClient:
    """Асинхронный клиент JSON API МойСклад (remap 1.2)."""

    def __init__(
        self,
        token: str,
        conn: sqlite3.Connection,
        *,
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._conn = conn
        self._token = token.strip()
        self._base_url = base_url.rstrip("/")
        self._context_ready = False
        self._organization_meta: dict[str, Any] = {}
        self._store_meta: dict[str, Any] = {}
        self._price_type_meta: dict[str, Any] = {}
        self._currency_meta: dict[str, Any] = {}
        self._counterparties: dict[str, dict[str, Any]] = {}
        self._client = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {self._token}",
                # Ровно gzip: "gzip, deflate" сервер отвергает кодом 415.
                "Accept-Encoding": "gzip",
                "Accept": "application/json;charset=utf-8",
                "Content-Type": "application/json",
            },
            timeout=httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT),
            transport=transport,
        )

    async def aclose(self) -> None:
        """Закрыть HTTP-клиент."""
        await self._client.aclose()

    def _ensure_configured(self) -> None:
        """Проверить токен до HTTP-вызова."""
        if not self._token:
            raise MoySkladNotConfiguredError(
                "Не задан MS_API_KEY: JSON API МойСклад недоступен."
            )

    # --- контекст -------------------------------------------------------

    async def ensure_context(self) -> None:
        """Загрузить организацию, склад, тип цен и валюту; кэширует на инстансе.

        Повторные вызовы ничего не запрашивают: meta уже сохранены.
        """
        self._ensure_configured()
        if self._context_ready:
            return
        org = await self._retry(
            "GET",
            "/entity/organization",
            tool_name="ensure_context",
            params={"entity": "organization"},
            query={"limit": 1},
        )
        org_rows = _row_list(org)
        if not org_rows:
            raise MoySkladApiError("ensure_context: в аккаунте нет организации")
        org_obj = org_rows[0]
        self._organization_meta = _meta(
            _object_href(
                org_obj, f"{self._base_url}/entity/organization/{org_obj.get('id')}"
            ),
            "organization",
        )

        store = await self._retry(
            "GET",
            "/entity/store",
            tool_name="ensure_context",
            params={"entity": "store"},
            query={"limit": 1},
        )
        store_rows = _row_list(store)
        if store_rows:
            store_obj = store_rows[0]
        else:
            store_obj = await self._retry(
                "POST",
                "/entity/store",
                tool_name="ensure_context",
                params={"entity": "store", "action": "create_default"},
                json_body={"name": "Основной склад"},
            )
        self._store_meta = _meta(
            _object_href(
                store_obj, f"{self._base_url}/entity/store/{store_obj.get('id')}"
            ),
            "store",
        )

        price_type = await self._retry(
            "GET",
            "/context/companysettings/pricetype/default",
            tool_name="ensure_context",
            params={"entity": "pricetype"},
        )
        self._price_type_meta = _meta(
            _object_href(
                price_type,
                f"{self._base_url}/context/companysettings/pricetype/"
                f"{price_type.get('id')}",
            ),
            "pricetype",
        )

        currency = await self._retry(
            "GET",
            "/entity/currency",
            tool_name="ensure_context",
            params={"entity": "currency", "isoCode": "RUB"},
            query={"filter": "isoCode=RUB", "limit": 1},
        )
        currency_rows = _row_list(currency)
        if not currency_rows:
            raise MoySkladApiError("ensure_context: валюта RUB не найдена")
        currency_obj = currency_rows[0]
        self._currency_meta = _meta(
            _object_href(
                currency_obj,
                f"{self._base_url}/entity/currency/{currency_obj.get('id')}",
            ),
            "currency",
        )
        self._context_ready = True

    # --- товары ---------------------------------------------------------

    async def find_product_by_article(self, article: str) -> dict[str, Any] | None:
        """Найти товар по точному артикулу; None, если не найден."""
        self._ensure_configured()
        payload = await self._retry(
            "GET",
            "/entity/product",
            tool_name="find_product_by_article",
            params={"article": article},
            query={"filter": f"article={article}", "limit": 1},
        )
        rows = _row_list(payload)
        return rows[0] if rows else None

    async def create_product(
        self, name: str, article: str, price_rub: Decimal | float | int
    ) -> dict[str, Any]:
        """Создать товар с ценой продажи; нужен контекст (тип цен, валюта)."""
        self._ensure_configured()
        await self.ensure_context()
        body = {
            "name": name,
            "article": article,
            "salePrices": [
                {
                    "value": rub_to_kopeks(price_rub),
                    "currency": self._currency_meta,
                    "priceType": self._price_type_meta,
                }
            ],
        }
        return await self._retry(
            "POST",
            "/entity/product",
            tool_name="create_product",
            params={"article": article, "name": name, "price_rub": str(price_rub)},
            json_body=body,
        )

    async def update_product_price(
        self, product_id: str, price_rub: Decimal | float | int
    ) -> dict[str, Any]:
        """Обновить цену продажи товара (PUT, полная замена `salePrices`)."""
        self._ensure_configured()
        await self.ensure_context()
        body = {
            "salePrices": [
                {
                    "value": rub_to_kopeks(price_rub),
                    "currency": self._currency_meta,
                    "priceType": self._price_type_meta,
                }
            ]
        }
        return await self._retry(
            "PUT",
            f"/entity/product/{quote(product_id, safe='')}",
            tool_name="update_product_price",
            params={"product_id": product_id, "price_rub": str(price_rub)},
            json_body=body,
        )

    # --- остатки --------------------------------------------------------

    async def stock_report(self) -> dict[str, dict[str, Any]]:
        """Отчёт по остаткам: `article -> строка` (пагинация по nextHref)."""
        self._ensure_configured()
        path: str | None = "/report/stock/all"
        query: dict[str, Any] | None = {
            "groupBy": "product",
            "limit": STOCK_PAGE_LIMIT,
        }
        report: dict[str, dict[str, Any]] = {}
        while path is not None:
            payload = await self._retry(
                "GET",
                path,
                tool_name="stock_report",
                params={"groupBy": "product"},
                query=query,
            )
            for row in _row_list(payload):
                article = str(row.get("article") or "")
                if article:
                    report[article] = row
            path = _next_href(payload)
            query = None
        return report

    async def available_stock(self, article: str) -> int:
        """Доступный остаток артикула (`quantity` отчёта), 0 если нет строки."""
        report = await self.stock_report()
        row = report.get(article)
        if row is None:
            return 0
        return int(float(row.get("quantity") or 0))

    # --- контрагенты ----------------------------------------------------

    async def _ensure_counterparty(self, name: str) -> dict[str, Any]:
        """Найти контрагента по имени или создать `individual`-карточку."""
        cached = self._counterparties.get(name)
        if cached is not None:
            return cached
        found = await self._retry(
            "GET",
            "/entity/counterparty",
            tool_name="ensure_counterparty",
            params={"name": name},
            query={"filter": f"name={name}", "limit": 1},
        )
        rows = _row_list(found)
        if rows:
            obj = rows[0]
        else:
            obj = await self._retry(
                "POST",
                "/entity/counterparty",
                tool_name="ensure_counterparty",
                params={"name": name, "action": "create"},
                json_body={"name": name, "companyType": "individual"},
            )
        meta = _meta(
            _object_href(
                obj, f"{self._base_url}/entity/counterparty/{obj.get('id')}"
            ),
            "counterparty",
        )
        self._counterparties[name] = meta
        return meta

    # --- заказы покупателя ---------------------------------------------

    async def _resolve_positions(
        self, positions: list[MSOrderPosition]
    ) -> list[dict[str, Any]]:
        """Позиции API: товар по артикулу, цена в копейках, `assortment`."""
        resolved: list[dict[str, Any]] = []
        for pos in positions:
            product = await self.find_product_by_article(pos.article)
            if product is None:
                raise MoySkladApiError(
                    f"Товар с артикулом {pos.article} не найден в МойСклад"
                )
            href = _object_href(
                product, f"{self._base_url}/entity/product/{product.get('id')}"
            )
            resolved.append(
                {
                    "quantity": pos.quantity,
                    "price": rub_to_kopeks(pos.price_rub),
                    "reserve": pos.reserve,
                    "assortment": _meta(href, "product"),
                }
            )
        return resolved

    async def create_customer_order(
        self,
        positions: list[MSOrderPosition],
        *,
        agent_name: str,
        order_name: str | None = None,
    ) -> dict[str, Any]:
        """Создать заказ покупателя с резервом; возвращает id, номер, сумму."""
        self._ensure_configured()
        await self.ensure_context()
        resolved = await self._resolve_positions(positions)
        agent_meta = await self._ensure_counterparty(agent_name)
        body: dict[str, Any] = {
            "organization": self._organization_meta,
            "agent": agent_meta,
            "store": self._store_meta,
            # Проведённый заказ: только так резерв реально уменьшает доступный
            # остаток (непроведённый `applicable: false` товар не резервирует).
            "applicable": True,
            "positions": resolved,
        }
        if order_name:
            body["name"] = order_name
        return await self._retry(
            "POST",
            "/entity/customerorder",
            tool_name="create_customer_order",
            params={
                "agent_name": agent_name,
                "order_name": order_name,
                "articles": [pos.article for pos in positions],
            },
            json_body=body,
        )

    async def update_customer_order(
        self, order_id: str, positions: list[MSOrderPosition]
    ) -> dict[str, Any]:
        """Обновить заказ: `positions` полностью заменяют прежние позиции."""
        self._ensure_configured()
        await self.ensure_context()
        resolved = await self._resolve_positions(positions)
        return await self._retry(
            "PUT",
            f"/entity/customerorder/{quote(order_id, safe='')}",
            tool_name="update_customer_order",
            params={
                "order_id": order_id,
                "articles": [pos.article for pos in positions],
            },
            json_body={"positions": resolved},
        )

    async def delete_customer_order(self, order_id: str) -> dict[str, Any]:
        """Удалить заказ покупателя (409, если объект используется)."""
        self._ensure_configured()
        return await self._retry(
            "DELETE",
            f"/entity/customerorder/{quote(order_id, safe='')}",
            tool_name="delete_customer_order",
            params={"order_id": order_id},
        )

    async def list_recent_orders(self, limit: int = 10) -> list[dict[str, Any]]:
        """Последние заказы покупателя (свежие первыми: moment, desc).

        `sum` переведён из копеек в рубли — для UI и отчётов РОПа.
        """
        self._ensure_configured()
        payload = await self._retry(
            "GET",
            "/entity/customerorder",
            tool_name="list_recent_orders",
            params={"limit": limit},
            query={"limit": limit, "order": "moment,desc"},
        )
        rows = _row_list(payload)
        for row in rows:
            if isinstance(row.get("sum"), (int, float)):
                row["sum"] = round(row["sum"] / 100, 2)
        return rows

    # --- документы движения остатков ------------------------------------

    async def _move_stock(
        self,
        document: str,
        positions: list[MSOrderPosition],
        tool_name: str,
    ) -> dict[str, Any]:
        """Создать документ прихода/списания по позициям (цена в копейках)."""
        self._ensure_configured()
        await self.ensure_context()
        resolved = await self._resolve_positions(positions)
        for item in resolved:
            item.pop("reserve", None)
        body = {
            "organization": self._organization_meta,
            "store": self._store_meta,
            "positions": resolved,
        }
        return await self._retry(
            "POST",
            f"/entity/{document}",
            tool_name=tool_name,
            params={"articles": [pos.article for pos in positions]},
            json_body=body,
        )

    async def create_enter(self, positions: list[MSOrderPosition]) -> dict[str, Any]:
        """Оприходование: увеличить физический остаток по позициям."""
        return await self._move_stock("enter", positions, "create_enter")

    async def create_loss(self, positions: list[MSOrderPosition]) -> dict[str, Any]:
        """Списание: уменьшить физический остаток по позициям."""
        return await self._move_stock("loss", positions, "create_loss")

    # --- здоровье -------------------------------------------------------

    async def health_check(self) -> bool:
        """Лёгкий GET организации; False на любой ошибке, без бросания наружу."""
        try:
            self._ensure_configured()
            await self._request(
                "GET",
                "/entity/organization",
                tool_name="health_check",
                params={},
                query={"limit": 1},
            )
            return True
        except MoySkladError:
            return False

    # --- HTTP-ядро ------------------------------------------------------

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
        """Один HTTP-запрос с записью в журнал внешних вызовов."""
        url = path if path.startswith("http") else f"{self._base_url}{path}"
        started = time.monotonic()
        status = "ok"
        error_text: str | None = None
        try:
            response = await self._client.request(
                method, url, json=json_body, params=query, headers=headers
            )
            if response.status_code == 429:
                raise MoySkladUnavailableError(
                    f"{tool_name}: HTTP 429", retry_after_ms=_retry_after_ms(response)
                )
            if response.status_code >= 500:
                raise MoySkladUnavailableError(
                    f"{tool_name}: HTTP {response.status_code}"
                )
            if response.status_code >= 400:
                raise MoySkladApiError(f"{tool_name}: {_error_text(response)}")
            return self._decode(response, tool_name)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            status = "unavailable"
            error_text = f"Сеть недоступна: {exc}"
            raise MoySkladUnavailableError(
                f"{tool_name}: сеть недоступна: {exc}"
            ) from exc
        except httpx.HTTPError as exc:
            status = "unavailable"
            error_text = f"Сбой HTTP: {exc}"
            raise MoySkladUnavailableError(
                f"{tool_name}: сбой HTTP: {exc}"
            ) from exc
        except MoySkladUnavailableError as exc:
            status = "unavailable"
            error_text = str(exc)
            raise
        except MoySkladApiError as exc:
            status = "rejected"
            error_text = str(exc)
            raise
        except MoySkladError as exc:
            status = "error"
            error_text = str(exc)
            raise
        finally:
            latency_ms = int((time.monotonic() - started) * 1000)
            log_call(
                self._conn,
                service="moysklad",
                tool_name=tool_name,
                params=params,
                latency_ms=latency_ms,
                status=status,
                fallback_used=False,
                error_text=error_text,
            )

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
        """Запрос с повторами на недоступность; 4xx не повторяется."""
        last_error: MoySkladUnavailableError | None = None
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
            except MoySkladUnavailableError as exc:
                last_error = exc
                if attempt < MAX_ATTEMPTS - 1:
                    await self._backoff(attempt, exc.retry_after_ms)
        raise last_error or MoySkladUnavailableError(f"{tool_name}: недоступен")

    @staticmethod
    async def _backoff(attempt: int, retry_after_ms: int | None) -> None:
        """Пауза перед повтором: X-Lognex-Retry-After либо 1с, затем 2с."""
        if retry_after_ms is not None:
            await asyncio.sleep(max(retry_after_ms, 0) / 1000.0)
        elif attempt < len(BACKOFF_SECONDS):
            await asyncio.sleep(BACKOFF_SECONDS[attempt])

    @staticmethod
    def _decode(response: httpx.Response, tool_name: str) -> dict[str, Any]:
        """Разобрать JSON-ответ в dict; пустое тело (204) — пустой dict."""
        if not response.content:
            return {}
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise MoySkladError(
                f"{tool_name}: некорректный JSON в ответе"
            ) from exc
        if not isinstance(payload, dict):
            raise MoySkladError(f"{tool_name}: ответ не является объектом")
        return payload


def _retry_after_ms(response: httpx.Response) -> int | None:
    """`X-Lognex-Retry-After` (мс) при 429; битое значение — None."""
    raw = response.headers.get("X-Lognex-Retry-After")
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None