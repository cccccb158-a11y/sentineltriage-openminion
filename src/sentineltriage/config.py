"""Runtime configuration helpers for Cortensor, Cortensor Portal, OpenAI, Ollama, and Local Replay."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from openminion import APIRuntime, OpenMinionConfig


ProviderMode = Literal["local-demo", "cortensor", "cortensor-portal", "openai", "ollama"]

DEFAULT_CORTENSOR_PORTAL_BASE_URL = "https://api.cortensor.app/v1"
DEFAULT_CORTENSOR_PORTAL_MODEL = "oss-20b"
DEFAULT_CORTENSOR_ROUTER_BASE_URL = "http://127.0.0.1:8080/api/v2/completions"
DEFAULT_CORTENSOR_ROUTER_MODEL = "gpt-oss-20b"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4.1-mini"
DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "llama3.1"


def default_timeout_for_provider(provider_mode: ProviderMode) -> int:
    """Return turn timeout matching OpenMinion 0.1.26 provider setup presets."""
    if provider_mode in ("cortensor", "cortensor-portal"):
        return 480
    if provider_mode == "ollama":
        return 180
    return 120


@dataclass(frozen=True)
class RuntimeSettings:
    provider_mode: ProviderMode = "local-demo"
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    workspace_dir: Path = Path(".")
    state_dir: Path = Path(".sentineltriage_state")
    cortensor_session_id: int = 1
    timeout_seconds: int | None = None

    def effective_timeout_seconds(self) -> int:
        if self.timeout_seconds is not None and self.timeout_seconds > 0:
            return int(self.timeout_seconds)
        return default_timeout_for_provider(self.provider_mode)

    def resolved_base_url(self) -> str:
        if self.provider_mode == "cortensor":
            return (
                self.base_url
                or os.getenv("CORTENSOR_BASE_URL")
                or DEFAULT_CORTENSOR_ROUTER_BASE_URL
            )
        if self.provider_mode == "cortensor-portal":
            return (
                self.base_url
                or os.getenv("CORTENSOR_PORTAL_BASE_URL")
                or DEFAULT_CORTENSOR_PORTAL_BASE_URL
            )
        if self.provider_mode == "ollama":
            return (
                self.base_url
                or os.getenv("OLLAMA_BASE_URL")
                or DEFAULT_OLLAMA_BASE_URL
            )
        return (
            self.base_url
            or os.getenv("OPENAI_BASE_URL")
            or DEFAULT_OPENAI_BASE_URL
        )

    def resolved_api_key(self) -> str:
        if self.provider_mode == "cortensor":
            return self.api_key or os.getenv("CORTENSOR_API_KEY", "")
        if self.provider_mode == "cortensor-portal":
            return (
                self.api_key
                or os.getenv("CORTENSOR_PORTAL_API_KEY")
                or os.getenv("CORTENSOR_API_KEY")
                or os.getenv("OPENAI_API_KEY", "")
            )
        if self.provider_mode == "ollama":
            return self.api_key or os.getenv("OLLAMA_API_KEY", "")
        if self.provider_mode == "local-demo":
            return self.api_key or "sk-local-demo-key"
        return self.api_key or os.getenv("OPENAI_API_KEY", "")


def is_loopback_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


@contextmanager
def bypass_proxy_for_loopback(url: str) -> Iterator[None]:
    """Ensure local model servers / routers are never routed through host HTTP/SOCKS proxies."""
    if not is_loopback_url(url):
        yield
        return

    saved: dict[str, str | None] = {
        key: os.environ.get(key) for key in ("NO_PROXY", "no_proxy")
    }
    try:
        for key in ("NO_PROXY", "no_proxy"):
            existing = [
                part.strip()
                for part in (saved[key] or "").split(",")
                if part.strip()
            ]
            for host in ("127.0.0.1", "localhost", "::1"):
                if host not in existing:
                    existing.append(host)
            os.environ[key] = ",".join(existing)
        yield
    finally:
        for key, prev in saved.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev


def build_openminion_config(settings: RuntimeSettings) -> OpenMinionConfig:
    """Construct a post-CSC OpenMinionConfig using the public `from_dict` API."""
    state_root = settings.state_dir.expanduser().resolve()
    home_root = state_root / "home"
    data_root = state_root / "data"
    memory_root = state_root / "memory"
    for path in (home_root, data_root, memory_root):
        path.mkdir(parents=True, exist_ok=True)

    turn_timeout = settings.effective_timeout_seconds()
    providers_dict: dict[str, Any] = {}
    if settings.provider_mode == "cortensor":
        provider_name = "cortensor"
        providers_dict["cortensor"] = {
            "base_url": settings.resolved_base_url(),
            "model": (
                settings.model
                or os.getenv("CORTENSOR_MODEL")
                or DEFAULT_CORTENSOR_ROUTER_MODEL
            ),
            "api_key": settings.resolved_api_key(),
            "session_id": settings.cortensor_session_id,
            "tool_call_strategy": "hybrid",
        }
    elif settings.provider_mode == "cortensor-portal":
        provider_name = "openai"
        providers_dict["openai"] = {
            "base_url": settings.resolved_base_url(),
            "model": (
                settings.model
                or os.getenv("CORTENSOR_PORTAL_MODEL")
                or DEFAULT_CORTENSOR_PORTAL_MODEL
            ),
            "api_key": settings.resolved_api_key(),
            "provider_identity": {"service_vendor": "cortensor"},
            "tool_call_strategy": "hybrid",
        }
    elif settings.provider_mode == "ollama":
        provider_name = "ollama"
        providers_dict["ollama"] = {
            "base_url": settings.resolved_base_url(),
            "model": (
                settings.model
                or os.getenv("OLLAMA_MODEL")
                or DEFAULT_OLLAMA_MODEL
            ),
            "tool_call_strategy": "fallback",
        }
    else:
        provider_name = "openai"
        providers_dict["openai"] = {
            "base_url": settings.resolved_base_url(),
            "model": (
                settings.model
                or os.getenv("OPENAI_MODEL")
                or DEFAULT_OPENAI_MODEL
            ),
            "api_key": settings.resolved_api_key() or "sk-local-demo-key",
            "tool_call_strategy": "hybrid",
        }

    raw_cfg: dict[str, Any] = {
        "default_agent": "sentinel_triage",
        "agents": {
            "sentinel_triage": {
                "name": "sentinel_triage",
                "role": "Repository health and issue triage operator",
                "provider": provider_name,
            }
        },
        "runtime": {
            "memory_enabled": True,
            "memory_root_path": str(memory_root),
            "tool_workspace_root": str(settings.workspace_dir.expanduser().resolve()),
            "agent_loop_max_steps": 14,
            "chat_turn_timeout_seconds": turn_timeout,
            "brain_turn_timeout_seconds": turn_timeout,
        },
        "providers": providers_dict,
    }
    return OpenMinionConfig.from_dict(raw_cfg)


def create_runtime(settings: RuntimeSettings) -> APIRuntime:
    """Instantiate a fully isolated APIRuntime backed by SQLite sessions and local memory."""
    state_root = settings.state_dir.expanduser().resolve()
    home_root = state_root / "home"
    data_root = state_root / "data"
    cfg = build_openminion_config(settings)
    return APIRuntime.from_config(
        config=cfg,
        home_root=home_root,
        data_root=data_root,
    )
