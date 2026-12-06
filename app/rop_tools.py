"""Read-only инструменты роли РОП для LLM и их маршрутизатор.

Восемь инструментов чтения: платежи ЮKassa через MCP, воронка и
статистика внешних вызовов, неоплаченные заказы и очередь ручной помощи,
заявки на утверждение, история возвратов, утренняя сводка, сверка
локальных заказов с платежами и состояние интеграции с МойСклад. Ни одного
инструмента записи, апрува или денежной операции здесь нет: РОП видит
цифры, а изменения оплаченных заказов утверждает менеджер вручную.

`dispatch` никогда не бросает исключение наружу: ошибка возвращается
модели как tool-result `{"error": ...}`, чтобы она честно сказала о сбое.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app import analytics
from app.autonomy import summary_text
from app.db import utc_now_iso
from app.hitl_service import HitlError, HitlService
from app.mcp_client import (
    McpError,
    McpForbiddenError,
    McpUnavailableError,
    YooKassaMcpClient,
)
from app.moysklad_client import MoySkladError
from app.ports import SqliteReservationAdapter

DEFAULT_PAYMENTS_LIMIT = 10
MAX_PAYMENTS_LIMIT = 100
DEFAULT_SINCE_HOURS = 24.0
DEFAULT_REFUND_LIMIT = 20


def _mcp_iso(value: datetime) -> str:
    """ISO-8601 в формате, который принимает MCP ЮKassa.

    MCP отклоняет микросекунды и смещение ``+00:00`` («unparsed text found
    at index 23»), поэтому на провод уходит ровно миллисекунды и ``Z``.
    Время без зоны (в том числе одна дата) считается UTC: окно сверки
    расширяется консервативно, ложных «платежей вне выборки» это не даёт.
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _reconciliation_summary(
    reconciliation: dict[str, Any], payments_error: str | None
) -> str:
    """Человекочитаемая сводка сверки (без выдуманных цифр при сбое MCP)."""
    totals = reconciliation.get("totals") or {}
    deposits = float(totals.get("deposits_received_rub", 0.0))
    remaining = float(totals.get("remaining_due_rub", 0.0))
    reservations = totals.get("active_reservations") or {}
    if payments_error is not None:
        head = (
            "Сверка недоступна: платёжный сервис не отдал список платежей "
            f"({payments_error})."
        )
    else:
        head = (
            f"Платежи сверены: совпало {len(reconciliation.get('matched') or [])}, "
            f"без платежа {len(reconciliation.get('local_without_payment') or [])}, "
            f"платежей без заказа {len(reconciliation.get('unlinked_payments') or [])}."
        )
    return (
        f"{head} Депозитов получено {deposits:.2f} руб, остатки к доплате "
        f"{remaining:.2f} руб, активных резервов {int(reservations.get('count', 0))} "
        f"({int(reservations.get('pieces', 0))} шт)."
    )


def _recent_orders(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Компактное представление последних заказов МойСклад для отчёта."""
    compact: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        compact.append(
            {
                "id": row.get("id"),
                "name": row.get("name"),
                "sum": row.get("sum"),
                "moment": row.get("moment"),
            }
        )
    return compact

DigestProvider = Callable[[], dict[str, Any]]


def _function(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """Схема одного OpenAI-function тула."""
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }


def _object(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    """JSON Schema объекта с обязательными полями."""
    return {"type": "object", "properties": properties, "required": required}


def _optional_int(value: Any, field: str) -> int | None:
    """Привести аргумент к int; None остаётся None, нечисло — ValueError."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"поле {field} должно быть целым числом, получено {value!r}")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"поле {field} должно быть целым числом, получено {value!r}"
        ) from exc


def _optional_float(value: Any, field: str) -> float | None:
    """Привести аргумент к float; None остаётся None, нечисло — ValueError."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"поле {field} должно быть числом, получено {value!r}")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"поле {field} должно быть числом, получено {value!r}") from exc


def _optional_str(value: Any) -> str | None:
    """Непустая строка из аргумента; None/пусто — None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


class RopToolRouter:
    """Маршрутизация read-only инструментов РОПа к аналитике и сервисам."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        mcp: YooKassaMcpClient | None,
        hitl: HitlService,
        digest_provider: DigestProvider,
        ms: Any | None = None,
        tenant_id: str | None = None,
        tenant_name: str | None = None,
    ) -> None:
        self._conn = conn
        self._mcp = mcp
        self._hitl = hitl
        self._digest_provider = digest_provider
        self._ms = ms
        self._tenant_id = tenant_id
        self._tenant_name = tenant_name
        self._reservations = SqliteReservationAdapter(conn)

    # --- схемы ------------------------------------------------------------

    def schemas(self) -> list[dict[str, Any]]:
        """Девять схем read-only инструментов в формате OpenAI function calling."""
        return [
            _function(
                "get_yookassa_payments",
                "Список платежей ЮKassa из платёжного сервиса (MCP): статус, сумма, "
                "описание, ссылка. Вызывай, когда РОП спрашивает про платежи в ЮKassa, "
                "«что накапало», свежие поступления или конкретный статус платежа. "
                "Фильтры необязательны: status (pending/succeeded/canceled), "
                "created_at_gte (ISO-дата, только платежи не раньше неё), limit (до 100).",
                _object(
                    {
                        "status": {
                            "type": "string",
                            "description": "Статус платежа: pending, succeeded или canceled",
                        },
                        "created_at_gte": {
                            "type": "string",
                            "description": "Нижняя граница даты создания, ISO-8601",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Сколько платежей вернуть, 1..100 (по умолчанию 10)",
                        },
                    },
                    [],
                ),
            ),
            _function(
                "get_funnel_metrics",
                "Воронка продаж за период: диалоги (с разбивкой по каналу), сессии с "
                "корзиной, заказы, оплаченные заказы и сумма, ожидающие оплаты, "
                "конверсии. Плюс статистика внешних вызовов (ошибки, fallback). "
                "Вызывай для вопросов «сколько диалогов/заказов/оплат», «какая конверсия».",
                _object(
                    {
                        "since_hours": {
                            "type": "number",
                            "description": "Период в часах назад от текущего момента (24)",
                        }
                    },
                    [],
                ),
            ),
            _function(
                "get_unpaid_orders",
                "Неоплаченные заказы (ожидают оплаты) с суммой, ссылкой на оплату и "
                "признаком напоминания, плюс очередь заказов, где менеджеру нужно "
                "вручную помочь со ссылкой. Вызывай на «кто не оплатил», «кому нужна помощь».",
                _object({}, []),
            ),
            _function(
                "get_pending_hitl_requests",
                "Заявки на изменение оплаченных заказов, ожидающие утверждения менеджера "
                "(pending_approval): заказ, тип, старая/новая сумма, разница. Вызывай на "
                "«какие заявки ждут апрува». Ты не утверждаешь их — только показываешь.",
                _object({}, []),
            ),
            _function(
                "get_refund_history",
                "История возвратов: из ЮKassa (REST) и локально исполненные возвраты по "
                "заявкам. Без payment_id — все возвраты. Вызывай на вопросы про возвраты.",
                _object(
                    {
                        "payment_id": {
                            "type": "string",
                            "description": "Идентификатор платежа ЮKassa (необязательно)",
                        }
                    },
                    [],
                ),
            ),
            _function(
                "get_morning_summary",
                "Утренняя сводка за ночь: воронка, неоплаченные заказы, заявки на "
                "утверждение, очередь ручной помощи, ошибки внешних вызовов. Вызывай на "
                "«что накапало за ночь», «дай сводку», «итоги ночи».",
                _object({}, []),
            ),
            _function(
                "reconcile_night_finance",
                "Сверка локальных заказов с платежами ЮKassa за период: совпавшие платежи, "
                "локальные заказы без платежа, платежи без заказа, суммы депозитов и "
                "остатков, синхронизация с МойСклад и активные резервы. Вызывай на «сверь "
                "оплаты», «сходится ли касса». Если платёжный сервис недоступен, честно "
                "сообщает, что сверка недоступна — без выдуманных цифр.",
                _object(
                    {
                        "since_hours": {
                            "type": "number",
                            "description": "Период сверки в часах назад (24)",
                        }
                    },
                    [],
                ),
            ),
            _function(
                "get_moysklad_status",
                "Состояние интеграции с МойСклад: подключён ли, здоров ли, последние "
                "заказы, статистика синхронизации заказов и активные резервы склада. "
                "Если МойСклад не настроен — честно говорит об этом, без ошибки.",
                _object({}, []),
            ),
            _function(
                "get_order_receipts",
                "Список чеков ЮKassa с фискальными реквизитами и статусом регистрации. "
                "Фильтр — только один идентификатор: payment_id (чеки платежа) или "
                "refund_id (чеки возврата). Вызывай на вопросы про чеки, фискальные "
                "данные, зарегистрирован ли чек. Если платёжный сервис не отдаёт чеки, "
                "честно сообщает об этом — без выдуманных данных.",
                _object(
                    {
                        "payment_id": {
                            "type": "string",
                            "description": "Идентификатор платежа ЮKassa (необязательно)",
                        },
                        "refund_id": {
                            "type": "string",
                            "description": "Идентификатор возврата ЮKassa (необязательно; "
                            "не вместе с payment_id)",
                        },
                        "cursor": {
                            "type": "string",
                            "description": "Курсор следующего фрагмента списка "
                            "(next_cursor из предыдущего ответа, необязательно)",
                        },
                    },
                    [],
                ),
            ),
        ]

    # --- диспетчеризация --------------------------------------------------

    async def dispatch(
        self, name: str, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        """Выполнить инструмент; ошибки возвращаются как `{"error": ...}`."""
        try:
            return await self._dispatch(name, arguments, session_id)
        except (HitlError, KeyError, ValueError, TypeError) as exc:
            return {"error": str(exc)}
        except McpError as exc:
            return {"error": f"платёжный сервис недоступен: {exc}"}

    async def _dispatch(
        self, name: str, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        """Внутренняя диспетчеризация без перехвата ошибок."""
        if name == "get_yookassa_payments":
            return await self._get_payments(arguments)
        if name == "get_funnel_metrics":
            return self._get_funnel(arguments)
        if name == "get_unpaid_orders":
            return self._get_unpaid()
        if name == "get_pending_hitl_requests":
            return self._get_pending_hitl()
        if name == "get_refund_history":
            return await self._get_refund_history(arguments)
        if name == "get_morning_summary":
            return self._morning_summary()
        if name == "reconcile_night_finance":
            return await self._reconcile_night_finance(arguments)
        if name == "get_moysklad_status":
            return await self._get_moysklad_status()
        if name == "get_order_receipts":
            return await self._get_order_receipts(arguments)
        return {"error": f"неизвестный инструмент {name!r}"}

    async def _reconcile_night_finance(
        self, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Сверка локальных заказов с живой выборкой платежей ЮKassa.

        При недоступности MCP сверка идёт с `payments_items=None`: это честно
        означает «сверка недоступна», а не выдуманное отсутствие платежей.
        """
        since_hours = _optional_float(arguments.get("since_hours"), "since_hours")
        if since_hours is None:
            since_hours = DEFAULT_SINCE_HOURS
        if since_hours <= 0:
            raise ValueError("since_hours должен быть больше 0")
        payments_items: list[dict[str, Any]] | None = None
        payments_error: str | None = None
        if self._mcp is None:
            payments_error = "MCP-клиент не настроен"
        else:
            try:
                # Окно сверки передаётся в сам MCP-запрос: иначе список платежей
                # ограничен последними N, и платёж старше окна ложно попадал бы
                # в `payment_missing_in_list` только потому, что не влез в лимит.
                since_iso = _mcp_iso(datetime.now(UTC) - timedelta(hours=since_hours))
                listing = await self._mcp.get_payments(
                    limit=MAX_PAYMENTS_LIMIT, created_at_gte=since_iso
                )
                raw_items = listing.get("items")
                if isinstance(raw_items, list):
                    payments_items = [
                        item for item in raw_items if isinstance(item, dict)
                    ]
            except McpError as exc:
                payments_error = str(exc)
        reconciliation = analytics.reconcile_orders_with_yookassa(
            self._conn, payments_items, since_hours, tenant_id=self._tenant_id
        )
        result: dict[str, Any] = {
            "summary": _reconciliation_summary(reconciliation, payments_error),
            "reconciliation": reconciliation,
            "payments_error": payments_error,
        }
        if self._tenant_id is not None:
            result["tenant_id"] = self._tenant_id
            # Сверка локальных заказов — по магазину, но сам тестовый аккаунт
            # ЮKassa общий: платёжные данные MCP не разделены по тенантам.
            result["shared_account"] = True
            result["note"] = (
                "Локальные заказы отфильтрованы по выбранному магазину; "
                "аккаунт ЮKassa в демо-стенде общий на оба магазина."
            )
        return result

    async def _get_moysklad_status(self) -> dict[str, Any]:
        """Состояние МойСклад и активные резервы; ошибки MS не роняют инструмент."""
        active_reservations = self._active_reservations_count()
        orders = self._ms_sync_stats()
        shared_note = (
            "Аккаунт МойСклад в демо-стенде общий на оба магазина; "
            "локальная статистика заказов отфильтрована по выбранному магазину."
            if self._tenant_id is not None
            else None
        )
        if self._ms is None:
            result: dict[str, Any] = {
                "configured": False,
                "healthy": None,
                "message": "МойСклад не подключён (нет MS_API_KEY)",
                "orders": orders,
                "active_reservations": active_reservations,
                "recent_orders": [],
            }
            if shared_note is not None:
                result["shared_account"] = True
                result["note"] = shared_note
            return result
        healthy = await self._ms.health_check()
        recent: list[dict[str, Any]] = []
        try:
            recent = _recent_orders(await self._ms.list_recent_orders(limit=5))
        except MoySkladError:
            recent = []
        result = {
            "configured": True,
            "healthy": healthy,
            "message": "МойСклад подключён" if healthy else "МойСклад недоступен",
            "orders": orders,
            "active_reservations": active_reservations,
            "recent_orders": recent,
        }
        if shared_note is not None:
            result["shared_account"] = True
            result["note"] = shared_note
        return result

    def _active_reservations_count(self) -> int:
        """Число активных резервов; при тенанте — только его заказов."""
        if self._tenant_id is None:
            return len(self._reservations.list_active(limit=100))
        row = self._conn.execute(
            "SELECT COUNT(*) AS total FROM stock_reservations r "
            "WHERE r.status = 'active' AND r.expires_at > ? "
            "AND EXISTS (SELECT 1 FROM orders o WHERE o.order_id = r.order_id "
            "AND o.tenant_id = ?)",
            (utc_now_iso(), self._tenant_id),
        ).fetchone()
        return int(row["total"]) if row is not None else 0

    def _ms_sync_stats(self) -> dict[str, int]:
        """Распределение заказов по статусу синхронизации с МойСклад.

        Синтетические демо-заказы (demo-*) на склад не уходят по замыслу:
        в счётчик «не отправлено» они не попадают, иначе подключённый склад
        выглядел бы сломанным.
        """
        stats = {"synced": 0, "failed": 0, "not_configured": 0}
        demo_filter = (
            "NOT (ms_sync_status = 'not_configured' AND order_id LIKE 'demo-%')"
        )
        tenant_clause = " AND tenant_id = ?" if self._tenant_id is not None else ""
        params: tuple[Any, ...] = (
            (self._tenant_id,) if self._tenant_id is not None else ()
        )
        rows = self._conn.execute(
            "SELECT ms_sync_status, COUNT(*) AS total FROM orders "
            f"WHERE {demo_filter}{tenant_clause} GROUP BY ms_sync_status",
            params,
        ).fetchall()
        for row in rows:
            status = str(row["ms_sync_status"])
            if status in stats:
                stats[status] = int(row["total"])
        return stats

    async def _get_payments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Платежи ЮKassa через MCP get_payments с фильтрами."""
        if self._mcp is None:
            return {"error": "платёжный сервис недоступен: MCP-клиент не настроен"}
        limit = _optional_int(arguments.get("limit"), "limit") or DEFAULT_PAYMENTS_LIMIT
        limit = max(1, min(MAX_PAYMENTS_LIMIT, limit))
        status = _optional_str(arguments.get("status"))
        created_at_gte = _optional_str(arguments.get("created_at_gte"))
        filters: dict[str, Any] = {}
        if created_at_gte is not None:
            # Дату может прислать LLM в свободном ISO-виде: нормализуем, иначе
            # MCP отклонит окно так же, как отклонял микросекунды в сверке.
            # Неразобранную строку в MCP не отправляем: отказ парсера сервера
            # выглядел бы как «платёжный сервис недоступен», хотя виноват
            # аргумент. Модель получает понятную ошибку и может исправить дату.
            try:
                parsed = datetime.fromisoformat(created_at_gte.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(
                    "created_at_gte: ожидается дата ISO-8601 "
                    "(например, 2026-12-05T04:24:38Z)"
                ) from exc
            filters["created_at_gte"] = _mcp_iso(parsed)
        listing = await self._mcp.get_payments(status=status, limit=limit, **filters)
        return {**listing, "source": "mcp"}

    async def _get_order_receipts(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Чеки платежа/возврата через MCP get_receipts с честным ответом при сбое."""
        if self._mcp is None:
            return {"error": "платёжный сервис недоступен: MCP-клиент не настроен"}
        payment_id = _optional_str(arguments.get("payment_id"))
        refund_id = _optional_str(arguments.get("refund_id"))
        cursor = _optional_str(arguments.get("cursor"))
        if payment_id is not None and refund_id is not None:
            raise ValueError("укажите только payment_id или refund_id, не оба сразу")
        try:
            listing = await self._mcp.get_receipts(
                payment_id=payment_id, refund_id=refund_id, cursor=cursor
            )
        except McpForbiddenError:
            return {"error": "чеки недоступны: инструмент get_receipts запрещён сервером"}
        except McpUnavailableError as exc:
            return {"error": f"платёжный сервис недоступен: {exc}"}
        return {**listing, "source": "mcp"}

    def _morning_summary(self) -> dict[str, Any]:
        """Утренняя сводка: сохранённый дайджест или срез одного магазина.

        Сохранённый дайджест воркера общий для инстанса, поэтому агенту РОПа
        с закреплённым тенантом он не подходит: в нём цифры всех магазинов.
        Для такого агента сводка собирается заново по его `tenant_id` —
        воронка, неоплаченные, заявки и очередь; статистика внешних вызовов
        остаётся общей, потому что журнал не разделён по тенантам.
        """
        if self._tenant_id is None:
            return self._digest_provider()
        payload: dict[str, Any] = {
            "generated_at": utc_now_iso(),
            "tenant_id": self._tenant_id,
            "funnel": analytics.funnel_metrics(
                self._conn, DEFAULT_SINCE_HOURS, tenant_id=self._tenant_id
            ),
            "unpaid": analytics.unpaid_orders(
                self._conn, tenant_id=self._tenant_id
            ),
            "pending_hitl": [
                item.model_dump(mode="json")
                for item in self._hitl.list_requests(
                    "pending_approval", tenant_id=self._tenant_id
                )
            ],
            "queue": analytics.queue_rows(
                self._conn, tenant_id=self._tenant_id
            ),
            "call_stats": analytics.external_call_stats(
                self._conn, DEFAULT_SINCE_HOURS
            ),
        }
        return {
            "id": None,
            "ts": payload["generated_at"],
            "tenant_id": self._tenant_id,
            "tenant_name": self._tenant_name,
            "payload": payload,
            "summary_text": summary_text(payload),
        }

    def _get_funnel(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Воронка за период и статистика внешних вызовов."""
        since_hours = _optional_float(arguments.get("since_hours"), "since_hours")
        if since_hours is None:
            since_hours = DEFAULT_SINCE_HOURS
        if since_hours <= 0:
            raise ValueError("since_hours должен быть больше 0")
        return {
            "funnel": analytics.funnel_metrics(
                self._conn, since_hours, tenant_id=self._tenant_id
            ),
            "call_stats": analytics.external_call_stats(self._conn, since_hours),
        }

    def _get_unpaid(self) -> dict[str, Any]:
        """Неоплаченные заказы и очередь ручной помощи менеджера."""
        return {
            "unpaid": analytics.unpaid_orders(self._conn, tenant_id=self._tenant_id),
            "manual_queue": analytics.queue_rows(self._conn, tenant_id=self._tenant_id),
        }

    def _get_pending_hitl(self) -> dict[str, Any]:
        """Заявки на утверждение менеджера (только чтение)."""
        requests = self._hitl.list_requests(
            "pending_approval", tenant_id=self._tenant_id
        )
        return {"requests": [item.model_dump(mode="json") for item in requests]}

    async def _get_refund_history(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Возвраты из ЮKassa (REST) и локально исполненные возвраты по заявкам."""
        payment_id = _optional_str(arguments.get("payment_id"))
        remote: dict[str, Any] = {"items": [], "next_cursor": None, "error": None}
        try:
            remote = await self._hitl.refund_history(payment_id, limit=DEFAULT_REFUND_LIMIT)
        except HitlError as exc:
            remote["error"] = str(exc)
        return {
            "payment_id": payment_id,
            "yookassa": remote,
            "local": self._local_refunds(payment_id),
        }

    def _local_refunds(self, payment_id: str | None) -> list[dict[str, Any]]:
        """Исполненные возвраты по HITL-заявкам (локальный журнал).

        Сумма берётся из аудита исполнения (`amount_rub` — фактически
        возвращённые деньги с учётом потолка `paid_rub` депозитного заказа),
        а не из `delta_rub` заявки: для депозита разница заявки больше
        реального возврата. Без записи аудита — запасной вариант по дельте.
        """
        rows = self._conn.execute(
            "SELECT r.request_id, r.order_id, r.session_id, r.kind, r.status, "
            "r.delta_rub, r.yookassa_refund_id, r.decided_by, r.updated_at, "
            "o.yookassa_payment_id, o.tenant_id AS tenant_id, "
            "(SELECT a.details_json FROM hitl_audit_log a "
            " WHERE a.request_id = r.request_id AND a.action = 'executed' "
            " ORDER BY a.id DESC LIMIT 1) AS executed_details "
            "FROM order_change_requests r "
            "JOIN orders o ON o.order_id = r.order_id "
            "WHERE r.status = 'executed' AND r.yookassa_refund_id IS NOT NULL"
            f"{' AND o.tenant_id = ?' if self._tenant_id is not None else ''} "
            "ORDER BY r.updated_at DESC, r.rowid DESC",
            (self._tenant_id,) if self._tenant_id is not None else (),
        ).fetchall()
        refunds: list[dict[str, Any]] = []
        for row in rows:
            if payment_id is not None and row["yookassa_payment_id"] != payment_id:
                continue
            details: dict[str, Any] = {}
            if row["executed_details"]:
                try:
                    parsed = json.loads(row["executed_details"])
                except (TypeError, ValueError):
                    parsed = {}
                if isinstance(parsed, dict):
                    details = parsed
            amount = details.get("amount_rub")
            if not isinstance(amount, (int, float)):
                amount = abs(float(row["delta_rub"]))
            refunds.append(
                {
                    "request_id": row["request_id"],
                    "order_id": row["order_id"],
                    "session_id": row["session_id"],
                    "kind": row["kind"],
                    "amount_rub": round(abs(float(amount)), 2),
                    "refund_id": row["yookassa_refund_id"],
                    "payment_id": row["yookassa_payment_id"],
                    "decided_by": row["decided_by"],
                    "executed_at": row["updated_at"],
                }
            )
        return refunds