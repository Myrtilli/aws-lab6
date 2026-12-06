"""Створює на RDS три бази (shop, warehouse, bank) і для кожної — окремого користувача,
який має права лише на свою базу. Так сервіс фізично не може читати чужі таблиці.
Запускається один раз з user data інстансу Магазину; параметри — зі змінних середовища."""
import os

import pymysql

c = pymysql.connect(host=os.environ["DB_HOST"], user=os.environ["MASTER_USER"],
                    password=os.environ["MASTER_PASSWORD"], autocommit=True, connect_timeout=5)
with c.cursor() as cur:
    for svc in ("shop", "warehouse", "bank"):
        user, pwd = f"{svc}_svc", os.environ[f"{svc.upper()}_DB_PASSWORD"]
        cur.execute(f"CREATE DATABASE IF NOT EXISTS {svc} CHARACTER SET utf8mb4")
        cur.execute(f"CREATE USER IF NOT EXISTS '{user}'@'%%' IDENTIFIED BY %s", (pwd,))
        cur.execute(f"ALTER USER '{user}'@'%%' IDENTIFIED BY %s", (pwd,))
        cur.execute(f"GRANT ALL PRIVILEGES ON {svc}.* TO '{user}'@'%'")
        print("database and user ready:", svc, user)
    # користувач для резервного копіювання (лише читання)
    bu, bp = os.environ["BACKUP_USER"], os.environ["BACKUP_PASSWORD"]
    cur.execute(f"CREATE USER IF NOT EXISTS '{bu}'@'%%' IDENTIFIED BY %s", (bp,))
    for svc in ("shop", "warehouse", "bank"):
        cur.execute(f"GRANT SELECT, LOCK TABLES, SHOW VIEW ON {svc}.* TO '{bu}'@'%'")
c.close()
