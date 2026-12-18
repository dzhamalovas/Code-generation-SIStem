from datetime import date
from math import isnan
from unittest import TestCase
from unittest.mock import patch

from analytics_fixtures import make_snapshot
from prime.analysis import analyze
from prime.report_pdf import Paragraph, format_pdf, overview
from prime.report_pdf_charts import daily_chart
from prime.reporting import format_report
from prime.telegram_format import format_telegram_report


class PdfReportTests(TestCase):
    def test_overview_explains_the_anomaly_and_weekly_change(self):
        result, _ = analyze(make_snapshot(date(2026, 8, 23)))
        text = "\n".join(overview(result))
        self.assertIn("Резкий рост завершений подписок", text)
        self.assertIn("13 967", text)
        self.assertIn("partner_telecom", text)
        self.assertIn("За неделю сумма успешных платежей составила", text)

    def test_incomplete_day_stays_a_gap_in_the_charts(self):
        result, _ = analyze(make_snapshot(date(2026, 8, 31)))
        self.assertIn("Недельное сравнение пока недоступно", "\n".join(overview(result)))

        with patch("prime.report_pdf_charts.chart_image", side_effect=lambda figure, *_: figure):
            figure = daily_chart(result, width=500)
        self.assertEqual(len(figure.axes), 3)
        for axis in figure.axes:
            values = axis.lines[0].get_ydata()
            self.assertEqual(len(values), 14)
            self.assertFalse(isnan(values[-2]))
            self.assertTrue(isnan(values[-1]))

    def test_pdf_discloses_when_sberindex_was_obtained_after_the_report_date(self):
        snapshot = make_snapshot(date(2026, 8, 23))
        snapshot["sberindex"] = {
            "status": "retrospective", "week_end": "2026-08-16",
            "change_yoy_percent": "3.58338292", "observed_at": "2026-12-12T10:00:00+00:00",
        }
        result, _ = analyze(snapshot)
        with patch("prime.report_pdf.Paragraph", wraps=Paragraph) as paragraph:
            pdf = format_pdf(result)
        displayed = "\n".join(call.args[0] for call in paragraph.call_args_list)
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertIn("СберИндекс", displayed)
        self.assertIn("+3,58", displayed)
        self.assertIn("2026-12-12", displayed)
        self.assertIn("после даты отчёта", displayed)

    def test_legacy_currency_is_absent_from_text_telegram_and_pdf(self):
        result, _ = analyze(make_snapshot(date(2026, 6, 10)))
        result["external_context"]["cbr"] = {"status": "ok", "rub_per_usd": "987.65"}
        with patch("prime.report_pdf.Paragraph", wraps=Paragraph) as paragraph:
            format_pdf(result)
        pdf_text = "\n".join(call.args[0] for call in paragraph.call_args_list)
        for text in (format_report(result), format_telegram_report(result), pdf_text):
            self.assertNotIn("Банк России", text)
            self.assertNotIn("ЦБ", text)
        self.assertIn("Open-Meteo — данные получены", pdf_text)
