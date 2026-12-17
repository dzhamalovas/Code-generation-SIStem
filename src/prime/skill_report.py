"""Экспорт проверенных расчётов и сборка PDF с выводами агента без вызова LLM API."""

import argparse
from datetime import date
from hashlib import sha256
import json
import math
from pathlib import Path
import re

from prime.analysis import read_analysis
from prime.quality import report_view
from prime.reporting import write_report


def data_hash(result: dict) -> str:
    raw = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode()).hexdigest()


def resolve(result: dict, pointer: str):
    """Прочитать скаляр по JSON Pointer; не принимать пустые/отсутствующие данные."""
    if not isinstance(pointer, str) or not pointer.startswith('/'):
        raise ValueError('Ссылка на факт должна быть JSON Pointer, начинающимся с /')
    tokens = pointer[1:].split('/')
    if any(re.search(r'~(?:[^01]|$)', token) for token in tokens):
        raise ValueError('Некорректное экранирование JSON Pointer')
    tokens = [token.replace('~1', '/').replace('~0', '~') for token in tokens]
    if any(token in ('observed', 'observed_revenue') for token in tokens):
        raise ValueError('Диагностические observed нельзя использовать как бизнес-факт')
    value = result
    try:
        for token in tokens:
            if isinstance(value, list):
                if not re.fullmatch(r'0|[1-9][0-9]*', token):
                    raise ValueError('Некорректный индекс JSON Pointer')
                value = value[int(token)]
            else:
                value = value[token]
    except (KeyError, IndexError, ValueError, TypeError):
        raise ValueError(f'В расчётах нет факта {pointer}') from None
    if value is None or not isinstance(value, (str, int, float, bool)):
        raise ValueError(f'Факт {pointer} не содержит доступного скалярного значения')
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f'Факт {pointer} содержит неконечное значение')
    # Диагностические observed нельзя выдавать за достоверный бизнес-показатель.
    if tokens[0] == 'metrics':
        if len(tokens) != 4 or tokens[3] != 'value':
            raise ValueError('Ссылаться на метрику можно только через её value')
        if result['metrics'][tokens[1]][tokens[2]]['status'] not in ('ok', 'warning'):
            raise ValueError(f'Недостоверная метрика: {pointer}')
    if tokens[0] == 'daily_series':
        if len(tokens) != 3:
            raise ValueError('Ссылка на дневной ряд должна вести на скаляр дня')
        row = result['daily_series'][int(tokens[1])]
        if tokens[2] in result['metric_titles'] and row.get('reliable') is not True:
            raise ValueError(f'Недостоверный день: {pointer}')
    if tokens[0] == 'factor_analysis' and tokens[1:] not in (['status'], ['reason']):
        if result['factor_analysis']['status'] not in ('ok', 'warning'):
            raise ValueError(f'Недостоверный факторный анализ: {pointer}')
    if tokens[:2] == ['market_context', 'metrics']:
        if (len(tokens) != 4 or tokens[3] not in ('current', 'previous', 'yoy_percent', 'delta_pp')
                or result['market_context']['status'] not in ('ok', 'warning')):
            raise ValueError(f'Недостоверный показатель контекста: {pointer}')
    return value


def validate_insights(result: dict, insights: dict) -> dict:
    """Связать текст с датой, версией расчётов и существующими фактами.

    Смысл утверждений проверяет агент; наличие ссылок не доказывает причинность.
    """
    if not isinstance(insights, dict):
        raise ValueError('Корень файла выводов должен быть объектом')
    if insights.get('report_date') != result['report_date']:
        raise ValueError('Выводы относятся к другой дате отчёта')
    if insights.get('data_sha256') != data_hash(result):
        raise ValueError('Выводы относятся к другой версии расчётов')
    findings = insights.get('findings')
    actions = insights.get('actions')
    if not isinstance(findings, list) or not 1 <= len(findings) <= 4:
        raise ValueError('Нужно от одного до четырёх выводов')
    if not isinstance(actions, list) or not 1 <= len(actions) <= 3:
        raise ValueError('Нужно от одного до трёх действий')
    for item in [insights.get('summary'), *findings, *actions]:
        if not isinstance(item, dict):
            raise ValueError('Вывод или действие должны быть объектом')
        for key, limit in (('title', 110), ('text', 650)):
            if not isinstance(item.get(key), str) or not item[key].strip() or len(item[key]) > limit:
                raise ValueError(f'Поле {key} пусто или слишком длинное')
        if item.get('confidence') not in ('high', 'medium', 'low'):
            raise ValueError('Укажите confidence: high, medium или low')
        evidence = item.get('evidence')
        if not isinstance(evidence, list) or not 1 <= len(evidence) <= 5:
            raise ValueError('Каждому выводу нужны от одной до пяти ссылок на факты')
        for pointer in evidence:
            resolve(result, pointer)
    return insights


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    export = commands.add_parser('export', help='Экспортировать сохранённые расчёты для агента')
    export.add_argument('--date', type=date.fromisoformat, required=True)
    export.add_argument('--storage', type=Path, default=Path('data/prime.sqlite3'))
    export.add_argument('--output', type=Path, required=True)
    render = commands.add_parser('render', help='Проверить выводы и собрать PDF')
    render.add_argument('--data', type=Path, required=True)
    render.add_argument('--insights', type=Path, required=True)
    render.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'render' and args.output.resolve() in (args.data.resolve(), args.insights.resolve()):
        parser.error('PDF не должен перезаписывать исходные расчёты или выводы')
    if args.command == 'export' and args.output.resolve() == args.storage.resolve():
        parser.error('Экспорт не должен перезаписывать SQLite')
    try:
        if args.command == 'export':
            if not args.storage.is_file():
                raise ValueError('SQLite не найдена. Сначала сформируйте отчёт командой prime report')
            result = read_analysis(args.storage, args.date)
            if result is None:
                raise ValueError('За эту дату нет расчётов. Сначала выполните prime report')
            result = report_view(result)
            bundle = {'schema_version': 1, 'data_sha256': data_hash(result), 'result': result}
            write_report(args.output, json.dumps(bundle, ensure_ascii=False, indent=2))
        else:
            from prime.skill_report_pdf import format_skill_pdf

            bundle = json.loads(args.data.read_text(encoding='utf-8'))
            if not isinstance(bundle, dict) or not isinstance(bundle.get('result'), dict):
                raise ValueError('Неверный формат экспорта расчётов')
            result = bundle['result']
            if bundle.get('schema_version') != 1 or bundle.get('data_sha256') != data_hash(result):
                raise ValueError('Неверная версия или повреждённый экспорт расчётов')
            insights = json.loads(args.insights.read_text(encoding='utf-8'))
            validate_insights(result, insights)
            write_report(args.output, format_skill_pdf(result, insights))
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, f'Не удалось собрать отчёт: {exc}\n')
    print(f'Сохранено: {args.output}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
