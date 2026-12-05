"""Мультитенантные профили мерчанта: доменная конфигурация витрины и расчёта.

Профиль задаётся JSON-файлом `tenant.json` в поддиректории базовой папки
тенантов; каталог и база знаний лежат рядом с профилем. Схему `Catalog` и
код калькулятора профили НЕ меняют: второй домен (керамогранит) выражается
в существующих секциях каталога, чтобы расчёт работал без правок кода.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field


class DeliveryZone(BaseModel):
    """Зона доставки с модельным ориентиром стоимости (синтетические данные)."""

    zone_id: str
    name: str
    estimate_rub: int = Field(ge=0)


class TenantProfile(BaseModel):
    """Профиль мерчанта: бренд, дефолты расчёта, доставка и инструкции агенту.

    `default_gap_mm` и `default_waste` — рекомендуемые параметры покрытия для
    домена; `prompt_extra` — доменные ограничения-гарды, которые добавляются к
    инструкциям агента, чтобы он не советовал неподходящие материалы.
    """

    tenant_id: str
    display_name: str
    brand_name: str
    tagline: str
    deposit_percent: float = Field(default=0.20, gt=0, le=1)
    deposit_min_rub: int = Field(default=3000, gt=0)
    reserve_until_hour: int = Field(default=11, ge=0, le=23)
    default_gap_mm: float = Field(ge=0)
    default_waste: float = Field(ge=0, le=1)
    delivery_zones: list[DeliveryZone] = Field(default_factory=list)
    prompt_extra: str = ""
    catalog_file: str = "catalog.json"
    kb_file: str = "kb.json"


class TenantRegistry:
    """Реестр профилей мерчанта, загружаемых из поддиректорий с `tenant.json`.

    Валидация при загрузке: `deposit_percent` в (0, 1], `deposit_min_rub` > 0
    (обе — на уровне модели), а упомянутые в профиле файлы каталога и базы
    знаний обязаны существовать рядом с `tenant.json`.
    """

    default_tenant_id: str = "lumber"

    def __init__(
        self,
        base_dir: Path,
        profiles: dict[str, TenantProfile],
        dirs: dict[str, Path],
    ) -> None:
        self._base_dir = base_dir
        self._profiles = profiles
        self._dirs = dirs

    @classmethod
    def load(cls, base_dir: Path) -> TenantRegistry:
        """Загрузить все профили из поддиректорий базовой папки тенантов."""
        if not base_dir.is_dir():
            raise FileNotFoundError(
                f"Папка тенантов не найдена: {base_dir}"
            )

        profiles: dict[str, TenantProfile] = {}
        dirs: dict[str, Path] = {}
        for tenant_json in sorted(base_dir.glob("*/tenant.json")):
            raw = json.loads(tenant_json.read_text(encoding="utf-8"))
            profile = TenantProfile.model_validate(raw)
            tenant_dir = tenant_json.parent

            if profile.tenant_id in profiles:
                raise ValueError(
                    f"Повторяющийся tenant_id {profile.tenant_id!r} "
                    f"в {tenant_dir} и {dirs[profile.tenant_id]}"
                )

            catalog_path = tenant_dir / profile.catalog_file
            if not catalog_path.is_file():
                raise FileNotFoundError(
                    f"Каталог профиля {profile.tenant_id!r} не найден: {catalog_path}"
                )
            kb_path = tenant_dir / profile.kb_file
            if not kb_path.is_file():
                raise FileNotFoundError(
                    f"База знаний профиля {profile.tenant_id!r} не найдена: {kb_path}"
                )

            profiles[profile.tenant_id] = profile
            dirs[profile.tenant_id] = tenant_dir

        if not profiles:
            raise ValueError(f"В папке тенантов нет ни одного tenant.json: {base_dir}")
        if cls.default_tenant_id not in profiles:
            raise ValueError(
                f"Профиль по умолчанию {cls.default_tenant_id!r} не найден; "
                f"доступны: {', '.join(sorted(profiles)) or '—'}"
            )

        return cls(base_dir, profiles, dirs)

    def get(self, tenant_id: str) -> TenantProfile:
        """Профиль по идентификатору; неизвестный — понятная ошибка KeyError."""
        try:
            return self._profiles[tenant_id]
        except KeyError:
            known = ", ".join(sorted(self._profiles)) or "—"
            raise KeyError(
                f"Неизвестный профиль мерчанта {tenant_id!r}; доступны: {known}"
            ) from None

    def ids(self) -> list[str]:
        """Идентификаторы всех загруженных профилей, по алфавиту."""
        return sorted(self._profiles)

    def catalog_path(self, tenant_id: str) -> Path:
        """Путь к файлу каталога профиля."""
        profile = self.get(tenant_id)
        return self._dirs[tenant_id] / profile.catalog_file

    def kb_path(self, tenant_id: str) -> Path:
        """Путь к файлу базы знаний профиля."""
        profile = self.get(tenant_id)
        return self._dirs[tenant_id] / profile.kb_file