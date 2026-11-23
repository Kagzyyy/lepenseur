"""Build the provider chain from config and whichever API keys are present."""
from __future__ import annotations

import os
import threading

from .config import Config
from .llm.client import FallbackClient, OpenAICompatClient


def load_dotenv(path: str = ".env") -> None:
    """Read KEY=value lines from a local .env file; real environment variables win."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            key, sep, value = line.strip().partition("=")
            if sep and key and not key.startswith("#"):
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


class Throttled:
    """Caps how many model calls run at once, across every thread, and lets interactive work go first.

    The free providers rate-limit hard, so a burst of users should queue here, not become a wall of
    failed requests. Two kinds of call share the quota: what a person is waiting on (scoping, writing
    a lesson, grading an answer) and the background checks of derivation steps, which take half an
    hour and nobody watches. `complete` is the first kind. `background()` returns a client for the
    second: it has its own small allowance and holds back while any interactive call is in flight,
    so a person never queues behind a check. It waits at most `patience` seconds, so checks are slowed
    by a busy site, never starved by it."""

    def __init__(self, inner, limit: int, background_limit: int = 2, patience: float = 45.0):
        self.inner = inner
        self._slots = threading.BoundedSemaphore(limit)
        self._background = threading.BoundedSemaphore(background_limit)
        self._patience = patience
        self._cond = threading.Condition()
        self._active = 0                           # interactive calls in flight

    def complete(self, *args, **kwargs):
        with self._cond:
            self._active += 1
        try:
            with self._slots:
                return self.inner.complete(*args, **kwargs)
        finally:
            with self._cond:
                self._active -= 1
                self._cond.notify_all()

    def background(self) -> "_Background":
        return _Background(self)


class _Background:
    def __init__(self, parent: Throttled):
        self._p = parent

    def complete(self, *args, **kwargs):
        p = self._p
        with p._background:
            with p._cond:
                p._cond.wait_for(lambda: p._active == 0, timeout=p._patience)
            with p._slots:
                return p.inner.complete(*args, **kwargs)


def fallback_from_config(cfg: Config) -> FallbackClient | None:
    """Providers without a key are left out. Returns None if no provider is usable."""
    routes = []
    for p in cfg.providers:
        key = os.environ.get(p.api_key_env, "")
        local = "localhost" in p.base_url or "127.0.0.1" in p.base_url
        if key or local:
            client = OpenAICompatClient(p.base_url, key or "none", min_interval=p.min_request_interval,
                                        max_retries=p.max_retries, timeout_s=p.timeout_s)
            routes.append((p.name, client, p.models))
    return FallbackClient(routes) if routes else None
