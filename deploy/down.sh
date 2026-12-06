#!/bin/bash
# ./deploy/down.sh — видаляє всі ресурси ЛР6 (EC2, RDS, S3-бакет, security groups)
# і перевіряє, що в акаунті нічого не залишилось.
set -uo pipefail
cd "$(dirname "$0")/.."
export AWS_DEFAULT_REGION=us-east-1
P=lab6
say() { echo -e "\n\033[1;34m==> $*\033[0m"; }
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
BUCKET="$P-shop-$ACCOUNT"
VPC=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)

say "Terminating EC2 instances (tag Project=$P)"
IDS=$(aws ec2 describe-instances --filters Name=tag:Project,Values=$P \
      Name=instance-state-name,Values=pending,running,stopping,stopped \
      --query 'Reservations[].Instances[].InstanceId' --output text)
if [ -n "$IDS" ]; then
  aws ec2 terminate-instances --instance-ids $IDS --query 'TerminatingInstances[].[InstanceId,CurrentState.Name]' --output text
fi

say "Deleting RDS $P-db"
aws rds delete-db-instance --db-instance-identifier $P-db --skip-final-snapshot \
    --delete-automated-backups --query 'DBInstance.DBInstanceStatus' --output text 2>/dev/null || echo "no RDS instance"

say "Deleting S3 bucket $BUCKET"
aws s3 rb s3://$BUCKET --force 2>/dev/null || echo "no bucket"

[ -n "$IDS" ] && { echo "waiting for instances to terminate..."; aws ec2 wait instance-terminated --instance-ids $IDS; }
echo "waiting for RDS deletion (several minutes)..."
aws rds wait db-instance-deleted --db-instance-identifier $P-db 2>/dev/null

say "Deleting security groups"
# спершу прибираємо взаємні посилання між групами, потім видаляємо самі групи
for name in $P-rds-sg $P-warehouse-sg $P-bank-sg $P-shop-sg; do
  id=$(aws ec2 describe-security-groups --filters Name=group-name,Values=$name Name=vpc-id,Values=$VPC \
        --query 'SecurityGroups[0].GroupId' --output text)
  [ "$id" = None ] && continue
  perms=$(aws ec2 describe-security-groups --group-ids $id --query 'SecurityGroups[0].IpPermissions' --output json)
  [ "$perms" != "[]" ] && aws ec2 revoke-security-group-ingress --group-id $id --ip-permissions "$perms" >/dev/null
done
for name in $P-rds-sg $P-warehouse-sg $P-bank-sg $P-shop-sg; do
  id=$(aws ec2 describe-security-groups --filters Name=group-name,Values=$name Name=vpc-id,Values=$VPC \
        --query 'SecurityGroups[0].GroupId' --output text)
  [ "$id" = None ] && continue
  aws ec2 delete-security-group --group-id $id && echo "deleted $name ($id)"
done
rm -f deploy/.state

say "Check: what is left"
echo "EC2 (not terminated): $(aws ec2 describe-instances --filters Name=tag:Project,Values=$P Name=instance-state-name,Values=pending,running,stopping,stopped --query 'length(Reservations[].Instances[])')"
echo "RDS lab6-db:          $(aws rds describe-db-instances --db-instance-identifier $P-db --query 'DBInstances[0].DBInstanceStatus' --output text 2>/dev/null || echo none)"
echo "S3 bucket:            $(aws s3api head-bucket --bucket $BUCKET 2>/dev/null && echo exists || echo none)"
echo "Security groups:      $(aws ec2 describe-security-groups --filters Name=group-name,Values="$P-*" --query 'length(SecurityGroups)')"
