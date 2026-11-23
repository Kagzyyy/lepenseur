# LePenseur: the web app, the background workers and the check sandbox, in one process.
#
# One container, one worker process. The job state (which lessons are being written, which
# steps are being checked) lives in memory, so a second process would not see it.
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# util-linux for `unshare`, which gives each check script an empty network namespace where the
# host allows it (the app works, and says so in /readyz, where it does not).
RUN apt-get update && apt-get install -y --no-install-recommends util-linux curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 app

WORKDIR /app
COPY requirements.lock .
RUN pip install -r requirements.lock

COPY --chown=app:app lepenseur lepenseur
COPY --chown=app:app config config
COPY --chown=app:app seed.db seed.db
COPY --chown=app:app docker-entrypoint.sh docker-entrypoint.sh

USER app
ENV PYTHONPATH=/app \
    LEPENSEUR_DB=/home/app/data/lepenseur.db \
    LEPENSEUR_SEED=/app/seed.db \
    PORT=7860
RUN mkdir -p /home/app/data
EXPOSE 7860

# A tmpfs or a volume at /home/app/data keeps the database between restarts. On a host with no
# disk, set LEPENSEUR_BACKUP (see RUNBOOK.md) and it is restored on start and saved on a timer.
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT}/healthz" || exit 1

ENTRYPOINT ["sh", "/app/docker-entrypoint.sh"]
