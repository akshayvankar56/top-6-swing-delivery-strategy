# syntax=docker/dockerfile:1.7
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml README.md config.yaml ./
COPY swing ./swing
RUN --mount=type=secret,id=ca_bundle \
    if [ -f /run/secrets/ca_bundle ]; then PIP_CERT=/run/secrets/ca_bundle pip install --no-cache-dir .; else pip install --no-cache-dir .; fi
RUN useradd --uid 10001 --create-home swing && mkdir /app/data && chown -R swing:swing /app

USER swing
EXPOSE 3000
CMD ["sh", "-c", "exec uvicorn swing.app:app --host 0.0.0.0 --port ${PORT:-3000}"]
