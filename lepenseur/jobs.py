"""Background work: scoping a request, writing a lesson, checking its steps.

Everything here runs in threads, each on its own database connection. State that has to be
visible to the web layer (which topics are being worked on, which lesson parts are being
written) lives in this object. That is why the app runs a single process: a second process
would not see these threads.
"""
from __future__ import annotations

import logging
import queue
import threading

from .db import connect
from .knowledge import Knowledge, LESSON_PARTS, LimitReached, ScopeFailed
from .orchestrator import BuildAborted, Builder
from .tutor import Tutor

log = logging.getLogger("lepenseur.jobs")
BUSY = ("drafting", "queued", "building", "planning")
MAX_LESSON_TRIES = 2
NEEDS_DRAFT = {"notation", "derivation", "review", "plan"}   # parts written from the outline


class JobManager:
    def __init__(self, db_path: str, cfg, client_factory, *, checks: bool = True, workers: int = 2,
                 max_queue: int = 30, can_build=None, ask_slots: int = 4):
        self.db_path, self.cfg, self.client_factory = db_path, cfg, client_factory
        self.checks, self.workers, self.max_queue, self.can_build = checks, workers, max_queue, can_build
        self.state: dict[int, str] = {}            # topic id -> drafting | queued | building | planning | failed
        self.note: dict[int, str] = {}
        self.writing: set[tuple[int, str]] = set()  # (topic id, lesson part) being written right now
        self._gave_up: dict[tuple[int, str], int] = {}
        self._queue: "queue.Queue[int]" = queue.Queue()
        self._lock = threading.RLock()
        self._threads: list[threading.Thread] = []
        self._asks = threading.BoundedSemaphore(ask_slots)
        self.asking = 0

    # -- what the web layer reads --------------------------------------------

    def busy(self) -> int:
        with self._lock:
            return sum(1 for s in self.state.values() if s in ("drafting", "building", "planning")) + len(self.writing) + self.asking

    def queued(self) -> int:
        with self._lock:
            return sum(1 for s in self.state.values() if s == "queued")

    def pressure(self) -> int:
        """Lessons being drafted or waiting for their checks: what a new request would queue behind."""
        with self._lock:
            return sum(1 for s in self.state.values() if s in ("drafting", "queued"))

    def snapshot(self) -> dict[int, str]:
        with self._lock:
            return dict(self.state)

    # -- lessons ---------------------------------------------------------------

    def write_lesson(self, topic_id: int, parts) -> None:
        """Write the missing lesson parts, each in its own thread and on its own connection."""
        def run(part: str) -> None:
            conn = connect(self.db_path, init=False)
            ok = False
            try:
                ok = Tutor(conn, self.client_factory(conn), self.cfg).write_lesson_part(topic_id, part)
            except Exception:
                conn.rollback()
                log.exception("writing lesson part %s of topic %s failed", part, topic_id)
            finally:
                conn.close()
                with self._lock:
                    if not ok:
                        self._gave_up[(topic_id, part)] = self._gave_up.get((topic_id, part), 0) + 1
                    self.writing.discard((topic_id, part))
            if ok:
                self._follow_up(topic_id)

        for part in parts:
            if part in NEEDS_DRAFT and not self._drafted(topic_id):
                continue                          # nothing to write it from yet; it is picked up once the outline exists
            with self._lock:
                if (topic_id, part) in self.writing or self._gave_up.get((topic_id, part), 0) >= MAX_LESSON_TRIES:
                    continue
                self.writing.add((topic_id, part))
            threading.Thread(target=run, args=(part,), daemon=True, name=f"lesson-{topic_id}-{part}").start()

    def _drafted(self, topic_id: int) -> bool:
        conn = connect(self.db_path, init=False)
        try:
            return conn.execute("SELECT COUNT(*) FROM nodes WHERE topic_id=?", (topic_id,)).fetchone()[0] > 1
        finally:
            conn.close()

    def ensure_lesson(self, topic_id: int) -> None:
        """Start whatever part of a topic's lesson is missing and not already being written."""
        if self.state.get(topic_id) == "drafting":
            return                                # the draft thread is about to start them
        conn = connect(self.db_path, init=False)
        try:
            have = {r["part"] for r in conn.execute("SELECT part FROM lessons WHERE topic_id=?", (topic_id,))}
        finally:
            conn.close()
        todo = [p for p in LESSON_PARTS if p not in have]
        if "notation" not in have:
            todo.append("notation")
        self.write_lesson(topic_id, todo)
        if all(p in have for p in LESSON_PARTS):
            self._follow_up(topic_id)

    def resume_topic(self, topic_id: int) -> None:
        """Pick a stopped topic up again, from wherever it got to."""
        self.retry_lesson(topic_id)
        with self._lock:
            self.state.pop(topic_id, None)
            self.note.pop(topic_id, None)
        conn = connect(self.db_path, init=False)
        try:
            nodes = conn.execute("SELECT COUNT(*) FROM nodes WHERE topic_id=?", (topic_id,)).fetchone()[0]
        finally:
            conn.close()
        if nodes <= 1:
            self.begin(topic_id)
        else:
            self.ensure_lesson(topic_id)
            if self.checks:
                self.enqueue(topic_id)

    def retry_lesson(self, topic_id: int) -> None:
        with self._lock:
            for key in [k for k in self._gave_up if k[0] == topic_id]:
                del self._gave_up[key]

    def _follow_up(self, topic_id: int) -> None:
        """Once a lesson is written: a second agent reviews it, and the tutor's questions are typeset."""
        conn = connect(self.db_path, init=False)
        try:
            tutor = Tutor(conn, self.client_factory(conn), self.cfg)
            parts = tutor.lesson(topic_id)
            if not all(p in parts for p in LESSON_PARTS):
                return
            todo = []
            if "review" not in parts:
                todo.append("review")
            if not tutor.plan_is_typeset(topic_id):
                todo.append("plan")
            if todo:
                self.write_lesson(topic_id, todo)
        finally:
            conn.close()

    # -- a new topic -----------------------------------------------------------

    def begin(self, topic_id: int) -> bool:
        """Start a topic: write the lesson at once, then queue the checking of each step."""
        with self._lock:
            if self.state.get(topic_id) in BUSY:
                return False
            self.state[topic_id] = "drafting"
            self.note.pop(topic_id, None)
        self.write_lesson(topic_id, ["foundations", "practice"])  # neither needs the outline, so both start at once
        threading.Thread(target=self._draft, args=(topic_id,), daemon=True, name=f"draft-{topic_id}").start()
        return True

    def _draft(self, topic_id: int) -> None:
        conn = connect(self.db_path, init=False)
        drafted = False
        try:
            drafted = Tutor(conn, self.client_factory(conn), self.cfg).quick_start(topic_id)
            conn.commit()
        except Exception:                          # no draft: the slower step-by-step build still runs
            conn.rollback()
            log.exception("drafting topic %s failed", topic_id)
        finally:
            conn.close()
        self.write_lesson(topic_id, ["notation", "derivation", "practice"])      # skipped if there is no outline
        if self.checks:
            self._enqueue(topic_id)
        else:
            with self._lock:
                self.state.pop(topic_id, None)

    # -- checking --------------------------------------------------------------

    def enqueue(self, topic_id: int) -> bool:
        with self._lock:
            if self.state.get(topic_id) in BUSY:
                return False
        self._enqueue(topic_id)
        return True

    def _enqueue(self, topic_id: int) -> None:
        with self._lock:
            self.state[topic_id] = "queued"
            self._threads = [t for t in self._threads if t.is_alive()]
            while len(self._threads) < self.workers:
                t = threading.Thread(target=self._work, daemon=True, name=f"checker-{len(self._threads)}")
                t.start()
                self._threads.append(t)
        self._queue.put(topic_id)

    def _work(self) -> None:
        while True:
            topic_id = self._queue.get()
            try:
                self._check(topic_id)
            except Exception:
                log.exception("checking topic %s crashed", topic_id)
            finally:
                self._queue.task_done()

    def _check(self, topic_id: int) -> None:
        conn = connect(self.db_path, init=False)
        try:
            client = self.client_factory(conn, background=True)        # nobody is waiting on this
            if conn.execute("SELECT status FROM topics WHERE id=?", (topic_id,)).fetchone()["status"] != "built":
                with self._lock:
                    self.state[topic_id] = "building"
                stop = Builder(conn, client, self.cfg).build(topic_id)
                conn.commit()
                if stop != "done":
                    self._fail(topic_id, "The model provider stopped responding. Progress is saved.")
                    return
            with self._lock:
                self.state[topic_id] = "planning"
            Tutor(conn, client, self.cfg).ensure_plan(topic_id)
            conn.commit()
            with self._lock:
                self.state.pop(topic_id, None)
        except BuildAborted:
            conn.rollback()
            self._fail(topic_id, "The model provider stopped responding while the lesson was being written.")
        except Exception as e:                     # keep the worker alive for the next topic
            conn.rollback()
            log.exception("checking topic %s failed", topic_id)
            self._fail(topic_id, f"{type(e).__name__}")
        finally:
            conn.close()

    def _fail(self, topic_id: int, note: str) -> None:
        with self._lock:
            self.state[topic_id] = "failed"
            self.note[topic_id] = note

    # -- requests --------------------------------------------------------------

    def submit_ask(self, ask_id: int) -> None:
        threading.Thread(target=self._run_ask, args=(ask_id,), daemon=True, name=f"ask-{ask_id}").start()

    def _finish_ask(self, conn, ask_id: int, state: str, note: str = "", concept_id: int | None = None) -> None:
        conn.execute("UPDATE asks SET state=?, note=?, concept_id=?, finished_at=datetime('now') WHERE id=?",
                     (state, note[:300], concept_id, ask_id))
        conn.commit()

    def _run_ask(self, ask_id: int) -> None:
        with self._asks:
            with self._lock:
                self.asking += 1
            conn = connect(self.db_path, init=False)
            try:
                ask = conn.execute("SELECT * FROM asks WHERE id=?", (ask_id,)).fetchone()
                force = ask["concept_id"]                  # set when the user picked a concept from the graph
                know = Knowledge(conn, self.client_factory(conn), self.cfg)
                try:
                    out = know.handle(ask["user_id"], ask["text"], force_id=force, can_build=self._allowed)
                except ScopeFailed:
                    self._finish_ask(conn, ask_id, "failed", "The model is busy or unavailable. Try again in a minute.")
                    return
                except LimitReached as e:
                    self._finish_ask(conn, ask_id, "failed", str(e))
                    return
                if out.state == "refused":
                    self._finish_ask(conn, ask_id, "refused", out.note)
                    return
                self._finish_ask(conn, ask_id, "done", "built" if out.build_topic else "reused", out.concept_id)
                if out.build_topic:
                    self.begin(out.build_topic)
                if out.fresh:
                    know.link(out.concept_id)
            except Exception:
                conn.rollback()
                log.exception("ask %s failed", ask_id)
                try:
                    self._finish_ask(conn, ask_id, "failed", "Something went wrong. Please try again.")
                except Exception:
                    pass
            finally:
                conn.close()
                with self._lock:
                    self.asking -= 1

    def _allowed(self, user_id: int) -> str | None:
        if self.pressure() >= self.max_queue:
            return "LePenseur is busy writing other lessons. Please try again in a few minutes."
        return self.can_build(user_id) if self.can_build else None

    # -- restart ---------------------------------------------------------------

    def recover(self) -> int:
        """After a restart, carry on with whatever was unfinished. Returns how many topics were picked up."""
        conn = connect(self.db_path, init=False)
        n = 0
        try:
            conn.execute("UPDATE asks SET state='failed', note='Interrupted by a restart. Ask again.', "
                         "finished_at=datetime('now') WHERE state='scoping'")
            conn.commit()
            for row in conn.execute("""SELECT c.topic_id, t.status, (SELECT COUNT(*) FROM nodes WHERE topic_id=t.id) nodes
                                       FROM concepts c JOIN topics t ON t.id = c.topic_id WHERE t.status != 'discarded'""").fetchall():
                tid = row["topic_id"]
                have = {r["part"] for r in conn.execute("SELECT part FROM lessons WHERE topic_id=?", (tid,))}
                if not all(p in have for p in LESSON_PARTS):
                    if row["nodes"] <= 1:
                        n += self.begin(tid)
                    else:
                        self.write_lesson(tid, [p for p in LESSON_PARTS if p not in have])
                        n += 1
                elif row["status"] == "building" and self.checks:
                    n += self.enqueue(tid)
        finally:
            conn.close()
        return n
