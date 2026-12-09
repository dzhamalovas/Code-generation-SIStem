"""Проверки качества данных перед расчётом метрик.

Каждая проверка возвращает `CheckResult`: статус, затронутые дни, сообщение и
действие при ошибке. Статусы:

- `pass` — нарушений нет;
- `warn` — метрики считаются, но помечаются и попадают в сводку качества;
- `fail` — затронутые дни недостоверны: метрики за них и за содержащие их
  недели не публикуются как значения, бизнес-правила по ним не запускаются,
  отправляется предупреждение о данных;
- `skipped` — проверку нельзя выполнить по составу среза.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import median

from prime.daydata import KNOWN_STATUSES, Day, Window
from prime.thresholds import AnalyticsConfig

PASS, WARN, FAIL, SKIPPED = "pass", "warn", "fail", "skipped"
PAYMENT_METRICS = ("revenue", "success_payments", "avg_success_payment", "paying_subscriptions",
                   "payments_per_paying_subscription", "failed_share", "refunded_payments",
                   "refunded_amount")


@dataclass
class CheckResult:
    check_id: str
    title: str
    status: str
    message: str
    action: str
    days: list[date] = field(default_factory=list)
    affects: list[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"check_id": self.check_id, "title": self.title, "status": self.status,
                "message": self.message, "action": self.action,
                "days": [d.isoformat() for d in self.days], "affects": list(self.affects),
                "details": self.details}


@dataclass
class DayAssessment:
    """Итог проверок одного дня, используется и для базы правил аномалий."""

    present: bool
    complete: bool | None = None  # None — проверить полноту не удалось
    count_ratio: float | None = None
    tail_ratio: float | None = None
    reasons: list[str] = field(default_factory=list)

    @property
    def reliable(self) -> bool:
        return self.present and self.complete is not False and not self.reasons


def _tail_share(day: Day, tail_hours: int) -> float | None:
    total = sum(day.hourly.values())
    if total <= 0:
        return None
    return sum(v for h, v in day.hourly.items() if h >= 24 - tail_hours) / total


def assess_completeness(window: Window, cfg: AnalyticsConfig) -> dict[date, DayAssessment]:
    """Полнота каждого дня относительно ранее проверенных полных дней.

    Ожидаемый объём — медиана того же дня недели за 4 предыдущие недели;
    если таких дней меньше `completeness_min_history`, используется медиана
    полных дней за предыдущие 14 дней. Неполный день не входит в базу для
    следующих дней, поэтому один сбой не занижает порог.
    """
    result: dict[date, DayAssessment] = {}
    for current in window.all_days:
        day = window.days[current]
        if not day.has_payments:
            result[current] = DayAssessment(present=False, complete=False, reasons=["нет платежей"])
            continue
        assessment = DayAssessment(present=True)
        # Эталон — присутствующие дни, не признанные неполными. Первые дни
        # истории ещё не с чем сравнить (complete = None), но они участвуют
        # как эталон: медиана устойчива к отдельному сбойному дню.
        def usable(d):
            return d in result and result[d].present and result[d].complete is not False

        refs = [current - timedelta(weeks=k) for k in range(1, 5)]
        ref_days = [window.days[d] for d in refs if usable(d)]
        if len(ref_days) < cfg.completeness_min_history:
            prior = [current - timedelta(days=k) for k in range(1, 15)]
            ref_days = [window.days[d] for d in prior if usable(d)]
            if len(ref_days) < 3:
                ref_days = []
        if not ref_days:
            assessment.complete = None
            result[current] = assessment
            continue
        expected = median(d.payment_count for d in ref_days)
        assessment.count_ratio = day.payment_count / expected if expected else None
        tails = [t for t in (_tail_share(d, cfg.completeness_tail_hours) for d in ref_days) if t is not None]
        own_tail = _tail_share(day, cfg.completeness_tail_hours)
        if tails and own_tail is not None and median(tails) > 0:
            assessment.tail_ratio = own_tail / median(tails)
        problems = []
        if assessment.count_ratio is not None and assessment.count_ratio < cfg.completeness_min_ratio:
            problems.append(f"платежей {assessment.count_ratio:.0%} от обычного")
        if assessment.tail_ratio is not None and assessment.tail_ratio < cfg.completeness_min_tail_ratio:
            problems.append(f"последние {cfg.completeness_tail_hours} ч суток: "
                            f"{assessment.tail_ratio:.0%} обычной доли")
        assessment.complete = not problems
        assessment.reasons.extend(problems)
        result[current] = assessment
    return result


def _fmt_days(days: list[date]) -> str:
    return ", ".join(d.isoformat() for d in days)


def check_expected_dates(window: Window) -> CheckResult:
    missing_payments = [d for d in window.window_days if not window.days[d].has_payments]
    has_sources = any(window.days[d].sources for d in window.window_days)
    missing_sources = {}
    if has_sources:
        for source in ("transactions", "service_usage"):
            missing = [d for d in window.window_days if not window.days[d].sources.get(source)]
            if missing:
                missing_sources[source] = [d.isoformat() for d in missing]
    if missing_payments:
        status = FAIL
        message = f"Нет платежей за {_fmt_days(missing_payments)}"
    elif missing_sources:
        status = WARN
        message = "Платежи есть, но нет строк других источников: " + "; ".join(
            f"{k}: {', '.join(v)}" for k, v in missing_sources.items())
    else:
        status = PASS if has_sources else WARN
        message = ("Все 14 ожидаемых дат присутствуют в платежах, транзакциях и сессиях" if has_sources
                   else "Платежи есть за все даты; дневных счётчиков транзакций и сессий в срезе нет")
    affected = sorted(set(missing_payments) | {date.fromisoformat(d) for v in missing_sources.values() for d in v})
    return CheckResult(
        "expected_dates", "Наличие данных за все ожидаемые даты", status, message,
        "Дни без платежей недостоверны: метрики и бизнес-правила по ним не публикуются, "
        "отправляется предупреждение о данных. Пропуск только транзакций или сессий — предупреждение.",
        days=affected, affects=list(PAYMENT_METRICS) + ["ended_subscriptions"] if missing_payments else [],
        details={"missing_payments": [d.isoformat() for d in missing_payments],
                 "missing_other_sources": missing_sources})


def check_completeness(window: Window, assessments: dict[date, DayAssessment], cfg: AnalyticsConfig) -> CheckResult:
    incomplete = [d for d in window.window_days
                  if assessments[d].present and assessments[d].complete is False]
    unknown = [d for d in window.window_days if assessments[d].present and assessments[d].complete is None]
    details = {d.isoformat(): {"count_ratio": _round(assessments[d].count_ratio),
                               "tail_ratio": _round(assessments[d].tail_ratio),
                               "reasons": assessments[d].reasons}
               for d in window.window_days if assessments[d].present}
    if incomplete:
        status = FAIL
        message = "Неполная выгрузка: " + "; ".join(
            f"{d.isoformat()} ({', '.join(assessments[d].reasons)})" for d in incomplete)
    elif unknown:
        status = WARN
        message = f"Недостаточно истории для оценки полноты: {_fmt_days(unknown)}"
    else:
        status = PASS
        message = (f"Объём платежей не ниже {cfg.completeness_min_ratio:.0%} обычного и "
                   f"доля последних {cfg.completeness_tail_hours} ч не ниже "
                   f"{cfg.completeness_min_tail_ratio:.0%} обычной")
    return CheckResult(
        "day_completeness", "Полнота загрузки дня", status, message,
        "Неполный день недостоверен: значения не публикуются, падение не считается бизнес-событием, "
        "отправляется предупреждение о неполных данных.",
        days=incomplete + unknown, affects=list(PAYMENT_METRICS) + ["ended_subscriptions"] if incomplete else [],
        details=details)


def check_key_uniqueness(window: Window) -> CheckResult:
    bad, details = [], {}
    for d in window.window_days:
        day = window.days[d]
        if not day.has_payments:
            continue
        if day.key_count is None:
            continue
        status_dupes = sum(r.count - r.unique_ids for r in day.statuses.values())
        if day.key_count != day.key_unique or status_dupes:
            bad.append(d)
            details[d.isoformat()] = {"rows": day.key_count, "unique_payment_ids": day.key_unique,
                                      "duplicates_within_status": status_dupes}
    checked = any(window.days[d].key_count is not None for d in window.window_days)
    status = FAIL if bad else (PASS if checked else SKIPPED)
    message = (f"Повторяющиеся payment_id за {_fmt_days(bad)}" if bad
               else "payment_id уникальны в каждом дне" if checked else "В срезе нет payments_daily_keys")
    return CheckResult(
        "key_uniqueness", "Уникальность ключей платежей", status, message,
        "Повтор ключа означает двойной счёт: день недостоверен, метрики платежей не публикуются, "
        "отправляется предупреждение о данных.",
        days=bad, affects=list(PAYMENT_METRICS) if bad else [], details=details)


def check_reconciliation(window: Window) -> CheckResult:
    bad, details = [], {}
    checked = False
    for d in window.window_days:
        day = window.days[d]
        if day.key_count is None or day.link_unique is None:
            continue
        checked = True
        by_status = day.payment_count
        if not (by_status == day.key_count == day.link_unique == day.joined_rows):
            bad.append(d)
            details[d.isoformat()] = {"by_status": by_status, "keys": day.key_count,
                                      "after_join_unique": day.link_unique, "after_join_rows": day.joined_rows}
    status = FAIL if bad else (PASS if checked else SKIPPED)
    message = (f"Число платежей не сходится между запросами или соединение размножает строки: {_fmt_days(bad)}"
               if bad else "Количество платежей совпадает по статусам, ключам и после соединения"
               if checked else "В срезе нет данных для сверки")
    return CheckResult(
        "reconciliation", "Сверка количества платежей и отсутствие размножения при соединении", status,
        message, "Расхождение делает день недостоверным: метрики не публикуются, предупреждение о данных.",
        days=bad, affects=list(PAYMENT_METRICS) if bad else [], details=details)


def check_links(window: Window) -> CheckResult:
    bad, details = [], {}
    checked = False
    for d in window.window_days:
        day = window.days[d]
        if day.missing_subscription is None:
            continue
        checked = True
        if day.missing_subscription or day.missing_owner:
            bad.append(d)
            details[d.isoformat()] = {"missing_subscription": day.missing_subscription,
                                      "missing_owner": day.missing_owner}
    status = WARN if bad else (PASS if checked else SKIPPED)
    message = (f"Платежи без подписки или владельца: {_fmt_days(bad)}" if bad
               else "Каждый платёж связан с подпиской и владельцем" if checked else "В срезе нет payment_links")
    return CheckResult(
        "payment_links", "Связи платёж → подписка → владелец", status, message,
        "Выручка считается по платежам и сохраняется, но помечается; разбивки по каналу владельца "
        "недостоверны; предупреждение о данных.",
        days=bad, affects=["channel_breakdown"] if bad else [], details=details)


def check_amounts(window: Window) -> CheckResult:
    fail_days, warn_days, details = [], [], {}
    for d in window.window_days:
        day = window.days[d]
        money = day.status("success").invalid_amounts + day.status("refunded").invalid_amounts
        other = sum(r.invalid_amounts for s, r in day.statuses.items() if s not in ("success", "refunded"))
        if money:
            fail_days.append(d)
        elif other:
            warn_days.append(d)
        if money or other:
            details[d.isoformat()] = {"success_or_refunded": money, "other_statuses": other}
    if fail_days:
        status, message = FAIL, f"Суммы ≤ 0 или пустые у успешных платежей или возвратов: {_fmt_days(fail_days)}"
    elif warn_days:
        status, message = WARN, f"Некорректные суммы только у неуспешных попыток: {_fmt_days(warn_days)}"
    else:
        status, message = PASS, "Все суммы положительны и заполнены"
    return CheckResult(
        "amounts_valid", "Корректность сумм платежей", status, message,
        "Некорректная сумма успешного платежа или возврата делает выручку дня недостоверной; "
        "у неуспешных попыток — предупреждение.",
        days=fail_days + warn_days,
        affects=["revenue", "avg_success_payment", "refunded_amount"] if fail_days else [], details=details)


def check_statuses(window: Window) -> CheckResult:
    unknown: dict[str, list[str]] = {}
    for d in window.window_days:
        for status_name in window.days[d].statuses:
            if status_name not in KNOWN_STATUSES:
                unknown.setdefault(status_name, []).append(d.isoformat())
    days = sorted({date.fromisoformat(x) for v in unknown.values() for x in v})
    status = FAIL if unknown else PASS
    message = (f"Новые статусы платежей: {', '.join(sorted(unknown))}" if unknown
               else "Только известные статусы: success, failed, refunded")
    return CheckResult(
        "known_statuses", "Справочник статусов платежей", status, message,
        "Новый статус нельзя отнести к выручке или ошибкам без решения: дни недостоверны до уточнения правил.",
        days=days, affects=list(PAYMENT_METRICS) if unknown else [], details=unknown)


def check_duplicates(window: Window, cfg: AnalyticsConfig) -> CheckResult:
    flagged, details = [], {}
    checked = False
    for d in window.window_days:
        day = window.days[d]
        success = day.status("success").count
        if day.possible_duplicates is None:
            continue
        checked = True
        share = day.possible_duplicates / success if success else None
        details[d.isoformat()] = {"possible_duplicates": day.possible_duplicates, "share": _round(share)}
        if share is not None and share > cfg.duplicates_warn_share:
            flagged.append(d)
    status = WARN if flagged else (PASS if checked else SKIPPED)
    total = sum(v["possible_duplicates"] for v in details.values())
    message = (f"Доля возможных повторных списаний выше {cfg.duplicates_warn_share:.1%}: {_fmt_days(flagged)}"
               if flagged else f"Возможных повторов за 14 дней: {total}; доля в пределах нормы"
               if checked else "В срезе нет possible_duplicates")
    return CheckResult(
        "possible_duplicates", "Возможные повторные списания", status, message,
        "Платежи не исключаются из выручки автоматически: метрики помечаются, отправляется "
        "предупреждение с числом подозрительных операций для ручной проверки.",
        days=flagged, affects=["revenue"] if flagged else [], details=details)


def check_weekly_keys(window: Window) -> CheckResult:
    problems = {}
    for name, period in (("previous", window.previous_week), ("current", window.current_week)):
        value = window.weekly_paying.get(name)
        daily = [window.days[d].paying_subscriptions for d in period]
        has_success = any(window.days[d].status("success").count for d in period)
        if value is None:
            if has_success:
                problems[name] = "нет недельного числа платящих подписок"
            continue
        known = [x for x in daily if x is not None]
        if known and (value < max(known) or value > sum(known)):
            problems[name] = f"{value} вне границ [{max(known)}, {sum(known)}]"
    status = FAIL if problems else PASS
    return CheckResult(
        "weekly_distinct", "Согласованность недельных уникальных подписок", status,
        "; ".join(f"{k}: {v}" for k, v in problems.items()) if problems
        else "Недельные уникальные подписки не меньше дневного максимума и не больше суммы дней",
        "Недельные платящие подписки и факторный анализ не рассчитываются.",
        affects=["paying_subscriptions", "factor_analysis"] if problems else [], details=problems)


def check_external(snapshot: dict) -> CheckResult:
    cbr = (snapshot.get("external") or {}).get("status", "missing")
    weather = (snapshot.get("weather") or {}).get("status", "missing")
    calendar = (snapshot.get("calendar") or {}).get("status", "missing")
    status = PASS if cbr == "ok" else WARN
    return CheckResult(
        "external_sources", "Внешние источники", status,
        f"ЦБ: {cbr}; Open-Meteo: {weather}; календарь: {calendar}",
        "Отчёт формируется без внешних данных с пометкой об их недоступности; бизнес-метрики не затрагиваются.",
        details={"cbr": cbr, "weather": weather, "calendar": calendar})


def run_checks(snapshot: dict, window: Window, cfg: AnalyticsConfig):
    """Все проверки и итоговая достоверность каждого дня окна."""
    assessments = assess_completeness(window, cfg)
    checks = [
        check_expected_dates(window),
        check_completeness(window, assessments, cfg),
        check_key_uniqueness(window),
        check_reconciliation(window),
        check_links(window),
        check_amounts(window),
        check_statuses(window),
        check_duplicates(window, cfg),
        check_weekly_keys(window),
        check_external(snapshot),
    ]
    unreliable: dict[date, list[str]] = {}
    for check in checks:
        if check.status == FAIL:
            for d in check.days:
                if check.check_id == "day_completeness" and assessments[d].complete is None:
                    continue
                unreliable.setdefault(d, []).append(check.check_id)
    # Дни базы (за пределами окна) — только по наличию и полноте.
    for d in window.baseline_days:
        if not assessments[d].present or assessments[d].complete is False:
            unreliable.setdefault(d, []).append("baseline_completeness")
    return checks, assessments, unreliable


def _round(value, digits: int = 4):
    return None if value is None else round(value, digits)
