# Deployment on AWS

The app runs on AWS Lambda behind CloudFront, in the AWS account of the **`sandbox`** CLI profile, region
**`us-west-2`**. Anyone with the link sees a sign-in page; only people with an account get further.

**Public link:** https://d1y4s1ak0noi6j.cloudfront.net

- [1. What is deployed and where to find it](#1-what-is-deployed-and-where-to-find-it)
- [2. How it works](#2-how-it-works)
- [3. Everyday tasks](#3-everyday-tasks): update the frontend, update the backend, change a setting, manage users, read logs
- [4. First-time setup](#4-first-time-setup), as it was done
- [5. Settings reference](#5-settings-reference)
- [6. Security notes](#6-security-notes)
- [7. Costs and tearing down](#7-costs-and-tearing-down)
- [8. Testing the AWS mode locally](#8-testing-the-aws-mode-locally)

## 1. What is deployed and where to find it

All names below come from the **settings file**, `3d_onboarding_clone-deploy.sh` in the project root. That file
holds every name and ID, plus the two generated secrets (`WORKER_SECRET` and `ORIGIN_VERIFY_SECRET`). It is
git-ignored, excluded from the Docker image and readable only by its owner. **It exists only on the machine that
did the deployment.** Load it before running any command in this document:

```bash
cd <project folder> && source ./3d_onboarding_clone-deploy.sh
```

It also sets `AWS_PROFILE=sandbox`, so every command goes to the right account.

| What | Name (settings variable) | Where to look |
|---|---|---|
| Public link | `$SITE` | https://d1y4s1ak0noi6j.cloudfront.net |
| CloudFront distribution | `$DIST_ID` | Console → CloudFront → Distributions |
| CloudFront function (app routes → `index.html`) | `3d_onboarding_clone_spa_rewrite` | Console → CloudFront → Functions. Source: [`deploy/spa-rewrite.js`](deploy/spa-rewrite.js) |
| Web bucket (built frontend) | `$WEB_BUCKET` = `3d-onboarding-clone-web-<suffix>` | Console → S3. Private; only CloudFront can read it |
| Data bucket (user files) | `$DATA_BUCKET` = `3d-onboarding-clone-data-<suffix>` | Console → S3. `uploads/` photos, `generations/<job>/` 3D models, `edits/<job>/` try-on results. Deleted after 30 days |
| Database (users, sessions, jobs, briefs, limits) | `$TABLE` = `3d_onboarding_clone` | Console → DynamoDB → Tables. One record per item: `pk` = kind (`user`, `session`, `job`, …), `sk` = id |
| Backend function | `$FN` = `3d_onboarding_clone` | Console → Lambda → Functions. Settings under Configuration → Environment variables |
| Function's direct address | `$FN_URL` | Refuses anything that doesn't come through CloudFront (403) |
| Backend image | `$REPO` = `3d_onboarding_clone`, current image in `$IMAGE` | Console → ECR → Repositories. One tag per deploy (date-time) |
| Function's permissions | `$ROLE` = `3d_onboarding_clone_role` | Console → IAM → Roles |
| Logs | `/aws/lambda/3d_onboarding_clone` | Console → CloudWatch → Log groups, or `aws logs tail` (see 3.6) |
| Login passwords | `backend/secrets/<user>.aws.password.txt` | Only on the machine that created the user; never in git or AWS |

In the code:

| Concern | File |
|---|---|
| Local files or DynamoDB + S3 (chosen by `TABLE` + `DATA_BUCKET`) | `backend/store.py` |
| Settings lookup (env file, environment, optional Secrets Manager) | `backend/config.py` |
| Jobs that advance on each status check; background steps via `POST /events` | `backend/jobs.py` |
| Login, sessions, lockout, CloudFront header check | `backend/auth.py` |
| Optional daily limits | `backend/quota.py` |
| Container image | `Dockerfile`, `.dockerignore` |
| Deployment scripts and tools | `deploy/` |

## 2. How it works

```
browser ─HTTPS─▶ CloudFront ─┬─ /*      ▶ web bucket (frontend; app routes rewritten to index.html)
                             └─ /api/*  ▶ Lambda function URL ── CloudFront adds X-Origin-Verify
                                            3d_onboarding_clone (container image, FastAPI)
                                             ├─ DynamoDB table
                                             ├─ data bucket ◀── browser uploads and downloads via signed links
                                             └─ calls itself asynchronously for long steps (POST /events)
```

- **Lambda keeps nothing between requests,** so all state lives in DynamoDB and S3. Each running copy is interchangeable.
- **Jobs move forward when the page checks their status.** Each check asks Meshy or the try-on service once. Long steps
  (sending photos to try-on, downloading the 3D model, adding markers, aligning images) run as a separate
  asynchronous call of the same function, signed with `WORKER_SECRET` and valid for 15 minutes.
- **Large files never pass through Lambda,** whose limit is 6 MB. Uploads go from the browser straight to S3 with a
  signed form (at most 25 MB), and downloads are redirects to signed S3 links that last 15 minutes. Signed links
  use the regional S3 address, `<bucket>.s3.us-west-2.amazonaws.com`.
- **The function URL is public, but useless on its own:** without CloudFront's secret `X-Origin-Verify` header,
  every request gets 403.
- **Everything bills per use:** Lambda, DynamoDB (on demand) and CloudFront cost about nothing while idle.

## 3. Everyday tasks

**Needs:** the settings file (section 1), the AWS CLI, Podman or Docker, Node 20+, and the backend's Python
environment (`backend/.venv`, from the README). Its up-to-date AWS SDK runs the Python tools, because some
CLI versions are too old for a few options.

### 3.1 Update the frontend code

After changing anything under `frontend/`:

```bash
deploy/update-frontend.sh
```

[`deploy/update-frontend.sh`](deploy/update-frontend.sh) does the following:
1. Checks you're logged in to the deployment's AWS account, and stops if not.
2. Runs `npm ci` and `npm run build`.
3. Uploads `frontend/dist/` to the web bucket with the right caching per file type:
   - fingerprinted bundles in `assets/` are cached for a year;
   - models and icons for 5 minutes;
   - `.wasm` files get the `application/wasm` type;
   - `index.html` is always revalidated.
4. Tells CloudFront to drop its copy of the page, and checks the site answers 200.

The change is live within about a minute. Reload the page to see it.

### 3.2 Update the backend code

After changing anything under `backend/`, or files the image includes (`rings/`, `earrings/`, model photos):

```bash
deploy/update-backend.sh
```

[`deploy/update-backend.sh`](deploy/update-backend.sh) does the following:
1. Checks the AWS account.
2. Builds the image with a new date-time tag.
3. Pushes it to ECR.
4. Switches the function to it, and records the new image in the settings file.
5. Checks `/api/health` answers 401, meaning the app is reachable but you're not signed in.

It prints a **rollback command** pointing back to the previous image. With Docker instead of Podman, run
`CONTAINER=docker deploy/update-backend.sh`. A rebuild takes a few minutes; the switch itself takes seconds.

**If you changed both,** and the frontend depends on a new API, update the backend first, then the frontend.

**To roll back later,** list the images and pick a tag:

```bash
aws ecr describe-images --repository-name $REPO --query 'sort_by(imageDetails,&imagePushedAt)[].imageTags[0]' --output text
```

```bash
aws lambda update-function-code --function-name $FN --image-uri $ACCT.dkr.ecr.$AWS_REGION.amazonaws.com/$REPO:<tag>
```

### 3.3 Change a setting or a key

Settings are the function's environment variables (section 5). [`deploy/lambda-settings.py`](deploy/lambda-settings.py)
changes one without printing any values, and keeps all the others:

```bash
backend/.venv/bin/python deploy/lambda-settings.py list
```

```bash
backend/.venv/bin/python deploy/lambda-settings.py set MESHY_API_KEY
```

With no value given, it asks for one and hides what you type. Examples:
- **Turn on daily limits:** `… set QUOTA_3D_PER_DAY 5`. Turn them off again with `… unset QUOTA_3D_PER_DAY`.
- **Use saved mock results instead of the paid try-on service:** `… unset TRYON_API_URL`.

Changes apply to new requests within seconds. No rebuild is needed.

### 3.4 Manage users

Users live in DynamoDB. Run these from the project root; the password goes to
`backend/secrets/<user>.aws.password.txt`, readable only by you, and is never printed:

```bash
(cd backend && TABLE=$TABLE DATA_BUCKET=$DATA_BUCKET .venv/bin/python manage_users.py add <user>)
```

Swap `add` for `reset` (new password, signs that user out everywhere), `remove`, or `list` (no user name).
Give each tester **their own** account, and send the password through a password manager, never in the same
message as the link.

### 3.5 Upload a new catalogue piece

Catalogue GLBs (`rings/`, `earrings/`) and reference renders (`backend/fixtures/renders/`) are part of the image.
Add them locally as described in the README, then run `deploy/update-backend.sh`.

### 3.6 Logs and troubleshooting

```bash
aws logs tail /aws/lambda/$FN --since 15m --follow
```

| Symptom | Likely cause |
|---|---|
| `{"detail":"Forbidden"}` from the site | The CloudFront header and `ORIGIN_VERIFY_SECRET` don't match (e.g. the secret was changed on only one side) |
| AWS's own `{"Message":"Forbidden…"}` | The function URL permissions are missing (step 4.5g) |
| Photo upload fails in the browser | The data bucket's CORS rule doesn't list `$SITE` (step 4.7c) |
| A job sits at one stage | Check the logs for the background step; leaving the page open keeps the status checks going |
| Commands go to the wrong account | `AWS_PROFILE` isn't set: load the settings file |
| CLI shows `:` and waits | That's the pager: press `q`, then `export AWS_PAGER=""` |

## 4. First-time setup

This is how the deployment was created, kept here for re-creating it or setting up a second copy. Run each block from
the project root, in one terminal, in order. Steps 4.5–4.7 use the backend's Python environment wherever the
installed AWS CLI was too old.

### 4.1 Settings file

```bash
export AWS_PROFILE=sandbox && aws sts get-caller-identity
```

```bash
SUFFIX=$(python3 -c "import secrets; print(secrets.token_hex(3))")
cat > ./3d_onboarding_clone-deploy.sh <<EOF
export AWS_PROFILE=$AWS_PROFILE
export AWS_PAGER=""
export AWS_REGION=us-west-2
export AWS_DEFAULT_REGION=us-west-2
export ACCT=$(aws sts get-caller-identity --query Account --output text)
export SUFFIX=$SUFFIX
export APP=3d_onboarding_clone
export TABLE=3d_onboarding_clone
export DATA_BUCKET=3d-onboarding-clone-data-$SUFFIX
export WEB_BUCKET=3d-onboarding-clone-web-$SUFFIX
export FN=3d_onboarding_clone
export REPO=3d_onboarding_clone
export ROLE=3d_onboarding_clone_role
EOF
chmod 600 ./3d_onboarding_clone-deploy.sh && source ./3d_onboarding_clone-deploy.sh
```

S3 bucket names can't contain underscores, hence the hyphens.

### 4.2 Data bucket and table

```bash
aws s3api create-bucket --bucket $DATA_BUCKET --create-bucket-configuration LocationConstraint=$AWS_REGION
aws s3api put-public-access-block --bucket $DATA_BUCKET --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-lifecycle-configuration --bucket $DATA_BUCKET --lifecycle-configuration '{"Rules":[{"ID":"expire-30d","Status":"Enabled","Filter":{},"Expiration":{"Days":30}}]}'
aws dynamodb create-table --table-name $TABLE --billing-mode PAY_PER_REQUEST --attribute-definitions AttributeName=pk,AttributeType=S AttributeName=sk,AttributeType=S --key-schema AttributeName=pk,KeyType=HASH AttributeName=sk,KeyType=RANGE
aws dynamodb wait table-exists --table-name $TABLE && aws dynamodb update-time-to-live --table-name $TABLE --time-to-live-specification Enabled=true,AttributeName=expires
```

The TTL on `expires` makes DynamoDB delete old sessions and lockout counts by itself.

### 4.3 Image repository and first image

```bash
echo "export IMAGE=$ACCT.dkr.ecr.$AWS_REGION.amazonaws.com/$REPO:v1" >> ./3d_onboarding_clone-deploy.sh && source ./3d_onboarding_clone-deploy.sh
aws ecr create-repository --repository-name $REPO --image-scanning-configuration scanOnPush=true
aws ecr get-login-password | podman login --username AWS --password-stdin $ACCT.dkr.ecr.$AWS_REGION.amazonaws.com
podman build --platform linux/amd64 --format docker -t $IMAGE . && podman push $IMAGE
```

### 4.4 IAM role

```bash
aws iam create-role --role-name $ROLE --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
aws iam attach-role-policy --role-name $ROLE --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
aws iam put-role-policy --role-name $ROLE --policy-name app-access --policy-document "$(cat <<EOF
{"Version": "2012-10-17", "Statement": [
  {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query"],
   "Resource": "arn:aws:dynamodb:$AWS_REGION:$ACCT:table/$TABLE"},
  {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"], "Resource": "arn:aws:s3:::$DATA_BUCKET/*"},
  {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::$DATA_BUCKET"},
  {"Effect": "Allow", "Action": "lambda:InvokeFunction", "Resource": "arn:aws:lambda:$AWS_REGION:$ACCT:function:$FN"}
]}
EOF
)"
```

These are exactly the calls the backend makes. `ListBucket` only lets S3 answer "not found" correctly instead
of "access denied". `InvokeFunction` on itself is how long steps are handed off.

### 4.5 Lambda function

**a.** Generate the two secrets into the settings file. They are never printed:

```bash
for N in WORKER_SECRET ORIGIN_VERIFY_SECRET; do echo "export $N=$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')" >> ./3d_onboarding_clone-deploy.sh; done && source ./3d_onboarding_clone-deploy.sh
```

**b.** Enter the provider keys. Input is hidden; leave one blank to use saved mock results for that task:

```bash
read -rsp "Meshy API key: " MESHY_API_KEY; echo; read -rsp "Try-on API URL: " TRYON_API_URL; echo; export MESHY_API_KEY TRYON_API_URL
```

**c.** Create the function, then wait until it's active. Add `QUOTA_3D_PER_DAY` / `QUOTA_2D_PER_DAY` to the list to start with daily limits:

```bash
ENVJSON=$(python3 -c 'import json, os; v = {k: os.environ.get(k, "") for k in ["TABLE", "DATA_BUCKET", "WORKER_SECRET", "ORIGIN_VERIFY_SECRET", "MESHY_API_KEY", "TRYON_API_URL"]}; print(json.dumps({"Variables": {k: x for k, x in v.items() if x}}))') && aws lambda create-function --function-name $FN --package-type Image --code ImageUri=$IMAGE --role arn:aws:iam::$ACCT:role/$ROLE --architectures x86_64 --memory-size 3008 --timeout 300 --ephemeral-storage Size=2048 --environment "$ENVJSON" --query FunctionArn --output text; unset ENVJSON
aws lambda wait function-active-v2 --function-name $FN
```

If you get "role cannot be assumed", the role is still propagating: wait 10 seconds and retry.

**d.** Cap concurrency, only if `aws lambda get-account-settings --query AccountLimit.ConcurrentExecutions` shows 1000. New accounts with a limit of 10 can't reserve any:

```bash
aws lambda put-function-concurrency --function-name $FN --reserved-concurrent-executions 5
```

**e.** Retry a crashed background step once, and drop it after 15 minutes, which is how long its signature is valid:

```bash
aws lambda put-function-event-invoke-config --function-name $FN --maximum-retry-attempts 1 --maximum-event-age-in-seconds 900
```

**f.** Create the function URL and save it:

```bash
aws lambda create-function-url-config --function-name $FN --auth-type NONE
echo "export FN_URL=$(aws lambda get-function-url-config --function-name $FN --query FunctionUrl --output text)" >> ./3d_onboarding_clone-deploy.sh && source ./3d_onboarding_clone-deploy.sh
```

**g.** Allow public calls through the URL only. AWS requires both permissions. The second needs
`InvokedViaFunctionUrl`, which older CLIs don't know, so it's added with the Python SDK:

```bash
aws lambda add-permission --function-name $FN --statement-id FunctionURLAllowPublicAccess --action lambda:InvokeFunctionUrl --principal "*" --function-url-auth-type NONE
backend/.venv/bin/python -c "import boto3, os; boto3.client('lambda').add_permission(FunctionName=os.environ['FN'], StatementId='FunctionURLAllowInvoke', Action='lambda:InvokeFunction', Principal='*', InvokedViaFunctionUrl=True); print('ok')"
```

**h.** Check. You should get 403 without the header and 401 with it:

```bash
curl -s -w ' [%{http_code}]\n' ${FN_URL}api/health; curl -s -w ' [%{http_code}]\n' -H "X-Origin-Verify: $ORIGIN_VERIFY_SECRET" ${FN_URL}api/health
```

### 4.6 Web bucket and frontend

```bash
aws s3api create-bucket --bucket $WEB_BUCKET --create-bucket-configuration LocationConstraint=$AWS_REGION
aws s3api put-public-access-block --bucket $WEB_BUCKET --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
```

The files are uploaded by `deploy/update-frontend.sh` once CloudFront exists (4.7).

### 4.7 CloudFront

**a.** Create the rewrite function and the origin access control (CloudFront's identity for reading the private web bucket):

```bash
backend/.venv/bin/python - >> ./3d_onboarding_clone-deploy.sh <<'EOF'
import boto3, os
e, cf = os.environ, boto3.client("cloudfront")
name = e["APP"] + "_spa_rewrite"
etag = cf.create_function(Name=name, FunctionCode=open("deploy/spa-rewrite.js", "rb").read(),
    FunctionConfig={"Comment": "App routes to index.html", "Runtime": "cloudfront-js-2.0"})["ETag"]
arn = cf.publish_function(Name=name, IfMatch=etag)["FunctionSummary"]["FunctionMetadata"]["FunctionARN"]
oac = cf.create_origin_access_control(OriginAccessControlConfig={"Name": e["APP"] + "_web",
    "SigningProtocol": "sigv4", "SigningBehavior": "always", "OriginAccessControlOriginType": "s3"})["OriginAccessControl"]["Id"]
print(f"export SPA_FN_ARN={arn}\nexport OAC_ID={oac}")
EOF
source ./3d_onboarding_clone-deploy.sh
```

**b.** Create the distribution:

```bash
backend/.venv/bin/python - >> ./3d_onboarding_clone-deploy.sh <<'EOF'
import boto3, os, time
e, cf = os.environ, boto3.client("cloudfront")
GET_HEAD = {"Quantity": 2, "Items": ["GET", "HEAD"]}
SECURITY_HEADERS = "67f7725c-6f97-4210-82d7-5512b31e9d03"   # AWS managed: HSTS, nosniff, frame and referrer rules
cfg = {
    "CallerReference": str(time.time()), "Comment": e["APP"], "Enabled": True,
    "DefaultRootObject": "index.html", "HttpVersion": "http2and3", "PriceClass": "PriceClass_All",
    "ViewerCertificate": {"CloudFrontDefaultCertificate": True},
    "Origins": {"Quantity": 2, "Items": [
        {"Id": "web", "DomainName": f"{e['WEB_BUCKET']}.s3.{e['AWS_REGION']}.amazonaws.com",
         "S3OriginConfig": {"OriginAccessIdentity": ""}, "OriginAccessControlId": e["OAC_ID"]},
        {"Id": "api", "DomainName": e["FN_URL"].split("//")[1].rstrip("/"),
         "CustomOriginConfig": {"HTTPPort": 80, "HTTPSPort": 443, "OriginProtocolPolicy": "https-only",
                                "OriginSslProtocols": {"Quantity": 1, "Items": ["TLSv1.2"]}, "OriginReadTimeout": 60},
         "CustomHeaders": {"Quantity": 1, "Items": [{"HeaderName": "X-Origin-Verify", "HeaderValue": e["ORIGIN_VERIFY_SECRET"]}]}}]},
    "DefaultCacheBehavior": {
        "TargetOriginId": "web", "ViewerProtocolPolicy": "redirect-to-https", "Compress": True,
        "CachePolicyId": "658327ea-f89d-4fab-a63d-7e88639e58f6",            # AWS managed: CachingOptimized
        "ResponseHeadersPolicyId": SECURITY_HEADERS,
        "AllowedMethods": {**GET_HEAD, "CachedMethods": GET_HEAD},
        "FunctionAssociations": {"Quantity": 1, "Items": [{"FunctionARN": e["SPA_FN_ARN"], "EventType": "viewer-request"}]}},
    "CacheBehaviors": {"Quantity": 1, "Items": [{
        "PathPattern": "/api/*", "TargetOriginId": "api", "ViewerProtocolPolicy": "redirect-to-https", "Compress": True,
        "CachePolicyId": "4135ea2d-6df8-44a3-9df3-4b5a84be39ad",            # AWS managed: CachingDisabled
        "OriginRequestPolicyId": "b689b0a8-53d0-40ab-baf2-68738e2966ac",    # AWS managed: AllViewerExceptHostHeader
        "ResponseHeadersPolicyId": SECURITY_HEADERS,
        "AllowedMethods": {"Quantity": 7, "Items": ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"], "CachedMethods": GET_HEAD}}]},
}
d = cf.create_distribution(DistributionConfig=cfg)["Distribution"]
print(f"export DIST_ID={d['Id']}\nexport DIST_ARN={d['ARN']}\nexport SITE=https://{d['DomainName']}")
EOF
source ./3d_onboarding_clone-deploy.sh && echo $SITE
```

- `/api/*` is never cached and forwards the browser's headers and cookies.
- `/events` isn't routed at all, so background steps can't be triggered through the public link.
- Custom error pages are deliberately **not** used for app routes, since they would also rewrite the API's own 403 and 404 answers. The rewrite function handles app routes instead.

**c.** Let only this distribution read the web bucket, and let pages from `$SITE` use the data bucket's signed links:

```bash
aws s3api put-bucket-policy --bucket $WEB_BUCKET --policy "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Sid\":\"CloudFrontRead\",\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"cloudfront.amazonaws.com\"},\"Action\":\"s3:GetObject\",\"Resource\":\"arn:aws:s3:::$WEB_BUCKET/*\",\"Condition\":{\"StringEquals\":{\"AWS:SourceArn\":\"$DIST_ARN\"}}}]}"
aws s3api put-bucket-cors --bucket $DATA_BUCKET --cors-configuration "{\"CORSRules\":[{\"AllowedOrigins\":[\"$SITE\"],\"AllowedMethods\":[\"GET\",\"HEAD\",\"POST\"],\"AllowedHeaders\":[\"*\"],\"MaxAgeSeconds\":3600}]}"
```

**d.** Upload the frontend, wait for CloudFront (up to 15 minutes), then check. Expect `200`, `200`, then `401`:

```bash
deploy/update-frontend.sh && aws cloudfront wait distribution-deployed --id $DIST_ID
echo "$(curl -s -o /dev/null -w '%{http_code}' $SITE/) $(curl -s -o /dev/null -w '%{http_code}' $SITE/asset/test) $(curl -s -o /dev/null -w '%{http_code}' $SITE/api/health)"
```

### 4.8 First user

See 3.4.

## 5. Settings reference

These are the function's environment variables. Change them with `deploy/lambda-settings.py` (3.3).

| Name | Meaning |
|---|---|
| `TABLE`, `DATA_BUCKET` | Both set = DynamoDB + S3 storage (otherwise local files) |
| `MESHY_API_KEY` | Meshy key. Unset = saved mock 3D results |
| `TRYON_API_URL` | Try-on service. Unset = saved mock 2D results. **Keep it private:** the service has no login of its own |
| `WORKER_SECRET` | Signs the function's own background calls (`POST /events`). Required |
| `ORIGIN_VERIFY_SECRET` | Must match CloudFront's `X-Origin-Verify` header. Changing it means updating the CloudFront origin too |
| `QUOTA_3D_PER_DAY`, `QUOTA_2D_PER_DAY` | Optional paid jobs per user per UTC day. Unset = no limit (current setting); `0` = blocked |
| `COOKIE_SECURE`, `DEV_TOOLS` | Set in the image (`1`, `0`): HTTPS-only cookie, no developer routes |
| `SECRET_ID` | Optional: read the secret values from a Secrets Manager secret instead (not used here) |
| `WORKER_FUNCTION`, `ALLOWED_ORIGINS` | Rarely needed: another function for background steps; cross-origin API callers |

The same names work locally in `backend/.env` (see `backend/.env.example`).

## 6. Security notes

- **Your bill is the main risk.** Daily limits are off, so anyone with a login can start paid jobs. Keep accounts few,
  set an **AWS Budget alert** and a **credit limit in Meshy** and in the account behind the try-on service, or turn
  limits on (3.3).
- **Secrets** (`MESHY_API_KEY`, `TRYON_API_URL`, the two generated secrets) are Lambda environment variables:
  encrypted at rest, but visible to anyone who can view the function in this AWS account. Keep account access tight,
  or move them to Secrets Manager (`SECRET_ID`).
- **Access:** without CloudFront's secret header, the function URL answers 403. Background calls need a valid
  signature less than 15 minutes old. Every API route needs a session.
- **Sessions:** HttpOnly, Secure, SameSite=Lax cookies, stored only as hashes; 12 hours, or 30 days with "Remember me".
  A password reset signs that user out everywhere.
- **Login abuse:** 5 wrong passwords from one IP (or 20 from anywhere) lock that username for 15 minutes. The IP comes
  from CloudFront's `CloudFront-Viewer-Address` header; `X-Forwarded-For` is ignored. There is no WAF in front.
- **Isolation:** users only see their own jobs, briefs and uploads.
- **Personal data:** uploaded photos can show hands and faces. The data bucket deletes everything after 30 days.
  Tell testers.
- **Least privilege:** the role reaches only its own table, data bucket and function.

## 7. Costs and tearing down

**Idle cost** is under $1/month: ECR stores about 230 MB per image (about $0.02/month each), plus a little S3. Lambda,
DynamoDB and CloudFront charge per request. To keep ECR small, delete old image tags in the console (ECR →
repository → select → Delete).

**To remove everything** when the PoC ends, delete in this order. This can't be undone, and deletes all user data:
1. **CloudFront:** Console → CloudFront → the distribution → **Disable**. When it shows *Deployed*, **Delete** it.
   Then delete the function `3d_onboarding_clone_spa_rewrite` and the origin access control `3d_onboarding_clone_web`.
2. **Lambda:**

   ```bash
   aws lambda delete-function --function-name $FN
   ```

3. **ECR:**

   ```bash
   aws ecr delete-repository --repository-name $REPO --force
   ```

4. **S3:**

   ```bash
   aws s3 rb s3://$WEB_BUCKET --force && aws s3 rb s3://$DATA_BUCKET --force
   ```

5. **DynamoDB:**

   ```bash
   aws dynamodb delete-table --table-name $TABLE
   ```

6. **IAM:**

   ```bash
   aws iam delete-role-policy --role-name $ROLE --policy-name app-access && aws iam detach-role-policy --role-name $ROLE --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole && aws iam delete-role --role-name $ROLE
   ```

7. **Logs:**

   ```bash
   aws logs delete-log-group --log-group-name /aws/lambda/$FN
   ```

## 8. Testing the AWS mode locally

The AWS code paths can be tested without an AWS account or paid calls: moto fakes S3, DynamoDB and Secrets Manager,
and `backend/dev/` has fake Meshy and try-on servers.

```bash
backend/.venv/bin/pip install -r backend/requirements-dev.txt
backend/.venv/bin/moto_server -p 8120
backend/.venv/bin/python backend/dev/fake_meshy.py 8101 <some.glb> /tmp/meshy.log
backend/.venv/bin/python backend/dev/fake_tryon.py 8102 <some.png> /tmp/tryon.log
```

Then:
1. Create a bucket and table in moto with boto3 (`AWS_ENDPOINT_URL=http://127.0.0.1:8120`, any credentials).
2. Start the backend with `TABLE`, `DATA_BUCKET` and `AWS_ENDPOINT_URL` set, `MESHY_API_KEY=msy_fake_test_key`,
   `MESHY_BASE_URL=http://127.0.0.1:8101/openapi/v1` and `TRYON_API_URL=http://127.0.0.1:8102`.
3. Add `AWS_LAMBDA_FUNCTION_NAME=x WORKER_INLINE=1` to mimic Lambda: no background ticker, jobs move only when
   checked, and background steps run in-process.
