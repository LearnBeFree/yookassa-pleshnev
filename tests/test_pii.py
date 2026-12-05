"""Тесты маскирования ПД перед отправкой во внешнюю LLM.

Проверяют маскирование телефонов/email/ИНН/паспорта, сохранность SKU,
размеров, длин, сумм, order_id и голых чисел, а также счётчики и
рекурсивный обход структуры.
"""

from __future__ import annotations

import json

import pytest

from app.llm_client import _mask_messages
from app.observability import redact_params
from app.pii import mask_obj_strings, mask_pii


@pytest.mark.parametrize(
    "raw",
    [
        "+79991234567",
        "89991234567",
        "+7 (999) 123-45-67",
        "8-999-123-45-67",
        "8 999 123 45 67",
        "8 (800) 555-35-35",
    ],
)
def test_phone_formats_masked(raw: str) -> None:
    masked, counts = mask_pii(f"Телефон клиента: {raw}. Конец.")
    assert "[PHONE_REDACTED]" in masked
    assert raw not in masked
    assert counts == {"phone": 1}


def test_email_masked() -> None:
    masked, counts = mask_pii("Почта buyer@example.com для чека")
    assert masked == "Почта [EMAIL_REDACTED] для чека"
    assert counts == {"email": 1}


def test_inn_with_context_masked() -> None:
    masked, counts = mask_pii("ИНН 7707083893 покупателя")
    assert "[INN_REDACTED]" in masked
    assert "7707083893" not in masked
    assert counts == {"inn": 1}


def test_inn_12_digits_with_context_masked() -> None:
    masked, counts = mask_pii("ИНН: 770708389312")
    assert "[INN_REDACTED]" in masked
    assert counts == {"inn": 1}


def test_bare_inn_like_number_preserved() -> None:
    masked, counts = mask_pii("Номер заказа 7707083893")
    assert "7707083893" in masked
    assert counts == {}


def test_passport_with_context_masked() -> None:
    masked, counts = mask_pii("Паспорт серия 4510 номер 123456 выдан")
    assert "[PASSPORT_REDACTED]" in masked
    assert "4510" not in masked
    assert "123456" not in masked
    assert counts == {"passport": 1}


def test_business_data_preserved() -> None:
    text = (
        "SKU DECK-45-140, размер 45x140 и 4×3, длины 3000/4000/6000, "
        "сумма 12144.00 и 12 144,00, order 8f3a1c2b4d5e, количество 25 штук"
    )
    masked, counts = mask_pii(text)
    assert masked == text
    assert counts == {}


def test_multiple_categories_counted() -> None:
    masked, counts = mask_pii("+79991234567, 89997654321, a@b.ru")
    assert counts == {"phone": 2, "email": 1}
    assert "+79991234567" not in masked
    assert "a@b.ru" not in masked


def test_mask_obj_strings_nested_structure() -> None:
    obj = {
        "note": "звони +79991234567",
        "items": ["mail a@b.ru", {"inn": "ИНН 7707083893"}],
        "count": 5,
        "flag": True,
    }
    masked, counts = mask_obj_strings(obj)

    assert masked["note"] == "звони [PHONE_REDACTED]"
    assert masked["items"][0] == "mail [EMAIL_REDACTED]"
    assert masked["items"][1]["inn"] == "[INN_REDACTED]"
    assert masked["count"] == 5
    assert masked["flag"] is True
    assert counts == {"phone": 1, "email": 1, "inn": 1}


def test_empty_text() -> None:
    masked, counts = mask_pii("")
    assert masked == ""
    assert counts == {}


def test_bare_e164_phone_masked() -> None:
    """Голый 11-значный телефон маскируется при явном include_bare=True."""
    masked, counts = mask_pii(
        "contact 79001234567 и 89007654321", include_bare=True
    )
    assert "79001234567" not in masked
    assert "89007654321" not in masked
    assert counts == {"phone": 2}


def test_bare_phone_not_masked_by_default() -> None:
    """По умолчанию голый 11-значный рисунок не трогаем (риск задеть id/UUID)."""
    masked, counts = mask_pii("логин 79001234567")
    assert masked == "логин 79001234567"
    assert counts == {}


def test_bare_phone_does_not_touch_sums_and_inn() -> None:
    """12-значный ИНН и длинные суммы голым телефоном не считаются."""
    text = "номер 770708389312, сумма 1214400000 копеек"
    masked, counts = mask_pii(text)
    assert masked == text
    assert counts == {}


def test_observability_params_mask_phone_and_email() -> None:
    """params_json внешних вызовов: телефон и email не пишутся открыто."""
    params = {
        "description": "звони +7 (900) 123-45-67",
        "receipt": {"customer": {"phone": "79001234567"}, "email": "a@b.ru"},
        "amount": {"value": "12144.00", "currency": "RUB"},
        "api_key": "secret-value",
    }
    redacted = redact_params(params)
    flat = json.dumps(redacted, ensure_ascii=False)
    assert "123-45-67" not in flat
    assert "79001234567" not in flat
    assert "a@b.ru" not in flat
    assert redacted["api_key"] == "***"
    # Деньги и структура не искажаются.
    assert redacted["amount"] == {"value": "12144.00", "currency": "RUB"}

def test_redact_params_bare_phone_only_under_pii_key() -> None:
    """C-2: голый телефон маскируется под ключом phone, id/UUID — нет."""
    params = {
        "order_id": "8f3a1c2b-4d5e-6f70-8192-a3b4c5d6e7f8",
        "hex_id": "7d4e5f6a8b9c",
        "hex_blob": "c3f19b7e79001234567ab4de",
        "phone": "79001234567",
        "amount": {"value": "12144.00", "currency": "RUB"},
    }
    redacted = redact_params(params)
    assert redacted["order_id"] == "8f3a1c2b-4d5e-6f70-8192-a3b4c5d6e7f8"
    assert redacted["hex_id"] == "7d4e5f6a8b9c"
    assert redacted["hex_blob"] == "c3f19b7e79001234567ab4de"
    assert "[PHONE_REDACTED]" not in redacted["order_id"]
    assert "[PHONE_REDACTED]" not in redacted["hex_id"]
    assert "[PHONE_REDACTED]" not in redacted["hex_blob"]
    assert "79001234567" not in redacted["phone"]
    assert redacted["amount"] == {"value": "12144.00", "currency": "RUB"}


def test_redact_params_formatted_phone_masked_under_any_key() -> None:
    """C-2: форматированный телефон/email маскируются всегда, любой ключ."""
    params = {
        "description": "звони +7 (900) 123-45-67",
        "note": "почта a@b.ru",
        "phone": "89007654321",
    }
    redacted = redact_params(params)
    assert "123-45-67" not in redacted["description"]
    assert "[PHONE_REDACTED]" in redacted["description"]
    assert "a@b.ru" not in redacted["note"]
    assert "89007654321" not in redacted["phone"]


def test_tool_args_bare_phone_only_under_pii_key() -> None:
    """R5: голый телефон маскируется только под PII-ключом, hex order_id цел."""
    obj = {"order_id": "c3f19b7e79001234567ab4de", "contact": "79001234567"}
    masked, counts = mask_obj_strings(obj, include_bare=True)

    assert masked["order_id"] == "c3f19b7e79001234567ab4de"
    assert masked["contact"] == "[PHONE_REDACTED]"
    assert counts == {"phone": 1}


def test_uuid_hex_under_order_id_not_masked() -> None:
    """R5: uuid4().hex под order_id не портится голым телефонным паттерном."""
    import uuid

    for _ in range(2000):
        hex_id = uuid.uuid4().hex
        masked, counts = mask_obj_strings({"order_id": hex_id}, include_bare=True)
        assert masked["order_id"] == hex_id
        assert counts == {}


def test_llm_tool_call_args_mask_bare_phone_but_free_text_not() -> None:
    """N4: аргументы tool_calls маскируют голый телефон, свободный текст — нет.

    Структурированные поля инструмента (`set_contact` → `contact`) ожидают
    телефон по смыслу, поэтому там `include_bare=True`. В свободном тексте
    сообщения голый 11-значный рисунок остаётся (риск задеть id/UUID) —
    это закодированное решение. Форматированный телефон маскируется везде.
    """
    messages = [
        {
            "role": "assistant",
            "content": "логин 79001234567, звони +7 (900) 123-45-67",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "set_contact",
                        "arguments": json.dumps({"contact": "79001234567"}),
                    },
                }
            ],
        }
    ]
    masked, counts = _mask_messages(messages)

    content = masked[0]["content"]
    assert "79001234567" in content
    assert "[PHONE_REDACTED]" in content
    arguments = json.loads(masked[0]["tool_calls"][0]["function"]["arguments"])
    assert arguments["contact"] == "[PHONE_REDACTED]"
    assert counts == {"phone": 2}


def test_tool_result_contact_masked_in_payload() -> None:
    """R3: снапшот tool-результата не несёт сырой контакт в payload LLM."""
    result = {
        "client_name": "Иван",
        "client_contact": "79001234567",
        "message": "Контакт сохранён — теперь можно переходить к оплате.",
    }
    messages = [{"role": "tool", "content": json.dumps(result, ensure_ascii=False)}]

    masked, _ = _mask_messages(messages)
    payload = json.dumps(masked, ensure_ascii=False)

    assert "79001234567" not in payload
    assert "[PHONE_REDACTED]" in payload


def test_tool_order_id_survives_bare_phone_masking() -> None:
    """N-a: hex order_id цел в аргументах tool_calls И в JSON tool-сообщения.

    Реальный путь `_mask_messages`: голый 11-значный телефон маскируется
    только под PII-ключами (`contact`/`client_contact`), поэтому order_id
    `7e213040...` (внутри бег `88267949508`) не портится ни в аргументах
    инструмента, ни в снапшоте результата роли `tool`. Тест ловит регрессию
    к per-string `mask_pii(include_bare=True)` без учёта ключей: тогда бег
    внутри hex-id был бы замаскирован в обоих местах.
    """
    order_id = "7e213040c79d40f48543d88267949508"
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "create_payment",
                        "arguments": json.dumps(
                            {"order_id": order_id, "contact": "79001234567"}
                        ),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "content": json.dumps(
                {"order_id": order_id, "client_contact": "79001234567"}
            ),
        },
    ]

    masked, _ = _mask_messages(messages)

    arguments = json.loads(masked[0]["tool_calls"][0]["function"]["arguments"])
    assert arguments["order_id"] == order_id
    assert arguments["contact"] == "[PHONE_REDACTED]"
    tool_content = json.loads(masked[1]["content"])
    assert tool_content["order_id"] == order_id
    assert tool_content["client_contact"] == "[PHONE_REDACTED]"
    assert "79001234567" not in json.dumps(masked, ensure_ascii=False)


