"""Live Gateway node-connection probe (online-status calibration).

The control plane's AgentCard ``status`` is a logical, node-reported state.
Whether the node's OpenClaw Gateway connection is actually up can only be
known by asking the local Gateway: ``openclaw nodes list --json`` (fixed
argv, ``shell=False``). This module is the single, injectable probe used to
calibrate AgentCard availability and to gate dedicated-task dispatch/claim.

Contract:
* The CLI path comes ONLY from ``AGENT_FLEET_OPENCLAW_BIN`` and must be an
  absolute path; anything else disables the probe (``build_probe_from_env``
  returns ``None``). No relative/PATH lookup, no shell interpolation.
* Successful listings are cached for ~5 seconds (per probe instance, behind
  a lock so concurrent requests share one CLI call). Every cache entry
  carries ``observed_at`` and ``source="gateway"``.
* Any failure (spawn error, timeout, non-zero exit, unparsable output)
  returns ``connection="unknown"`` with ``observed_at=None``. An expired
  cache is NEVER reused to pretend a node is still online: after expiry a
  failed refresh reports unknown, not the stale connected/disconnected.
* Failures log only the exception/error *type* to stderr — never CLI
  output, which may contain node metadata. Child processes get an
  environment stripped of ``AGENT_FLEET_*`` variables so control/node
  tokens can never leak into the Gateway CLI surface.
* Tests inject a fake ``runner``/``clock`` or a fake probe object; unit
  tests never spawn the real CLI unless explicitly constructed that way.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

# Operator-only bridge for a node whose OpenClaw identity was re-created by a
# re-pairing/upgrade (e.g. Workstation-C: registry node_id <id>... while the
# gateway now reports the same machine as 9ca9c995...).  The registry keeps
# its authoritative node_id; this mapping is env config, never task input.
ALIASES_ENV = "AGENT_FLEET_NODE_ID_ALIASES"
_ALIAS_MAX_ENTRIES = 64
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def parse_node_id_aliases(raw) -> dict:
    """Validate ``{"registry_node_id": "gateway_node_id"}`` (fail-closed)."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        data = dict(raw)
    else:
        text = str(raw).strip()
        if not text:
            return {}
        try:
            data = json.loads(text)
        except Exception:
            raise ValueError("node id aliases must be a JSON object") from None
    if not isinstance(data, dict):
        raise ValueError("node id aliases must be a JSON object")
    if len(data) > _ALIAS_MAX_ENTRIES:
        raise ValueError("node id aliases has too many entries")
    out = {}
    for key, value in data.items():
        if (not isinstance(key, str) or not isinstance(value, str)
                or not _NODE_ID_RE.match(key) or not _NODE_ID_RE.match(value)
                or key == value):
            raise ValueError("invalid node id alias entry")
        out[key] = value
    return out


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _log_error_type(kind: str) -> None:
    try:
        sys.stderr.write(f"nodeprobe_error type={kind}\n")
        sys.stderr.flush()
    except Exception:
        pass


class GatewayNodeProbe:
    """Short-cached ``openclaw nodes list --json`` connection probe."""

    CACHE_SECONDS = 5.0
    TIMEOUT_SECONDS = 3.0
    SOURCE = "gateway"

    def __init__(self, cli_bin, runner=None, clock=None,
                 cache_seconds=CACHE_SECONDS, timeout_seconds=TIMEOUT_SECONDS,
                 aliases=None):
        if not cli_bin or not Path(str(cli_bin)).is_absolute():
            raise ValueError("openclaw CLI path must be absolute")
        self._bin = str(cli_bin)
        self._aliases = parse_node_id_aliases(aliases)
        self._runner = runner or self._subprocess_run
        self._clock = clock or time.monotonic
        self._cache_seconds = float(cache_seconds)
        self._timeout = float(timeout_seconds)
        self._lock = threading.Lock()
        # (expires_at_monotonic, {node_id: connected_bool}, [entries], observed_at_iso)
        self._cache = None

    def _subprocess_run(self, argv, timeout):
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_FLEET_")}
        return subprocess.run(argv, shell=False, capture_output=True,
                              text=True, timeout=timeout, env=env)

    def _fetch_entries(self):
        """Return (connections, entries) or None on any failure.

        ``entries`` is a whitelist-normalized list (node_id, display_name,
        connected, version, last_seen) — host stats, remote IPs and path
        envs from the raw CLI output are deliberately dropped so callers
        (e.g. the watchdog snapshot) can never leak them to disk.
        """
        try:
            result = self._runner([self._bin, "nodes", "list", "--json"],
                                  timeout=self._timeout)
        except Exception as exc:  # spawn failure / timeout: type only, never output
            _log_error_type(type(exc).__name__)
            return None
        if getattr(result, "returncode", 1) != 0:
            _log_error_type("NonZeroExit")
            return None
        try:
            data = json.loads(result.stdout or "")
        except Exception as exc:
            _log_error_type(type(exc).__name__)
            return None
        entries = []
        if isinstance(data, dict):
            for key in ("paired", "nodes", "pending"):
                value = data.get(key)
                if isinstance(value, list):
                    entries.extend(value)
        elif isinstance(data, list):
            entries = data
        connections = {}
        normalized = []
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            node_id = entry.get("nodeId") or entry.get("node_id") or entry.get("id")
            if not isinstance(node_id, str) or not node_id:
                continue
            connected = entry.get("connected", entry.get("isConnected"))
            if isinstance(connected, bool):
                connections[node_id] = connected
            elif node_id not in connections:
                connections[node_id] = False
            if node_id in seen:
                continue
            seen.add(node_id)
            normalized.append(self._normalize_entry(entry, node_id, connected))
        return connections, normalized

    @staticmethod
    def _normalize_entry(entry, node_id, connected):
        display_name = entry.get("displayName") or entry.get("display_name") or entry.get("name") or ""
        version = entry.get("version")
        last_seen = None
        for key in ("lastSeenAtMs", "lastConnectedAtMs"):
            raw = entry.get(key)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                try:
                    last_seen = datetime.fromtimestamp(raw / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                except (OverflowError, OSError, ValueError):
                    last_seen = None
                break
            if isinstance(raw, str) and raw:
                last_seen = raw
                break
        if last_seen is None:
            for key in ("lastSeenAt", "last_seen_at", "lastSeen", "last_seen"):
                raw = entry.get(key)
                if isinstance(raw, str) and raw:
                    last_seen = raw
                    break
                if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                    try:
                        last_seen = datetime.fromtimestamp(raw / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                    except (OverflowError, OSError, ValueError):
                        last_seen = None
                    break
        return {
            "node_id": node_id,
            "display_name": display_name if isinstance(display_name, str) else "",
            "connected": connected if isinstance(connected, bool) else None,
            "version": version if isinstance(version, str) and version else None,
            "last_seen": last_seen,
        }

    def _fetch(self):
        """Return {node_id: connected} or None on any failure."""
        fetched = self._fetch_entries()
        return None if fetched is None else fetched[0]

    def _describe(self, connections, observed_at, node_id):
        target = self._aliases.get(node_id, node_id)
        if target in connections:
            state = "connected" if connections[target] else "disconnected"
        else:
            state = "unknown"
        return {"node_id": node_id, "connection": state,
                "observed_at": observed_at, "source": GatewayNodeProbe.SOURCE}

    def get_node_connection(self, node_id):
        """Return {node_id, connection, observed_at, source} for one node.

        ``connection`` is "connected" | "disconnected" | "unknown". On any
        probe failure the result is unknown with ``observed_at=None`` —
        stale cache is never reported as a fresh observation.
        """
        with self._lock:
            now = self._clock()
            if self._cache is not None and now < self._cache[0]:
                return self._describe(self._cache[1], self._cache[3], node_id)
            fetched = self._fetch_entries()
            if fetched is None:
                return {"node_id": node_id, "connection": "unknown",
                        "observed_at": None, "source": self.SOURCE}
            connections, entries = fetched
            observed_at = _now_iso()
            self._cache = (now + self._cache_seconds, connections, entries, observed_at)
            return self._describe(connections, observed_at, node_id)

    def list_nodes(self):
        """Return whitelist-normalized node entries sharing the same cache.

        ``{"ok": True, "observed_at": iso, "source": "gateway", "nodes": [...]}``
        on a fresh successful listing; ``{"ok": False, "observed_at": None,
        "source": "gateway", "nodes": []}`` on any failure — stale cache is
        never reported as a fresh observation (same contract as
        ``get_node_connection``). Each node entry carries only the
        whitelist fields from ``_normalize_entry``.
        """
        with self._lock:
            now = self._clock()
            if self._cache is not None and now < self._cache[0]:
                return {"ok": True, "observed_at": self._cache[3],
                        "source": self.SOURCE, "nodes": list(self._cache[2])}
            fetched = self._fetch_entries()
            if fetched is None:
                return {"ok": False, "observed_at": None,
                        "source": self.SOURCE, "nodes": []}
            connections, entries = fetched
            observed_at = _now_iso()
            self._cache = (now + self._cache_seconds, connections, entries, observed_at)
            return {"ok": True, "observed_at": observed_at,
                    "source": self.SOURCE, "nodes": list(entries)}


def build_probe_from_env(env=None):
    """Build a probe from ``AGENT_FLEET_OPENCLAW_BIN`` (absolute path only).

    Returns None when unset/relative/invalid: no probe configured means the
    legacy no-calibration behaviour for isolated unit tests, while the
    production preview (which sets the env var) gets live calibration.
    """
    env = os.environ if env is None else env
    cli_bin = str(env.get("AGENT_FLEET_OPENCLAW_BIN") or "").strip()
    if not cli_bin or not Path(cli_bin).is_absolute():
        return None
    try:
        aliases = parse_node_id_aliases(env.get(ALIASES_ENV))
    except ValueError:
        # Fail closed: an invalid alias table disables calibration rather
        # than silently probing the wrong node.
        _log_error_type("InvalidNodeIdAliases")
        return None
    try:
        return GatewayNodeProbe(cli_bin, aliases=aliases)
    except Exception:
        return None
