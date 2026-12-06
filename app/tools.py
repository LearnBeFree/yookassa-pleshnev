"""Инструменты (tools) роли Клиент для LLM и их маршрутизатор.

Шестнадцать OpenAI-function тулов: каталог, остатки, база знаний, три
расчёта, единственная точка изменения корзины, снапшот корзины, создание
ссылки на оплату, режим оплаты/доставка, сохранение контакта клиента,
проверка статуса платежа, список своих заказов, две заявки на изменение
оплаченного заказа (правка и отмена) с апрувом менеджера и эскалация на
человека (`escalate_to_manager`). `dispatch` никогда не бросает исключение
валидации наружу: ошибка возвращается модели как tool-result, чтобы она
могла исправить аргументы или честно объяснить клиенту.
"""

from __future__ import annotations

import re
from dataclasses import asdict
from typing import Any

from app.cart_service import CartService, CartValidationError
from app.catalog import Catalog
from app.hitl_service import HitlError, HitlService
from app.mcp_client import McpError
from app.pii import mask_pii
from app.ports import (
    CartState,
    InventoryPort,
    KnowledgePort,
    SqliteDialogStore,
    SqliteEscalationAdapter,
    SqliteOrderAdapter,
)
from app.tenants import TenantProfile

_ORIENTATION_ENUM = ["auto", "along_length", "along_width"]
_UNIT_ENUM = ["pi", "sq", "cu"]
_PAYMENT_MODE_ENUM = ["full", "deposit"]
_DELIVERY_MODE_ENUM = ["pickup", "delivery"]

# Человекочитаемые подписи шага для SSE-индикатора в виджете: клиент видит,
# что именно делает агент, а не «печатает…».
TOOL_PROGRESS_LABELS = {
    "list_catalog": "Смотрю каталог…",
    "check_stock": "Проверяю наличие на складе…",
    "search_knowledge_base": "Ищу в базе знаний…",
    "calculate_coverage": "Считаю в калькуляторе…",
    "calculate_by_quantity": "Считаю в калькуляторе…",
    "calculate_by_units": "Считаю в калькуляторе…",
    "update_cart": "Обновляю корзину…",
    "get_cart": "Проверяю корзину…",
    "create_payment_link": "Оформляю платёж в ЮKassa…",
    "set_delivery_and_payment_mode": "Уточняю доставку и оплату…",
    "save_client_contact": "Сохраняю контакт…",
    "check_payment_status": "Проверяю статус оплаты…",
    "list_my_orders": "Смотрю ваши заказы…",
    "request_order_change": "Оформляю заявку на изменение…",
    "request_order_cancel": "Оформляю заявку на отмену…",
    "escalate_to_manager": "Передаю заявку менеджеру…",
    "get_yookassa_payments": "Смотрю платежи в ЮKassa…",
    "get_funnel_metrics": "Считаю воронку…",
    "get_unpaid_orders": "Ищу неоплаченные заказы…",
    "get_pending_hitl_requests": "Проверяю заявки на решение…",
    "get_refund_history": "Смотрю историю возвратов…",
    "get_morning_summary": "Собираю утреннюю сводку…",
    "reconcile_night_finance": "Сверяю оплаты с ЮKassa…",
    "get_moysklad_status": "Проверяю статус МойСклад…",
    "get_order_receipts": "Запрашиваю чеки…",
}


def progress_label(tool_name: str) -> str:
    """Подпись шага для индикатора; неизвестный тул — нейтральный текст."""
    return TOOL_PROGRESS_LABELS.get(tool_name, "Выполняю действие…")


_CONTACT_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
# Телефон ищется сразу по рисунку 1-3-3-2-2 (3-3-2-2 без ведущей единицы):
# разделители — пробел, дефис, скобки. Второй цифрой идёт код зоны/оператора
# (3, 4, 8 или 9), поэтому набор чисел «8 123 456 78 90» или «7 6000 150 450»
# контактом не становится. Границы по цифрам не дают выхватить часть
# длинного числа, а поиск по рисунку не глотает пояснение после номера.
_CONTACT_PHONE_RE = re.compile(
    r"(?<!\d)\+?[78][\s\-()]{0,2}[3489]\d{2}[\s\-()]{0,2}\d{3}"
    r"[\s\-()]{0,2}\d{2}[\s\-()]{0,2}\d{2}(?!\d)"
)


def extract_contact(text: str) -> str | None:
    """Достать контакт из аргумента модели: email или российский телефон.

    Модель регулярно передаёт контакт вместе с пояснением («Иван, телефон
    +7 …»), поэтому кандидат ищется внутри строки, а не только как вся
    строка. Телефон принимается, только если его группы цифр образуют
    телефонный рисунок (1-3-3-2-2 или 3-3-2-2) — тот же, что уйдёт в чек:
    произвольные числа из текста контактом не становятся. Возвращается
    нормализованный телефон (`+7…`) или email, иначе `None`.
    """
    text = text.strip()
    email = _CONTACT_EMAIL_RE.search(text)
    if email:
        return email.group(0).strip(".,;:!?()[]«»\"'")
    for match in _CONTACT_PHONE_RE.finditer(text):
        digits = re.sub(r"\D", "", match.group(0))
        if len(digits) != 11:
            continue
        if digits[0] == "8":
            digits = "7" + digits[1:]
        return f"+{digits}"
    return None


def _contact_is_valid(contact: str) -> bool:
    """Контакт — email (есть '@') или российский телефон в E.164-виде.

    Телефон валиден, если после нормализации (как
    `receipt_mapper.normalize_phone`) — 11 цифр с префиксом 7/8: тот же
    рисунок, что уйдёт в чек ЮKassa. 10-значный «+7…» без ведущей цифры
    отклоняется — чек с ним провайдер не примет.
    """
    text = contact.strip()
    if not text:
        return False
    if "@" in text:
        local, _, domain = text.partition("@")
        return bool(local) and "." in domain and " " not in text
    digits = re.sub(r"\D", "", text)
    if len(digits) != 11 or digits[0] not in ("7", "8"):
        return False
    return len(text) <= 20


def _function(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """Схема одного OpenAI-function тула."""
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }


def _object(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    """JSON Schema объекта с обязательными полями."""
    return {"type": "object", "properties": properties, "required": required}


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


def _optional_lengths(value: Any) -> list[int] | None:
    """Список длин из аргумента; None остаётся None, не-список — ValueError."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"поле lengths_mm должно быть списком длин, получено {value!r}")
    lengths: list[int] = []
    for length in value:
        parsed = _optional_int(length, "lengths_mm")
        if parsed is None:
            raise ValueError("поле lengths_mm не может содержать пустые значения")
        lengths.append(parsed)
    return lengths


class ToolRouter:
    """Маршрутизация вызовов инструментов к сервисам ядра."""

    def __init__(
        self,
        cart_service: CartService,
        knowledge: KnowledgePort,
        inventory: InventoryPort,
        catalog: Catalog,
        hitl: HitlService,
        tenant_profile: TenantProfile | None = None,
        escalations: SqliteEscalationAdapter | None = None,
    ) -> None:
        self._cart = cart_service
        self._knowledge = knowledge
        self._inventory = inventory
        self._catalog = catalog
        self._hitl = hitl
        self._tenant = tenant_profile
        self._orders = SqliteOrderAdapter(cart_service.conn)
        self._dialog = SqliteDialogStore(cart_service.conn)
        self._escalations = escalations or SqliteEscalationAdapter(cart_service.conn)

    # --- схемы ------------------------------------------------------------

    def schemas(self) -> list[dict[str, Any]]:
        """Шестнадцать схем инструментов в формате OpenAI function calling."""
        gap_default = (
            self._tenant.default_gap_mm if self._tenant is not None else 5.0
        )
        waste_default = (
            self._tenant.default_waste if self._tenant is not None else 0.10
        )
        return [
            _function(
                "list_catalog",
                "Показать каталог: пиломатериалы (габариты, длины, цены), услуги и штучные товары.",
                _object({}, []),
            ),
            _function(
                "check_stock",
                "Проверить доступный остаток позиции с учётом активных резервов "
                "(склад минус зарезервировано). Без length_mm — по всем длинам.",
                _object(
                    {
                        "sku": {"type": "string", "description": "SKU позиции каталога"},
                        "length_mm": {"type": "integer", "description": "Длина доски, мм"},
                    },
                    ["sku"],
                ),
            ),
            _function(
                "search_knowledge_base",
                "Поиск по базе знаний: породы, сорта, влажность, зазоры, услуги, доставка.",
                _object(
                    {
                        "query": {"type": "string", "description": "Вопрос клиента"},
                        "limit": {"type": "integer", "description": "Сколько статей вернуть"},
                    },
                    ["query"],
                ),
            ),
            _function(
                "calculate_coverage",
                "Рассчитать покрытие прямоугольника досками (терраса/пол). Корзину НЕ меняет. "
                f"Дефолты зазора {gap_default:g} мм и запаса {waste_default * 100:g}% — "
                "рекомендуемые для домена; при их изменении обязателен client_reason.",
                _object(
                    {
                        "sku": {"type": "string"},
                        "length_m": {"type": "number", "description": "Длина покрытия, м"},
                        "width_m": {"type": "number", "description": "Ширина покрытия, м"},
                        "gap_mm": {"type": "number", "description": "Зазор между досками, мм"},
                        "waste": {"type": "number", "description": "Запас на подрезку, доля 0..1"},
                        "lengths_mm": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "Допустимые длины досок, мм",
                        },
                        "orientation": {"type": "string", "enum": _ORIENTATION_ENUM},
                        "services": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "SKU услуг",
                        },
                        "client_reason": {
                            "type": "string",
                            "description": "Причина клиента при изменении дефолтов",
                        },
                    },
                    ["sku", "length_m", "width_m"],
                ),
            ),
            _function(
                "calculate_by_quantity",
                "Рассчитать стоимость от количества штук. Корзину НЕ меняет; остаток не блокирует.",
                _object(
                    {
                        "sku": {"type": "string"},
                        "pieces": {"type": "integer", "description": "Количество штук"},
                        "length_mm": {"type": "integer", "description": "Длина доски, мм"},
                        "services": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "SKU услуг",
                        },
                        "invoice_unit": {"type": "string", "enum": _UNIT_ENUM},
                    },
                    ["sku", "pieces"],
                ),
            ),
            _function(
                "calculate_by_units",
                "Перевести количество из м²/м³/штук в штуки и рассчитать стоимость. "
                "Используй, когда клиент называет площадь или объём (например "
                '"12 м² доски"), вместо арифметики в уме. Если клиент назвал только '
                "площадь без сторон — считай этим инструментом с unit='sq' и waste=0.1; "
                "длина и ширина нужны только для раскладки.",
                _object(
                    {
                        "sku": {"type": "string"},
                        "value": {
                            "type": "number",
                            "description": "Количество в единице unit (м², м³ или штуки)",
                        },
                        "unit": {
                            "type": "string",
                            "enum": _UNIT_ENUM,
                            "description": "Единица количества: pi — штуки, sq — м², cu — м³",
                        },
                        "length_mm": {"type": "integer", "description": "Длина доски, мм"},
                        "waste": {
                            "type": "number",
                            "description": "Запас на подрезку: 0.1 = 10%",
                        },
                        "services": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "SKU услуг",
                        },
                        "invoice_unit": {"type": "string", "enum": _UNIT_ENUM},
                    },
                    ["sku", "value", "unit"],
                ),
            ),
            _function(
                "update_cart",
                "Единственная точка изменения корзины. Для покрытия передайте length_m и width_m — "
                "число штук посчитает сервер. Для количества — pieces. Для услуги обязательны "
                "parent_sku (SKU доски) и length_mm — услуга считается от габаритов этой доски. "
                "action=remove удаляет позицию. При изменении дефолтов зазора/запаса обязателен "
                "client_reason.",
                _object(
                    {
                        "sku": {"type": "string"},
                        "action": {"type": "string", "enum": ["set", "remove"]},
                        "length_m": {"type": "number"},
                        "width_m": {"type": "number"},
                        "pieces": {"type": "integer"},
                        "length_mm": {"type": "integer"},
                        "parent_sku": {
                            "type": "string",
                            "description": "SKU доски, от которой считается услуга",
                        },
                        "lengths_mm": {"type": "array", "items": {"type": "integer"}},
                        "gap_mm": {"type": "number"},
                        "waste": {"type": "number"},
                        "orientation": {"type": "string", "enum": _ORIENTATION_ENUM},
                        "services": {"type": "array", "items": {"type": "string"}},
                        "client_reason": {"type": "string"},
                        "invoice_unit": {"type": "string", "enum": _UNIT_ENUM},
                    },
                    ["sku"],
                ),
            ),
            _function(
                "get_cart",
                "Показать текущую корзину с итогом и комментарием расчёта.",
                _object({}, []),
            ),
            _function(
                "create_payment_link",
                "Создать ссылку на оплату. Вызывать ТОЛЬКО после того, как клиент увидел итог и "
                "явно подтвердил заказ (client_confirmed=true). Сумма берётся из корзины, не из "
                "аргументов. Оформление резервирует позиции на складе до утра — так и скажи "
                "клиенту. Гарды: непустая корзина, явное подтверждение, подтверждение после "
                "последней правки корзины. payment_mode — режим оплаты: full (всё сразу) или "
                "deposit (депозит по настройке тенанта: процент от итога с "
                "минимумом; остаток утром); без него берётся режим корзины. "
                "В ответе приходят deposit_rub, "
                "payable_rub (к оплате сейчас) и remaining_rub — называй клиенту "
                "именно payable_rub, не считай проценты сам.",
                _object(
                    {
                        "client_confirmed": {
                            "type": "boolean",
                            "description": "true только после явного подтверждения клиента",
                        },
                        "payment_mode": {
                            "type": "string",
                            "enum": _PAYMENT_MODE_ENUM,
                            "description": "Режим оплаты: full или deposit",
                        },
                    },
                    ["client_confirmed"],
                ),
            ),
            _function(
                "set_delivery_and_payment_mode",
                "Задать режим оплаты и способ доставки в корзине. Используй, когда клиент "
                "выбирает оплатить всё сразу или внести депозит, и когда выбирает самовывоз "
                "или доставку. Депозит предлагай для крупного заказа, если клиент не готов "
                "платить всё сразу: вносит 20% (минимум 3000 ₽), остаток — утром при "
                "подтверждении заказа менеджером. Для доставки укажи зону из профиля "
                "(например spb, lenobl-50); для самовывоза зона не нужна.",
                _object(
                    {
                        "payment_mode": {
                            "type": "string",
                            "enum": _PAYMENT_MODE_ENUM,
                            "description": "Режим оплаты: full или deposit",
                        },
                        "delivery_mode": {
                            "type": "string",
                            "enum": _DELIVERY_MODE_ENUM,
                            "description": "pickup — самовывоз, delivery — доставка",
                        },
                        "delivery_zone": {
                            "type": "string",
                            "description": "Идентификатор зоны доставки из профиля мерчанта",
                        },
                    },
                    ["payment_mode", "delivery_mode"],
                ),
            ),
            _function(
                "save_client_contact",
                "Сохранить имя и контакт клиента для заказа и чека. Вызывай, когда клиент "
                "назвал имя и телефон или email. Телефон/email из чата система сохраняет "
                "сама (в модель он приходит маскированным `[PHONE_REDACTED]`) — тогда "
                "передавай только имя. Контакт проверяется: email содержит '@', телефон — "
                "российский (+7/8, 11 цифр). Без корректного контакта заказ с оплатой не "
                "создаётся.",
                _object(
                    {
                        "name": {"type": "string", "description": "Имя клиента"},
                        "contact": {
                            "type": "string",
                            "description": (
                                "Телефон (+7…/8…) или email клиента; не заполняй, если "
                                "клиент уже указал контакт в форме или в чате"
                            ),
                        },
                    },
                    ["name"],
                ),
            ),
            _function(
                "check_payment_status",
                "Проверить статус платежа заказа через ЮKassa.",
                _object({"order_id": {"type": "string"}}, ["order_id"]),
            ),
            _function(
                "list_my_orders",
                "Показать заказы клиента: статус, сумму, позиции и открытую заявку на "
                "изменение, если она есть.",
                _object({}, []),
            ),
            _function(
                "request_order_change",
                "Заявка на изменение ОПЛАЧЕННОГО заказа. Изменение применит менеджер "
                "после подтверждения — не обещай клиенту изменение или возврат сразу. "
                "changes — список правок: {sku, pieces} для количества или "
                "{sku, remove: true} для удаления позиции. reason — причина клиента.",
                _object(
                    {
                        "order_id": {"type": "string"},
                        "changes": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "sku": {"type": "string"},
                                    "pieces": {"type": "integer"},
                                    "remove": {"type": "boolean"},
                                },
                                "required": ["sku"],
                            },
                            "description": "Правки позиций заказа",
                        },
                        "reason": {"type": "string", "description": "Причина клиента"},
                    },
                    ["order_id", "changes", "reason"],
                ),
            ),
            _function(
                "request_order_cancel",
                "Заявка на отмену ОПЛАЧЕННОГО заказа с возвратом фактически оплаченной "
                "части заказа (не больше paid_rub). Отмену подтвердит менеджер — не "
                "обещай возврат сразу.",
                _object(
                    {
                        "order_id": {"type": "string"},
                        "reason": {"type": "string", "description": "Причина клиента"},
                    },
                    ["order_id", "reason"],
                ),
            ),
            _function(
                "escalate_to_manager",
                "Передать обращение менеджеру-человеку. Используй при нестандартной "
                "просьбе, споре или жалобе и когда клиент прямо просит человека. "
                "Не выдумывай сроки: менеджер ответит как можно скорее в рабочее "
                "время (пн–пт 10:00–18:00 МСК).",
                _object(
                    {
                        "reason": {
                            "type": "string",
                            "description": "краткая причина передачи менеджеру",
                        },
                        "summary": {
                            "type": "string",
                            "description": "что уже выяснено и что нужно менеджеру",
                        },
                    },
                    ["reason"],
                ),
            ),
        ]

    # --- диспетчеризация --------------------------------------------------

    def _catalog_payload(self) -> dict[str, Any]:
        """Каталог для модели: позиции с ценами, габаритами и длинами."""
        return {
            "lumber": [item.model_dump(mode="json") for item in self._catalog.lumber],
            "services": [service.model_dump(mode="json") for service in self._catalog.services],
            "piece_goods": [
                good.model_dump(mode="json") for good in self._catalog.piece_goods
            ],
        }

    async def dispatch(
        self, name: str, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        """Выполнить инструмент; ошибки возвращаются как `{"error": ...}`."""
        try:
            return await self._dispatch(name, arguments, session_id)
        except (CartValidationError, HitlError, KeyError, ValueError, TypeError) as exc:
            return {"error": str(exc)}
        except McpError as exc:
            return {"error": f"платёжный сервис недоступен: {exc}"}

    async def _dispatch(
        self, name: str, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        """Внутренняя диспетчеризация без перехвата ошибок."""
        if name == "list_catalog":
            return self._catalog_payload()
        if name == "check_stock":
            return self._check_stock(arguments)
        if name == "search_knowledge_base":
            return self._search_knowledge(arguments)
        if name == "calculate_coverage":
            return self._cart.calculate_coverage(
                sku=arguments["sku"],
                length_m=float(arguments["length_m"]),
                width_m=float(arguments["width_m"]),
                gap_mm=_optional_float(arguments.get("gap_mm"), "gap_mm"),
                waste=_optional_float(arguments.get("waste"), "waste"),
                lengths_mm=arguments.get("lengths_mm"),
                orientation=str(arguments.get("orientation", "auto")),
                services=list(arguments.get("services") or []),
                client_reason=arguments.get("client_reason"),
            )
        if name == "calculate_by_quantity":
            return self._cart.calculate_by_quantity(
                sku=arguments["sku"],
                pieces=int(arguments["pieces"]),
                length_mm=arguments.get("length_mm"),
                services=list(arguments.get("services") or []),
                invoice_unit=str(arguments.get("invoice_unit", "pi")),
            )
        if name == "calculate_by_units":
            return self._cart.calculate_by_units(
                sku=arguments["sku"],
                value=float(arguments["value"]),
                unit=str(arguments["unit"]),
                length_mm=_optional_int(arguments.get("length_mm"), "length_mm"),
                services=list(arguments.get("services") or []),
                invoice_unit=str(arguments.get("invoice_unit", "pi")),
                waste=_optional_float(arguments.get("waste"), "waste"),
            )
        if name == "update_cart":
            self._cart.update_cart(
                session_id,
                sku=arguments["sku"],
                action=str(arguments.get("action", "set")),
                length_m=_optional_float(arguments.get("length_m"), "length_m"),
                width_m=_optional_float(arguments.get("width_m"), "width_m"),
                pieces=_optional_int(arguments.get("pieces"), "pieces"),
                length_mm=_optional_int(arguments.get("length_mm"), "length_mm"),
                lengths_mm=_optional_lengths(arguments.get("lengths_mm")),
                gap_mm=_optional_float(arguments.get("gap_mm"), "gap_mm"),
                waste=_optional_float(arguments.get("waste"), "waste"),
                orientation=arguments.get("orientation"),
                services=arguments.get("services"),
                client_reason=arguments.get("client_reason"),
                invoice_unit=arguments.get("invoice_unit"),
                parent_sku=arguments.get("parent_sku"),
            )
            return self._cart.cart_snapshot(session_id)
        if name == "get_cart":
            return self._cart.cart_snapshot(session_id)
        if name == "create_payment_link":
            confirmed = arguments.get("client_confirmed")
            if confirmed is not True:
                return {
                    "error": (
                        "нужно явное подтверждение клиента: передайте client_confirmed=true "
                        "только после того, как клиент увидел итог и подтвердил заказ"
                    )
                }
            payment_mode = arguments.get("payment_mode")
            mode = str(payment_mode) if payment_mode is not None else None
            result = await self._cart.create_payment_link(
                session_id, confirmed, payment_mode=mode
            )
            return asdict(result)
        if name == "set_delivery_and_payment_mode":
            return self._set_delivery_and_payment_mode(arguments, session_id)
        if name == "save_client_contact":
            return self._save_client_contact(arguments, session_id)
        if name == "check_payment_status":
            order_id = str(arguments["order_id"])
            order = self._orders.get_order(order_id)
            if order is None or order.session_id != session_id:
                # Чужой заказ не раскрываем: для клиента его просто нет.
                return {"error": f"заказ {order_id!r} не найден"}
            return (await self._cart.sync_payment(order_id)).model_dump(mode="json")
        if name == "list_my_orders":
            return self._list_my_orders(session_id)
        if name == "request_order_change":
            return await self._request_order_change(arguments, session_id)
        if name == "request_order_cancel":
            return await self._request_order_cancel(arguments, session_id)
        if name == "escalate_to_manager":
            return self._escalate_to_manager(arguments, session_id)
        return {"error": f"неизвестный инструмент {name!r}"}

    def _list_my_orders(self, session_id: str) -> dict[str, Any]:
        """Заказы сессии с позициями и идентификатором открытой заявки."""
        orders = self._orders.list_orders(session_id)
        payload: list[dict[str, Any]] = []
        for order in orders:
            open_request = self._hitl.get_open_request(order.order_id)
            payload.append(
                {
                    "order_id": order.order_id,
                    "status": order.status,
                    "total_rub": order.total_rub,
                    "payment_status": order.payment_status,
                    "items": [
                        {
                            "sku": item.sku,
                            "pieces": item.pieces,
                            "description": item.line.description,
                            "amount": item.line.amount,
                        }
                        for item in order.items
                    ],
                    "open_request_id": (
                        open_request.request_id if open_request is not None else None
                    ),
                }
            )
        return {"orders": payload}

    async def _request_order_change(
        self, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        """Создать заявку на изменение оплаченного заказа (без денежных операций)."""
        changes = arguments.get("changes")
        if not isinstance(changes, list):
            raise HitlError("changes должен быть списком правок позиций")
        request = await self._hitl.request_order_change(
            session_id,
            str(arguments["order_id"]),
            [dict(change) for change in changes if isinstance(change, dict)],
            str(arguments.get("reason", "")),
        )
        return {
            "request_id": request.request_id,
            "status": request.status,
            "resolution_type": request.resolution_type,
            "old_total_rub": request.old_total_rub,
            "new_total_rub": request.new_total_rub,
            "delta_rub": request.delta_rub,
            "message": (
                "Заявка создана. Изменение применит менеджер после подтверждения "
                "утром — до этого заказ не меняется."
            ),
        }

    async def _request_order_cancel(
        self, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        """Создать заявку на отмену оплаченного заказа (возврат оплаченной части)."""
        request = await self._hitl.request_order_cancel(
            session_id,
            str(arguments["order_id"]),
            str(arguments.get("reason", "")),
        )
        return {
            "request_id": request.request_id,
            "status": request.status,
            "resolution_type": request.resolution_type,
            "old_total_rub": request.old_total_rub,
            "new_total_rub": request.new_total_rub,
            "delta_rub": request.delta_rub,
            "message": (
                "Заявка на отмену создана. Отмену и возврат подтвердит менеджер "
                "утром — до этого заказ не меняется."
            ),
        }

    def _escalate_to_manager(
        self, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        """Передать обращение менеджеру; контакт пишется в БД, но не в tool-result.

        После передачи модель не должна обещать сроки: клиенту называются
        только рабочие часы. Повторная эскалация по той же причине в открытом
        диалоге дедуплицируется адаптером.
        """
        tenant_id = self._dialog.get_session_tenant(session_id) or "lumber"
        contact = self._dialog.get_contact(session_id)
        client_contact = contact[1].strip() if contact is not None else ""
        reason = (str(arguments.get("reason") or "").strip() or "client_request")[:200]
        summary = str(arguments.get("summary") or "").strip()[:500]
        escalation = self._escalations.create(
            tenant_id,
            session_id,
            reason,
            summary=summary,
            client_contact=client_contact,
        )
        return {
            "status": "escalated",
            "escalation_id": escalation.escalation_id,
            "message": (
                "Менеджер ответит как можно скорее в рабочее время "
                "(пн–пт 10:00–18:00 МСК)."
            ),
        }

    def _set_delivery_and_payment_mode(
        self, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        """Применить режим оплаты и доставку; вернуть снимок с оценкой доставки."""
        changes: dict[str, Any] = {
            "payment_mode": str(arguments["payment_mode"]),
            "delivery_mode": str(arguments["delivery_mode"]),
        }
        zone = arguments.get("delivery_zone")
        if zone is not None:
            changes["delivery_zone"] = str(zone)
        state = self._cart.patch_cart(session_id, changes)
        snapshot = self._cart.cart_snapshot(session_id)
        snapshot.update(
            {
                "payment_mode": state.payment_mode,
                "delivery_mode": state.delivery_mode,
                "delivery_zone": state.delivery_zone,
                "delivery_estimate_rub": self._delivery_estimate(state),
            }
        )
        return snapshot

    def _delivery_estimate(self, state: CartState) -> float:
        """Ориентир стоимости доставки по зоне профиля (0 для самовывоза)."""
        if (
            self._tenant is None
            or state.delivery_mode != "delivery"
            or not state.delivery_zone
        ):
            return 0.0
        for zone in self._tenant.delivery_zones:
            if zone.zone_id == state.delivery_zone:
                return float(zone.estimate_rub)
        return 0.0

    def _save_client_contact(
        self, arguments: dict[str, Any], session_id: str
    ) -> dict[str, Any]:
        """Сохранить имя и контакт клиента в диалог с валидацией формата."""
        name = str(arguments.get("name", "")).strip()
        contact = extract_contact(str(arguments.get("contact", "")))
        if not name:
            raise ValueError("имя клиента не может быть пустым")
        if contact is None:
            # Контакт уже мог быть сохранён формой виджета или автоперехватом
            # из чата (в LLM номер приходит маскированным): тогда тул лишь
            # дополняет имя и не требует повторно присылать телефон.
            stored = self._dialog.get_contact(session_id)
            stored_contact = stored[1].strip() if stored is not None else ""
            if not stored_contact:
                raise ValueError(
                    "контакт должен быть email (содержит '@') или российским телефоном "
                    "(+7/8, 11 цифр); если номер прислан в чате — попроси клиента "
                    "ввести его в форме контакта виджета"
                )
            contact = stored_contact
        self._dialog.ensure_session(session_id)
        self._dialog.set_contact(session_id, name, contact)
        # Результат тула уходит в role='tool' и дальше в LLM без отдельного
        # маскирования: сырой контакт эхом нёс бы телефон/email в payload.
        # Маскируем здесь же (голый телефон ожидаем по смыслу контакта).
        masked_contact, _ = mask_pii(contact, include_bare=True)
        return {
            "client_name": name,
            "client_contact": masked_contact,
            "message": "Контакт сохранён — теперь можно переходить к оплате.",
        }

    def _check_stock(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Доступный остаток по длине или по всем длинам (с учётом резервов).

        Источник остатка — инвентарь роутера (`self._inventory`, при
        настроенном МойСклад это MS-кэш), а не локальный склад корзины:
        иначе доступное расходилось бы с тем, что видит клиент в MS.
        """
        sku = str(arguments["sku"])
        length_mm = arguments.get("length_mm")
        if length_mm is None:
            raw = self._inventory.stock_by_sku(sku)
            available = {
                length: self._cart.available_stock(
                    sku, length, inventory=self._inventory
                )
                for length in raw
            }
            return {
                "sku": sku,
                "available_by_length": available,
                "note": "доступно с учётом резервов",
            }
        return {
            "sku": sku,
            "length_mm": int(length_mm),
            "available_qty": self._cart.available_stock(
                sku, int(length_mm), inventory=self._inventory
            ),
            "note": "доступно с учётом резервов",
        }

    def _search_knowledge(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Статьи базы знаний по запросу."""
        query = str(arguments["query"])
        limit = int(arguments.get("limit", 3))
        articles = self._knowledge.search(query, limit=limit)
        return {"articles": [article.model_dump(mode="json") for article in articles]}