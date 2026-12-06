"""Спільні допоміжні функції для трьох сервісів (Магазин, Склад, Банк).

Усі параметри підключення беруться зі змінних середовища (див. /etc/<service>.env),
у коді немає жодного пароля чи адреси.
"""
import functools
import logging
import os
import random
import sys
import time

import pymysql

logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(threadName)s] %(message)s",
)


def log(name):
    return logging.getLogger(name)


def env(name, default=None):
    v = os.getenv(name, default)
    if v is None:
        raise RuntimeError(f"environment variable {name} is not set")
    return v


def connect(autocommit=True):
    """Нове з'єднання з власною базою сервісу (DB_NAME) під власним користувачем.

    На кожен HTTP-запит береться окреме з'єднання: Flask обробляє запити в різних
    потоках, а одне з'єднання PyMySQL не можна ділити між потоками.
    """
    return pymysql.connect(
        host=env("DB_HOST"),
        port=int(env("DB_PORT", "3306")),
        user=env("DB_USER"),
        password=env("DB_PASSWORD"),
        database=env("DB_NAME"),
        autocommit=autocommit,
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=5,
        # READ COMMITTED: без gap-блокувань InnoDB, які при REPEATABLE READ
        # (типово в MySQL) дають взаємоблокування на SELECT ... FOR UPDATE + INSERT
        init_command="SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED",
    )


DEADLOCK_CODES = (1213, 1205)  # Deadlock found / Lock wait timeout exceeded


def retry_on_deadlock(fn, attempts=5):
    """Повторює обробник, якщо СУБД скасувала транзакцію через взаємоблокування.

    MySQL сам відкочує транзакцію-«жертву» і радить її перезапустити — так і робимо,
    з невеликою випадковою паузою, щоб паралельні запити розійшлися в часі.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        for i in range(attempts):
            try:
                return fn(*args, **kwargs)
            except pymysql.err.OperationalError as e:
                if e.args[0] not in DEADLOCK_CODES or i == attempts - 1:
                    raise
                logging.getLogger("db").warning("%s: %s, retry %d", fn.__name__, e.args[1], i + 1)
                time.sleep(random.uniform(0.01, 0.05) * (i + 1))
    return wrapper


def wait_for_db(logger, attempts=60):
    """При старті інстансу RDS або користувач БД можуть бути ще не готові — чекаємо."""
    for i in range(attempts):
        try:
            c = connect()
            c.close()
            return
        except Exception as e:  # noqa: BLE001
            logger.warning("DB not ready yet (%s), retry %d", e, i + 1)
            time.sleep(5)
    raise SystemExit("database is not reachable")


def run_ddl(statements):
    c = connect()
    try:
        with c.cursor() as cur:
            for s in statements:
                cur.execute(s)
    finally:
        c.close()
