from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass


class ConfigError(RuntimeError):
    """The environment does not describe a server that is safe to start."""


@dataclass(frozen=True)
class Settings:
    api_base_url: str
    auth_token: str | None
    allowed_hosts: tuple[str, ...]
    api_timeout_s: float
    port: int
    log_level: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        token = env.get("MCP_AUTH_TOKEN", "").strip() or None
        if token is None and env.get("MCP_ALLOW_ANONYMOUS", "").lower() != "true":
            raise ConfigError("MCP_AUTH_TOKEN is not set. Set it, or set MCP_ALLOW_ANONYMOUS=true for local use only.")
        if token is not None and len(token) < 24:
            raise ConfigError("MCP_AUTH_TOKEN must be at least 24 characters.")
        hosts = tuple(h.strip() for h in env.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip())
        return cls(
            api_base_url=env.get("RENEWAL_API_URL", "http://localhost:8000").rstrip("/"),
            auth_token=token,
            allowed_hosts=hosts,
            api_timeout_s=float(env.get("API_TIMEOUT_S", "90")),
            port=int(env.get("PORT", "8080")),
            log_level=env.get("LOG_LEVEL", "INFO").upper(),
        )
