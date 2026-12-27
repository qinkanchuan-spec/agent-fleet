"""Experimental OpenClaw Gateway-backed executor (explicit opt-in only).

Security posture / hard rules
------------------------------
* Disabled by default.  ``build_executor_from_env()`` returns
  ``DemoNoopExecutor`` unless ``AGENT_FLEET_EXECUTOR=openclaw_gateway``.
* The CLI is invoked only as an argv array via ``subprocess.Popen`` with
  ``shell=False`` using an explicitly configured *absolute* executable
  path.  No PATH search, no shell joining, no ``--local``, no
  ``--deliver`` and no channel flags are ever emitted.  The argument list
  is a fixed allow-list; nothing in a task can inject agent/session/
  command parameters (agent ids are whitelist-validated server-side
  fields, and every task gets its own deterministic non-main session).
* AgentCard -> local agent mapping is explicit operator config
  (``AGENT_FLEET_GATEWAY_AGENT_MAP_JSON`` / ``gateway_agent_map=``,
  a JSON object AgentCard id -> local OpenClaw agent id; card ids and
  local ids routinely differ, e.g. ``nodea-main`` -> local ``main``).
  When configured, ONLY a mapped card runs (unmapped fails closed with
  ``gateway_agent_unmapped``; ``pinned``/``default`` name a card and
  cannot bypass the map); when unconfigured, the resolved id is used
  as the local id but local ``main`` is refused.  The map is operator
  config only -- task input can never supply or override it.  The
  per-task session key is built from the mapped LOCAL id (the OpenClaw
  CLI rejects a session-key agent segment differing from ``--agent``);
  ``result_ref``/audit keep the AgentCard id.
* Optional operator prefix ``AGENT_FLEET_OPENCLAW_PREFIX_JSON`` (JSON
  string array, default empty): the argv becomes
  ``[bin] + prefix + ["agent", ...]``.  This supports hosts whose
  ``openclaw.cmd`` shim is broken, e.g. ``node.exe`` +
  ``[.../openclaw/openclaw.mjs]`` (Hub).  The prefix is validated
  strictly (string array, 1..8 non-empty elements, length/NUL limits),
  set only by the operator, never from task input, and never logged.
* ``task.input`` is serialised as structured JSON and fed to the CLI on
  stdin only (``--message-file -``); it is never written to disk by this
  module and never interpolated into argv.
* Gateway credentials are those of the local OpenClaw CLI/Gateway host,
  managed by OpenClaw's own mechanisms.  This project never reads,
  passes, stores or logs any Gateway/token credential; fleet env vars
  (including the node token) are stripped from the child environment.
* stdout/stderr are drained with hard byte caps (no unbounded
  ``communicate()`` buffering).  Raw CLI output is never echoed into
  outcomes, checkpoints, errors or logs; only a digest-derived
  ``result_ref`` and a controlled summary are produced.
* Cancellation sends SIGTERM to the CLI (which forwards ``chat.abort``
  for an accepted run) and waits a bounded grace period.  ``stopped``
  is claimed only if the process exits within that grace period; if
  SIGKILL is needed -- or the process cannot be confirmed stopped --
  the outcome is a non-retryable ``gateway_cancel_unconfirmed``
  failure, never a forged stop confirmation.

Delivery semantics (honest limits)
----------------------------------
This executor reuses the adapter's durable outcome persistence, so a
restart resumes from the saved outcome instead of re-running.  That is
still **at-least-once**: if the CLI/Gateway accepted a run and the
transport was then lost (or the CLI was SIGKILLed), the Gateway-side
work may continue and its result may land in the session even though
this process reports failure.  Business effects performed by the
Gateway agent must therefore be idempotent.  Nothing here claims
exactly-once execution.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Mapping

from .executor import DemoNoopExecutor, ExecutionOutcome, Executor
from ._win_hidden import hidden_console_popen_kwargs

# ADR-0010 动态决策：控制面在 task input 写入受控保留字段；适配器仅在
# 给 Gateway 的消息文本末尾追加固定后缀，并解析最终文本中的标记行。
FLEET_DECISION_KEY = "_fleet_decision"
_FLEET_DECISION_VALUE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_FLEET_DECISION_LINE_RE = re.compile(r"FLEET_DECISION:\s*([A-Za-z0-9_]+)\s*$", re.MULTILINE)


def _fleet_decision_decl(task_input) -> dict | None:
    """校验 task input 中的 _fleet_decision；合法返回 {key?, allowed}，
    非法/缺失返回 None（按普通任务执行，不注入后缀）。"""
    if not isinstance(task_input, dict):
        return None
    decl = task_input.get(FLEET_DECISION_KEY)
    if not isinstance(decl, dict) or set(decl) - {"key", "allowed"}:
        return None
    allowed = decl.get("allowed")
    if (not isinstance(allowed, list) or not (1 <= len(allowed) <= 8)
            or any(not isinstance(v, str) or not _FLEET_DECISION_VALUE_RE.match(v) for v in allowed)):
        return None
    key = decl.get("key")
    if key is not None and (not isinstance(key, str) or not (1 <= len(key) <= 32)):
        return None
    out = {"allowed": list(allowed)}
    if key:
        out["key"] = key
    return out


def fleet_decision_suffix(decl: dict) -> str:
    """追加到 Gateway 消息文本末尾的受控后缀（allowed 已校验）。"""
    return ("\n[fleet] 完成后最后一行输出 FLEET_DECISION: <value>，可选："
            + "|".join(decl["allowed"]))


def parse_fleet_decision(text: str, allowed) -> str | None:
    """从 CLI 最终文本解析最后一条 FLEET_DECISION: <value>。
    值不在 allowed 内返回 None（忽略，不伪造）；无标记返回 None。"""
    if not isinstance(text, str) or not text:
        return None
    allowed_set = set(allowed or ())
    found = None
    for m in _FLEET_DECISION_LINE_RE.finditer(text):
        found = m.group(1)
    if found is not None and found in allowed_set:
        return found
    return None

__all__ = [
    "OpenClawGatewayExecutor",
    "build_executor_from_env",
    "executor_from_env",
    "build_session_key",
    "parse_openclaw_prefix",
    "parse_gateway_agent_map",
    "GATEWAY_AGENT_MAP_ENV",
    "FLEET_DECISION_KEY",
    "fleet_decision_suffix",
    "parse_fleet_decision",
]

# Optional argv prefix between the configured executable and the fixed
# ``agent ...`` allow-list.  This exists for hosts whose ``openclaw.cmd``
# shim is broken but whose real entry point is a JS file, e.g.::
#
#     AGENT_FLEET_OPENCLAW_BIN=C:\\openclaw-2\\runtime\\node\\node.exe
#     AGENT_FLEET_OPENCLAW_PREFIX_JSON=["C:\\openclaw-2\\npm-global\\node_modules\\openclaw\\openclaw.mjs"]
#
# giving ``[node.exe, openclaw.mjs, "agent", ...]``.  Empty/unset means
# no prefix (plain ``[bin, "agent", ...]``); any other shape fails
# closed at construction time.  Prefix elements are operator config,
# never task input, and are never logged or repr'd here.
OPENCLAW_PREFIX_ENV = "AGENT_FLEET_OPENCLAW_PREFIX_JSON"
OPENCLAW_PREFIX_MAX_ELEMENTS = 8
OPENCLAW_PREFIX_MAX_ELEMENT_CHARS = 1024
OPENCLAW_PREFIX_MAX_TOTAL_CHARS = 8192


def parse_openclaw_prefix(raw) -> tuple:
    """Validate ``AGENT_FLEET_OPENCLAW_PREFIX_JSON`` (JSON string array).

    Unset/empty returns ``()`` (plain ``bin + agent`` behavior).  Any
    other value must be a JSON array of 1..8 non-empty strings, each
    <=1024 chars, total <=8192 chars, with no NUL/CR/LF.  Raises
    ValueError with a sanitized message (never echoes the raw value)
    on any violation -- callers must fail closed, never fall back.
    """
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple)):
        seq = list(raw)
    else:
        text = str(raw).strip()
        if not text:
            return ()
        if len(text) > OPENCLAW_PREFIX_MAX_TOTAL_CHARS:
            raise ValueError("openclaw prefix JSON is too large")
        try:
            seq = json.loads(text)
        except (ValueError, TypeError):
            raise ValueError("openclaw prefix must be a JSON string array") from None
    if not isinstance(seq, list):
        raise ValueError("openclaw prefix must be a JSON string array")
    if len(seq) == 0:
        return ()
    if len(seq) > OPENCLAW_PREFIX_MAX_ELEMENTS:
        raise ValueError("openclaw prefix has too many elements")
    for item in seq:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("openclaw prefix elements must be non-empty strings")
        if len(item) > OPENCLAW_PREFIX_MAX_ELEMENT_CHARS:
            raise ValueError("openclaw prefix element is too long")
        if any(ch in item for ch in ("\x00", "\r", "\n")):
            raise ValueError("openclaw prefix element contains forbidden characters")
    return tuple(seq)

# Same agent-id shape the control plane enforces (store.AGENT_ID_RE).
_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,127}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_FORBIDDEN_SESSION_PARTS = {"main", "global", "unknown"}

# Explicit AgentCard -> local OpenClaw agent mapping.  Control-plane
# AgentCard ids and node-local agent ids routinely differ (e.g. the
# Chuan/Tang/Jingyun "main" cards are local ``main``; other cards are
# ``<node>-<local>``).  The executor must NEVER silently treat the
# local ``main`` -- or any guessed local name -- as the target: when a
# map is configured, every task's AgentCard id resolves ONLY through
# it (fail closed when unmapped); when no map is configured, the
# legacy resolved agent id is used as the local id except that a local
# ``main`` is still refused (it may be used only via an explicit map
# entry).  Session keys use the resolved LOCAL id (the CLI requires the
# session-key agent segment to match ``--agent``), while result_refs keep
# the AgentCard id; per-task isolation is preserved via the task-id segment.
GATEWAY_AGENT_MAP_ENV = "AGENT_FLEET_GATEWAY_AGENT_MAP_JSON"
_GATEWAY_AGENT_MAP_MAX_CHARS = 65536
_GATEWAY_AGENT_MAP_MAX_ENTRIES = 1024


def parse_gateway_agent_map(raw) -> tuple:
    """Validate ``AGENT_FLEET_GATEWAY_AGENT_MAP_JSON`` -> sorted pairs.

    Accepts None/empty (-> ``()``, no map configured) or a JSON object
    mapping AgentCard id -> local OpenClaw agent id.  Strict rules,
    every violation raises ValueError (sanitized, never echoes input):

    * must be a JSON object with 1..1024 entries, <=64Ki chars;
    * keys (AgentCard ids) and values (local ids) must be strings in
      ``[a-z0-9][a-z0-9._-]{2,127}`` -- note the local id ``main`` IS
      allowed here, because an explicit map entry is exactly how an
      operator authorizes a card to run on local ``main``;
    * no duplicate values that would make two cards share one local
      agent silently is NOT enforced (fan-in is an operator choice),
      but keys are unique by JSON-object construction;
    * a value of ``global``/``unknown`` is refused (reserved names).

    The map comes only from operator config/env/CLI -- never from task
    input; ``execute()`` reads no mapping fields from the task.
    """
    if raw is None:
        return ()
    if isinstance(raw, Mapping):
        data = dict(raw)
    else:
        text = str(raw).strip()
        if not text:
            return ()
        if len(text) > _GATEWAY_AGENT_MAP_MAX_CHARS:
            raise ValueError("gateway agent map JSON is too large")
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            raise ValueError("gateway agent map must be a JSON object") from None
    if not isinstance(data, dict) or not data:
        raise ValueError("gateway agent map must be a non-empty JSON object")
    if len(data) > _GATEWAY_AGENT_MAP_MAX_ENTRIES:
        raise ValueError("gateway agent map has too many entries")
    pairs = []
    for card_id, local_id in data.items():
        if not isinstance(card_id, str) or not _AGENT_ID_RE.match(card_id):
            raise ValueError("gateway agent map keys must be valid AgentCard ids")
        if card_id in _FORBIDDEN_SESSION_PARTS:
            raise ValueError("gateway agent map key is a reserved AgentCard id")
        if not isinstance(local_id, str) or not _AGENT_ID_RE.match(local_id):
            raise ValueError("gateway agent map values must be valid local agent ids")
        if local_id in ("global", "unknown"):
            raise ValueError("gateway agent map value is a reserved local agent id")
        pairs.append((card_id, local_id))
    return tuple(sorted(pairs))

MAX_INPUT_BYTES = 1024 * 1024          # 1 MiB hard cap for task.input JSON
_MAX_STDOUT_BYTES_CAP = 8 * 1024 * 1024
_MAX_STDERR_BYTES_CAP = 1024 * 1024
_MAX_SESSION_KEY_LEN = 256
_READ_CHUNK = 8192


def _failed(code: str, message: str, checkpoints=((1, "gateway executor: failed"),)) -> ExecutionOutcome:
    return ExecutionOutcome(
        ok=False,
        checkpoints=checkpoints,
        error={"code": code, "message": message, "retryable": False},
    )


def build_session_key(agent_id: str, task_id: str) -> str:
    """Deterministic per-task session key: ``agent:<id>:fleet-<task>``.

    ``agent_id`` here must be the LOCAL OpenClaw agent id passed to
    ``--agent`` (the CLI rejects a mismatched AgentCard id).
    Length-bounded (long task ids are shortened with a digest suffix,
    """
    suffix = f"fleet-{task_id}"
    key = f"agent:{agent_id}:{suffix}"
    if len(key) > _MAX_SESSION_KEY_LEN:
        digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]
        suffix = f"fleet-{task_id[:64]}-{digest}"
        key = f"agent:{agent_id}:{suffix}"
    return key


class OpenClawGatewayExecutor(Executor):
    """Run one task per invocation of the local ``openclaw agent`` CLI.

    This is a security PoC surface: it is only constructed when the
    operator explicitly opts in via ``AGENT_FLEET_EXECUTOR``.  See the
    module docstring for the full safety and delivery-semantics notes.
    """

    name = "openclaw-gateway"

    def __init__(
        self,
        openclaw_bin: str,
        *,
        timeout_seconds: int = 120,
        cancel_grace_seconds: float = 5.0,
        max_stdout_bytes: int = 1024 * 1024,
        max_stderr_bytes: int = 256 * 1024,
        max_input_bytes: int = MAX_INPUT_BYTES,
        poll_interval_seconds: float = 0.2,
        default_agent_id: str = "",
        pinned_agent_id: str = "",
        openclaw_prefix=None,
        gateway_agent_map=None,
    ):
        # --- executable: explicit absolute path only, no PATH search ---
        if not openclaw_bin or not isinstance(openclaw_bin, str):
            raise ValueError("openclaw executable path is required (explicit opt-in)")
        p = Path(openclaw_bin)
        if not p.is_absolute():
            raise ValueError("openclaw executable path must be absolute (PATH search is forbidden)")
        if not p.is_file():
            raise ValueError("openclaw executable path does not name a regular file")
        if not os.access(p, os.X_OK):
            raise ValueError("openclaw executable path is not executable")
        # --- timeouts / caps ---
        if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool):
            raise ValueError("gateway timeout must be a positive number of seconds")
        if timeout_seconds <= 0:
            raise ValueError("gateway timeout must be > 0")
        if cancel_grace_seconds <= 0 or cancel_grace_seconds > 300:
            raise ValueError("gateway cancel grace must be in (0, 300] seconds")
        if not (0 < int(max_stdout_bytes) <= _MAX_STDOUT_BYTES_CAP):
            raise ValueError("gateway max stdout bytes out of allowed range")
        if not (0 < int(max_stderr_bytes) <= _MAX_STDERR_BYTES_CAP):
            raise ValueError("gateway max stderr bytes out of allowed range")
        if not (0 < int(max_input_bytes) <= MAX_INPUT_BYTES):
            raise ValueError("gateway max input bytes out of allowed range")
        if poll_interval_seconds <= 0 or poll_interval_seconds > 10:
            raise ValueError("gateway poll interval must be in (0, 10] seconds")
        for label, aid in (("default_agent_id", default_agent_id), ("pinned_agent_id", pinned_agent_id)):
            if aid and (not _AGENT_ID_RE.match(aid) or aid in _FORBIDDEN_SESSION_PARTS):
                raise ValueError(f"invalid {label}")
        if poll_interval_seconds <= 0:
            raise ValueError("gateway poll interval must be > 0")
        # --- explicit AgentCard -> local agent map (operator config only) ---
        # Validated strictly; stored privately, never repr'd or logged.
        # When non-empty, EVERY task resolves its local --agent through
        # this map (pinned/default describe the resolved AgentCard id
        # and cannot bypass it).  When empty, legacy behaviour applies
        # with one hardening: a resolved local ``main`` is refused
        # unless an explicit map entry authorized it.
        self._gateway_agent_map = dict(parse_gateway_agent_map(gateway_agent_map))
        # --- optional argv prefix (e.g. node.exe + openclaw.mjs) ---
        # Validated strictly; stored privately, never repr'd or logged.
        self._prefix = parse_openclaw_prefix(openclaw_prefix)

        self._bin = str(p)
        self.timeout_seconds = int(math.ceil(float(timeout_seconds)))
        self.cancel_grace_seconds = float(cancel_grace_seconds)
        self.max_stdout_bytes = int(max_stdout_bytes)
        self.max_stderr_bytes = int(max_stderr_bytes)
        self.max_input_bytes = int(max_input_bytes)
        self.poll_interval_seconds = float(poll_interval_seconds)
        self._default_agent_id = default_agent_id or ""
        self._pinned_agent_id = pinned_agent_id or ""

    # -- argv construction (fixed allow-list) -------------------------------
    def _argv(self, agent_id: str, session_key: str) -> list:
        # Operator-supplied prefix (validated at construction) sits between
        # the binary and the fixed allow-list: [bin] + prefix + ["agent", ...].
        # It is never derived from task input.
        return [
            self._bin,
            *self._prefix,
            "agent",
            "--agent", agent_id,
            "--session-key", session_key,
            "--message-file", "-",
            "--json",
            "--timeout", str(self.timeout_seconds),
        ]

    # -- task field extraction / validation ----------------------------------
    def _resolve_card_id(self, task: dict) -> str | None:
        """Resolve the task's AgentCard id (pinned/default semantics).

        This is the CONTROL-PLANE identity: it feeds the result_ref
        and the gateway-map lookup (the session key uses the resolved
        local id).  ``pinned_agent_id``
        pins the AgentCard id (mismatch fails closed);
        ``default_agent_id`` supplies a card id only when the task
        names none.  Neither ever yields a local agent id directly
        when a gateway map is configured -- see _resolve_local_agent_id.
        """
        target = task.get("target") if isinstance(task.get("target"), dict) else {}
        lease = task.get("lease") if isinstance(task.get("lease"), dict) else {}
        from_task = target.get("agent_id") or lease.get("agent_id") or ""
        if from_task and not isinstance(from_task, str):
            return None
        if self._pinned_agent_id:
            if from_task and from_task != self._pinned_agent_id:
                return None  # mismatch: fail closed, never silently retarget
            return self._pinned_agent_id
        agent_id = from_task or self._default_agent_id
        if not agent_id or not _AGENT_ID_RE.match(str(agent_id)):
            return None
        if str(agent_id) in _FORBIDDEN_SESSION_PARTS:
            return None
        return str(agent_id)

    def _resolve_local_agent_id(self, card_id: str) -> str | None:
        """Map an AgentCard id to the node-local OpenClaw agent id.

        With a configured map: ONLY an explicit entry resolves --
        unmapped cards fail closed (None), never a default/guessed
        name, and ``main`` is reachable only when the map says so.
        Without a map (legacy): the resolved id is used as the local
        id, except local ``main``/reserved names are refused (they
        require an explicit map entry).  Task input cannot influence
        this: the map is operator config captured at construction.
        """
        if self._gateway_agent_map:
            return self._gateway_agent_map.get(card_id)
        if card_id in _FORBIDDEN_SESSION_PARTS:
            return None
        return card_id

    def _resolve_agent_id(self, task: dict) -> str | None:
        """Backward-compatible alias: the resolved AgentCard id."""
        return self._resolve_card_id(task)

    @staticmethod
    def _valid_task_id(task: dict) -> str | None:
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id):
            return None
        if task_id.lower() in _FORBIDDEN_SESSION_PARTS or ":" in task_id or "/" in task_id:
            return None
        return task_id

    # -- bounded pipe draining -------------------------------------------------
    @staticmethod
    def _drain(stream, limit: int, box: dict, key: str):
        total = 0
        chunks: list[bytes] = []
        overflow = False
        try:
            while True:
                try:
                    chunk = stream.read1(_READ_CHUNK) if hasattr(stream, "read1") else stream.read(_READ_CHUNK)
                except (OSError, ValueError):
                    break
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    overflow = True
                    # Keep draining (bounded memory) so the child never
                    # blocks on a full pipe; bytes past the cap are dropped.
                    continue
                chunks.append(chunk)
        finally:
            box[key] = b"".join(chunks)
            box[key + "_overflow"] = overflow

    @staticmethod
    def _write_stdin(stream, data: bytes):
        try:
            stream.write(data)
            stream.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    @staticmethod
    def _terminate(proc: subprocess.Popen, grace: float) -> tuple[bool, bool]:
        """SIGTERM, bounded grace, then SIGKILL. Returns (exited, used_kill)."""
        if proc.poll() is not None:
            return True, False
        try:
            proc.terminate()  # SIGTERM on POSIX
        except OSError:
            try:
                proc.kill()
                return proc.poll() is not None, True
            except OSError:
                return False, True
        try:
            proc.wait(timeout=grace)
            return True, False
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.kill()  # SIGKILL on POSIX; Gateway-side run may continue!
        except OSError:
            return False, True
        try:
            proc.wait(timeout=max(1.0, grace))
            return True, True
        except subprocess.TimeoutExpired:
            return False, True

    # -- main entry --------------------------------------------------------------
    def execute(self, task: dict, is_cancelled: Callable[[], bool]) -> ExecutionOutcome:
        # Pre-execution cancellation: no process is spawned at all.
        if is_cancelled():
            return ExecutionOutcome(
                ok=False, stopped=True,
                checkpoints=((1, "gateway executor: cancelled before execution"),),
            )

        if not isinstance(task, dict):
            return _failed("gateway_invalid_task", "task must be an object")
        task_id = self._valid_task_id(task)
        if task_id is None:
            return _failed("gateway_invalid_task", "task_id is missing or invalid")
        agent_id = self._resolve_card_id(task)  # AgentCard id (identity)
        if agent_id is None:
            return _failed("gateway_invalid_task", "target agent is missing or invalid")
        local_agent_id = self._resolve_local_agent_id(agent_id)
        if local_agent_id is None:
            # No explicit mapping (or an unmapped card): fail closed.
            # Never fall back to a default/guessed local agent (incl.
            # ``main``) -- that would silently run on the wrong agent.
            return _failed("gateway_agent_unmapped",
                           "target AgentCard has no explicit local agent mapping on this node")

        task_input = task.get("input")
        if task_input is None or (isinstance(task_input, (str, bytes, dict, list)) and len(task_input) == 0):
            return _failed("gateway_invalid_task", "task input must be present and non-empty")
        # ADR-0010：有合法 _fleet_decision 时，在发给 Gateway 的消息文本
        # 末尾追加受控后缀。若 input 含字符串 prompt，则追加到 prompt
        # 文本末尾；否则追加一个 _fleet_suffix 字段（仍是同一 JSON 文档）。
        # 不改任务 input 展示（本地 task 对象不变）。
        fleet_decl = _fleet_decision_decl(task_input) if isinstance(task_input, dict) else None
        send_input = task_input
        if fleet_decl is not None:
            suffix = fleet_decision_suffix(fleet_decl)
            if isinstance(task_input.get("prompt"), str):
                send_input = dict(task_input)
                send_input["prompt"] = task_input["prompt"] + suffix
            else:
                send_input = dict(task_input)
                send_input["_fleet_suffix"] = suffix.strip()
        try:
            payload_bytes = json.dumps(send_input, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        except (TypeError, ValueError):
            return _failed("gateway_invalid_task", "task input is not JSON-serialisable")
        if not payload_bytes:
            return _failed("gateway_invalid_task", "task input must be non-empty")
        if len(payload_bytes) > self.max_input_bytes:
            return _failed("gateway_input_too_large", "task input exceeds the size limit")

        # Session key must use the LOCAL id: the OpenClaw CLI rejects
        # a key whose agent segment differs from ``--agent``
        # (e.g. AgentCard ``nodeb-main`` -> local ``main``).  Task
        # isolation is preserved via the task-id segment; result_ref
        # below keeps the AgentCard id (``agent_id``).
        session_key = build_session_key(local_agent_id, task_id)
        argv = self._argv(local_agent_id, session_key)
        # Child env: inherit the operator's environment for the CLI's own
        # auth/config discovery, but strip every fleet variable so the
        # node token can never reach the CLI/agent tool surface.
        child_env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_FLEET_")}

        try:
            # Windows: hide the ``openclaw.cmd`` console (it flashes even
            # under pythonw/wscript); POSIX kwargs are empty (unchanged).
            proc = subprocess.Popen(
                argv,
                shell=False,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env,
                close_fds=True,
                **hidden_console_popen_kwargs(),
            )
        except OSError:
            return _failed("gateway_spawn_failed", "could not start the gateway CLI")

        out_box: dict = {}
        err_box: dict = {}
        writer = threading.Thread(target=self._write_stdin, args=(proc.stdin, payload_bytes), daemon=True)
        readers = [
            threading.Thread(target=self._drain, args=(proc.stdout, self.max_stdout_bytes, out_box, "stdout"), daemon=True),
            threading.Thread(target=self._drain, args=(proc.stderr, self.max_stderr_bytes, err_box, "stderr"), daemon=True),
        ]
        for t in readers:
            t.start()
        writer.start()

        started = time.monotonic()
        deadline = started + self.timeout_seconds
        cancel_exc: BaseException | None = None
        try:
            while proc.poll() is None:
                if out_box.get("stdout_overflow") or err_box.get("stderr_overflow"):
                    self._terminate(proc, self.cancel_grace_seconds)
                    return _failed("gateway_output_too_large",
                                   "gateway CLI output exceeded the size limit",
                                   checkpoints=((1, "gateway executor: output limit exceeded"),))
                try:
                    cancelled = bool(is_cancelled())
                except BaseException as e:  # e.g. AuthError from the poll path
                    cancel_exc = e
                    self._terminate(proc, self.cancel_grace_seconds)
                    break
                if cancelled:
                    exited, used_kill = self._terminate(proc, self.cancel_grace_seconds)
                    if exited and not used_kill:
                        return ExecutionOutcome(
                            ok=False, stopped=True,
                            checkpoints=((1, "gateway executor: cancelled, CLI stopped on SIGTERM"),),
                        )
                    # SIGKILL was needed or stop is unconfirmed: the Gateway
                    # may still be running the accepted turn. Never forge
                    # a stopped confirmation (docs: SIGKILL/transport loss
                    # leaves accepted work running in the session).
                    return _failed("gateway_cancel_unconfirmed",
                                   "cancellation could not be confirmed; the gateway run may still continue",
                                   checkpoints=((1, "gateway executor: cancel unconfirmed"),))
                if time.monotonic() >= deadline:
                    self._terminate(proc, self.cancel_grace_seconds)
                    return _failed("gateway_timeout",
                                   "gateway CLI exceeded the execution timeout",
                                   checkpoints=((1, "gateway executor: timeout"),))
                time.sleep(self.poll_interval_seconds)
            if cancel_exc is not None:
                raise cancel_exc
            # Process exited on its own (or after a raced overflow).
            try:
                proc.wait(timeout=max(1.0, self.cancel_grace_seconds))
            except subprocess.TimeoutExpired:
                self._terminate(proc, self.cancel_grace_seconds)
        finally:
            for t in readers:
                t.join(timeout=5)
            writer.join(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            except Exception:
                pass

        if out_box.get("stdout_overflow") or err_box.get("stderr_overflow"):
            return _failed("gateway_output_too_large",
                           "gateway CLI output exceeded the size limit",
                           checkpoints=((1, "gateway executor: output limit exceeded"),))
        if proc.returncode != 0:
            return _failed("gateway_exit_nonzero",
                           "gateway CLI exited with a non-zero status",
                           checkpoints=((1, "gateway executor: CLI non-zero exit"),))

        raw = out_box.get("stdout", b"") or b""
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return _failed("gateway_invalid_json", "gateway CLI output was not valid UTF-8 JSON")
        try:
            data = json.loads(text) if text.strip() else None
        except (ValueError, RecursionError):
            return _failed("gateway_invalid_json", "gateway CLI output was not valid JSON")
        final_text = _extract_final_text(data)
        if final_text is _INVALID:
            return _failed("gateway_invalid_result", "gateway CLI result envelope was malformed")
        if final_text is None:
            return _failed("gateway_rejected", "gateway CLI reported failure or an empty result")
        digest = hashlib.sha256(final_text.encode("utf-8")).hexdigest()[:32]
        result_ref = f"result://openclaw-gateway/{agent_id}/{task_id}/{digest}"
        summary = f"gateway executor completed: digest={digest} final_chars={len(final_text)}"
        decision = parse_fleet_decision(final_text, fleet_decl["allowed"]) if fleet_decl else None
        return ExecutionOutcome(ok=True, result_ref=result_ref, checkpoints=((1, summary[:2000]),), decision=decision)


_INVALID = object()


def _extract_final_text(data):
    """Strictly validate the ``openclaw agent --json`` envelope.

    Supports both the Gateway shape (``result.payloads``) and a flat
    shape (``payloads``/``final``).  Returns the final assistant text,
    ``None`` for a well-formed failure/empty envelope, or ``_INVALID``
    for a malformed one.  Raw payload contents are never surfaced in
    errors -- only the caller-controlled digest below is.
    """
    if not isinstance(data, dict):
        return _INVALID
    if "ok" in data and data["ok"] is not True:
        return None
    nested = data.get("result") if isinstance(data.get("result"), dict) else None
    env = nested if (nested and ("payloads" in nested or "meta" in nested)) else data
    status = data.get("status", env.get("status"))
    if status is not None:
        if not isinstance(status, str):
            return _INVALID
        if status.lower() not in ("ok", "completed", "complete", "success"):
            return None
    payloads = env.get("payloads")
    if payloads is None and env is not data:
        payloads = data.get("payloads")
    if payloads is None:
        payloads = data.get("followUpPayloads") or env.get("followUpPayloads")
    if isinstance(payloads, list):
        if len(payloads) > 100:
            return _INVALID
        last_text = None
        for item in payloads:
            if not isinstance(item, dict):
                return _INVALID
            t = item.get("text")
            if t is None:
                continue
            if not isinstance(t, str):
                return _INVALID
            if t.strip():
                last_text = t
        return last_text
    if payloads is not None:
        return _INVALID
    for key in ("final", "text"):
        v = env.get(key, data.get(key))
        if isinstance(v, str) and v.strip():
            return v
        if v is not None and not isinstance(v, str):
            return _INVALID
    return None


# -- explicit factory (default = demo, fail-closed on misconfiguration) ----------

def _env_int(env: Mapping, name: str, default: int) -> int:
    raw = env.get(name, "")
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        raise RuntimeError(f"invalid integer in environment variable {name}") from None


def _env_float(env: Mapping, name: str, default: float) -> float:
    raw = env.get(name, "")
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        raise RuntimeError(f"invalid number in environment variable {name}") from None


def build_executor_from_env(env: Mapping | None = None) -> Executor:
    """Construct the process executor from environment configuration.

    Default (unset/``demo``) returns :class:`DemoNoopExecutor`.  Only the
    explicit value ``AGENT_FLEET_EXECUTOR=openclaw_gateway`` constructs
    the real Gateway executor; any other value, or any invalid gateway
    configuration, raises -- there is deliberately no silent downgrade
    from an explicitly requested real executor to the demo executor.
    """
    env = os.environ if env is None else env
    mode = str(env.get("AGENT_FLEET_EXECUTOR") or "").strip().lower()
    if mode in ("", "demo", "demo_noop", "noop"):
        return DemoNoopExecutor()
    if mode != "openclaw_gateway":
        raise RuntimeError("unsupported AGENT_FLEET_EXECUTOR value (fail-closed)")
    return OpenClawGatewayExecutor(
        env.get("AGENT_FLEET_OPENCLAW_BIN") or "",
        timeout_seconds=_env_int(env, "AGENT_FLEET_GATEWAY_TIMEOUT_SECONDS", 120),
        cancel_grace_seconds=_env_float(env, "AGENT_FLEET_GATEWAY_CANCEL_GRACE_SECONDS", 5.0),
        max_stdout_bytes=_env_int(env, "AGENT_FLEET_GATEWAY_MAX_STDOUT_BYTES", 1024 * 1024),
        max_stderr_bytes=_env_int(env, "AGENT_FLEET_GATEWAY_MAX_STDERR_BYTES", 256 * 1024),
        poll_interval_seconds=_env_float(env, "AGENT_FLEET_GATEWAY_POLL_INTERVAL_SECONDS", 0.2),
        default_agent_id=str(env.get("AGENT_FLEET_GATEWAY_AGENT_ID") or "").strip(),
        openclaw_prefix=env.get(OPENCLAW_PREFIX_ENV) or None,
        gateway_agent_map=env.get(GATEWAY_AGENT_MAP_ENV) or None,
    )


executor_from_env = build_executor_from_env
