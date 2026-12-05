"""Защита демо-стенда: in-memory rate-limit middleware.

Скользящее окно в памяти процесса: на каждый маршрут задаётся свой лимит
на ключ и, опционально, глобальный кап на всю группу. Зависимостей сверх
Starlette/FastAPI нет, состояние живёт в памяти одного воркера — этого
достаточно, чтобы ограничить злоупотребление стендом.

Схема ключей:

- обычно ключ — клиент: `X-Forwarded-For` (первый адрес) при
  `trust_proxy=True`, иначе `request.client.host`; без адреса — `unknown`;
- для чата (`session_scoped`) бакет считается по идентификатору сессии из
  тела `POST /api/chat` (`session_id`), а не по IP: за общим Wi-Fi/NAT все
  посетители иначе делили бы один бакет. Тело буферизуется только для этого
  маршрута и только до 64 КБ; больше, `session_id` длиннее 128 символов или
  его нет — fallback на IP. Для чата действуют оба лимита: на сессию и
  страховочный на IP;
- дешёвые локальные правки корзины и контакта (`cart_edit`: `POST/PATCH/DELETE`
  под `/api/sessions`) ограничены щедро (30/мин), а дорогие денежные мутации
  (`payment_mutation`: `POST/PATCH/DELETE` под `/api/orders`) — 5/мин;
- операторские роуты ключуются по IP.

Превышение лимита — 429 с заголовком `Retry-After` в секундах до конца
окна и предупреждением в лог. CORS-заголовки на 429 добавляет внешний
`CORSMiddleware` (порядок добавления middleware задаётся в `create_app`).

Модуль подключается фабрикой приложения как
`from app.rate_limit import RateLimitMiddleware`; `add_middleware(...)`
передаёт `limits`, `trust_proxy`, `enabled`, `clock` в конструктор.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive

LOGGER = logging.getLogger(__name__)

TOO_MANY_REQUESTS_DETAIL = "Too many requests"
UNKNOWN_CLIENT = "unknown"
GLOBAL_KEY = "__global__"
# Ограничение буфера тела чата для извлечения `session_id` (JSON маленький).
MAX_SESSION_BODY_BYTES = 64 * 1024
# Длинный идентификатор сессии не ключуется отдельно (совпадает с ChatRequest):
# иначе поток случайных длинных строк раздувал бы словарь событий.
MAX_SESSION_ID_LENGTH = 128
# Полная чистка словарей событий: не чаще, чем раз в N попаданий, либо при
# превышении порога ключей (поток уникальных IP/сессий).
CLEANUP_EVERY_HITS = 1024
CLEANUP_KEY_THRESHOLD = 10_000


@dataclass(frozen=True)
class Limit:
    """Порог окна: не более `limit` запросов за `window_seconds` секунд."""

    limit: int
    window_seconds: float


@dataclass(frozen=True)
class Rule:
    """Правило группы: префиксы маршрутов и лимиты на клиента/глобальный кап.

    `methods` сужает правило до методов (`None` — любые). `session_scoped`
    означает, что ключ бакета — идентификатор сессии из тела запроса;
    `per_session` задаёт отдельный лимит на сессию, а `per_ip` остаётся
    страховочным лимитом на IP.
    """

    group: str
    prefixes: tuple[str, ...]
    per_ip: Limit | None = None
    global_: Limit | None = None
    methods: tuple[str, ...] | None = None
    session_scoped: bool = False
    per_session: Limit | None = None


def _default_rules() -> dict[str, Rule]:
    """Правила по умолчанию: чат, платёжные маршруты и операторские роуты."""
    return {
        "chat": Rule(
            group="chat",
            prefixes=("/api/chat",),
            per_ip=Limit(limit=60, window_seconds=60.0),
            global_=Limit(limit=200, window_seconds=3600.0),
            session_scoped=True,
            per_session=Limit(limit=10, window_seconds=60.0),
        ),
        # Локальные правки корзины/контакта: частые и дешёвые (клик «+/−»).
        "cart_edit": Rule(
            group="cart_edit",
            prefixes=("/api/sessions",),
            per_ip=Limit(limit=30, window_seconds=60.0),
            methods=("POST", "PATCH", "DELETE"),
        ),
        # Денежные мутации заказов: редкие, дорогие действия.
        "payment_mutation": Rule(
            group="payment_mutation",
            prefixes=("/api/orders",),
            per_ip=Limit(limit=5, window_seconds=60.0),
            methods=("POST", "PATCH", "DELETE"),
        ),
        # Чтение состояния виджета опрашивается раз в 5 с: 60/мин с запасом.
        "payment_read": Rule(
            group="payment_read",
            prefixes=("/api/sessions", "/api/orders"),
            per_ip=Limit(limit=60, window_seconds=60.0),
        ),
        # Операторская панель: несколько дашбордов за NAT дают всплески.
        "operator": Rule(
            group="operator",
            prefixes=(
                "/api/admin",
                "/api/hitl",
                "/api/rop",
                "/api/autonomy",
                "/api/demo",
                "/api/moysklad",
                "/api/digests",
            ),
            per_ip=Limit(limit=60, window_seconds=60.0),
        ),
    }


class SlidingWindow:
    """Скользящее окно событий на ключ: считает попадания за последнее окно.

    `clock` инъецируется для тестов: окно не зависит от `time.monotonic`,
    поэтому границу можно двигать без ожидания. Пустые записи удаляются,
    чтобы словарь не рос на каждый новый IP/сессию.
    """

    def __init__(
        self,
        limit: int,
        window_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._clock = clock
        self._events: dict[str, deque[float]] = {}
        self._hits_since_cleanup = 0

    def _cleanup(self, now: float) -> None:
        """Пройти по всем ключам и удалить пустые/истёкшие записи.

        Нужна для потока уникальных ключей (IP/сессии), которые больше не
        запрашиваются: без полного прохода их записи висят до следующего
        обращения к тому же ключу. Стоимость O(число ключей), поэтому
        запускается не на каждом запросе.
        """
        cutoff = now - self.window_seconds
        for key in list(self._events):
            events = self._events[key]
            while events and events[0] <= cutoff:
                events.popleft()
            if not events:
                del self._events[key]

    def _maybe_cleanup(self, now: float) -> None:
        """Запустить полную чистку по счётчику попаданий или порогу ключей."""
        self._hits_since_cleanup += 1
        if (
            self._hits_since_cleanup >= CLEANUP_EVERY_HITS
            or len(self._events) > CLEANUP_KEY_THRESHOLD
        ):
            self._cleanup(now)
            self._hits_since_cleanup = 0

    def _prune(self, key: str, now: float) -> deque[float]:
        """Отбросить события вне окна; пустую запись удалить и вернуть очередь.

        Возвращённая очередь может быть не связана со словарём (если запись
        удалена): `hit` кладёт её обратно после успешного учёта.
        """
        events = self._events.get(key)
        if events is None:
            return deque()
        cutoff = now - self.window_seconds
        while events and events[0] <= cutoff:
            events.popleft()
        if not events:
            self._events.pop(key, None)
            return deque()
        return events

    def hit(self, key: str) -> tuple[bool, float]:
        """Учесть запрос: `(allowed, retry_after_seconds)`.

        Если лимит не превышен, событие записывается и возвращается
        `(True, 0.0)`. Иначе возвращается `(False, секунды до освобождения)`,
        где секунды считаются до выхода самого старого события из окна.
        """
        now = self._clock()
        self._maybe_cleanup(now)
        events = self._prune(key, now)
        if len(events) >= self.limit:
            retry_after = self.window_seconds - (now - events[0])
            return False, max(retry_after, 0.0)
        events.append(now)
        self._events[key] = events
        return True, 0.0


def resolve_client_key(request: Request, trust_proxy: bool) -> str:
    """Ключ клиента: XFF (первый адрес) при `trust_proxy`, иначе `client.host`."""
    if trust_proxy:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first
    client = request.client
    if client is None or not getattr(client, "host", None):
        return UNKNOWN_CLIENT
    return client.host


async def _read_body_capped(receive: Receive, cap: int) -> tuple[bytes | None, Receive]:
    """Прочитать тело до `cap` байт и вернуть `(body, replay_receive)`.

    `body` — `None`, если тело больше `cap` (вызывающий не парсит его).
    `replay_receive` отдаёт уже прочитанные сообщения, а затем делегирует
    исходному `receive`, поэтому downstream получает тело целиком.
    """
    messages: list[Message] = []
    size = 0
    too_big = False
    while True:
        message = await receive()
        messages.append(message)
        size += len(message.get("body", b""))
        if message.get("type") != "http.request" or not message.get("more_body"):
            break
        if size > cap:
            too_big = True
            break

    if too_big:
        body: bytes | None = None
    else:
        body = b"".join(
            message.get("body", b"")
            for message in messages
            if message.get("type") == "http.request"
        )

    index = 0

    async def replay() -> Message:
        nonlocal index
        if index < len(messages):
            message = messages[index]
            index += 1
            return message
        return await receive()

    return body, replay


def _session_id_from_body(body: bytes) -> str | None:
    """`session_id` из JSON-тела запроса чата; мусор/отсутствие — `None`."""
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if isinstance(data, dict):
        session_id = data.get("session_id")
        if (
            isinstance(session_id, str)
            and session_id.strip()
            and len(session_id.strip()) <= MAX_SESSION_ID_LENGTH
        ):
            return session_id.strip()
    return None


def _path_matches(path: str, prefixes: tuple[str, ...]) -> bool:
    """Совпадение по префиксу с границей сегмента пути (`/api/chat` != `/api/chats`)."""
    for prefix in prefixes:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


class RateLimitMiddleware:
    """ASGI-middleware со скользящими окнами по группам маршрутов."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        limits: dict[str, Rule] | None = None,
        trust_proxy: bool = False,
        enabled: bool = True,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.app = app
        self.trust_proxy = trust_proxy
        self.enabled = enabled
        self._clock = clock if clock is not None else time.monotonic

        rules = _default_rules()
        if limits:
            rules.update(limits)

        self._rules: list[Rule] = list(rules.values())
        self._per_ip: dict[str, SlidingWindow] = {}
        self._session: dict[str, SlidingWindow] = {}
        self._global: dict[str, SlidingWindow] = {}
        for rule in self._rules:
            if rule.per_ip is not None:
                self._per_ip[rule.group] = SlidingWindow(
                    rule.per_ip.limit, rule.per_ip.window_seconds, self._clock
                )
            if rule.per_session is not None:
                self._session[rule.group] = SlidingWindow(
                    rule.per_session.limit, rule.per_session.window_seconds, self._clock
                )
            if rule.global_ is not None:
                self._global[rule.group] = SlidingWindow(
                    rule.global_.limit, rule.global_.window_seconds, self._clock
                )

    def _match_rule(self, path: str, method: str) -> Rule | None:
        """Первое правило, чьи префиксы и метод покрывают запрос."""
        for rule in self._rules:
            if rule.methods is not None and method not in rule.methods:
                continue
            if _path_matches(path, rule.prefixes):
                return rule
        return None

    async def __call__(self, scope: dict, receive: Receive, send: Callable) -> None:
        if scope["type"] != "http" or not self.enabled:
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        rule = self._match_rule(request.url.path, request.method)
        if rule is None:
            await self.app(scope, receive, send)
            return

        client_key = resolve_client_key(request, self.trust_proxy)
        blocked_retry: float | None = None

        session_id: str | None = None
        if rule.session_scoped:
            body, receive = await _read_body_capped(receive, MAX_SESSION_BODY_BYTES)
            session_id = _session_id_from_body(body) if body else None

        # Сначала страховочный лимит на IP: отклонённый по IP запрос не должен
        # создавать новый ключ `session:*` (иначе поток уникальных session_id
        # раздувал бы словарь событий).
        per_ip = self._per_ip.get(rule.group)
        if per_ip is not None:
            allowed, retry_after = per_ip.hit(f"ip:{client_key}")
            if not allowed:
                blocked_retry = retry_after

        if blocked_retry is None and rule.session_scoped:
            session_window = self._session.get(rule.group)
            if session_id is not None and session_window is not None:
                allowed, retry_after = session_window.hit(f"session:{session_id}")
                if not allowed:
                    blocked_retry = retry_after

        if blocked_retry is None:
            global_window = self._global.get(rule.group)
            if global_window is not None:
                allowed, retry_after = global_window.hit(GLOBAL_KEY)
                if not allowed:
                    blocked_retry = retry_after

        if blocked_retry is None:
            await self.app(scope, receive, send)
            return

        retry_seconds = max(1, math.ceil(blocked_retry))
        LOGGER.warning(
            "Rate limit exceeded: group=%s client=%s path=%s",
            rule.group,
            client_key,
            request.url.path,
        )
        response: Response = JSONResponse(
            status_code=429,
            content={"detail": TOO_MANY_REQUESTS_DETAIL},
            headers={"Retry-After": str(retry_seconds)},
        )
        await response(scope, receive, send)
