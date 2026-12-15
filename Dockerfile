# Atelier backend for AWS Lambda (container image + AWS Lambda Web Adapter).
# The same image serves the API (function URL, behind CloudFront) and runs the background
# tasks, which arrive as asynchronous invocations on POST /events (see backend/jobs.py).
FROM public.ecr.aws/docker/library/python:3.14-slim

# Lambda Web Adapter: turns Lambda invocations into HTTP requests to uvicorn on :8080.
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:0.9.1 /lambda-adapter /opt/extensions/lambda-adapter
ENV AWS_LWA_PORT=8080 \
    AWS_LWA_PASS_THROUGH_PATH=/events \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    DEV_TOOLS=0 \
    COOKIE_SECURE=1

WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt

# Code and read-only data (catalogue GLBs, model photos, reference renders).
# .dockerignore keeps out storage/, secrets/, env files, the venv and dev tools.
COPY backend/ backend/
COPY rings/ rings/
COPY earrings/ earrings/
COPY *.jpg *.jpeg *.png ./

RUN useradd --uid 10001 --no-create-home app
USER app
EXPOSE 8080
CMD ["uvicorn", "app:app", "--app-dir", "backend", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-server-header"]
