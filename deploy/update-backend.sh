#!/usr/bin/env bash
# Build the backend image, push it to ECR under a new tag, and switch the Lambda function to it.
# Usage (from anywhere):  deploy/update-backend.sh
# Needs: the settings file (3d_onboarding_clone-deploy.sh in the project root), the AWS CLI, and
# podman (or docker: CONTAINER=docker deploy/update-backend.sh).
set -euo pipefail
cd "$(dirname "$0")/.."
SETTINGS=${DEPLOY_SETTINGS:-./3d_onboarding_clone-deploy.sh}
# shellcheck source=/dev/null
source "$SETTINGS"
export AWS_PAGER=""
CONTAINER=${CONTAINER:-podman}

account=$(aws sts get-caller-identity --query Account --output text)
if [ "$account" != "$ACCT" ]; then
  echo "Wrong AWS account: logged in to $account, the deployment is in $ACCT (check AWS_PROFILE)." >&2
  exit 1
fi

registry="$ACCT.dkr.ecr.$AWS_REGION.amazonaws.com"
tag=$(date -u +%Y%m%d-%H%M%S)
image="$registry/$REPO:$tag"
previous=$(aws lambda get-function --function-name "$FN" --query Code.ImageUri --output text)

echo "==> building $image"
"$CONTAINER" build --platform linux/amd64 --format docker -t "$image" .

echo "==> pushing"
aws ecr get-login-password | "$CONTAINER" login --username AWS --password-stdin "$registry" >/dev/null
"$CONTAINER" push "$image"

echo "==> switching $FN to the new image"
aws lambda update-function-code --function-name "$FN" --image-uri "$image" --query LastUpdateStatus --output text
aws lambda wait function-updated-v2 --function-name "$FN"
sed -i "s|^export IMAGE=.*|export IMAGE=$image|" "$SETTINGS"

echo "==> checking $SITE/api/health (expect 401: reachable, not signed in)"
code=$(curl -s -m 90 -o /dev/null -w '%{http_code}' "$SITE/api/health")
if [ "$code" = 401 ]; then
  echo "OK: backend is live on $tag"
  echo "To roll back: aws lambda update-function-code --function-name $FN --image-uri $previous"
else
  echo "Unexpected answer: $code. Check the logs: aws logs tail /aws/lambda/$FN --since 10m" >&2
  echo "To roll back: aws lambda update-function-code --function-name $FN --image-uri $previous" >&2
  exit 1
fi
