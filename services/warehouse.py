"""Склад (порт 8081) — облік залишків товару. Учасник 2PC.

Внутрішній API:
  рівень 1:  POST /reserve {order_id, product, qty}  -> 200 | 409
             POST /release {order_id}                 -> 200
  рівень 2:  POST /tx/<tx_id>/prepare {product, qty}  -> {"vote": "YES"|"NO", ...}
             POST /tx/<tx_id>/commit                  -> {"state": "COMMITTED"}
             POST /tx/<tx_id>/abort                   -> {"state": "ABORTED"}
             GET  /tx/<tx_id>                         -> {"state": ...} | 404
             GET  /tx?state=PREPARED                  -> список транзакцій
  службові:  GET /stock, GET /health, POST /admin/reset, POST /admin/naive {"naive": bool}

Доступ до порту 8081 дозволений лише з security group Магазину.
"""
import time

import pymysql
from flask import Flask, jsonify, request

from common import connect, log, retry_on_deadlock, run_ddl, wait_for_db

L = log("warehouse")
app = Flask(__name__)
app.json.sort_keys = False  # зберігати порядок полів (u1..u20)

INITIAL = [("p1", "Зарядна станція", 1000, 10)]
NAIVE = {"on": False}  # «наївний» режим для сценарію 1.2 (SELECT, пауза 0.2 с, UPDATE)

DDL = [
    """CREATE TABLE IF NOT EXISTS stock (
         product VARCHAR(32) PRIMARY KEY,
         name    VARCHAR(100) NOT NULL,
         price   INT NOT NULL,
         qty     INT NOT NULL
       ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS reservations (
         order_id VARCHAR(64) PRIMARY KEY,
         product  VARCHAR(32) NOT NULL,
         qty      INT NOT NULL,
         state    ENUM('RESERVED','RELEASED') NOT NULL,
         created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
       ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS tx (
         tx_id   VARCHAR(64) PRIMARY KEY,
         product VARCHAR(32),
         qty     INT,
         state   ENUM('PREPARED','COMMITTED','ABORTED') NOT NULL,
         reason  VARCHAR(32),
         updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
       ) ENGINE=InnoDB""",
]


def reset_data():
    c = connect()
    with c.cursor() as cur:
        cur.execute("DELETE FROM reservations")
        cur.execute("DELETE FROM tx")
        cur.execute("DELETE FROM stock")
        cur.executemany("INSERT INTO stock (product,name,price,qty) VALUES (%s,%s,%s,%s)", INITIAL)
    c.close()


def take_stock(cur, product, qty):
    """Списати qty одиниць товару. Повертає True, якщо вистачило.

    Правильна версія — ОДИН атомарний UPDATE з умовою qty >= :qty. InnoDB блокує рядок
    на час UPDATE і перевіряє умову на останній зафіксованій версії, тому два покупці
    не можуть одночасно пройти перевірку для останньої одиниці товару.
    """
    if NAIVE["on"]:
        # check-then-act: окремі SELECT і UPDATE з паузою — між ними встигають інші запити
        cur.execute("SELECT qty FROM stock WHERE product=%s", (product,))
        row = cur.fetchone()
        if not row or row["qty"] < qty:
            return False
        time.sleep(0.2)
        cur.execute("UPDATE stock SET qty = qty - %s WHERE product=%s", (qty, product))
        return True
    cur.execute(
        "UPDATE stock SET qty = qty - %s WHERE product = %s AND qty >= %s",
        (qty, product, qty),
    )
    return cur.rowcount == 1


# ---------------------------------------------------------------- рівень 1
@app.post("/reserve")
@retry_on_deadlock
def reserve():
    b = request.get_json(force=True)
    oid, product, qty = b["order_id"], b["product"], int(b["qty"])
    c = connect(autocommit=False)
    try:
        with c.cursor() as cur:
            if not take_stock(cur, product, qty):
                c.rollback()
                L.info("reserve %s: %s x%d -> out_of_stock", oid, product, qty)
                return jsonify(error="out_of_stock"), 409
            cur.execute(
                "INSERT INTO reservations (order_id,product,qty,state) VALUES (%s,%s,%s,'RESERVED')",
                (oid, product, qty),
            )
        c.commit()
        L.info("reserve %s: %s x%d -> RESERVED", oid, product, qty)
        return jsonify(order_id=oid, state="RESERVED")
    finally:
        c.close()


@app.post("/release")
@retry_on_deadlock
def release():
    oid = request.get_json(force=True)["order_id"]
    c = connect(autocommit=False)
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM reservations WHERE order_id=%s FOR UPDATE", (oid,))
            r = cur.fetchone()
            if r and r["state"] == "RESERVED":
                cur.execute("UPDATE stock SET qty = qty + %s WHERE product=%s", (r["qty"], r["product"]))
                cur.execute("UPDATE reservations SET state='RELEASED' WHERE order_id=%s", (oid,))
        c.commit()
        L.info("release %s -> RELEASED", oid)
        return jsonify(order_id=oid, state="RELEASED")
    finally:
        c.close()


# ---------------------------------------------------------------- рівень 2 (2PC)
def tx_state(cur, tx_id, lock=False):
    cur.execute("SELECT * FROM tx WHERE tx_id=%s" + (" FOR UPDATE" if lock else ""), (tx_id,))
    return cur.fetchone()


@app.post("/tx/<tx_id>/prepare")
@retry_on_deadlock
def prepare(tx_id):
    b = request.get_json(force=True)
    product, qty = b["product"], int(b["qty"])
    c = connect(autocommit=False)
    try:
        with c.cursor() as cur:
            t = tx_state(cur, tx_id, lock=True)
            if t:  # повторний prepare або транзакцію вже скасовано (abort прийшов раніше)
                c.rollback()
                if t["state"] == "ABORTED":
                    return jsonify(vote="NO", reason=t["reason"] or "aborted")
                return jsonify(vote="YES")
            # запис-резерв: товар списується одразу, рядок tx у стані PREPARED
            # зберігається в тій самій локальній транзакції — переживе перезапуск
            if take_stock(cur, product, qty):
                cur.execute(
                    "INSERT INTO tx (tx_id,product,qty,state) VALUES (%s,%s,%s,'PREPARED')",
                    (tx_id, product, qty),
                )
                vote = {"vote": "YES"}
            else:
                cur.execute(
                    "INSERT INTO tx (tx_id,product,qty,state,reason) VALUES (%s,%s,%s,'ABORTED','out_of_stock')",
                    (tx_id, product, qty),
                )
                vote = {"vote": "NO", "reason": "out_of_stock"}
        c.commit()
        L.info("tx %s PREPARE %s x%d -> vote %s", tx_id, product, qty, vote["vote"])
        return jsonify(vote)
    except pymysql.err.IntegrityError:  # паралельний дубль prepare для того ж tx_id
        c.rollback()
        return jsonify(vote="YES")
    finally:
        c.close()


@app.post("/tx/<tx_id>/commit")
@retry_on_deadlock
def commit(tx_id):
    c = connect(autocommit=False)
    try:
        with c.cursor() as cur:
            t = tx_state(cur, tx_id, lock=True)
            if not t:
                c.rollback()
                return jsonify(error="unknown transaction"), 404
            if t["state"] == "PREPARED":
                cur.execute("UPDATE tx SET state='COMMITTED' WHERE tx_id=%s", (tx_id,))
                state = "COMMITTED"
            else:  # повторний commit нічого не змінює
                state = t["state"]
        c.commit()
        L.info("tx %s COMMIT -> %s", tx_id, state)
        return jsonify(state=state)
    finally:
        c.close()


@app.post("/tx/<tx_id>/abort")
@retry_on_deadlock
def abort(tx_id):
    c = connect(autocommit=False)
    try:
        with c.cursor() as cur:
            t = tx_state(cur, tx_id, lock=True)
            if not t:
                # prepare ще не дійшов (або загубився): запам'ятовуємо ABORTED,
                # щоб запізнілий prepare нічого не зарезервував
                cur.execute("INSERT INTO tx (tx_id,state,reason) VALUES (%s,'ABORTED','aborted')", (tx_id,))
                state = "ABORTED"
            elif t["state"] == "PREPARED":
                cur.execute("UPDATE stock SET qty = qty + %s WHERE product=%s", (t["qty"], t["product"]))
                cur.execute("UPDATE tx SET state='ABORTED' WHERE tx_id=%s", (tx_id,))
                state = "ABORTED"
            else:
                state = t["state"]
        c.commit()
        L.info("tx %s ABORT -> %s", tx_id, state)
        return jsonify(state=state)
    finally:
        c.close()


@app.get("/tx/<tx_id>")
def get_tx(tx_id):
    c = connect()
    with c.cursor() as cur:
        t = tx_state(cur, tx_id)
    c.close()
    if not t:
        return jsonify(error="unknown transaction"), 404
    return jsonify(tx_id=tx_id, state=t["state"], product=t["product"], qty=t["qty"], reason=t["reason"])


@app.get("/tx")
def list_tx():
    state = request.args.get("state")
    c = connect()
    with c.cursor() as cur:
        if state:
            cur.execute("SELECT tx_id,state,product,qty FROM tx WHERE state=%s", (state,))
        else:
            cur.execute("SELECT tx_id,state,product,qty FROM tx")
        rows = cur.fetchall()
    c.close()
    return jsonify(rows)


# ---------------------------------------------------------------- службові
@app.get("/stock")
def stock():
    c = connect()
    with c.cursor() as cur:
        cur.execute("SELECT product, qty FROM stock")
        rows = cur.fetchall()
        cur.execute("SELECT COUNT(*) n FROM tx WHERE state='PREPARED'")
        prepared = cur.fetchone()["n"]
    c.close()
    return jsonify(stock={r["product"]: r["qty"] for r in rows}, prepared=prepared)


@app.post("/admin/reset")
def admin_reset():
    reset_data()
    L.info("reset to initial data")
    return jsonify(status="ok")


@app.post("/admin/naive")
def admin_naive():
    NAIVE["on"] = bool(request.get_json(force=True).get("naive"))
    L.info("naive mode = %s", NAIVE["on"])
    return jsonify(naive=NAIVE["on"])


@app.get("/health")
def health():
    return jsonify(service="warehouse", naive=NAIVE["on"])


if __name__ == "__main__":
    wait_for_db(L)
    run_ddl(DDL)
    c = connect()
    with c.cursor() as cur:
        cur.execute("SELECT COUNT(*) n FROM stock")
        empty = cur.fetchone()["n"] == 0
    c.close()
    if empty:
        reset_data()
    L.info("warehouse started on :8081")
    app.run(host="0.0.0.0", port=8081, threaded=True)
