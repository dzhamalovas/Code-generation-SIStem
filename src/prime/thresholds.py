"""Пороги проверок качества и правил аномалий.

Значения по умолчанию обоснованы в README и проверены прогоном по всей истории
учебной базы (`python -m prime.calibrate`, отчёты 17.02.2025 — 31.08.2026).
Их можно переопределить из конфигурации через `AnalyticsConfig.from_mapping`.
"""

from __future__ import annotations

from dataclasses import dataclass, fields


@dataclass(frozen=True)
class AnalyticsConfig:
    # Полнота дня: сравнение с медианой того же дня недели за 4 недели.
    # Калибровка по истории: настоящий спад после массовых завершений — до 0,855,
    # неполное 30.08.2026 — 0,44; 0,7 оставляет запас в обе стороны.
    completeness_min_ratio: float = 0.7
    # Полнота дня: доля платежей в последние часы суток UTC относительно обычной
    # (обычные дни — не ниже 0,905, 30.08.2026 — 0,18).
    completeness_tail_hours: int = 4
    completeness_min_tail_ratio: float = 0.5
    completeness_min_history: int = 2
    # Повторы: доля подозрительных успешных платежей, выше которой нужна проверка.
    duplicates_warn_share: float = 0.005
    # Общая база правил аномалий.
    baseline_days: int = 28
    min_baseline_days: int = 14
    # Завершения подписок.
    ended_k: float = 5.0
    ended_min_ratio: float = 1.5
    # Выручка за день.
    revenue_k: float = 4.0
    revenue_min_rel: float = 0.10
    # Доля неуспешных платежей.
    failed_k: float = 5.0
    failed_min_abs: float = 0.02
    # Инцидент закрывается после стольких отчётов подряд без срабатывания.
    incident_close_after: int = 3

    @classmethod
    def from_mapping(cls, values: dict | None) -> "AnalyticsConfig":
        values = values or {}
        allowed = {f.name: f.type for f in fields(cls)}
        unknown = set(values) - set(allowed)
        if unknown:
            raise ValueError(f"Неизвестные параметры аналитики: {sorted(unknown)}")
        defaults = cls()
        converted = {}
        for name, value in values.items():
            current = getattr(defaults, name)
            converted[name] = type(current)(value)
        return cls(**converted)
