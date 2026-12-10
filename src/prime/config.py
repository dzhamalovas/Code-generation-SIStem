"""Подключение к учебной базе ПРАЙМ.

Строка подключения живёт в файле .env, а не в коде. Причина простая:
ноутбук вы покажете преподавателю, выложите на GitHub, отправите
однокурснику — и пароль поедет вместе с ним. Файл .env закрыт
в .gitignore и не уедет никуда.
"""

import os

from dotenv import find_dotenv, load_dotenv
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class DatabaseConfigError(RuntimeError):
    """Ошибка настройки, текст которой можно показать без раскрытия секрета."""


def get_engine() -> Engine:
    """Вернуть движок SQLAlchemy к базе ПРАЙМ.

    Файл .env ищется вверх по дереву от текущей папки, поэтому функция
    работает и из корня проекта, и из notebooks/.
    """
    load_dotenv(find_dotenv(usecwd=True))

    dsn = os.environ.get("PRIME_DSN")
    if not dsn:
        raise DatabaseConfigError(
            "Не найдена переменная PRIME_DSN. "
            "Скопируйте .env.example в .env и впишите строку, "
            "которую выдал бот курса по команде /db."
        )

    try:
        url = make_url(dsn)
    except (ArgumentError, ValueError):
        raise DatabaseConfigError(
            "Некорректный формат PRIME_DSN. Скопируйте строку подключения целиком из /db бота курса в .env."
        ) from None
    if url.username == "ЛОГИН" or url.password == "ПАРОЛЬ":
        raise DatabaseConfigError(
            "В PRIME_DSN остались шаблонные ЛОГИН или ПАРОЛЬ. "
            "Замените значение в .env полной строкой подключения из /db бота курса."
        )
    return create_engine(url)
