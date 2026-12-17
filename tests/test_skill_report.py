from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import date
import io
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from matplotlib import get_data_path

from analytics_fixtures import make_snapshot, make_grocery_snapshot
from prime.analysis import analyze, save_analysis
from prime.report_pdf import Paragraph, register_fonts, REGULAR_FONT, BOLD_FONT
from prime.report_fonts import ReportFonts
from prime.skill_report import data_hash, main, validate_insights
from prime.skill_report_pdf import format_skill_pdf


def insights_for(result, pointer='/metrics/day/revenue/value'):
    item = {'title': 'Наблюдение по показателю', 'text': 'Проверить изменение состава тарифов.',
            'confidence': 'medium', 'evidence': [pointer]}
    return {'report_date': result['report_date'], 'data_sha256': data_hash(result),
            'summary': deepcopy(item), 'findings': [deepcopy(item)], 'actions': [deepcopy(item)]}


class SkillReportTests(TestCase):
    def setUp(self):
        self.result, self.evaluations = analyze(make_snapshot(date(2026, 3, 2)))
        # Проверки сборки изолированы от загрузки фирменных шрифтов по сети.
        register_fonts()
        fonts = ReportFonts(REGULAR_FONT, BOLD_FONT, Path(get_data_path()) / 'fonts/ttf/DejaVuSans.ttf')
        self.enterContext(patch('prime.skill_report_pdf.register_sber_fonts', return_value=fonts))

    def test_grocery_context_table_source_warning_and_evidence_reach_pdf(self):
        result, _ = analyze({**make_snapshot(date(2026, 3, 2)), **make_grocery_snapshot()})
        insights = insights_for(result, '/market_context/metrics/spend/yoy_percent')
        texts = []
        def paragraph(value, *args, **kwargs):
            texts.append(value)
            return Paragraph(value, *args, **kwargs)
        with patch('prime.skill_report_pdf.Paragraph', side_effect=paragraph):
            pdf = format_skill_pdf(result, insights)
        self.assertTrue(pdf.startswith(b'%PDF-'))
        text = '\n'.join(texts)
        for expected in ('Рынок и клиенты', 'Продовольственные', '-50,00', '+2,88', 'пересмотр', 'доля рынка'):
            self.assertIn(expected.lower(), text.lower())

    def test_rejects_wrong_date_stale_analysis_and_invented_facts(self):
        cases = [('report_date', '2026-03-03'), ('data_sha256', 'old-version')]
        for key, value in cases:
            with self.subTest(key=key):
                insights = insights_for(self.result)
                insights[key] = value
                with self.assertRaises(ValueError):
                    validate_insights(self.result, insights)
        for pointer in ('/metrics/day/not_real/value', '/metrics/day/revenue/observed', '/metrics/day'):
            with self.subTest(pointer=pointer), self.assertRaises(ValueError):
                validate_insights(self.result, insights_for(self.result, pointer))

    def test_old_insights_cannot_be_reused_after_data_changes(self):
        insights = insights_for(self.result)
        self.result['metrics']['day']['revenue']['value'] = '1.00'
        with self.assertRaisesRegex(ValueError, 'другой версии'):
            validate_insights(self.result, insights)

    def test_unreliable_day_cannot_be_presented_as_business_growth(self):
        result, _ = analyze(make_snapshot(date(2026, 8, 31)))
        self.assertIsNone(result['metrics']['day']['revenue']['value'])
        with self.assertRaises(ValueError):
            validate_insights(result, insights_for(result))
        # Вместо недостоверного денежного показателя можно сослаться на проверку.
        checks_pointer = '/checks/0/status'
        validate_insights(result, insights_for(result, checks_pointer))

    def test_export_and_render_reuses_saved_analysis_without_network(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            storage, bundle, insights, output = [root / name for name in
                                                 ('data.sqlite3', 'data.json', 'insights.json', 'report.pdf')]
            with sqlite3.connect(storage) as conn:
                save_analysis(conn, self.result, self.evaluations)
            with redirect_stdout(io.StringIO()):
                main(['export', '--date', self.result['report_date'], '--storage', str(storage), '--output', str(bundle)])
            exported = json.loads(bundle.read_text())
            self.assertEqual(exported['result'], json.loads(json.dumps(self.result)))
            insights.write_text(json.dumps(insights_for(self.result), ensure_ascii=False))
            with redirect_stdout(io.StringIO()):
                main(['render', '--data', str(bundle), '--insights', str(insights), '--output', str(output)])
            self.assertTrue(output.read_bytes().startswith(b'%PDF-'))
            # Ошибка в новых выводах не должна затереть уже полученный документ.
            previous = output.read_bytes()
            insights.write_text(json.dumps(insights_for(self.result, '/invented/fact')))
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(['render', '--data', str(bundle), '--insights', str(insights), '--output', str(output)])
            self.assertEqual(output.read_bytes(), previous)

    def test_daily_diagnostics_and_noncanonical_indices_cannot_bypass_validation(self):
        result, _ = analyze(make_snapshot(date(2026, 8, 31)))
        for pointer in ('/daily_series/13/observed_revenue', '/daily_series/13/revenue',
                        '/daily_series/-1/day', '/daily_series/013/day', '/daily_series/1x/day',
                        '/daily_series/13/~2revenue', '/factor_analysis/current_revenue'):
            with self.subTest(pointer=pointer), self.assertRaises(ValueError):
                validate_insights(result, insights_for(result, pointer))
        for pointer in ('/daily_series/13/reliable', '/daily_series/13/day', '/factor_analysis/status'):
            validate_insights(result, insights_for(result, pointer))
        validate_insights(self.result, insights_for(self.result, '/daily_series/13/revenue'))
        for value in (float('nan'), float('inf'), -float('inf')):
            result['diagnostic'] = value
            with self.assertRaises(ValueError):
                validate_insights(result, insights_for(result, '/diagnostic'))
        stale = deepcopy(self.result)
        stale['daily_series'][13]['reliable'] = False
        with self.assertRaises(ValueError):
            validate_insights(stale, insights_for(stale, '/daily_series/13/revenue'))
        stale['factor_analysis']['status'] = 'unavailable'
        with self.assertRaises(ValueError):
            validate_insights(stale, insights_for(stale, '/factor_analysis/delta'))

    def test_external_source_timestamp_is_allowed_and_renders_as_metadata(self):
        self.result['external_context']['sberindex'] = {
            'status': 'retrospective', 'week_end': '2026-03-01',
            'change_yoy_percent': '3.58', 'observed_at': '2026-12-17T16:00:00+00:00'}
        insights = insights_for(self.result, '/external_context/sberindex/observed_at')
        validate_insights(self.result, insights)
        self.assertTrue(format_skill_pdf(self.result, insights).startswith(b'%PDF-'))

    def test_pdf_uses_real_fact_values_and_discloses_retrospective_cache(self):
        self.result['metrics']['day']['revenue']['value'] = '1234567.89'
        self.result['external_context']['sberindex'] = {
            'status': 'retrospective', 'refresh_status': 'unavailable', 'week_end': '2026-03-01',
            'change_yoy_percent': '3.58338292', 'observed_at': '2026-12-17T16:00:00+00:00',
        }
        with patch('prime.skill_report_pdf.Paragraph', wraps=Paragraph) as paragraphs:
            pdf = format_skill_pdf(self.result, insights_for(self.result))
        displayed = '\n'.join(call.args[0] for call in paragraphs.call_args_list)
        self.assertTrue(pdf.startswith(b'%PDF-'))
        self.assertIn('1 234 567,89', displayed)
        self.assertIn('после даты отчёта', displayed)
        self.assertIn('Обновление СберИндекса не удалось', displayed)
        self.assertIn('Выводы подготовлены ИИ', displayed)

    def test_legacy_currency_check_does_not_reach_skill_pdf(self):
        self.result['external_context']['cbr'] = {'status': 'ok', 'rub_per_usd': '987.65'}
        external = next(check for check in self.result['checks'] if check['check_id'] == 'external_sources')
        external.update(status='warn', message='ЦБ: unavailable')
        with patch('prime.skill_report_pdf.Paragraph', wraps=Paragraph) as paragraphs:
            pdf = format_skill_pdf(self.result, insights_for(self.result))
        displayed = '\n'.join(call.args[0] for call in paragraphs.call_args_list)
        self.assertTrue(pdf.startswith(b'%PDF-'))
        self.assertNotIn('ЦБ', displayed)
        self.assertIn('Open-Meteo', displayed)
