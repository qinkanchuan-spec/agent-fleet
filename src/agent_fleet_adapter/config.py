"""Adapter configuration from environment variables only.

Tokens are read from the environment at runtime, kept in memory, and never
logged, persisted, or returned in reprs.
"""
from __future__ import annotations

import os
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

_LOCAL_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_AGENT_CARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,127}$")


def _get_int(env_name: str, default: int) -> int:
    raw = os.environ.get(env_name, "")
    if raw == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        raise RuntimeError(f"invalid integer in environment variable {env_name}")
    return v


def _get_float(env_name: str, default: float) -> float:
    raw = os.environ.get(env_name, "")
    if raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        raise RuntimeError(f"invalid number in environment variable {env_name}")


def _get_bool(env_name: str, default: bool = False) -> bool:
    raw = os.environ.get(env_name, "")
    if raw == "":
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise RuntimeError(f"invalid boolean in environment variable {env_name}")


def _status_openclaw_prefix() -> tuple:
    """Validated argv prefix for the status probe (fail-closed).

    Reuses the executor's AGENT_FLEET_OPENCLAW_PREFIX_JSON contract so a
    node whose ``openclaw.cmd`` is broken (Workstation-C: node.exe + openclaw.mjs)
    probes agents with the same entry.  Unset/empty keeps legacy argv.
    """
    raw = os.environ.get("AGENT_FLEET_OPENCLAW_PREFIX_JSON", "")
    if not raw.strip():
        return ()
    from .gateway_executor import parse_openclaw_prefix
    try:
        return parse_openclaw_prefix(raw)
    except ValueError:
        raise RuntimeError("invalid AGENT_FLEET_OPENCLAW_PREFIX_JSON") from None


def read_node_token_file(path: str) -> str:
    """Read the node token from *path* (stripped of surrounding whitespace).

    Errors are sanitized: they name only the environment variable, never the
    file contents or the token itself. Missing/unreadable/empty files raise
    RuntimeError mentioning AGENT_FLEET_NODE_TOKEN_FILE only.
    """
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        raise RuntimeError("AGENT_FLEET_NODE_TOKEN_FILE could not be read") from None
    token = raw.strip()
    if not token:
        raise RuntimeError("AGENT_FLEET_NODE_TOKEN_FILE is empty")
    return token


def normalize_status_agent_map(raw) -> tuple:
    """Validate/normalize the explicit local-agent-id -> AgentCard-id map.

    Accepts a JSON object string, a dict, or a sequence of pairs.  Empty
    input returns ``()``.  The result is a deterministic tuple sorted by
    (local_id, card_id); duplicate AgentCard ids are rejected because a
    card cannot be owned by two local agents.
    """
    if raw is None or raw == "" or raw == () or raw == []:
        return ()
    if isinstance(raw, str):
        try:
            obj = json.loads(raw)
        except (ValueError, TypeError):
            raise RuntimeError("AGENT_FLEET_STATUS_AGENT_MAP must be a JSON object") from None
    elif isinstance(raw, dict):
        obj = raw
    else:
        try:
            obj = dict(raw)
        except (TypeError, ValueError):
            raise RuntimeError("AGENT_FLEET_STATUS_AGENT_MAP must be a JSON object") from None
    if not isinstance(obj, dict) or not obj:
        raise RuntimeError("AGENT_FLEET_STATUS_AGENT_MAP must be a non-empty JSON object")
    pairs = []
    seen_cards = set()
    for local_id, card_id in obj.items():
        if not isinstance(local_id, str) or not _LOCAL_AGENT_ID_RE.match(local_id):
            raise RuntimeError("invalid local agent id in AGENT_FLEET_STATUS_AGENT_MAP")
        if not isinstance(card_id, str) or not _AGENT_CARD_ID_RE.match(card_id):
            raise RuntimeError("invalid AgentCard id in AGENT_FLEET_STATUS_AGENT_MAP")
        if card_id in seen_cards:
            raise RuntimeError("duplicate AgentCard id in AGENT_FLEET_STATUS_AGENT_MAP")
        seen_cards.add(card_id)
        pairs.append((local_id, card_id))
    pairs.sort()
    return tuple(pairs)


@dataclass(frozen=True)
class AdapterConfig:
    control_url: str = "http://127.0.0.1:8765"
    node_token: str = field(default="", repr=False)
    node_id: str = ""
    capabilities: tuple = ("research",)
    db_path: str = "agent-fleet-adapter.db"
    poll_interval_seconds: float = 2.0
    request_timeout_seconds: float = 10.0
    max_tasks_per_claim: int = 1
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 30.0
    status_enabled: bool = False
    status_agent_map: tuple = ()
    status_interval_seconds: float = 30.0
    status_openclaw_bin: str = ""
    # Optional argv prefix for the local ``agents list --json`` probe
    # (mirrors AGENT_FLEET_OPENCLAW_PREFIX_JSON; validated, never from
    # task input).  Empty keeps the legacy ``bin + agents list`` argv.
    status_openclaw_prefix: tuple = ()
    node_token_file: str = ""
    status_token_refresh_seconds: float = 1800.0
    # Local-session lighting windows (ADR-0006): a local session lights
    # its mapped card while demonstrably active/recent -- explicit
    # working status within status_session_running_minutes (default
    # 120), None/empty status within the short
    # status_session_unknown_minutes (default 2), or a terminal status
    # within status_session_recent_minutes (default 10 -- short tasks
    # finish between 30s heartbeat scans).  Cron/archived never light;
    # all windows must be > 0.
    status_session_running_minutes: float = 120.0
    status_session_unknown_minutes: float = 2.0
    # Terminal-status grace window (default 10 minutes): a non-cron,
    # non-archived terminal row lights only while its
    # updated_at/last_activity_at is within this window.
    status_session_recent_minutes: float = 10.0
    # Local ``agents list --json`` bounds: the CLI is slow on real
    # nodes (~33s measured), so it gets its own timeout (default 60s,
    # NOT the control-plane request timeout) and its successful result
    # is cached (default 300s; 0 disables the cache).  On refresh
    # failure a cache within the 3x-TTL stale bound (see
    # status_reporter) may still be served; no cache / expired cache
    # fails closed.
    status_local_list_timeout_seconds: float = 60.0
    status_local_list_cache_seconds: float = 300.0
    # Legacy alias (accepted in overrides, not set from env): overrides
    # the running window when given.
    status_session_active_minutes: float = 0.0
    # Local session-store scan root; empty = default ~/.openclaw/agents.
    status_sessions_root: str = ""
    # ADR-0011 消息总线：缺省关闭（兼容旧节点），开启才轮询本节点消息。
    messages_enabled: bool = False

    def __post_init__(self):
        # Credential self-refresh bootstrap: when no env token is supplied
        # but a token file is configured and exists, load the token from it.
        # The file holds the (possibly refreshed) bearer that StatusReporter
        # atomically rewrites on refresh; without it a long-running node
        # cannot outlive the 604800s (7-day) credential TTL ceiling. Token values are
        # never included in errors/reprs.
        if not self.node_token and self.node_token_file:
            if Path(self.node_token_file).is_file():
                object.__setattr__(self, "node_token", read_node_token_file(self.node_token_file))
        if not self.node_token:
            raise RuntimeError("AGENT_FLEET_NODE_TOKEN is required")
        if not self.node_id:
            raise RuntimeError("AGENT_FLEET_NODE_ID is required")
        if not self.control_url.startswith(("http://", "https://")):
            raise RuntimeError("AGENT_FLEET_CONTROL_URL must be http(s)")
        if not (0 < self.max_tasks_per_claim <= 100):
            raise RuntimeError("AGENT_FLEET_MAX_TASKS_PER_CLAIM must be 1..100")
        if self.poll_interval_seconds < 0 or self.request_timeout_seconds <= 0:
            raise RuntimeError("invalid polling/timeout configuration")
        if self.backoff_base_seconds <= 0 or self.backoff_max_seconds < self.backoff_base_seconds:
            raise RuntimeError("invalid backoff configuration")
        normalized_map = normalize_status_agent_map(self.status_agent_map)
        object.__setattr__(self, "status_agent_map", normalized_map)
        if self.status_interval_seconds <= 0:
            raise RuntimeError("invalid AGENT_FLEET_STATUS_INTERVAL_SECONDS configuration")
        if self.status_token_refresh_seconds <= 0:
            raise RuntimeError("AGENT_FLEET_STATUS_TOKEN_REFRESH_SECONDS must be > 0")
        # Legacy alias: a positive value overrides the running window.
        if self.status_session_active_minutes:
            if self.status_session_active_minutes <= 0:
                raise RuntimeError("AGENT_FLEET_STATUS_SESSION_ACTIVE_MINUTES must be > 0")
            object.__setattr__(self, "status_session_running_minutes",
                               float(self.status_session_active_minutes))
        if self.status_session_running_minutes <= 0:
            raise RuntimeError("AGENT_FLEET_STATUS_SESSION_RUNNING_MINUTES must be > 0")
        if self.status_session_unknown_minutes <= 0:
            raise RuntimeError("AGENT_FLEET_STATUS_SESSION_UNKNOWN_MINUTES must be > 0")
        if self.status_session_recent_minutes <= 0:
            raise RuntimeError("AGENT_FLEET_STATUS_SESSION_RECENT_MINUTES must be > 0")
        if self.status_local_list_timeout_seconds <= 0:
            raise RuntimeError("AGENT_FLEET_STATUS_LOCAL_LIST_TIMEOUT_SECONDS must be > 0")
        if self.status_local_list_cache_seconds < 0:
            raise RuntimeError("AGENT_FLEET_STATUS_LOCAL_LIST_CACHE_SECONDS must be >= 0")
        if self.status_enabled and not normalized_map:
            raise RuntimeError(
                "AGENT_FLEET_STATUS_AGENT_MAP is required when AGENT_FLEET_STATUS_ENABLED is set")

    @classmethod
    def from_env(cls, overrides: dict | None = None) -> "AdapterConfig":
        overrides = overrides or {}
        caps_raw = os.environ.get("AGENT_FLEET_CAPABILITIES", "research")
        caps = tuple(c.strip() for c in caps_raw.split(",") if c.strip()) or ("research",)
        kw = dict(
            control_url=os.environ.get("AGENT_FLEET_CONTROL_URL", "http://127.0.0.1:8765").rstrip("/"),
            node_token=os.environ.get("AGENT_FLEET_NODE_TOKEN", ""),
            node_id=os.environ.get("AGENT_FLEET_NODE_ID", ""),
            capabilities=caps,
            db_path=os.environ.get("AGENT_FLEET_ADAPTER_DB", "agent-fleet-adapter.db"),
            poll_interval_seconds=_get_float("AGENT_FLEET_POLL_INTERVAL_SECONDS", 2.0),
            request_timeout_seconds=_get_float("AGENT_FLEET_REQUEST_TIMEOUT_SECONDS", 10.0),
            max_tasks_per_claim=_get_int("AGENT_FLEET_MAX_TASKS_PER_CLAIM", 1),
            backoff_base_seconds=_get_float("AGENT_FLEET_BACKOFF_BASE_SECONDS", 0.5),
            backoff_max_seconds=_get_float("AGENT_FLEET_BACKOFF_MAX_SECONDS", 30.0),
            status_enabled=_get_bool("AGENT_FLEET_STATUS_ENABLED", False),
            status_agent_map=normalize_status_agent_map(
                os.environ.get("AGENT_FLEET_STATUS_AGENT_MAP", "")),
            status_interval_seconds=_get_float("AGENT_FLEET_STATUS_INTERVAL_SECONDS", 30.0),
            status_openclaw_bin=(
                os.environ.get("AGENT_FLEET_STATUS_OPENCLAW_BIN")
                or os.environ.get("AGENT_FLEET_OPENCLAW_BIN")
                or ""),
            status_openclaw_prefix=_status_openclaw_prefix(),
            node_token_file=os.environ.get("AGENT_FLEET_NODE_TOKEN_FILE", ""),
            status_token_refresh_seconds=_get_float("AGENT_FLEET_STATUS_TOKEN_REFRESH_SECONDS", 1800.0),
            status_session_running_minutes=_get_float(
                "AGENT_FLEET_STATUS_SESSION_RUNNING_MINUTES", 120.0),
            # Legacy env alias: when set it overrides the running window
            # in __post_init__; 0 means "not provided".
            status_session_active_minutes=_get_float(
                "AGENT_FLEET_STATUS_SESSION_ACTIVE_MINUTES", 0.0),
            status_session_unknown_minutes=_get_float(
                "AGENT_FLEET_STATUS_SESSION_UNKNOWN_MINUTES", 2.0),
            # Terminal-grace window (see field comment).
            status_session_recent_minutes=_get_float(
                "AGENT_FLEET_STATUS_SESSION_RECENT_MINUTES", 10.0),
            status_local_list_timeout_seconds=_get_float(
                "AGENT_FLEET_STATUS_LOCAL_LIST_TIMEOUT_SECONDS", 60.0),
            status_local_list_cache_seconds=_get_float(
                "AGENT_FLEET_STATUS_LOCAL_LIST_CACHE_SECONDS", 300.0),
            status_sessions_root=os.environ.get("AGENT_FLEET_STATUS_SESSIONS_ROOT", ""),
            messages_enabled=_get_bool("AGENT_FLEET_MESSAGES_ENABLED", False),
        )
        for k, v in overrides.items():
            if v is not None:
                kw[k] = v
        kw["control_url"] = str(kw["control_url"]).rstrip("/")
        kw["capabilities"] = tuple(kw["capabilities"])
        return cls(**kw)
