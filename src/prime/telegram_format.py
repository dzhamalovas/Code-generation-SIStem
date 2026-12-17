"""Короткие сообщения для Telegram по сохранённому результату аналитики."""

from datetime import date
from html import escape
from prime.market_context import market_lines

from prime.reporting import (MONEY_METRICS, REPORT_METRICS, alert_action, data_issues,
                             external_sources, number, report_summary, sber_percent, show_change)


MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря")


def short_date(value: date) -> str:
    return f"{value.day} {MONTHS[value.month - 1]}"


METRIC_LABELS = {
    "revenue": "Сумма успешных платежей",
    "success_payments": "Успешных платежей",
    "avg_success_payment": "Средний платёж",
    "paying_subscriptions": "Платящие подписки",
    "failed_share": "Доля неуспешных платежей",
    "ended_subscriptions": "Завершённые подписки",
}


def with_units(metric: str, text: str) -> str:
    if metric in MONEY_METRICS:
        return text.removesuffix(",00") + " ₽"
    return text


def period_lines(metrics: dict, previous: dict) -> list[str]:
    lines = []
    all_unreliable = all(metrics[name]["status"] == "unreliable" for name in REPORT_METRICS)
    if all_unreliable:
        lines.append("⚠️ За этот период данные недостоверны.")

    for name in REPORT_METRICS:
        entry = metrics[name]
        current = entry["value"]
        prior = previous[name]
        display = "н/д"
        delta = ""
        if entry["status"] == "unreliable":
            if not all_unreliable:
                display = "недостоверно"
        elif current is not None:
            display = with_units(name, number(name, current))
            if prior is not None:
                delta = f" ({with_units(name, show_change(name, current, prior))})"
        if name == "revenue":
            display = f"<b>{display}</b>"
        lines.append(f"• {METRIC_LABELS[name]} — {display}{delta}")
    return lines


def format_telegram_report(result: dict) -> str:
    report_day = date.fromisoformat(result["report_date"])
    last_day = date.fromisoformat(result["target_day"])
    first_day = date.fromisoformat(result["periods"]["current_week"][0])
    first_label = str(first_day.day) if first_day.month == last_day.month else short_date(first_day)
    metrics = result["metrics"]
    previous_day = result["daily_series"][-2]
    previous_week = {name: metrics["previous_week"][name]["value"] for name in REPORT_METRICS}

    summary, action = report_summary(result)
    lines = [
        f"<b>ПРАЙМ · отчёт за {short_date(report_day)} {report_day.year}</b>",
        "",
        f"<b>Итог · {escape(summary)}</b>",
        escape(action),
        "",
        "В скобках — изменение к предыдущему дню или неделе.",
        "",
        f"<b>День · {short_date(last_day)} UTC</b>",
        *period_lines(metrics["day"], previous_day),
        "",
        f"<b>Неделя · {first_label}–{short_date(last_day)} UTC</b>",
        *period_lines(metrics["current_week"], previous_week),
    ]

    contributions = result["factor_analysis"].get("contributions", [])
    if contributions:
        lines.extend(("", "<b>Вклад в изменение за неделю</b>"))
        for item in contributions:
            value = with_units("revenue", number("revenue", item["value"], change=True))
            lines.append(f"• {escape(item['title'])} — {value}")

    checks = [escape(check["title"]) for check in data_issues(result)]
    if checks:
        lines.extend(("", "⚠️ Качество данных — " + ", ".join(checks) + "."))

    cbr, unavailable = external_sources(result)
    if cbr.get("status") == "ok":
        rate = escape(str(cbr["rub_per_usd"]).replace(".", ","))
        rate_date = cbr.get("rate_date")
        suffix = f" ({short_date(date.fromisoformat(rate_date))})" if rate_date and rate_date != result["target_day"] else ""
        lines.extend(("", f"Курс ЦБ — {rate} ₽ за доллар{suffix}."))
    if unavailable:
        lines.extend(("", "⚠️ Недоступно — " + ", ".join(unavailable) + "."))
    sber = result["external_context"].get("sberindex") or {"status": "missing"}
    if sber["status"] in ("ok", "retrospective"):
        lines.extend(("", f"СберИндекс: продовольствие за неделю до {escape(sber['week_end'])} — "
                      f"{escape(sber_percent(sber['change_yoy_percent']))}% к сопоставимой неделе прошлого года. "
                      f"Версия получена {escape(sber['observed_at'])}."))
        if sber["status"] == "retrospective":
            lines.append("⚠️ Ретроспективные данные получены после даты отчёта: "
                         "значение тогда могло быть неизвестно или отличаться из-за пересмотра.")
    else:
        lines.extend(("", "СберИндекс: нет данных за подходящий период."))
    if sber.get("refresh_status") == "unavailable":
        if sber["status"] in ("ok", "retrospective"):
            lines.append("Не удалось обновить СберИндекс: используется сохранённая версия.")
        else:
            lines.append("Не удалось обновить СберИндекс; подходящих сохранённых данных нет.")
    context = result.get("market_context")
    if context and context.get("metrics"):
        lines.extend(("", "<b>Рынок и активность клиентов</b>"))
        lines.extend(escape(line) for line in market_lines(result, compact=True))
    elif context and context.get("periods"):
        lines.extend(("", "Продуктовое сравнение недоступно: " + escape(context['reason'].split('. ', 1)[0])))
    return "\n".join(lines)


def format_telegram_alert(result: dict, alert: dict) -> str:
    target = short_date(date.fromisoformat(result["target_day"]))
    lines = [f"<b>ПРАЙМ · {escape(alert['title'])}</b>"]

    if alert["rule"] == "ended_spike":
        details = alert["details"]
        observed = number("ended_subscriptions", details["value"])
        typical = number("ended_subscriptions", details["median"])
        lines.append(f"{target} UTC — <b>{observed}</b> завершений при обычных ≈{typical}.")
        channels = details["channels"]
        if channels:
            channel = channels[0]
            lines.append(f"Канал <code>{escape(channel['channel'])}</code> — {channel['share_of_excess']:.0%} прироста.")
    else:
        message = alert["message"]
        if alert["kind"] == "business":
            prefix = result["target_day"] + ": "
            message = f"{target} UTC — {message.removeprefix(prefix)}"
        lines.append(escape(message))

    action = alert_action(alert)
    if action:
        lines.extend(("", escape(action)))
    return "\n".join(lines)
