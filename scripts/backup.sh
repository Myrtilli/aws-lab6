#!/bin/bash
# Резервна копія баз shop, warehouse, bank з RDS у S3 (backups/). Запускати на інстансі Магазину.
set -euo pipefail
set -a; . /etc/backup.env; set +a      # DB_HOST, BACKUP_USER, BACKUP_PASSWORD, S3_BUCKET
TS=$(date -u +%Y%m%d-%H%M%S)
F=/tmp/lab6-backup-$TS.sql.gz
mysqldump -h "$DB_HOST" -u "$BACKUP_USER" -p"$BACKUP_PASSWORD" --single-transaction --no-tablespaces \
          --databases shop warehouse bank | gzip > $F
ls -lh $F
aws s3 cp $F s3://$S3_BUCKET/backups/
aws s3 ls s3://$S3_BUCKET/backups/
