# Runbook

How to run LePenseur as a public service, what to watch, and what to do when something breaks.

## Shape of the service

One process: the web app, the background workers (scoping, lesson writing, derivation checks) and
the check sandbox (a child process per script). State lives in one SQLite file. Job state is in
memory, so **run exactly one process** (`--workers 1`, the default).

```
browser ──▶ FastAPI (web.py) ──▶ SQLite (WAL)
                │                   ▲
                └──▶ JobManager ────┘  threads: ask → scope → build lesson → check steps
                          │
                          └──▶ model providers (NVIDIA, then OpenRouter), at most N calls at once
```

## Configuration

Everything is an environment variable. Defaults suit a small public deployment.

| Variable | Default | Meaning |
|---|---|---|
| `NVIDIA_API_KEY`, `OPENROUTER_API_KEY` | none | Model providers, tried in the order of `config/default.toml`. At least one is needed to write lessons. |
| `LEPENSEUR_DB` | `lepenseur.db` | Database path. The image uses `/home/app/data/lepenseur.db`. |
| `LEPENSEUR_SEED` | `seed.db` if present | Copied to `LEPENSEUR_DB` on first start when there is no database and no backup. |
| `LEPENSEUR_BACKUP` | none | `hf://datasets/<owner>/<repo>` (a **private** dataset; needs `HF_TOKEN`) or `file:///dir`. |
| `LEPENSEUR_BACKUP_INTERVAL` | `1800` | Seconds between snapshots (only when the database changed). |
| `LEPENSEUR_BUILDS` | `1` | `0` stops all new lessons; existing lessons still open. |
| `LEPENSEUR_CHECKS` | `1` | `0` skips the background derivation checks, so no model-written code ever runs. Steps then stay "not checked". |
| `LEPENSEUR_WORKERS` | `2` | Concurrent derivation checks. |
| `LEPENSEUR_MODEL_CONCURRENCY` | `4` | Model calls in flight at once, across all work. Interactive calls (scoping, lessons, grading) go ahead of the background checks, which have their own two slots and yield while anyone is waiting. Lower it if providers rate-limit. |
| `LEPENSEUR_ASKS_DAILY` | `30` | Requests per user per day, accepted or refused. |
| `LEPENSEUR_BUILDS_DAILY` | `8` | New lessons per user per day. |
| `LEPENSEUR_SITE_BUILDS_DAILY` | `200` | New lessons per day, whole site. |
| `LEPENSEUR_MAX_QUEUE` | `25` | Lessons waiting for their checks before new requests are turned away. |
| `LEPENSEUR_USER_DAILY`, `LEPENSEUR_SITE_DAILY` | `60`, `1500` | Graded tutor answers per user and per site per day. |
| `LEPENSEUR_MAX_USERS` | `2000` | Sign-up cap. |
| `LEPENSEUR_IP_PER_MINUTE` | `240` | API requests per client address per minute. |
| `LEPENSEUR_COOKIE_SAMESITE` | `lax` | `none` only if the site must work inside another site's iframe (see below). |
| `LEPENSEUR_COOKIE_SECURE` | `auto` | `auto` follows the request scheme; `1` forces it. |
| `LEPENSEUR_ALLOWED_ORIGINS` | none | Extra origins allowed to send state-changing requests. |
| `LEPENSEUR_ADMIN_TOKEN` | none | Enables `GET /api/admin/metrics` with header `X-Admin-Token`. |
| `LEPENSEUR_LOG_LEVEL` | `INFO` | |

Quotas are the cost control. On free model tiers the binding limit is the provider's, not money:
if lessons start failing with "model unavailable", lower `LEPENSEUR_SITE_BUILDS_DAILY` and
`LEPENSEUR_MODEL_CONCURRENCY`.

## Deploy for free: Render (backend) + Vercel (front end)

Hugging Face no longer offers free Docker Spaces, so the backend runs on Render's free Docker
web service and uses a free **private Hugging Face dataset** only as its backup store.

1. Create a **private** dataset `you/lepenseur-backup` and a **Write** token (`HF_TOKEN`).
2. Push the repository to GitHub. In Render choose New, Blueprint, pick the repository; it reads
   `render.yaml`. Set the secrets it asks for: `NVIDIA_API_KEY`, `OPENROUTER_API_KEY`, `HF_TOKEN`,
   `LEPENSEUR_BACKUP=hf://datasets/you/lepenseur-backup`.
3. Put the service's URL in `vercel.json` (both rewrite destinations), deploy the repository on
   Vercel (framework Other), then set `LEPENSEUR_ALLOWED_ORIGINS` on Render to the Vercel URL.

A free Render service sleeps after 15 idle minutes and wakes in about a minute. Its disk is not
kept, so the backup restores the database on every start.

The container's disk is wiped on every restart. The database comes back from the latest backup;
anything written since that backup is lost, at most `LEPENSEUR_BACKUP_INTERVAL` seconds of it. A
clean shutdown writes one last snapshot.

## Health and monitoring

| Endpoint | Use |
|---|---|
| `GET /healthz` | Liveness. Always `{"ok": true}` while the process is up. |
| `GET /readyz` | Readiness: database reachable, a model provider configured, lessons being written, last backup time and error. 503 if the database is not reachable. |
| `GET /api/admin/metrics` | Counters (requests, 5xx, asks), users, concepts, requests today. Needs `LEPENSEUR_ADMIN_TOKEN`. |

Logs are one line per request (`METHOD path status ms rid=<request id>`) plus warnings and
tracebacks; the request id is also returned in `X-Request-ID`, so a user's error report can be
found. Nothing in the logs contains lesson text, answers or passwords.

## Routine

- **Backups.** `lepenseur backup` writes a snapshot now (to `LEPENSEUR_BACKUP`, or `--to <dir>`).
  Restore happens by itself on start-up when the database file is missing.
- **Housekeeping** runs hourly: expired sessions, request records older than 30 days, and the
  prompt and reply bodies of model calls older than 14 days (timings and token counts stay).
  `lepenseur maintain` runs it by hand.
- **Upgrades.** The schema is versioned (`PRAGMA user_version`); new versions migrate on start. A
  database newer than the code is refused, so roll the code back, not the data.
- **Refreshing the shared cache.** `lepenseur lessons` rewrites lessons and reviews;
  `lepenseur export-seed seed.db` writes the seed shipped in the image (concepts, connections,
  lessons; no accounts, no user graphs, no requests).

## When something is wrong

| Symptom | Likely cause and action |
|---|---|
| Everyone sees "The model is busy or unavailable" | Provider outage or rate limit. `/readyz` shows `model`. Wait, or lower `LEPENSEUR_MODEL_CONCURRENCY`. Requests fail cleanly and can be repeated. |
| Lessons stuck on "writing" | The worker was restarted mid-write. They resume on start-up; a stopped one shows **resume writing** on its card. |
| New requests answered "busy writing other lessons" | `LEPENSEUR_MAX_QUEUE` reached: checks are slower than requests. Raise `LEPENSEUR_WORKERS` if the provider allows it, or set `LEPENSEUR_CHECKS=0`. |
| `readyz` shows a backup error | Check `HF_TOKEN`, that the dataset exists and is private. The app refuses to upload to a public repository. |
| Database corrupt | Stop the app, delete the database file, start it: it restores from the last backup (an integrity check runs before the restore is accepted). |
| Suspected abuse | Lower `LEPENSEUR_ASKS_DAILY` / `LEPENSEUR_BUILDS_DAILY`, or `LEPENSEUR_BUILDS=0` to freeze the graph while keeping every lesson readable. |
| Concern about the check sandbox | `LEPENSEUR_CHECKS=0`. No model-written script runs. See SECURITY.md. |

## Capacity

A lesson is about eight model calls up front (scope, outline, three lesson writers, typeset,
review, plan) plus roughly a hundred over the following half hour for the derivation checks.
Concepts already in the graph cost one scoping call, or none for an exact name. Reading, graph
navigation and hints cost no model calls; a graded tutor answer costs one.
