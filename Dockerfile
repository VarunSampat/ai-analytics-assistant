# AI-Assistant: one FastAPI process (conversation memory, caches and the
# login throttle live in process memory, so ONE worker; see README).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# Only what the app reads at run time (no tests, no data exports, no secrets).
COPY app ./app
COPY templates ./templates
COPY knowledge ./knowledge
COPY scripts ./scripts
COPY schema.json ./

ARG GIT_SHA=unknown
ENV APP_VERSION=$GIT_SHA
LABEL org.opencontainers.image.title="ai-assistant" \
      org.opencontainers.image.revision=$GIT_SHA

RUN useradd --system --uid 10001 --no-create-home aia
USER aia

EXPOSE 8000
# The chat page answers without sign-in; 127.0.0.1 must be in ALLOWED_HOSTS.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/', timeout=4).status == 200 else 1)"]

# Behind the server's nginx: trust its X-Forwarded-* headers (the port is
# published on 127.0.0.1 only, so nothing else can reach it).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", \
     "--proxy-headers", "--forwarded-allow-ips", "*", "--timeout-keep-alive", "75"]
