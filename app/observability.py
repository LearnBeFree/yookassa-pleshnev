"""Наблюдаемость внешних вызовов: маскирование секретов и ПД, журнал вызовов.

Каждый вызов внешнего сервиса (LLM, MCP, REST API ЮKassa) пишется
в external_call_logs с параметрами, из которых вырезаны токены, ключи,
Bearer- и Basic-заголовки, а также ПД в строковых значениях (телефоны в
любых форматах, email) — тем же маскером `app.pii`, что и для LLM-payload.
История БД и ответы внешних сервисов не меняются: маскируется только лог.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any

from app.pii import is_pii_key, mask_pii


def utc_now_iso() -> str:
    """Текущее время в UTC в ISO-8601 (смещение +00:00)."""
    return datetime.now(UTC).isoformat()

MASK = "***"

_SECRET_KEY_PARTS = (
    "token",
    "api_key",
    "apikey",
    "secret",
    "authorization",
    "password",
)

_BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9._\-]+")
_BASIC_RE = re.compile(r"Basic\s+[A-Za-z0-9+/=_\-\.]{8,}")

# Ключи, в значениях которых телефон ожидается по смыслу: для них маскер
# дополнительно режет голый 11-значный телефон (без разделителей). Для
# прочих строк голый паттерн выключен — он совпадал бы с id/UUID.
# Предикат живёт в `app.pii.is_pii_key`, здесь только импорт: единый источник
# для логов и payload LLM.

# Счётчики токенов LLM — не секреты, хотя содержат подстроку «token».
_NON_SECRET_KEYS = frozenset(
    {
        "max_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "reasoning_tokens",
    }
)


def _is_secret_key(key: str) -> bool:
    """Имя ключа похоже на секрет (регистр не важен)."""
    lowered = key.lower()
    if lowered in _NON_SECRET_KEYS:
        return False
    return any(part in lowered for part in _SECRET_KEY_PARTS)


def _is_pii_key(key: str) -> bool:
    """Имя ключа указывает на контакт клиента (регистр не важен)."""
    return is_pii_key(key)


def _redact_value(value: Any, *, include_bare: bool = False) -> Any:
    """Рекурсивно замаскировать секреты и ПД в значении.

    `include_bare` включает маскирование голого 11-значного телефона —
    только для значений под PII-ключами (phone/contact/customer/email).
    """
    if isinstance(value, dict):
        return redact_params(value)
    if isinstance(value, list):
        return [_redact_value(item, include_bare=include_bare) for item in value]
    if isinstance(value, str):
        scrubbed = _BASIC_RE.sub("Basic ***", _BEARER_RE.sub("Bearer ***", value))
        # ПД в параметрах внешних вызовов (телефон/email) не должны оседать
        # в журнале открытым текстом: используем тот же маскер, что и для LLM.
        masked, _ = mask_pii(scrubbed, include_bare=include_bare)
        return masked
    return value


def redact_params(params: dict[str, Any]) -> dict[str, Any]:
    """Вернуть копию параметров с замаскированными секретами и ПД.

    Значение маскируется целиком, если имя ключа содержит token/api_key/
    apikey/secret/authorization/password; строки дополнительно очищаются
    от Bearer-/Basic-токенов и ПД (телефон, email). Вложенные dict/list
    обрабатываются рекурсивно.
    """
    redacted: dict[str, Any] = {}
    for key, value in params.items():
        if _is_secret_key(key):
            redacted[key] = MASK
        else:
            redacted[key] = _redact_value(value, include_bare=_is_pii_key(key))
    return redacted


def log_call(
    conn: sqlite3.Connection,
    *,
    service: str,
    tool_name: str,
    params: dict[str, Any],
    latency_ms: int,
    status: str,
    fallback_used: bool = False,
    error_text: str | None = None,
) -> None:
    """Записать вызов внешнего сервиса с замаскированными параметрами."""
    params_json = json.dumps(redact_params(params), ensure_ascii=False)
    conn.execute(
        "INSERT INTO external_call_logs (ts, service, tool_name, params_json, "
        "latency_ms, status, fallback_used, error_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            utc_now_iso(),
            service,
            tool_name,
            params_json,
            latency_ms,
            status,
            1 if fallback_used else 0,
            error_text,
        ),
    )
    conn.commit()


def recent_calls(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    """Последние вызовы (новые первыми) с распарсенными параметрами."""
    rows = conn.execute(
        "SELECT id, ts, service, tool_name, params_json, latency_ms, status, "
        "fallback_used, error_text FROM external_call_logs "
        "ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    calls: list[dict[str, Any]] = []
    for row in rows:
        calls.append(
            {
                "id": row["id"],
                "ts": row["ts"],
                "service": row["service"],
                "tool_name": row["tool_name"],
                "params": json.loads(row["params_json"]),
                "latency_ms": row["latency_ms"],
                "status": row["status"],
                "fallback_used": bool(row["fallback_used"]),
                "error_text": row["error_text"],
            }
        )
    return calls