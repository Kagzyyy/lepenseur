#!/bin/sh
# Start the app. The database is restored or seeded by the app itself (see web.create_app).
set -eu

mkdir -p "$(dirname "$LEPENSEUR_DB")"

# Warn, do not stop, when the app cannot reach a model: it still serves what is in the database.
if [ -z "${NVIDIA_API_KEY:-}" ] && [ -z "${OPENROUTER_API_KEY:-}" ]; then
  echo "warning: no NVIDIA_API_KEY or OPENROUTER_API_KEY set; new lessons cannot be written" >&2
fi

# --proxy-headers so that rate limits see the visitor's address behind the host's proxy.
# --timeout-graceful-shutdown gives the last backup time to finish.
exec python -m uvicorn lepenseur.web:create_app --factory \
  --host 0.0.0.0 --port "${PORT:-7860}" \
  --proxy-headers --forwarded-allow-ips='*' \
  --timeout-keep-alive 30 --timeout-graceful-shutdown 20 \
  --no-server-header --log-level warning
