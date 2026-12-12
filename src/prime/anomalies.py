"""Правила аномалий: сначала данные, потом бизнес.

Бизнес-правила оценивают последний полный день отчёта (D − 1) относительно
устойчивой базы: медианы и медианного абсолютного отклонения (MAD) по
достоверным дням за 28 предыдущих дней. σ̂ = 1,4826 · MAD — оценка
стандартного отклонения, устойчивая к самим выбросам. Каждое правило требует и
статистической значимости (k · σ̂), и практической величины (относительный или
абсолютный минимум), чтобы при маленьком MAD не тревожить из-за мелочей.

Если последний день недостоверен, бизнес-правила не запускаются: вместо
«падения выручки» формируется предупреждение о данных.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import median

from prime.daydata import Window
from prime.metrics import rub
from prime.quality import FAIL, WARN, CheckResult
from prime.thresholds import AnalyticsConfig

MAD_SCALE = 1.4826
DATA_ALERT_CHECKS_WARN = {"possible_duplicates", "payment_links", "expected_dates", "amounts_plausible",
                          "ended_integrity", "known_channels", "other_sources"}


@dataclass
class Evaluation:
    key: str
    kind: str  # data_quality | business
    rule: str
    triggered: bool
    evaluable: bool
    severity: str = "info"
    title: str = ""
    message: str = ""
    what_to_check: str = ""
    details: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"key": self.key, "kind": self.kind, "rule": self.rule, "triggered": self.triggered,
                "evaluable": self.evaluable, "severity": self.severity, "title": self.title,
                "message": self.message, "what_to_check": self.what_to_check, "details": self.details}


def robust_baseline(values: list[float]) -> tuple[float, float]:
    med = median(values)
    mad = median(abs(v - med) for v in values)
    return med, MAD_SCALE * mad


def _series(window: Window, unreliable: dict, getter, cfg: AnalyticsConfig) -> dict[date, float]:
    target = window.target_day
    days = [target - timedelta(days=k) for k in range(1, cfg.baseline_days + 1)]
    out = {}
    for d in days:
        if d in window.days and d not in unreliable:
            value = getter(window.days[d])
            if value is not None:
                out[d] = float(value)
    return out


def _skip(key: str, rule: str, title: str, reason: str) -> Evaluation:
    return Evaluation(key, "business", rule, triggered=False, evaluable=False, title=title,
                      message=reason)


def rule_ended_spike(window: Window, unreliable: dict, cfg: AnalyticsConfig) -> Evaluation:
    key, title = "business:ended_spike", "Резкий рост завершений подписок"
    history = _series(window, unreliable, lambda d: d.ended_total, cfg)
    if len(history) < cfg.min_baseline_days:
        return _skip(key, "ended_spike", title, f"мало достоверной истории: {len(history)} дн.")
    day = window.days[window.target_day]
    value = day.ended_total
    med, sigma = robust_baseline(list(history.values()))
    threshold = max(med + cfg.ended_k * sigma, cfg.ended_min_ratio * med)
    triggered = value > threshold and value > 0
    channels = []
    if triggered:
        hist_days = [window.days[d] for d in history]
        names = set(day.ended_by_channel) | {c for d in hist_days for c in d.ended_by_channel}
        excess_total = value - med
        for name in names:
            base = median(d.ended_by_channel.get(name, 0) for d in hist_days)
            excess = day.ended_by_channel.get(name, 0) - base
            if excess > 0:
                channels.append({"channel": name, "value": day.ended_by_channel.get(name, 0),
                                 "baseline_median": base, "excess": excess,
                                 "share_of_excess": round(excess / excess_total, 4) if excess_total else None})
        channels.sort(key=lambda c: -c["excess"])
    top = channels[0] if channels else None
    message = (f"{window.target_day.isoformat()}: завершено {value} подписок при обычных ~{med:.0f} "
               f"(порог {threshold:.0f})")
    if top:
        message += (f"; основной вклад — канал «{top['channel']}»: {top['value']} "
                    f"({top['share_of_excess']:.0%} прироста)")
    return Evaluation(
        key, "business", "ended_spike", triggered, True, "high" if triggered else "info", title, message,
        "Проверить кампании и расторжения по указанному каналу, партнёрские договоры, массовые "
        "технические отключения. Завершения считаются по ended_at и не равны заявкам на отмену.",
        {"value": value, "median": med, "sigma": round(sigma, 2), "threshold": round(threshold, 2),
         "baseline_days": len(history), "channels": channels[:5]})


def rule_revenue_deviation(window: Window, unreliable: dict, cfg: AnalyticsConfig) -> list[Evaluation]:
    title = "Необычное изменение суммы успешных платежей за день"
    history = _series(window, unreliable, lambda d: d.status("success").amount, cfg)
    if len(history) < cfg.min_baseline_days:
        reason = f"мало достоверной истории: {len(history)} дн."
        return [_skip("business:revenue_up", "revenue_deviation", title, reason),
                _skip("business:revenue_down", "revenue_deviation", title, reason)]
    target = window.target_day
    day = window.days[target]
    value = float(day.status("success").amount)
    same_weekday = [history[d] for d in (target - timedelta(weeks=k) for k in range(1, 5)) if d in history]
    expected = median(same_weekday) if len(same_weekday) >= 3 else median(history.values())
    _, sigma = robust_baseline(list(history.values()))
    deviation = value - expected
    rel = deviation / expected if expected else None
    significant = rel is not None and abs(deviation) > cfg.revenue_k * sigma and abs(rel) >= cfg.revenue_min_rel

    # Диагностика: что изменилось — число платежей или средний платёж.
    counts = _series(window, unreliable, lambda d: d.status("success").count, cfg)
    avgs = _series(window, unreliable, lambda d: (d.status("success").amount / d.status("success").count)
                   if d.status("success").count else None, cfg)
    count = day.status("success").count
    count_rel = count / median(counts.values()) - 1 if counts and median(counts.values()) else None
    avg_rel = ((value / count) / median(avgs.values()) - 1) if count and avgs and median(avgs.values()) else None
    driver = None
    if count_rel is not None and avg_rel is not None:
        driver = "средний платёж" if abs(avg_rel) > abs(count_rel) else "число успешных платежей"
    details = {"value": round(value, 2), "expected": round(expected, 2), "sigma": round(sigma, 2),
               "relative_change": None if rel is None else round(rel, 4),
               "success_count_change": None if count_rel is None else round(count_rel, 4),
               "avg_payment_change": None if avg_rel is None else round(avg_rel, 4),
               "main_driver": driver, "baseline_days": len(history),
               "expected_basis": "тот же день недели, 4 недели" if len(same_weekday) >= 3 else "28 дней"}
    hint = ("Рост среднего платежа при стабильном числе платежей указывает на изменение цен или "
            "структуры тарифов; падение числа платежей — на проблемы с оплатой или сокращение базы.")
    results = []
    for direction, sign in (("up", 1), ("down", -1)):
        triggered = significant and deviation * sign > 0
        word = "выше" if direction == "up" else "ниже"
        message = (f"{target.isoformat()}: успешные платежи на {rub(value)}, "
                   f"{word} ожидаемых {rub(expected)} на {abs(rel or 0):.1%}")
        if driver and triggered:
            message += f"; основной фактор — {driver} (средний платёж {avg_rel:+.1%}, число {count_rel:+.1%})"
        results.append(Evaluation(f"business:revenue_{direction}", "business", "revenue_deviation", triggered,
                                  True, "medium" if triggered else "info", title, message, hint, details))
    return results


def rule_failed_share(window: Window, unreliable: dict, cfg: AnalyticsConfig) -> Evaluation:
    key, title = "business:failed_share_up", "Рост доли неуспешных платежей"

    def share(d):
        return d.status("failed").count / d.payment_count if d.payment_count else None

    history = _series(window, unreliable, share, cfg)
    if len(history) < cfg.min_baseline_days:
        return _skip(key, "failed_share", title, f"мало достоверной истории: {len(history)} дн.")
    value = share(window.days[window.target_day])
    if value is None:
        return _skip(key, "failed_share", title, "нулевой знаменатель")
    med, sigma = robust_baseline(list(history.values()))
    threshold = max(med + cfg.failed_k * sigma, med + cfg.failed_min_abs)
    triggered = value > threshold
    return Evaluation(
        key, "business", "failed_share", triggered, True, "high" if triggered else "info", title,
        f"{window.target_day.isoformat()}: доля неуспешных платежей {value:.2%} при обычной {med:.2%} "
        f"(порог {threshold:.2%})",
        "Проверить платёжного провайдера, способы оплаты и ошибки списаний за день.",
        {"value": round(value, 6), "median": round(med, 6), "sigma": round(sigma, 6),
         "threshold": round(threshold, 6), "baseline_days": len(history)})


def _runs(days: list[date]) -> list[list[date]]:
    runs: list[list[date]] = []
    for d in sorted(set(days)):
        if runs and d - runs[-1][-1] == timedelta(days=1):
            runs[-1].append(d)
        else:
            runs.append([d])
    return runs


def data_quality_alerts(checks: list[CheckResult]) -> list[Evaluation]:
    """Одно предупреждение на непрерывную серию проблемных дней (а не на каждую проверку)."""
    by_day: dict[date, list[CheckResult]] = {}
    dayless = []
    for check in checks:
        relevant = check.status == FAIL or (check.status == WARN and check.check_id in DATA_ALERT_CHECKS_WARN)
        if not relevant:
            continue
        if check.days:
            for d in check.days:
                by_day.setdefault(d, []).append(check)
        else:
            dayless.append(check)
    alerts = []
    for run in _runs(list(by_day)):
        involved = {c.check_id: c for d in run for c in by_day[d]}
        severity = "high" if any(c.status == FAIL for c in involved.values()) else "medium"
        period = run[0].isoformat() if len(run) == 1 else f"{run[0].isoformat()} — {run[-1].isoformat()}"
        title = "Данные недостоверны" if severity == "high" else "Предупреждение о качестве данных"
        alerts.append(Evaluation(
            f"data:{run[0].isoformat()}", "data_quality", "data_quality", True, True, severity, title,
            f"{period}: " + "; ".join(c.message for c in involved.values()),
            "; ".join(dict.fromkeys(c.action for c in involved.values())),
            {"days": [d.isoformat() for d in run], "checks": sorted(involved)}))
    for check in dayless:
        alerts.append(Evaluation(
            f"data:{check.check_id}", "data_quality", "data_quality", True, True,
            "high" if check.status == FAIL else "medium", check.title, check.message, check.action,
            {"checks": [check.check_id]}))
    return alerts


def evaluate(window: Window, checks: list[CheckResult], unreliable: dict, cfg: AnalyticsConfig) -> list[Evaluation]:
    evaluations = data_quality_alerts(checks)
    business = [rule_ended_spike(window, unreliable, cfg), *rule_revenue_deviation(window, unreliable, cfg),
                rule_failed_share(window, unreliable, cfg)]
    if window.target_day in unreliable:
        reason = ("последний день недостоверен (" + ", ".join(unreliable[window.target_day]) +
                  "): бизнес-правила не запускаются")
        business = [Evaluation(b.key, "business", b.rule, False, False, "info", b.title, reason)
                    for b in business]
    return evaluations + business
