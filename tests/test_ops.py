"""Backups, housekeeping, migrations, settings and the rate limiter."""
import gzip
import os
import sqlite3
import time

import pytest

from lepenseur import backup
from lepenseur.db import SCHEMA_VERSION, connect
from lepenseur.ops import maintain
from lepenseur.security import RateLimiter
from lepenseur.settings import Settings


def populate(path):
    c = connect(path)
    c.execute("INSERT INTO users(username, pw_hash, pw_salt) VALUES ('kept', x'01', x'02')")
    c.execute("INSERT INTO runs(kind, started_at) VALUES ('build', 1.0)")
    c.execute("INSERT INTO spans(run_id, type, name, started_at) VALUES (1, 'model_call', 'x', 1.0)")
    c.execute("INSERT INTO model_calls(span_id, request, response) VALUES (1, 'a long prompt', 'a long reply')")
    c.execute("INSERT INTO llm_cache VALUES ('h', 'cached')")
    c.commit()
    c.close()


def test_a_snapshot_restores_into_a_missing_database_and_drops_the_bulky_parts(tmp_path):
    db, store = str(tmp_path / "live.db"), tmp_path / "store"
    populate(db)
    b = backup.Backups(db, backup.LocalBackend(str(store)))
    assert b.run_once() and (store / backup.NAME).exists()
    assert not b.run_once()                                   # nothing changed since: no second upload
    os.remove(db)
    for ext in ("-wal", "-shm"):
        if os.path.exists(db + ext):
            os.remove(db + ext)
    assert backup.restore(db, backup.LocalBackend(str(store))) is True
    c = sqlite3.connect(db)
    assert c.execute("SELECT username FROM users").fetchone()[0] == "kept"
    assert c.execute("SELECT request, response FROM model_calls").fetchone() == ("", "")
    assert c.execute("SELECT COUNT(*) FROM llm_cache").fetchone()[0] == 0
    assert backup.restore(db, backup.LocalBackend(str(store))) is False      # never overwrites a database that exists


def test_a_damaged_backup_is_not_restored(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    with gzip.open(store / backup.NAME, "wb") as g:
        g.write(b"this is not a database")
    with pytest.raises(Exception):
        backup.restore(str(tmp_path / "new.db"), backup.LocalBackend(str(store)))
    assert not (tmp_path / "new.db").exists()


def test_an_empty_store_restores_nothing(tmp_path):
    assert backup.restore(str(tmp_path / "x.db"), backup.LocalBackend(str(tmp_path / "empty"))) is False


def test_backup_urls(tmp_path):
    assert backup.backend_from_url(tmp_path.as_uri()).dir.samefile(tmp_path)
    assert isinstance(backup.backend_from_url(str(tmp_path / "other")), backup.LocalBackend)
    with pytest.raises(ValueError):
        backup.backend_from_url("hf://datasets/someone/repo")        # no HF_TOKEN in the environment


def test_the_hugging_face_backend_refuses_a_public_repository(monkeypatch):
    import types, sys
    class Info:
        private = False
    class Api:
        def __init__(self, token=None): pass
        def create_repo(self, *a, **k): pass
        def repo_info(self, *a, **k): return Info()
        def upload_file(self, *a, **k): raise AssertionError("must not upload to a public repository")
    monkeypatch.setitem(sys.modules, "huggingface_hub", types.SimpleNamespace(HfApi=Api))
    with pytest.raises(RuntimeError, match="public"):
        backup.HFBackend("someone/repo", "token").upload("file", "name")


def test_housekeeping_trims_what_should_be_trimmed(tmp_path):
    db = str(tmp_path / "m.db")
    populate(db)
    c = connect(db, init=False)
    c.execute("INSERT INTO users(id, username, pw_hash, pw_salt) VALUES (9, 'u', x'00', x'00')")
    c.execute("INSERT INTO auth_sessions VALUES ('old', 9, 5.0)")
    c.execute("INSERT INTO auth_sessions VALUES ('live', 9, ?)", (time.time() + 1000,))
    c.execute("INSERT INTO asks(user_id, text, state, created_at) VALUES (9, 'old', 'done', '2000-01-01 00:00:00')")
    c.execute("INSERT INTO asks(user_id, text, state, created_at) VALUES (9, 'stuck', 'scoping', '2000-01-01 00:00:00')")
    c.commit()
    c.close()
    done = maintain(db, now=time.time() + 30 * 86400)          # a month on: the model-call bodies are not yet old enough
    assert done["sessions"] >= 1 and done["asks"] == 1 and done["model_bodies"] == 1
    c = sqlite3.connect(db)
    assert [r[0] for r in c.execute("SELECT token_hash FROM auth_sessions")] in (["live"], [])
    assert c.execute("SELECT text FROM asks").fetchone()[0] == "stuck"                # an unfinished request is left alone
    assert c.execute("SELECT request FROM model_calls").fetchone()[0] == ""


def test_the_schema_is_versioned_and_a_newer_database_is_refused(tmp_path):
    db = str(tmp_path / "v.db")
    c = connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    c.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5}")
    c.close()
    with pytest.raises(RuntimeError, match="newer"):
        connect(db)


def test_settings_come_from_the_environment_and_bad_values_are_rejected():
    s = Settings.from_env({"LEPENSEUR_DB": "/data/x.db", "LEPENSEUR_CHECKS": "0", "LEPENSEUR_WORKERS": "3",
                           "LEPENSEUR_ALLOWED_ORIGINS": "https://a.example, https://B.example"})
    assert s.db_path == "/data/x.db" and s.checks is False and s.workers == 3 and s.builds is True
    assert s.allowed_origins == ["https://a.example", "https://b.example"]
    with pytest.raises(ValueError, match="LEPENSEUR_WORKERS"):
        Settings.from_env({"LEPENSEUR_WORKERS": "many"})
    with pytest.raises(ValueError, match="SAMESITE"):
        Settings.from_env({"LEPENSEUR_COOKIE_SAMESITE": "sometimes"})


def test_the_rate_limiter_is_a_sliding_window():
    r = RateLimiter()
    assert [r.allow("k", 3, 0.2) for _ in range(4)] == [True, True, True, False]
    assert r.allow("other", 3, 0.2)
    time.sleep(0.25)
    assert r.allow("k", 3, 0.2)
    r.reset("k")
    assert [r.allow("k", 1, 5) for _ in range(2)] == [True, False]


def test_a_person_never_queues_behind_a_background_check():
    import threading

    from lepenseur.providers import Throttled
    order, gate = [], threading.Event()

    class Inner:
        def complete(self, name, **kw):
            if name == "slow":
                gate.wait(5)
            order.append(name)
            return name

    t = Throttled(Inner(), limit=4, background_limit=2, patience=10)
    slow = threading.Thread(target=lambda: t.complete("slow"))
    slow.start()
    time.sleep(0.1)
    check = threading.Thread(target=lambda: t.background().complete("check"))
    check.start()
    time.sleep(0.2)
    assert t.complete("person") == "person" and order == ["person"]       # not held up by the check or the slow call
    gate.set()
    slow.join(); check.join()
    assert order == ["person", "slow", "check"]                          # the check only ran once nobody was waiting


def test_a_background_check_is_slowed_by_a_busy_site_but_never_starved():
    import threading

    from lepenseur.providers import Throttled
    gate = threading.Event()

    class Inner:
        def complete(self, name, **kw):
            if name == "stuck":
                gate.wait(5)
            return name

    t = Throttled(Inner(), limit=4, background_limit=2, patience=0.3)
    stuck = threading.Thread(target=lambda: t.complete("stuck"))
    stuck.start()
    time.sleep(0.1)
    started = time.time()
    assert t.background().complete("check") == "check"
    assert 0.25 < time.time() - started < 2                                # waited its patience, then went ahead
    gate.set()
    stuck.join()


def test_a_rate_limit_is_waited_out_not_given_up_on(monkeypatch):
    from lepenseur.llm import client as c

    calls, sleeps = [], []

    class R:
        def __init__(self, status):
            self.status_code, self.headers, self.text = status, {}, ""
        def json(self):
            if self.status_code == 200:
                return {"choices": [{"message": {"content": "{}"}}], "usage": {}}
            return {"status": 429, "title": "Too Many Requests"}

    def post(*a, **k):
        calls.append(1)
        return R(429 if len(calls) < 3 else 200)

    monkeypatch.setattr(c.httpx, "post", post)
    monkeypatch.setattr(c.time, "sleep", lambda s: sleeps.append(s))
    client = c.OpenAICompatClient("https://x.example/v1", "k", max_retries=4)
    assert client.complete([{"role": "user", "content": "hi"}], model="m").content == "{}"
    assert len(calls) == 3 and [s for s in sleeps if s >= 8] == [8, 16]      # two waits that outlast a per-minute window
