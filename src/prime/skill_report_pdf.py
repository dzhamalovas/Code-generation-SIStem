"""Редакционный PDF ПРАЙМ: стиль СберИндекса и проверяемые выводы агента."""

from datetime import date, timedelta
from html import escape
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle, KeepTogether

from prime.report_pdf import metric_rows
from prime.report_fonts import register_sber_fonts
from prime.report_pdf_charts import daily_chart, factor_chart
from prime.reporting import number, sber_percent
from prime.skill_report import resolve, validate_insights
from prime.market_context import TITLES, display, market_lines, market_rows


GREEN = colors.HexColor('#78FF4F')
BACKGROUND = colors.HexColor('#0E0E0E')
DARK = colors.HexColor('#F5F7F5')
MUTED = colors.HexColor('#AAB9AF')
PALE = colors.HexColor('#14291F')
LINE = colors.HexColor('#304538')
CHART_THEME = {'background': '#0E0E0E', 'ink': '#E2ECE5', 'muted': '#AAB9AF',
               'grid': '#2A3B30', 'week': '#14291F',
               'series': ('#78FF4F', '#24F2BF', '#B3C5FF'),
               'positive': '#78FF4F', 'negative': '#FFB693', 'total': '#24F2BF'}
CONFIDENCE = {'high': 'Опора на расчёты', 'medium': 'Требует проверки', 'low': 'Предварительная гипотеза'}
PERIODS = {'day': 'день', 'current_week': 'неделя', 'previous_week': 'предыдущая неделя'}


def evidence_label(result, pointer):
    value = resolve(result, pointer)
    parts = pointer.split('/')
    if parts[1] == 'metrics':
        return f"{result['metric_titles'][parts[3]]}, {PERIODS[parts[2]]}: {number(parts[3], value)}"
    if parts[1:3] == ['factor_analysis', 'contributions']:
        title = result['factor_analysis']['contributions'][int(parts[3])]['title']
        return f"Вклад фактора «{title}»: {number('revenue', value, change=True)} ₽"
    if parts[1:3] == ['factor_analysis', 'delta']:
        return f"Изменение суммы за неделю: {number('revenue', value, change=True)} ₽"
    if parts[1] == 'anomalies':
        alert = result['anomalies'][int(parts[2])]
        if parts[-1] == 'triggered':
            return f"Правило «{alert['title']}»: {'сработало' if value else 'не сработало'}"
        labels = {'relative_change': 'Отклонение суммы от ожидаемой',
                  'avg_payment_change': 'Изменение среднего платежа к ожидаемому',
                  'success_count_change': 'Изменение числа платежей к ожидаемому'}
        if parts[-1] in labels:
            percent = f'{float(value) * 100:+.1f}'.replace('.', ',')
            return f'{labels[parts[-1]]}, день: {percent}%'
    if parts[1:3] == ['external_context', 'sberindex'] and parts[-1] == 'change_yoy_percent':
        return f"СберИндекс, расходы на продовольствие: {sber_percent(str(value))}% год к году"
    if parts[1:3] == ['market_context', 'metrics']:
        title = TITLES[parts[3]]
        label = {'current': 'текущая неделя', 'previous': 'неделя год назад',
                 'yoy_percent': 'изменение год к году, %', 'delta_pp': 'изменение, п. п.'}[parts[4]]
        return f"{title}, {label}: {display(value)}"
    if parts[1:3] == ['market_context', 'source'] and parts[-1] == 'change_yoy_percent':
        return f"СберИндекс, продовольственные магазины: {display(value, signed=True)} % год к году"
    return f"{pointer}: {str(value)[:240]}"


def format_skill_pdf(result: dict, insights: dict) -> bytes:
    validate_insights(result, insights)
    fonts = register_sber_fonts()
    REGULAR_FONT, BOLD_FONT = fonts.text, fonts.display
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, leftMargin=40, rightMargin=40,
                            topMargin=48, bottomMargin=44,
                            title=f"ПРАЙМ · Бизнес-обзор · {result['report_date']}", author='ПРАЙМ')
    styles = {
        'body': ParagraphStyle('body', fontName=REGULAR_FONT, fontSize=9, leading=14, textColor=DARK),
        'small': ParagraphStyle('small', fontName=REGULAR_FONT, fontSize=7.5, leading=11, textColor=MUTED),
        'title': ParagraphStyle('title', fontName=BOLD_FONT, fontSize=34, leading=40, textColor=DARK, spaceAfter=8),
        'h': ParagraphStyle('h', fontName=BOLD_FONT, fontSize=17, leading=22, textColor=DARK, spaceAfter=9),
        'sub': ParagraphStyle('sub', fontName=BOLD_FONT, fontSize=12, leading=17, textColor=DARK),
        'value': ParagraphStyle('value', fontName=BOLD_FONT, fontSize=23, leading=29, textColor=GREEN),
        'cell': ParagraphStyle('cell', fontName=REGULAR_FONT, fontSize=7.5, leading=11, textColor=DARK),
        'right': ParagraphStyle('right', fontName=REGULAR_FONT, fontSize=7.5, leading=11, textColor=DARK, alignment=TA_RIGHT),
    }
    def p(text, style='body'):
        return Paragraph(escape(str(text)), styles[style])

    references = []
    for item in [insights['summary'], *insights['findings'], *insights['actions']]:
        for pointer in item['evidence']:
            if pointer not in references:
                references.append(pointer)

    def ref(item):
        return ' · Факты ' + ', '.join(f'[{references.index(pointer) + 1}]' for pointer in item['evidence'])

    def box(items, background=PALE):
        table = Table([[items]], colWidths=[doc.width], cornerRadii=[16, 16, 16, 16])
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), background),
            ('BOX', (0, 0), (-1, -1), 0.6, LINE),
            ('LEFTPADDING', (0, 0), (-1, -1), 14), ('RIGHTPADDING', (0, 0), (-1, -1), 14),
            ('TOPPADDING', (0, 0), (-1, -1), 12), ('BOTTOMPADDING', (0, 0), (-1, -1), 12),
        ]))
        return table

    week_start, week_end = result['periods']['current_week']
    week_last = (date.fromisoformat(week_end) - timedelta(days=1)).isoformat()
    story = [p('Состояние бизнеса', 'title'),
             p(f"Отчёт за {result['report_date']} · День {result['target_day']} · UTC", 'small'),
             p(f'Недельное окно: {week_start} - {week_last}', 'small'), Spacer(1, 20)]
    summary = insights['summary']
    story.extend([box([p(summary['title'], 'h'), p(summary['text']), Spacer(1, 5),
                       p(CONFIDENCE[summary['confidence']] + ref(summary), 'small')]), Spacer(1, 18)])

    kpis = []
    for metric, title in [('revenue', 'Успешные платежи за неделю'),
                          ('avg_success_payment', 'Средний платёж за неделю'),
                          ('paying_subscriptions', 'Платящие подписки за неделю')]:
        entry = result['metrics']['current_week'][metric]
        valid = entry['value'] is not None and entry['status'] != 'unreliable'
        value = number(metric, entry['value']).removesuffix(',00') if valid else 'Нет данных'
        if valid and metric in ('revenue', 'avg_success_payment'):
            value += ' ₽'
        # В компактной карточке укрупняем только сумму; точное число есть в таблице.
        if valid and metric == 'revenue':
            value = f"{float(entry['value']) / 1_000_000:.2f}".replace('.', ',') + ' млн ₽'
        card = Table([[[p(title, 'small'), Spacer(1, 6), p(value, 'value')]]],
                     colWidths=[(doc.width - 16) / 3], cornerRadii=[12] * 4)
        card.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#17221B')),
            ('BOX', (0, 0), (-1, -1), 0.5, LINE),
            ('LEFTPADDING', (0, 0), (-1, -1), 10), ('RIGHTPADDING', (0, 0), (-1, -1), 8),
            ('TOPPADDING', (0, 0), (-1, -1), 12), ('BOTTOMPADDING', (0, 0), (-1, -1), 12)]))
        if kpis:
            kpis.append('')
        kpis.append(card)
    table = Table([kpis], colWidths=[(doc.width - 16) / 3, 8, (doc.width - 16) / 3, 8, (doc.width - 16) / 3])
    table.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'),
                               ('LEFTPADDING', (0, 0), (-1, -1), 0),
                               ('RIGHTPADDING', (0, 0), (-1, -1), 0)]))
    story.extend([table, Spacer(1, 22), p('Что говорят данные', 'h')])
    for i, item in enumerate(insights['findings'], 1):
        story.append(KeepTogether([
            p(f"0{i}  /  {item['title']}", 'sub'), Spacer(1, 4), p(item['text']),
            Spacer(1, 4), p(CONFIDENCE[item['confidence']] + ref(item), 'small'), Spacer(1, 15),
        ]))
    story.append(p('Выводы подготовлены ИИ по сохранённым расчётам. Причинные гипотезы требуют проверки.', 'small'))

    story.extend([PageBreak(), p('Показатели и динамика', 'title'),
                  p('День и неделя. Δ - абсолютное изменение к предыдущему периоду.', 'small'), Spacer(1, 12)])
    rows = [[p('Показатель', 'cell'), *(p(label, 'right') for label in ['День', 'Δ день', 'Неделя', 'Δ неделя'])]]
    for title, *values in metric_rows(result):
        rows.append([p(title, 'cell'), *(p(value, 'right') for value in values)])
    table = Table(rows, colWidths=[doc.width - 315, 80, 75, 85, 75], repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), PALE), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LINEBELOW', (0, 0), (-1, -1), 0.4, LINE),
        ('TOPPADDING', (0, 0), (-1, -1), 6), ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    story.extend([table, Spacer(1, 14), p('Последние 14 дней', 'h'),
                  daily_chart(result, doc.width, height=210, theme=CHART_THEME, font_path=fonts.text_path), Spacer(1, 10),
                  p('Что изменило сумму платежей за неделю', 'h')])
    factor = result['factor_analysis']
    if factor.get('contributions'):
        story.append(factor_chart(factor, doc.width, height=145, theme=CHART_THEME, font_path=fonts.text_path))
    else:
        story.append(p('Факторный анализ недоступен: ' + factor.get('reason', 'не хватает достоверных показателей.')))

    context = result.get('market_context')
    if context:
        story.extend([PageBreak(), p('Рынок и клиенты', 'title'),
                      p('Как меняются продуктовые траты и использование наших сервисов', 'small'), Spacer(1, 18)])
        lines = market_lines(result)
        if context.get('metrics'):
            story.extend([p(context['question'], 'h'), p(lines[0], 'small'), Spacer(1, 14)])
            rows = [[p(label, 'cell') for label in ['Показатель', 'Год назад', 'Сейчас', 'Изменение']]]
            rows.extend([[p(value, 'cell' if i == 0 else 'right') for i, value in enumerate(row)]
                         for row in market_rows(context)])
            table = Table(rows, colWidths=[doc.width - 270, 95, 95, 80], repeatRows=1)
            table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), PALE), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('LINEBELOW', (0, 0), (-1, -1), 0.4, LINE),
                ('TOPPADDING', (0, 0), (-1, -1), 9), ('BOTTOMPADDING', (0, 0), (-1, -1), 9),
            ]))
            story.extend([table, Spacer(1, 17)])
            lines = lines[1 + len(context['metrics']):]
        for line in lines:
            story.extend([p(line), Spacer(1, 8)])

    story.extend([PageBreak(), p('Решения и основания', 'title'),
                  p('Что проверить дальше', 'h')])
    for item in insights['actions']:
        story.extend([p(item['title'], 'sub'), p(item['text']),
                      p(CONFIDENCE[item['confidence']] + ref(item), 'small'), Spacer(1, 10)])

    checks = result['checks']
    passed = sum(check['status'] == 'pass' for check in checks)
    issues = [check for check in checks if check['status'] in ('warn', 'fail')]
    status = {'ok': 'данные пригодны для расчётов', 'warning': 'есть предупреждения',
              'unreliable': 'часть данных недостоверна'}.get(result['data_status'], result['data_status'])
    story.extend([Spacer(1, 7), p('Качество данных и внешний контекст', 'h'),
                  p(f'{status.capitalize()}. Успешных проверок: {passed} из {len(checks)}.')])
    for check in issues:
        story.append(p(f"{check['title']}: {check['message']}", 'small'))
    sources = result['external_context']
    sber = sources.get('sberindex') or {'status': 'missing'}
    if sber['status'] in ('ok', 'retrospective'):
        story.append(p(f"СберИндекс: продовольствие, неделя до {sber['week_end']} - "
                       f"{sber_percent(sber['change_yoy_percent'])}% к сопоставимой неделе прошлого года.", 'small'))
        story.append(p(f"Версия получена {sber['observed_at']}.", 'small'))
        if sber['status'] == 'retrospective':
            story.append(p('Данные получены после даты отчёта и могли быть пересмотрены. Это ретроспективный контекст.', 'small'))
    else:
        story.append(p('СберИндекс: нет данных за подходящий период.', 'small'))
    if sber.get('refresh_status') == 'unavailable':
        story.append(p('Обновление СберИндекса не удалось. Показаны сохранённые данные, если они есть.', 'small'))
    cbr = sources.get('cbr') or {}
    cbr_text = f"{cbr.get('rub_per_usd')} ₽ за USD на {cbr.get('rate_date')}" if cbr.get('status') == 'ok' else 'нет данных'
    story.append(p(f"ЦБ: {cbr_text}. Погода: {sources['weather_status']}. Календарь: {sources['calendar_status']}.", 'small'))

    story.extend([Spacer(1, 13), p('Факты, на которые ссылается ИИ', 'h')])
    for i, pointer in enumerate(references, 1):
        story.append(p(f'[{i}] {evidence_label(result, pointer)}', 'small'))
    story.extend([Spacer(1, 12), p('Как читать этот отчёт', 'h')])
    for text in result.get('limitations', []):
        story.append(p(text, 'small'))
    story.append(p('СберИндекс относится к рынку продовольствия, а платежи ПРАЙМ - к подписке. Темпы за разные периоды напрямую не сравниваются.', 'small'))

    def page(canvas, document):
        canvas.saveState()
        canvas.setFillAlpha(1)
        canvas.setStrokeAlpha(1)
        canvas.setFillColor(BACKGROUND)
        canvas.rect(0, 0, A4[0], A4[1], fill=1, stroke=0)
        if document.page == 1:
            # Мягкий зелёный ореол - мотив hero-блока СберИндекса.
            for radius, color in ((185, '#101A13'), (150, '#122218'), (110, '#14291C')):
                canvas.setFillColor(colors.HexColor(color))
                canvas.circle(A4[0] + 25, A4[1] - 60, radius, fill=1, stroke=0)
        canvas.setFillColor(GREEN)
        canvas.roundRect(40, A4[1] - 33, 6, 6, 3, fill=1, stroke=0)
        canvas.setFont(BOLD_FONT, 9)
        canvas.drawString(53, A4[1] - 32, 'ПРАЙМ  /  БИЗНЕС-ОБЗОР')
        canvas.setFillColor(MUTED)
        canvas.setFont(REGULAR_FONT, 8)
        canvas.drawRightString(A4[0] - 40, A4[1] - 29, result['report_date'])
        canvas.setStrokeColor(LINE)
        canvas.line(40, 31, A4[0] - 40, 31)
        canvas.drawString(40, 19, 'Учебный проект ПРАЙМ · Аналитика и ИИ-выводы')
        canvas.drawRightString(A4[0] - 40, 19, f'{document.page}')
        canvas.restoreState()

    doc.build(story, onFirstPage=page, onLaterPages=page)
    return output.getvalue()
