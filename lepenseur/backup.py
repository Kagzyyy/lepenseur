"""Snapshots of the database to somewhere that outlives the container.

Free hosts give a container a disk that is wiped on every restart, which would lose every
account and every lesson. A snapshot is a gzip of a consistent copy of the database, uploaded
to a private store, and restored on start-up when there is no database. Between snapshots the
newest changes live only on the container's disk: a crash loses at most one interval.

The copy that is uploaded drops the bodies of model calls and the replay cache, which are large
and can be rebuilt. Everything else is in it, including password hashes, so the store must be
private; the Hugging Face backend refuses a public repository.
"""
from __future__ import annotations

import gzip
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("lepenseur.backup")
NAME = "lepenseur.db.gz"


class LocalBackend:
    def __init__(self, directory: str):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def upload(self, src: str, name: str) -> None:
        tmp = self.dir / (name + ".part")
        shutil.copyfile(src, tmp)
        os.replace(tmp, self.dir / name)

    def download(self, name: str, dest: str) -> bool:
        path = self.dir / name
        if not path.exists():
            return False
        shutil.copyfile(path, dest)
        return True


class HFBackend:
    """A private Hugging Face dataset repository, written with the token in HF_TOKEN."""

    def __init__(self, repo_id: str, token: str):
        if not token:
            raise ValueError("HF_TOKEN is not set, so the Hugging Face backup cannot be used")
        self.repo_id, self.token = repo_id, token

    def upload(self, src: str, name: str) -> None:
        from huggingface_hub import HfApi
        api = HfApi(token=self.token)
        api.create_repo(self.repo_id, repo_type="dataset", private=True, exist_ok=True)
        if not api.repo_info(self.repo_id, repo_type="dataset").private:
            raise RuntimeError(f"{self.repo_id} is public; refusing to upload accounts to it")
        api.upload_file(path_or_fileobj=src, path_in_repo=name, repo_id=self.repo_id, repo_type="dataset",
                        commit_message="database snapshot")

    def download(self, name: str, dest: str) -> bool:
        from huggingface_hub import hf_hub_download
        from huggingface_hub.utils import EntryNotFoundError, RepositoryNotFoundError
        try:
            path = hf_hub_download(self.repo_id, name, repo_type="dataset", token=self.token)
        except (EntryNotFoundError, RepositoryNotFoundError):
            return False
        shutil.copyfile(path, dest)
        return True


def backend_from_url(url: str):
    if url.startswith("hf://datasets/"):
        return HFBackend(url.removeprefix("hf://datasets/").strip("/"), os.environ.get("HF_TOKEN", ""))
    if url.startswith("file://"):
        path = urlparse(url).path
        if len(path) > 2 and path[0] == "/" and path[2] == ":":      # file:///C:/dir on Windows
            path = path[1:]
        return LocalBackend(path)
    return LocalBackend(url)


def snapshot(db_path: str, dest_gz: str) -> int:
    """Write a compressed, consistent copy of the database. Returns its size in bytes."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, "copy.db")
        src, dst = sqlite3.connect(db_path), sqlite3.connect(copy)
        try:
            src.backup(dst)
        finally:
            src.close()
        try:
            dst.execute("UPDATE model_calls SET request='', response='' WHERE request != '' OR response != ''")
            dst.execute("DELETE FROM llm_cache")
            dst.commit()
            dst.execute("VACUUM")
        finally:
            dst.close()
        with open(copy, "rb") as f, gzip.open(dest_gz, "wb", compresslevel=6) as g:
            shutil.copyfileobj(f, g)
    return os.path.getsize(dest_gz)


def restore(db_path: str, backend) -> bool:
    """Put the latest snapshot at `db_path` if there is no database there. Returns True if it did."""
    if os.path.exists(db_path):
        return False
    with tempfile.TemporaryDirectory() as tmp:
        gz, raw = os.path.join(tmp, NAME), os.path.join(tmp, "restored.db")
        if not backend.download(NAME, gz):
            return False
        with gzip.open(gz, "rb") as g, open(raw, "wb") as f:
            shutil.copyfileobj(g, f)
        check = sqlite3.connect(raw)
        try:
            ok = check.execute("PRAGMA integrity_check").fetchone()[0] == "ok" and \
                 check.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='users'").fetchone()[0] == 1
        finally:
            check.close()
        if not ok:
            raise RuntimeError("the backup failed its integrity check; not restoring it")
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(raw, db_path)
    return True


class Backups:
    """Snapshots on an interval, when the database has changed, and once more at shutdown."""

    def __init__(self, db_path: str, backend, interval: int = 1800):
        self.db_path, self.backend, self.interval = db_path, backend, interval
        self._last = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_ok: float | None = None
        self.last_error = ""

    def _modified(self) -> float:
        times = [os.stat(p).st_mtime for p in (self.db_path, self.db_path + "-wal") if os.path.exists(p)]
        return max(times, default=0.0)

    def run_once(self, force: bool = False) -> bool:
        if not force and self._modified() <= self._last:
            return False
        started = time.time()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                gz = os.path.join(tmp, NAME)
                size = snapshot(self.db_path, gz)
                self.backend.upload(gz, NAME)
            self._last, self.last_ok, self.last_error = started, time.time(), ""
            log.info("backup written (%d KB)", size // 1024)
            return True
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"[:200]
            log.exception("backup failed")
            return False

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.wait(self.interval):
                self.run_once()
        self._thread = threading.Thread(target=loop, daemon=True, name="backups")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.run_once()                      # the last changes before the container goes away
