"""Configuration: providers, role-to-model mapping, budgets."""
from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config" / "default.toml"


@dataclass
class Provider:
    name: str
    base_url: str
    api_key_env: str
    models: dict[str, str]           # logical model name -> this provider's model id
    min_request_interval: float = 0.0
    max_retries: int = 2
    timeout_s: float = 180.0


@dataclass
class Config:
    providers: list[Provider] = field(default_factory=list)   # tried in order
    models: dict[str, str] = field(default_factory=lambda: {"default": "scripted"})  # role -> logical name
    max_depth: int = 3
    max_nodes: int = 12
    max_repairs: int = 2
    max_agent_steps: int = 8
    max_build_tokens: int = 0
    sandbox_timeout_s: float = 20.0
    sandbox_memory_mb: int = 512

    def model_for(self, role: str) -> str:
        return self.models.get(role) or self.models["default"]

    @property
    def hash(self) -> str:
        """Identifies everything that can change a build's behaviour."""
        from .agents.roles import ALL_ROLES  # late import: roles do not depend on config

        payload = {
            "models": self.models,
            "provider_models": {p.name: p.models for p in self.providers},
            "budgets": [self.max_depth, self.max_nodes, self.max_repairs, self.max_agent_steps],
            "prompts": {r.name: r.prompt for r in ALL_ROLES},
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]


def load_config(path: str | Path | None = None) -> Config:
    data = tomllib.loads(Path(path or DEFAULT_PATH).read_text(encoding="utf-8"))
    b, s = data.get("budgets", {}), data.get("sandbox", {})
    cfg = Config(models=data.get("models") or {"default": "scripted"})
    cfg.providers = [Provider(**p) for p in data.get("providers", [])]
    for key in ("max_depth", "max_nodes", "max_repairs", "max_agent_steps", "max_build_tokens"):
        if key in b:
            setattr(cfg, key, b[key])
    if "timeout_s" in s:
        cfg.sandbox_timeout_s = s["timeout_s"]
    if "memory_mb" in s:
        cfg.sandbox_memory_mb = s["memory_mb"]
    if "default" not in cfg.models:
        raise ValueError("config [models] needs a `default` entry")
    return cfg
