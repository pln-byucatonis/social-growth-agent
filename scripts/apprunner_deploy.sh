#!/usr/bin/env bash
# Start an App Runner deployment of the service's current image (:latest) and wait for it.
# Exits 0 only when the deployment operation reaches SUCCEEDED (a ROLLBACK_* status means App Runner
# rejected the new image and kept the old one: that is a failure).
#
# Env: SERVICE_ARN (default: the pln-social-agent service), AWS_REGION (default us-east-1),
#      DEPLOY_TIMEOUT seconds (default 1200).
set -euo pipefail

SERVICE_ARN="${SERVICE_ARN:-arn:aws:apprunner:us-east-1:975050328168:service/pln-social-agent/0e6085f3b6064c968b0d0e9037b613d6}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
TIMEOUT="${DEPLOY_TIMEOUT:-1200}"
deadline=$(( $(date +%s) + TIMEOUT ))

# StartDeployment is refused while another operation runs: wait for the service to settle first.
while :; do
  status=$(aws apprunner describe-service --service-arn "$SERVICE_ARN" --query 'Service.Status' --output text)
  [ "$status" != "OPERATION_IN_PROGRESS" ] && break
  [ "$(date +%s)" -ge "$deadline" ] && { echo "service still busy after ${TIMEOUT}s" >&2; exit 1; }
  echo "service busy (OPERATION_IN_PROGRESS); waiting..."
  sleep 15
done
if [ "$status" != "RUNNING" ]; then
  echo "service status is $status, not RUNNING; refusing to deploy" >&2
  exit 1
fi

op=$(aws apprunner start-deployment --service-arn "$SERVICE_ARN" --query 'OperationId' --output text)
echo "App Runner deployment started: operation $op"

while :; do
  op_status=$(aws apprunner list-operations --service-arn "$SERVICE_ARN" \
    --query "OperationSummaryList[?Id=='$op'] | [0].Status" --output text)
  echo "$(date -u +%H:%M:%S) operation $op: $op_status"
  case "$op_status" in
    SUCCEEDED) exit 0 ;;
    FAILED|ROLLBACK_SUCCEEDED|ROLLBACK_FAILED|ROLLBACK_IN_PROGRESS)
      [ "$op_status" = "ROLLBACK_IN_PROGRESS" ] || { echo "deployment $op ended $op_status" >&2; exit 1; } ;;
  esac
  [ "$(date +%s)" -ge "$deadline" ] && { echo "deployment $op not finished after ${TIMEOUT}s" >&2; exit 1; }
  sleep 15
done
