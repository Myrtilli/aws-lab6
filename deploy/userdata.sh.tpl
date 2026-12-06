#!/bin/bash
# User data для EC2 (Amazon Linux 2023). Шаблон: up.sh підставляє значення __...__.
# Встановлює залежності, забирає код (git clone, якщо задано REPO_URL, інакше з S3),
# пише змінні середовища в /etc/<service>.env і запускає сервіс як службу systemd.
set -euxo pipefail
SERVICE=__SERVICE__
PORT=__PORT__
BUCKET=__BUCKET__
REPO_URL='__REPO_URL__'

dnf install -y python3-pip git jq
[ "$SERVICE" = shop ] && dnf install -y mariadb105

mkdir -p /opt/lab6
if [ -n "$REPO_URL" ]; then
  git clone "$REPO_URL" /opt/lab6
else
  aws s3 cp "s3://$BUCKET/app/app.tar.gz" /tmp/app.tar.gz
  tar -xzf /tmp/app.tar.gz -C /opt/lab6
fi
# --ignore-installed: пакет requests встановлено з rpm, pip не може його видалити
pip3 install --ignore-installed -r /opt/lab6/services/requirements.txt

cat > /etc/$SERVICE.env <<'ENVEOF'
__ENV__
ENVEOF
chmod 600 /etc/$SERVICE.env

if [ "$SERVICE" = shop ]; then
  # одноразове створення баз shop/warehouse/bank і окремих користувачів для кожного сервісу;
  # пароль адміністратора RDS зберігається лише на час цього кроку
  cat > /root/bootstrap.env <<'ENVEOF'
__BOOTSTRAP_ENV__
ENVEOF
  set -a; . /root/bootstrap.env; set +a
  for i in $(seq 1 60); do python3 /opt/lab6/deploy/bootstrap_db.py && break; sleep 10; done
  # облікові дані для backup.sh (користувач лише з правом читання)
  grep -E '^(DB_HOST|BACKUP_USER|BACKUP_PASSWORD)=' /root/bootstrap.env > /etc/backup.env
  echo "S3_BUCKET=$BUCKET" >> /etc/backup.env
  chmod 600 /etc/backup.env
  rm -f /root/bootstrap.env
fi

cat > /etc/systemd/system/$SERVICE.service <<UNIT
[Unit]
Description=Lab6 $SERVICE service (port $PORT)
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=/etc/$SERVICE.env
WorkingDirectory=/opt/lab6/services
ExecStart=/usr/bin/python3 -u /opt/lab6/services/$SERVICE.py
Restart=always
RestartSec=2
User=ec2-user

[Install]
WantedBy=multi-user.target
UNIT
chown -R ec2-user /opt/lab6
systemctl daemon-reload
systemctl enable --now $SERVICE
