"""Локальная подготовка SB Sans из опубликованных шрифтов СберИндекса."""

from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
import os
from pathlib import Path
import ssl
from urllib.request import Request, urlopen

from fontTools.ttLib import TTFont as FontToolsFont
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
import truststore

from prime.reporting import write_report


FONT_SOURCES = {
    'SBSansText-Regular.ttf': 'https://sberindex.ru/static/font/SBSansText-Regular.f8aafe1861.woff2',
    'SBSansDisplay-Regular.ttf': 'https://sberindex.ru/static/font/SBSansDisplay-Regular.061416873c.woff2',
}


@dataclass(frozen=True)
class ReportFonts:
    text: str
    display: str
    text_path: Path


def font_directory() -> Path:
    return Path(os.environ.get('PRIME_SBER_FONT_DIR', 'data/fonts/sber'))


def prepare_fonts(directory: Path | None = None) -> None:
    directory = directory or font_directory()
    for filename, url in FONT_SOURCES.items():
        target = directory / filename
        if target.is_file():
            continue
        request = Request(url, headers={'User-Agent': 'prime-monitor/0.1 (PDF font preparation)'})
        with urlopen(request, timeout=20, context=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)) as response:
            raw = response.read(3_000_001)
        if len(raw) > 3_000_000:
            raise ValueError('Слишком большой файл шрифта')
        font = FontToolsFont(BytesIO(raw))
        try:
            if 'glyf' not in font:
                raise ValueError('Для PDF нужен TrueType-шрифт с контурами glyf')
            font.flavor = None
            output = BytesIO()
            font.save(output)
            write_report(target, output.getvalue())
        finally:
            font.close()


@lru_cache(maxsize=4)
def _register(directory: Path) -> ReportFonts:
    for filename in FONT_SOURCES:
        if not (directory / filename).is_file():
            raise ValueError('Не найдены SB Sans. Выполните: uv run python -m prime.report_fonts')
    pdfmetrics.registerFont(TTFont('PrimeSberText', str(directory / 'SBSansText-Regular.ttf')))
    pdfmetrics.registerFont(TTFont('PrimeSberDisplay', str(directory / 'SBSansDisplay-Regular.ttf')))
    return ReportFonts('PrimeSberText', 'PrimeSberDisplay', directory / 'SBSansText-Regular.ttf')


def register_sber_fonts() -> ReportFonts:
    return _register(font_directory().resolve())


if __name__ == '__main__':
    prepare_fonts()
    fonts = register_sber_fonts()
    print(f'SB Sans Text и SB Sans Display подготовлены: {font_directory()}')
