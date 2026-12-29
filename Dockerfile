# 1177.pdhc — committed from the live mac-mini copy (DEBT-52, 2026-12-29).
FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev gcc && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# pdhc_keyauth is vendored into the build context (the GitHub repo is private,
# so it cannot be pip-installed in an unauthenticated build). 1177 needs
# keyauth >= 723b396 (pdhc_keyauth.security: CSRF + constant-time checks).
# Fail the BUILD, not the running container, if the vendored copy is stale.
RUN test -f pdhc_keyauth/security.py || \
    (echo "pdhc_keyauth missing or older than 723b396 (no security.py); refresh the vendored copy" >&2 && exit 1)

EXPOSE 9036

CMD ["gunicorn", "--bind", "0.0.0.0:9036", "--workers", "2", "--timeout", "120", "app:create_app()"]
