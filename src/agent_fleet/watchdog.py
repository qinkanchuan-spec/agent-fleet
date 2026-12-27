"""Hub unattended node watchdog: detect, alert, optionally recover via SSH.

The Hub (this host) periodically asks its *local* Gateway which paired
nodes are connected, reusing the single probe in ``nodeprobe``
(``GatewayNodeProbe.list_nodes`` — fixed argv ``openclaw nodes list
--json``, ``shell=False``, ~5s cache, temp failure => unknown, never
stale). This module adds no new registry: it writes a JSON status
snapshot and a JSONL transition audit, both secret-free by whitelist.

Behaviour:

* Every cycle emits a snapshot with per-node
  ``display_name``/``node_id``/``connected``/``version``/``last_seen``/
  ``checked_at``/``recovery``. State files are written atomically
  (temp file in the same directory + ``os.replace``).
* A node must stay continuously offline for ``offline_threshold``
  consecutive cycles before an ``offline_alert`` audit event fires
  (once per offline episode; recovery to connected clears the alert
  and emits ``online_recovered``). Probe failures (``ok=False``) never
  advance offline counters and never fabricate a state change — they
  keep the previous snapshot values and only refresh ``checked_at``.
* Optional out-of-band recovery: when a *per-node* entry in the
  recovery config is ``enabled`` and the node has been offline past
  the alert threshold, the watchdog runs a fixed-argv SSH command
  (``shell=False``, timeout, BatchMode so it can never prompt for a
  password and never stores one) to run ``openclaw node start`` on
  the node. Attempts are throttled to at most once per
  ``RECOVERY_MIN_INTERVAL_SECONDS`` per node, so an unreachable SSH
  port produces ``recovery_failed`` audit lines at most every five
  minutes — never a retry storm. Successful launch is recorded as
  ``recovery_attempted`` (the node is only ever reported *online*
  after a later probe actually observes it connected; SSH success is
  never displayed as node recovery). With no recovery channel
  configured the node is reported ``recovery="alert_only"`` — the
  watchdog explicitly does NOT pretend it started the node.
* Recovery is DISABLED by default and per node: the default config
  (no ``--config``) enables nothing. Current Chuan/Tang SSH port 22
  times out, so no recovery entries ship enabled in the repo.

CLI::

    python3 -m agent_fleet.watchdog --once
    python3 -m agent_fleet.watchdog --loop [--interval 30]
    python3 -m agent_fleet.watchdog --loop --config recovery.json \
        --state state.json --audit audit.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

__all__ = [
    "Watchdog",
    "load_recovery_config",
    "RecoveryConfigError",
    "atomic_write_json",
    "adapter_silence_events",
    "DEFAULT_INTERVAL_SECONDS",
    "DEFAULT_OFFLINE_THRESHOLD",
    "RECOVERY_MIN_INTERVAL_SECONDS",
    "REMOTE_COMMAND",
]

# Optional adapter-silence auditing: when an adapter DB is configured
# (``--adapter-db`` / ``$AGENT_FLEET_DB``) the watchdog additionally reads
# the control-plane Store's map_summary from that SQLite file and emits
# adapter_silent/adapter_recovered audit events when a node Gateway is
# connected but the node's adapter heartbeat is stale.  No token or
# credential material is ever read into state/audit payloads.
ADAPTER_DB_ENV = "AGENT_FLEET_DB"
ADAPTER_STALE_SECONDS = 900

DEFAULT_INTERVAL_SECONDS = 30.0
DEFAULT_OFFLINE_THRESHOLD = 3
RECOVERY_MIN_INTERVAL_SECONDS = 300.0
RECOVERY_TIMEOUT_SECONDS = 15.0
PROBE_TIMEOUT_SECONDS = 3.0
REMOTE_COMMAND = "openclaw node start"

# ssh_target allowlist: user@host or host, no whitespace/metacharacters,
# no leading dash (option injection), no path separators.
_SSH_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}$")
# Node ids in the recovery config share the same narrow charset.
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DISPLAY_RE = re.compile(r"^[A-Za-z0-9._ -]{1,128}$")


def _now_iso(clock=None) -> str:
    if clock is not None:
        return datetime.fromtimestamp(clock(), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class RecoveryConfigError(ValueError):
    """Recovery config failed strict validation (no secrets echoed)."""


def _validate_target(target) -> str:
    if not isinstance(target, str):
        raise RecoveryConfigError("ssh_target must be a string")
    t = target.strip()
    if not t or len(t) > 128 or not _SSH_TARGET_RE.match(t) or t.startswith("-"):
        raise RecoveryConfigError(
            "ssh_target must match user@host or host (letters/digits/._@-), "
            "without whitespace, shell metacharacters or a leading '-'")
    return t


def load_recovery_config(path) -> dict:
    """Load and strictly validate the optional SSH recovery config.

    Schema (deliberately tiny — anything else is rejected)::

        {"nodes": [{"node_id": "...", "display_name": "...",
                    "ssh_target": "user@host",
                    "remote_command": "openclaw node start",
                    "enabled": false}, ...]}

    * Unknown keys (at top level or per node) are rejected, so a stray
      ``password``/``token``/``key_path`` field can never silently ride
      along — recovery uses only the operator's existing SSH agent /
      key files, and this module never prompts (``BatchMode=yes``).
    * ``remote_command`` must be exactly ``"openclaw node start"``.
    * Returns ``{node_id: entry}``. A missing file yields an empty
      mapping (recovery disabled everywhere). A malformed file raises
      ``RecoveryConfigError``.
    """
    if path is None:
        return {}
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RecoveryConfigError(f"recovery config unreadable: {type(exc).__name__}") from None
    if not isinstance(data, dict) or set(data) - {"nodes"}:
        raise RecoveryConfigError("recovery config top level must be an object with only a 'nodes' array")
    nodes = data.get("nodes", [])
    if not isinstance(nodes, list):
        raise RecoveryConfigError("'nodes' must be an array")
    allowed = {"node_id", "display_name", "ssh_target", "remote_command", "enabled"}
    out = {}
    for entry in nodes:
        if not isinstance(entry, dict):
            raise RecoveryConfigError("each recovery node entry must be an object")
        extra = set(entry) - allowed
        if extra:
            raise RecoveryConfigError(
                "recovery entry has unsupported keys; credentials are never "
                "stored here (rejected key names only)")
        node_id = entry.get("node_id")
        if not isinstance(node_id, str) or not _NODE_ID_RE.match(node_id.strip()):
            raise RecoveryConfigError("recovery entry node_id is missing or invalid")
        node_id = node_id.strip()
        if node_id in out:
            raise RecoveryConfigError("duplicate recovery entry for node_id")
        display_name = entry.get("display_name", "")
        if display_name is None:
            display_name = ""
        if not isinstance(display_name, str) or (display_name and not _DISPLAY_RE.match(display_name)):
            raise RecoveryConfigError("recovery entry display_name is invalid")
        target = _validate_target(entry.get("ssh_target", ""))
        command = entry.get("remote_command", REMOTE_COMMAND)
        if command != REMOTE_COMMAND:
            raise RecoveryConfigError("remote_command must be exactly 'openclaw node start'")
        enabled = entry.get("enabled", False)
        if not isinstance(enabled, bool):
            raise RecoveryConfigError("enabled must be a boolean")
        out[node_id] = {
            "node_id": node_id,
            "display_name": display_name,
            "ssh_target": target,
            "remote_command": REMOTE_COMMAND,
            "enabled": enabled,
        }
    return out


def atomic_write_json(path, payload) -> None:
    """Write JSON via a same-directory temp file + ``os.replace``.

    Readers therefore always see either the previous or the new complete
    snapshot — never a torn file. The temp file is removed on any
    failure; parent directories are created as needed.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, p)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _subprocess_ssh_runner(argv, timeout):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_FLEET_")}
    return subprocess.run(argv, shell=False, capture_output=True,
                          text=True, timeout=timeout, env=env)


def _parse_iso_loose(raw):
    """Parse an ISO timestamp to an aware UTC datetime, or None (fault-tolerant)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_adapter_map_summary(db_path):
    """Read-only map_summary-equivalent node rows from the control-plane DB.

    Opens the SQLite file read-only (``mode=ro``) and returns a list of
    ``{node_id, node_display_name, adapter_last_seen, adapter_stale,
    credential_expires_at}`` dicts mirroring ``Store.map_summary``.
    Only ``agents.status_observed_at`` + non-revoked credentials are read;
    token hashes are never selected.  Any failure yields ``[]`` so the
    watchdog never fabricates silence from an unreadable DB."""
    if not db_path:
        return []
    p = Path(db_path)
    try:
        if not p.is_file():
            return []
    except OSError:
        return []
    conn = None
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        agent_rows = conn.execute(
            "SELECT node_id, status_observed_at, data FROM agents").fetchall()
        try:
            cred_rows = conn.execute(
                "SELECT node_id, issued_by, issued_at, expires_at "
                "FROM node_credentials WHERE revoked_at IS NULL").fetchall()
        except sqlite3.Error:
            cred_rows = []
    except Exception:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    nodes = {}
    observed = {}
    for row in agent_rows:
        try:
            nid = row["node_id"]
            if not nid:
                continue
            entry = nodes.setdefault(nid, {"node_id": nid, "node_display_name": None,
                                           "adapter_last_seen": None, "adapter_stale": True,
                                           "credential_expires_at": None})
            if not entry.get("node_display_name"):
                try:
                    card = json.loads(row["data"])
                    if isinstance(card, dict) and card.get("node_display_name"):
                        entry["node_display_name"] = card["node_display_name"]
                except Exception:
                    pass
            seen = row["status_observed_at"]
            if seen:
                observed.setdefault(nid, []).append(seen)
        except Exception:
            continue
    issued = {}
    expires = {}
    for row in cred_rows:
        try:
            nid = row["node_id"]
            if not nid:
                continue
            nodes.setdefault(nid, {"node_id": nid, "node_display_name": None,
                                   "adapter_last_seen": None, "adapter_stale": True,
                                   "credential_expires_at": None})
            exp = row["expires_at"]
            if exp and (nid not in expires or str(exp) > str(expires[nid])):
                expires[nid] = exp
            if row["issued_by"] == f"node:{nid}" and row["issued_at"]:
                issued.setdefault(nid, []).append(row["issued_at"])
        except Exception:
            continue
    now_dt = datetime.now(timezone.utc)
    for nid, entry in nodes.items():
        stamps = list(observed.get(nid, ())) + list(issued.get(nid, ()))
        parsed = [(dt, raw) for raw in stamps if (dt := _parse_iso_loose(raw)) is not None]
        seen_dt = None
        if parsed:
            seen_dt, _raw = max(parsed, key=lambda item: item[0])
            entry["adapter_last_seen"] = seen_dt.isoformat().replace("+00:00", "Z")
        entry["adapter_stale"] = bool(
            seen_dt is None
            or (now_dt - seen_dt).total_seconds() > ADAPTER_STALE_SECONDS)
        entry["credential_expires_at"] = expires.get(nid)
    return [nodes[k] for k in sorted(nodes)]


def adapter_silence_events(adapter_nodes, connected_by_id, silent_state, checked_at):
    """Pure de-dup transition calculator for adapter silence auditing.

    ``silent_state`` maps node_id -> bool (True while an `adapter_silent`
    episode is open) and is mutated in place.  Emits one
    ``adapter_silent`` per stale episode (only for nodes whose Gateway is
    currently connected) and one ``adapter_recovered`` when a previously
    silent node is fresh again.  Payloads carry only
    node_id/display_name/adapter_last_seen (+ checked_at) -- never
    credential material."""
    events = []
    for entry in adapter_nodes or []:
        if not isinstance(entry, dict):
            continue
        node_id = entry.get("node_id")
        if not node_id:
            continue
        display_name = entry.get("node_display_name") or connected_by_id.get(node_id, {}).get("display_name") or ""
        is_silent = bool(entry.get("adapter_stale")) and bool(connected_by_id.get(node_id, {}).get("connected"))
        was_silent = bool(silent_state.get(node_id))
        if is_silent and not was_silent:
            silent_state[node_id] = True
            events.append({
                "event": "adapter_silent",
                "node_id": node_id,
                "display_name": display_name,
                "checked_at": checked_at,
                "adapter_last_seen": entry.get("adapter_last_seen"),
            })
        elif was_silent and not is_silent:
            silent_state[node_id] = False
            events.append({
                "event": "adapter_recovered",
                "node_id": node_id,
                "display_name": display_name,
                "checked_at": checked_at,
                "adapter_last_seen": entry.get("adapter_last_seen"),
            })
    return events


class Watchdog:
    """One-cycle-at-a-time node watchdog with injectable collaborators."""

    def __init__(self, probe, *, recovery=None, clock=None, iso_clock=None,
                 ssh_runner=None, offline_threshold=DEFAULT_OFFLINE_THRESHOLD,
                 recovery_min_interval=RECOVERY_MIN_INTERVAL_SECONDS,
                 recovery_timeout=RECOVERY_TIMEOUT_SECONDS,
                 ssh_bin="ssh", adapter_db=None, adapter_loader=None):
        if probe is None or not hasattr(probe, "list_nodes"):
            raise ValueError("watchdog requires a probe with list_nodes() (GatewayNodeProbe)")
        self._probe = probe
        self._recovery = dict(recovery or {})
        self._clock = clock or time.time
        self._iso_clock = iso_clock or (lambda: _now_iso(self._clock))
        self._ssh_runner = ssh_runner or _subprocess_ssh_runner
        self._threshold = max(1, int(offline_threshold))
        self._recovery_min_interval = float(recovery_min_interval)
        self._recovery_timeout = float(recovery_timeout)
        self._ssh_bin = str(ssh_bin)
        # Optional adapter-silence auditing (None adapter_db + no loader =
        # byte-identical legacy behaviour).  ``adapter_loader`` is an
        # injectable zero-arg callable returning map-summary node rows
        # (tests); production passes the DB path.
        self._adapter_db = str(adapter_db) if adapter_db else None
        self._adapter_loader = adapter_loader
        self._adapter_silent_state = {}  # node_id -> bool (episode open)
        # node_id -> {"connected": bool|None, "offline_cycles": int,
        #             "alerted": bool, "last_attempt_at": float|None,
        #             "display_name": str, "version": ..., "last_seen": ...}
        self._nodes = {}
        self._last_recovery = {}  # node_id -> (status, iso) | None

    # -- recovery ----------------------------------------------------

    def _recovery_state(self, node_id, connected, alerted):
        """Return (recovery_status, attempt_or_None)."""
        if connected:
            return "online", None
        entry = self._recovery.get(node_id)
        if entry is None or not entry.get("enabled"):
            return "alert_only", None
        if not alerted:
            return "pending", None
        now = float(self._clock())
        last = self._nodes.get(node_id, {}).get("last_attempt_at")
        if last is not None and now - last < self._recovery_min_interval:
            return "backoff", None
        return "attempt", entry

    def _attempt_recovery(self, entry, node_id):
        """Fixed-argv SSH start attempt. Returns audit outcome string."""
        # BatchMode: never prompt for a password/passphrase; the
        # operator's agent/key files are the only credential channel.
        argv = [self._ssh_bin,
                "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=10",
                "-o", "StrictHostKeyChecking=accept-new",
                entry["ssh_target"], REMOTE_COMMAND]
        try:
            result = self._ssh_runner(argv, timeout=self._recovery_timeout)
        except Exception as exc:  # timeout / spawn failure: type only
            return f"recovery_failed:{type(exc).__name__}"
        if getattr(result, "returncode", 1) != 0:
            return "recovery_failed:ssh_exit_nonzero"
        return "recovery_attempted"

    # -- one cycle ---------------------------------------------------

    def run_once(self, *, audit_path=None):
        """Run one probe cycle; return the snapshot dict.

        Writes JSONL audit events (transitions, alerts, recoveries) to
        ``audit_path`` when given. Caller persists the snapshot via
        ``atomic_write_json`` (the CLI does); when ``audit_path`` is a
        path the audit append happens here so event order is stable.
        """
        checked_at = self._iso_clock()
        events = []
        listing = self._probe.list_nodes()
        if not isinstance(listing, dict):
            listing = {"ok": False, "observed_at": None, "source": "gateway", "nodes": []}
        observed_at = listing.get("observed_at") if listing.get("ok") else None
        if not listing.get("ok"):
            # Probe failure: keep previous per-node values, refresh only
            # checked_at, advance nothing, fabricate nothing.
            nodes = []
            for node_id, st in sorted(self._nodes.items()):
                nodes.append({
                    "node_id": node_id,
                    "display_name": st.get("display_name") or "",
                    "connected": st.get("connected"),
                    "version": st.get("version"),
                    "last_seen": st.get("last_seen"),
                    "checked_at": checked_at,
                    "recovery": self._last_recovery.get(node_id, (None,))[0] or "unknown",
                    "offline_cycles": st.get("offline_cycles", 0),
                    "alerted": bool(st.get("alerted")),
                })
            snapshot = {"checked_at": checked_at, "probe_ok": False,
                        "observed_at": None, "source": "gateway", "nodes": nodes}
            events.append({"event": "probe_failed", "checked_at": checked_at})
            if audit_path:
                self._append_audit(audit_path, events)
            return snapshot

        present = set()
        nodes = []
        for entry in listing.get("nodes", []) or []:
            if not isinstance(entry, dict) or not entry.get("node_id"):
                continue
            node_id = entry["node_id"]
            present.add(node_id)
            connected = entry.get("connected")
            # connected None (CLI omitted the flag) counts as offline for
            # alerting but is reported much like nodeprobe: unknown=false.
            is_connected = connected is True
            prev = self._nodes.get(node_id)
            was_connected = prev.get("connected") if prev else None
            st = dict(prev or {})
            st.setdefault("offline_cycles", 0)
            st.setdefault("alerted", False)
            st.setdefault("last_attempt_at", None)
            st.update({
                "display_name": entry.get("display_name") or st.get("display_name") or "",
                "version": entry.get("version"),
                "last_seen": entry.get("last_seen"),
            })
            # Transition audit (only when a previous state is known).
            if prev is not None and prev.get("connected") is not None and prev.get("connected") != is_connected:
                events.append({
                    "event": "node_connected" if is_connected else "node_disconnected",
                    "node_id": node_id,
                    "display_name": st["display_name"],
                    "checked_at": checked_at,
                })
            if is_connected:
                if st.get("alerted"):
                    events.append({
                        "event": "online_recovered",
                        "node_id": node_id,
                        "display_name": st["display_name"],
                        "checked_at": checked_at,
                    })
                st["offline_cycles"] = 0
                st["alerted"] = False
                self._last_recovery[node_id] = ("online", checked_at)
            else:
                st["offline_cycles"] = int(st.get("offline_cycles", 0)) + 1
                if st["offline_cycles"] >= self._threshold and not st.get("alerted"):
                    st["alerted"] = True
                    events.append({
                        "event": "offline_alert",
                        "node_id": node_id,
                        "display_name": st["display_name"],
                        "checked_at": checked_at,
                        "offline_cycles": st["offline_cycles"],
                    })
            st["connected"] = is_connected
            self._nodes[node_id] = st

            recovery, attempt = self._recovery_state(node_id, is_connected, bool(st.get("alerted")))
            if attempt is not None:
                outcome = self._attempt_recovery(attempt, node_id)
                st["last_attempt_at"] = float(self._clock())
                self._nodes[node_id] = st
                self._last_recovery[node_id] = (outcome, checked_at)
                events.append({
                    "event": outcome,
                    "node_id": node_id,
                    "display_name": st["display_name"],
                    "checked_at": checked_at,
                    "ssh_target": attempt["ssh_target"],
                })
                recovery = outcome
            nodes.append({
                "node_id": node_id,
                "display_name": st["display_name"],
                "connected": is_connected if connected is not None else None,
                "version": entry.get("version"),
                "last_seen": entry.get("last_seen"),
                "checked_at": checked_at,
                "recovery": recovery,
                "offline_cycles": st["offline_cycles"],
                "alerted": bool(st["alerted"]),
            })
        # Nodes that vanished from the listing: keep their last record,
        # audit the loss once, and keep counting court: treat as offline.
        for node_id in sorted(set(self._nodes) - present):
            st = self._nodes[node_id]
            if st.get("connected") is not False:
                events.append({
                    "event": "node_disconnected",
                    "node_id": node_id,
                    "display_name": st.get("display_name") or "",
                    "checked_at": checked_at,
                    "detail": "absent_from_listing",
                })
            st["connected"] = False
            st["offline_cycles"] = int(st.get("offline_cycles", 0)) + 1
            if st["offline_cycles"] >= self._threshold and not st.get("alerted"):
                st["alerted"] = True
                events.append({
                    "event": "offline_alert",
                    "node_id": node_id,
                    "display_name": st.get("display_name") or "",
                    "checked_at": checked_at,
                    "offline_cycles": st["offline_cycles"],
                })
            nodes.append({
                "node_id": node_id,
                "display_name": st.get("display_name") or "",
                "connected": False,
                "version": st.get("version"),
                "last_seen": st.get("last_seen"),
                "checked_at": checked_at,
                "recovery": self._last_recovery.get(node_id, (None,))[0] or "alert_only",
                "offline_cycles": st["offline_cycles"],
                "alerted": bool(st["alerted"]),
            })
        nodes.sort(key=lambda n: n["node_id"])
        events.extend(self._adapter_silence_events(nodes, checked_at))
        snapshot = {"checked_at": checked_at, "probe_ok": True,
                    "observed_at": observed_at, "source": "gateway", "nodes": nodes}
        if audit_path:
            self._append_audit(audit_path, events)
        return snapshot

    # -- adapter silence (optional, needs adapter_db / loader) -------------

    def _adapter_silence_events(self, snapshot_nodes, checked_at):
        """adapter_silent/adapter_recovered events for this cycle.

        Only runs when an adapter DB (or injected loader) is configured;
        otherwise returns [] without touching any state, preserving the
        legacy behaviour exactly.  A loader failure yields no events and
        leaves episode state untouched (never fabricates silence)."""
        if self._adapter_loader is None and not self._adapter_db:
            return []
        try:
            if self._adapter_loader is not None:
                rows = self._adapter_loader()
            else:
                rows = load_adapter_map_summary(self._adapter_db)
        except Exception:
            return []
        if not isinstance(rows, list):
            return []
        connected_by_id = {n.get("node_id"): n for n in snapshot_nodes if isinstance(n, dict)}
        return adapter_silence_events(rows, connected_by_id,
                                      self._adapter_silent_state, checked_at)

    @staticmethod
    def _append_audit(path, events):
        if not events:
            return
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        lines = "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in events)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(lines)


def build_watchdog(probe, *, config_path=None, **kwargs):
    return Watchdog(probe, recovery=load_recovery_config(config_path), **kwargs)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="agent_fleet.watchdog",
                                 description="Hub unattended node watchdog (detect/alert/optional SSH recovery)")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="run a single cycle and exit")
    mode.add_argument("--loop", action="store_true", help="poll forever at --interval")
    ap.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS,
                    help="poll interval seconds (default 30)")
    ap.add_argument("--offline-threshold", type=int, default=DEFAULT_OFFLINE_THRESHOLD,
                    help="consecutive offline cycles before alerting (default 3)")
    ap.add_argument("--config", default=None, help="optional SSH recovery config JSON")
    ap.add_argument("--state", default="state/watchdog-state.json",
                    help="JSON snapshot output path (default: state/watchdog-state.json)")
    ap.add_argument("--audit", default="state/watchdog-audit.jsonl",
                    help="JSONL transition audit path (default: state/watchdog-audit.jsonl)")
    ap.add_argument("--openclaw-bin", default=None,
                    help="absolute path to openclaw CLI (default: AGENT_FLEET_OPENCLAW_BIN)")
    ap.add_argument("--adapter-db", default=None,
                    help="control-plane SQLite DB for adapter-heartbeat "
                         "silence auditing (default: $AGENT_FLEET_DB; "
                         "unset = disabled)")
    args = ap.parse_args(argv)

    from agent_fleet.nodeprobe import GatewayNodeProbe, build_probe_from_env
    if args.openclaw_bin:
        if not Path(args.openclaw_bin).is_absolute():
            print("error: --openclaw-bin must be an absolute path", file=sys.stderr)
            return 2
        probe = GatewayNodeProbe(args.openclaw_bin)
    else:
        probe = build_probe_from_env()
    if probe is None:
        print("error: no probe configured; set AGENT_FLEET_OPENCLAW_BIN to an absolute path",
              file=sys.stderr)
        return 2
    try:
        watchdog = build_watchdog(probe, config_path=args.config,
                                  offline_threshold=args.offline_threshold,
                                  adapter_db=args.adapter_db or os.environ.get(ADAPTER_DB_ENV))
    except RecoveryConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    def cycle():
        snap = watchdog.run_once(audit_path=args.audit)
        if args.state:
            atomic_write_json(args.state, snap)
        print(json.dumps(snap, ensure_ascii=False, sort_keys=True))
        return snap

    if args.once:
        cycle()
        return 0
    interval = max(1.0, float(args.interval))
    try:
        while True:
            cycle()
            time.sleep(interval)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
