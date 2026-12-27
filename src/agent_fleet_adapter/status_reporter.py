"""Optional node-side AgentCard status heartbeat reporter (ADR-0006).

The reporter is opt-in: it only runs when ``AGENT_FLEET_STATUS_ENABLED`` is
set and an explicit local-agent-id -> AgentCard-id mapping is configured.
It never creates cards, never changes capabilities, and never reports a
card outside the explicit mapping.  A mapped card whose local agent is
missing from the node's own agent list is calibrated ``offline`` (never
guessed by display name, never auto-registered).

Local agent discovery uses a fixed argv array (``<openclaw> agents list
--json``) through ``subprocess.Popen(shell=False)``.  On Windows the
child is launched with a hidden startup info + ``CREATE_NO_WINDOW``
(see ``_win_hidden``) so the ``openclaw.cmd`` shim does not flash a
console window under the hidden ``pythonw``/``wscript`` host; POSIX
launches are unchanged.  The child environment strips every ``AGENT_FLEET_*`` variable so the node token cannot leak into
the CLI.  Raw CLI output is never echoed into errors or logs; failures are
reported only as short machine codes.

Active-task source (ledger-based lighting):
  The standalone reporter process runs no NodeAdapter, so its in-memory
  active set is always empty and would never light a card.  When an
  ``active_task_loader`` is configured (the production wiring passes
  ``Client.get_active_tasks``, backed by the read-only
  ``GET /v1/node/tasks/active`` endpoint), each sync unions the in-memory
  active cards with the card ids in the control plane's task ledger for
  this node (states leased/running/checkpointed/cancelling), restricted
  to explicitly mapped cards.  If the loader fails (network/5xx, rejected
  or malformed response), the whole sync is skipped for that cycle --
  last reported states are preserved instead of greying a truly busy
  agent -- and the next cycle retries.  Only on AuthError does the
  reporter stop.  Ordinary chat and background scheduled jobs do not go
  through the task ledger, so they never light a card *via the ledger*;
  only ledger tasks light via that source.

Local-session lighting (owner clarification, 2026-12-23; truthfulness
correction, same day real-node audit):
  "The node is working independently" must light a card too, even when
  no Agent Fleet task exists.  When a ``session_activity_loader`` is
  configured (production wiring passes a loader built by
  ``make_local_session_activity_loader``), each sync also unions the
  local agent ids with a recently-active local session -- restricted to
  this node's explicit mapping, mapped to card ids.  The scan opens
  each mapped agent's ``<agent_id>/agent/openclaw-agent.sqlite`` under
  the sessions root (default ``~/.openclaw/agents``) READ-ONLY and reads
  ONLY ``session_nodes`` metadata columns (``session_key``/``status``/
  ``updated_at``/``last_interaction_at``/``last_activity_at``/
  ``archived_at``) -- never transcripts, messages, inputs or entry
  bodies.  The audit showed the previous two-layer rule lit cards for
  finished work and for cron bookkeeping, so the rule is now strict:

  * terminal statuses (done/failed/killed/timeout/cancelled/error/
    completed/stopped/aborted/...) light only within a short
    post-finish grace (``status_session_recent_minutes``, default
    10): short local tasks finish in seconds, faster than the 30s
    heartbeat can observe ``running``, so a just-finished terminal
    row still lights its card; past the grace it greys again;
  * cron / internal-session-effects sessions (session_key segment)
    never light a card as ordinary activity, whatever their status or
    timestamps -- scheduled bookkeeping is not "the agent is working";
    Fleet tasks still light via the task-ledger union, unaffected;
  * an explicit working status (running/active/busy/in_progress/
    working) lights while ``updated_at``/``last_activity_at`` is within
    ``status_session_running_minutes`` (default 120);
  * a None/empty status is only weak evidence of activity: it lights
    only while ``updated_at``/``last_activity_at`` is within
    ``status_session_unknown_minutes`` (default 2 minutes -- about four
    heartbeat cycles, so a genuinely active status-less chat whose
    ``updated_at`` keeps advancing stays lit, while a status-less row
    that merely sits there greys within minutes instead of two hours).
    ``last_interaction_at`` alone NEVER lights a card: for cron rows it
    refreshes on schedule even when nothing ran, which is exactly how
    the ``main`` cron row false-lit before.  Unknown non-empty
    statuses never light.

  Ordinary chat and background sessions therefore light their card only
  while demonstrably active, and grey again as soon as they finish or
  go silent past the windows.  Missing roots/DBs are skipped; a
  per-agent SQLite error is logged by sanitized code and skips only
  that agent.  A loader-level failure behaves exactly like an
  active-task loader failure: skip the whole sync, keep last reported
  states, never grey on unreadable data; AuthError still stops.  With
  no session loader (direct-construction tests), behaviour is
  unchanged.

Local agent-list cache (real nodes measured ``agents list --json`` at
~33s while the old timeout was 10s, so every cycle timed out): the
successful local list is cached in memory for
``local_list_cache_seconds`` (default 300s, 0 disables) so the 30s
heartbeat never runs a ~33s CLI every cycle.  On expiry the CLI is
retried (``local_list_timeout_seconds``, default 60s -- above the
measured real-node latency, far below the old unbounded risk); a
failed retry serves the cached list while it is at most
3x the cache TTL old (logged as ``local_list_stale_cache`` with the
sanitized failure code) and fails closed beyond that, and a cold
start with no cache fails closed.  Staleness is bounded and explicit
-- the cache is never treated as fresh success forever.

Status semantics (owner clarification):
  * an agent actively executing a task (or with a demonstrably active
    local session) is lit amber: explicitly mapped, locally present
    and in the merged active-card set -> ``busy``;
  * explicitly mapped, locally present but currently idle (no active
    task / no active local session) -> ``online`` (standby: the adapter
    is alive and the agent can take work) -- this is the standby
    state, NOT node offline / process death;
  * mapped agents missing from the local list are reported ``offline``
    so a stale ``busy`` cannot persist after local removal;
  * the first sync reports every mapped card once (busy for active,
    online for idle-present, offline for missing); afterwards each
    cycle re-reports active cards as ``busy`` and idle-present cards
    as ``online`` every time (to advance ``observed_at`` /
    ``status_observed_at`` freshness, which the control plane's
    ``adapter_last_seen`` / ``adapter_stale`` derivation depends on --
    an idle agent must not go stale just because nothing runs),
    while ``offline`` cards are reported again only on an
    online/busy->offline transition (including becoming locally
    missing).  ``task_started`` -> ``busy`` and ``task_finished`` ->
    ``online`` (standby) are reported immediately.  A failed report
    does not
    update the last-reported memory, so the next cycle retries it;
  * a restart recalibrates an empty active set to ``online``
    (standby) for locally present cards, ``offline`` for missing;
  * normal shutdown makes a best-effort ``offline`` report for every
    mapped card.  A crash or network loss cannot deliver ``offline``
    (the control plane has no status TTL), so a crash may leave the
    last ``busy`` in place; this is not real-time process liveness;
  * AuthError (401/403) in the periodic loop no longer stops the
    reporter permanently: it logs the machine code, sets ``auth_failed``
    for observability, and enters exponential backoff (30s doubling to
    300s).  Each retry re-reads the token file when one is configured
    (an operator-renewed token is picked up via ``Client.set_token``).
    A later success clears the failure and logs a redacted recovery
    line.  --once still propagates AuthError and exits non-zero.
    Transient network/5xx errors are logged by code only and retried on
    the next cycle.
  * Credential self-refresh (only when a token_file is configured): the
    periodic loop refreshes once at startup and then every
    ``token_refresh_seconds`` via ``POST /v1/node/credentials/refresh``
    (TTL ceiling 604800s / 7 days), atomically rewrites the token file
    (0600) and switches the client to the new token.  --once never
    refreshes.  A transient refresh failure logs only the error code
    and keeps using the old token; an AuthError during refresh enters
    the same backoff/retry path above.  Refresh extends a credential's
    life only while the hub stays reachable within the TTL window;
    a longer outage past expiry requires the token file to be renewed
    out-of-band (re-provisioning).  This is not a real-time liveness claim.

Single-shot acceptance entry point:
    python -m agent_fleet_adapter.status_reporter --once
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .client import AuthError, ControlPlaneError, TransientError
from .config import normalize_status_agent_map
from ._win_hidden import hidden_console_popen_kwargs
__all__ = [
    "LOCAL_AGENTS_ARGS",
    "LocalListError",
    "StatusReporter",
    "write_token_file_atomically",
    "build_local_list_argv",
    "compute_targets",
    "default_sessions_root",
    "list_local_agents",
    "make_local_session_activity_loader",
    "parse_local_agent_ids",
    "scan_local_active_sessions",
]

LOCAL_AGENTS_ARGS = ("agents", "list", "--json")
MAX_OUTPUT_BYTES = 1024 * 1024
_READ_CHUNK = 8192

# Local ``agents list --json`` is slow on real nodes (~33s measured on
# the Chuan node, 2026-12-23) while the heartbeat period is 30s, so the
# CLI timeout is decoupled from the control-plane request timeout:
# 60s tolerates the measured latency with headroom, and the successful
# list is cached (below) so the CLI runs at most once per cache TTL,
# never every heartbeat cycle.  A stale cache may be served on refresh
# failure for at most 3x the TTL (15 min at the 300s default) -- long
# enough to ride out a transient CLI hang without masking a newly
# removed agent forever -- then the reporter fails closed.
DEFAULT_LOCAL_LIST_TIMEOUT_SECONDS = 60.0
DEFAULT_LOCAL_LIST_CACHE_SECONDS = 300.0
_LOCAL_LIST_STALE_FACTOR = 3.0
# Auth backoff: after a 401/403 the periodic loop retries after 30s,
# doubling up to 300s, re-reading the token file every attempt.  Only an
# explicit stop() ends the loop; a recovered credential resumes heartbeats.
AUTH_BACKOFF_BASE_SECONDS = 30.0
AUTH_BACKOFF_MAX_SECONDS = 300.0
CREDENTIAL_REFRESH_TTL_SECONDS = 604800


class LocalListError(Exception):
    """Sanitized local agent-list failure (code only, never raw CLI output)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _log(msg: str):
    # Status logs carry node/agent ids and machine codes only -- never
    # tokens, full CLI output, or raw HTTP messages.
    try:
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _validate_openclaw_bin(openclaw_bin: str) -> str:
    if not openclaw_bin or not isinstance(openclaw_bin, str):
        raise ValueError("status reporter requires an explicit openclaw executable path")
    p = Path(openclaw_bin)
    if not p.is_absolute():
        raise ValueError("openclaw executable path must be absolute (PATH search is forbidden)")
    if not p.is_file():
        raise ValueError("openclaw executable path does not name a regular file")
    if not os.access(p, os.X_OK):
        raise ValueError("openclaw executable path is not executable")
    return str(p)


def build_local_list_argv(openclaw_bin: str, prefix=()) -> list:
    """Argv for the fixed ``agents list --json`` probe.

    ``prefix`` mirrors ``AGENT_FLEET_OPENCLAW_PREFIX_JSON`` (e.g. the
    JingYun node where ``openclaw.cmd`` is broken and the real entry is
    ``[node.exe, openclaw.mjs]``).  It is validated by the caller and
    never comes from task input; empty/None keeps the legacy argv.
    """
    return [_validate_openclaw_bin(openclaw_bin), *[str(p) for p in (prefix or ())],
            *LOCAL_AGENTS_ARGS]


def parse_local_agent_ids(data) -> frozenset:
    """Extract local agent ids from ``openclaw agents list --json``.

    Accepts a top-level list or ``{"agents": [...]}``.  Each entry must be
    an object with an ``id`` (or ``agentId``/``agent_id``) string; display
    names are never used as identifiers.  Malformed input fails closed.
    """
    items = data.get("agents") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise LocalListError("local_list_invalid_json")
    ids = set()
    for item in items:
        if not isinstance(item, dict):
            raise LocalListError("local_list_invalid_json")
        raw_id = item.get("id", item.get("agentId", item.get("agent_id")))
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise LocalListError("local_list_invalid_json")
        ids.add(raw_id.strip())
    return frozenset(ids)


def _drain_bounded(stream, limit: int, box: dict):
    total = 0
    chunks = []
    overflow = False
    try:
        while True:
            try:
                chunk = stream.read(_READ_CHUNK)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                overflow = True
                continue
            chunks.append(chunk)
    finally:
        box["data"] = b"".join(chunks)
        box["overflow"] = overflow


def list_local_agents(openclaw_bin: str, *, prefix=(), timeout_seconds: float = 60.0,
                      max_output_bytes: int = MAX_OUTPUT_BYTES) -> frozenset:
    """Run the fixed ``agents list --json`` argv and return local agent ids."""
    argv = build_local_list_argv(openclaw_bin, prefix)
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_FLEET_")}
    try:
        # Windows: hide the ``openclaw.cmd`` console (it flashes even
        # under pythonw/wscript); POSIX kwargs are empty (unchanged).
        proc = subprocess.Popen(
            argv,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            close_fds=True,
            **hidden_console_popen_kwargs(),
        )
    except OSError:
        raise LocalListError("local_list_spawn_failed") from None

    out_box: dict = {}
    err_box: dict = {}
    readers = [
        threading.Thread(target=_drain_bounded,
                         args=(proc.stdout, max_output_bytes, out_box), daemon=True),
        threading.Thread(target=_drain_bounded,
                         args=(proc.stderr, max_output_bytes, err_box), daemon=True),
    ]
    for t in readers:
        t.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
    finally:
        for t in readers:
            t.join(timeout=2.0)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    if timed_out:
        raise LocalListError("local_list_timeout")
    if out_box.get("overflow") or err_box.get("overflow"):
        raise LocalListError("local_list_output_too_large")
    if proc.returncode != 0:
        raise LocalListError("local_list_exit_nonzero")
    raw = out_box.get("data", b"") or b""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise LocalListError("local_list_invalid_json") from None
    try:
        data = json.loads(text) if text.strip() else None
    except (ValueError, RecursionError):
        raise LocalListError("local_list_invalid_json") from None
    return parse_local_agent_ids(data)


def compute_targets(agent_map, local_ids, active_card_ids) -> tuple[dict, list]:
    """Pure mapping/state calculation shared by periodic and --once modes.

    Returns ``(targets, missing_card_ids)`` where ``targets`` maps only
    explicitly mapped AgentCard ids to ``busy``/``online``/``offline``.
    Mapped agents present locally are ``busy`` while active, otherwise
    ``online`` (standby: the adapter is alive and the agent is idle but
    free to take work -- not node-offline or process death).  Mapped
    agents missing locally are calibrated ``offline``
    (only explicitly mapped cards; no auto-registration or display-name
    guessing).  Unmapped local agents are ignored.
    """
    targets = {}
    missing = []
    active = set(active_card_ids or ())
    for local_id, card_id in agent_map:
        if local_id not in local_ids:
            missing.append(card_id)
            targets[card_id] = "offline"
            continue
        targets[card_id] = "busy" if card_id in active else "online"
    return dict(sorted(targets.items())), sorted(missing)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Local session activity (metadata-only scan of per-agent session stores)
# ---------------------------------------------------------------------------

_LOCAL_SESSION_DB_NAME = "openclaw-agent.sqlite"
# Statuses meaning "the node is working right now".  These are the ONLY
# statuses allowed the long running window; the explicit status is
# positive evidence of execution, unlike None/empty (see below).
_LOCAL_SESSION_WORKING_STATUSES = frozenset(
    {"running", "active", "busy", "in_progress", "working"})
# Terminal statuses: the session is finished.  A terminal row lights
# a card only within the recent grace window
# (``status_session_recent_minutes``, default 10) -- short local tasks
# can go running->done between two 30s heartbeat scans, so observing
# only the terminal row is still evidence the agent just worked.
# Past the grace, and for last_interaction_at-only freshness, it does
# not light.  (Any other non-empty unknown status never lights; this
# set is documented for the common terminal spellings and for
# readability of the rule.)
_LOCAL_SESSION_TERMINAL_STATUSES = frozenset({
    "done", "failed", "killed", "timeout", "timed_out", "cancelled",
    "canceled", "error", "errored", "completed", "complete",
    "stopped", "aborted", "finished", "ended", "success", "succeeded",
})
# Session-key segments that mark scheduled/internal bookkeeping rather
# than ordinary agent work (OpenClaw keys look like
# ``agent:<id>:cron:<uuid>`` / ``agent:<id>:internal-session-effects:*``).
# Such rows are never a lighting source, whatever their status:
# a cron firing (or its bookkeeping touch) is not "the agent is busy".
# Fleet tasks are unaffected -- they light via the control-plane task
# ledger union, not via local sessions.
_LOCAL_SESSION_EXCLUDED_SEGMENTS = frozenset({"cron", "internal-session-effects"})


def _session_key_is_excluded(session_key) -> bool:
    """True for cron/internal-session-effects session keys.

    Keys are colon-delimited (``agent:<id>:<kind>[:<rest>]``); any
    segment equal to ``cron`` or ``internal-session-effects`` marks the
    session as scheduled bookkeeping.  Matching is segment-exact, so a
    normal session id merely containing the substring (``cronjob`` as a
    name segment) is not excluded.  Non-string keys are not excluded by
    this check (other rules still apply).
    """
    if not isinstance(session_key, str) or not session_key:
        return False
    return any(segment.strip().lower() in _LOCAL_SESSION_EXCLUDED_SEGMENTS
               for segment in session_key.split(":"))


def default_sessions_root() -> Path:
    """Default local session-store root: ``~/.openclaw/agents``."""
    return Path.home() / ".openclaw" / "agents"


def _session_activity_time(value):
    """Parse a ``session_nodes`` timestamp column to epoch seconds, or None.

    Real OpenClaw session stores use epoch MILLISECONDS integers (the
    2026-12-23 zxerp_v2 measurement: ``updated_at``/``last_interaction_at``
    are ints like ``1798030803286``); epoch seconds, ISO-8601 text, and
    fractional values are also accepted defensively.  Booleans, empty
    strings, unparseable text and non-positive values yield None -- a
    single bad column never poisons the other timestamps of the row.
    Magnitudes >= 10**12 are milliseconds; >= 10**15 microseconds.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
    else:
        return None
    if num != num or num in (float("inf"), float("-inf")) or num <= 0:
        return None
    magnitude = abs(num)
    if magnitude >= 1e15:
        return num / 1e6
    if magnitude >= 1e12:
        return num / 1e3
    return num


def scan_local_active_sessions(sessions_root, running_minutes: float = 120.0,
                               unknown_minutes: float = 2.0, *,
                               active_minutes: float | None = None,
                               recent_minutes: float = 10.0,
                               now_ts: float | None = None) -> frozenset:
    """Return local agent ids with a demonstrably active session.

    Scans ``<sessions_root>/<agent_id>/agent/openclaw-agent.sqlite`` for
    every agent subdirectory, opens each database READ-ONLY, and selects
    only metadata columns from ``session_nodes``
    (``session_key``/``status``/``updated_at``/``last_interaction_at``/
    ``last_activity_at``/``archived_at``): transcript/message/input
    content is never read.  Activity rule (truthfulness correction,
    2026-12-23 real-node audit -- the previous max-of-three-timestamps
    + terminal-grace rule lit finished and cron sessions): a
    non-archived, non-cron row lights its agent only when

    * explicit working status (running/active/busy/in_progress/working)
      AND the newest of ``updated_at``/``last_activity_at`` is within
      ``running_minutes`` (default 120) of now -- the explicit status is
      positive evidence, so a long execution that only touches
      ``updated_at`` occasionally still lights; or
    * None/empty status AND that same newest timestamp is within
      ``unknown_minutes`` (default 2) of now -- a status-less row is
      only weak evidence, so it must be freshly advancing; the short
      default (four 30s heartbeat cycles) keeps a genuinely active
      status-less chat lit while its ``updated_at`` advances every
      turn, and greys a merely-idle status-less row within minutes
      instead of falsely lighting it for two hours.

    ``last_interaction_at`` is deliberately NOT an activity timestamp
    here: the audit found a cron row whose ``last_interaction_at``
    refreshed while ``updated_at`` stayed 9 hours old.  Terminal
    statuses (done/failed/killed/...) light only within
    ``recent_minutes`` (default 10, must be > 0): short local tasks
    finish faster than the 30s heartbeat can observe ``running``, so
    a just-finished row is evidence the agent just worked, while a
    terminal row past the grace greys again.  Unknown non-empty
    statuses never light; cron/internal-session-effects keys never
    light.
    A missing root or DB is skipped; a per-agent SQLite error is logged
    by sanitized code and skips only that agent (never raises, never
    reads row contents).  ``active_minutes`` remains a legacy alias
    overriding ``running_minutes``.
    """
    if active_minutes is not None:
        running_minutes = active_minutes
    if running_minutes is None or float(running_minutes) <= 0:
        raise ValueError("session running minutes must be > 0")
    if unknown_minutes is None or float(unknown_minutes) <= 0:
        raise ValueError("session unknown-status minutes must be > 0")
    if recent_minutes is None or float(recent_minutes) <= 0:
        raise ValueError("session recent minutes must be > 0")
    running_window = float(running_minutes) * 60.0
    unknown_window = float(unknown_minutes) * 60.0
    recent_window = float(recent_minutes) * 60.0
    if now_ts is None:
        now_ts = time.time()
    root = Path(sessions_root)
    try:
        if not root.is_dir():
            return frozenset()
        agent_dirs = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        _log("status local_sessions_error code=local_sessions_root_unreadable")
        return frozenset()
    active_ids = set()
    for agent_dir in agent_dirs:
        agent_id = agent_dir.name
        db_path = agent_dir / "agent" / _LOCAL_SESSION_DB_NAME
        try:
            if not db_path.is_file():
                continue
        except OSError:
            continue
        conn = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            rows = conn.execute(
                "SELECT session_key, status, updated_at, last_interaction_at, "
                "last_activity_at, archived_at FROM session_nodes"
            ).fetchall()
        except sqlite3.Error:
            _log(f"status local_sessions_error agent={agent_id} "
                 f"code=local_session_db_unreadable")
            continue
        except Exception as e:
            _log(f"status local_sessions_error agent={agent_id} "
                 f"code=local_sessions_error type={type(e).__name__}")
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        for row in rows or ():
            try:
                _session_key, status, updated_at, last_interaction_at, \
                    last_activity_at, archived_at = row
            except (TypeError, ValueError):
                continue
            if archived_at is not None and not (
                    isinstance(archived_at, str) and not archived_at.strip()):
                continue  # archived sessions never light a card
            if _session_key_is_excluded(_session_key):
                continue  # cron/internal-session-effects: not agent work
            normalized = ""
            if status is not None:
                normalized = str(status).strip().lower()
            # Activity freshness uses updated_at/last_activity_at only.
            # last_interaction_at is excluded on purpose: cron
            # bookkeeping refreshes it without any work running.
            stamps = [ts for ts in (
                _session_activity_time(updated_at),
                _session_activity_time(last_activity_at),
            ) if ts is not None]
            if not stamps:
                continue
            age_seconds = now_ts - max(stamps)
            if normalized in _LOCAL_SESSION_WORKING_STATUSES:
                # Explicit working status: positive evidence, long window.
                if age_seconds <= running_window:
                    active_ids.add(agent_id)
                    break  # one active session is enough for this agent
            elif normalized in _LOCAL_SESSION_TERMINAL_STATUSES:
                # Terminal grace: short tasks finish between heartbeat
                # scans, so a just-finished row lights briefly only.
                if age_seconds <= recent_window:
                    active_ids.add(agent_id)
                    break
            elif not normalized:
                # None/empty status: weak evidence, short window only.
                if age_seconds <= unknown_window:
                    active_ids.add(agent_id)
                    break
            # Any other (unknown) non-empty status never lights.
    return frozenset(active_ids)


def make_local_session_activity_loader(sessions_root=None,
                                       running_minutes: float = 120.0,
                                       unknown_minutes: float = 2.0, *,
                                       active_minutes: float | None = None,
                                       recent_minutes: float = 10.0):
    """Build the production session-activity loader for ``StatusReporter``.

    The returned zero-arg callable scans the sessions root (default
    ``~/.openclaw/agents``) read-only and returns the set of local agent
    ids with a demonstrably active session (strict rule; see
    ``scan_local_active_sessions``).  ``sessions_root`` and the windows
    are captured at build time so tests can point the loader at a
    temporary tree.  All windows must be > 0.  ``active_minutes`` is a
    legacy alias overriding ``running_minutes``; ``recent_minutes``
    bounds the terminal-status grace (default 10).
    """
    if active_minutes is not None:
        running_minutes = active_minutes
    if running_minutes is None or float(running_minutes) <= 0:
        raise ValueError("session running minutes must be > 0")
    if unknown_minutes is None or float(unknown_minutes) <= 0:
        raise ValueError("session unknown-status minutes must be > 0")
    if recent_minutes is None or float(recent_minutes) <= 0:
        raise ValueError("session recent minutes must be > 0")
    root = Path(sessions_root) if sessions_root else default_sessions_root()
    running = float(running_minutes)
    unknown = float(unknown_minutes)
    recent = float(recent_minutes)

    def _loader():
        return scan_local_active_sessions(root, running, unknown,
                                          recent_minutes=recent)

    return _loader


def write_token_file_atomically(path, token: str) -> None:
    """Persist *token* to *path* via write-temp-then-rename (atomic replace).

    The temp file is created in the same directory with owner-only
    permissions (0600 on POSIX; on Windows the file is created with the
    default ACLs narrowed as far as the stdlib allows -- operators must
    still place it under a protected directory).  Content is exactly the
    token plus a trailing newline.  Errors propagate as OSError without
    the token value; callers log only sanitized codes.
    """
    if not isinstance(token, str) or not token:
        raise ValueError("token must be a non-empty string")
    target = Path(path)
    parent = target.parent
    tmp = parent / (target.name + ".tmp-" + str(os.getpid()))
    data = (token + "\n").encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if os.name != "nt":
            try:
                os.chmod(str(tmp), 0o600)
            except OSError:
                pass
        os.replace(str(tmp), str(target))
    except BaseException:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise
    if os.name != "nt":
        try:
            os.chmod(str(target), 0o600)
        except OSError:
            pass


class StatusReporter:
    def __init__(self, client, node_id: str, agent_map, *,
                 openclaw_bin: str = "", lister=None, openclaw_prefix=(),
                 interval_seconds: float = 30.0,
                 timeout_seconds: float = DEFAULT_LOCAL_LIST_TIMEOUT_SECONDS,
                 local_list_cache_seconds: float = DEFAULT_LOCAL_LIST_CACHE_SECONDS,
                 token_file: str = "",
                 token_refresh_seconds: float = 1800.0,
                 auth_backoff_base_seconds: float = AUTH_BACKOFF_BASE_SECONDS,
                 auth_backoff_max_seconds: float = AUTH_BACKOFF_MAX_SECONDS,
                 active_task_loader=None, session_activity_loader=None):
        self.client = client
        self.node_id = node_id
        self.agent_map = normalize_status_agent_map(agent_map)
        if not self.agent_map:
            raise ValueError("status reporter requires a non-empty explicit agent map")
        if interval_seconds <= 0:
            raise ValueError("status heartbeat interval must be > 0")
        if timeout_seconds <= 0:
            raise ValueError("status local-list timeout must be > 0")
        if local_list_cache_seconds < 0:
            raise ValueError("status local-list cache seconds must be >= 0")
        self.interval_seconds = float(interval_seconds)
        if token_refresh_seconds <= 0:
            raise ValueError("status token refresh interval must be > 0")
        if auth_backoff_base_seconds <= 0 or auth_backoff_max_seconds <= 0:
            raise ValueError("status auth backoff must be > 0")
        self._auth_backoff_base = float(auth_backoff_base_seconds)
        self._auth_backoff_max = float(auth_backoff_max_seconds)
        self._auth_backoff_attempts = 0
        self._auth_recovery_pending = False
        self._last_seen_token = None
        self.token_refresh_seconds = float(token_refresh_seconds)
        self.token_file = str(token_file or "")
        self._last_token_refresh = None
        if lister is None:
            _validate_openclaw_bin(openclaw_bin)
            self._openclaw_bin = str(openclaw_bin)
            self._openclaw_prefix = tuple(str(p) for p in (openclaw_prefix or ()))
            self._timeout_seconds = float(timeout_seconds)
            self._lister = self._list_from_cli
        else:
            self._openclaw_bin = ""
            self._openclaw_prefix = ()
            self._timeout_seconds = float(timeout_seconds)
            self._lister = lister
        self._local_list_cache_seconds = float(local_list_cache_seconds)
        # Bounded local-list cache: (monotonic_ts, frozenset) of the last
        # successful list, or None.  See _local_ids for the policy.
        self._local_list_cache = None
        self._local_list_lock = threading.Lock()
        self._mapped_cards = {card for _, card in self.agent_map}
        # Optional ledger active-task loader (callable returning a list of
        # task summaries with agent_id).  None keeps the legacy in-memory
        # only behaviour (existing direct-construction tests); production
        # wiring passes Client.get_active_tasks.  See sync_once.
        self._active_task_loader = active_task_loader
        # Optional local-session activity loader (callable returning a
        # set/iterable of local agent ids with a recently-active session;
        # production wiring passes make_local_session_activity_loader()).
        # None keeps the legacy behaviour (existing direct-construction
        # tests).  See _load_active_cards for the union/failure policy.
        self._session_activity_loader = session_activity_loader
        self._active_cards: set[str] = set()
        self._active_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._last_sync = None
        # Last successfully reported status per card (memory only).  A
        # card already reported ``offline`` is not re-PATCHed every
        # cycle; active ``busy`` and standby ``online`` cards are
        # re-reported each cycle to advance observed_at (status
        # freshness / adapter_last_seen).  Failures leave this
        # untouched so the next cycle retries.  Empty at startup =>
        # the first sync reports every mapped card once (restart
        # recalibration).
        self._last_reported: dict = {}
        self._auth_failed = False
        self.auth_error = None
        self._offline_sent = False

    # -- introspection ------------------------------------------------------
    @property
    def auth_failed(self) -> bool:
        return self._auth_failed

    @property
    def offline_sent(self) -> bool:
        return self._offline_sent

    def _list_from_cli(self):
        return list_local_agents(self._openclaw_bin, prefix=self._openclaw_prefix,
                                 timeout_seconds=self._timeout_seconds)

    def set_active_cards(self, card_ids):
        with self._active_lock:
            self._active_cards = set(card_ids)

    def active_cards(self) -> set:
        with self._active_lock:
            return set(self._active_cards)

    # -- lifecycle ----------------------------------------------------------
    def stop(self):
        self._stop_event.set()

    def maybe_sync(self):
        """Heartbeat only when the configured interval has elapsed (or never)."""
        if self._last_sync is not None:
            if time.monotonic() - self._last_sync < self.interval_seconds:
                return None
        return self.sync_once()

    # -- auth backoff / recovery ---------------------------------------------
    def _auth_backoff_seconds(self) -> float:
        delay = self._auth_backoff_base * (2 ** self._auth_backoff_attempts)
        return min(self._auth_backoff_max, delay)

    def _note_auth_failure(self, e, source: str) -> None:
        """Record an AuthError without stopping: log code only, arm backoff."""
        self._auth_failed = True
        self.auth_error = (e.status, e.code)
        self._auth_recovery_pending = True
        _log(f"status node={self.node_id} AUTH_FAILED source={source} "
             f"status={e.status} code={e.code} backoff={int(self._auth_backoff_seconds())}s retrying")

    def _note_auth_recovered(self) -> None:
        """Clear auth_failed after a post-401 success; redacted log only."""
        if not self._auth_recovery_pending:
            return
        self._auth_recovery_pending = False
        self._auth_failed = False
        self.auth_error = None
        self._auth_backoff_attempts = 0
        _log(f"status node={self.node_id} auth_recovered code=ok")

    def _reload_token_from_file(self) -> bool:
        """Re-read token_file (if configured) and adopt a changed token.

        Returns True when the client token was switched.  File contents
        are never logged; read failures log only a sanitized code."""
        if not self.token_file:
            return False
        try:
            raw = Path(self.token_file).read_text(encoding="utf-8")
        except OSError:
            _log(f"status node={self.node_id} token_file_unreadable code=token_file_unreadable")
            return False
        except Exception as e:
            _log(f"status node={self.node_id} token_file_unreadable type={type(e).__name__}")
            return False
        token = raw.strip()
        if not token or token == self._last_seen_token:
            return False
        try:
            self.client.set_token(token)
        except Exception as e:
            _log(f"status node={self.node_id} token_file_reload_failed type={type(e).__name__}")
            return False
        self._last_seen_token = token
        return True

    def _auth_retry_wait(self) -> bool:
        """Wait out the current auth backoff (interruptible by stop()).

        Returns True when the loop should continue retrying."""
        delay = self._auth_backoff_seconds()
        self._auth_backoff_attempts += 1
        return not self._stop_event.wait(delay)

    def run_forever(self, initial_sync: bool = True, refresh_on_start: bool = True):
        """Periodic loop; exits on stop().  AuthError enters backoff retry
        (re-reading the token file each attempt) instead of exiting, so a
        node that slept past its credential expiry recovers in place once
        the token file is renewed.  Best-effort offline is sent on a normal
        stop (not while auth_failed).

        When a token_file is configured, credential refresh runs here (and
        only here -- never in --once / sync_once): once at startup, then
        every token_refresh_seconds.  ``refresh_on_start=False`` is for
        callers (NodeAdapter) that already refreshed before their own
        initial sync and start this loop as a background thread.  The
        refresh cadence is driven by the same wait loop, using a shorter
        tick when it is configured below the heartbeat interval so refresh
        timing stays accurate."""
        try:
            if self.token_file and refresh_on_start:
                while not self._stop_event.is_set() and not self._refresh_credential():
                    if self._auth_failed:
                        if not self._auth_retry_wait():
                            break
                        self._reload_token_from_file()
                    else:
                        break
            if initial_sync and not self._stop_event.is_set():
                while not self._stop_event.is_set():
                    try:
                        self.sync_once()
                        break
                    except AuthError:
                        if not self._auth_retry_wait():
                            break
                        self._reload_token_from_file()
            while not self._stop_event.is_set():
                wait_s = self.interval_seconds
                if self.token_file:
                    wait_s = min(wait_s, self.token_refresh_seconds)
                if self._stop_event.wait(wait_s):
                    break
                if self.token_file:
                    self._maybe_refresh_credential()
                if self._stop_event.is_set():
                    break
                # Heartbeat cadence is unchanged: sync only once the normal
                # interval has elapsed since the last sync.
                if (self._last_sync is None
                        or time.monotonic() - self._last_sync >= self.interval_seconds):
                    try:
                        self.sync_once()
                    except AuthError:
                        if not self._auth_retry_wait():
                            break
                        self._reload_token_from_file()
        finally:
            if not self._auth_failed:
                self.report_offline_best_effort()

    # -- credential self-refresh -------------------------------------------
    def refresh_credential_now(self) -> bool:
        """Public one-shot refresh (used by NodeAdapter before its initial
        sync).  Same policy as _refresh_credential; AuthError is recorded
        (auth_failed) and reported as False rather than propagated, so the
        caller's background heartbeat loop owns the backoff/retry."""
        if not self.token_file:
            return False
        return self._refresh_credential()

    def _maybe_refresh_credential(self) -> bool:
        if self._last_token_refresh is not None:
            if time.monotonic() - self._last_token_refresh < self.token_refresh_seconds:
                return False
        return self._refresh_credential()

    def _refresh_credential(self) -> bool:
        """Refresh the node credential once.  Returns True on success.

        Transient failures (network/5xx/other ControlPlaneError) log only
        the machine code and keep the old token in use.  AuthError marks
        auth_failed, logs status/code, and returns False (no raise): the
        periodic loop retries with backoff, re-reading the token file.
        On success the new token is written atomically to token_file and
        pushed into the client; the old credential is NOT revoked by the
        control plane (it expires naturally).  Token values are never
        logged here."""
        try:
            resp = self.client.refresh_credential(CREDENTIAL_REFRESH_TTL_SECONDS)
        except AuthError as e:
            self._note_auth_failure(e, "refresh")
            self._last_token_refresh = time.monotonic()
            return False
        except TransientError as e:
            _log(f"status node={self.node_id} token_refresh_transient code={e.code}")
            self._last_token_refresh = time.monotonic()
            return False
        except ControlPlaneError as e:
            _log(f"status node={self.node_id} token_refresh_rejected "
                 f"status={e.status} code={e.code}")
            self._last_token_refresh = time.monotonic()
            return False
        except Exception as e:
            _log(f"status node={self.node_id} token_refresh_error type={type(e).__name__}")
            self._last_token_refresh = time.monotonic()
            return False
        new_token = resp.get("token") if isinstance(resp, dict) else None
        if not isinstance(new_token, str) or not new_token:
            _log(f"status node={self.node_id} token_refresh_rejected code=invalid_refresh_response")
            self._last_token_refresh = time.monotonic()
            return False
        try:
            write_token_file_atomically(self.token_file, new_token)
        except OSError:
            _log(f"status node={self.node_id} token_refresh_rejected code=token_file_write_failed")
            self._last_token_refresh = time.monotonic()
            return False
        except Exception as e:
            _log(f"status node={self.node_id} token_refresh_error type={type(e).__name__}")
            self._last_token_refresh = time.monotonic()
            return False
        try:
            self.client.set_token(new_token)
        except Exception as e:
            _log(f"status node={self.node_id} token_refresh_error type={type(e).__name__}")
            self._last_token_refresh = time.monotonic()
            return False
        self._last_seen_token = new_token
        self._last_token_refresh = time.monotonic()
        self._note_auth_recovered()
        _log(f"status node={self.node_id} token_refreshed expires_at={resp.get('expires_at', '')}")
        return True

    # -- state transitions --------------------------------------------------
    def task_started(self, card_id: str):
        if card_id not in self._mapped_cards:
            return None
        with self._active_lock:
            self._active_cards.add(card_id)
        return self.sync_once()

    def task_finished(self, card_id: str):
        if card_id not in self._mapped_cards:
            return None
        with self._active_lock:
            self._active_cards.discard(card_id)
        return self.sync_once()

    # -- heartbeat ----------------------------------------------------------
    def _local_ids(self):
        """Local agent ids, with a bounded cache (see module docstring).

        Fresh cache (< ``local_list_cache_seconds`` old; 0 disables the
        cache) is served without running the slow CLI.  On expiry the
        lister is retried: success refreshes the cache; failure serves
        the cached list while its age is <= 3x the cache TTL (logged as
        ``local_list_stale_cache`` with the sanitized failure code) and
        fails closed (None) beyond that or when no cache exists yet
        (cold start).  Ages use the monotonic clock, so wall-clock
        jumps cannot extend the bound.  The lock also serializes the
        slow CLI call so concurrent syncs cannot stampede it.
        """
        ttl = self._local_list_cache_seconds
        with self._local_list_lock:
            cached = self._local_list_cache
            now = time.monotonic()
            if ttl > 0 and cached is not None and now - cached[0] < ttl:
                return cached[1]
            try:
                fresh = frozenset(self._lister())
            except LocalListError as e:
                code = e.code
            except Exception as e:  # defensive: never echo exception text
                code = "local_list_error"
                _log(f"status node={self.node_id} local_list_failed code={code} "
                     f"type={type(e).__name__}")
                return self._stale_local_ids(code, now, ttl)
            else:
                if ttl > 0:
                    self._local_list_cache = (now, fresh)
                return fresh
            _log(f"status node={self.node_id} local_list_failed code={code}")
            return self._stale_local_ids(code, now, ttl)

    def _stale_local_ids(self, code, now, ttl):
        cached = self._local_list_cache
        if ttl > 0 and cached is not None and now - cached[0] <= ttl * _LOCAL_LIST_STALE_FACTOR:
            _log(f"status node={self.node_id} local_list_stale_cache code={code} "
                 f"age={int(now - cached[0])}s")
            return cached[1]
        return None

    def _load_active_from_ledger(self):
        """Union the in-memory active set with ledger-active mapped cards.

        Returns the merged active-card set, or None when the loader failed
        (transient/rejected/malformed): the caller must skip the whole
        sync and keep the last reported states -- never grey a busy agent
        on an unreadable ledger.  AuthError propagates (the caller stops,
        as for heartbeat PATCH failures).  Malformed entries fail closed
        the same way: any non-dict entry, or an entry whose agent_id is
        neither a string nor None, skips the sync.  Entries naming
        unmapped agents (or no agent) are ignored.
        """
        active = self.active_cards()
        if self._active_task_loader is None:
            return active
        try:
            tasks = self._active_task_loader()
        except AuthError:
            raise
        except TransientError as e:
            _log(f"status node={self.node_id} active_tasks_transient code={e.code}")
            return None
        except ControlPlaneError as e:
            _log(f"status node={self.node_id} active_tasks_rejected "
                 f"status={e.status} code={e.code}")
            return None
        except Exception as e:
            _log(f"status node={self.node_id} active_tasks_error "
                 f"type={type(e).__name__}")
            return None
        if not isinstance(tasks, list):
            _log(f"status node={self.node_id} active_tasks_rejected "
                 f"code=invalid_active_tasks_response")
            return None
        for entry in tasks:
            if not isinstance(entry, dict):
                _log(f"status node={self.node_id} active_tasks_rejected "
                     f"code=invalid_active_tasks_response")
                return None
            agent_id = entry.get("agent_id")
            if agent_id is None:
                continue  # generic task naming no agent lights nothing
            if not isinstance(agent_id, str):
                _log(f"status node={self.node_id} active_tasks_rejected "
                     f"code=invalid_active_tasks_response")
                return None
            if agent_id in self._mapped_cards:
                active.add(agent_id)
        return active

    def _load_active_cards(self):
        """Merged active-card set: memory ∪ ledger ∪ local sessions.

        Returns None when either external loader fails (transient/
        rejected/malformed): the caller skips the whole sync and keeps
        the last reported states -- never grey possibly-busy work on
        unreadable data.  AuthError from the ledger loader propagates
        (the caller stops, as for heartbeat PATCH failures); an
        AuthError raised by a session loader is treated the same way.
        Local-session agent ids light only cards in this node's
        explicit mapping (local id -> card id); unmapped or non-string
        ids are ignored, and a malformed (non-iterable / non-string-item)
        session-loader result fails closed like a ledger failure.
        """
        active = self._load_active_from_ledger()
        if active is None:
            return None
        if self._session_activity_loader is None:
            return active
        try:
            local_ids = self._session_activity_loader()
        except AuthError:
            raise
        except TransientError as e:
            _log(f"status node={self.node_id} local_sessions_transient code={e.code}")
            return None
        except ControlPlaneError as e:
            _log(f"status node={self.node_id} local_sessions_rejected "
                 f"status={e.status} code={e.code}")
            return None
        except Exception as e:
            _log(f"status node={self.node_id} local_sessions_error "
                 f"type={type(e).__name__}")
            return None
        if isinstance(local_ids, (str, bytes)) or local_ids is None:
            _log(f"status node={self.node_id} local_sessions_rejected "
                 f"code=invalid_local_sessions_response")
            return None
        try:
            local_list = list(local_ids)
        except TypeError:
            _log(f"status node={self.node_id} local_sessions_rejected "
                 f"code=invalid_local_sessions_response")
            return None
        for item in local_list:
            if not isinstance(item, str):
                _log(f"status node={self.node_id} local_sessions_rejected "
                     f"code=invalid_local_sessions_response")
                return None
        local_to_card = dict(self.agent_map)
        for local_id in local_list:
            card_id = local_to_card.get(local_id)
            if card_id is not None:
                active.add(card_id)
        return active

    def sync_once(self) -> dict:
        """Report mapped cards per busy / (standby)online / offline semantics.

        First sync (empty last-reported memory): every mapped card is
        reported once (active -> ``busy``, idle-present -> ``online``
        standby, missing -> ``offline``).  Later cycles re-report
        active cards as ``busy`` and idle-present cards as ``online``
        every time (advancing observed_at / keeping
        status_observed_at fresh so an idle node is never misjudged
        adapter_stale) but skip cards whose last successfully reported
        status is already ``offline`` -- they are reported again only
        on the online/busy -> offline transition (becoming locally
        missing) or the first sync.  task_finished reports the
        busy -> online (standby) transition immediately via this path.
        With loaders configured, the active set is the union of the
        in-memory set, the ledger-active mapped cards and locally
        active session agents (mapped to this node's cards); a loader
        failure skips the sync entirely (returns ``failed`` with a
        sanitized code, last reported states untouched) except
        AuthError, which records auth_failed, arms backoff, and
        propagates (run_forever retries; --once exits non-zero)."""
        with self._sync_lock:
            try:
                active = self._load_active_cards()
            except AuthError as e:
                self._note_auth_failure(e, "active_loaders")
                raise
            if active is None:
                # Loader data unreadable: do not grey possibly-busy work.
                # Skip this cycle entirely; next cycle retries.
                self._last_sync = time.monotonic()
                return {"reported": [], "missing": [], "failed": [
                    {"code": "active_loaders_unavailable"}]}
            local_ids = self._local_ids()
            if local_ids is None:
                return {"reported": [], "missing": [], "failed": [
                    {"code": "local_list_failed"}]}
            self._note_auth_recovered()
            targets, missing = compute_targets(self.agent_map, local_ids, active)
            reported = []
            failed = []
            for card_id, status in targets.items():
                if self._should_report(card_id, status):
                    observed_at = _now_iso()
                    try:
                        self.client.patch_agent_status(card_id, status, observed_at)
                        self._last_reported[card_id] = status
                        reported.append({"agent_id": card_id, "status": status})
                    except AuthError as e:
                        self._note_auth_failure(e, f"agent={card_id}")
                        raise
                    except TransientError as e:
                        _log(f"status node={self.node_id} heartbeat_transient agent={card_id} code={e.code}")
                        failed.append({"agent_id": card_id, "code": e.code})
                    except ControlPlaneError as e:
                        _log(f"status node={self.node_id} heartbeat_rejected agent={card_id} "
                             f"status={e.status} code={e.code}")
                        failed.append({"agent_id": card_id, "code": e.code})
                    except Exception as e:
                        _log(f"status node={self.node_id} heartbeat_error agent={card_id} "
                             f"type={type(e).__name__}")
                        failed.append({"agent_id": card_id, "code": "heartbeat_error"})
            self._last_sync = time.monotonic()
            return {"reported": reported, "missing": missing, "failed": failed}

    def _should_report(self, card_id: str, status: str) -> bool:
        """De-duplication rule: busy/online always; offline only on change."""
        if status in ("busy", "online"):
            # Repeat every cycle to advance observed_at: busy while
            # executing, online (standby) while idle-but-present, so
            # status_observed_at / adapter_last_seen stay fresh.
            return True
        # offline: report only if not already successfully offline
        # (first sync, or online/busy -> offline transition, e.g. the
        # agent became locally missing).
        return self._last_reported.get(card_id) != "offline"

    def report_offline_best_effort(self):
        """Best-effort offline for every mapped card on normal stop.

        Deliberately PATCHes all mapped cards ``offline`` (via
        compute_targets with an empty active set), even silent ones
        already reported offline -- a normal stop is the one place
        where re-asserting grey for all mapped cards is wanted.
        Successes update the last-reported memory.  Never raises."""
        if self._auth_failed or self._offline_sent:
            return
        with self._sync_lock:
            local_ids = self._local_ids()
            if local_ids is None:
                return
            targets, _ = compute_targets(self.agent_map, local_ids, set())
            for card_id in targets:
                observed_at = _now_iso()
                try:
                    self.client.patch_agent_status(card_id, "offline", observed_at)
                    self._last_reported[card_id] = "offline"
                except AuthError as e:
                    self._note_auth_failure(e, f"agent={card_id} offline")
                    return
                except TransientError as e:
                    _log(f"status node={self.node_id} offline_transient agent={card_id} code={e.code}")
                except ControlPlaneError as e:
                    _log(f"status node={self.node_id} offline_rejected agent={card_id} "
                         f"status={e.status} code={e.code}")
                except Exception as e:
                    _log(f"status node={self.node_id} offline_error agent={card_id} "
                         f"type={type(e).__name__}")
            self._offline_sent = True


def _build_from_env():
    from .client import Client
    from .config import AdapterConfig

    cfg = AdapterConfig.from_env()
    if not cfg.status_enabled:
        raise RuntimeError("status reporting is not enabled "
                           "(set AGENT_FLEET_STATUS_ENABLED=1 and AGENT_FLEET_STATUS_AGENT_MAP)")
    client = Client(cfg.control_url, cfg.node_token, cfg.request_timeout_seconds)
    return cfg, StatusReporter(
        client, cfg.node_id, cfg.status_agent_map,
        openclaw_bin=cfg.status_openclaw_bin,
        openclaw_prefix=cfg.status_openclaw_prefix,
        interval_seconds=cfg.status_interval_seconds,
        # The local ``agents list`` CLI is slow on real nodes (~33s
        # measured) and is NOT bounded by the control-plane request
        # timeout; its own 60s timeout + 5-minute cache live in config.
        timeout_seconds=cfg.status_local_list_timeout_seconds,
        local_list_cache_seconds=cfg.status_local_list_cache_seconds,
        token_file=cfg.node_token_file,
        token_refresh_seconds=cfg.status_token_refresh_seconds,
        # Standalone reporter runs no NodeAdapter (in-memory active set
        # stays empty), so light cards from the control-plane ledger
        # and from locally active sessions (independently working nodes
        # light even without an Agent Fleet task; ADR-0006).
        active_task_loader=client.get_active_tasks,
        session_activity_loader=make_local_session_activity_loader(
            cfg.status_sessions_root,
            cfg.status_session_running_minutes,
            cfg.status_session_unknown_minutes,
            recent_minutes=cfg.status_session_recent_minutes),
    )


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args != ["--once"]:
        _log("usage: python -m agent_fleet_adapter.status_reporter [--once]")
        return 2
    try:
        cfg, reporter = _build_from_env()
    except Exception as e:
        _log(f"status reporter configuration error type={type(e).__name__} detail={str(e)[:200]}")
        return 2
    if "--once" in args:
        try:
            summary = reporter.sync_once()
        except AuthError:
            return 2
        if summary.get("failed"):
            return 1
        return 0
    try:
        reporter.run_forever()
    except KeyboardInterrupt:
        reporter.stop()
        reporter.report_offline_best_effort()
    # Periodic mode never exits on auth_failed alone (the loop backs off
    # and retries after a token-file renewal); this comment stays for the
    # --once path above, which still exits non-zero on AuthError.
    if reporter.auth_failed:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
