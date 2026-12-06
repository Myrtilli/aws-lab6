#!/bin/bash
# Скрипт навантаження (сценарії 1.2 і 2.6): N різних покупців u1..uN ОДНОЧАСНО купують по одній станції.
# ./load.sh [N=20] [URL=http://localhost:8080]
N=${1:-20}; URL=${2:-${SHOP_URL:-http://localhost:8080}}
OUT=$(mktemp -d)
curl -s -X POST $URL/admin/reset >/dev/null           # перед кожним сценарієм — початкові дані
echo "reset done; $N parallel buyers -> $URL/orders"
START=$(date +%s.%N)
for i in $(seq 1 $N); do
  curl -s -o $OUT/u$i.json -w "%{http_code} %{time_total}\n" -X POST $URL/orders \
       -H "Content-Type: application/json" -d "{\"user\":\"u$i\",\"product\":\"p1\",\"qty\":1}" > $OUT/u$i.code &
done
wait                                                     # чекаємо всі фонові запити
END=$(date +%s.%N)
printf "%-5s %-5s %-8s %s\n" user code time body
for i in $(seq 1 $N); do
  read code t < $OUT/u$i.code
  printf "%-5s %-5s %-8s %s\n" u$i $code $t "$(cat $OUT/u$i.json)"
done
echo "---------------------------------------------"
cat $OUT/*.code | awk '{c[$1]++; s+=$2} END {for (k in c) printf "HTTP %s: %d\n", k, c[k]; printf "avg request time: %.3f s\n", s/NR}'
awk -v s=$START -v e=$END "BEGIN{printf \"wall time: %.2f s\\n\", e-s}"
rm -rf $OUT
