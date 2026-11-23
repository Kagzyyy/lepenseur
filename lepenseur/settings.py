"""Deployment settings, all read from environment variables (documented in RUNBOOK.md)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _int(env, name: str, default: int, low: int = 0) -> int:
    raw = env.get(name, "")
    if raw == "":
        return default
    try:
        return max(low, int(raw))
    except ValueError:
        raise ValueError(f"{name} must be a whole number, got {raw!r}") from None


@dataclass
class Settings:
    db_path: str = "lepenseur.db"
    seed_path: str = ""                       # copied to db_path on first start when there is no database or backup
    builds: bool = True                       # may users start new lessons at all
    checks: bool = True                       # run the background derivation checks (executes model-written scripts)
    workers: int = 2                          # concurrent checking threads
    model_concurrency: int = 4                # concurrent model calls, across everything (NVIDIA rate-limited a burst of 4 parallel workers)
    user_daily: int = 60                      # graded tutor answers per user per day
    site_daily: int = 1500                    # graded tutor answers per day, whole site
    asks_per_user_daily: int = 30             # requests per user per day, accepted or refused
    builds_per_user_daily: int = 8            # new lessons per user per day
    builds_site_daily: int = 200              # new lessons per day, whole site
    max_queue: int = 25                       # lessons waiting for their checks before new requests are turned away
    max_users: int = 2000
    session_days: int = 30
    cookie_samesite: str = "lax"
    cookie_secure: str = "auto"               # auto | 1 | 0
    ip_per_minute: int = 240                  # API requests per client address per minute
    allowed_origins: list[str] = field(default_factory=list)
    admin_token: str = ""                     # enables /api/admin/metrics when set
    backup_url: str = ""                      # file:///dir or hf://datasets/<owner>/<repo> (a private repo)
    backup_interval: int = 1800
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env=None) -> "Settings":
        env = os.environ if env is None else env
        s = cls()
        s.db_path = env.get("LEPENSEUR_DB", s.db_path)
        s.seed_path = env.get("LEPENSEUR_SEED", "seed.db" if os.path.exists("seed.db") else "")
        s.builds = env.get("LEPENSEUR_BUILDS", "1") != "0"
        s.checks = env.get("LEPENSEUR_CHECKS", "1") != "0"
        s.workers = _int(env, "LEPENSEUR_WORKERS", s.workers, 1)
        s.model_concurrency = _int(env, "LEPENSEUR_MODEL_CONCURRENCY", s.model_concurrency, 1)
        s.user_daily = _int(env, "LEPENSEUR_USER_DAILY", s.user_daily)
        s.site_daily = _int(env, "LEPENSEUR_SITE_DAILY", s.site_daily)
        s.asks_per_user_daily = _int(env, "LEPENSEUR_ASKS_DAILY", s.asks_per_user_daily)
        s.builds_per_user_daily = _int(env, "LEPENSEUR_BUILDS_DAILY", s.builds_per_user_daily)
        s.builds_site_daily = _int(env, "LEPENSEUR_SITE_BUILDS_DAILY", s.builds_site_daily)
        s.max_queue = _int(env, "LEPENSEUR_MAX_QUEUE", s.max_queue, 1)
        s.max_users = _int(env, "LEPENSEUR_MAX_USERS", s.max_users, 1)
        s.session_days = _int(env, "LEPENSEUR_SESSION_DAYS", s.session_days, 1)
        s.cookie_samesite = env.get("LEPENSEUR_COOKIE_SAMESITE", s.cookie_samesite).lower()
        if s.cookie_samesite not in ("lax", "strict", "none"):
            raise ValueError("LEPENSEUR_COOKIE_SAMESITE must be lax, strict or none")
        s.cookie_secure = env.get("LEPENSEUR_COOKIE_SECURE", s.cookie_secure)
        s.ip_per_minute = _int(env, "LEPENSEUR_IP_PER_MINUTE", s.ip_per_minute, 10)
        s.allowed_origins = [o.strip().lower() for o in env.get("LEPENSEUR_ALLOWED_ORIGINS", "").split(",") if o.strip()]
        s.admin_token = env.get("LEPENSEUR_ADMIN_TOKEN", "")
        s.backup_url = env.get("LEPENSEUR_BACKUP", "")
        s.backup_interval = _int(env, "LEPENSEUR_BACKUP_INTERVAL", s.backup_interval, 60)
        s.log_level = env.get("LEPENSEUR_LOG_LEVEL", s.log_level).upper()
        return s
