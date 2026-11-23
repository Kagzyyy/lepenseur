"""Operations: logging and the hourly housekeeping of the database."""
from __future__ import annotations

import logging
import threading
import time

from .db import connect

log = logging.getLogger("lepenseur.ops")
KEEP_MODEL_BODIES_DAYS = 14
KEEP_USAGE_DAYS = 60


def setup_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    root.setLevel(level)
    for noisy in ("httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def maintain(db_path: str, now: float | None = None) -> dict:
    """Housekeeping that keeps a long-running database small. Safe to run at any time."""
    now = time.time() if now is None else now
    conn = connect(db_path, init=False)
    done = {}
    try:
        done["sessions"] = conn.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (now,)).rowcount
        # The prompts and replies of old model calls are the bulk of the database. Keep the timing and token counts.
        done["model_bodies"] = conn.execute(
            """UPDATE model_calls SET request='', response='' WHERE (request != '' OR response != '')
               AND span_id IN (SELECT id FROM spans WHERE started_at < ?)""", (now - KEEP_MODEL_BODIES_DAYS * 86400,)).rowcount
        done["asks"] = conn.execute(
            "DELETE FROM asks WHERE state != 'scoping' AND created_at < datetime(?, 'unixepoch', '-30 days')", (now,)).rowcount
        done["usage"] = conn.execute(
            "DELETE FROM usage WHERE day < date(?, 'unixepoch', ?)", (now, f"-{KEEP_USAGE_DAYS} days")).rowcount
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        conn.execute("PRAGMA optimize")
    finally:
        conn.close()
    return done


class Maintenance:
    def __init__(self, db_path: str, every: int = 3600):
        self.db_path, self.every = db_path, every
        self._stop = threading.Event()

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.wait(self.every):
                try:
                    log.info("housekeeping: %s", maintain(self.db_path))
                except Exception:
                    log.exception("housekeeping failed")
        threading.Thread(target=loop, daemon=True, name="maintenance").start()

    def stop(self) -> None:
        self._stop.set()
