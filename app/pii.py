"""Маскирование персональных данных (ПД) перед отправкой во внешнюю LLM.

152-ФЗ: персональные данные клиентов не уходят за пределы РФ. RU-allowlist
фиксирует провайдера, но payload всё равно содержит текст клиента. Поэтому
перед HTTP-вызовом из строк вырезаются телефоны, email, ИНН и паспортные
данные; внутренняя история/БД не меняется.

Критический инвариант: НЕ трогать SKU (`DECK-45-140`), размеры (`45x140`,
`4×3`), длины (`3000`), суммы (`12144.00`, `12 144,00`), hex order_id и
количества. Голое число без телефонного префикса (`+7`/`8`) и без контекста
(`ИНН`, `паспорт`, `серия`) остаётся как есть.
"""

from __future__ import annotations

import re
from typing import Any

PHONE_TOKEN = "[PHONE_REDACTED]"
EMAIL_TOKEN = "[EMAIL_REDACTED]"
INN_TOKEN = "[INN_REDACTED]"
PASSPORT_TOKEN = "[PASSPORT_REDACTED]"

# Части имён ключей, в значениях которых телефон ожидается по смыслу: только
# под ними включается голый 11-значный паттерн. Для прочих ключей он выключен,
# иначе совпадал бы с hex-id/order_id (0.44% uuid4().hex содержат 11 цифр
# подряд с префиксом 7/8).
PII_KEY_PARTS = ("phone", "contact", "customer", "email")


def is_pii_key(key: str) -> bool:
    """Имя ключа указывает на контакт клиента (регистр не важен)."""
    lowered = key.lower()
    return any(part in lowered for part in PII_KEY_PARTS)

# Телефон РФ: обязателен префикс +7 или 8, дальше 10 цифр с типовыми
# разделителями (пробел/дефис/скобки). Границы — не-алфанумерика, а не только
# цифры: иначе 11-значный цифровой отрезок внутри hex-id/uuid (например,
# `d2a86740231248...`) совпал бы с телефоном. Голые суммы и SKU не
# совпадают: нужен 11-значный телефонный рисунок с префиксом.
_PHONE_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:\+7|8)[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}(?![0-9A-Za-z])"
)

# Голый телефон без разделителей: 11 цифр с префиксом 7 или 8
# (`79001234567`, `89001234567`). Появляется в логах внешних вызовов, где
# номер уходит в JSON-поле без форматирования. Границы цифр не дают зацепить
# 12-значный ИНН или длинную сумму.
_BARE_PHONE_RE = re.compile(r"(?<!\d)[78]\d{10}(?!\d)")

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# ИНН маскируется только при контекстном слове: голые 10/12 цифр не трогаем.
_INN_RE = re.compile(r"(?i)ИНН\s*[:№]?\s*(?:\d{10}|\d{12})(?!\d)")

# Паспорт: контекст «паспорт…»/«серия», затем 4 цифры и 6 цифр.
_PASSPORT_RE = re.compile(
    r"(?i)(?:паспорт[а-яё]*|серия)[^\n]{0,30}?\b\d{4}\b[^\n]{0,15}?\b\d{6}\b"
)


def _count_sub(
    pattern: re.Pattern[str],
    text: str,
    token: str,
    category: str,
    counts: dict[str, int],
) -> str:
    """Заменить все совпадения на токен, увеличивая счётчик категории."""

    def _replace(_match: re.Match[str]) -> str:
        counts[category] = counts.get(category, 0) + 1
        return token

    return pattern.sub(_replace, text)


def mask_pii(text: str, *, include_bare: bool = False) -> tuple[str, dict[str, int]]:
    """Замаскировать ПД в строке.

    Возвращает замаскированный текст и счётчики замен по категориям
    (`phone`, `email`, `inn`, `passport`); отсутствующая категория в словарь
    не попадает. ПД-рисунки проверяются от более специфичных (паспорт, ИНН)
    к общим (email, телефон).

    `include_bare=True` дополнительно маскирует голый 11-значный телефон
    без разделителей (`79001234567`). По умолчанию он выключен: в свободном
    тексте такой рисунок совпадает с числовыми id/UUID и портил бы бизнес-
    данные. Для полей, где телефон ожидается по смыслу (ключи phone/contact/
    customer/email в логах), маскер зовут с `include_bare=True`.
    """
    counts: dict[str, int] = {}
    if not text:
        return text, counts
    text = _count_sub(_PASSPORT_RE, text, PASSPORT_TOKEN, "passport", counts)
    text = _count_sub(_INN_RE, text, INN_TOKEN, "inn", counts)
    text = _count_sub(_EMAIL_RE, text, EMAIL_TOKEN, "email", counts)
    text = _count_sub(_PHONE_RE, text, PHONE_TOKEN, "phone", counts)
    if include_bare:
        text = _count_sub(_BARE_PHONE_RE, text, PHONE_TOKEN, "phone", counts)
    return text, counts


def mask_obj_strings(
    obj: Any, *, include_bare: bool = False
) -> tuple[Any, dict[str, int]]:
    """Рекурсивно замаскировать строковые значения в dict/list.

    Структура сохраняется (ключи и не-строки не меняются). Форматированные
    телефоны/email маскируются везде. `include_bare=True` включает голый
    11-значный телефон, но ТОЛЬКО под PII-подобными ключами (`phone`,
    `contact`, `customer`, `email`): иначе голый рисунок испортил бы hex-id,
    order_id и uuid4().hex. Флаг наследуется по вложенности PII-ключа.
    Возвращает (замаскированный объект, счётчики).
    """
    counts: dict[str, int] = {}

    def _walk(value: Any, bare_active: bool) -> Any:
        if isinstance(value, str):
            masked, found = mask_pii(value, include_bare=bare_active)
            for category, amount in found.items():
                counts[category] = counts.get(category, 0) + amount
            return masked
        if isinstance(value, list):
            return [_walk(item, bare_active) for item in value]
        if isinstance(value, dict):
            return {
                key: _walk(
                    item,
                    bare_active or (include_bare and is_pii_key(str(key))),
                )
                for key, item in value.items()
            }
        return value

    return _walk(obj, False), counts
