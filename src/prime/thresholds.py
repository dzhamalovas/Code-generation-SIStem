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
    # Избыточный объём: платежи списываются по расписанию (раз в 30 дней на
    # подписку), поэтому дневной объём определяется базой месяц назад. Рост
    # больше чем в 1,5 раза к тому же дню недели — признак двойной загрузки,
    # а не бизнеса. Перед защитой проверить калибровкой по всей истории.
    completeness_max_ratio: float = 1.5
    # Дыра внутри суток: час, в котором платежей меньше 25 % обычного для этого
    # часа, при обычном объёме часа не меньше 20 платежей; тревога — от двух
    # таких часов подряд. Хвостовая проверка ловит только обрез в конце суток.
    hour_gap_min_ratio: float = 0.25
    hour_gap_min_hours: int = 2
    hour_gap_min_expected: int = 20
    # Повторы: доля подозрительных успешных платежей, выше которой нужна проверка.
    duplicates_warn_share: float = 0.005
    # Выше этой доли повторы — уже не единичные сбои шлюза, а массовая двойная
    # загрузка: день недостоверен (С3: в обычный день ≈0,1 %).
    duplicates_fail_share: float = 0.02
    # Суммы выше самой дорогой цены справочника (лишний ноль, ошибочный ввод).
    # fail, если таких платежей больше 2 × обычного числа + 3 или их сумма
    # добавляет к выручке дня больше 1 п. п. сверх обычного.
    amount_outlier_min_count: int = 3
    amount_outlier_revenue_share: float = 0.01
    # Суммы, которых нет в справочнике цен на дату платежа: warn, если их доля
    # выше обычной (медиана базы) больше чем на 2 п. п.
    non_tariff_excess_share: float = 0.02
    # Инварианты других таблиц (сумма покупки < 0, сессия или подписка
    # кончилась раньше начала): в базе такие строки есть всегда (С3), поэтому
    # тревога — только если доля выше обычной больше чем на 1 п. п.
    invariant_excess_share: float = 0.01
    # Каналы привлечения из описания базы; остальные значения — сбой справочника.
    known_channels: tuple = ("organic", "performance", "partner_telecom", "social", "crm", "referral",
                             "без канала")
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
