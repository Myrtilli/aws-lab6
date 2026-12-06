"""Банк (порт 8082) — рахунки покупців. Учасник 2PC.

Внутрішній API:
  рівень 1:  POST /charge {order_id, user, amount}    -> 200 | 402
  рівень 2:  POST /tx/<tx_id>/prepare {user, amount}  -> {"vote": "YES"|"NO", ...}
             POST /tx/<tx_id>/commit | /abort, GET /tx/<tx_id>, GET /tx?state=...
  службові:  GET /balances, GET /health, POST /admin/reset, POST /admin/naive

Доступ до порту 8082 дозволений лише з security group Магазину.
"""
import time

import pymysql
from flask import Flask, jsonify, request

from common import connect, log, retry_on_deadlock, run_ddl, wait_for_db

L = log("bank")
app = Flask(__name__)
app.json.sort_keys = False  # зберігати порядок полів (u1..u20)

INITIAL = [(f"u{i}", 1500) for i in range(1, 21)]
NAIVE = {"on": False}

DDL = [
    """CREATE TABLE IF NOT EXISTS accounts (
         user    VARCHAR(32) PRIMARY KEY,
         balance INT NOT NULL
       ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS charges (
         order_id VARCHAR(64) PRIMARY KEY,
         user     VARCHAR(32) NOT NULL,
         amount   INT NOT NULL,
         created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
       ) ENGINE=InnoDB""",
    """CREATE TABLE IF NOT EXISTS tx (
         tx_id  VARCHAR(64) PRIMARY KEY,
         user   VARCHAR(32),
         amount INT,
         state  ENUM('PREPARED','COMMITTED','ABORTED') NOT NULL,
         reason VARCHAR(32),
         updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
       ) ENGINE=InnoDB""",
]


def reset_data():
    c = connect()
    with c.cursor() as cur:
        cur.execute("DELETE FROM charges")
        cur.execute("DELETE FROM tx")
        cur.execute("DELETE FROM accounts")
        cur.executemany("INSERT INTO accounts (user,balance) VALUES (%s,%s)", INITIAL)
    c.close()


def take_money(cur, user, amount):
    """Списати amount з рахунку. Атомарно: перевірка balance >= amount і зміна —
    один UPDATE; рядок рахунку блокується InnoDB до кінця транзакції, тому другий
    паралельний UPDATE того ж рахунку чекає і бачить уже зменшений баланс."""
    if NAIVE["on"]:
        cur.execute("SELECT balance FROM accounts WHERE user=%s", (user,))
        row = cur.fetchone()
        if not row or row["balance"] < amount:
            return False
        time.sleep(0.2)
        cur.execute("UPDATE accounts SET balance = balance - %s WHERE user=%s", (amount, user))
        return True
    cur.execute(
        "UPDATE accounts SET balance = balance - %s WHERE user = %s AND balance >= %s",
        (amount, user, amount),
    )
    return cur.rowcount == 1


# ---------------------------------------------------------------- рівень 1
@app.post("/charge")
@retry_on_deadlock
def charge():
    b = request.get_json(force=True)
    oid, user, amount = b["order_id"], b["user"], int(b["amount"])
    c = connect(autocommit=False)
    try:
        with c.cursor() as cur:
            if not take_money(cur, user, amount):
                c.rollback()
                L.info("charge %s: %s %d -> insufficient_funds", oid, user, amount)
                return jsonify(error="insufficient_funds"), 402
            cur.execute("INSERT INTO charges (order_id,user,amount) VALUES (%s,%s,%s)", (oid, user, amount))
        c.commit()
        L.info("charge %s: %s %d -> OK", oid, user, amount)
        return jsonify(order_id=oid, state="CHARGED")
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
    user, amount = b["user"], int(b["amount"])
    c = connect(autocommit=False)
    try:
        with c.cursor() as cur:
            t = tx_state(cur, tx_id, lock=True)
            if t:
                c.rollback()
                if t["state"] == "ABORTED":
                    return jsonify(vote="NO", reason=t["reason"] or "aborted")
                return jsonify(vote="YES")
            if take_money(cur, user, amount):
                cur.execute(
                    "INSERT INTO tx (tx_id,user,amount,state) VALUES (%s,%s,%s,'PREPARED')",
                    (tx_id, user, amount),
                )
                vote = {"vote": "YES"}
            else:
                cur.execute(
                    "INSERT INTO tx (tx_id,user,amount,state,reason) VALUES (%s,%s,%s,'ABORTED','insufficient_funds')",
                    (tx_id, user, amount),
                )
                vote = {"vote": "NO", "reason": "insufficient_funds"}
        c.commit()
        L.info("tx %s PREPARE %s %d -> vote %s", tx_id, user, amount, vote["vote"])
        return jsonify(vote)
    except pymysql.err.IntegrityError:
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
                cur.execute(
                    "INSERT IGNORE INTO charges (order_id,user,amount) VALUES (%s,%s,%s)",
                    (tx_id, t["user"], t["amount"]),
                )
                state = "COMMITTED"
            else:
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
                cur.execute("INSERT INTO tx (tx_id,state,reason) VALUES (%s,'ABORTED','aborted')", (tx_id,))
                state = "ABORTED"
            elif t["state"] == "PREPARED":
                cur.execute("UPDATE accounts SET balance = balance + %s WHERE user=%s", (t["amount"], t["user"]))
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
    return jsonify(tx_id=tx_id, state=t["state"], user=t["user"], amount=t["amount"], reason=t["reason"])


@app.get("/tx")
def list_tx():
    state = request.args.get("state")
    c = connect()
    with c.cursor() as cur:
        if state:
            cur.execute("SELECT tx_id,state,user,amount FROM tx WHERE state=%s", (state,))
        else:
            cur.execute("SELECT tx_id,state,user,amount FROM tx")
        rows = cur.fetchall()
    c.close()
    return jsonify(rows)


# ---------------------------------------------------------------- службові
@app.get("/balances")
def balances():
    c = connect()
    with c.cursor() as cur:
        cur.execute("SELECT user, balance FROM accounts ORDER BY CAST(SUBSTRING(user,2) AS UNSIGNED)")
        rows = cur.fetchall()
        cur.execute("SELECT COUNT(*) n FROM tx WHERE state='PREPARED'")
        prepared = cur.fetchone()["n"]
    c.close()
    return jsonify(balances={r["user"]: r["balance"] for r in rows}, prepared=prepared)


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
    return jsonify(service="bank", naive=NAIVE["on"])


if __name__ == "__main__":
    wait_for_db(L)
    run_ddl(DDL)
    c = connect()
    with c.cursor() as cur:
        cur.execute("SELECT COUNT(*) n FROM accounts")
        empty = cur.fetchone()["n"] == 0
    c.close()
    if empty:
        reset_data()
    L.info("bank started on :8082")
    app.run(host="0.0.0.0", port=8082, threaded=True)
