"""Статический отчёт ПРАЙМ с кириллическими шрифтами из Matplotlib."""

from datetime import date, timedelta
from decimal import Decimal
from functools import cache
from html import escape
from io import BytesIO
from pathlib import Path

from matplotlib import get_data_path
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from prime.report_pdf_charts import daily_chart, factor_chart
from prime.market_context import market_lines
from prime.reporting import (REPORT_METRICS, data_issues, external_sources, number, report_summary,
                             sber_percent, show_change, show_value)


INK = colors.HexColor("#142d36")
MUTED = colors.HexColor("#526970")
TEAL = colors.HexColor("#12685f")
SOFT = colors.HexColor("#edf6f3")
RULE = colors.HexColor("#dce8e7")
REGULAR_FONT = "PrimeSans"
BOLD_FONT = "PrimeSansBold"


@cache
def register_fonts() -> None:
    directory = Path(get_data_path()) / "fonts/ttf"
    pdfmetrics.registerFont(TTFont(REGULAR_FONT, str(directory / "DejaVuSans.ttf")))
    pdfmetrics.registerFont(TTFont(BOLD_FONT, str(directory / "DejaVuSans-Bold.ttf")))


def metric_rows(result: dict) -> list[tuple[str, ...]]:
    periods = result["metrics"]
    previous_day = result["daily_series"][-2]
    rows = []
    for metric in REPORT_METRICS:
        day = periods["day"][metric]
        week = periods["current_week"][metric]
        rows.append((
            result["metric_titles"][metric],
            show_value(metric, day),
            show_change(metric, day["value"], previous_day[metric]),
            show_value(metric, week),
            show_change(metric, week["value"], periods["previous_week"][metric]["value"]),
        ))
    return rows


def overview(result: dict) -> list[str]:
    summary, action = report_summary(result)
    paragraphs = [summary]
    if action:
        paragraphs.append(action)
    lead = next((alert for alert in result["anomalies"]
                 if alert["kind"] == "business" and alert["triggered"] and alert["title"] == summary), None)
    if lead and lead["rule"] == "ended_spike":
        details = lead["details"]
        observed = number("ended_subscriptions", details["value"])
        typical = number("ended_subscriptions", details["median"])
        paragraphs.append(f"За день завершилось {observed} подписок при обычном уровне около {typical}.")

    periods = result["metrics"]
    week = periods["current_week"]
    previous = periods["previous_week"]

    def describe(metric: str, unit: str = "") -> str | None:
        current = week[metric]["value"]
        if current is None or week[metric]["status"] == "unreliable":
            return None
        value = number(metric, current) + unit
        prior = previous[metric]["value"]
        if prior is not None and previous[metric]["status"] != "unreliable":
            change = show_change(metric, current, prior)
            value += f" ({change}{unit})"
        return value

    revenue = describe("revenue", " ₽")
    payments = describe("success_payments")
    failed = describe("failed_share")
    indicators = []
    if revenue is not None:
        indicators.append(f"сумма успешных платежей составила {revenue}")
    if payments is not None:
        indicators.append(f"успешных платежей — {payments}")
    if failed is not None:
        indicators.append(f"доля неуспешных платежей — {failed}")
    if indicators:
        paragraphs.append("За неделю " + ", ".join(indicators) + ".")
    else:
        paragraphs.append("Недельное сравнение пока недоступно.")

    contributions = result["factor_analysis"].get("contributions", [])
    if contributions:
        largest = max(contributions, key=lambda item: abs(Decimal(item["value"])))
        if Decimal(largest["value"]):
            amount = number("revenue", largest["value"], change=True).removesuffix(",00")
            paragraphs.append(f"Самый заметный вклад в изменение суммы за неделю — "
                              f"«{largest['title'].lower()}» ({amount} ₽).")
    return paragraphs


def format_pdf(result: dict) -> bytes:
    register_fonts()
    output = BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=A4, leftMargin=42, rightMargin=42, topMargin=36, bottomMargin=47,
        title=f"ПРАЙМ · отчёт за {result['report_date']}",
    )
    body = ParagraphStyle("body", fontName=REGULAR_FONT, fontSize=9, leading=14, textColor=INK)
    muted = ParagraphStyle("muted", parent=body, fontSize=8, leading=12, textColor=MUTED)
    brand = ParagraphStyle("brand", parent=body, fontName=BOLD_FONT, textColor=TEAL)
    heading = ParagraphStyle("heading", parent=brand, fontSize=12, leading=17,
                             spaceBefore=14, spaceAfter=5, keepWithNext=True)
    title = ParagraphStyle("title", parent=heading, fontSize=24, leading=30, spaceBefore=2, spaceAfter=4)
    cell = ParagraphStyle("cell", parent=body, fontSize=8, leading=11)
    value = ParagraphStyle("value", parent=cell, alignment=TA_RIGHT)
    header = ParagraphStyle("header", parent=cell, fontName=BOLD_FONT, textColor=INK)
    header_value = ParagraphStyle("header value", parent=header, alignment=TA_RIGHT)

    start, end = result["periods"]["current_week"]
    last = date.fromisoformat(end) - timedelta(days=1)
    summary, *details = overview(result)
    summary_cell = [Paragraph(escape(summary), brand),
                    *(Paragraph(escape(detail), body) for detail in details)]
    summary_box = Table([[summary_cell]], colWidths=[document.width])
    summary_box.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), SOFT),
        ("LEFTPADDING", (0, 0), (-1, -1), 13),
        ("TOPPADDING", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
    ]))
    story = [
        Paragraph("ПРАЙМ  /  МОНИТОРИНГ", brand),
        Paragraph(f"Отчёт за {result['report_date']}", title),
        Paragraph(f"День {result['target_day']} · Неделя {start} — {last} · UTC", muted),
        Spacer(1, 13),
        summary_box,
        Paragraph("Ключевые показатели", heading),
        Paragraph("Δ — изменение к предыдущему дню или предыдущей неделе.", muted),
        Spacer(1, 6),
    ]

    table_rows = [[Paragraph("Показатель", header),
                   *(Paragraph(label, header_value) for label in ("День", "Δ за день", "Неделя", "Δ за неделю"))]]
    for name, *numbers in metric_rows(result):
        table_rows.append([Paragraph(escape(name), cell), *(Paragraph(escape(item), value) for item in numbers)])
    metrics = Table(table_rows, colWidths=[document.width - 318, 81, 76, 86, 75], repeatRows=1)
    metrics.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), SOFT),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 0), (-1, -1), 0.45, RULE),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.extend((
        metrics,
        Paragraph("Динамика за 14 дней", heading),
        Paragraph("Выделена последняя неделя. Пропуски показывают дни без достоверных значений.", muted),
        daily_chart(result, document.width),
        PageBreak(),
        Paragraph(f"Разбор · {result['report_date']}", brand),
    ))

    def section(name: str, items: list[str]) -> None:
        story.append(Paragraph(escape(name), heading))
        for item in items:
            story.append(Paragraph(escape(item), body))

    factor = result["factor_analysis"]
    if factor.get("contributions"):
        change = number("revenue", factor["delta"], change=True) + " ₽"
        section("Факторный анализ за неделю", [f"Общее изменение суммы успешных платежей · {change}"])
        story.append(factor_chart(factor, document.width))
    elif factor.get("status") == "undefined":
        section("Факторный анализ за неделю", ["Не удалось рассчитать из-за нулевого знаменателя."])
    else:
        section("Факторный анализ за неделю", ["Для сравнения недель не хватает достоверных показателей."])

    issues = data_issues(result)
    section("Качество данных", [f"{item['title']} · {item['message']}" for item in issues]
            or ["Предупреждений по основным данным нет."])
    anomalies = [item["message"] for item in result["anomalies"]
                 if item["kind"] == "business" and item["triggered"]]
    if anomalies:
        section("Бизнес-аномалии", anomalies)

    cbr, unavailable = external_sources(result)
    source_lines = []
    if cbr.get("status") == "ok":
        rate_date = cbr.get("rate_date")
        suffix = f" · {rate_date}" if rate_date else ""
        rate = str(cbr["rub_per_usd"]).replace(".", ",")
        source_lines.append(f"Курс ЦБ · {rate} ₽ за 1 USD{suffix}")
    if unavailable:
        source_lines.append("Нет данных · " + ", ".join(unavailable) + ".")
    sber = result["external_context"].get("sberindex") or {"status": "missing"}
    if sber["status"] in ("ok", "retrospective"):
        change = sber_percent(sber["change_yoy_percent"])
        source_lines.append(f"СберИндекс · продовольствие за неделю до {sber['week_end']} · {change} % "
                            "к сопоставимой неделе прошлого года.")
        source_lines.append(f"Версия получена {sber['observed_at']}.")
        if sber["status"] == "retrospective":
            source_lines.append("Источник получен после даты отчёта. Значение могло тогда быть неизвестно "
                                "или отличаться из-за пересмотра.")
    else:
        source_lines.append("СберИндекс · нет данных за подходящий период.")
    if sber.get("refresh_status") == "unavailable":
        source_lines.append("Не удалось обновить СберИндекс. Использованы сохранённые данные, если они есть.")
    section("Внешние источники", source_lines)
    context = market_lines(result)
    if context:
        story.append(PageBreak())
        section("Рынок и активность клиентов", context)

    def footer(canvas, doc) -> None:
        canvas.setStrokeColor(RULE)
        canvas.line(doc.leftMargin, 34, A4[0] - doc.rightMargin, 34)
        canvas.setFont(REGULAR_FONT, 8)
        canvas.setFillColor(MUTED)
        canvas.drawString(doc.leftMargin, 22, "ПРАЙМ  /  Исторический мониторинг")
        canvas.drawRightString(A4[0] - doc.rightMargin, 22, str(doc.page))

    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()
