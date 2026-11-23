"""Request hardening: rate limits, cross-site request refusal, security headers, request logging."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import deque
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("lepenseur.http")
MAX_BODY = 64 * 1024
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
       "frame-ancestors 'self' https://huggingface.co https://*.hf.space")


class RateLimiter:
    """A sliding window per key, in memory. One process, so one limiter is the whole picture."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._calls = 0

    def allow(self, key: str, limit: int, window: float) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and q[0] <= now - window:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            self._calls += 1
            if self._calls % 2000 == 0:                       # forget keys that have been quiet for an hour
                for k in [k for k, v in self._hits.items() if not v or v[-1] < now - 3600]:
                    del self._hits[k]
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


class Metrics:
    """A few counters for /api/admin/metrics. Not a metrics system, just enough to see the service."""

    def __init__(self) -> None:
        self.started = time.time()
        self._c: dict[str, int] = {}
        self._lock = threading.Lock()

    def inc(self, name: str, n: int = 1) -> None:
        with self._lock:
            self._c[name] = self._c.get(name, 0) + n

    def snapshot(self) -> dict:
        with self._lock:
            return {"uptime_s": int(time.time() - self.started), **self._c}


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _same_origin(request: Request, allowed: list[str]) -> bool:
    origin = request.headers.get("origin")
    if origin is None:
        # Browsers send Origin on every cross-site POST. No Origin means a non-browser client, or a
        # same-origin request from an older browser; Sec-Fetch-Site catches the cross-site case there.
        return request.headers.get("sec-fetch-site", "same-origin") in ("same-origin", "none")
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip().lower()
    netloc = urlparse(origin).netloc.lower()
    return bool(netloc) and (netloc == host or netloc in allowed)


def install(app: FastAPI, settings, limiter: RateLimiter, metrics: Metrics) -> None:
    @app.middleware("http")
    async def guard(request: Request, call_next):
        rid = request.headers.get("x-request-id", "")[:40] or uuid.uuid4().hex[:12]
        started = time.perf_counter()
        path = request.url.path
        length = request.headers.get("content-length", "")
        response = None
        if length.isdigit() and int(length) > MAX_BODY:
            response = JSONResponse({"detail": "That request is too large."}, status_code=413)
        elif request.method in UNSAFE and not _same_origin(request, settings.allowed_origins):
            response = JSONResponse({"detail": "Cross-site requests are not accepted."}, status_code=403)
        elif path.startswith("/api/") and not limiter.allow(f"ip:{client_ip(request)}", settings.ip_per_minute, 60):
            response = JSONResponse({"detail": "Too many requests. Please slow down."}, status_code=429,
                                    headers={"Retry-After": "30"})
        if response is None:
            try:
                response = await call_next(request)
            except Exception:
                log.exception("unhandled error rid=%s %s %s", rid, request.method, path)
                metrics.inc("errors_500")
                response = JSONResponse({"detail": "Something went wrong on the server. Please try again."}, status_code=500)

        h = response.headers
        h["X-Request-ID"] = rid
        h["Content-Security-Policy"] = CSP
        h["X-Content-Type-Options"] = "nosniff"
        h["Referrer-Policy"] = "no-referrer"
        h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
        h["Cross-Origin-Opener-Policy"] = "same-origin"
        if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
            h["Strict-Transport-Security"] = "max-age=31536000"
        if path.startswith("/api/") or path in ("/", "/readyz", "/healthz"):
            h["Cache-Control"] = "no-store"
        elif path.startswith("/static/vendor/"):
            h["Cache-Control"] = "public, max-age=31536000, immutable"      # pinned library files never change
        elif path.startswith("/static/"):
            h["Cache-Control"] = "no-cache"          # always revalidate, so a deploy is seen at once (ETag keeps it cheap)
        ms = int((time.perf_counter() - started) * 1000)
        metrics.inc("requests")
        if response.status_code >= 500:
            metrics.inc("responses_5xx")
        if not path.startswith("/static/") and path != "/healthz":
            log.info("%s %s %s %dms rid=%s", request.method, path, response.status_code, ms, rid)
        return response
