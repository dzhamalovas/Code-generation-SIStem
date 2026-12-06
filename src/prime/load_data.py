"""Ручная загрузка данных до появления общего интерфейса мониторинга."""

import argparse
from datetime import date
import logging
import os
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

from prime.data import load_snapshot


def main():
    load_dotenv(find_dotenv(usecwd=True))
    parser = argparse.ArgumentParser(description="Загрузить агрегаты ПРАЙМ за две недели до даты отчёта")
    parser.add_argument("--date", required=True, type=date.fromisoformat, help="Дата отчёта, ГГГГ-ММ-ДД")
    parser.add_argument("--storage", default="data/prime.sqlite3", help="Путь к SQLite")
    parser.add_argument("--schema", default=os.environ.get("PRIME_SCHEMA", "prime"), help="Схема учебной базы")
    args = parser.parse_args()
    Path("logs").mkdir(exist_ok=True)
    logging.basicConfig(filename="logs/data.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        result = load_snapshot(args.date, path=args.storage, schema=args.schema)
    except (ValueError, RuntimeError, OSError) as exc:
        logging.error("Загрузка не выполнена: %s", type(exc).__name__)
        parser.exit(1, f"Загрузка не выполнена: {type(exc).__name__}. См. logs/data.log.\n")
    print(f"Данные отчёта за {args.date} сохранены в {args.storage}; "
          f"ЦБ: {result['external']['status']}; Open-Meteo: {result['weather']['status']}; "
          f"календарь: {result['calendar']['status']}.")


if __name__ == "__main__":
    main()
