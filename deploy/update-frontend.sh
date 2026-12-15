#!/usr/bin/env bash
# Build the frontend and upload it to the web bucket, then refresh CloudFront's copy of the page.
# Usage (from anywhere):  deploy/update-frontend.sh
# Needs: the settings file (3d_onboarding_clone-deploy.sh in the project root), the AWS CLI and npm.
set -euo pipefail
cd "$(dirname "$0")/.."
SETTINGS=${DEPLOY_SETTINGS:-./3d_onboarding_clone-deploy.sh}
# shellcheck source=/dev/null
source "$SETTINGS"
export AWS_PAGER=""

account=$(aws sts get-caller-identity --query Account --output text)
if [ "$account" != "$ACCT" ]; then
  echo "Wrong AWS account: logged in to $account, the deployment is in $ACCT (check AWS_PROFILE)." >&2
  exit 1
fi

echo "==> building"
npm --prefix frontend ci --no-audit --no-fund
npm --prefix frontend run build

echo "==> uploading to s3://$WEB_BUCKET"
# fingerprinted bundles: cache for a year
aws s3 sync frontend/dist/assets "s3://$WEB_BUCKET/assets" --delete --only-show-errors \
  --cache-control "public,max-age=31536000,immutable"
# models, favicon and other fixed names: cache 5 minutes
aws s3 sync frontend/dist "s3://$WEB_BUCKET" --delete --only-show-errors \
  --exclude "assets/*" --exclude "index.html" --exclude "*.wasm" --cache-control "public,max-age=300"
# the tracking engine needs its proper type
aws s3 cp frontend/dist "s3://$WEB_BUCKET" --recursive --only-show-errors \
  --exclude "*" --include "*.wasm" --content-type application/wasm --cache-control "public,max-age=300"
# the page itself: always revalidated, so a deploy shows up on the next load
aws s3 cp frontend/dist/index.html "s3://$WEB_BUCKET/index.html" --only-show-errors --cache-control "no-cache"

echo "==> refreshing CloudFront"
aws cloudfront create-invalidation --distribution-id "$DIST_ID" --paths "/index.html" "/" \
  --query Invalidation.Id --output text >/dev/null

code=$(curl -s -m 60 -o /dev/null -w '%{http_code}' "$SITE/")
if [ "$code" = 200 ]; then
  echo "OK: frontend uploaded. $SITE shows it within a minute (reload the page)."
else
  echo "Unexpected answer from $SITE: $code" >&2
  exit 1
fi
