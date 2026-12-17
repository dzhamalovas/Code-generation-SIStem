from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fontTools.ttLib import TTFont
from matplotlib import get_data_path

from prime.report_fonts import prepare_fonts, register_sber_fonts


class ReportFontTests(TestCase):
    def test_converts_woff2_to_embeddable_true_type_and_reuses_local_files(self):
        # Синтетический транспорт: шрифт из зависимости вместо файлов Сбера.
        source = TTFont(Path(get_data_path()) / 'fonts/ttf/DejaVuSans.ttf')
        source.flavor = 'woff2'
        buffer = BytesIO()
        source.save(buffer)
        source.close()
        with TemporaryDirectory() as directory:
            with patch('prime.report_fonts.urlopen', side_effect=lambda *a, **kw: BytesIO(buffer.getvalue())) as request:
                prepare_fonts(Path(directory))
                prepare_fonts(Path(directory))
            self.assertEqual(request.call_count, 2)
            for filename in ('SBSansText-Regular.ttf', 'SBSansDisplay-Regular.ttf'):
                with TTFont(Path(directory) / filename) as font:
                    self.assertIsNone(font.flavor)
                    self.assertIn(ord('Я'), font.getBestCmap())
                    self.assertIn('glyf', font)

    def test_missing_brand_fonts_are_reported_without_silent_substitution(self):
        with TemporaryDirectory() as directory:
            with patch('prime.report_fonts.font_directory', return_value=Path(directory)):
                with self.assertRaisesRegex(ValueError, 'prime.report_fonts'):
                    register_sber_fonts()
