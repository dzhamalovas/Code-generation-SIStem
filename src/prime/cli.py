"""Команды исторического мониторинга ПРАЙМ."""

import argparse
from contextlib import closing
from datetime import date, timedelta
import logging
import os
from pathlib import Path
import sqlite3
import sys

from dotenv import find_dotenv, load_dotenv

from prime.analysis import analyze, write_analysis
from prime.bot import Bot
from prime.bot_members import Members
from prime.config import DatabaseConfigError
from prime.data import FIRST_REPORT_DATE, LAST_REPORT_DATE, collect_snapshot
from prime.report_pdf import format_pdf
from prime.reporting import format_report, write_report
from prime.market_context import GROCERY_CATEGORY
from prime.sberindex import SberIndexError, download_weekly, refresh_weekly, report_context, store_vintage
from prime.storage import read_snapshot_from, write_snapshot
from prime.telegram import (TelegramError, TelegramSettings, admin_user_id, bot_token, configured_chat_id,
                            deliver_alert, deliver_report, deliver_report_pdf)
from prime.telegram_format import format_telegram_alert, format_telegram_report


logger = logging.getLogger(__name__)
LOG_FILE = Path("logs/prime.log")
ONE_DAY = timedelta(days=1)


def report_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Укажите дату в формате ГГГГ-ММ-ДД") from None
    if parsed.isoformat() != value:
        raise argparse.ArgumentTypeError("Укажите дату в формате ГГГГ-ММ-ДД")
    if not FIRST_REPORT_DATE <= parsed <= LAST_REPORT_DATE:
        raise argparse.ArgumentTypeError(f"Дата отчёта должна быть в диапазоне {FIRST_REPORT_DATE} — {LAST_REPORT_DATE}")
    return parsed


def process_date(conn: sqlite3.Connection, day: date, schema: str, sber_refresh: dict | None = None) -> dict:
    """Загрузить срез и записать аналитику внутри уже начатой транзакции."""
    logger.info("Начата обработка отчёта за %s", day)
    grocery = report_context(conn, day, category=GROCERY_CATEGORY)
    options = ({"market_week_end": date.fromisoformat(grocery["week_end"])}
               if grocery.get("status") in ("ok", "retrospective") else {})
    snapshot = collect_snapshot(day, schema=schema, **options)
    snapshot["sber_grocery"] = {**grocery, **(sber_refresh or {})}
    snapshot["sberindex"] = report_context(conn, day)
    snapshot["sberindex"].update(sber_refresh or {})
    write_snapshot(conn, day, snapshot)
    # Аналитика читает тот же JSON-формат, который использует отдельный модуль analysis.
    snapshot = read_snapshot_from(conn, day)
    result, evaluations = analyze(snapshot, conn=conn)
    write_analysis(conn, result, evaluations)
    return result


def log_saved(result: dict) -> None:
    checks = {}
    for check in result["checks"]:
        status = check["status"]
        checks[status] = checks.get(status, 0) + 1
    sources = result["external_context"]
    logger.info("Отчёт за %s сохранён. Данные %s, проверки %s, новых инцидентов %s. ЦБ %s, погода %s, календарь %s, СберИндекс %s",
                result["report_date"], result["data_status"], checks, len(result["alerts_to_send"]),
                (sources["cbr"] or {}).get("status"), sources["weather_status"], sources["calendar_status"],
                sources.get("sberindex"))


def save_replay_progress(conn: sqlite3.Connection, day: date) -> None:
    conn.execute("INSERT INTO replay_progress (id, last_completed) VALUES (1, ?) "
                 "ON CONFLICT(id) DO UPDATE SET last_completed = excluded.last_completed", (day.isoformat(),))


def replay(conn: sqlite3.Connection, schema: str, sber_refresh: dict | None = None) -> dict | None:
    with conn:
        # Выбор даты и запись прогресса держат одну блокировку записи SQLite.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS replay_progress ("
                     "id INTEGER PRIMARY KEY CHECK (id = 1), last_completed TEXT NOT NULL)")
        row = conn.execute("SELECT last_completed FROM replay_progress WHERE id = 1").fetchone()
        if row:
            day = date.fromisoformat(row[0]) + ONE_DAY
        else:
            start = os.environ.get("PRIME_REPLAY_START_DATE")
            if not start:
                raise argparse.ArgumentTypeError("Задайте PRIME_REPLAY_START_DATE в .env для первого запуска replay")
            day = report_date(start)
        if day > LAST_REPORT_DATE:
            logger.info("История закончилась после отчёта за %s", LAST_REPORT_DATE)
            return None
        result = process_date(conn, day, schema, sber_refresh)
        save_replay_progress(conn, day)
    log_saved(result)
    logger.info("Прогресс replay сохранён за %s", day)
    return result


def run_date(conn: sqlite3.Connection, day: date, schema: str, sber_refresh: dict | None = None) -> dict:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        result = process_date(conn, day, schema, sber_refresh)
    log_saved(result)
    return result


def send_telegram(conn: sqlite3.Connection, settings: TelegramSettings, result: dict,
                  pdf: bytes | None = None) -> None:
    day = result["report_date"]
    errors = []
    try:
        if deliver_report(conn, settings, day, format_telegram_report(result)):
            print(f"Отчёт за {day} отправлен в Telegram.")
        else:
            print(f"Отчёт за {day} уже отправлен в Telegram.")
    except TelegramError as exc:
        errors.append(f"Отчёт за {day} — {exc}")
    else:
        try:
            if pdf is None:
                pdf = format_pdf(result)
        except Exception as exc:
            logger.error("Ошибка формирования PDF за %s (%s)", day, type(exc).__name__)
            errors.append(f"Не удалось сформировать PDF за {day}. См. logs/prime.log.")
        else:
            try:
                if deliver_report_pdf(conn, settings, day, pdf):
                    print(f"PDF за {day} отправлен в Telegram.")
            except TelegramError as exc:
                errors.append(f"PDF за {day} — {exc}")

    for alert in result["alerts_to_send"]:
        title = alert["title"]
        try:
            if deliver_alert(conn, settings, alert["incident_id"], format_telegram_alert(result, alert)):
                print(f"Алёрт отправлен в Telegram — {title}.")
            else:
                print(f"Алёрт уже отправлен в Telegram — {title}.")
        except TelegramError as exc:
            errors.append(f"Алёрт «{title}» — {exc}")

    if errors:
        raise TelegramError("\n".join(errors))


def send_replay_telegram(conn: sqlite3.Connection, token: str, configured_chat: int | None,
                         result: dict) -> None:
    recipients = Members(conn).recipients(configured_chat)
    if not recipients:
        print("Отчёт сохранён. Получателей рассылки Telegram пока нет.")
        return

    pdf = None
    if len(recipients) > 1:
        try:
            pdf = format_pdf(result)
        except Exception as exc:
            logger.warning("Не удалось подготовить общий PDF (%s)", type(exc).__name__)

    errors = []
    for chat_id in recipients:
        try:
            send_telegram(conn, TelegramSettings(token, chat_id), result, pdf)
        except TelegramError as exc:
            errors.append(f"Чат {chat_id} — {exc}")
    if errors:
        raise TelegramError("\n".join(errors))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Исторический мониторинг ПРАЙМ")
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("report", help="Сформировать отчёт за указанную дату")
    report.add_argument("--date", required=True, type=report_date, help="Дата отчёта, ГГГГ-ММ-ДД")
    report.add_argument("--output", type=Path, help="Записать отчёт в файл. Для PDF укажите имя с расширением .pdf")
    replay_command = commands.add_parser("replay", help="Обработать следующую дату истории")
    for command in (report, replay_command):
        command.add_argument("--telegram", action="store_true", help="Отправить отчёт и новые алёрты в Telegram")
    backfill = commands.add_parser("backfill", help="Пересчитать период и сохранить результаты в SQLite")
    backfill.add_argument("--start", required=True, type=report_date, help="Первая дата отчёта включительно")
    backfill.add_argument("--end", required=True, type=report_date, help="Последняя дата отчёта включительно")
    sber = commands.add_parser("sber-sync", help="Сохранить текущую выгрузку СберИндекса")
    sber.add_argument("--file", type=Path, help="Импортировать уже скачанный CSV вместо запроса")
    sber.add_argument("--storage", type=Path, default=Path("data/prime.sqlite3"), help="Путь к SQLite")
    bot = commands.add_parser("bot", help="Запустить личное меню и приём заявок в Telegram")
    bot.add_argument("--storage", type=Path, default=Path("data/prime.sqlite3"), help="Путь к SQLite")
    for command in (report, replay_command, backfill):
        command.add_argument("--storage", type=Path, default=Path("data/prime.sqlite3"), help="Путь к SQLite")
        command.add_argument("--schema", default=os.environ.get("PRIME_SCHEMA", "prime"), help="Схема учебной базы")
    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv(find_dotenv(usecwd=True))
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "backfill" and args.start > args.end:
        parser.error("Дата --start должна быть не позже --end")
    if args.command == "report" and args.output:
        if args.output.resolve() in (args.storage.resolve(), LOG_FILE.resolve()):
            parser.error("Путь --output должен отличаться от файлов SQLite и журнала")

    # При перенаправлении вывода на Windows консольная кодировка может не содержать знак рубля.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(filename=LOG_FILE, level=logging.INFO, encoding="utf-8",
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        source = " через launchd" if os.environ.get("PRIME_LAUNCH_SOURCE") == "launchd" else ""
        logger.info("Запуск команды %s%s", args.command, source)
        if args.command == "sber-sync":
            raw = args.file.read_bytes() if args.file else download_weekly()
            args.storage.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(args.storage)) as conn, conn:
                saved = store_vintage(conn, raw)
            logger.info("СберИндекс сохранён: %s строк, время получения %s", saved["rows"], saved["observed_at"])
            print(f"СберИндекс: сохранено {saved['rows']} строк; версия получена {saved['observed_at']}.")
            return 0
        telegram = TelegramSettings.from_env() if args.command == "report" and args.telegram else None
        replay_token = bot_token() if args.command == "replay" and args.telegram else None
        replay_chat = configured_chat_id() if replay_token else None
        if args.command == "bot":
            token = bot_token()
            admin = admin_user_id()
            chat = configured_chat_id()
            args.storage.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(args.storage)) as conn:
                print("Бот ПРАЙМ запущен. Для остановки нажмите Ctrl+C.", flush=True)
                try:
                    Bot(conn, token, admin, chat).poll()
                except KeyboardInterrupt:
                    print("Бот остановлен.")
            return 0
        args.storage.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(args.storage)) as conn:
            # Одна загрузка на команду, в том числе на весь период backfill.
            # Кэш внешнего источника сохраняется отдельно от транзакции отчёта.
            with conn:
                sber_refresh = refresh_weekly(conn)
            if args.command == "backfill":
                for offset in range((args.end - args.start).days + 1):
                    run_date(conn, args.start + timedelta(days=offset), args.schema, sber_refresh)
                print(f"Пересчёт завершён. Отчёты за {args.start} — {args.end} сохранены в SQLite.")
                return 0
            if args.command == "report":
                result = run_date(conn, args.date, args.schema, sber_refresh)
            else:
                result = replay(conn, args.schema, sber_refresh)

            if result is None:
                print(f"История закончилась. Последняя доступная дата отчёта — {LAST_REPORT_DATE}.")
                return 0

            pdf = None
            if args.command == "report" and args.output:
                if args.output.suffix.lower() == ".pdf":
                    pdf = format_pdf(result)
                    write_report(args.output, pdf)
                else:
                    write_report(args.output, format_report(result))
                print(f"Отчёт за {result['report_date']} записан в {args.output}.")
            elif telegram is None and replay_token is None:
                print(format_report(result))

            if telegram is not None:
                send_telegram(conn, telegram, result, pdf)
            elif replay_token is not None:
                send_replay_telegram(conn, replay_token, replay_chat, result)
    except argparse.ArgumentTypeError as exc:
        logger.error("Команда %s не запущена из-за настройки даты", args.command)
        print(str(exc), file=sys.stderr)
        return 2
    except DatabaseConfigError as exc:
        logger.error("Команда %s не запущена из-за настройки PRIME_DSN", args.command)
        print(str(exc), file=sys.stderr)
        return 2
    except TelegramError as exc:
        logger.error("Команда %s не завершила отправку в Telegram (%s)", args.command, type(exc).__name__)
        print(str(exc), file=sys.stderr)
        return 1
    except SberIndexError as exc:
        logger.error("СберИндекс: %s", exc)
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        # Текст исключения библиотеки может содержать URL подключения или параметры запроса.
        logger.error("Команда %s завершилась ошибкой (%s)", args.command, type(exc).__name__)
        if isinstance(exc, sqlite3.Error) and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY:
            print("SQLite занята другим запуском. Повторите команду после его завершения.", file=sys.stderr)
        else:
            print(f"Команда {args.command} завершилась ошибкой ({type(exc).__name__}). См. {LOG_FILE}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
