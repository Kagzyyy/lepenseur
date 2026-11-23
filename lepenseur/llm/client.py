"""Model access: one interface, an OpenAI-compatible adapter, and a replay cache."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from typing import Protocol

import httpx


class ProviderError(Exception):
    """The provider could not serve the request (auth, rate limit, outage, replay miss)."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict | None  # None when the model sent arguments that are not valid JSON
    raw: str


@dataclass
class Response:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0
    cached: bool = False
    provider: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text: str) -> "Response":
        data = json.loads(text)
        data["tool_calls"] = [ToolCall(**tc) for tc in data.get("tool_calls", [])]
        return cls(**data)


class ModelClient(Protocol):
    def complete(self, messages: list[dict], tools: list[dict] | None = None, *,
                 model: str, temperature: float = 0.0) -> Response: ...


def request_hash(messages, tools, model, temperature) -> str:
    payload = json.dumps(
        {"model": model, "messages": messages, "tools": tools, "temperature": temperature},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


class OpenAICompatClient:
    """Chat completions against any OpenAI-compatible endpoint."""

    RETRYABLE = {408, 409, 429, 500, 502, 503, 504}

    def __init__(self, base_url: str, api_key: str, *, min_interval: float = 0.0,
                 max_retries: int = 4, timeout_s: float = 120.0):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.timeout_s = timeout_s
        self._last_request = 0.0
        # request fields that switch a reasoning model's hidden reasoning off, where the host has one
        self.no_think = {"chat_template_kwargs": {"enable_thinking": False}} if "nvidia.com" in base_url else {}

    def complete(self, messages, tools=None, *, model, temperature=0.0) -> Response:
        model, _, mode = model.partition("|")
        payload = {"model": model, "messages": messages, "temperature": temperature}
        if mode == "nothink" and self.no_think:
            payload.update(self.no_think)
        if tools:
            payload["tools"] = tools
        last_error, limited = "no attempt made", False
        for attempt in range(self.max_retries + 1):
            wait = self.min_interval - (time.time() - self._last_request)
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.time()
            started = time.time()
            try:
                r = httpx.post(self.url, json=payload, headers=self.headers, timeout=self.timeout_s)
            except httpx.HTTPError as e:
                last_error, limited = f"network error: {e}", False
            else:
                body = self._json(r)
                error = body.get("error") if isinstance(body, dict) else None
                if r.status_code == 200 and not error and body.get("choices"):
                    return self._parse(body, int((time.time() - started) * 1000))
                last_error = f"HTTP {r.status_code}: {json.dumps(error) if error else r.text[:300]}"
                limited = r.status_code == 429 or (isinstance(error, dict) and error.get("code") == 429)
                code = error.get("code") if isinstance(error, dict) else None
                if r.status_code not in self.RETRYABLE and code not in self.RETRYABLE and r.status_code != 200:
                    raise ProviderError(last_error)
                retry_after = r.headers.get("retry-after", "")
                if retry_after.isdigit():
                    time.sleep(min(int(retry_after), 60))
                    continue
            if attempt < self.max_retries:
                # A rate limit is a window, not a fault: wait long enough for it to move, so the request
                # succeeds a little late instead of failing and being skipped for two minutes.
                time.sleep(max(min(2 ** attempt * 2, 60), 8 * (attempt + 1)) if limited else min(2 ** attempt * 2, 60))
        raise ProviderError(f"gave up after {self.max_retries + 1} attempts: {last_error}")

    @staticmethod
    def _json(r: httpx.Response):
        try:
            return r.json()
        except ValueError:
            return {}

    @staticmethod
    def _parse(body: dict, latency_ms: int) -> Response:
        msg = body["choices"][0].get("message") or {}
        calls = []
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            raw = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw) if isinstance(raw, str) else raw
                if not isinstance(args, dict):
                    args = None
            except ValueError:
                args = None
            raw = raw if isinstance(raw, str) else json.dumps(raw)
            calls.append(ToolCall(tc.get("id") or f"call_{i}", fn.get("name") or "", args, raw))
        usage = body.get("usage") or {}
        return Response(
            content=msg.get("content") or "",
            tool_calls=calls,
            tokens_in=usage.get("prompt_tokens") or 0,
            tokens_out=usage.get("completion_tokens") or 0,
            latency_ms=latency_ms,
        )


class FallbackClient:
    """Try providers in order. `model` is a logical name; each provider maps it to its own id.

    A provider that fails for a model is skipped for `cooldown_s`, so one rate-limited
    host does not cost a full retry cycle on every later call.
    """

    def __init__(self, routes: list[tuple[str, ModelClient, dict[str, str]]], cooldown_s: float = 120.0):
        self.routes = routes
        self.cooldown_s = cooldown_s
        self._down_until: dict[tuple[str, str], float] = {}

    def complete(self, messages, tools=None, *, model, temperature=0.0) -> Response:
        errors = []
        model, _, fast = model.partition(":")               # "big:fast" is "big" with reasoning off
        for name, client, models in self.routes:
            actual = models.get(model)
            if not actual:
                continue
            if fast:
                actual += "|nothink"
            if time.time() < self._down_until.get((name, model), 0.0):
                errors.append(f"{name}: cooling down after an earlier failure")
                continue
            try:
                resp = client.complete(messages, tools, model=actual, temperature=temperature)
            except ProviderError as e:
                errors.append(f"{name}: {e}")
                self._down_until[(name, model)] = time.time() + self.cooldown_s
                continue
            resp.provider = name
            return resp
        if not errors:
            raise ProviderError(f"no configured provider with a key serves the model {model!r}")
        raise ProviderError("all providers failed: " + " | ".join(errors))


class CachingClient:
    """Record model responses by request hash and serve repeats from the store.

    mode "record": call the provider on a miss and store the answer.
    mode "replay": never call the provider; a miss is an error.
    mode "off":    always call the provider.
    """

    def __init__(self, inner: ModelClient | None, conn: sqlite3.Connection, mode: str = "record"):
        if mode not in ("record", "replay", "off"):
            raise ValueError(f"unknown replay mode {mode!r}")
        self.inner, self.conn, self.mode = inner, conn, mode

    def complete(self, messages, tools=None, *, model, temperature=0.0) -> Response:
        key = request_hash(messages, tools, model, temperature)
        if self.mode != "off":
            row = self.conn.execute("SELECT response FROM llm_cache WHERE request_hash=?", (key,)).fetchone()
            if row:
                resp = Response.from_json(row["response"])
                resp.cached, resp.latency_ms = True, 0
                return resp
        if self.mode == "replay":
            raise ProviderError("replay mode: no recorded response for this request")
        if self.inner is None:
            raise ProviderError("no model provider configured (no API key environment variable is set)")
        resp = self.inner.complete(messages, tools, model=model, temperature=temperature)
        if self.mode == "record":
            self.conn.execute("INSERT OR REPLACE INTO llm_cache VALUES (?,?)", (key, resp.to_json()))
            self.conn.commit()
        return resp
