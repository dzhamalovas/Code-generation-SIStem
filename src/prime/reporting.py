"""Текст для консоли и файла по результату аналитики ПРАЙМ."""

from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

from prime.metrics import rub
from prime.market_context import market_lines


REPORT_METRICS = ("revenue", "success_payments", "avg_success_payment", "paying_subscriptions",
                  "failed_share", "ended_subscriptions")
MONEY_METRICS = {"revenue", "avg_success_payment"}


def number(metric: str, value, *, change: bool = False) -> str:
    value = Decimal(str(value))
    if metric == "failed_share":
        value *= 100
        unit = " п. п." if change else " %"
    else:
        unit = ""
    digits = 2 if metric in MONEY_METRICS or metric == "failed_share" else 0
    sign = "+" if change else ""
    return format(value, f"{sign},.{digits}f").replace(",", " ").replace(".", ",") + unit


def sber_percent(value: str) -> str:
    return format(Decimal(value), "+.2f").replace(".", ",")


def show_value(metric: str, entry: dict) -> str:
    if entry["status"] == "unreliable":
        return "данные недостоверны"
    if entry["value"] is None:
        return "н/д"
    suffix = " (с предупреждением)" if entry["status"] == "warning" else ""
    return number(metric, entry["value"]) + suffix


def show_change(metric: str, current, previous) -> str:
    if current is None or previous is None:
        return "н/д"
    return number(metric, Decimal(str(current)) - Decimal(str(previous)), change=True)


def data_issues(result: dict) -> list[dict]:
    return [check for check in result["checks"]
            if check["check_id"] != "external_sources" and check["status"] in ("warn", "fail")]


def external_sources(result: dict) -> tuple[dict, list[str]]:
    sources = result["external_context"]
    cbr = sources["cbr"] or {}
    unavailable = [label for label, status in (
        ("курс ЦБ", cbr.get("status")),
        ("Open-Meteo", sources["weather_status"]),
        ("производственный календарь", sources["calendar_status"]),
    ) if status != "ok"]
    return cbr, unavailable


def alert_action(alert: dict, *, include_channel: bool = False) -> str:
    if alert["rule"] == "ended_spike":
        channels = alert["details"]["channels"]
        if channels:
            channel = f"каналу «{channels[0]['channel']}»" if include_channel else "этому каналу"
            return f"Проверьте расторжения и массовые отключения по {channel}."
        return "Проверьте причины расторжений и массовых отключений."

    action = alert["what_to_check"].split("; ", 1)[0].split(". ", 1)[0].strip()
    if action:
        return action[0].upper() + action[1:].rstrip(".") + "."
    return ""


def report_summary(result: dict) -> tuple[str, str]:
    """Дать краткую оценку по готовым проверкам и правилам аналитики."""
    issues = data_issues(result)
    if result["data_status"] == "unreliable":
        failure = next((check for check in issues if check["status"] == "fail"), None)
        if failure:
            return "Часть данных недостоверна", f"Что проверить — {failure['title'].lower()}."
        return "Часть данных недостоверна", "Проверьте полноту загрузки перед оценкой показателей."

    business = [alert for alert in result["anomalies"] if alert["kind"] == "business"]
    active = [alert for alert in business if alert["triggered"]]
    if active:
        lead = next((alert for alert in active if alert["severity"] == "high"), active[0])
        return lead["title"], alert_action(lead, include_channel=True)

    if issues:
        return "Есть предупреждения по данным", f"Что проверить — {issues[0]['title'].lower()}."
    if any(not alert["evaluable"] for alert in business) or not business:
        return "Оценка аномалий ограничена", "Часть бизнес-правил не удалось проверить. Проверьте полноту истории."
    if external_sources(result)[1]:
        return "Бизнес-аномалий не выявлено", "Внешний контекст неполный."
    return "Бизнес-аномалий не выявлено", "Проверки качества данных прошли."


def format_report(result: dict) -> str:
    day = result["metrics"]["day"]
    week = result["metrics"]["current_week"]
    previous_week = result["metrics"]["previous_week"]
    previous_day = result["daily_series"][-2]
    period_start, period_end = result["periods"]["current_week"]
    lines = [
        f"ПРАЙМ · отчёт за {result['report_date']}",
        f"День — {result['target_day']} UTC. Неделя — [{period_start}, {period_end}) UTC.",
        "Изменения рассчитаны к предыдущему дню и предыдущей неделе.",
    ]
    for metric in REPORT_METRICS:
        day_change = show_change(metric, day[metric]["value"], previous_day[metric])
        week_change = show_change(metric, week[metric]["value"], previous_week[metric]["value"])
        lines.append(f"- {result['metric_titles'][metric]} — день {show_value(metric, day[metric])}, "
                     f"изменение {day_change} | неделя {show_value(metric, week[metric])}, изменение {week_change}")

    factor = result["factor_analysis"]
    if factor["status"] in ("ok", "warning"):
        contributions = ", ".join(f"{item['title']} {rub(item['value'], sign=True)}"
                                  for item in factor["contributions"])
        lines.append(f"\nФакторный анализ · неделя к неделе — {rub(factor['delta'], sign=True)} ({contributions}).")
    else:
        lines.append(f"\nФакторный анализ недоступен. {factor['reason']}")

    checks = data_issues(result)
    if checks:
        lines.append("\nКачество данных")
        lines.extend(f"- {check['title']} — {check['message']}" for check in checks)

    alerts = [alert for alert in result["anomalies"] if alert["triggered"]]
    if alerts:
        lines.append("\nИнциденты")
        for alert in alerts:
            state = "новый" if alert["notify"] else "продолжается"
            lines.append(f"- {alert['title']} ({state}) — {alert['message']}")

    context_lines = market_lines(result)
    if context_lines:
        lines.extend(["\nРынок и активность клиентов", *context_lines])

    sources = result["external_context"]
    cbr = sources["cbr"] or {}
    lines.append("\nВнешние источники")
    if cbr.get("status") == "ok":
        rate_date = cbr.get("rate_date")
        date_text = f" по курсу на {rate_date}" if rate_date else ""
        lines.append(f"- Банк России — {cbr['rub_per_usd']} ₽ за 1 USD{date_text}.")
    else:
        lines.append("- Банк России — данные недоступны.")
    for label, key in (("Open-Meteo", "weather_status"), ("Производственный календарь", "calendar_status")):
        status = "данные получены" if sources[key] == "ok" else "данные недоступны"
        lines.append(f"- {label} — {status}.")
    sber = sources.get("sberindex") or {"status": "missing"}
    if sber["status"] in ("ok", "retrospective"):
        lines.append(f"- СберИндекс: продовольствие, неделя до {sber['week_end']} — "
                     f"{sber_percent(sber['change_yoy_percent'])} % к сопоставимой неделе прошлого года; "
                     f"версия получена {sber['observed_at']}.")
        if sber["status"] == "retrospective":
            lines.append("  Внимание: ретроспективные данные получены после даты отчёта; "
                         "в то время значение могло быть неизвестно или отличаться из-за пересмотра.")
    else:
        lines.append("- СберИндекс — нет данных за подходящий период.")
    if sber.get("refresh_status") == "unavailable":
        if sber["status"] in ("ok", "retrospective"):
            lines.append("  Не удалось обновить СберИндекс: используется сохранённая версия.")
        else:
            lines.append("  Не удалось обновить СберИндекс; подходящих сохранённых данных нет.")

    lines.append("\nДопущения и ограничения")
    lines.extend(f"- {text}" for text in result["limitations"])
    lines.append(f"- {sources['note']}")
    return "\n".join(lines)


def write_report(path: Path, content: str | bytes) -> None:
    """Заменить файл отчёта после полной записи."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = NamedTemporaryFile(mode="wb", dir=path.parent, delete=False)
    staging = Path(handle.name)
    try:
        with handle:
            handle.write((content + "\n").encode("utf-8") if isinstance(content, str) else content)
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)
