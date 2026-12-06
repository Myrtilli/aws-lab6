#!/bin/bash
# Сценарій 1.3: покупець u1 одночасно надсилає два замовлення (грошей вистачає на одне).
URL=${1:-${SHOP_URL:-http://localhost:8080}}
curl -s -X POST $URL/admin/reset; echo
for k in 1 2; do
  curl -s -w "  <- HTTP %{http_code}\n" -X POST $URL/orders -H "Content-Type: application/json" \
       -d '{"user":"u1","product":"p1","qty":1}' &
done
wait
