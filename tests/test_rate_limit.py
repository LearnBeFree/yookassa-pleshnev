"""Юнит-тесты rate-limit middleware: лимиты по группам, окно и ключ клиента."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.requests import Request

from app.rate_limit import (
    Limit,
    RateLimitMiddleware,
    Rule,
    SlidingWindow,
    resolve_client_key,
)


class ChatEcho(BaseModel):
    """Тело чата для проверки, что middleware-буферизация не съедает его."""

    session_id: str
    message: str = ""


def make_app(
    *,
    limits: dict[str, Rule] | None = None,
    trust_proxy: bool = False,
    clock: Callable[[], float] | None = None,
) -> FastAPI:
    """Минимальное приложение с middleware и маршрутами тестируемых групп."""
    app = FastAPI()
    app.add_middleware(
        RateLimitMiddleware,
        limits=limits,
        trust_proxy=trust_proxy,
        clock=clock,
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/")
    async def root() -> dict[str, str]:
        return {"ok": "root"}

    @app.post("/api/chat")
    async def chat() -> dict[str, str]:
        return {"ok": "chat"}

    @app.post("/api/chat/echo")
    async def chat_echo(body: ChatEcho) -> dict[str, str]:
        return body.model_dump()

    @app.post("/api/orders/{order_id}")
    async def order(order_id: str) -> dict[str, str]:
        return {"ok": order_id}

    @app.get("/api/orders/{order_id}")
    async def order_get(order_id: str) -> dict[str, str]:
        return {"ok": order_id}

    @app.get("/api/sessions/{session_id}/state")
    async def session_state(session_id: str) -> dict[str, str]:
        return {"ok": session_id}

    @app.post("/api/sessions/{session_id}/cart")
    async def session_cart_post(session_id: str) -> dict[str, str]:
        return {"ok": session_id}

    @app.get("/api/rop/dashboard")
    async def rop() -> dict[str, str]:
        return {"ok": "rop"}

    return app


async def _echo_app(scope: dict, receive: Callable, send: Callable) -> None:
    """Простейшее ASGI-приложение: всегда 200 с телом `ok`."""
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _call_middleware(
    middleware: Callable,
    body: bytes = b"",
    headers: tuple[tuple[str, str], ...] = (),
) -> int:
    """Прогнать один запрос через middleware напрямую и вернуть статус."""
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/chat",
        "raw_path": b"/api/chat",
        "query_string": b"",
        "headers": [(key.lower().encode(), value.encode()) for key, value in headers],
        "client": None,
        "server": ("testserver", 80),
        "scheme": "http",
    }
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    await middleware(scope, receive, send)
    return int(sent[0]["status"])


def _chat(client: TestClient, session_id: str | None = None):
    """POST /api/chat; `session_id` в теле включает ключевание по сессии."""
    body = {"message": "привет"}
    if session_id is not None:
        body["session_id"] = session_id
    return client.post("/api/chat", json=body)


def test_chat_per_session_limit_and_retry_after() -> None:
    """11-й запрос одной сессии за минуту — 429 с Retry-After."""
    client = TestClient(make_app())
    for _ in range(10):
        assert _chat(client, "s-1").status_code == 200
    blocked = _chat(client, "s-1")
    assert blocked.status_code == 429
    assert blocked.json() == {"detail": "Too many requests"}
    assert int(blocked.headers["Retry-After"]) >= 1


def test_chat_sessions_are_independent_behind_one_ip() -> None:
    """Другая сессия с того же IP — отдельный бакет (защита от NAT)."""
    client = TestClient(make_app())
    for _ in range(10):
        assert _chat(client, "s-1").status_code == 200
    assert _chat(client, "s-1").status_code == 429
    # Тот же IP, другая сессия: лимит сессии не исчерпан, IP-кап (60) далёк.
    assert _chat(client, "s-2").status_code == 200


def test_chat_without_session_falls_back_to_ip() -> None:
    """Без `session_id` чат ограничен страховочным лимитом на IP."""
    limits = {
        "chat": Rule(
            group="chat",
            prefixes=("/api/chat",),
            per_ip=Limit(limit=2, window_seconds=60.0),
            session_scoped=True,
            per_session=Limit(limit=10, window_seconds=60.0),
        )
    }
    client = TestClient(make_app(limits=limits))
    for _ in range(2):
        assert client.post("/api/chat").status_code == 200
    assert client.post("/api/chat").status_code == 429


def test_chat_body_reaches_handler_after_replay() -> None:
    """Буферизация тела не съедает его: обработчик-Pydantic видит `session_id`."""
    client = TestClient(make_app())
    response = client.post("/api/chat/echo", json={"session_id": "s-echo", "message": "привет"})
    assert response.status_code == 200
    assert response.json() == {"session_id": "s-echo", "message": "привет"}


def test_ip_rejection_does_not_create_session_keys() -> None:
    """Флуд уникальными `session_id` сверх IP-лимита не растит ключи сессий."""
    limits = {
        "chat": Rule(
            group="chat",
            prefixes=("/api/chat",),
            per_ip=Limit(limit=2, window_seconds=60.0),
            session_scoped=True,
            per_session=Limit(limit=10, window_seconds=60.0),
        )
    }
    middleware = RateLimitMiddleware(_echo_app, limits=limits, trust_proxy=False, clock=lambda: 0.0)

    async def scenario() -> list[int]:
        statuses = []
        for index in range(3):
            body = json.dumps({"session_id": f"s-{index}"}).encode()
            statuses.append(await _call_middleware(middleware, body=body))
        return statuses

    assert asyncio.run(scenario()) == [200, 200, 429]
    # Третий запрос отклонён по IP до записи события сессии.
    assert len(middleware._session["chat"]._events) == 2  # noqa: SLF001
    assert set(middleware._per_ip["chat"]._events) == {"ip:unknown"}  # noqa: SLF001


def test_long_session_id_falls_back_to_ip() -> None:
    """`session_id` длиннее 128 символов не ключуется отдельно — только IP."""
    limits = {
        "chat": Rule(
            group="chat",
            prefixes=("/api/chat",),
            per_ip=Limit(limit=5, window_seconds=60.0),
            session_scoped=True,
            per_session=Limit(limit=10, window_seconds=60.0),
        )
    }
    middleware = RateLimitMiddleware(_echo_app, limits=limits, trust_proxy=False, clock=lambda: 0.0)
    body = json.dumps({"session_id": "x" * 129}).encode()

    assert asyncio.run(_call_middleware(middleware, body=body)) == 200
    assert middleware._session["chat"]._events == {}  # noqa: SLF001
    assert set(middleware._per_ip["chat"]._events) == {"ip:unknown"}  # noqa: SLF001


def test_payment_limit_five_per_minute() -> None:
    """Платёжные мутации — 5/мин на IP, 6-й — 429."""
    client = TestClient(make_app())
    for _ in range(5):
        assert client.post("/api/orders/o-1").status_code == 200
    blocked = client.post("/api/orders/o-1")
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers


def test_payment_read_is_not_mutation_limited() -> None:
    """Опрос `/api/sessions/<id>/state` (виджет раз в 5 с) не упирается в лимит правок."""
    client = TestClient(make_app())
    for _ in range(20):
        assert client.get("/api/sessions/s-1/state").status_code == 200
    # Локальные правки корзины ограничены отдельно и щедро: 30/мин.
    for _ in range(30):
        assert client.post("/api/sessions/s-1/cart").status_code == 200
    assert client.post("/api/sessions/s-1/cart").status_code == 429


def test_operator_limit_sixty_per_minute() -> None:
    """Операторские роуты — 60/мин на IP (несколько дашбордов за NAT)."""
    client = TestClient(make_app())
    for _ in range(60):
        assert client.get("/api/rop/dashboard").status_code == 200
    assert client.get("/api/rop/dashboard").status_code == 429


def test_exempt_paths_are_not_limited() -> None:
    """`/health`, статика и корень не считаются."""
    client = TestClient(make_app())
    for _ in range(50):
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 200


def test_global_hourly_cap() -> None:
    """Глобальный кап чата 3/ч считается по всем IP вместе."""
    limits = {
        "chat": Rule(
            group="chat",
            prefixes=("/api/chat",),
            per_ip=Limit(limit=1000, window_seconds=60.0),
            global_=Limit(limit=3, window_seconds=3600.0),
        )
    }
    client = TestClient(make_app(limits=limits, trust_proxy=True))
    for ip in ("1.1.1.1", "2.2.2.2", "3.3.3.3"):
        assert client.post("/api/chat", headers={"X-Forwarded-For": ip}).status_code == 200
    blocked = client.post("/api/chat", headers={"X-Forwarded-For": "4.4.4.4"})
    assert blocked.status_code == 429


def test_window_resets_after_clock_advance() -> None:
    """После истечения окна та же сессия снова допускается (инъецированные часы)."""
    now = [0.0]

    def clock() -> float:
        return now[0]

    client = TestClient(make_app(clock=clock))
    for _ in range(10):
        assert _chat(client, "s-1").status_code == 200
    assert _chat(client, "s-1").status_code == 429
    now[0] += 61.0
    assert _chat(client, "s-1").status_code == 200


def test_ip_change_resets_bucket() -> None:
    """Смена IP (XFF) даёт отдельное окно."""
    limits = {
        "chat": Rule(
            group="chat",
            prefixes=("/api/chat",),
            per_ip=Limit(limit=10, window_seconds=60.0),
        )
    }
    client = TestClient(make_app(limits=limits, trust_proxy=True))
    for _ in range(10):
        assert client.post("/api/chat", headers={"X-Forwarded-For": "1.1.1.1"}).status_code == 200
    assert client.post("/api/chat", headers={"X-Forwarded-For": "1.1.1.1"}).status_code == 429
    assert client.post("/api/chat", headers={"X-Forwarded-For": "2.2.2.2"}).status_code == 200


def test_trust_proxy_respects_xff() -> None:
    """`trust_proxy=True` считает по первому адресу X-Forwarded-For."""
    limits = {
        "chat": Rule(
            group="chat", prefixes=("/api/chat",), per_ip=Limit(limit=2, window_seconds=60.0)
        )
    }
    client = TestClient(make_app(limits=limits, trust_proxy=True))
    multi = {"X-Forwarded-For": "9.9.9.9, 10.0.0.1"}
    same = {"X-Forwarded-For": "9.9.9.9"}
    assert client.post("/api/chat", headers=multi).status_code == 200
    assert client.post("/api/chat", headers=same).status_code == 200
    assert client.post("/api/chat", headers=same).status_code == 429
    # Другой первый адрес — отдельное окно.
    assert client.post("/api/chat", headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 200


def test_trust_proxy_false_ignores_xff() -> None:
    """`trust_proxy=False` игнорирует XFF: все запросы идут в один бакет хоста."""
    limits = {
        "chat": Rule(
            group="chat", prefixes=("/api/chat",), per_ip=Limit(limit=2, window_seconds=60.0)
        )
    }
    client = TestClient(make_app(limits=limits, trust_proxy=False))
    assert client.post("/api/chat", headers={"X-Forwarded-For": "1.1.1.1"}).status_code == 200
    assert client.post("/api/chat", headers={"X-Forwarded-For": "2.2.2.2"}).status_code == 200
    # Смена XFF не помогает: ключ — хост клиента, окно общее.
    assert client.post("/api/chat", headers={"X-Forwarded-For": "3.3.3.3"}).status_code == 429


def test_missing_client_host_maps_to_unknown() -> None:
    """Без `client.host` ключ клиента — `unknown`."""
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/chat",
        "headers": [],
        "client": None,
    }
    request = Request(scope)
    assert resolve_client_key(request, trust_proxy=False) == "unknown"
    assert resolve_client_key(request, trust_proxy=True) == "unknown"


def test_missing_client_host_shares_one_bucket() -> None:
    """Запросы без `client.host` делят один бакет `unknown` (лимит общий)."""

    async def echo(scope: dict, receive: Callable, send: Callable) -> None:
        """Простейшее ASGI-приложение: всегда 200 с телом `ok`."""
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    limits = {
        "chat": Rule(
            group="chat",
            prefixes=("/api/chat",),
            per_ip=Limit(limit=2, window_seconds=60.0),
        )
    }
    middleware = RateLimitMiddleware(echo, limits=limits, trust_proxy=False, clock=lambda: 0.0)

    async def call(headers: list[tuple[str, str]]) -> int:
        """Прогнать один запрос со scope без `client` и вернуть статус."""
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/chat",
            "raw_path": b"/api/chat",
            "query_string": b"",
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers],
            "client": None,
            "server": ("testserver", 80),
            "scheme": "http",
        }
        sent: list[dict] = []

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict) -> None:
            sent.append(message)

        await middleware(scope, receive, send)
        return int(sent[0]["status"])

    async def scenario() -> list[int]:
        # Разные XFF не помогают: trust_proxy выключен, ключ у всех `unknown`.
        first = await call([("x-forwarded-for", "1.1.1.1")])
        second = await call([("x-forwarded-for", "2.2.2.2")])
        third = await call([("x-forwarded-for", "3.3.3.3")])
        return [first, second, third]

    assert asyncio.run(scenario()) == [200, 200, 429]


def test_sliding_window_retry_after_within_window() -> None:
    """`SlidingWindow.hit` возвращает секунды до выхода старого события из окна."""
    now = [100.0]

    def clock() -> float:
        return now[0]

    window = SlidingWindow(limit=2, window_seconds=60.0, clock=clock)
    assert window.hit("k") == (True, 0.0)
    now[0] = 110.0
    assert window.hit("k") == (True, 0.0)
    now[0] = 120.0
    allowed, retry_after = window.hit("k")
    assert allowed is False
    # Первое событие было в t=100, окно 60 → освободится в t=160, сейчас 120.
    assert retry_after == 40.0
    now[0] = 160.0
    assert window.hit("k")[0] is True


def test_sliding_window_periodic_cleanup_removes_stale_keys() -> None:
    """Периодическая полная чистка убирает ключи, к которым больше не ходят."""
    now = [0.0]

    def clock() -> float:
        return now[0]

    window = SlidingWindow(limit=10_000, window_seconds=60.0, clock=clock)
    assert window.hit("stale")[0] is True
    now[0] = 61.0
    # Счётчик попаданий доходит до порога и запускает полный проход по словарю.
    for _ in range(1024):
        window.hit("fresh")
    assert "stale" not in window._events  # noqa: SLF001
    assert set(window._events) == {"fresh"}  # noqa: SLF001


def test_sliding_window_removes_expired_keys() -> None:
    """N5: после истечения окна пустые записи удаляются — словарь не растёт."""
    now = [0.0]

    def clock() -> float:
        return now[0]

    window = SlidingWindow(limit=2, window_seconds=60.0, clock=clock)
    assert window.hit("a")[0] is True
    assert window.hit("b")[0] is True
    assert set(window._events) == {"a", "b"}

    now[0] = 61.0
    # Прямая проверка: просроченная запись удаляется при чистке.
    window._prune("a", now[0])
    assert "a" not in window._events
    # Прогон того же ключа чистит его пустую запись и создаёт заново.
    assert window.hit("a")[0] is True
    assert set(window._events) == {"a", "b"}
    # Новая серия циклов не накапливает ключи.
    for cycle in range(10):
        now[0] = 61.0 * (cycle + 2)
        window.hit("a")
        window.hit("b")
    assert len(window._events) == 2
