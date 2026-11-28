# Sara web dashboard — CLOUD_MODE image (Render free plan, or any Docker host).
#
#   docker build -t sara-ai .
#   docker run --rm -p 10000:10000 -e SARA_PIN=choose-a-long-pin -e ANTHROPIC_API_KEY=... sara-ai
#
# The app runs from the source tree (PYTHONPATH=/app/src), not from
# site-packages, because it locates models/ and its data files relative to the
# project root.

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/src \
    SARA_MODE=cloud \
    PORT=10000

WORKDIR /app

# Dependencies first so code changes don't invalidate this layer.
COPY requirements.txt .
RUN pip install -r requirements.txt

# Unprivileged user: even if something slipped past the cloud guards, it could
# not power off the container or write outside /app.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin sara

COPY --chown=sara:sara src ./src
COPY --chown=sara:sara models ./models
RUN chown sara:sara /app

USER sara

EXPOSE 10000

# Container-level probe (Render uses healthCheckPath from render.yaml).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"10000\")}/health',timeout=4)" || exit 1

# $PORT is supplied by Render at runtime. --proxy-headers makes the app see
# the original https scheme from Render's TLS-terminating proxy.
CMD ["sh", "-c", "exec uvicorn my_python_project.server:app --host 0.0.0.0 --port ${PORT:-10000} --proxy-headers --forwarded-allow-ips='*' --no-server-header"]
