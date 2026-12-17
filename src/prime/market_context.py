"""Продуктовые траты постоянной группы клиентов и исследовательский контекст рынка."""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from prime.quality import source_volume_issues
from prime.thresholds import AnalyticsConfig


GROCERY_CATEGORY = "Продовольственные магазины"
TITLES = {
    "spend": "Траты на продукты, ₽",
    "buyers": "Активные покупатели",
    "spend_per_buyer": "Траты на покупателя, ₽",
    "own_spend": "Траты в наших сервисах, ₽",
    "own_share_percent": "Доля наших сервисов в тратах, %",
}
LIMITATIONS = [
    "Группа: все клиенты, зарегистрированные до начала недели сравнения год назад. "
    "Покупать в обе недели не обязательно; это не группа платящих подписчиков ПРАЙМ.",
    "Успешные покупки с MCC 5411 и положительной суммой; возвраты не вычитаются. "
    "Наши сервисы: «Продукты» и «Экспресс-доставка». "
    "Статус транзакции взят из текущего снимка; история его изменений неизвестна.",
    "Недели сопоставлены со сдвигом 364 дня, по одинаковым дням недели, в UTC. "
    "Наличие записей за семь дней не доказывает полноту внутридневной выгрузки.",
    "СберИндекс — контекст по России с другой аудиторией и методикой. "
    "Разность темпов не является потерей доли рынка; доля сервисов в тратах клиентов — не доля рынка. "
    "Сравнение не доказывает причинность и не запускает алёрты.",
]


def comparison_window(report_date: date, week_end: date | None = None) -> dict:
    """Последняя полная неделя пн–вс или явно выбранная неделя источника."""
    week_end = week_end or report_date - timedelta(days=(report_date.weekday() + 1) % 7 or 7)
    if week_end.weekday() != 6 or week_end >= report_date:
        raise ValueError("Неделя контекста должна заканчиваться воскресеньем до даты отчёта")
    current_start = week_end - timedelta(days=6)
    previous_start = current_start - timedelta(days=364)
    return {
        "current": [current_start.isoformat(), (week_end + timedelta(days=1)).isoformat()],
        "previous": [previous_start.isoformat(), (previous_start + timedelta(days=7)).isoformat()],
        "cohort_before": previous_start.isoformat(), "week_end": week_end.isoformat(),
        "lag_days": (report_date - week_end).days,
    }


def query_params(window: dict) -> dict:
    def utc(value):
        return datetime.combine(date.fromisoformat(value), time.min, tzinfo=timezone.utc)
    return {"market_start": utc(window["current"][0]), "market_end": utc(window["current"][1]),
            "market_previous_start": utc(window["previous"][0]),
            "market_previous_end": utc(window["previous"][1]),
            "market_source_start": utc(window["current"][0]) - timedelta(days=28),
            "market_previous_source_start": utc(window["previous"][0]) - timedelta(days=28)}


def grocery_source_sql(schema: str) -> str:
    """Дневной объём всего потока транзакций за недели и их отдельные базы полноты."""
    return f"""
        SELECT CASE WHEN occurred_at >= :market_source_start THEN 'current' ELSE 'previous' END AS period,
               (occurred_at AT TIME ZONE 'UTC')::date AS day, COUNT(*) AS count
        FROM {schema}.transactions
        WHERE (occurred_at >= :market_source_start AND occurred_at < :market_end)
           OR (occurred_at >= :market_previous_source_start AND occurred_at < :market_previous_end)
        GROUP BY 1, 2 ORDER BY 1, 2
    """


def grocery_sql(schema: str) -> str:
    """Агрегаты недель и дней. EXISTS сохраняет гранулярность транзакции."""
    return f"""
        WITH source AS (
            SELECT t.*,
                   CASE WHEN occurred_at >= :market_start THEN 'current' ELSE 'previous' END AS period,
                   (occurred_at AT TIME ZONE 'UTC')::date AS day,
                   EXISTS (SELECT 1 FROM {schema}.clients c WHERE c.client_id = t.client_id
                           AND c.registered_at < :market_previous_start) AS eligible,
                   COUNT(*) OVER (PARTITION BY transaction_id) AS key_rows,
                   amount > 0 AND amount::text NOT IN ('NaN', 'Infinity', '-Infinity') AS valid_amount
            FROM {schema}.transactions t
            WHERE mcc_code = 5411 AND ((occurred_at >= :market_start AND occurred_at < :market_end)
                OR (occurred_at >= :market_previous_start AND occurred_at < :market_previous_end))
        )
        SELECT period, day, GROUPING(day) AS weekly,
               COUNT(*) AS source_rows,
               COUNT(*) FILTER (WHERE eligible AND (transaction_id IS NULL OR key_rows > 1)) AS bad_keys,
               COUNT(*) FILTER (WHERE eligible AND status = 'success') AS success_rows,
               COUNT(*) FILTER (WHERE eligible AND status = 'success'
                                AND NOT COALESCE(valid_amount, false)) AS excluded_amounts,
               COUNT(DISTINCT client_id) FILTER (WHERE eligible AND status = 'success' AND valid_amount) AS buyers,
               COALESCE(SUM(amount) FILTER (WHERE eligible AND status = 'success' AND valid_amount), 0) AS spend,
               COALESCE(SUM(amount) FILTER (WHERE eligible AND status = 'success' AND valid_amount
                                          AND service_id IN (5, 6)), 0) AS own_spend
        FROM source GROUP BY GROUPING SETS ((period), (period, day)) ORDER BY period, day
    """


def _decimal(value):
    return Decimal(str(value))


def _value(value):
    return str(value.quantize(Decimal("0.01"))) if value is not None else None


def analyze_market(snapshot: dict, cfg: AnalyticsConfig | None = None, checks=()) -> dict:
    raw = snapshot.get("grocery_context")
    source = snapshot.get("sber_grocery") or {"status": "missing"}
    result = {"status": "unavailable", "source": source, "metrics": {}, "limitations": LIMITATIONS}
    if not raw:
        return {**result, "reason": "Агрегаты продуктовых трат не загружены; пересоберите отчёт."}
    result.update(periods=raw["periods"], cohort_before=raw["periods"]["cohort_before"])
    if raw["status"] != "ok":
        return {**result, "reason": "В учебной базе недостаточно истории для сравнения год к году."}
    if "source_counts" not in raw:
        return {**result, "reason": "В срезе нет проверки полноты транзакций за обе недели; пересоберите отчёт."}
    cfg = cfg or AnalyticsConfig()
    source_issues, unknown = {}, []
    period_days = set()
    for period in ("previous", "current"):
        start = date.fromisoformat(raw["periods"][period][0])
        targets = [start + timedelta(days=i) for i in range(7)]
        period_days.update(d.isoformat() for d in targets)
        counts = {date.fromisoformat(str(r["day"])): int(r["count"]) for r in raw["source_counts"]
                  if r["period"] == period}
        issues, not_checked = source_volume_issues(counts, targets, cfg)
        source_issues.update({d.isoformat(): message for d, message in issues.items()})
        unknown.extend(d.isoformat() for d in not_checked)
    # Остальные инварианты текущего потока также влияют на продуктовые метрики.
    # Проблема только с сессиями или с платежами не блокирует независимые покупки.
    for check in checks:
        if check.check_id == "other_sources":
            issues = check.details.get("by_source", {}).get("transactions", {})
            source_issues.update({d: "; ".join(messages) for d, messages in issues.items() if d in period_days})
        if check.check_id == "expected_dates":
            for d in check.details.get("missing_other_sources", {}).get("transactions", []):
                if d in period_days:
                    source_issues[d] = "нет строк транзакций"
    result["source_quality"] = {"issues": source_issues, "unknown_days": unknown}
    if source_issues:
        return {**result, "status": "unreliable",
                "reason": "Неполные или некорректные транзакции; продуктовое сравнение скрыто. "
                          + "; ".join(f"{d}: {message}" for d, message in sorted(source_issues.items()))}
    rows = raw["rows"]
    totals = {r["period"]: r for r in rows if int(r["weekly"]) == 1}
    for period in ("previous", "current"):
        start = date.fromisoformat(raw["periods"][period][0])
        expected = {(start + timedelta(days=i)).isoformat() for i in range(7)}
        days = {str(r["day"]) for r in rows if r["period"] == period
                and not int(r["weekly"]) and int(r["source_rows"]) > 0}
        if period not in totals or days != expected:
            return {**result, "reason": "Нет записей источника за все семь дней одной из недель; сравнение скрыто."}
    if any(int(r["bad_keys"]) for r in totals.values()):
        return {**result, "status": "unreliable",
                "reason": "Повторные или пустые ID продуктовых транзакций; сравнение скрыто."}
    result["excluded_amounts"] = {p: int(totals[p]["excluded_amounts"]) for p in totals}
    result["success_rows"] = {p: int(totals[p]["success_rows"]) for p in totals}
    values = {}
    for period, total in totals.items():
        spend, own, buyers = (_decimal(total[k]) for k in ("spend", "own_spend", "buyers"))
        if (not all(v.is_finite() and v >= 0 for v in (spend, own, buyers))
                or own > spend or (not buyers and spend)):
            return {**result, "status": "unreliable", "metrics": {},
                    "reason": "Некорректные агрегаты продуктовых транзакций; сравнение скрыто."}
        values[period] = {"spend": spend, "buyers": buyers, "own_spend": own,
                          "spend_per_buyer": spend / buyers if buyers else None,
                          "own_share_percent": own / spend * 100 if spend else None}
    for key, title in TITLES.items():
        current, previous = values["current"][key], values["previous"][key]
        result["metrics"][key] = {
            "title": title, "current": _value(current), "previous": _value(previous),
            "yoy_percent": _value((current / previous - 1) * 100)
                if key != "own_share_percent" and current is not None and previous else None,
            "delta_pp": _value(current - previous)
                if key == "own_share_percent" and current is not None and previous is not None else None,
        }
    result["status"] = "warning" if any(result["excluded_amounts"].values()) or unknown else "ok"
    result["question"] = "Клиенты покупают меньше продуктов в целом или меньше используют наши сервисы?"
    result["next_step"] = (
        "Сначала сопоставьте число покупателей и траты на покупателя. Затем проверьте долю наших сервисов: "
        "её снижение — повод исследовать использование доставки; снижение общих трат — повод "
        "проверить активность группы. СберИндекс помогает поставить вопрос об общем фоне, но не доказывает ответ."
    )
    return result


def display(value, *, signed=False, digits=2):
    if value is None:
        return "н/д"
    return format(_decimal(value), f"{'+' if signed else ''},.{digits}f").replace(",", " ").replace(".", ",")


def market_rows(context: dict) -> list[list[str]]:
    rows = []
    for key, item in context.get("metrics", {}).items():
        change = display(item["delta_pp"], signed=True) + " п. п." if key == "own_share_percent" else (
            display(item["yoy_percent"], signed=True) + " %")
        digits = 0 if key == "buyers" else 2
        rows.append([item["title"], display(item["previous"], digits=digits),
                     display(item["current"], digits=digits), change])
    return rows


def market_lines(result: dict, *, compact=False) -> list[str]:
    context = result.get("market_context")
    if not context:
        return []
    source = context["source"]
    lines = []
    periods = context.get("periods")
    if periods:
        lines.append(f"Неделя [{periods['current'][0]}, {periods['current'][1]}) UTC; "
                     f"год назад [{periods['previous'][0]}, {periods['previous'][1]}). "
                     f"Группа зарегистрирована до {context['cohort_before']}.")
    if context["status"] in ("ok", "warning"):
        for key, row in zip(context['metrics'], market_rows(context)):
            title, previous, current, change = row
            if compact:
                if key in ('spend', 'buyers'):
                    lines.append(f"{title}: {change} год к году.")
                elif key == 'own_share_percent':
                    lines.append(f"Доля наших сервисов: {previous} → {current} % ({change}).")
            else:
                lines.append(f"{title}: {previous} → {current} ({change}).")
        excluded = context["excluded_amounts"]
        lines.append(f"Исключены успешные покупки с некорректной суммой: "
                     f"год назад {excluded['previous']}, сейчас {excluded['current']}.")
        if context.get("source_quality", {}).get("unknown_days"):
            lines.append("Для части дней недостаточно предыдущей истории для оценки полноты транзакций.")
    else:
        lines.append(context["reason"])
    if source.get("status") in ("ok", "retrospective"):
        lines.append(f"СберИндекс · продовольственные магазины, неделя до {source['week_end']}: "
                     f"{display(source['change_yoy_percent'], signed=True)} % год к году. "
                     f"Версия получена {source['observed_at']}.")
        if source["status"] == "retrospective":
            lines.append("Поздняя версия: получена после даты отчёта, возможен пересмотр значения.")
    else:
        lines.append("СберИндекс по продовольственным магазинам недоступен.")
    if source.get("refresh_status") == "unavailable":
        lines.append("Обновление СберИндекса не удалось; используется сохранённая версия, если она есть.")
    if context.get("next_step") and not compact:
        lines.append(context["next_step"])
    if compact:
        lines.append("Это контекст: аудитории различаются; доля сервисов в тратах клиентов — не доля рынка.")
    else:
        lines.extend(context["limitations"])
    return lines
