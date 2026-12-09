"""Факторный анализ изменения выручки между двумя неделями.

Модель (тема 06, С6):

    Выручка = Платящие подписки × Успешных платежей на подписку × Средний успешный платёж
    R = P × F × A,  F = S / P,  A = R / S

Изменение раскладывается методом цепных подстановок в порядке P → F → A:

    ΔP = (P1 − P0) · F0 · A0
    ΔF =  P1 · (F1 − F0) · A0
    ΔA =  P1 · F1 · (A1 − A0)

Расчёт ведётся в `Fraction`, поэтому ΔP + ΔF + ΔA = R1 − R0 точно; после
округления до копеек остаток проверяется отдельно. Порядок подстановки влияет
на распределение вкладов, поэтому для контроля выводится и симметричный
логарифмический метод (не зависит от порядка); вывод «главный фактор»
делается, только если оба метода согласны.
"""

from __future__ import annotations

import math
from decimal import Decimal
from fractions import Fraction

from prime.metrics import money

FACTORS = (
    ("paying_subscriptions", "Платящие подписки"),
    ("payments_per_subscription", "Платежей на подписку"),
    ("avg_payment", "Средний платёж"),
)


def _f(value) -> Fraction:
    return Fraction(Decimal(str(value)))


def decompose(prev: dict, curr: dict) -> dict:
    """prev/curr: {'revenue', 'success_payments', 'paying_subscriptions'} — наблюдения недель."""
    r0, r1 = _f(prev["revenue"]), _f(curr["revenue"])
    s0, s1 = Fraction(prev["success_payments"]), Fraction(curr["success_payments"])
    p0, p1 = Fraction(prev["paying_subscriptions"]), Fraction(curr["paying_subscriptions"])
    if min(s0, s1, p0, p1) <= 0:
        raise ZeroDivisionError("Нулевой знаменатель в факторной модели")
    f0, f1 = s0 / p0, s1 / p1
    a0, a1 = r0 / s0, r1 / s1
    chain = {
        "paying_subscriptions": (p1 - p0) * f0 * a0,
        "payments_per_subscription": p1 * (f1 - f0) * a0,
        "avg_payment": p1 * f1 * (a1 - a0),
    }
    delta = r1 - r0
    residual = sum(chain.values()) - delta  # точно 0 в Fraction
    log_contrib = None
    if r0 > 0 and r1 > 0 and r0 != r1:
        weight = (float(r1) - float(r0)) / math.log(float(r1) / float(r0))
        log_contrib = {
            "paying_subscriptions": weight * math.log(float(p1 / p0)),
            "payments_per_subscription": weight * math.log(float(f1 / f0)),
            "avg_payment": weight * math.log(float(a1 / a0)),
        }
    rounded = {k: Decimal(money(v)) for k, v in chain.items()}
    delta_rounded = Decimal(money(delta))
    rounding_residual = delta_rounded - sum(rounded.values())
    main = max(chain, key=lambda k: abs(chain[k])) if delta else None
    agree = log_contrib is None or main is None or max(log_contrib, key=lambda k: abs(log_contrib[k])) == main
    return {
        "method": "chain_substitution",
        "order": [k for k, _ in FACTORS],
        "previous": {"revenue": money(r0), "paying_subscriptions": int(p0),
                     "payments_per_subscription": round(float(f0), 6), "avg_payment": money(a0)},
        "current": {"revenue": money(r1), "paying_subscriptions": int(p1),
                    "payments_per_subscription": round(float(f1), 6), "avg_payment": money(a1)},
        "delta": money(delta),
        "delta_pct": round(float(delta / r0), 6) if r0 else None,
        "contributions": [{"factor": k, "title": t, "value": str(rounded[k]),
                           "share_of_delta": round(float(chain[k] / delta), 6) if delta else None,
                           "log_method_value": None if log_contrib is None else money(Decimal(str(log_contrib[k])))}
                          for k, t in FACTORS],
        "sum_check": {"exact_residual": str(residual), "rounding_residual": str(rounding_residual),
                      "passed": residual == 0 and abs(rounding_residual) <= Decimal("0.02")},
        "main_factor": main if agree else None,
        "methods_agree": agree,
    }


def weekly_factor_analysis(prev_metrics: dict, curr_metrics: dict, prev_raw: dict, curr_raw: dict) -> dict:
    """Разложение с проверкой достоверности обеих недель и нулевых знаменателей."""
    needed = ("revenue", "success_payments", "paying_subscriptions")
    problems = [f"{week}: {name} — {metrics[name]['status']}"
                for week, metrics in (("предыдущая неделя", prev_metrics), ("текущая неделя", curr_metrics))
                for name in needed if metrics[name]["status"] not in ("ok", "warning")]
    if problems:
        return {"status": "unavailable", "reason": "; ".join(problems)}
    try:
        result = decompose(prev_raw, curr_raw)
    except ZeroDivisionError as exc:
        return {"status": "undefined", "reason": str(exc)}
    warned = [n for n in needed if "warning" in (prev_metrics[n]["status"], curr_metrics[n]["status"])]
    result["status"] = "warning" if warned else "ok"
    if warned:
        result["reason"] = "входные метрики с предупреждениями качества: " + ", ".join(warned)
    return result
