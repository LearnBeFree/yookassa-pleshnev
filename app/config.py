"""Конфигурация приложения: .env, пути к данным и секреты.

Секреты (ключ Polza, токен MCP, shop_id и секрет REST API ЮKassa) помечены
`repr=False`, поэтому не попадают в repr/str настроек и, следовательно,
в логи. Пути по умолчанию считаются от корня проекта; каталог `data/`
создаётся при подключении к БД, а не здесь.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "app.db"
DEFAULT_CATALOG_PATH = PROJECT_ROOT / "config" / "catalog.json"
DEFAULT_KB_PATH = PROJECT_ROOT / "config" / "kb.json"
DEFAULT_STATIC_DIR = PROJECT_ROOT / "app" / "static"
DEFAULT_DEMO_SITE_DIR = PROJECT_ROOT / "demo_site"
DEFAULT_TENANTS_DIR = PROJECT_ROOT / "config" / "tenants"

DEFAULT_ALLOWED_ORIGINS: tuple[str, ...] = (
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
)

DEFAULT_POLZA_BASE_URL = "https://polza.ai/api/v1"
DEFAULT_YOOKASSA_MCP_URL = "https://mcp.yookassa.ru/hackathon"
DEFAULT_YOOKASSA_API_BASE_URL = "https://api.yookassa.ru/v3"

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


class Settings(BaseModel):
    """Настройки приложения. Секреты скрыты из repr/str."""

    polza_api_key: str = Field(repr=False)
    polza_base_url: str = DEFAULT_POLZA_BASE_URL
    llm_primary_model: str = ""
    llm_fallback_model: str = ""
    llm_allow_non_ru_demo: bool = False
    yookassa_mcp_token: str = Field(repr=False)
    yookassa_mcp_url: str = DEFAULT_YOOKASSA_MCP_URL
    yookassa_shop_id: str = Field(default="", repr=False)
    yookassa_api_secret: str = Field(default="", repr=False)
    yookassa_api_base_url: str = DEFAULT_YOOKASSA_API_BASE_URL
    chat_timeout_s: float = Field(default=90.0, gt=0)
    tick_timeout_s: float = Field(default=25.0, gt=0)
    autonomy_enabled: bool = True
    worker_poll_interval_s: float = Field(default=30.0, ge=1.0)
    reminder_after_minutes: float = Field(default=30.0, ge=0.0)
    admin_api_key: str = Field(default="", repr=False)
    allowed_origins: list[str] = Field(
        default_factory=lambda: list(DEFAULT_ALLOWED_ORIGINS)
    )
    db_path: Path
    catalog_path: Path
    kb_path: Path
    static_dir: Path = DEFAULT_STATIC_DIR
    demo_site_dir: Path = DEFAULT_DEMO_SITE_DIR
    ms_api_key: str = Field(default="", repr=False)
    ms_base_url: str = "https://api.moysklad.ru/api/remap/1.2"
    tenants_dir: Path = DEFAULT_TENANTS_DIR
    demo_open_dashboard: bool = False
    require_contact: bool = False
    receipts_enabled: bool = False
    tax_system_code: int | None = None
    mcp_refunds_enabled: bool = False
    save_payment_method: Literal["required", "optional", "none"] | None = None
    disable_docs: bool = False
    rate_limit_enabled: bool = False
    trust_proxy: bool = False
    operator_secret: str = Field(default="", repr=False)


def _required_env(name: str) -> str:
    """Прочитать обязательную переменную окружения; пустое значение — ошибка.

    Текст ошибки называет переменную, но никогда не её значение.
    """
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(
            f"Не задана обязательная переменная окружения {name}. "
            "Заполните её в .env (см. .env.example)."
        )
    return value


def _path_env(name: str, default: Path) -> Path:
    """Путь из переменной окружения или значение по умолчанию."""
    raw = os.environ.get(name, "").strip()
    return Path(raw) if raw else default


def _list_env(name: str, default: tuple[str, ...]) -> list[str]:
    """Список из переменной окружения через запятую; пусто — дефолт.

    Пустые элементы (лишние запятые) отбрасываются, значения обрезаются.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return list(default)
    return [part.strip() for part in raw.split(",") if part.strip()]


def allowed_origins_from_env() -> list[str]:
    """Разрешённые источники из `APP_ALLOWED_ORIGINS` (через запятую)."""
    return _list_env("APP_ALLOWED_ORIGINS", DEFAULT_ALLOWED_ORIGINS)


def _float_env(name: str, default: float) -> float:
    """Число из переменной окружения; пусто — дефолт, мусор — ValueError.

    Текст ошибки называет переменную, но никогда не её значение.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(
            f"Переменная окружения {name} должна быть числом. "
            "Проверьте её в .env (см. .env.example)."
        ) from exc


def _bounded_float_env(
    name: str, default: float, *, gt: float | None = None, ge: float | None = None
) -> float:
    """Число из окружения с границей; нарушение — ValueError с именем переменной.

    Границы повторяют ограничения полей `Settings`, но проверяются здесь,
    чтобы текст ошибки называл переменную окружения, а не поле модели.
    """
    value = _float_env(name, default)
    if gt is not None and not value > gt:
        raise ValueError(
            f"Переменная окружения {name} должна быть больше {gt:g}. "
            "Проверьте её в .env (см. .env.example)."
        )
    if ge is not None and not value >= ge:
        raise ValueError(
            f"Переменная окружения {name} должна быть не меньше {ge:g}. "
            "Проверьте её в .env (см. .env.example)."
        )
    return value


def _optional_int_env(name: str) -> int | None:
    """Необязательное целое из окружения; пусто — None, мусор — ValueError.

    Текст ошибки называет переменную, но никогда её значение.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(
            f"Переменная окружения {name} должна быть целым числом. "
            "Проверьте её в .env (см. .env.example)."
        ) from exc


def _bool_env(name: str, default: bool) -> bool:
    """Флаг из переменной окружения: 1/true/yes/on → True, пусто — дефолт.

    Любое иное значение — ValueError с именем переменной, без значения.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE_VALUES:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(
        f"Переменная окружения {name} должна быть флагом (1/true/yes/on или "
        "0/false/no/off). Проверьте её в .env (см. .env.example)."
    )


def _save_payment_method_env(name: str) -> Literal["required", "optional", "none"] | None:
    """Режим сохранения способа оплаты из окружения; пусто — None.

    Допустимы только `required`, `optional` и `none`. Пустое или
    отсутствующее значение означает «не задавать параметр» (None).
    Любое иное значение — ValueError с именем переменной, без значения.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    if raw == "required":
        return "required"
    if raw == "optional":
        return "optional"
    if raw == "none":
        return "none"
    raise ValueError(
        f"Переменная окружения {name} должна быть одним из значений: "
        "required, optional, none (или пустой). Проверьте её в .env "
        "(см. .env.example)."
    )


def load_settings(env_file: Path | None = None) -> Settings:
    """Загрузить настройки из .env и переменных окружения.

    `env_file=None` означает стандартный `.env` проекта. Пути к БД, каталогу
    и базе знаний можно переопределить через APP_DB_PATH, APP_CATALOG_PATH
    и APP_KB_PATH. Реквизиты REST API ЮKassa (YOOKASSA_SHOP_ID,
    YOOKASSA_API_SECRET) необязательны: без них клиент REST сообщает
    `RestNotConfiguredError` до HTTP-вызова.
    """
    load_dotenv(env_file if env_file is not None else DEFAULT_ENV_FILE)
    receipts_enabled = _bool_env("APP_RECEIPTS_ENABLED", False)
    tax_system_code = _optional_int_env("APP_TAX_SYSTEM_CODE")
    # Справочник хакатонного MCP требует tax_system_code в каждом чеке:
    # без него чек не собрать, поэтому конфигурация падает на старте
    # (fail-closed локально), а не отказом платёжного провайдера.
    if receipts_enabled and tax_system_code is None:
        raise ValueError(
            "Чеки включены (APP_RECEIPTS_ENABLED), но не задан "
            "APP_TAX_SYSTEM_CODE — укажите код системы налогообложения 1..6."
        )
    mcp_refunds_enabled = _bool_env("APP_MCP_REFUNDS_ENABLED", False)
    # Возврат через MCP всегда требует объект чека: при выключенных чеках
    # каждый возврат упал бы на сборке чека. Ловим это на старте.
    if mcp_refunds_enabled and not receipts_enabled:
        raise ValueError(
            "Возвраты через MCP включены (APP_MCP_REFUNDS_ENABLED), но чеки "
            "выключены (APP_RECEIPTS_ENABLED=0): возврат требует чек 54-ФЗ. "
            "Включите APP_RECEIPTS_ENABLED и задайте APP_TAX_SYSTEM_CODE."
        )
    return Settings(
        polza_api_key=_required_env("LLM_POLZA_API_KEY"),
        polza_base_url=os.environ.get("LLM_POLZA_BASE_URL", "").strip()
        or DEFAULT_POLZA_BASE_URL,
        llm_primary_model=os.environ.get("LLM_PRIMARY_MODEL", "").strip(),
        llm_fallback_model=os.environ.get("LLM_FALLBACK_MODEL", "").strip(),
        llm_allow_non_ru_demo=_bool_env("APP_LLM_ALLOW_NON_RU_DEMO", False),
        yookassa_mcp_token=_required_env("YOOKASSA_MCP_TOKEN"),
        yookassa_mcp_url=os.environ.get("YOOKASSA_MCP_URL", "").strip()
        or DEFAULT_YOOKASSA_MCP_URL,
        yookassa_shop_id=os.environ.get("YOOKASSA_SHOP_ID", "").strip(),
        yookassa_api_secret=os.environ.get("YOOKASSA_API_SECRET", "").strip(),
        yookassa_api_base_url=os.environ.get("YOOKASSA_API_BASE_URL", "").strip()
        or DEFAULT_YOOKASSA_API_BASE_URL,
        chat_timeout_s=_bounded_float_env("APP_CHAT_TIMEOUT_S", 90.0, gt=0.0),
        tick_timeout_s=_bounded_float_env("APP_TICK_TIMEOUT_S", 25.0, gt=0.0),
        autonomy_enabled=_bool_env("APP_AUTONOMY_ENABLED", True),
        worker_poll_interval_s=_bounded_float_env(
            "APP_WORKER_POLL_INTERVAL_S", 30.0, ge=1.0
        ),
        reminder_after_minutes=_bounded_float_env(
            "APP_REMINDER_AFTER_MINUTES", 30.0, ge=0.0
        ),
        admin_api_key=os.environ.get("MANAGER_API_KEY", "").strip(),
        allowed_origins=allowed_origins_from_env(),
        db_path=_path_env("APP_DB_PATH", DEFAULT_DB_PATH),
        catalog_path=_path_env("APP_CATALOG_PATH", DEFAULT_CATALOG_PATH),
        kb_path=_path_env("APP_KB_PATH", DEFAULT_KB_PATH),
        static_dir=_path_env("APP_STATIC_DIR", DEFAULT_STATIC_DIR),
        demo_site_dir=_path_env("APP_DEMO_SITE_DIR", DEFAULT_DEMO_SITE_DIR),
        ms_api_key=os.environ.get("MS_API_KEY", "").strip(),
        ms_base_url=os.environ.get("MS_BASE_URL", "").strip()
        or "https://api.moysklad.ru/api/remap/1.2",
        tenants_dir=_path_env("APP_TENANTS_DIR", DEFAULT_TENANTS_DIR),
        demo_open_dashboard=_bool_env("APP_DEMO_OPEN_DASHBOARD", False),
        require_contact=_bool_env("APP_REQUIRE_CONTACT", False),
        receipts_enabled=receipts_enabled,
        tax_system_code=tax_system_code,
        mcp_refunds_enabled=mcp_refunds_enabled,
        save_payment_method=_save_payment_method_env("APP_SAVE_PAYMENT_METHOD"),
        disable_docs=_bool_env("APP_DISABLE_DOCS", False),
        rate_limit_enabled=_bool_env("APP_RATE_LIMIT_ENABLED", False),
        trust_proxy=_bool_env("APP_TRUST_PROXY", False),
        operator_secret=os.environ.get("APP_OPERATOR_SECRET", "").strip(),
    )