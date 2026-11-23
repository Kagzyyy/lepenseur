"""The web app: accounts, the knowledge graph, lessons and tutoring.

`create_app()` builds an app from settings and a model client, so tests can build one against a
scripted client. Run it with `uvicorn lepenseur.web:create_app --factory`.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import graph, knowledge, taxonomy
from .backup import Backups, backend_from_url, restore
from .config import load_config
from .db import connect
from .eval import runner
from .jobs import JobManager
from .knowledge import LESSON_PARTS
from .llm.client import CachingClient
from .ops import Maintenance, setup_logging
from .orchestrator import BuildAborted
from .providers import Throttled, fallback_from_config, load_dotenv
from .security import Metrics, RateLimiter, client_ip, install
from .settings import Settings
from .tutor import BudgetExceeded, Tutor

log = logging.getLogger("lepenseur.web")
COOKIE = "lp_session"
STATIC = Path(__file__).parent / "static"
CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f]")


def _hash_pw(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Credentials(BaseModel):
    username: str = Field(min_length=3, max_length=24)
    password: str = Field(min_length=8, max_length=200)


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class Ask(BaseModel):
    text: str = Field(min_length=3, max_length=400)


class Explanation(BaseModel):
    text: str = Field(min_length=20, max_length=6000)


class QuizAnswers(BaseModel):
    answers: list[int] = Field(max_length=10)


def create_app(settings: Settings | None = None, *, cfg=None, client="env") -> FastAPI:
    """`client` is a model client (anything with `complete`), None for none, or "env" to build the
    provider chain from the configuration and API keys in the environment."""
    load_dotenv()
    settings = settings or Settings.from_env()
    setup_logging(settings.log_level)
    cfg = cfg or load_config()
    if client == "env":
        client = fallback_from_config(cfg)
    model = Throttled(client, settings.model_concurrency) if client is not None else None
    def client_factory(conn, background: bool = False):
        """A model client on this connection. Background work (the derivation checks) yields to people."""
        inner = model.background() if (background and model is not None and hasattr(model, "background")) else model
        return CachingClient(inner, conn, "off")        # model_calls already keeps what was asked

    # A database that is not there yet comes from the last backup, else from the seed shipped with the image.
    backups = None
    if settings.backup_url:
        backend = backend_from_url(settings.backup_url)
        if restore(settings.db_path, backend):
            log.info("database restored from backup")
        backups = Backups(settings.db_path, backend, settings.backup_interval)
    if not os.path.exists(settings.db_path) and settings.seed_path and os.path.exists(settings.seed_path):
        Path(settings.db_path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(settings.seed_path, settings.db_path)
        log.info("database started from the seed")
    connect(settings.db_path).close()                       # create or migrate the schema

    def can_build(user_id: int) -> str | None:
        conn = connect(settings.db_path, init=False)
        try:
            mine = conn.execute("SELECT COUNT(*) FROM asks WHERE user_id=? AND note='built' AND created_at >= date('now')",
                                (user_id,)).fetchone()[0]
            site = conn.execute("SELECT COUNT(*) FROM asks WHERE note='built' AND created_at >= date('now')").fetchone()[0]
        finally:
            conn.close()
        if mine >= settings.builds_per_user_daily:
            return f"You have started {settings.builds_per_user_daily} new lessons today. Come back tomorrow."
        if site >= settings.builds_site_daily:
            return "LePenseur has written all the new lessons it can today. Come back tomorrow."
        return None

    jobs = JobManager(settings.db_path, cfg, client_factory, checks=settings.checks, workers=settings.workers,
                      max_queue=settings.max_queue, can_build=can_build)
    limiter, metrics = RateLimiter(), Metrics()
    maintenance = Maintenance(settings.db_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        picked = jobs.recover() if settings.builds and model is not None else 0
        if picked:
            log.info("resumed %d unfinished lessons", picked)
        maintenance.start()
        if backups:
            backups.start()
        yield
        maintenance.stop()
        if backups:
            backups.stop()

    app = FastAPI(title="LePenseur", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.settings, app.state.jobs, app.state.limiter, app.state.metrics = settings, jobs, limiter, metrics
    install(app, settings, limiter, metrics)

    @app.exception_handler(RequestValidationError)
    async def bad_input(request: Request, exc: RequestValidationError):
        return JSONResponse({"detail": "Please check what you entered."}, status_code=422)

    # -- plumbing ------------------------------------------------------------

    def db():
        conn = connect(settings.db_path, init=False)
        try:
            yield conn
        finally:
            conn.close()

    def current_user(request: Request, conn=Depends(db)):
        token = request.cookies.get(COOKIE)
        if token:
            row = conn.execute(
                """SELECT u.id, u.username FROM auth_sessions a JOIN users u ON u.id = a.user_id
                   WHERE a.token_hash=? AND a.expires_at > ?""", (_token_hash(token), time.time())).fetchone()
            if row:
                return row
        raise HTTPException(401, "Please log in.")

    def tutor_for(conn) -> Tutor:
        return Tutor(conn, client_factory(conn), cfg, per_user_daily=settings.user_daily, overall_daily=settings.site_daily)

    def topic_or_404(conn, topic_id: int):
        row = conn.execute("SELECT * FROM topics WHERE id=? AND status != 'discarded'", (topic_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "No such topic.")
        return row

    def guard(fn):
        """Turn budget and provider problems into clear, recoverable responses."""
        try:
            return fn()
        except BudgetExceeded as e:
            raise HTTPException(429, str(e))
        except BuildAborted:
            raise HTTPException(503, "The tutor's model is unavailable right now. Your progress is saved.")
        except ValueError as e:
            raise HTTPException(409, str(e))

    def need_model() -> None:
        if model is None:
            raise HTTPException(503, "No model provider is configured on this server.")
        if not settings.builds:
            raise HTTPException(403, "New lessons are turned off on this site.")

    def start_session(conn, response: Response, request: Request, user_id: int) -> None:
        token = secrets.token_urlsafe(32)
        conn.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (time.time(),))
        conn.execute("INSERT INTO auth_sessions VALUES (?,?,?)", (_token_hash(token), user_id, time.time() + settings.session_days * 86400))
        conn.commit()
        secure = (settings.cookie_secure == "1" or (settings.cookie_secure == "auto" and (
            request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https")))
        response.set_cookie(COOKIE, token, max_age=settings.session_days * 86400, httponly=True,
                            samesite=settings.cookie_samesite, secure=secure or settings.cookie_samesite == "none")

    # -- accounts ------------------------------------------------------------

    @app.post("/api/signup")
    def signup(body: Credentials, request: Request, response: Response, conn=Depends(db)):
        if not limiter.allow(f"signup:{client_ip(request)}", 6, 600):
            raise HTTPException(429, "Too many sign-ups from here. Try again later.")
        name = body.username.lower()
        if not re.fullmatch(r"[a-z0-9_]+", name):
            raise HTTPException(422, "Usernames may use letters, digits and underscores only.")
        if len(set(body.password)) < 4 or body.password.lower() == name:
            raise HTTPException(422, "Choose a password that is harder to guess.")
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] >= settings.max_users:
            raise HTTPException(429, "Sign-ups are full for now.")
        salt = os.urandom(16)
        try:
            cur = conn.execute("INSERT INTO users(username, pw_hash, pw_salt) VALUES (?,?,?)", (name, _hash_pw(body.password, salt), salt))
        except Exception:
            raise HTTPException(409, "That username is taken.")
        start_session(conn, response, request, cur.lastrowid)
        return {"username": name}

    @app.post("/api/login")
    def login(body: Credentials, request: Request, response: Response, conn=Depends(db)):
        name, ip = body.username.lower(), client_ip(request)
        if not limiter.allow(f"login:{ip}", 30, 600):
            raise HTTPException(429, "Too many attempts. Try again in a few minutes.")
        if not limiter.allow(f"login-name:{name}", 8, 900):
            raise HTTPException(429, "Too many attempts for this account. Try again in a few minutes.")
        row = conn.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()
        salt = row["pw_salt"] if row else b"\0" * 16          # hash anyway, so timing does not reveal accounts
        if not hmac.compare_digest(_hash_pw(body.password, salt), row["pw_hash"] if row else b""):
            raise HTTPException(401, "Wrong username or password.")
        limiter.reset(f"login-name:{name}")
        start_session(conn, response, request, row["id"])
        return {"username": row["username"]}

    @app.post("/api/logout")
    def logout(request: Request, response: Response, conn=Depends(db)):
        token = request.cookies.get(COOKIE)
        if token:
            conn.execute("DELETE FROM auth_sessions WHERE token_hash=?", (_token_hash(token),))
            conn.commit()
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/me")
    def me(user=Depends(current_user)):
        return {"username": user["username"]}

    @app.get("/api/me/data")
    def my_data(user=Depends(current_user), conn=Depends(db)):
        """Everything stored about this learner."""
        q = lambda sql: [dict(r) for r in conn.execute(sql, (user["id"],))]
        return {
            "username": user["username"],
            "graph": q("SELECT c.title, c.area, u.added_at FROM user_concepts u JOIN concepts c ON c.id = u.concept_id WHERE u.user_id=?"),
            "requests": q("SELECT text, state, note, created_at FROM asks WHERE user_id=? ORDER BY id"),
            "mastered_steps": q("SELECT statement, mastered, hints_used, attempts, misconception, updated_at FROM learner_concepts WHERE user_id=?"),
            "sessions": q("SELECT topic_id, phase, pre_score, post_score, updated_at FROM tutor_sessions WHERE user_id=?"),
            "messages": q("SELECT m.role, m.content, m.created_at FROM tutor_messages m "
                          "JOIN tutor_sessions s ON s.id = m.session_id WHERE s.user_id=? ORDER BY m.id"),
        }

    @app.delete("/api/me")
    def delete_me(response: Response, user=Depends(current_user), conn=Depends(db)):
        uid = user["id"]
        conn.execute("DELETE FROM tutor_messages WHERE session_id IN (SELECT id FROM tutor_sessions WHERE user_id=?)", (uid,))
        conn.execute("UPDATE topic_requests SET user_id=0 WHERE user_id=?", (uid,))
        conn.execute("UPDATE concepts SET created_by=0 WHERE created_by=?", (uid,))      # lessons stay, the link goes
        for table in ("tutor_sessions", "learner_concepts", "user_concepts", "asks", "auth_sessions", "usage"):
            conn.execute(f"DELETE FROM {table} WHERE user_id=?", (uid,))
        conn.execute("DELETE FROM users WHERE id=?", (uid,))
        conn.commit()
        response.delete_cookie(COOKIE)
        return {"deleted": True}

    # -- the knowledge graph -------------------------------------------------

    def pending_asks(conn, user_id: int) -> list[dict]:
        rows = conn.execute("""SELECT id, text, state, note, concept_id FROM asks WHERE user_id=? AND dismissed=0
                               AND (state IN ('scoping','refused','failed')) ORDER BY id DESC LIMIT 8""", (user_id,)).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/graph")
    def get_graph(user=Depends(current_user), conn=Depends(db)):
        g = knowledge.user_graph(conn, user["id"], jobs.snapshot())
        g["asks"] = pending_asks(conn, user["id"])
        g["working"], g["queued"] = jobs.busy(), jobs.queued()
        g["enabled"] = settings.builds and model is not None
        return g

    def new_ask(conn, user, text: str, concept_id: int | None = None) -> dict:
        need_model()
        if not limiter.allow(f"ask:{user['id']}", 6, 60):
            raise HTTPException(429, "You are asking quickly. Give it a moment.")
        used = conn.execute("SELECT COUNT(*) FROM asks WHERE user_id=? AND created_at >= date('now')", (user["id"],)).fetchone()[0]
        if used >= settings.asks_per_user_daily:
            raise HTTPException(429, f"You have made {settings.asks_per_user_daily} requests today. Come back tomorrow.")
        if conn.execute("SELECT 1 FROM asks WHERE user_id=? AND state='scoping' AND created_at >= datetime('now','-10 minutes') "
                        "AND (text=? OR concept_id=?)", (user["id"], text, concept_id)).fetchone():
            raise HTTPException(409, "You already asked for that. It is being worked on.")
        cur = conn.execute("INSERT INTO asks(user_id, text, concept_id) VALUES (?,?,?)", (user["id"], text, concept_id))
        conn.commit()
        metrics.inc("asks")
        jobs.submit_ask(cur.lastrowid)
        return {"id": cur.lastrowid}

    @app.post("/api/ask")
    def ask(body: Ask, user=Depends(current_user), conn=Depends(db)):
        text = " ".join(CONTROL.sub(" ", body.text).split())
        if len(text) < 3:
            raise HTTPException(422, "Say what you want to understand, in a sentence.")
        return new_ask(conn, user, text)

    @app.post("/api/asks/{ask_id}/dismiss")
    def dismiss(ask_id: int, user=Depends(current_user), conn=Depends(db)):
        conn.execute("UPDATE asks SET dismissed=1 WHERE id=? AND user_id=?", (ask_id, user["id"]))
        conn.commit()
        return {"ok": True}

    @app.get("/api/concepts/{concept_id}")
    def concept(concept_id: int, user=Depends(current_user), conn=Depends(db)):
        c = knowledge.neighbourhood(conn, concept_id, user["id"])
        if not c:
            raise HTTPException(404, "No such concept.")
        parts = knowledge.lesson_states(conn, [c["topic_id"]] if c["topic_id"] else []).get(c["topic_id"], 0)
        row = {"topic_id": c["topic_id"]}
        c["state"] = knowledge.concept_state(row, parts, jobs.state.get(c["topic_id"]))
        c["note"] = jobs.note.get(c["topic_id"], "")
        c["area_label"] = taxonomy.label(c["area"])
        return c

    @app.post("/api/concepts/{concept_id}/learn")
    def learn(concept_id: int, user=Depends(current_user), conn=Depends(db)):
        """Add a concept from the graph to my graph. A lesson that exists opens at once; a concept
        nobody has asked for yet goes through the scoper like a typed request."""
        row = conn.execute("SELECT * FROM concepts WHERE id=?", (concept_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "No such concept.")
        if row["topic_id"] is not None:
            conn.execute("INSERT OR IGNORE INTO user_concepts(user_id, concept_id) VALUES (?,?)", (user["id"], concept_id))
            conn.commit()
            return {"id": None, "concept": concept_id}
        return {**new_ask(conn, user, row["title"], concept_id), "concept": concept_id}

    @app.delete("/api/concepts/{concept_id}")
    def forget(concept_id: int, user=Depends(current_user), conn=Depends(db)):
        knowledge.remove_from_graph(conn, user["id"], concept_id)
        return {"ok": True}

    @app.post("/api/concepts/{concept_id}/retry")
    def retry(concept_id: int, user=Depends(current_user), conn=Depends(db)):
        need_model()
        row = conn.execute("SELECT topic_id FROM concepts WHERE id=?", (concept_id,)).fetchone()
        if row is None or row["topic_id"] is None:
            raise HTTPException(404, "That concept has no lesson to resume.")
        jobs.resume_topic(row["topic_id"])
        return {"ok": True}

    # -- lessons and tutoring --------------------------------------------------

    @app.post("/api/topics/{topic_id}/start")
    def start(topic_id: int, user=Depends(current_user), conn=Depends(db)):
        topic_or_404(conn, topic_id)
        if conn.execute("SELECT 1 FROM lesson_plans WHERE topic_id=?", (topic_id,)).fetchone() is None:
            raise HTTPException(409, "The tutor is still being prepared for this topic.")
        tutor = tutor_for(conn)
        view = guard(lambda: tutor.start(user["id"], topic_id))
        view["history"] = tutor.history(user["id"], topic_id)
        return view

    @app.post("/api/topics/{topic_id}/message")
    def message(topic_id: int, body: Message, user=Depends(current_user), conn=Depends(db)):
        topic_or_404(conn, topic_id)
        return guard(lambda: tutor_for(conn).reply(user["id"], topic_id, CONTROL.sub(" ", body.text)))

    @app.post("/api/topics/{topic_id}/quiz")
    def quiz(topic_id: int, body: QuizAnswers, user=Depends(current_user), conn=Depends(db)):
        topic_or_404(conn, topic_id)
        return guard(lambda: tutor_for(conn).submit_quiz(user["id"], topic_id, body.answers))

    @app.post("/api/topics/{topic_id}/skip-quiz")
    def skip_quiz(topic_id: int, user=Depends(current_user), conn=Depends(db)):
        topic_or_404(conn, topic_id)
        return guard(lambda: tutor_for(conn).skip_quiz(user["id"], topic_id))

    @app.get("/api/topics/{topic_id}/explain")
    def explain(topic_id: int, user=Depends(current_user), conn=Depends(db)):
        topic_or_404(conn, topic_id)
        return tutor_for(conn).explain(topic_id)

    @app.get("/api/topics/{topic_id}/lesson")
    def lesson(topic_id: int, user=Depends(current_user), conn=Depends(db)):
        """The written lesson. Parts that are missing are started here and reported as pending."""
        t = topic_or_404(conn, topic_id)
        tutor = tutor_for(conn)
        if model is not None:
            jobs.ensure_lesson(topic_id)
        parts = tutor.lesson(topic_id)
        missing = [p for p in LESSON_PARTS if p not in parts]
        drafting = jobs.state.get(topic_id) == "drafting"
        pending = [p for p in missing if drafting or (topic_id, p) in jobs.writing]
        parts.pop("notation", None)                          # already applied to the steps below
        return {"title": t["title"], "parts": parts, "steps": tutor.explain(topic_id), "pending": pending,
                "failed": [p for p in missing if p not in pending],
                "reviewing": (topic_id, "review") in jobs.writing,
                "tutor_ready": conn.execute("SELECT 1 FROM lesson_plans WHERE topic_id=?", (topic_id,)).fetchone() is not None}

    @app.post("/api/topics/{topic_id}/lesson/retry")
    def lesson_retry(topic_id: int, user=Depends(current_user), conn=Depends(db)):
        topic_or_404(conn, topic_id)
        jobs.retry_lesson(topic_id)
        return {"ok": True}

    @app.post("/api/topics/{topic_id}/teach-back")
    def teach_back(topic_id: int, body: Explanation, user=Depends(current_user), conn=Depends(db)):
        topic_or_404(conn, topic_id)
        return guard(lambda: tutor_for(conn).teach_back(user["id"], topic_id, CONTROL.sub(" ", body.text)))

    def log_rows(rows, base_of) -> list[dict]:
        now = time.time()
        return [{"at": r["started_at"], "agent": r["name"], "status": r["status"],
                 "step": r["node_id"] - base_of(r) if r["node_id"] else None,
                 "seconds": round((r["ended_at"] or now) - r["started_at"], 1),
                 "topic": r["title"] if "title" in r.keys() else None} for r in rows]

    @app.get("/api/topics/{topic_id}/activity")
    def activity(topic_id: int, user=Depends(current_user), conn=Depends(db)):
        """What each agent has done on this topic and what is running now. Roles and timings only."""
        t = topic_or_404(conn, topic_id)
        base = graph.target(conn, topic_id)["id"]
        rows = conn.execute(
            """SELECT s.name, s.node_id, s.status, s.started_at, s.ended_at FROM spans s
               JOIN runs r ON r.id = s.run_id WHERE r.topic_id=? AND s.type='agent_run' ORDER BY s.id""", (topic_id,)).fetchall()
        job = jobs.state.get(topic_id)
        writing = sorted(p for (tid, p) in list(jobs.writing) if tid == topic_id)
        live = job in ("drafting", "building", "planning") or bool(writing)
        agents: dict[str, dict] = {}
        for r in rows:
            a = agents.setdefault(r["name"], {"runs": 0, "ok": 0, "running": False, "seconds": 0.0})
            a["runs"] += 1
            a["ok"] += r["status"] == "done"
            if r["ended_at"] is None:
                a["running"] = a["running"] or (live and time.time() - r["started_at"] < 900)   # a stopped server leaves runs open
            else:
                a["seconds"] = round(a["seconds"] + r["ended_at"] - r["started_at"], 1)
        claims = [n for n in graph.nodes(conn, topic_id) if n["kind"] == "claim"]
        return {"agents": agents, "log": log_rows(rows[-40:], lambda r: base),
                "state": "checked" if t["status"] == "built" else (job or "paused"), "writing": writing,
                "claims": {"total": len(claims), "checked": sum(n["status"] == "verified" for n in claims),
                           "failed": sum(n["status"] in ("failed", "unverified") for n in claims)}}

    @app.get("/api/activity")
    def recent_activity(user=Depends(current_user), conn=Depends(db)):
        """The latest agent runs across all topics."""
        rows = conn.execute(
            """SELECT s.name, NULL AS node_id, s.status, s.started_at, s.ended_at, COALESCE(c.title, t.title) AS title FROM spans s
               JOIN runs r ON r.id = s.run_id LEFT JOIN topics t ON t.id = r.topic_id
               LEFT JOIN concepts c ON c.topic_id = t.id
               WHERE s.type='agent_run' ORDER BY s.id DESC LIMIT 14""").fetchall()
        return {"log": log_rows(rows[::-1], lambda r: 0), "working": jobs.busy(), "queued": jobs.queued()}

    @app.get("/api/topics/{topic_id}/trace")
    def trace(topic_id: int, user=Depends(current_user), conn=Depends(db)):
        """How the agents built this derivation: role, step, outcome and timing. No content."""
        topic_or_404(conn, topic_id)
        base = graph.target(conn, topic_id)["id"]
        rows = conn.execute(
            """SELECT s.type, s.name, s.node_id, s.status, s.started_at, s.ended_at FROM spans s
               JOIN runs r ON r.id = s.run_id WHERE r.topic_id=? AND r.kind='build'
               AND s.type IN ('agent_run', 'tool_call') ORDER BY s.id""", (topic_id,)).fetchall()
        return [{"type": r["type"], "name": r["name"], "status": r["status"],
                 "node": r["node_id"] - base if r["node_id"] else None,
                 "seconds": round((r["ended_at"] or r["started_at"]) - r["started_at"], 1)} for r in rows]

    @app.get("/api/stats")
    def stats(conn=Depends(db)):
        """Public numbers: latest finished eval run, failure catalogue, tutoring outcomes, graph size."""
        run = conn.execute("SELECT * FROM runs WHERE kind='eval' AND stop_reason='done' ORDER BY id DESC LIMIT 1").fetchone()
        summary = {}
        if run:
            summary = {k: {"mean": round(v[0], 3), "topics": v[1]} for k, v in runner.summarize(conn, run["id"]).items()}
        t = conn.execute("""SELECT COUNT(*) AS sessions, SUM(phase='done') AS finished,
                            AVG(pre_score) AS pre, AVG(post_score) AS post FROM tutor_sessions""").fetchone()
        g = conn.execute("SELECT COUNT(*) AS graded, COALESCE(SUM(leak_blocked), 0) AS blocked FROM tutor_messages WHERE verdict IS NOT NULL").fetchone()
        return {
            "eval": {"run": run["id"] if run else None, "config": run["config_hash"] if run else None, "metrics": summary},
            "failures": [dict(r) for r in conn.execute("SELECT category, COUNT(*) AS n FROM failures GROUP BY category ORDER BY n DESC")],
            "tutoring": {"sessions": t["sessions"], "finished": t["finished"] or 0, "avg_pre_quiz": t["pre"],
                         "avg_post_quiz": t["post"], "answers_graded": g["graded"], "leaks_blocked": g["blocked"]},
            "knowledge": {"concepts": conn.execute("SELECT COUNT(*) FROM concepts").fetchone()[0],
                          "lessons": conn.execute("SELECT COUNT(*) FROM concepts WHERE topic_id IS NOT NULL").fetchone()[0],
                          "connections": conn.execute("SELECT COUNT(*) FROM concept_edges").fetchone()[0]},
        }

    # -- operations ------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/readyz")
    def readyz(conn=Depends(db)):
        try:
            conn.execute("SELECT 1").fetchone()
        except Exception:
            return JSONResponse({"ok": False, "db": False}, status_code=503)
        out = {"ok": True, "db": True, "model": model is not None, "building": jobs.busy(), "queued": jobs.queued()}
        if backups:
            out["backup"] = {"last_ok": backups.last_ok, "error": backups.last_error}
        return out

    @app.get("/api/admin/metrics")
    def admin_metrics(request: Request, conn=Depends(db)):
        token = request.headers.get("x-admin-token", "")
        if not settings.admin_token or not hmac.compare_digest(token, settings.admin_token):
            raise HTTPException(404, "Not found.")
        return {**metrics.snapshot(), "building": jobs.busy(), "queued": jobs.queued(),
                "users": conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
                "concepts": conn.execute("SELECT COUNT(*) FROM concepts").fetchone()[0],
                "asks_today": conn.execute("SELECT COUNT(*) FROM asks WHERE created_at >= date('now')").fetchone()[0],
                "backup": {"last_ok": backups.last_ok, "error": backups.last_error} if backups else None}

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    return app
