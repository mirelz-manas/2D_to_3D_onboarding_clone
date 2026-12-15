# Deploying Atelier on AWS (Lambda) with a public link

Goal: one HTTPS link anyone can open. Only people with a username and password get past the login page.
Every paid action (Meshy 2D → 3D, try-on 2D → 2D) is behind that login and a per-user daily limit.

The backend is already Lambda-ready. The same code runs locally (files under `backend/storage/`) and on
AWS (DynamoDB + S3); setting `TABLE` and `DATA_BUCKET` switches it.

## 1. How the app runs on Lambda

| Concern | Locally | On Lambda |
|---|---|---|
| Jobs, briefs, users, sessions, login failures, quota counters | JSON files in `backend/storage/` | One DynamoDB table (`pk` = kind, `sk` = id, TTL on `expires`) |
| Uploaded photos, GLBs, try-on results | Files in `backend/storage/` | One private S3 bucket (`uploads/`, `generations/<job>/`, `edits/<job>/`) |
| Moving a job forward | A background ticker thread, plus every poll | **Every poll**: `GET /api/v1/generations/{id}` checks the provider once. The page polls every few seconds |
| Long steps (sending photos to try-on, downloading a 20 MB GLB, adding markers, aligning images) | A thread | An **asynchronous invocation of the same function**, delivered by the Lambda Web Adapter as `POST /events` and signed with `WORKER_SECRET` (HMAC, valid 15 minutes) |
| Uploads | `POST /api/uploads/{id}/content` | The browser posts straight to S3 with a **presigned POST** (size-capped, 15 minutes), then calls `/complete`, which checks size and file signature |
| Downloads (GLB, images) | Served by the API | The API answers with a 307 to a **presigned S3 GET** (15 minutes), so nothing large passes through Lambda's 6 MB limit |
| Secrets | `backend/.env` | **Secrets Manager** (`SECRET_ID`), read at start and cached for 5 minutes |

Tested before shipping: the same 33-check end-to-end script passes locally, against a fake AWS (moto: S3,
DynamoDB, Secrets Manager), and against the built container image. Separate checks confirm that with no ticker
a job only moves when polled, and that a try-on job which never started gives its daily slot back.

## 2. Architecture

```
browser ──HTTPS──▶ CloudFront (+ AWS WAF)
                     ├─ /*       ─▶ S3 web bucket (built frontend, private, origin access control)
                     └─ /api/*   ─▶ Lambda function URL ── adds X-Origin-Verify
                                      atelier-api (container image, Lambda Web Adapter, FastAPI)
                                       ├─ DynamoDB table
                                       ├─ S3 data bucket ◀── browser uploads/downloads via presigned links
                                       ├─ Secrets Manager secret
                                       └─ invokes itself asynchronously for long steps (POST /events)
```

The frontend and API share one CloudFront domain, so the login cookie stays first-party and API CORS stays off.
The data bucket is a second origin only for the presigned links, and its CORS allows just your site's origin.

## 3. Steps

All commands use the AWS CLI in one region (e.g. `eu-west-1`). Replace `<region>`, `<acct>` and `<random>`.
A CloudFront certificate for your own domain must be in `us-east-1`.

### 3.1 Secrets

Generate two long random values, then store everything secret in one secret:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # run twice: WORKER_SECRET, ORIGIN_VERIFY_SECRET
```

```bash
aws secretsmanager create-secret --name atelier/prod --secret-string file://secret.json
```

`secret.json` (delete it afterwards):

```json
{"MESHY_API_KEY": "…", "TRYON_API_URL": "…", "WORKER_SECRET": "…", "ORIGIN_VERIFY_SECRET": "…"}
```

Keep the `ORIGIN_VERIFY_SECRET` value for CloudFront (3.7).

### 3.2 Data stores

```bash
aws s3api create-bucket --bucket atelier-prod-data-<random> --create-bucket-configuration LocationConstraint=<region>
aws s3api put-public-access-block --bucket atelier-prod-data-<random> \
  --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws dynamodb create-table --table-name atelier-prod --billing-mode PAY_PER_REQUEST \
  --attribute-definitions AttributeName=pk,AttributeType=S AttributeName=sk,AttributeType=S \
  --key-schema AttributeName=pk,KeyType=HASH AttributeName=sk,KeyType=RANGE
aws dynamodb update-time-to-live --table-name atelier-prod --time-to-live-specification Enabled=true,AttributeName=expires
```

**CORS on the data bucket.** The browser posts uploads to S3 and follows redirects to S3 for GLBs and
images, so S3 must allow your site's origin. Fill in the CloudFront domain once you have it (3.7):

```bash
aws s3api put-bucket-cors --bucket atelier-prod-data-<random> --cors-configuration '{
  "CORSRules": [{"AllowedOrigins": ["https://dxxxx.cloudfront.net"],
                 "AllowedMethods": ["GET", "HEAD", "POST"],
                 "AllowedHeaders": ["*"], "MaxAgeSeconds": 3600}]}'
```

**Delete personal photos automatically.** Uploads and results can show people's hands and faces:

```bash
aws s3api put-bucket-lifecycle-configuration --bucket atelier-prod-data-<random> --lifecycle-configuration '{
  "Rules": [{"ID": "expire-30d", "Status": "Enabled", "Filter": {}, "Expiration": {"Days": 30}}]}'
```

Default encryption is already on for both S3 and DynamoDB.

### 3.3 Backend image

The repo has a `Dockerfile` and a `.dockerignore`. The image leaves out `backend/storage/`, `backend/secrets/`,
every env file, the venv, the dev fakes and the frontend. It runs as a non-root user and sets `DEV_TOOLS=0`
and `COOKIE_SECURE=1`. It is about 590 MB, built from the repo root:

```bash
aws ecr create-repository --repository-name atelier-backend --image-scanning-configuration scanOnPush=true
docker build -t atelier-backend .
docker tag atelier-backend <acct>.dkr.ecr.<region>.amazonaws.com/atelier-backend:v1
aws ecr get-login-password | docker login --username AWS --password-stdin <acct>.dkr.ecr.<region>.amazonaws.com
docker push <acct>.dkr.ecr.<region>.amazonaws.com/atelier-backend:v1
```

Build for `linux/amd64` (or add `--platform linux/arm64` and choose arm64 for the function).

### 3.4 IAM role

Role `atelier-api`, trusted by `lambda.amazonaws.com`, with `AWSLambdaBasicExecutionRole` and this inline
policy, with no `*` resources:

```json
{"Version": "2012-10-17", "Statement": [
  {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
                                 "dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:Scan"],
   "Resource": "arn:aws:dynamodb:<region>:<acct>:table/atelier-prod"},
  {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
   "Resource": "arn:aws:s3:::atelier-prod-data-<random>/*"},
  {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::atelier-prod-data-<random>"},
  {"Effect": "Allow", "Action": "secretsmanager:GetSecretValue",
   "Resource": "arn:aws:secretsmanager:<region>:<acct>:secret:atelier/prod-*"},
  {"Effect": "Allow", "Action": "lambda:InvokeFunction",
   "Resource": "arn:aws:lambda:<region>:<acct>:function:atelier-api"}
]}
```

The last statement lets the function hand long steps to itself.

### 3.5 Lambda function

```bash
aws lambda create-function --function-name atelier-api --package-type Image \
  --code ImageUri=<acct>.dkr.ecr.<region>.amazonaws.com/atelier-backend:v1 \
  --role arn:aws:iam::<acct>:role/atelier-api \
  --memory-size 3008 --timeout 300 --ephemeral-storage Size=2048 \
  --environment 'Variables={SECRET_ID=atelier/prod,TABLE=atelier-prod,DATA_BUCKET=atelier-prod-data-<random>,QUOTA_3D_PER_DAY=5,QUOTA_2D_PER_DAY=20}'
aws lambda put-function-concurrency --function-name atelier-api --reserved-concurrent-executions 10
aws lambda put-function-event-invoke-config --function-name atelier-api --maximum-retry-attempts 1
aws lambda create-function-url-config --function-name atelier-api --auth-type NONE
```

* **No secret is in these variables.** They only say where the table, bucket and secret are, and set the limits.
* **Memory 3008 MB, timeout 300 s:** adding markers and aligning images use numpy and scipy, and the long steps
  download large files. API requests themselves finish in well under a second.
* **Reserved concurrency 10** caps how many copies can run, so a flood of requests can't run up a bill.
* **One retry** for the background steps. Each step claims its job first, so a retry can't run it twice.
* **Function URL auth `NONE`** is safe here because the app refuses every request without the
  `X-Origin-Verify` value that only CloudFront sends (3.7). `/events` additionally needs a valid signature.

Smoke test, which should print 403 (no CloudFront header):

```bash
curl -s -o /dev/null -w '%{http_code}\n' "$(aws lambda get-function-url-config --function-name atelier-api --query FunctionUrl --output text)api/health"
```

### 3.6 Frontend

```bash
cd frontend && npm ci && npm run build
aws s3 sync dist/ s3://atelier-prod-web-<random>/ --delete
```

The web bucket is private too (public access blocked); CloudFront reads it through origin access control.

### 3.7 CloudFront (the public link)

* **Origin 1:** the web bucket with OAC. Default behaviour (`*`), cached. Custom error responses: 403 and 404 →
  `/index.html` with status 200, so app routes like `/asset/…` load the app.
* **Origin 2:** the Lambda function URL's domain, HTTPS only. Add the **custom origin header**
  `X-Origin-Verify: <ORIGIN_VERIFY_SECRET>`.
* **Behaviour `/api/*`** → origin 2: `CachingDisabled` cache policy, `AllViewerExceptHostHeader` origin request
  policy, allowed methods GET, HEAD, OPTIONS, PUT, POST, PATCH, DELETE.
* Viewer protocol policy: **redirect HTTP to HTTPS**, minimum TLS 1.2. HTTPS is also what browsers need before they
  allow the camera for live try-on.
* Response headers policy: HSTS, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`,
  `X-Frame-Options: DENY`.
* Optional: your own domain with an ACM certificate in us-east-1.

For login lockouts, the app takes the visitor's IP from the `CloudFront-Viewer-Address` header; it ignores
`X-Forwarded-For`, which a visitor can fake. The managed `AllViewerExceptHostHeader` policy forwards CloudFront's
viewer headers. If you use a custom policy, include that header. Without it, every visitor looks like the same IP.
Lockouts still work, but per username only.

The distribution's `https://dxxxx.cloudfront.net` (or your domain) is the link you share. Put that origin into the
S3 CORS rule from 3.2.

### 3.8 AWS WAF on the distribution

* AWS managed rule groups: Core rule set, Known bad inputs, Amazon IP reputation list.
* A **rate-based rule** on `/api/auth/login`, e.g. 20 requests per 5 minutes per IP, on top of the app's own lockout.
* A general rate-based rule, e.g. 1,000 requests per 5 minutes per IP.
* Large uploads go straight to S3, not through CloudFront, so the Core rule set's 8 KB body limit doesn't get in the way.

### 3.9 Users

`manage_users.py` writes to whichever store the environment points at. Run it from your own machine with admin
credentials, never through the web app:

```bash
cd backend
TABLE=atelier-prod DATA_BUCKET=atelier-prod-data-<random> AWS_REGION=<region> .venv/bin/python manage_users.py add testingInternal
TABLE=atelier-prod DATA_BUCKET=atelier-prod-data-<random> AWS_REGION=<region> .venv/bin/python manage_users.py list
```

The password goes to `backend/secrets/<user>.password.txt` (only you can read it) and is never printed. Give each tester
**their own** account, so you can see who ran what and remove one person without affecting the others. Local users
are not copied to AWS: create them again there.

### 3.10 Updating

```bash
docker build -t atelier-backend . && docker tag atelier-backend <acct>.dkr.ecr.<region>.amazonaws.com/atelier-backend:v2
docker push <acct>.dkr.ecr.<region>.amazonaws.com/atelier-backend:v2
aws lambda update-function-code --function-name atelier-api --image-uri <acct>.dkr.ecr.<region>.amazonaws.com/atelier-backend:v2
```

## 4. Settings

| Name | Where | Meaning |
|---|---|---|
| `MESHY_API_KEY`, `TRYON_API_URL` | Secret | Paid providers. Unset = saved mock results |
| `WORKER_SECRET` | Secret | Signs background tasks (`POST /events`). Required on Lambda |
| `ORIGIN_VERIFY_SECRET` | Secret | Required value of `X-Origin-Verify`; anything without it gets 403 |
| `SECRET_ID` | Env | Name of the Secrets Manager secret |
| `TABLE`, `DATA_BUCKET` | Env | Both set = DynamoDB + S3 storage |
| `QUOTA_3D_PER_DAY`, `QUOTA_2D_PER_DAY` | Env | Paid jobs per user per UTC day (default 5 and 20; 0 = none) |
| `COOKIE_SECURE` | Env (image: 1) | Session cookie only over HTTPS |
| `DEV_TOOLS` | Env (image: 0) | Developer fixture routes |
| `ALLOWED_ORIGINS` | Env | Cross-origin API callers. Leave unset |
| `WORKER_FUNCTION` | Env | Function for background tasks. Default: itself |

## 5. Security checklist

* **The real risk is your bill.** Anyone with a login can start paid jobs. The app enforces a **per-user daily limit**
  (default 5 × 3D, 20 × 2D, reset at 00:00 UTC). The header shows how many are left, and a slot is given back if a
  job fails before the provider charged for it. Reserved concurrency caps the function. Also set an AWS Budget with an
  email alert, Meshy's own credit limit, and spending limits on the OpenAI account behind the try-on service.
* **The try-on service has no authentication of its own.** Only the backend knows its URL: it lives in Secrets Manager
  and is never sent to the browser.
* **Accounts:** one per tester, long random passwords from `manage_users.py`, sent through a password manager or
  another one-time channel, never in the same message as the link. Remove accounts or reset passwords when the trial ends.
* **Sessions:** HttpOnly, Secure, SameSite=Lax cookies, stored on the server only as SHA-256 hashes with an expiry.
  "Remember me" lasts 30 days, otherwise 12 hours. A password reset signs that user out everywhere. Every
  state-changing request also needs the `X-Requested-With` header, which other sites can't send.
* **Login abuse:** 5 failures per IP (or 20 across all IPs) lock that username for 15 minutes. The counts live in
  DynamoDB, so every Lambda copy shares them. WAF rate-limits on top.
* **Isolation between testers:** jobs, briefs and uploads belong to the user who made them; others get 404.
* **Uploads:** at most 25 MB, enforced by the presigned POST itself; type checked by file signature; random names in S3.
* **Direct access to the function is blocked:** without CloudFront's secret header every request gets 403, so WAF
  can't be bypassed. Background tasks need an HMAC signature less than 15 minutes old.
* **Least privilege:** the role can reach only its own table, bucket, secret and function.
* **No developer surfaces:** `DEV_TOOLS=0`; the API docs (`/docs`, `/openapi.json`) are off.
* **Logging:** set CloudWatch Logs retention to 30 days. The app never logs passwords, cookies, the Meshy key or the try-on URL.
* **Dependencies:** ECR scan-on-push; rebuild the image to pick up security fixes.
* **Data:** tell testers that uploaded photos and results are deleted after 30 days (the lifecycle rule in 3.2).

## 6. Testing the AWS mode locally (no AWS account, no paid calls)

```bash
cd backend && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/moto_server -p 8120                                   # fake S3 + DynamoDB + Secrets Manager
.venv/bin/python dev/fake_meshy.py 8101 <some.glb> /tmp/meshy.log
.venv/bin/python dev/fake_tryon.py 8102 <some.png> /tmp/tryon.log
```

Then create the bucket, table and secret in the fake with boto3 (`AWS_ENDPOINT_URL=http://127.0.0.1:8120`,
any credentials), point the backend at it with `TABLE`, `DATA_BUCKET`, `SECRET_ID` and `AWS_ENDPOINT_URL`, and
use the fake key `msy_fake_test_key` with `MESHY_BASE_URL=http://127.0.0.1:8101/openapi/v1`.
