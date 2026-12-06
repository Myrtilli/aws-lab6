#!/bin/bash
# ./deploy/up.sh — піднімає всю систему ЛР6 однією командою (AWS CLI, us-east-1):
#   security groups -> S3-бакет -> RDS MySQL -> EC2 Склад, Банк -> EC2 Магазин.
# Єдиний ручний крок: облікові дані Learner Lab (у терміналі Learner Lab вони вже є).
# Необов'язково: REPO_URL=<git url> — тоді EC2 роблять git clone, інакше код береться з S3.
set -euo pipefail
cd "$(dirname "$0")/.."
export AWS_DEFAULT_REGION=us-east-1
P=lab6
TAG="ResourceType=%s,Tags=[{Key=Project,Value=$P},{Key=Name,Value=%s}]"
STATE=deploy/.state; SECRETS=deploy/.secrets
say() { echo -e "\n\033[1;34m==> $*\033[0m"; }

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
BUCKET="$P-shop-$ACCOUNT"
MYIP=$(curl -s https://checkip.amazonaws.com)
EIC_RANGE=18.206.107.24/29   # EC2 Instance Connect (us-east-1) — щоб заходити по SSH із браузера
VPC=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)
say "Account $ACCOUNT, VPC $VPC, my IP $MYIP"

# ---------- секрети: генеруються один раз і НЕ потрапляють у git (.gitignore)
if [ ! -f $SECRETS ]; then
  gen() { openssl rand -hex 12; }
  cat > $SECRETS <<EOF
MASTER_PASSWORD=$(gen)
SHOP_DB_PASSWORD=$(gen)
WAREHOUSE_DB_PASSWORD=$(gen)
BANK_DB_PASSWORD=$(gen)
BACKUP_PASSWORD=$(gen)
EOF
  chmod 600 $SECRETS
fi
. $SECRETS

# ---------- security groups
sg() {  # sg <name> <description>
  local id
  id=$(aws ec2 describe-security-groups --filters Name=group-name,Values="$1" Name=vpc-id,Values=$VPC \
        --query 'SecurityGroups[0].GroupId' --output text)
  if [ "$id" = None ]; then
    id=$(aws ec2 create-security-group --group-name "$1" --description "$2" --vpc-id $VPC \
          --tag-specifications "$(printf "$TAG" security-group "$1")" --query GroupId --output text)
  fi
  echo "$id"
}
allow() { aws ec2 authorize-security-group-ingress --group-id "$1" --ip-permissions "$2" >/dev/null 2>&1 || true; }
say "Security groups"
SG_SHOP=$(sg $P-shop-sg "Lab6 Shop: 8080 from internet")
SG_WH=$(sg $P-warehouse-sg "Lab6 Warehouse: 8081 from Shop SG only")
SG_BANK=$(sg $P-bank-sg "Lab6 Bank: 8082 from Shop SG only")
SG_RDS=$(sg $P-rds-sg "Lab6 RDS: 3306 from service SGs only")
SSH="IpProtocol=tcp,FromPort=22,ToPort=22,IpRanges=[{CidrIp=$MYIP/32,Description=my-ip},{CidrIp=$EIC_RANGE,Description=ec2-instance-connect}]"
allow $SG_SHOP "IpProtocol=tcp,FromPort=8080,ToPort=8080,IpRanges=[{CidrIp=0.0.0.0/0,Description=public-api}]"
allow $SG_WH   "IpProtocol=tcp,FromPort=8081,ToPort=8081,UserIdGroupPairs=[{GroupId=$SG_SHOP,Description=from-shop}]"
allow $SG_BANK "IpProtocol=tcp,FromPort=8082,ToPort=8082,UserIdGroupPairs=[{GroupId=$SG_SHOP,Description=from-shop}]"
for s in $SG_SHOP $SG_WH $SG_BANK; do allow $s "$SSH"; done
allow $SG_RDS "IpProtocol=tcp,FromPort=3306,ToPort=3306,UserIdGroupPairs=[{GroupId=$SG_SHOP,Description=shop},{GroupId=$SG_WH,Description=warehouse},{GroupId=$SG_BANK,Description=bank}]"
echo "shop=$SG_SHOP warehouse=$SG_WH bank=$SG_BANK rds=$SG_RDS"

# ---------- S3: бакет для чеків (receipts/), резервних копій (backups/) і коду (app/)
say "S3 bucket $BUCKET"
aws s3api create-bucket --bucket $BUCKET >/dev/null 2>&1 || true
aws s3api put-bucket-tagging --bucket $BUCKET --tagging "TagSet=[{Key=Project,Value=$P}]"
tar --exclude=.git --exclude='deploy/.s*' --exclude=all_screenshots --exclude=screenshots \
    --exclude=tools --exclude='*.docx' --exclude='*.pdf' -czf /tmp/app.tar.gz services deploy scripts README.md
aws s3 cp /tmp/app.tar.gz s3://$BUCKET/app/app.tar.gz

# ---------- RDS MySQL (Single-AZ, без публічного доступу)
say "RDS MySQL $P-db"
if ! aws rds describe-db-instances --db-instance-identifier $P-db >/dev/null 2>&1; then
  aws rds create-db-instance --db-instance-identifier $P-db --engine mysql \
    --db-instance-class db.t3.micro --allocated-storage 20 --storage-type gp2 \
    --master-username admin --master-user-password "$MASTER_PASSWORD" \
    --vpc-security-group-ids $SG_RDS --no-multi-az --no-publicly-accessible \
    --backup-retention-period 0 --tags Key=Project,Value=$P >/dev/null
fi
echo "waiting for RDS to become available (5-10 min)..."
aws rds wait db-instance-available --db-instance-identifier $P-db
DB_HOST=$(aws rds describe-db-instances --db-instance-identifier $P-db --query 'DBInstances[0].Endpoint.Address' --output text)
echo "RDS endpoint: $DB_HOST"

# ---------- EC2
AMI=$(aws ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64 --query Parameter.Value --output text)
render() {  # render <service> <port> <env-lines> [bootstrap-env]
  python3 - "$@" <<'PY'
import sys
svc, port, envs = sys.argv[1], sys.argv[2], sys.argv[3]
boot = sys.argv[4] if len(sys.argv) > 4 else ""
import os
t = open("deploy/userdata.sh.tpl").read()
for k, v in {"__SERVICE__": svc, "__PORT__": port, "__BUCKET__": os.environ["BUCKET"],
             "__REPO_URL__": os.environ.get("REPO_URL", ""), "__ENV__": envs,
             "__BOOTSTRAP_ENV__": boot}.items():
    t = t.replace(k, v)
open(f"/tmp/userdata-{svc}.sh", "w").write(t)
PY
}
export BUCKET
launch() {  # launch <service> <sg>
  local id
  id=$(aws ec2 describe-instances --filters Name=tag:Name,Values=$P-$1 Name=instance-state-name,Values=pending,running \
        --query 'Reservations[0].Instances[0].InstanceId' --output text)
  if [ "$id" = None ]; then
    id=$(aws ec2 run-instances --image-id $AMI --instance-type t3.micro --key-name vockey \
          --security-group-ids $2 --iam-instance-profile Name=LabInstanceProfile \
          --user-data file:///tmp/userdata-$1.sh \
          --tag-specifications "$(printf "$TAG" instance $P-$1)" \
          --query 'Instances[0].InstanceId' --output text)
  fi
  echo "$id"
}
dbenv() { printf 'DB_HOST=%s\nDB_USER=%s_svc\nDB_PASSWORD=%s\nDB_NAME=%s\nAWS_REGION=us-east-1' "$DB_HOST" "$1" "$2" "$1"; }

say "EC2 Warehouse and Bank"
render warehouse 8081 "$(dbenv warehouse $WAREHOUSE_DB_PASSWORD)"
render bank 8082 "$(dbenv bank $BANK_DB_PASSWORD)"
I_WH=$(launch warehouse $SG_WH); I_BANK=$(launch bank $SG_BANK)
aws ec2 wait instance-running --instance-ids $I_WH $I_BANK
ip() { aws ec2 describe-instances --instance-ids $1 --query "Reservations[0].Instances[0].$2" --output text; }
WH_IP=$(ip $I_WH PrivateIpAddress); BANK_IP=$(ip $I_BANK PrivateIpAddress)
echo "warehouse $I_WH $WH_IP, bank $I_BANK $BANK_IP"

say "EC2 Shop (coordinator)"
SHOP_ENV="$(dbenv shop $SHOP_DB_PASSWORD)
WAREHOUSE_URL=http://$WH_IP:8081
BANK_URL=http://$BANK_IP:8082
S3_BUCKET=$BUCKET
MODE=2pc
DECISION_DELAY=0"
BOOT="DB_HOST=$DB_HOST
MASTER_USER=admin
MASTER_PASSWORD=$MASTER_PASSWORD
SHOP_DB_PASSWORD=$SHOP_DB_PASSWORD
WAREHOUSE_DB_PASSWORD=$WAREHOUSE_DB_PASSWORD
BANK_DB_PASSWORD=$BANK_DB_PASSWORD
BACKUP_USER=backup
BACKUP_PASSWORD=$BACKUP_PASSWORD"
render shop 8080 "$SHOP_ENV" "$BOOT"
I_SHOP=$(launch shop $SG_SHOP)
aws ec2 wait instance-running --instance-ids $I_SHOP
SHOP_IP=$(ip $I_SHOP PublicIpAddress)
rm -f /tmp/userdata-*.sh

cat > $STATE <<EOF
ACCOUNT=$ACCOUNT
BUCKET=$BUCKET
SG_SHOP=$SG_SHOP
SG_WH=$SG_WH
SG_BANK=$SG_BANK
SG_RDS=$SG_RDS
DB_HOST=$DB_HOST
I_SHOP=$I_SHOP
I_WH=$I_WH
I_BANK=$I_BANK
SHOP_IP=$SHOP_IP
EOF

say "Waiting for the Shop API on http://$SHOP_IP:8080 ..."
for i in $(seq 1 90); do
  if curl -sf -m 3 http://$SHOP_IP:8080/health >/dev/null; then break; fi; sleep 10
done
curl -s -X POST http://$SHOP_IP:8080/admin/reset; echo
curl -s http://$SHOP_IP:8080/state; echo
say "DONE. Shop: http://$SHOP_IP:8080   (state saved to $STATE)"
