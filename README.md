# ЛР6 — Магазин / Склад / Банк з двофазним підтвердженням (2PC)

Три сервіси на Python (Flask + PyMySQL) на трьох EC2 (t3.micro, Amazon Linux 2023), одна RDS MySQL
з окремою базою й окремим користувачем для кожного сервісу, S3-бакет для чеків `receipts/<order_id>.json`
і резервних копій `backups/`.

| Сервіс | Порт | Файл | Доступ |
|---|---|---|---|
| Магазин (координатор 2PC) | 8080 | `services/shop.py` | з інтернету |
| Склад (учасник) | 8081 | `services/warehouse.py` | лише з SG Магазину |
| Банк (учасник) | 8082 | `services/bank.py` | лише з SG Магазину |
| RDS MySQL | 3306 | — | лише з SG сервісів |

## Розгортання в новій сесії Learner Lab

1. Start Lab, відкрити AWS CloudShell або термінал Learner Lab (AWS CLI там уже налаштований).
2. Склонувати репозиторій і запустити розгортання (EC2 також роблять `git clone` цього репозиторію):

```bash
git clone https://github.com/Myrtilli/aws-lab6.git && cd aws-lab6
export REPO_URL=https://github.com/Myrtilli/aws-lab6.git
./deploy/up.sh          # SG -> S3 -> RDS -> EC2 Склад, Банк -> EC2 Магазин (≈10–15 хв)
```

Скрипт друкує адресу Магазину `http://<IP>:8080`. Секрети генеруються в `deploy/.secrets`,
адреси ресурсів — у `deploy/.state` (обидва файли в `.gitignore`). Код на EC2 потрапляє через
user data: `git clone $REPO_URL`, якщо змінну задано, інакше архів із S3-бакета. Сервіси працюють
як служби systemd `shop`, `warehouse`, `bank` з `Restart=always`, параметри — у `/etc/<service>.env`.

3. Видалити все:

```bash
./deploy/down.sh        # EC2, RDS, S3, security groups + перевірка, що нічого не лишилось
```

## Перевірка

```bash
curl -X POST http://<IP>:8080/admin/reset
curl -X POST http://<IP>:8080/orders -H "Content-Type: application/json" -d '{"user":"u1","product":"p1","qty":1}'
curl http://<IP>:8080/state
```

Скрипти в `scripts/` (запускати на інстансі Магазину, `/opt/lab6/scripts`):

* `load.sh [N]` — N покупців одночасно (сценарії 1.2, 2.6);
* `double.sh` — подвійне натискання u1 (сценарій 1.3);
* `check.sh` — перевірки розділу 8;
* `sudo ./backup.sh` — mysqldump трьох баз у `s3://<bucket>/backups/`.

Режими Магазину: `POST /admin/mode {"mode":"simple"}` — рівень 1, `{"mode":"2pc"}` — рівень 2,
`"naive": true` — наївне резервування на Складі (SELECT, пауза 0,2 с, UPDATE).
Затримка рішення координатора: `echo "DECISION_DELAY=30" | sudo tee -a /etc/shop.env && sudo systemctl restart shop`.
