"""Тесты конфигурации: загрузка из .env, скрытие секретов, обязательные ключи."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import Settings, load_settings

_ENV_KEYS = (
    "LLM_POLZA_API_KEY",
    "LLM_PRIMARY_MODEL",
    "LLM_FALLBACK_MODEL",
    "YOOKASSA_MCP_TOKEN",
    "LLM_POLZA_BASE_URL",
    "YOOKASSA_MCP_URL",
    "YOOKASSA_SHOP_ID",
    "YOOKASSA_API_SECRET",
    "YOOKASSA_API_BASE_URL",
    "APP_CHAT_TIMEOUT_S",
    "APP_AUTONOMY_ENABLED",
    "APP_WORKER_POLL_INTERVAL_S",
    "APP_REMINDER_AFTER_MINUTES",
    "APP_DB_PATH",
    "APP_CATALOG_PATH",
    "APP_KB_PATH",
    "MANAGER_API_KEY",
    "MS_API_KEY",
    "MS_BASE_URL",
    "APP_TENANTS_DIR",
    "APP_DEMO_OPEN_DASHBOARD",
    "APP_REQUIRE_CONTACT",
    "APP_RECEIPTS_ENABLED",
    "APP_TAX_SYSTEM_CODE",
    "APP_MCP_REFUNDS_ENABLED",
    "APP_SAVE_PAYMENT_METHOD",
    "APP_DISABLE_DOCS",
    "APP_RATE_LIMIT_ENABLED",
    "APP_TRUST_PROXY",
    "APP_OPERATOR_SECRET",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Убрать переменные окружения, чтобы .env-файл был единственным источником."""
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _write_env(tmp_path: Path, **values: str) -> Path:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(f"{key}={value}" for key, value in values.items()) + "\n",
        encoding="utf-8",
    )
    return env_file


def test_load_settings_from_env_file(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path,
        LLM_POLZA_API_KEY="polza-secret-key",
        LLM_PRIMARY_MODEL="primary-model",
        LLM_FALLBACK_MODEL="fallback-model",
        YOOKASSA_MCP_TOKEN="mcp-secret-token",
    )
    settings = load_settings(env_file)

    assert settings.polza_api_key == "polza-secret-key"
    assert settings.yookassa_mcp_token == "mcp-secret-token"
    assert settings.llm_primary_model == "primary-model"
    assert settings.llm_fallback_model == "fallback-model"
    assert settings.polza_base_url == "https://polza.ai/api/v1"
    assert settings.yookassa_mcp_url == "https://mcp.yookassa.ru/hackathon"
    assert settings.db_path.name == "app.db"
    assert settings.db_path.parent.name == "data"
    assert settings.catalog_path.name == "catalog.json"
    assert settings.kb_path.name == "kb.json"


def test_paths_override_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = _write_env(
        tmp_path,
        LLM_POLZA_API_KEY="k",
        YOOKASSA_MCP_TOKEN="t",
    )
    db_path = tmp_path / "custom" / "db.sqlite"
    catalog_path = tmp_path / "catalog.json"
    kb_path = tmp_path / "kb.json"
    monkeypatch.setenv("APP_DB_PATH", str(db_path))
    monkeypatch.setenv("APP_CATALOG_PATH", str(catalog_path))
    monkeypatch.setenv("APP_KB_PATH", str(kb_path))

    settings = load_settings(env_file)

    assert settings.db_path == db_path
    assert settings.catalog_path == catalog_path
    assert settings.kb_path == kb_path
    # Каталог data создаётся при connect, а не при загрузке настроек.
    assert not db_path.parent.exists()


def test_secrets_not_in_repr_or_str(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path,
        LLM_POLZA_API_KEY="polza-secret-key",
        YOOKASSA_MCP_TOKEN="mcp-secret-token",
    )
    settings = load_settings(env_file)

    for text in (repr(settings), str(settings)):
        assert "polza-secret-key" not in text
        assert "mcp-secret-token" not in text


def test_missing_key_raises_value_error(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="")

    with pytest.raises(ValueError, match="YOOKASSA_MCP_TOKEN") as exc_info:
        load_settings(env_file)
    assert "k" not in str(exc_info.value).replace("YOOKASSA_MCP_TOKEN", "")


def test_missing_polza_key_raises_value_error(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path, YOOKASSA_MCP_TOKEN="t")

    with pytest.raises(ValueError, match="LLM_POLZA_API_KEY"):
        load_settings(env_file)


def test_settings_model_requires_paths() -> None:
    with pytest.raises(ValueError):
        Settings(polza_api_key="k", yookassa_mcp_token="t")  # type: ignore[call-arg]


def test_new_fields_have_defaults(tmp_path: Path) -> None:
    env_file = _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
    settings = load_settings(env_file)

    assert settings.yookassa_shop_id == ""
    assert settings.yookassa_api_secret == ""
    assert settings.yookassa_api_base_url == "https://api.yookassa.ru/v3"
    assert settings.chat_timeout_s == 90.0
    assert settings.autonomy_enabled is True
    assert settings.worker_poll_interval_s == 30.0
    assert settings.reminder_after_minutes == 30.0


def test_rest_and_worker_env_parsed(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path,
        LLM_POLZA_API_KEY="k",
        YOOKASSA_MCP_TOKEN="t",
        YOOKASSA_SHOP_ID="123456",
        YOOKASSA_API_SECRET="shop-secret",
        YOOKASSA_API_BASE_URL="https://api.sandbox/v3",
        APP_CHAT_TIMEOUT_S="45.5",
        APP_AUTONOMY_ENABLED="yes",
        APP_WORKER_POLL_INTERVAL_S="15",
        APP_REMINDER_AFTER_MINUTES="10",
    )
    settings = load_settings(env_file)

    assert settings.yookassa_shop_id == "123456"
    assert settings.yookassa_api_secret == "shop-secret"
    assert settings.yookassa_api_base_url == "https://api.sandbox/v3"
    assert settings.chat_timeout_s == 45.5
    assert settings.autonomy_enabled is True
    assert settings.worker_poll_interval_s == 15.0
    assert settings.reminder_after_minutes == 10.0


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on"])
def test_autonomy_enabled_true_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    env_file = _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
    monkeypatch.setenv("APP_AUTONOMY_ENABLED", raw)

    assert load_settings(env_file).autonomy_enabled is True


def test_autonomy_enabled_false_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
    monkeypatch.setenv("APP_AUTONOMY_ENABLED", "0")

    assert load_settings(env_file).autonomy_enabled is False


def test_autonomy_enabled_garbage_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
    monkeypatch.setenv("APP_AUTONOMY_ENABLED", "maybe")

    with pytest.raises(ValueError, match="APP_AUTONOMY_ENABLED") as exc_info:
        load_settings(env_file)
    assert "maybe" not in str(exc_info.value)


def test_numeric_garbage_raises_without_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
    monkeypatch.setenv("APP_CHAT_TIMEOUT_S", "soon")

    with pytest.raises(ValueError, match="APP_CHAT_TIMEOUT_S") as exc_info:
        load_settings(env_file)
    assert "soon" not in str(exc_info.value)


def test_rest_secrets_not_in_repr(tmp_path: Path) -> None:
    env_file = _write_env(
        tmp_path,
        LLM_POLZA_API_KEY="k",
        YOOKASSA_MCP_TOKEN="t",
        YOOKASSA_SHOP_ID="shop-123456",
        YOOKASSA_API_SECRET="rest-secret-value",
    )
    settings = load_settings(env_file)

    for text in (repr(settings), str(settings)):
        assert "shop-123456" not in text
        assert "rest-secret-value" not in text

def test_admin_key_loaded_and_hidden(tmp_path: Path) -> None:
    """N6: ключ администратора читается из `MANAGER_API_KEY` и скрыт в repr."""
    env_file = _write_env(
        tmp_path,
        LLM_POLZA_API_KEY="k",
        YOOKASSA_MCP_TOKEN="t",
        MANAGER_API_KEY="admin-secret-key",
    )
    settings = load_settings(env_file)

    assert settings.admin_api_key == "admin-secret-key"
    assert "admin-secret-key" not in repr(settings)
    assert "admin-secret-key" not in str(settings)


def test_admin_key_defaults_to_empty(tmp_path: Path) -> None:
    """N6: без `MANAGER_API_KEY` ключ пуст — управляющие эндпоинты закрыты."""
    env_file = _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")

    assert load_settings(env_file).admin_api_key == ""


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("APP_CHAT_TIMEOUT_S", "0"),
        ("APP_CHAT_TIMEOUT_S", "-5"),
        ("APP_WORKER_POLL_INTERVAL_S", "0.5"),
        ("APP_REMINDER_AFTER_MINUTES", "-1"),
    ],
)
def test_out_of_range_numbers_name_env_var(
    tmp_path: Path, name: str, value: str
) -> None:
    """N10: значение вне границ — ValueError с именем переменной окружения."""
    env_file = _write_env(
        tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t", **{name: value}
    )

    with pytest.raises(ValueError, match=name):
        load_settings(env_file)


def test_integrations_defaults(tmp_path: Path) -> None:
    """Без интеграционных переменных — безопасные дефолты демо."""
    settings = load_settings(
        _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
    )

    assert settings.ms_api_key == ""
    assert settings.ms_base_url == "https://api.moysklad.ru/api/remap/1.2"
    assert settings.tenants_dir.name == "tenants"
    assert settings.demo_open_dashboard is False
    assert settings.require_contact is False
    assert settings.receipts_enabled is False
    assert settings.tax_system_code is None


def test_integrations_loaded_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Интеграционные флаги и ключ МойСклад читаются из окружения."""
    monkeypatch.setenv("MS_API_KEY", "ms-secret")
    monkeypatch.setenv("MS_BASE_URL", "https://ms.test/api")
    monkeypatch.setenv("APP_DEMO_OPEN_DASHBOARD", "1")
    monkeypatch.setenv("APP_REQUIRE_CONTACT", "true")
    monkeypatch.setenv("APP_RECEIPTS_ENABLED", "yes")
    monkeypatch.setenv("APP_TAX_SYSTEM_CODE", "2")
    settings = load_settings(
        _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
    )

    assert settings.ms_api_key == "ms-secret"
    assert settings.ms_base_url == "https://ms.test/api"
    assert settings.demo_open_dashboard is True
    assert settings.require_contact is True
    assert settings.receipts_enabled is True
    assert settings.tax_system_code == 2
    assert "ms-secret" not in repr(settings)


def test_bad_tax_system_code_names_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Мусор в `APP_TAX_SYSTEM_CODE` — ValueError с именем переменной."""
    monkeypatch.setenv("APP_TAX_SYSTEM_CODE", "abc")
    with pytest.raises(ValueError, match="APP_TAX_SYSTEM_CODE"):
        load_settings(
            _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
        )


def test_stand_flags_defaults_are_safe(tmp_path: Path) -> None:
    """Новые флаги стенда по умолчанию выключены и секрет пуст."""
    settings = load_settings(
        _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
    )

    assert settings.mcp_refunds_enabled is False
    assert settings.save_payment_method is None
    assert settings.disable_docs is False
    assert settings.rate_limit_enabled is False
    assert settings.trust_proxy is False
    assert settings.operator_secret == ""


def test_stand_flags_loaded_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Флаги стенда читаются из окружения; операторский секрет скрыт в repr."""
    monkeypatch.setenv("APP_MCP_REFUNDS_ENABLED", "1")
    monkeypatch.setenv("APP_SAVE_PAYMENT_METHOD", "optional")
    monkeypatch.setenv("APP_RECEIPTS_ENABLED", "1")
    monkeypatch.setenv("APP_TAX_SYSTEM_CODE", "2")
    monkeypatch.setenv("APP_DISABLE_DOCS", "true")
    monkeypatch.setenv("APP_RATE_LIMIT_ENABLED", "yes")
    monkeypatch.setenv("APP_TRUST_PROXY", "on")
    monkeypatch.setenv("APP_OPERATOR_SECRET", "operator-secret-value")
    settings = load_settings(
        _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
    )

    assert settings.mcp_refunds_enabled is True
    assert settings.save_payment_method == "optional"
    assert settings.disable_docs is True
    assert settings.rate_limit_enabled is True
    assert settings.trust_proxy is True
    assert settings.operator_secret == "operator-secret-value"
    for text in (repr(settings), str(settings)):
        assert "operator-secret-value" not in text


def test_bad_save_payment_method_names_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Недопустимый `APP_SAVE_PAYMENT_METHOD` — ValueError с именем переменной."""
    monkeypatch.setenv("APP_SAVE_PAYMENT_METHOD", "sometimes")
    with pytest.raises(ValueError, match="APP_SAVE_PAYMENT_METHOD") as exc_info:
        load_settings(
            _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
        )
    assert "sometimes" not in str(exc_info.value)


def test_mcp_refunds_require_receipts_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N8: MCP-возвраты без чеков невозможны — ошибка на старте."""
    monkeypatch.setenv("APP_MCP_REFUNDS_ENABLED", "1")
    monkeypatch.setenv("APP_RECEIPTS_ENABLED", "0")

    with pytest.raises(ValueError, match="APP_MCP_REFUNDS_ENABLED"):
        load_settings(
            _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
        )


def test_mcp_refunds_with_receipts_are_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCP-возвраты вместе с включёнными чеками и кодом — валидная конфигурация."""
    monkeypatch.setenv("APP_MCP_REFUNDS_ENABLED", "1")
    monkeypatch.setenv("APP_RECEIPTS_ENABLED", "1")
    monkeypatch.setenv("APP_TAX_SYSTEM_CODE", "2")

    settings = load_settings(
        _write_env(tmp_path, LLM_POLZA_API_KEY="k", YOOKASSA_MCP_TOKEN="t")
    )
    assert settings.mcp_refunds_enabled is True
    assert settings.receipts_enabled is True



def test_create_app_reads_flags_from_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M3: флаги только в env-файле учитываются при сборке приложения."""
    import os

    from app.main import create_app
    from app.rate_limit import RateLimitMiddleware

    env_file = tmp_path / ".env"
    env_file.write_text(
        "APP_DISABLE_DOCS=1\nAPP_RATE_LIMIT_ENABLED=1\n", encoding="utf-8"
    )
    for key in ("APP_DISABLE_DOCS", "APP_RATE_LIMIT_ENABLED", "APP_TRUST_PROXY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("app.main.DEFAULT_ENV_FILE", env_file)

    app = create_app()
    try:
        assert app.docs_url is None
        assert app.openapi_url is None
        assert any(m.cls is RateLimitMiddleware for m in app.user_middleware)
    finally:
        os.environ.pop("APP_DISABLE_DOCS", None)
        os.environ.pop("APP_RATE_LIMIT_ENABLED", None)
