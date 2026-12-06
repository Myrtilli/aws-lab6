#!/bin/bash
# Перевірки розділу 8 за GET /state.
URL=${1:-${SHOP_URL:-http://localhost:8080}}
curl -s $URL/state | python3 -c '
import json, sys
s = json.load(sys.stdin)
stock = s["stock"]["p1"]; conf = s["orders"]["CONFIRMED"]
bal = s["balances"]; charged = sum(1500 - v for v in bal.values())
checks = [
    ("stock >= 0", stock >= 0, stock),
    ("sold + stock == 10", conf + stock == 10, f"{conf} + {stock}"),
    ("no negative balance", min(bal.values()) >= 0, min(bal.values())),
    ("charged == confirmed * 1000", charged == conf * 1000, f"{charged} == {conf}*1000"),
    ("no PENDING orders", s["orders"]["PENDING"] == 0, s["orders"]["PENDING"]),
    ("no PREPARED tx in warehouse/bank", not any(s["prepared"].values()), s["prepared"]),
]
print(json.dumps({k: s[k] for k in ("stock", "orders", "prepared", "charged_total")}, ensure_ascii=False))
for name, ok, val in checks:
    print(("OK  " if ok else "FAIL"), name, "->", val)
'
