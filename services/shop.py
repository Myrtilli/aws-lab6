"""Магазин (порт 8080) — єдиний публічний сервіс; на рівні 2 — координатор 2PC.

Публічний API (розділ 5 завдання):
  POST /orders {"user","product","qty"} -> 201 CONFIRMED | 409 out_of_stock | 402 insufficient_funds | 503
  GET  /orders/<id>
  GET  /state
  POST /admin/reset
Додатково:
  GET  /txlog?limit=N             — останні записи журналу координатора tx_log
  POST /admin/mode {"mode": "simple"|"2pc", "naive": bool}
       simple — рівень 1 (послідовні виклики reserve/charge/release), 2pc — рівень 2;
       naive вмикає «наївне» резервування (SELECT + пауза + UPDATE) на Складі.

Змінні середовища: DB_*, WAREHOUSE_URL, BANK_URL, S3_BUCKET, MODE, DECISION_DELAY.
"""
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import boto3
import requests
from flask import Flask, jsonify, request

from common import connect, env, log, run_ddl, wait_for_db

L = log("shop")
app = Flask(__name__)
app.json.sort_keys = False  # зберігати порядок полів (u1..u20)

WAREHOUSE = env("WAREHOUSE_URL")          # напр. http://10.0.1.12:8081
BANK = env("BANK_URL")                    # напр. http://10.0.1.13:8082
BUCKET = env("S3_BUCKET")
PRICES = {"p1": 1000}
TIMEOUT = float(os.getenv("PARTICIPANT_TIMEOUT", "3"))   # тайм-аут виклику учасника, с
RETRY_EVERY = 5                                           # повтор рішення кожні 5 с
CFG = {"mode": os.getenv("MODE", "2pc")}
POOL = ThreadPoolExecutor(max_workers=64, thread_name_prefix="rpc")
s3 = boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-1"))

DDL = [
    """CREATE TABLE IF NOT EXISTS orders (
         order_id VARCHAR(64) PRIMARY KEY,
         user     VARCHAR(32) NOT NULL,
         product  VARCHAR(32) NOT NULL,
         qty      INT NOT NULL,
         amount   INT NOT NULL,
         status   ENUM('PENDING','CONFIRMED','FAILED') NOT NULL,
         error    VARCHAR(32),
         mode     VARCHAR(8),
         duration_ms INT,
         created_at TIMESTAMP(3) DEFAULT CURRENT_TIMESTAMP(3)
       ) ENGINE=InnoDB""",
    # журнал координатора 2PC
    """CREATE TABLE IF NOT EXISTS tx_log (
         tx_id    VARCHAR(64) PRIMARY KEY,
         state    ENUM('STARTED','COMMIT','ABORT') NOT NULL,
         user     VARCHAR(32), product VARCHAR(32), qty INT, amount INT,
         wh_ack   BOOLEAN NOT NULL DEFAULT FALSE,
         bank_ack BOOLEAN NOT NULL DEFAULT FALSE,
         receipt  BOOLEAN NOT NULL DEFAULT FALSE,
         done     BOOLEAN NOT NULL DEFAULT FALSE,
         created_at TIMESTAMP(3) DEFAULT CURRENT_TIMESTAMP(3),
         decided_at TIMESTAMP(3) NULL
       ) ENGINE=InnoDB""",
]


# ---------------------------------------------------------------- допоміжне
def call(method, url, body=None):
    """HTTP-виклик учасника. Повертає (status_code, json) або (None, текст помилки)."""
    try:
        r = requests.request(method, url, json=body, timeout=TIMEOUT)
        try:
            data = r.json()
        except ValueError:
            data = {}
        return r.status_code, data
    except requests.RequestException as e:
        return None, type(e).__name__


def sql(query, args=None, fetch=False):
    c = connect()
    try:
        with c.cursor() as cur:
            cur.execute(query, args)
            return cur.fetchall() if fetch else cur.rowcount
    finally:
        c.close()


def put_receipt(order):
    body = {
        "order_id": order["order_id"], "user": order["user"], "product": order["product"],
        "qty": order["qty"], "amount": order["amount"], "status": "CONFIRMED",
        "confirmed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    s3.put_object(
        Bucket=BUCKET, Key=f"receipts/{order['order_id']}.json",
        Body=json.dumps(body, ensure_ascii=False, indent=2).encode(), ContentType="application/json",
    )


def finish(oid, status, error, t0):
    ms = int((time.time() - t0) * 1000)
    sql("UPDATE orders SET status=%s, error=%s, duration_ms=%s WHERE order_id=%s", (status, error, ms, oid))


# ---------------------------------------------------------------- рівень 1
def order_simple(o, t0):
    """Послідовні виклики: резерв на Складі -> списання в Банку -> CONFIRMED + чек."""
    oid = o["order_id"]
    st, _ = call("POST", f"{WAREHOUSE}/reserve", {"order_id": oid, "product": o["product"], "qty": o["qty"]})
    if st == 409:
        finish(oid, "FAILED", "out_of_stock", t0)
        return {"error": "out_of_stock"}, 409
    if st != 200:
        finish(oid, "FAILED", "service_unavailable", t0)
        return {"error": "service_unavailable"}, 503
    st, _ = call("POST", f"{BANK}/charge", {"order_id": oid, "user": o["user"], "amount": o["amount"]})
    if st != 200:
        call("POST", f"{WAREHOUSE}/release", {"order_id": oid})   # повертаємо товар на склад
        err, code = ("insufficient_funds", 402) if st == 402 else ("service_unavailable", 503)
        finish(oid, "FAILED", err, t0)
        return {"error": err}, code
    finish(oid, "CONFIRMED", None, t0)
    try:
        put_receipt(o)
    except Exception as e:  # noqa: BLE001
        L.warning("order %s receipt upload failed: %s", oid, e)
    return {"order_id": oid, "status": "CONFIRMED"}, 201


# ---------------------------------------------------------------- рівень 2: координатор 2PC
def send_prepare(tx_id, o):
    fw = POOL.submit(call, "POST", f"{WAREHOUSE}/tx/{tx_id}/prepare", {"product": o["product"], "qty": o["qty"]})
    fb = POOL.submit(call, "POST", f"{BANK}/tx/{tx_id}/prepare", {"user": o["user"], "amount": o["amount"]})
    votes = {}
    for name, f in (("warehouse", fw), ("bank", fb)):
        st, data = f.result()
        if st == 200 and data.get("vote") in ("YES", "NO"):
            votes[name] = data
        else:  # помилка з'єднання / тайм-аут = голос NO
            votes[name] = {"vote": "ERROR", "reason": str(data)}
    return votes


def log_tx(tx_id, decision):
    """Рішення спершу надійно записується в tx_log (разом зі статусом замовлення)."""
    c = connect(autocommit=False)
    try:
        with c.cursor() as cur:
            cur.execute("UPDATE tx_log SET state=%s, decided_at=CURRENT_TIMESTAMP(3) WHERE tx_id=%s", (decision, tx_id))
            cur.execute(
                "UPDATE orders SET status=%s WHERE order_id=%s",
                ("CONFIRMED" if decision == "COMMIT" else "FAILED", tx_id),
            )
        c.commit()
    finally:
        c.close()


def send_decision(tx_id, decision):
    """Фаза 2: надіслати рішення учасникам, яким ще не доставлено. True — усі підтвердили."""
    row = sql("SELECT * FROM tx_log WHERE tx_id=%s", (tx_id,), fetch=True)
    if not row:
        return True
    row = row[0]
    verb = "commit" if decision == "COMMIT" else "abort"
    targets = [(n, u, col) for n, u, col in (("warehouse", WAREHOUSE, "wh_ack"), ("bank", BANK, "bank_ack")) if not row[col]]
    futures = [(n, col, POOL.submit(call, "POST", f"{u}/tx/{tx_id}/{verb}")) for n, u, col in targets]
    ok = True
    for name, col, f in futures:
        st, data = f.result()
        if st == 200:
            sql(f"UPDATE tx_log SET {col}=TRUE WHERE tx_id=%s", (tx_id,))
            L.info("tx %s %s -> %s: %s", tx_id, decision, name, data.get("state"))
        else:
            ok = False
            L.warning("tx %s %s -> %s FAILED (%s), will retry in %ds", tx_id, decision, name, data, RETRY_EVERY)
    if decision == "COMMIT" and not row["receipt"]:
        try:
            put_receipt({"order_id": tx_id, "user": row["user"], "product": row["product"],
                         "qty": row["qty"], "amount": row["amount"]})
            sql("UPDATE tx_log SET receipt=TRUE WHERE tx_id=%s", (tx_id,))
        except Exception as e:  # noqa: BLE001
            ok = False
            L.warning("tx %s receipt upload failed: %s", tx_id, e)
    if ok:
        sql("UPDATE tx_log SET done=TRUE WHERE tx_id=%s", (tx_id,))
        L.info("tx %s DONE", tx_id)
    return ok


def order_2pc(o, t0):
    tx_id = o["order_id"]
    # фаза 1
    votes = send_prepare(tx_id, o)
    L.info("tx %s votes: warehouse=%s bank=%s", tx_id, votes["warehouse"]["vote"], votes["bank"]["vote"])
    delay = int(os.getenv("DECISION_DELAY", "0"))
    # пауза лише коли всі голосували YES: при голосі NO рішення ABORT очевидне, чекати нема чого
    if delay and all(v["vote"] == "YES" for v in votes.values()):
        L.info("tx %s waiting DECISION_DELAY=%ss before decision", tx_id, delay)
        time.sleep(delay)                                   # вікно для імітації збою
    decision = "COMMIT" if all(v["vote"] == "YES" for v in votes.values()) else "ABORT"
    log_tx(tx_id, decision)                                 # рішення записано в tx_log
    L.info("tx %s decision %s logged", tx_id, decision)
    # з цього моменту транзакція завершена; фаза 2 (з повторами у фоні)
    POOL.submit(send_decision, tx_id, decision).result()
    ms = int((time.time() - t0) * 1000)
    if decision == "COMMIT":
        sql("UPDATE orders SET duration_ms=%s WHERE order_id=%s", (ms, tx_id))
        return {"order_id": tx_id, "status": "CONFIRMED"}, 201
    if votes["warehouse"]["vote"] == "NO":
        err, code = "out_of_stock", 409
    elif votes["bank"]["vote"] == "NO":
        err, code = "insufficient_funds", 402
    else:
        err, code = "service_unavailable", 503
    sql("UPDATE orders SET error=%s, duration_ms=%s WHERE order_id=%s", (err, ms, tx_id))
    return {"error": err}, code


def recovery_on_start():
    """Відновлення після перезапуску: транзакції без рішення (STARTED) — ABORT."""
    rows = sql("SELECT tx_id FROM tx_log WHERE state='STARTED'", fetch=True)
    for r in rows:
        L.warning("recovery: tx %s found in state STARTED -> ABORT", r["tx_id"])
        log_tx(r["tx_id"], "ABORT")
        sql("UPDATE orders SET error='coordinator_restart' WHERE order_id=%s", (r["tx_id"],))
    pending = sql("SELECT tx_id, state FROM tx_log WHERE done=FALSE", fetch=True)
    for r in pending:
        L.warning("recovery: tx %s decision %s not delivered yet -> resend", r["tx_id"], r["state"])


def retry_loop():
    """Фоновий потік: повторно надсилає прийняті рішення, доки учасники не підтвердять."""
    while True:
        try:
            for r in sql("SELECT tx_id, state FROM tx_log WHERE done=FALSE AND state<>'STARTED'", fetch=True):
                send_decision(r["tx_id"], r["state"])
        except Exception as e:  # noqa: BLE001
            L.warning("retry loop error: %s", e)
        time.sleep(RETRY_EVERY)


# ---------------------------------------------------------------- HTTP
@app.post("/orders")
def create_order():
    t0 = time.time()
    b = request.get_json(force=True)
    user, product, qty = b.get("user"), b.get("product"), int(b.get("qty", 1))
    if product not in PRICES or qty <= 0 or not user:
        return jsonify(error="bad_request"), 400
    oid = uuid.uuid4().hex[:16]
    o = {"order_id": oid, "user": user, "product": product, "qty": qty, "amount": PRICES[product] * qty}
    mode = CFG["mode"]
    c = connect(autocommit=False)
    try:
        with c.cursor() as cur:
            cur.execute(
                "INSERT INTO orders (order_id,user,product,qty,amount,status,mode) VALUES (%s,%s,%s,%s,%s,'PENDING',%s)",
                (oid, user, product, qty, o["amount"], mode),
            )
            if mode == "2pc":  # журнал координатора: нова транзакція STARTED
                cur.execute(
                    "INSERT INTO tx_log (tx_id,state,user,product,qty,amount) VALUES (%s,'STARTED',%s,%s,%s,%s)",
                    (oid, user, product, qty, o["amount"]),
                )
        c.commit()
    finally:
        c.close()
    L.info("order %s %s %s x%d mode=%s%s", oid, user, product, qty, mode, " tx STARTED" if mode == "2pc" else "")
    body, code = order_2pc(o, t0) if mode == "2pc" else order_simple(o, t0)
    L.info("order %s -> %d %s", oid, code, body)
    return jsonify(body), code


@app.get("/orders/<oid>")
def get_order(oid):
    rows = sql("SELECT order_id,user,product,qty,status,error FROM orders WHERE order_id=%s", (oid,), fetch=True)
    if not rows:
        return jsonify(error="not_found"), 404
    return jsonify(rows[0])


@app.get("/state")
def state():
    sw, w = call("GET", f"{WAREHOUSE}/stock")
    sb, b = call("GET", f"{BANK}/balances")
    counts = {"CONFIRMED": 0, "FAILED": 0, "PENDING": 0}
    for r in sql("SELECT status, COUNT(*) n FROM orders GROUP BY status", fetch=True):
        counts[r["status"]] = r["n"]
    res = {"stock": w.get("stock") if sw == 200 else "unavailable",
           "balances": b.get("balances") if sb == 200 else "unavailable",
           "orders": counts}
    # додаткові поля для перевірок розділу 8
    res["prepared"] = {"warehouse": w.get("prepared") if sw == 200 else None,
                       "bank": b.get("prepared") if sb == 200 else None}
    if sb == 200:
        res["charged_total"] = sum(1500 - v for v in b["balances"].values())
    res["tx_log"] = {r["state"]: r["n"] for r in sql("SELECT state, COUNT(*) n FROM tx_log GROUP BY state", fetch=True)}
    avg = sql("SELECT mode, ROUND(AVG(duration_ms)) ms FROM orders WHERE duration_ms IS NOT NULL GROUP BY mode", fetch=True)
    res["avg_order_ms"] = {r["mode"]: int(r["ms"]) for r in avg}
    res["mode"] = CFG["mode"]
    return jsonify(res)


@app.get("/txlog")
def txlog():
    n = int(request.args.get("limit", 20))
    rows = sql("SELECT tx_id,state,user,wh_ack,bank_ack,done,created_at,decided_at FROM tx_log "
               "ORDER BY created_at DESC LIMIT %s", (n,), fetch=True)
    for r in rows:
        for k in ("created_at", "decided_at"):
            r[k] = r[k].strftime("%H:%M:%S.%f")[:-3] if r[k] else None
    return jsonify(rows)


@app.post("/admin/reset")
def admin_reset():
    sw, _ = call("POST", f"{WAREHOUSE}/admin/reset")
    sb, _ = call("POST", f"{BANK}/admin/reset")
    if sw != 200 or sb != 200:
        return jsonify(error="service_unavailable"), 503
    sql("DELETE FROM tx_log")
    sql("DELETE FROM orders")
    L.info("reset done")
    return jsonify(status="ok")


@app.post("/admin/mode")
def admin_mode():
    b = request.get_json(force=True)
    if b.get("mode") in ("simple", "2pc"):
        CFG["mode"] = b["mode"]
    naive = bool(b.get("naive", False))
    call("POST", f"{WAREHOUSE}/admin/naive", {"naive": naive})
    L.info("mode=%s naive=%s", CFG["mode"], naive)
    return jsonify(mode=CFG["mode"], naive=naive)


@app.get("/health")
def health():
    return jsonify(service="shop", mode=CFG["mode"], decision_delay=int(os.getenv("DECISION_DELAY", "0")))


if __name__ == "__main__":
    wait_for_db(L)
    run_ddl(DDL)
    recovery_on_start()
    threading.Thread(target=retry_loop, name="retry", daemon=True).start()
    L.info("shop started on :8080 mode=%s DECISION_DELAY=%s", CFG["mode"], os.getenv("DECISION_DELAY", "0"))
    app.run(host="0.0.0.0", port=8080, threaded=True)
