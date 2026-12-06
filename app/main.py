"""HTTP-слой поверх готового ядра: чат, корзина, заказы, HITL, логи и демо-сброс.

Фабрика `create_app` собирает всё ядро (БД, каталог, клиенты LLM/MCP/REST,
`CartService`, `HitlService`, `ToolRouter`, `AgentLoop`) в lifespan и кладёт
в `app.state`, поэтому тесты подменяют только транспорты httpx, а не
бизнес-логику.

Соединение SQLite открывается с `check_same_thread=False`: FastAPI выполняет
async-эндпоинты в одном event-loop потоке, а синхронные sqlite-операции на
демо-масштабе (единицы строк) быстры и не блокируют цикл заметно. Отдельный
пул соединений здесь — overengineering; при росте нагрузки его место — за
портами `app/ports.py`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sqlite3
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from pydantic import BaseModel, Field

from app import analytics
from app.agent import ROP_SYSTEM_PROMPT, AgentLoop, build_system_prompt
from app.autonomy import AutonomyWorker, build_night_seed
from app.cart_service import CartService, CartValidationError
from app.catalog import Catalog
from app.config import (
    DEFAULT_ENV_FILE,
    Settings,
    _bool_env,
    allowed_origins_from_env,
    load_settings,
)
from app.db import (
    init_schema,
    load_kb_articles,
    reset_and_seed,
    reset_and_seed_all,
    utc_now_iso,
)
from app.hitl_service import HitlConflict, HitlError, HitlNotFound, HitlService
from app.llm_client import LlmNotAllowedError, PolzaLlmClient
from app.mcp_client import McpError, McpUnavailableError, YooKassaMcpClient
from app.moysklad_client import MoySkladClient, MoySkladError
from app.observability import recent_calls
from app.ports import (
    ChangeRequest,
    InventoryPort,
    KnowledgePort,
    MoySkladInventoryAdapter,
    SqliteChangeRequestAdapter,
    SqliteDialogStore,
    SqliteDigestAdapter,
    SqliteEscalationAdapter,
    SqliteFtsKnowledgeAdapter,
    SqliteInventoryAdapter,
    SqliteOrderAdapter,
    SqliteReminderAdapter,
    SqliteReservationAdapter,
)
from app.rate_limit import RateLimitMiddleware
from app.rop_tools import RopToolRouter
from app.tenants import TenantProfile, TenantRegistry
from app.tools import ToolRouter, extract_contact
from app.yookassa_rest import YooKassaRestClient


@dataclass
class TenantRuntime:
    """Рантайм одного тенанта: профиль, каталог, сервисы и агент.

    `profile` — None в legacy-режиме одного домена (каталог из настроек).
    Общие ресурсы (соединение, MCP/LLM/REST, диалог, резервы) живут в
    `app.state` и переиспользуются всеми рантаймами.
    """

    profile: TenantProfile | None
    catalog: Catalog
    kb_articles: list[dict[str, str]]
    knowledge: KnowledgePort
    inventory: InventoryPort
    cart_service: CartService
    hitl_service: HitlService
    agent: AgentLoop

MCP_UNAVAILABLE_TEXT = (
    "Платёжный сервис временно недоступен — статус платежа не обновлён. "
    "Повторите проверку позже или свяжитесь с менеджером."
)
# Дедлайн проверки МойСклад для `/api/moysklad/status`: эндпоинт не должен
# висеть на недоступном внешнем сервисе.
MOYSKLAD_STATUS_TIMEOUT_S = 6.0
MCP_ERROR_TEXT = "Платёжный сервис вернул ошибку — статус платежа не обновлён."
LLM_CONFIG_ERROR_TEXT = (
    "Сервис ИИ недоступен. Пожалуйста, свяжитесь с менеджером по телефону "
    "+7 (900) 000-00-00 или в чате в рабочее время."
)
STREAM_ERROR_TEXT = (
    "Не удалось получить ответ. Пожалуйста, попробуйте ещё раз или свяжитесь "
    "с менеджером."
)
# Допустимые имена картинок витрины: только буквы, цифры, точка, дефис,
# подчёркивание и известное расширение — никаких слэшей и `..`.
_IMAGE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(?:jpg|jpeg|png|webp)$")
_IMAGE_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
REFUNDS_UNAVAILABLE_TEXT = "Возвраты не настроены или недоступны."
NO_PAYMENT_TEXT = "у заказа нет платежа — возвратов быть не может"
ADMIN_KEY_REQUIRED_TEXT = "нужен ключ администратора (X-Admin-Key)"
ADMIN_KEY_INVALID_TEXT = "неверный ключ администратора"
OPERATOR_SECRET_REQUIRED_TEXT = "нужен секрет оператора (X-Operator-Secret)"
OPERATOR_SECRET_INVALID_TEXT = "неверный секрет оператора"
DEMO_RESET_FORBIDDEN_TEXT = (
    "сброс демо-данных на открытом стенде запрещён: задайте APP_OPERATOR_SECRET"
)
ROP_SESSION_PREFIX = "rop-"
# Поля заявки, которые виджет получает через публичный `/api/sessions/{id}/state`.
# Внутренние данные (решение менеджера, заметка, ошибки, id возврата/доплаты,
# снимки позиций) клиенту не отдаются.
CLIENT_CHANGE_REQUEST_FIELDS = (
    "request_id",
    "order_id",
    "kind",
    "status",
    "delta_rub",
    "new_total_rub",
    "created_at",
    "extra_confirmation_url",
    "extra_payment_status",
)


class ChatRequest(BaseModel):
    """Запрос чата: текст клиента и (опционально) существующая сессия.

    `session_id` ограничен допустимыми символами и длиной: id приходит от
    браузера и попадает в ключи БД, произвольная строка там не нужна
    (невалидный id → 422 от валидации).
    """

    session_id: str | None = Field(
        default=None, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
    )
    message: str = ""
    tenant: str | None = Field(
        default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"
    )


class CartPatchRequest(BaseModel):
    """Ручная правка корзины: произвольный набор полей `patch_cart`."""

    changes: dict[str, Any]


class HitlDecisionRequest(BaseModel):
    """Решение менеджера по заявке: имя и необязательный комментарий."""

    manager_name: str
    note: str = ""


class AutonomyTickRequest(BaseModel):
    """Ручной запуск тика автономности: напомнить всем неоплаченным."""

    force_reminders: bool = False


class ContactPatchRequest(BaseModel):
    """Контакт клиента: имя и/или способ связи. Отсутствие поля — без изменений."""

    client_name: str | None = None
    client_contact: str | None = None


class EscalationCreate(BaseModel):
    """Запрос клиента на связь с менеджером: причина и краткая сводка."""

    reason: str = "client_request"
    summary: str = ""


class EscalationResolve(BaseModel):
    """Закрытие эскалации менеджером: необязательная заметка о решении."""

    note: str = ""


def _env_flag(name: str) -> bool:
    """Флаг из окружения на этапе сборки приложения (до загрузки настроек).

    Нужен только для решений, принимаемых в конструкторе FastAPI (документация,
    middleware): в этот момент объект настроек может ещё не быть передан, а
    lifespan с его загрузкой запускается позже. Тонкая обёртка над `_bool_env`,
    чтобы у флагов было одно правило разбора на весь проект.
    """
    return _bool_env(name, False)


def _connect_for_app(db_path: Path) -> sqlite3.Connection:
    """Соединение для FastAPI: WAL, внешние ключи, Row, доступ из event-loop.

    Повторяет `db.connect`, но с `check_same_thread=False`, потому что
    соединение живёт в lifespan приложения и используется из корутин.
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _inventory_is_empty(conn: sqlite3.Connection) -> bool:
    """В базе ещё нет остатков — её нужно засидить демо-данными."""
    row = conn.execute("SELECT COUNT(*) AS total FROM inventory").fetchone()
    return row is None or int(row["total"]) == 0


def _cart_service(request: Request) -> CartService:
    """Сервис корзины из состояния приложения."""
    service: CartService = request.app.state.cart_service
    return service


def _cart_for_session(request: Request, session_id: str) -> CartService:
    """Сервис корзины тенанта сессии (неизвестная/пустая — дефолтный тенант).

    Роуты, которые знают `session_id`, обязаны работать в каталоге СВОЕГО
    тенанта: иначе правка корзины сессии `tiles` считалась бы по прайсу
    пиломатериалов и падала бы на чужих SKU/зонах доставки.
    """
    dialog: SqliteDialogStore = request.app.state.dialog
    tenant_id = dialog.get_session_tenant(session_id)
    runtimes: dict[str, TenantRuntime] = request.app.state.runtimes
    runtime = runtimes.get(tenant_id) or runtimes[
        request.app.state.default_tenant_id
    ]
    return runtime.cart_service


def _conn(request: Request) -> sqlite3.Connection:
    """Соединение SQLite из состояния приложения."""
    conn: sqlite3.Connection = request.app.state.conn
    return conn


def _hitl(request: Request) -> HitlService:
    """HITL-сервис заявок из состояния приложения."""
    service: HitlService = request.app.state.hitl
    return service


def _validate_optional_tenant(request: Request, tenant: str | None) -> str | None:
    """Проверить необязательный query-параметр `tenant`.

    `None` — параметр не передан, поведение прежнее (все магазины вместе).
    Неизвестный тенант — 400, как в `/api/catalog` и `/api/chat`.
    """
    if tenant is None:
        return None
    runtimes: dict[str, TenantRuntime] = request.app.state.runtimes
    if tenant not in runtimes:
        raise HTTPException(status_code=400, detail=f"неизвестный тенант {tenant!r}")
    return tenant


def _hitl_http_error(exc: HitlError) -> HTTPException:
    """Маппинг ошибок заявок в HTTP: 404, 409 и 400."""
    if isinstance(exc, HitlNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, HitlConflict):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


def _client_change_request(item: ChangeRequest) -> dict[str, Any]:
    """Клиентское представление заявки: только поля, нужные виджету."""
    payload = item.model_dump(mode="json")
    return {
        key: payload[key] for key in CLIENT_CHANGE_REQUEST_FIELDS if key in payload
    }


def _enrich_hitl_requests(
    conn: sqlite3.Connection, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Добавить заявкам клиента и оплату из `sessions`/`orders`.

    Нет записи в `sessions` или `orders` — пустая строка / 0: панель честно
    показывает отсутствие данных, а не падает. Существующие поля не меняются.
    """
    enriched: list[dict[str, Any]] = []
    for item in items:
        session_row = conn.execute(
            "SELECT client_name, client_contact FROM sessions WHERE session_id = ?",
            (item.get("session_id"),),
        ).fetchone()
        order_row = conn.execute(
            "SELECT paid_rub, total_rub FROM orders WHERE order_id = ?",
            (item.get("order_id"),),
        ).fetchone()
        enriched.append(
            {
                **item,
                "client_name": (
                    (session_row["client_name"] or "") if session_row else ""
                ),
                "client_contact": (
                    (session_row["client_contact"] or "") if session_row else ""
                ),
                "paid_rub": float(order_row["paid_rub"]) if order_row else 0.0,
                "order_total_rub": (
                    float(order_row["total_rub"]) if order_row else 0.0
                ),
            }
        )
    return enriched


def _select_chat_agent(payload: ChatRequest, request: Request) -> tuple[str, AgentLoop]:
    """Выбрать сессию и агента для клиентского сообщения.

    Существующая сессия сохраняет свой тенант (чужой домен не подменяется
    параметром запроса); новая получает тенант из запроса или дефолтный,
    неизвестный тенант — 400. Общая логика `/api/chat` и `/api/chat/stream`,
    чтобы оба эндпоинта валидировали вход одинаково.
    """
    runtimes: dict[str, TenantRuntime] = request.app.state.runtimes
    default_tenant_id: str = request.app.state.default_tenant_id
    dialog: SqliteDialogStore = request.app.state.dialog
    if payload.session_id:
        session_id = payload.session_id
        tenant_id = dialog.get_session_tenant(session_id)
        if tenant_id not in runtimes:
            tenant_id = default_tenant_id
    else:
        session_id = uuid.uuid4().hex
        tenant_id = payload.tenant or default_tenant_id
        if tenant_id not in runtimes:
            raise HTTPException(
                status_code=400, detail=f"неизвестный тенант {tenant_id!r}"
            )
        dialog.ensure_session(session_id, tenant_id=tenant_id)
    _capture_contact_from_message(payload.message, session_id, dialog)
    return session_id, runtimes[tenant_id].agent


def _capture_contact_from_message(
    message: str, session_id: str, dialog: SqliteDialogStore
) -> None:
    """Сохранить телефон/email, присланный клиентом в чате, до маскирования.

    В LLM реплика клиента уходит с `[PHONE_REDACTED]`: модель физически не
    может передать номер в `save_client_contact`. Поэтому контакт
    перехватывается на входе, пока он ещё в открытом виде, и дальше модель
    только дополняет имя. Уже сохранённый контакт (форма виджета) не
    перезаписывается.
    """
    existing = dialog.get_contact(session_id)
    if existing is not None and existing[1].strip():
        return
    contact = extract_contact(message)
    if contact is None:
        return
    name = existing[0] if existing is not None else ""
    dialog.set_contact(session_id, name, contact)


def _sse_event(event: str, data: dict[str, Any]) -> str:
    """Кадр Server-Sent Events: имя события и JSON-payload одной строкой."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _stream_agent_response(
    agent: AgentLoop, session_id: str, message: str
) -> StreamingResponse:
    """Собрать SSE-поток ответа агента с индикаторами инструментов.

    Агент идёт отдельной задачей, а генератор читает очередь с коротким
    таймаутом: клиент видит шаги по мере их выполнения, а обрыв клиента
    отменяет задачу. События: `status` (какой инструмент выполняется),
    `done` (тот же JSON, что отдаёт непоточный чат) и `error` (общий текст
    без внутренностей).
    """
    queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

    def on_progress(tool_name: str, label: str) -> None:
        """Положить событие индикатора в очередь (синхронно, из агента)."""
        queue.put_nowait(("status", {"tool": tool_name, "message": label}))

    async def run_agent() -> None:
        """Прогнать агента и положить финальное событие `done`/`error`."""
        try:
            reply = await agent.chat(session_id, message, on_progress=on_progress)
        except LlmNotAllowedError:
            queue.put_nowait(("error", {"detail": LLM_CONFIG_ERROR_TEXT}))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — клиенту общий текст, детали в лог
            logging.exception("SSE-чат: неожиданная ошибка агента")
            queue.put_nowait(("error", {"detail": STREAM_ERROR_TEXT}))
        else:
            queue.put_nowait(
                (
                    "done",
                    {
                        "session_id": session_id,
                        "content": reply.content,
                        "steps": reply.steps,
                        "degraded": reply.degraded,
                        "tool_trace": reply.tool_trace,
                    },
                )
            )

    task = asyncio.create_task(run_agent())

    async def events() -> AsyncIterator[str]:
        """Читать очередь и отдавать кадры SSE до `done`/`error`."""
        try:
            while True:
                try:
                    event, data = await asyncio.wait_for(queue.get(), timeout=0.1)
                except TimeoutError:
                    if task.done() and queue.empty():
                        return
                    continue
                yield _sse_event(event, data)
                if event in ("done", "error"):
                    return
        finally:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _serve_file(path: Path, media_type: str) -> FileResponse:
    """Отдать статический файл с `no-store`; отсутствие файла — 404.

    Статические маршруты (`/widget.js`, `/rop`, `/demo`, ...) читают файл из
    каталога статики на каждый запрос: если файла ещё нет, маршрут отвечает
    404, но приложение стартует и продолжает обслуживать остальные запросы.
    """
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"файл {path.name!r} не найден")
    return FileResponse(
        path, media_type=media_type, headers={"Cache-Control": "no-store"}
    )


def _require_admin(
    request: Request,
    x_admin_key: str | None = Header(default=None),
) -> None:
    """Зависимость FastAPI: проверить ключ администратора (управляющие эндпоинты).

    Ключ берётся из `MANAGER_API_KEY` и приходит в заголовке `X-Admin-Key`.
    Если он не задан на сервере, управляющие эндпоинты закрыты (fail-closed,
    503): без ключа их нельзя вызвать, иначе любой клиент мог бы апрувить
    возвраты. Неверный или отсутствующий заголовок — 401. Сравнение идёт по
    байтам, поэтому не-ASCII заголовок не роняет запрос в 500, а считается
    неверным ключом.
    """
    if request.app.state.settings.demo_open_dashboard:
        # Демо-стенд: дашборд открыт без ключа. Включается только явным
        # флагом APP_DEMO_OPEN_DASHBOARD=1 при запуске демо-сервера; по
        # умолчанию флаг выключен и управляющие роуты fail-closed.
        return
    expected = request.app.state.settings.admin_api_key
    if not expected:
        raise HTTPException(status_code=503, detail=ADMIN_KEY_REQUIRED_TEXT)
    if not x_admin_key or not secrets.compare_digest(
        x_admin_key.encode(), expected.encode()
    ):
        raise HTTPException(status_code=401, detail=ADMIN_KEY_INVALID_TEXT)


def _require_operator(
    request: Request,
    x_operator_secret: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
) -> None:
    """Зависимость FastAPI: защитить сброс демо на публичном стенде.

    Правила по приоритету:

    - задан `APP_OPERATOR_SECRET`:
        * валидный `X-Operator-Secret` проходит (даже при открытом дашборде);
        * валидный `X-Admin-Key` тоже проходит, если дашборд закрыт
          (`demo_open_dashboard=False`): закрытый дашборд — уже
          аутентифицированный оператор. При открытом дашборде — только
          `X-Operator-Secret`;
        * без заголовков — 401, с неверным — 403;
    - секрет не задан, но дашборд открыт (`demo_open_dashboard=True`) —
      fail-closed 403: публичный стенд нельзя сбросить анонимно;
    - секрет не задан, дашборд закрыт — прежняя проверка ключа администратора
      (`_require_admin`).

    Сравнения секретов — по байтам через `secrets.compare_digest`.
    """
    active: Settings = request.app.state.settings
    secret = active.operator_secret
    if secret:
        if x_operator_secret and secrets.compare_digest(
            x_operator_secret.encode(), secret.encode()
        ):
            return
        if x_operator_secret:
            raise HTTPException(status_code=403, detail=OPERATOR_SECRET_INVALID_TEXT)
        admin_key = active.admin_api_key
        if not active.demo_open_dashboard and admin_key and x_admin_key:
            if secrets.compare_digest(x_admin_key.encode(), admin_key.encode()):
                return
            raise HTTPException(status_code=403, detail=OPERATOR_SECRET_INVALID_TEXT)
        raise HTTPException(status_code=401, detail=OPERATOR_SECRET_REQUIRED_TEXT)
    if active.demo_open_dashboard:
        raise HTTPException(status_code=403, detail=DEMO_RESET_FORBIDDEN_TEXT)
    _require_admin(request, x_admin_key)


def create_app(
    settings: Settings | None = None,
    *,
    mcp_transport: httpx.AsyncBaseTransport | None = None,
    llm_transport: httpx.AsyncBaseTransport | None = None,
    rest_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Собрать приложение: ядро в lifespan, эндпоинты и CORS."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Поднять ядро при старте и аккуратно закрыть ресурсы при остановке."""
        active = settings if settings is not None else load_settings()
        if active.demo_open_dashboard:
            # Демо-стенд: честно предупреждаем в логе, что управляющие
            # роуты открыты без ключа. По умолчанию флаг выключен.
            logging.warning(
                "APP_DEMO_OPEN_DASHBOARD=1: админ-роуты открыты без ключа "
                "(демо-режим)"
            )
        conn = _connect_for_app(active.db_path)
        init_schema(conn)

        tenant_files = (
            sorted(active.tenants_dir.glob("*/tenant.json"))
            if active.tenants_dir.is_dir()
            else []
        )
        registry: TenantRegistry | None = None
        if tenant_files:
            registry = TenantRegistry.load(active.tenants_dir)

        mcp = YooKassaMcpClient(active, conn, transport=mcp_transport)
        llm = PolzaLlmClient(active, conn, transport=llm_transport)
        rest = YooKassaRestClient(active, conn, transport=rest_transport)
        dialog = SqliteDialogStore(conn)
        reservations = SqliteReservationAdapter(conn)
        escalations = SqliteEscalationAdapter(conn)
        ms: MoySkladClient | None = None
        if active.ms_api_key:
            ms = MoySkladClient(
                active.ms_api_key, conn, base_url=active.ms_base_url
            )

        fallback_inventory = SqliteInventoryAdapter(conn)
        ms_inventory: MoySkladInventoryAdapter | None = None
        inventory: InventoryPort = fallback_inventory
        if ms is not None:
            ms_inventory = MoySkladInventoryAdapter(ms, fallback_inventory)
            inventory = ms_inventory
            try:
                await ms_inventory.refresh()
            except Exception:  # noqa: BLE001 — приложение стартует без склада
                logging.exception(
                    "Стартовый refresh остатков МойСклад не удался — работаем "
                    "на локальном складе"
                )

        def make_runtime(
            profile: TenantProfile | None,
            catalog: Catalog,
            kb_articles: list[dict[str, str]],
            tenant_id: str,
        ) -> TenantRuntime:
            """Собрать сервисы и агента одного тенанта."""
            cart = CartService(
                conn,
                catalog,
                mcp=mcp,
                reservations=reservations,
                ms=ms,
                tenant_profile=profile,
                require_contact=active.require_contact,
                receipts_enabled=active.receipts_enabled,
                tax_system_code=active.tax_system_code,
                save_payment_method=active.save_payment_method,
                dialog=dialog,
            )
            hitl_service = HitlService(
                conn,
                catalog,
                cart,
                mcp,
                rest,
                reservations=reservations,
                ms=ms,
                receipts_enabled=active.receipts_enabled,
                tax_system_code=active.tax_system_code,
                mcp_refunds_enabled=active.mcp_refunds_enabled,
            )
            knowledge = SqliteFtsKnowledgeAdapter(conn, tenant_id=tenant_id)
            router = ToolRouter(
                cart,
                knowledge,
                inventory,
                catalog,
                hitl_service,
                tenant_profile=profile,
                escalations=escalations,
            )
            agent = AgentLoop(
                llm,
                router,
                dialog,
                cart,
                system_prompt=build_system_prompt(profile),
                chat_timeout_s=active.chat_timeout_s,
            )
            return TenantRuntime(
                profile=profile,
                catalog=catalog,
                kb_articles=kb_articles,
                knowledge=knowledge,
                inventory=inventory,
                cart_service=cart,
                hitl_service=hitl_service,
                agent=agent,
            )

        runtimes: dict[str, TenantRuntime] = {}
        if registry is None:
            catalog = Catalog.load(active.catalog_path)
            kb_articles = load_kb_articles(active.kb_path)
            if _inventory_is_empty(conn):
                reset_and_seed(conn, catalog, kb_articles)
            seed_profiles: list[tuple[Catalog, list[dict[str, str]], str]] = [
                (catalog, kb_articles, "lumber")
            ]
            runtimes["lumber"] = make_runtime(None, catalog, kb_articles, "lumber")
        else:
            tenant_catalogs: dict[str, Catalog] = {}
            tenant_kbs: dict[str, list[dict[str, str]]] = {}
            seed_profiles = []
            for tenant_id in registry.ids():
                tenant_catalog = Catalog.load(registry.catalog_path(tenant_id))
                tenant_kb = load_kb_articles(registry.kb_path(tenant_id))
                tenant_catalogs[tenant_id] = tenant_catalog
                tenant_kbs[tenant_id] = tenant_kb
                seed_profiles.append((tenant_catalog, tenant_kb, tenant_id))
            if _inventory_is_empty(conn):
                reset_and_seed_all(conn, seed_profiles)
            for tenant_id in registry.ids():
                runtimes[tenant_id] = make_runtime(
                    registry.get(tenant_id),
                    tenant_catalogs[tenant_id],
                    tenant_kbs[tenant_id],
                    tenant_id,
                )

        default_tenant_id = (
            registry.default_tenant_id if registry is not None else "lumber"
        )
        default_runtime = runtimes[default_tenant_id]
        catalog = default_runtime.catalog
        kb_articles = default_runtime.kb_articles
        cart_service = default_runtime.cart_service
        hitl = default_runtime.hitl_service
        agent = default_runtime.agent

        reminders = SqliteReminderAdapter(conn)
        digests = SqliteDigestAdapter(conn)
        worker = AutonomyWorker(
            conn,
            cart_service,
            mcp,
            rest,
            reminders,
            digests,
            hitl,
            reminder_after_minutes=active.reminder_after_minutes,
            poll_interval_s=active.worker_poll_interval_s,
            tick_timeout_s=active.tick_timeout_s,
            inventory=ms_inventory,
            reservations=reservations,
        )
        rop_router = RopToolRouter(
            conn, mcp, hitl, worker.latest_summary, ms=ms
        )
        rop_agent = AgentLoop(
            llm,
            rop_router,
            dialog,
            cart_service,
            role="rop",
            system_prompt=ROP_SYSTEM_PROMPT,
            chat_timeout_s=active.chat_timeout_s,
        )
        # По одному read-only агенту РОПа на магазин: локальные данные
        # (воронка, заказы, заявки, эскалации) фильтруются по tenant_id, а
        # аккаунты ЮKassa и МойСклад в демо-стенде общие — это честно
        # записано в системном промпте каждого агента.
        rop_agents: dict[str, AgentLoop] = {}
        for tenant_id, runtime in runtimes.items():
            profile = runtime.profile
            display_name = (
                profile.display_name if profile is not None else tenant_id
            )
            tenant_prompt = (
                f"{ROP_SYSTEM_PROMPT}\n\n"
                f"Текущий выбранный магазин: {display_name} ({tenant_id}). "
                "Локальные данные (воронка, заказы, заявки, эскалации) относятся "
                "только к этому магазину; аккаунты ЮKassa и МойСклад в демо-стенде "
                "общие на оба магазина."
            )
            rop_agents[tenant_id] = AgentLoop(
                llm,
                RopToolRouter(
                    conn,
                    mcp,
                    runtime.hitl_service,
                    worker.latest_summary,
                    ms=ms,
                    tenant_id=tenant_id,
                    tenant_name=display_name,
                ),
                dialog,
                runtime.cart_service,
                role="rop",
                system_prompt=tenant_prompt,
                chat_timeout_s=active.chat_timeout_s,
            )

        app.state.settings = active
        app.state.conn = conn
        app.state.catalog = catalog
        app.state.kb_articles = kb_articles
        app.state.seed_profiles = seed_profiles
        app.state.mcp = mcp
        app.state.llm = llm
        app.state.rest = rest
        app.state.ms = ms
        app.state.dialog = dialog
        app.state.reservations = reservations
        app.state.escalations = escalations
        app.state.inventory = inventory
        app.state.tenants = registry
        app.state.runtimes = runtimes
        app.state.default_tenant_id = default_tenant_id
        app.state.cart_service = cart_service
        app.state.hitl = hitl
        app.state.agent = agent
        app.state.reminders = reminders
        app.state.digests = digests
        app.state.worker = worker
        app.state.rop_router = rop_router
        app.state.rop_agent = rop_agent
        app.state.rop_agents = rop_agents
        worker_task: asyncio.Task[None] | None = None
        if active.autonomy_enabled:
            worker_task = asyncio.create_task(worker.run_forever())
        try:
            yield
        finally:
            if worker_task is not None:
                worker_task.cancel()
                try:
                    await worker_task
                except asyncio.CancelledError:
                    pass
            # Не оставлять незавершённые фоновые синхронизации МойСклад:
            # отменяем и дожидаемся их до закрытия соединения/клиента.
            for runtime in runtimes.values():
                await runtime.cart_service.aclose_ms_sync()
            await mcp.aclose()
            await llm.aclose()
            await rest.aclose()
            if ms is not None:
                await ms.aclose()
            conn.close()

    if settings is not None:
        disable_docs = settings.disable_docs
        rate_limit_enabled = settings.rate_limit_enabled
        trust_proxy = settings.trust_proxy
    else:
        # Конструктор выполняется до lifespan (где грузятся настройки):
        # флаги, влияющие на сборку приложения, читаем из окружения. Сначала
        # подхватываем `.env` — иначе флаги, заданные только там, игнорируются
        # на этапе сборки (load_settings вызывается позже, в lifespan).
        load_dotenv(DEFAULT_ENV_FILE)
        disable_docs = _env_flag("APP_DISABLE_DOCS")
        rate_limit_enabled = _env_flag("APP_RATE_LIMIT_ENABLED")
        trust_proxy = _env_flag("APP_TRUST_PROXY")

    docs_kwargs: dict[str, Any] = {}
    if disable_docs:
        docs_kwargs = {
            "docs_url": None,
            "redoc_url": None,
            "openapi_url": None,
        }

    app = FastAPI(
        title="Агентная касса",
        lifespan=lifespan,
        **docs_kwargs,
    )
    # Порядок важен: последним добавленный middleware — внешний. Rate-limit
    # добавляем первым, CORS — последним, чтобы на ответ 429 тоже попадали
    # CORS-заголовки (иначе браузер видит сетевую ошибку вместо 429).
    if rate_limit_enabled:
        app.add_middleware(RateLimitMiddleware, trust_proxy=trust_proxy)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=(
            settings.allowed_origins
            if settings is not None
            else allowed_origins_from_env()
        ),
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Проверка живости процесса: без БД и внешних вызовов."""
        return {"status": "ok"}

    @app.get("/")
    async def root_redirect() -> RedirectResponse:
        """Корень уводит на витрину демо (со слешем: относительные ассеты)."""
        return RedirectResponse(url="/demo/", status_code=307)

    @app.get("/demo")
    async def demo_redirect() -> RedirectResponse:
        """Без слеша браузер резолвит `site.css`/`site.js` в корень — ведём на `/demo/`."""
        return RedirectResponse(url="/demo/", status_code=307)

    @app.get("/demo/")
    async def demo_index(request: Request) -> FileResponse:
        """Витрина демо: `index.html` из `demo_site_dir`."""
        return _serve_file(
            request.app.state.settings.demo_site_dir / "index.html", "text/html"
        )

    @app.get("/demo/site.js")
    async def demo_site_js(request: Request) -> FileResponse:
        """Скрипт витрины демо."""
        return _serve_file(
            request.app.state.settings.demo_site_dir / "site.js",
            "application/javascript",
        )

    @app.get("/demo/site.css")
    async def demo_site_css(request: Request) -> FileResponse:
        """Стили витрины демо."""
        return _serve_file(
            request.app.state.settings.demo_site_dir / "site.css", "text/css"
        )

    @app.get("/demo/images/{filename}")
    async def demo_image(filename: str, request: Request) -> FileResponse:
        """Картинка витрины: только безопасное имя файла с известным расширением.

        Слэши, `..` и ведущая точка отсекаются до обращения к диску, поэтому
        маршрут не может выйти за каталог `demo/images` и не листает каталог;
        отсутствующий файл — 404.
        """
        if (
            not _IMAGE_NAME_RE.fullmatch(filename)
            or filename.startswith(".")
            or ".." in filename
        ):
            raise HTTPException(status_code=404, detail="картинка не найдена")
        path = request.app.state.settings.demo_site_dir / "images" / filename
        return _serve_file(path, _IMAGE_MEDIA_TYPES[path.suffix.lower()])

    @app.get("/favicon.ico")
    async def favicon(request: Request) -> FileResponse:
        """Иконка сайта для вкладки и закладок (16/32/48/64 в одном ICO)."""
        return _serve_file(
            request.app.state.settings.static_dir / "favicon.ico", "image/x-icon"
        )

    @app.get("/apple-touch-icon.png")
    async def apple_touch_icon(request: Request) -> FileResponse:
        """Иконка iOS «На экран Домой»: квадрат 180×180 без альфы."""
        return _serve_file(
            request.app.state.settings.static_dir / "apple-touch-icon.png", "image/png"
        )

    @app.get("/widget.js")
    async def widget_js(request: Request) -> FileResponse:
        """Скрипт встраивания виджета."""
        return _serve_file(
            request.app.state.settings.static_dir / "widget.js",
            "application/javascript",
        )

    @app.get("/widget")
    async def widget_page(request: Request) -> FileResponse:
        """HTML виджета для iframe."""
        return _serve_file(
            request.app.state.settings.static_dir / "widget.html", "text/html"
        )

    @app.get("/widget-app.js")
    async def widget_app_js(request: Request) -> FileResponse:
        """Логика виджета."""
        return _serve_file(
            request.app.state.settings.static_dir / "widget-app.js",
            "application/javascript",
        )

    @app.get("/widget.css")
    async def widget_css(request: Request) -> FileResponse:
        """Стили виджета."""
        return _serve_file(
            request.app.state.settings.static_dir / "widget.css", "text/css"
        )

    @app.get("/rop")
    async def rop_page(request: Request) -> FileResponse:
        """HTML дашборда РОПа."""
        return _serve_file(
            request.app.state.settings.static_dir / "rop.html", "text/html"
        )

    @app.get("/rop-app.js")
    async def rop_app_js(request: Request) -> FileResponse:
        """Логика дашборда РОПа."""
        return _serve_file(
            request.app.state.settings.static_dir / "rop-app.js",
            "application/javascript",
        )

    @app.get("/rop.css")
    async def rop_css(request: Request) -> FileResponse:
        """Стили дашборда РОПа."""
        return _serve_file(
            request.app.state.settings.static_dir / "rop.css", "text/css"
        )

    @app.post("/api/chat")
    async def chat(payload: ChatRequest, request: Request) -> dict[str, Any]:
        """Обработать сообщение клиента через агентный цикл."""
        message = payload.message.strip()
        if not message:
            raise HTTPException(status_code=400, detail="message не может быть пустым")
        if payload.session_id and payload.session_id.startswith(ROP_SESSION_PREFIX):
            # Клиент не может писать в сессию РОПа: чужая история и роль.
            raise HTTPException(
                status_code=409,
                detail="клиентский чат не может использовать сессию РОПа",
            )
        session_id, agent = _select_chat_agent(payload, request)
        try:
            reply = await agent.chat(session_id, message)
        except LlmNotAllowedError as exc:
            # Детали (модель/провайдер) уже в журнале внешних вызовов (status=error);
            # клиенту — общий текст без внутренностей конфигурации.
            raise HTTPException(status_code=500, detail=LLM_CONFIG_ERROR_TEXT) from exc
        return {
            "session_id": session_id,
            "content": reply.content,
            "steps": reply.steps,
            "degraded": reply.degraded,
            "tool_trace": reply.tool_trace,
        }

    @app.post("/api/chat/stream")
    async def chat_stream(payload: ChatRequest, request: Request) -> StreamingResponse:
        """Обработать сообщение клиента потоком SSE с индикаторами инструментов.

        Валидация входа и выбор сессии/агента — те же, что у `/api/chat`.
        События: `status` (какой инструмент выполняется), `done` (тот же JSON,
        что отдаёт `/api/chat`) и `error` (общий текст без внутренностей).
        Агент идёт отдельной задачей, а генератор читает очередь с коротким
        таймаутом: клиент видит шаги по мере их выполнения, а обрыв клиента
        отменяет задачу.
        """
        message = payload.message.strip()
        if not message:
            raise HTTPException(status_code=400, detail="message не может быть пустым")
        if payload.session_id and payload.session_id.startswith(ROP_SESSION_PREFIX):
            raise HTTPException(
                status_code=409,
                detail="клиентский чат не может использовать сессию РОПа",
            )
        session_id, agent = _select_chat_agent(payload, request)
        return _stream_agent_response(agent, session_id, message)

    @app.post("/api/rop/chat", dependencies=[Depends(_require_admin)])
    async def rop_chat(payload: ChatRequest, request: Request) -> dict[str, Any]:
        """Обработать вопрос РОПа через read-only агентный цикл."""
        message = payload.message.strip()
        if not message:
            raise HTTPException(status_code=400, detail="message не может быть пустым")
        if payload.session_id and not payload.session_id.startswith(ROP_SESSION_PREFIX):
            # Сессия РОПа изолирована префиксом rop-: клиентский id не подходит.
            raise HTTPException(
                status_code=400,
                detail="сессия РОПа должна иметь префикс rop-",
            )
        session_id = payload.session_id or f"{ROP_SESSION_PREFIX}{uuid.uuid4().hex}"
        if payload.tenant is not None:
            tenant_id = _validate_optional_tenant(request, payload.tenant)
            agents: dict[str, AgentLoop] = request.app.state.rop_agents
            if tenant_id is not None and tenant_id in agents:
                agent: AgentLoop = agents[tenant_id]
            else:
                agent = request.app.state.rop_agent
        else:
            agent = request.app.state.rop_agent
        try:
            reply = await agent.chat(session_id, message)
        except LlmNotAllowedError as exc:
            raise HTTPException(status_code=500, detail=LLM_CONFIG_ERROR_TEXT) from exc
        return {
            "session_id": session_id,
            "content": reply.content,
            "steps": reply.steps,
            "degraded": reply.degraded,
            "tool_trace": reply.tool_trace,
        }

    @app.post("/api/rop/chat/stream", dependencies=[Depends(_require_admin)])
    async def rop_chat_stream(
        payload: ChatRequest, request: Request
    ) -> StreamingResponse:
        """SSE-поток ответа РОПа: индикаторы инструментов и финальный `done`.

        Валидация и выбор сессии/агента — те же, что у `/api/rop/chat`.
        """
        message = payload.message.strip()
        if not message:
            raise HTTPException(status_code=400, detail="message не может быть пустым")
        if payload.session_id and not payload.session_id.startswith(
            ROP_SESSION_PREFIX
        ):
            # Сессия РОПа изолирована префиксом rop-: клиентский id не подходит.
            raise HTTPException(
                status_code=400,
                detail="сессия РОПа должна иметь префикс rop-",
            )
        session_id = payload.session_id or f"{ROP_SESSION_PREFIX}{uuid.uuid4().hex}"
        if payload.tenant is not None:
            tenant_id = _validate_optional_tenant(request, payload.tenant)
            agents: dict[str, AgentLoop] = request.app.state.rop_agents
            if tenant_id is not None and tenant_id in agents:
                agent: AgentLoop = agents[tenant_id]
            else:
                agent = request.app.state.rop_agent
        else:
            agent = request.app.state.rop_agent
        return _stream_agent_response(agent, session_id, message)

    @app.get("/api/rop/dashboard", dependencies=[Depends(_require_admin)])
    async def rop_dashboard(
        request: Request, tenant: str | None = Query(default=None)
    ) -> dict[str, Any]:
        """Дашборд РОПа: воронка, неоплаченные, очередь, заявки, вызовы, сводка.

        `tenant` ограничивает локальные данные одним магазином; сводка и
        статистика внешних вызовов остаются общими.
        """
        conn = _conn(request)
        worker: AutonomyWorker = request.app.state.worker
        tenant_id = _validate_optional_tenant(request, tenant)
        open_escalations = request.app.state.escalations.list_open(
            tenant_id=tenant_id
        )
        return {
            "funnel": analytics.funnel_metrics(conn, tenant_id=tenant_id),
            "unpaid": analytics.unpaid_orders(conn, tenant_id=tenant_id),
            "queue": analytics.queue_rows(conn, tenant_id=tenant_id),
            "pending_hitl": _enrich_hitl_requests(
                conn,
                [
                    item.model_dump(mode="json")
                    for item in _hitl(request).list_requests(
                        "pending_approval", tenant_id=tenant_id
                    )
                ],
            ),
            "escalations": [item.to_dict() for item in open_escalations],
            "escalations_open": len(open_escalations),
            "call_stats": analytics.external_call_stats(conn),
            "latest_digest": worker.latest_summary(),
        }

    @app.get("/api/rop/escalations", dependencies=[Depends(_require_admin)])
    async def rop_escalations(
        request: Request,
        status: Literal["open", "resolved"] = Query(default="open"),
        tenant: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """Эскалации на менеджера: по умолчанию только открытые, свежие сверху."""
        escalations: SqliteEscalationAdapter = request.app.state.escalations
        tenant_id = _validate_optional_tenant(request, tenant)
        items = [
            item.to_dict()
            for item in escalations.list_by_status(status, tenant_id=tenant_id)
        ]
        return {"items": items}

    @app.post(
        "/api/rop/escalations/{escalation_id}/resolve",
        dependencies=[Depends(_require_admin)],
    )
    async def rop_escalation_resolve(
        escalation_id: str, payload: EscalationResolve, request: Request
    ) -> dict[str, Any]:
        """Закрыть эскалацию менеджером; неизвестный id — 404, повтор — тот же."""
        escalations: SqliteEscalationAdapter = request.app.state.escalations
        try:
            resolved = escalations.resolve(escalation_id, payload.note)
        except KeyError as exc:
            raise HTTPException(
                status_code=404, detail=f"эскалация {escalation_id!r} не найдена"
            ) from exc
        return {
            "escalation_id": resolved.escalation_id,
            "status": resolved.status,
            "resolved_at": resolved.resolved_at,
        }

    @app.get("/api/moysklad/status", dependencies=[Depends(_require_admin)])
    async def moysklad_status(
        request: Request, tenant: str | None = Query(default=None)
    ) -> dict[str, Any]:
        """Состояние МойСклад: настроен, здоров, заказы, резервы (не бросает).

        `tenant` фильтрует локальный счётчик заказов и активные резервы;
        внешние последние заказы МойСклад и сам аккаунт в демо-стенде общие.
        """
        conn = _conn(request)
        tenant_id = _validate_optional_tenant(request, tenant)
        ms: MoySkladClient | None = request.app.state.ms
        reservations: SqliteReservationAdapter = request.app.state.reservations
        stats = {"synced": 0, "failed": 0, "not_configured": 0}
        # Синтетические демо-заказы (demo-*) на склад не отправляются по
        # замыслу — их платёжные id не должны уходить в реальный МойСклад.
        # Считать их «не отправленными» значит врать о подключённом складе.
        demo_filter = "NOT (ms_sync_status = 'not_configured' AND order_id LIKE 'demo-%')"
        if tenant_id is None:
            rows = conn.execute(
                "SELECT ms_sync_status, COUNT(*) AS total FROM orders "
                f"WHERE {demo_filter} "
                "GROUP BY ms_sync_status"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT ms_sync_status, COUNT(*) AS total FROM orders "
                f"WHERE {demo_filter} AND tenant_id = ? "
                "GROUP BY ms_sync_status",
                (tenant_id,),
            ).fetchall()
        for row in rows:
            status = str(row["ms_sync_status"])
            if status in stats:
                stats[status] = int(row["total"])
        if tenant_id is None:
            active_reservations = len(reservations.list_active(limit=1000))
        else:
            active_row = conn.execute(
                "SELECT COUNT(*) AS total FROM stock_reservations r "
                "WHERE r.status = 'active' AND r.expires_at > ? "
                "AND EXISTS (SELECT 1 FROM orders o WHERE o.order_id = r.order_id "
                "AND o.tenant_id = ?)",
                (utc_now_iso(), tenant_id),
            ).fetchone()
            active_reservations = int(active_row["total"]) if active_row else 0
        if ms is None:
            return {
                "configured": False,
                "healthy": None,
                "orders": stats,
                "active_reservations": active_reservations,
                "recent_orders": [],
                "shared_account": True,
                "error": None,
            }
        healthy: bool | None = None
        error_text: str | None = None
        recent: list[dict[str, Any]] = []
        try:
            async with asyncio.timeout(MOYSKLAD_STATUS_TIMEOUT_S):
                healthy = await ms.health_check()
                rows = await ms.list_recent_orders(limit=5)
                recent = [
                    {
                        "id": row.get("id"),
                        "name": row.get("name"),
                        "sum": row.get("sum"),
                        "moment": row.get("moment"),
                    }
                    for row in rows
                    if isinstance(row, dict)
                ]
        except TimeoutError:
            # Честный отказ, не «зелёный» статус: МойСклад не ответил вовремя.
            healthy = False
            error_text = f"МойСклад не ответил за {MOYSKLAD_STATUS_TIMEOUT_S:g} с"
        except MoySkladError as exc:
            healthy = False
            error_text = str(exc)
        return {
            "configured": True,
            "healthy": healthy,
            "orders": stats,
            "active_reservations": active_reservations,
            "recent_orders": recent,
            "shared_account": True,
            "error": error_text,
        }

    @app.get("/api/rop/sessions", dependencies=[Depends(_require_admin)])
    async def rop_sessions(
        request: Request, tenant: str | None = Query(default=None)
    ) -> list[dict[str, Any]]:
        """Клиентские сессии: время, канал, число сообщений, итог корзины/заказа.

        `tenant` ограничивает список сессиями одного магазина.
        """
        conn = _conn(request)
        tenant_id = _validate_optional_tenant(request, tenant)
        tenant_clause = " AND s.tenant_id = ?" if tenant_id is not None else ""
        params: tuple[Any, ...] = (tenant_id,) if tenant_id is not None else ()
        rows = conn.execute(
            "SELECT s.session_id, s.created_at, s.channel, s.client_name, "
            "s.client_contact, s.tenant_id, "
            "(SELECT COUNT(*) FROM messages m WHERE m.session_id = s.session_id) AS messages, "
            "(SELECT COALESCE(SUM(ci.amount), 0) FROM cart_items ci "
            " WHERE ci.session_id = s.session_id) AS cart_total, "
            "(SELECT COALESCE(SUM(o.total_rub), 0) FROM orders o "
            " WHERE o.session_id = s.session_id AND o.status = 'paid') AS paid_total, "
            "(SELECT COUNT(*) FROM orders o "
            " WHERE o.session_id = s.session_id AND o.status != 'cancelled') "
            "AS orders_count, "
            "(SELECT COALESCE(SUM(o.total_rub), 0) FROM orders o "
            " WHERE o.session_id = s.session_id AND o.status != 'cancelled') "
            "AS orders_total, "
            "(SELECT COALESCE(SUM(o.paid_rub), 0) FROM orders o "
            " WHERE o.session_id = s.session_id AND o.status != 'cancelled') "
            "AS orders_paid "
            "FROM sessions s WHERE s.role = 'client'"
            f"{tenant_clause} "
            "ORDER BY s.created_at DESC, s.rowid DESC",
            params,
        ).fetchall()
        return [
            {
                "session_id": row["session_id"],
                "created_at": row["created_at"],
                "channel": row["channel"],
                "tenant_id": row["tenant_id"],
                "client_name": row["client_name"] or "",
                "client_contact": row["client_contact"] or "",
                "messages": int(row["messages"]),
                "cart_total_rub": round(float(row["cart_total"]), 2),
                "paid_total_rub": round(float(row["paid_total"]), 2),
                "orders_count": int(row["orders_count"]),
                "orders_total_rub": round(float(row["orders_total"]), 2),
                "orders_paid_rub": round(float(row["orders_paid"]), 2),
            }
            for row in rows
        ]

    @app.get("/api/rop/sessions/{session_id}", dependencies=[Depends(_require_admin)])
    async def rop_session_detail(session_id: str, request: Request) -> dict[str, Any]:
        """Сессия клиента: сообщения по порядку, корзина и заказы; 404 если нет."""
        conn = _conn(request)
        session = conn.execute(
            "SELECT session_id, role, channel, client_name, client_contact, created_at "
            "FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if session is None or session["role"] != "client":
            # Сессии РОПа не клиентские: их история не показывается как клиентская.
            raise HTTPException(status_code=404, detail=f"сессия {session_id!r} не найдена")
        messages = [
            {"role": message.role, "content": message.content}
            for message in SqliteDialogStore(conn).history(session_id)
        ]
        orders = [
            order.model_dump(mode="json")
            for order in SqliteOrderAdapter(conn).list_orders(session_id)
        ]
        return {
            "session_id": session["session_id"],
            "role": session["role"],
            "channel": session["channel"],
            "client_name": session["client_name"] or "",
            "client_contact": session["client_contact"] or "",
            "created_at": session["created_at"],
            "messages": messages,
            "cart": _cart_service(request).cart_snapshot(session_id),
            "orders": orders,
        }

    @app.get("/api/tenants")
    async def get_tenants(request: Request) -> dict[str, Any]:
        """Публичный список тенантов: бренд, депозит и зоны доставки."""
        runtimes: dict[str, TenantRuntime] = request.app.state.runtimes
        tenants: list[dict[str, Any]] = []
        for tenant_id, runtime in runtimes.items():
            profile = runtime.profile
            tenants.append(
                {
                    "tenant_id": tenant_id,
                    "display_name": (
                        profile.display_name if profile is not None else "Лесобаза"
                    ),
                    "brand_name": (
                        profile.brand_name if profile is not None else "Лесобаза"
                    ),
                    "tagline": profile.tagline if profile is not None else "",
                    "deposit_percent": (
                        profile.deposit_percent if profile is not None else 0.20
                    ),
                    "deposit_min_rub": (
                        profile.deposit_min_rub if profile is not None else 3000
                    ),
                    "delivery_zones": (
                        [zone.model_dump(mode="json") for zone in profile.delivery_zones]
                        if profile is not None
                        else []
                    ),
                }
            )
        return {
            "default_tenant_id": request.app.state.default_tenant_id,
            "tenants": tenants,
        }

    @app.get("/api/catalog")
    async def get_catalog(
        request: Request, tenant: str | None = Query(default=None)
    ) -> Any:
        """Публичный каталог тенанта с остатками (без tenant — дефолтный).

        `stock_pieces` — доступный остаток: остаток inventory минус свежие
        активные резервы склада (сумма по длинам); 0, если для SKU записи нет
        (услуги и штучные товары остатка не имеют).
        Неизвестный тенант — 400 JSON `{"error": ...}`.
        """
        runtimes: dict[str, TenantRuntime] = request.app.state.runtimes
        tenant_id = tenant or request.app.state.default_tenant_id
        runtime = runtimes.get(tenant_id)
        if runtime is None:
            return JSONResponse(
                status_code=400,
                content={"error": f"неизвестный тенант {tenant_id!r}"},
            )
        catalog: Catalog = runtime.catalog
        inventory = SqliteInventoryAdapter(_conn(request))
        reservations: SqliteReservationAdapter = request.app.state.reservations

        def stock_pieces(sku: str) -> int:
            """Доступно = остаток минус свежие активные резервы по длинам."""
            total = 0
            for length_mm, qty in inventory.stock_by_sku(sku).items():
                total += max(0, qty - reservations.active_pieces(sku, length_mm))
            return total

        lumber = [
            {**item.model_dump(mode="json"), "stock_pieces": stock_pieces(item.sku)}
            for item in catalog.lumber
        ]
        piece_goods = [
            {
                **good.model_dump(mode="json"),
                "stock_pieces": stock_pieces(good.sku),
            }
            for good in catalog.piece_goods
        ]
        services = [service.model_dump(mode="json") for service in catalog.services]
        return {
            "meta": dict(catalog.meta),
            "lumber": lumber,
            "services": services,
            "piece_goods": piece_goods,
        }

    @app.get("/api/digests/latest", dependencies=[Depends(_require_admin)])
    async def latest_digest(request: Request) -> dict[str, Any]:
        """Последняя утренняя сводка; если её нет — собрать и сохранить."""
        worker: AutonomyWorker = request.app.state.worker
        return worker.latest_summary()

    @app.get("/api/digests", dependencies=[Depends(_require_admin)])
    async def list_digests(
        request: Request, limit: int = Query(default=20, ge=1, le=200)
    ) -> list[dict[str, Any]]:
        """Последние утренние сводки (новые первыми)."""
        digests: SqliteDigestAdapter = request.app.state.digests
        return [
            {
                "id": digest.id,
                "ts": digest.ts,
                "payload": digest.payload,
                "summary_text": digest.summary_text,
            }
            for digest in digests.list(limit)
        ]

    @app.post("/api/autonomy/tick", dependencies=[Depends(_require_admin)])
    async def autonomy_tick(
        request: Request,
        payload: AutonomyTickRequest | None = None,
    ) -> dict[str, Any]:
        """Ручной тик автономности: polling, напоминания и сводка.

        Тело необязательно: без него тик идёт с обычным порогом напоминаний.
        """
        worker: AutonomyWorker = request.app.state.worker
        force = payload.force_reminders if payload is not None else False
        return await worker.run_tick(force_reminders=force)

    @app.get("/api/sessions/{session_id}/cart")
    async def get_cart(session_id: str, request: Request) -> dict[str, Any]:
        """Снапшот корзины сессии (пустая корзина — пустой список позиций)."""
        return _cart_for_session(request, session_id).cart_snapshot(session_id)

    @app.get("/api/sessions/{session_id}/state")
    async def session_state(session_id: str, request: Request) -> dict[str, Any]:
        """Состояние сессии для виджета: контакт, история, буфер, корзина, заказы.

        Уведомления отдаются `peek`-ом без удаления: буфер дренит только
        агентный цикл, иначе порядок `tool_calls` → `tool` мог бы сломаться.
        Заявки отдаются в клиентском представлении (белый список полей): без
        решений менеджера, заметок и внутренних id денежных операций.
        Несуществующая сессия — 404; сессия РОПа (префикс `rop-`) — 409.
        """
        if session_id.startswith(ROP_SESSION_PREFIX):
            raise HTTPException(
                status_code=409,
                detail="клиентское состояние недоступно для сессии РОПа",
            )
        conn = _conn(request)
        row = conn.execute(
            "SELECT session_id, client_name, client_contact FROM sessions "
            "WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"сессия {session_id!r} не найдена")
        dialog = SqliteDialogStore(conn)
        tenant_id = dialog.get_session_tenant(session_id)
        runtimes: dict[str, TenantRuntime] = request.app.state.runtimes
        runtime = runtimes.get(tenant_id) or runtimes[
            request.app.state.default_tenant_id
        ]
        cart = _cart_service(request).cart_snapshot(session_id)
        cart_state = SqliteOrderAdapter(conn).get_cart(session_id)
        if cart_state is not None:
            estimate = 0.0
            if (
                runtime.profile is not None
                and cart_state.delivery_mode == "delivery"
                and cart_state.delivery_zone
            ):
                for zone in runtime.profile.delivery_zones:
                    if zone.zone_id == cart_state.delivery_zone:
                        estimate = float(zone.estimate_rub)
                        break
            cart.update(
                {
                    "payment_mode": cart_state.payment_mode,
                    "delivery_mode": cart_state.delivery_mode,
                    "delivery_zone": cart_state.delivery_zone,
                    "delivery_estimate_rub": estimate,
                }
            )
        messages = [
            {"role": message.role, "content": message.content}
            for message in dialog.history(session_id)
            if message.role in ("user", "assistant") and message.content
        ]
        orders = [
            order.model_dump(mode="json")
            for order in SqliteOrderAdapter(conn).list_orders(session_id)
        ]
        change_requests = [
            _client_change_request(request_item)
            for request_item in SqliteChangeRequestAdapter(conn).list_for_session(
                session_id=session_id
            )
        ]
        return {
            "session_id": row["session_id"],
            "tenant_id": tenant_id,
            "client_name": row["client_name"] or "",
            "client_contact": row["client_contact"] or "",
            "require_contact": request.app.state.settings.require_contact,
            "messages": messages,
            "notifications": dialog.peek_notifications(session_id),
            "cart": cart,
            "orders": orders,
            "change_requests": change_requests,
        }

    @app.post("/api/sessions/{session_id}/escalate")
    async def escalate_session(
        session_id: str, payload: EscalationCreate, request: Request
    ) -> dict[str, Any]:
        """Передать обращение клиента менеджеру (клиентский, без ключа админа).

        Контакт берётся из сессии в БД и клиенту в ответе не возвращается.
        Нет сессии — 404; повтор по открытой причине вернёт ту же заявку.
        """
        row = _conn(request).execute(
            "SELECT tenant_id, client_contact FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=404, detail=f"сессия {session_id!r} не найдена"
            )
        tenant_id = str(row["tenant_id"] or "lumber")
        reason = (payload.reason.strip() or "client_request")[:200]
        escalation = request.app.state.escalations.create(
            tenant_id,
            session_id,
            reason,
            summary=payload.summary.strip()[:500],
            client_contact=str(row["client_contact"] or ""),
        )
        return {"escalation_id": escalation.escalation_id, "status": "open"}

    @app.patch("/api/sessions/{session_id}/contact")
    async def patch_contact(
        session_id: str, payload: ContactPatchRequest, request: Request
    ) -> dict[str, Any]:
        """Обновить контакт клиента: имя и/или способ связи (≤100 символов).

        Отсутствующее поле не меняется, пустая строка очищает. Оба поля
        отсутствуют — 400; сессия РОПа — 409; нет сессии — 404.
        """
        if session_id.startswith(ROP_SESSION_PREFIX):
            raise HTTPException(
                status_code=409,
                detail="клиентский контакт недоступен для сессии РОПа",
            )
        if payload.client_name is None and payload.client_contact is None:
            raise HTTPException(
                status_code=400, detail="нужно передать client_name или client_contact"
            )
        name = (
            payload.client_name.strip() if payload.client_name is not None else None
        )
        contact = (
            payload.client_contact.strip()
            if payload.client_contact is not None
            else None
        )
        if (name is not None and len(name) > 100) or (
            contact is not None and len(contact) > 100
        ):
            raise HTTPException(
                status_code=400, detail="контакт не должен быть длиннее 100 символов"
            )
        conn = _conn(request)
        dialog = SqliteDialogStore(conn)
        current = dialog.get_contact(session_id)
        if current is None:
            raise HTTPException(status_code=404, detail=f"сессия {session_id!r} не найдена")
        stored_name = name if name is not None else current[0]
        stored_contact = contact if contact is not None else current[1]
        dialog.set_contact(session_id, stored_name, stored_contact)
        return {
            "session_id": session_id,
            "client_name": stored_name,
            "client_contact": stored_contact,
        }

    @app.patch("/api/sessions/{session_id}/cart")
    async def patch_cart(
        session_id: str, payload: CartPatchRequest, request: Request
    ) -> dict[str, Any]:
        """Ручная правка корзины с пересчётом строк и итога."""
        service = _cart_for_session(request, session_id)
        try:
            service.patch_cart(session_id, payload.changes)
        except (CartValidationError, KeyError, ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return service.cart_snapshot(session_id)

    @app.get("/api/orders/{order_id}")
    async def get_order(order_id: str, request: Request) -> dict[str, Any]:
        """Заказ по идентификатору или 404."""
        orders = SqliteOrderAdapter(_conn(request))
        order = orders.get_order(order_id)
        if order is None:
            raise HTTPException(status_code=404, detail=f"заказ {order_id!r} не найден")
        return order.model_dump()

    @app.post("/api/orders/{order_id}/sync-payment")
    async def sync_payment(order_id: str, request: Request) -> dict[str, Any]:
        """Синхронизировать статус платежа заказа через MCP get_payment."""
        orders = SqliteOrderAdapter(_conn(request))
        existing = orders.get_order(order_id)
        service = (
            _cart_for_session(request, existing.session_id)
            if existing is not None
            else _cart_service(request)
        )
        try:
            order = await service.sync_payment(order_id)
        except (CartValidationError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except McpUnavailableError as exc:
            raise HTTPException(status_code=503, detail=MCP_UNAVAILABLE_TEXT) from exc
        except McpError as exc:
            raise HTTPException(status_code=502, detail=MCP_ERROR_TEXT) from exc
        return order.model_dump()

    @app.get("/api/hitl/requests", dependencies=[Depends(_require_admin)])
    async def list_hitl_requests(
        request: Request,
        status: str | None = Query(default=None),
        tenant: str | None = Query(default=None),
    ) -> list[dict[str, Any]]:
        """Заявки на изменение заказов, опционально по статусу и магазину."""
        tenant_id = _validate_optional_tenant(request, tenant)
        conn = _conn(request)
        return _enrich_hitl_requests(
            conn,
            [
                item.model_dump(mode="json")
                for item in _hitl(request).list_requests(status, tenant_id=tenant_id)
            ],
        )

    @app.get("/api/hitl/requests/{request_id}", dependencies=[Depends(_require_admin)])
    async def get_hitl_request(request_id: str, request: Request) -> dict[str, Any]:
        """Заявка по идентификатору или 404."""
        try:
            item = _hitl(request).get_request(request_id)
        except HitlError as exc:
            raise _hitl_http_error(exc) from exc
        return item.model_dump(mode="json")

    @app.post(
        "/api/hitl/requests/{request_id}/approve",
        dependencies=[Depends(_require_admin)],
    )
    async def approve_hitl_request(
        request_id: str,
        payload: HitlDecisionRequest,
        request: Request,
    ) -> dict[str, Any]:
        """Апрув менеджера: исполнение заявки (возврат/доплата/без оплаты)."""
        try:
            item = await _hitl(request).approve_request(
                request_id, payload.manager_name, payload.note
            )
        except HitlError as exc:
            raise _hitl_http_error(exc) from exc
        return item.model_dump(mode="json")

    @app.post(
        "/api/hitl/requests/{request_id}/reject",
        dependencies=[Depends(_require_admin)],
    )
    async def reject_hitl_request(
        request_id: str,
        payload: HitlDecisionRequest,
        request: Request,
    ) -> dict[str, Any]:
        """Отказ менеджера: заявка отклонена, заказ не меняется."""
        try:
            item = await _hitl(request).reject_request(
                request_id, payload.manager_name, payload.note
            )
        except HitlError as exc:
            raise _hitl_http_error(exc) from exc
        return item.model_dump(mode="json")

    @app.get("/api/hitl/audit", dependencies=[Depends(_require_admin)])
    async def hitl_audit(
        request: Request, limit: int = Query(default=100, ge=1, le=500)
    ) -> list[dict[str, Any]]:
        """Последние записи аудит-лога решений по заявкам."""
        return _hitl(request).audit_log(limit)

    @app.get("/api/orders/{order_id}/refunds", dependencies=[Depends(_require_admin)])
    async def order_refunds(order_id: str, request: Request) -> dict[str, Any]:
        """История возвратов по платежу заказа через REST API ЮKassa."""
        order = SqliteOrderAdapter(_conn(request)).get_order(order_id)
        if order is None:
            raise HTTPException(status_code=404, detail=f"заказ {order_id!r} не найден")
        if not order.yookassa_payment_id:
            # Без платежа возвратов быть не может: 409, а не пустой список.
            raise HTTPException(status_code=409, detail=NO_PAYMENT_TEXT)
        try:
            history = await _hitl(request).refund_history(order.yookassa_payment_id)
        except HitlError as exc:
            raise HTTPException(
                status_code=503, detail=REFUNDS_UNAVAILABLE_TEXT
            ) from exc
        return {
            "payment_id": order.yookassa_payment_id,
            "items": history.get("items", []),
            "next_cursor": history.get("next_cursor"),
        }

    @app.get("/api/logs/external", dependencies=[Depends(_require_admin)])
    async def external_logs(
        request: Request, limit: int = Query(default=50, ge=1, le=500)
    ) -> list[dict[str, Any]]:
        """Последние внешние вызовы; секреты уже замаскированы при записи."""
        return recent_calls(_conn(request), limit)

    @app.post("/api/demo/reset", dependencies=[Depends(_require_operator)])
    async def demo_reset(
        request: Request, seed_night: bool = Query(default=False)
    ) -> dict[str, Any]:
        """Вернуть демо-данные к исходному состоянию; опционально — ночной сид."""
        conn = _conn(request)
        catalog: Catalog = request.app.state.catalog
        kb_articles: list[dict[str, str]] = request.app.state.kb_articles
        profiles: list[tuple[Catalog, list[dict[str, str]], str]] = (
            request.app.state.seed_profiles
        )
        if seed_night:
            seeded = build_night_seed(conn, catalog, kb_articles, profiles=profiles)
            return {"status": "ok", "seeded_sessions": seeded}
        reset_and_seed_all(conn, profiles)
        return {"status": "ok", "seeded_sessions": []}

    return app


app = create_app()
