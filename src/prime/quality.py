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
from decimal import Decimal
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


def _hour_gap(day: Day, ref_days: list[Day], cfg: AnalyticsConfig) -> list[int] | None:
    """Самая длинная серия часов с объёмом ниже доли обычного для этого часа.

    Ловит дыру внутри суток (выгрузка прервалась и продолжилась), которую не
    видят ни общий объём (потеряно меньше 30 %), ни доля последних часов.
    """
    if not day.hourly or not ref_days or not any(d.hourly for d in ref_days):
        return None
    longest: list[int] = []
    current: list[int] = []
    for hour in range(24):
        expected = median(d.hourly.get(hour, 0) for d in ref_days if d.hourly)
        low = expected >= cfg.hour_gap_min_expected and day.hourly.get(hour, 0) < cfg.hour_gap_min_ratio * expected
        current = current + [hour] if low else []
        if len(current) > len(longest):
            longest = current
    return longest if len(longest) >= cfg.hour_gap_min_hours else None


def _reference(window: Window, current: date, getter, days: int = 28) -> list[float]:
    """Значения показателя за дни до current (база + окно), где он известен."""
    out = []
    for k in range(1, days + 1):
        d = current - timedelta(days=k)
        if d in window.days:
            value = getter(window.days[d])
            if value is not None:
                out.append(value)
    return out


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
        if assessment.count_ratio is not None and assessment.count_ratio > cfg.completeness_max_ratio:
            problems.append(f"платежей {assessment.count_ratio:.0%} от обычного — возможна повторная загрузка")
        gap = _hour_gap(day, ref_days, cfg)
        if gap:
            problems.append(f"провал платежей в {gap[0]:02d}:00–{gap[-1] + 1:02d}:00 UTC")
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
        message = "Неполная или аномальная выгрузка: " + "; ".join(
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
        "Неполный день (или день с объёмом выше 150 % обычного — признак двойной загрузки) недостоверен: "
        "значения не публикуются, падение или рост не считаются бизнес-событием, отправляется "
        "предупреждение о данных.",
        days=incomplete + unknown, affects=list(PAYMENT_METRICS) + ["ended_subscriptions"] if incomplete else [],
        details=details)


def check_key_uniqueness(window: Window) -> CheckResult:
    bad, details = [], {}
    for d in window.window_days:
        day = window.days[d]
        if not day.has_payments:
            continue
        status_dupes = sum(r.count - r.unique_ids for r in day.statuses.values())
        if (day.key_count is not None and day.key_count != day.key_unique) or status_dupes or day.key_conflicts:
            bad.append(d)
            details[d.isoformat()] = {"rows": day.key_count, "unique_payment_ids": day.key_unique,
                                      "duplicates_within_status": status_dupes, "conflicting_pairs": day.key_conflicts}
    checked = any(window.days[d].key_count is not None or window.days[d].key_conflicts is not None
                  for d in window.window_days)
    status = FAIL if bad else (PASS if checked else SKIPPED)
    message = (f"Повторяющиеся payment_id за {_fmt_days(bad)}" if bad
               else "payment_id уникальны в днях и между днями загруженного периода"
               if all(window.days[d].key_conflicts is not None for d in window.window_days)
               else "payment_id уникальны в каждом дне; в старом срезе нет проверки между днями"
               if checked else "В срезе нет payments_daily_keys")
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
        status, message = FAIL, f"Суммы ≤ 0, пустые или неконечные у успешных платежей или возвратов: {_fmt_days(fail_days)}"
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
    """Повторные списания (С3): единичные — warn, массовые — fail."""
    warn_days, fail_days, details = [], [], {}
    checked = False
    for d in window.window_days:
        day = window.days[d]
        success = day.status("success").count
        if day.possible_duplicates is None:
            continue
        checked = True
        share = day.possible_duplicates / success if success else None
        details[d.isoformat()] = {"possible_duplicates": day.possible_duplicates, "share": _round(share),
                                  "amount": None if day.duplicate_amount is None else str(day.duplicate_amount)}
        if share is not None and share > cfg.duplicates_fail_share:
            fail_days.append(d)
        elif share is not None and share > cfg.duplicates_warn_share:
            warn_days.append(d)
    total = sum(v["possible_duplicates"] for v in details.values())

    def describe(days):
        parts = []
        for d in days:
            v = details[d.isoformat()]
            money = f", {v['amount']} ₽" if v["amount"] is not None else ""
            parts.append(f"{d.isoformat()} ({v['possible_duplicates']} шт., {v['share']:.1%}{money})")
        return ", ".join(parts)

    if fail_days:
        status = FAIL
        message = (f"Массовые повторные списания (доля выше {cfg.duplicates_fail_share:.0%}): "
                   f"{describe(fail_days)}")
        if warn_days:
            message += f"; выше {cfg.duplicates_warn_share:.1%}: {describe(warn_days)}"
    elif warn_days:
        status = WARN
        message = f"Доля возможных повторных списаний выше {cfg.duplicates_warn_share:.1%}: {describe(warn_days)}"
    else:
        status = PASS if checked else SKIPPED
        message = (f"Возможных повторов за 14 дней: {total}; доля в пределах нормы" if checked
                   else "В срезе нет possible_duplicates")
    return CheckResult(
        "possible_duplicates", "Возможные повторные списания", status, message,
        f"До {cfg.duplicates_fail_share:.0%} платежи не исключаются из выручки: метрики помечаются, "
        "отправляется предупреждение с числом и суммой подозрительных списаний для ручной проверки. "
        f"Выше {cfg.duplicates_fail_share:.0%} — массовая двойная загрузка: день недостоверен, "
        "рост выручки не считается бизнес-событием.",
        days=fail_days + warn_days,
        affects=(list(PAYMENT_METRICS) if fail_days else ["revenue", "success_payments", "avg_success_payment",
                                                           "payments_per_paying_subscription"] if warn_days else []),
        details=details)


def _excess(share: float, reference: list[float], margin: float) -> tuple[bool, float]:
    """Доля выше обычной (медианы базы) больше чем на margin."""
    usual = median(reference) if reference else 0.0
    return share > usual + margin, usual


def check_amount_plausibility(window: Window, cfg: AnalyticsConfig) -> CheckResult:
    """Выбросы сумм и суммы не по справочнику цен (С3, С4).

    `amounts_valid` ловит только суммы ≤ 0. Лишний ноль (2 750 вместо 275) или
    одна ошибочная сумма в миллион проходят её и выглядят как рост выручки —
    это ошибка данных, а не бизнес-событие.
    """
    fail_days, warn_days, details = [], [], {}
    checked = False
    for d in window.window_days:
        day = window.days[d]
        if not day.amounts_checked:
            continue
        checked = True
        revenue = day.status("success").amount
        above_amount = day.above_max_fee_amount or Decimal(0)
        above_share = float(above_amount / revenue) if revenue else 0.0
        ref_counts = _reference(window, d, lambda x: x.above_max_fee)
        ref_shares = _reference(window, d, lambda x: (float((x.above_max_fee_amount or 0) / x.status("success").amount)
                                                      if x.above_max_fee is not None and x.status("success").amount
                                                      else None))
        usual_count = median(ref_counts) if ref_counts else 0
        too_many = day.above_max_fee > 2 * usual_count + cfg.amount_outlier_min_count
        too_much, usual_share = _excess(above_share, ref_shares, cfg.amount_outlier_revenue_share)
        non_tariff = day.non_tariff_amounts / day.amounts_checked
        non_tariff_high, usual_non_tariff = _excess(
            non_tariff, _reference(window, d, lambda x: x.non_tariff_amounts / x.amounts_checked
                                   if x.amounts_checked else None), cfg.non_tariff_excess_share)
        info = {"above_max_fee": day.above_max_fee, "above_max_fee_amount": str(above_amount),
                "usual_above_max_fee": usual_count, "max_amount": None if day.max_amount is None else str(day.max_amount),
                "max_fee": None if day.max_fee is None else str(day.max_fee),
                "non_tariff_share": _round(non_tariff), "usual_non_tariff_share": _round(usual_non_tariff)}
        if too_many or too_much:
            fail_days.append(d)
            details[d.isoformat()] = info
        elif non_tariff_high:
            warn_days.append(d)
            details[d.isoformat()] = info
    overlaps = window.tariff_overlaps
    note = (f" Справочник цен: {overlaps} пересекающихся пар интервалов — на проверку не влияет "
            "(цена ищется через EXISTS, строки не размножаются), но соединять платежи с ценой JOIN-ом нельзя."
            if overlaps else "")
    if fail_days:
        status = FAIL
        message = "Выбросы сумм: " + "; ".join(
            f"{d.isoformat()} — {details[d.isoformat()]['above_max_fee']} платежей дороже самого дорогого тарифа "
            f"({details[d.isoformat()]['max_fee']} ₽) на {details[d.isoformat()]['above_max_fee_amount']} ₽, "
            f"максимум {details[d.isoformat()]['max_amount']} ₽" for d in fail_days)
    elif warn_days:
        status = WARN
        message = "Суммы не по справочнику цен выше обычного: " + "; ".join(
            f"{d.isoformat()} — {details[d.isoformat()]['non_tariff_share']:.1%} "
            f"при обычных {details[d.isoformat()]['usual_non_tariff_share']:.1%}" for d in warn_days)
    else:
        status = PASS if checked else SKIPPED
        message = ("Суммы успешных платежей не выше цен справочника; доля сумм не по прейскуранту обычная"
                   if checked else "В срезе нет payment_amounts")
    return CheckResult(
        "amounts_plausible", "Выбросы сумм и соответствие справочнику цен", status, message + note,
        "Платежи дороже самого дорогого тарифа (лишний ноль, ошибочный ввод) делают выручку дня "
        "недостоверной: fail, предупреждение о данных вместо «роста выручки». Рост доли сумм не по "
        "прейскуранту — warn: проверить справочник цен и списания.",
        days=fail_days + warn_days,
        affects=(["revenue", "avg_success_payment"] + (["factor_analysis"] if fail_days else [])
                 if fail_days or warn_days else []),
        details={"days": details, "tariff_overlaps": overlaps})


def check_ended_integrity(window: Window, cfg: AnalyticsConfig) -> CheckResult:
    """Завершения подписок: нет размножения при соединении с clients и перевёрнутых интервалов."""
    fail_days, warn_days, details = [], [], {}
    checked = False
    for d in window.window_days:
        day = window.days[d]
        if day.ended_joined is None:
            continue
        checked = True
        if day.ended_joined != day.ended_unique or day.ended_joined != day.ended_total:
            fail_days.append(d)
            details[d.isoformat()] = {"after_join": day.ended_joined, "unique": day.ended_unique,
                                      "by_channel": day.ended_total}
            continue
        if day.ended_joined:
            share = day.ended_reversed / day.ended_joined
            high, usual = _excess(share, _reference(
                window, d, lambda x: x.ended_reversed / x.ended_joined if x.ended_joined else None),
                cfg.invariant_excess_share)
            if high:
                warn_days.append(d)
                details[d.isoformat()] = {"reversed": day.ended_reversed, "share": _round(share),
                                          "usual_share": _round(usual)}
    if fail_days:
        status = FAIL
        message = "Завершения размножаются или не сходятся: " + "; ".join(
            f"{d.isoformat()} (после соединения {details[d.isoformat()]['after_join']}, "
            f"уникальных {details[d.isoformat()]['unique']})" for d in fail_days)
    elif warn_days:
        status = WARN
        message = "Подписки, завершённые раньше начала, выше обычного: " + ", ".join(
            f"{d.isoformat()} ({details[d.isoformat()]['reversed']} шт.)" for d in warn_days)
    else:
        status = PASS if checked else SKIPPED
        message = ("Каждая завершённая подписка учтена один раз; доля перевёрнутых интервалов обычная"
                   if checked else "В срезе нет ended_keys")
    return CheckResult(
        "ended_integrity", "Ключи и интервалы завершённых подписок", status, message,
        "Дубль подписки или размножение при соединении с clients раздувают завершения (ложный "
        "«массовый отток»): fail, день недостоверен. Рост перевёрнутых интервалов — warn.",
        days=fail_days + warn_days,
        affects=["ended_subscriptions", "ended_by_channel"] if fail_days or warn_days else [],
        details=details)


def check_channels(window: Window, cfg: AnalyticsConfig) -> CheckResult:
    """Значения канала привлечения из справочника (пропуск — отдельная категория, С3)."""
    known = set(cfg.known_channels)
    unknown: dict[str, list[str]] = {}
    for d in window.window_days:
        for channel in window.days[d].ended_by_channel:
            if channel not in known:
                unknown.setdefault(channel, []).append(d.isoformat())
    days = sorted({date.fromisoformat(x) for v in unknown.values() for x in v})
    status = WARN if unknown else PASS
    message = (f"Каналы не из справочника: {', '.join(sorted(unknown))}" if unknown
               else "Все каналы завершений известны; пропуск канала — категория «без канала»")
    return CheckResult(
        "known_channels", "Справочник каналов привлечения", status, message,
        "Канал нормализуется в SQL (регистр, пробелы, пустая строка → «без канала»). Новый канал — warn: "
        "разбивка завершений по каналам помечается, итог не меняется.",
        days=days, affects=["ended_by_channel"] if unknown else [], details=unknown)


def source_volume_issues(counts: dict[date, int], targets: list[date], cfg: AnalyticsConfig) -> tuple[dict, list]:
    """Общие правила полноты источника: тот же день недели, затем предыдущие 14 дней."""
    issues, unknown = {}, []
    for day in targets:
        count = counts.get(day, 0)
        if not count:
            issues[day] = "нет строк источника"
            continue
        reference = [counts[d] for d in (day - timedelta(weeks=k) for k in range(1, 5)) if counts.get(d)]
        if len(reference) < cfg.completeness_min_history:
            reference = [counts[d] for d in (day - timedelta(days=k) for k in range(1, 15)) if counts.get(d)]
        if len(reference) < cfg.completeness_min_history:
            unknown.append(day)
            continue
        ratio_ = count / median(reference)
        if ratio_ < cfg.completeness_min_ratio or ratio_ > cfg.completeness_max_ratio:
            issues[day] = f"{ratio_:.0%} от обычного объёма"
    return issues, unknown


def check_other_sources(window: Window, cfg: AnalyticsConfig) -> CheckResult:
    """Полнота и инварианты транзакций и сессий (С3; 30.08 — нет транзакций и сессий)."""
    problems: dict[str, list[str]] = {}
    days_hit: set[date] = set()
    checked = False
    titles = {"transactions": "транзакций", "service_usage": "сессий"}
    invariants = {"transactions": "покупок с суммой < 0", "service_usage": "сессий, кончившихся до начала"}
    by_source = {source: {} for source in titles}
    volumes = {source: source_volume_issues(
        {d: window.days[d].sources.get(source, 0) for d in window.all_days},
        [d for d in window.window_days if window.days[d].sources.get(source)], cfg)[0] for source in titles}
    for d in window.window_days:
        day = window.days[d]
        for source in ("transactions", "service_usage"):
            count = day.sources.get(source)
            if not count:
                continue  # отсутствие источника — check_expected_dates
            checked = True
            if d in volumes[source]:
                message = f"{titles[source]} {volumes[source][d]}"
                problems.setdefault(d.isoformat(), []).append(message)
                by_source[source].setdefault(d.isoformat(), []).append(message)
                days_hit.add(d)
            invalid = day.source_invalid.get(source)
            if invalid is not None:
                high, usual = _excess(invalid / count, _reference(
                    window, d, lambda x: x.source_invalid[source] / x.sources[source]
                    if x.sources.get(source) and source in x.source_invalid else None),
                    cfg.invariant_excess_share)
                if high:
                    message = f"{invariants[source]}: {invalid / count:.1%} при обычных {usual:.1%}"
                    problems.setdefault(d.isoformat(), []).append(message)
                    by_source[source].setdefault(d.isoformat(), []).append(message)
                    days_hit.add(d)
    status = WARN if problems else (PASS if checked else SKIPPED)
    message = ("; ".join(f"{d}: {', '.join(v)}" for d, v in sorted(problems.items())) if problems
               else "Объём транзакций и сессий обычный, доля нарушений инвариантов обычная" if checked
               else "В срезе нет дневных счётчиков транзакций и сессий")
    return CheckResult(
        "other_sources", "Полнота и инварианты транзакций и сессий", status, message,
        "Метрики подписки от этих таблиц не зависят: warn и предупреждение о данных — выгрузка "
        "транзакций или сессий неполная либо в ней всплеск некорректных строк.",
        days=sorted(days_hit), details={**problems, "by_source": by_source} if problems else {})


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


EXTERNAL_SOURCE_NAMES = {"weather": "Open-Meteo", "calendar": "Производственный календарь"}
EXTERNAL_STATUS_LABELS = {"ok": "данные получены", "not_requested": "данные не запрашивались"}


def context_check(weather: str | None, calendar: str | None) -> CheckResult:
    details = {"weather": weather or "missing", "calendar": calendar or "missing"}
    message = ". ".join(f"{EXTERNAL_SOURCE_NAMES[key]} — {EXTERNAL_STATUS_LABELS.get(value, 'данные недоступны')}"
                        for key, value in details.items())
    if all(value == "not_requested" for value in details.values()):
        status = SKIPPED
    else:
        status = PASS if all(value == "ok" for value in details.values()) else WARN
    return CheckResult(
        "external_sources", "Погода и производственный календарь", status, message,
        "Источники служат справочным контекстом. Бизнес-метрики рассчитываются по данным ПРАЙМ.",
        details=details,
    )


def check_external(snapshot: dict) -> CheckResult:
    return context_check((snapshot.get("weather") or {}).get("status"),
                         (snapshot.get("calendar") or {}).get("status"))


def report_view(result: dict) -> dict:
    """Убрать устаревшие поля при чтении сохранённых отчётов."""
    sources = result["external_context"]
    if "cbr" not in sources:
        return result

    external_check = context_check(sources.get("weather_status"), sources.get("calendar_status"))
    checks = [external_check.as_dict() if entry["check_id"] == "external_sources" else entry
              for entry in result["checks"]]
    status = result["data_status"]
    if status != "unreliable":
        status = "warning" if any(entry["status"] == WARN for entry in checks) else "ok"
    return {**result, "data_status": status, "checks": checks,
            "external_context": {key: value for key, value in sources.items() if key != "cbr"}}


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
        check_amount_plausibility(window, cfg),
        check_ended_integrity(window, cfg),
        check_channels(window, cfg),
        check_other_sources(window, cfg),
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
    # Дни базы также нельзя использовать с битыми суммами или повторными ключами.
    for d in window.baseline_days:
        if not assessments[d].present or assessments[d].complete is False:
            unreliable.setdefault(d, []).append("baseline_completeness")
        if window.days[d].status("success").invalid_amounts or window.days[d].status("refunded").invalid_amounts:
            unreliable.setdefault(d, []).append("baseline_amounts")
        if window.days[d].key_conflicts:
            unreliable.setdefault(d, []).append("baseline_keys")
    return checks, assessments, unreliable


def _round(value, digits: int = 4):
    return None if value is None else round(value, digits)
