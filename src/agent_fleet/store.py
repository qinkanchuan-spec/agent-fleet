"""Persistent SQLite ledger for the phase-1 control-plane thin slice.

Standard library only. No external network, no real node Gateway access.
Auth tokens are never read from code here; see app.py for env-only tokens.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _ecma_number(v) -> str:
    """ECMAScript Number::toString (RFC 8785 section 3.2.1) for a finite float."""
    if v == 0:
        return "0"
    sign = "-" if v < 0 else ""
    a = abs(v)
    # Shortest round-trip decimal digits via repr, then re-apply ECMAScript layout.
    mant, exp = repr(a).lower().replace("+", "").split("e", 1) if "e" in repr(a).lower() else (repr(a).lower(), "0")
    exp = int(exp)
    if "." in mant:
        ip, fp = mant.split(".")
    else:
        ip, fp = mant, ""
    digits = (ip + fp).lstrip("0")
    # value = digits_as_int * 10^(exp - len(fp)); strip trailing zeros of digits
    power = exp - len(fp)
    trimmed = digits.rstrip("0")
    power += len(digits) - len(trimmed)
    digits = trimmed
    if not digits:
        return "0"
    k = len(digits)          # number of significant digits
    n = power + k            # decimal point position (value = 0.digits * 10^n scaled)
    if k <= n <= 21:
        return sign + digits + "0" * (n - k)
    if 0 < n <= 21:
        return sign + digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return sign + "0." + "0" * (-n) + digits
    mantissa = digits if k == 1 else digits[0] + "." + digits[1:]
    e = n - 1
    return sign + mantissa + "e" + ("+" if e >= 0 else "") + str(e)


def _canon_str(s: str) -> str:
    # RFC 8785: strings are UTF-16BE sorted keys with minimal JSON escaping;
    # for values we emit UTF-8 with ensure_ascii=False-compatible escaping.
    # Normalize to NFC first is NOT done by RFC 8785 (it preserves code points);
    # we preserve code points and escape only control chars, quote, backslash.
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == '\\':
            out.append('\\\\')
        elif o == 0x08:
            out.append('\\b')
        elif o == 0x0C:
            out.append('\\f')
        elif o == 0x0A:
            out.append('\\n')
        elif o == 0x0D:
            out.append('\\r')
        elif o == 0x09:
            out.append('\\t')
        elif o < 0x20:
            out.append(f'\\u{o:04x}')
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def canonical(obj) -> str:
    """Deterministic canonical JSON for project types (RFC 8785 subset).

    Keys sorted by UTF-16 code units (RFC 8785), no whitespace, strings
    minimally escaped, numbers: integers exactly; floats via ECMAScript
    Number::toString. Scope: None/bool/int/float/str/list/dict with str keys.
    This covers the JSON types used by AgentCard/Task contracts; it is not a
    general-purpose RFC 8785 library (e.g. lone surrogates are rejected).
    """
    if obj is None:
        return "null"
    if obj is True:
        return "true"
    if obj is False:
        return "false"
    if isinstance(obj, int):
        return str(obj)
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            raise ValueError("non-finite number cannot be canonicalized")
        return _ecma_number(obj)
    if isinstance(obj, str):
        if any(0xD800 <= ord(c) <= 0xDFFF for c in obj):
            raise ValueError("lone surrogate cannot be canonicalized")
        return _canon_str(obj)
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(canonical(v) for v in obj) + "]"
    if isinstance(obj, dict):
        def key_bytes(k):
            if not isinstance(k, str):
                raise ValueError("dict keys must be strings")
            return k.encode("utf-16-be", "surrogatepass")
        keys = sorted(obj.keys(), key=key_bytes)
        return "{" + ",".join(_canon_str(k) + ":" + canonical(obj[k]) for k in keys) + "}"
    raise TypeError(f"unsupported type for canonicalization: {type(obj).__name__}")


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def card_hash(card: dict) -> str:
    shaded = {k: v for k, v in card.items() if k not in ("card_hash", "status", "updated_at")}
    return "sha256:" + sha256_hex(canonical(shaded))


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable


def err(status, code, message, retryable=False):
    raise ApiError(status, code, message, retryable)


def _node_unavailable(node_id, connection):
    """409 node_unavailable; node_id travels in the message (no secrets)."""
    return ApiError(409, "node_unavailable",
                    f"node {node_id} is {connection}; dedicated dispatch/claim rejected",
                    retryable=True)


# ---------------------------------------------------------------- permissions
CATALOG_VERSION = "permissions-v1"
PERMISSIONS = [
    {"key": "agents.read", "description": "Read AgentCards and map summary", "allowed_roles": ["viewer", "dispatcher", "takeover-approver", "node-manager", "auditor"]},
    {"key": "agents.register", "description": "Register or update AgentCard configuration", "allowed_roles": ["node-manager"]},
    {"key": "agents.status.write", "description": "Report own-node AgentCard status heartbeat", "allowed_roles": ["node"]},
    {"key": "tasks.create", "description": "Create durable tasks", "allowed_roles": ["dispatcher"]},
    {"key": "tasks.read", "description": "Read tasks", "allowed_roles": ["viewer", "dispatcher", "takeover-approver", "auditor"]},
    {"key": "tasks.cancel", "description": "Request task cancellation", "allowed_roles": ["dispatcher"]},
    {"key": "tasks.retry", "description": "Retry a failed task", "allowed_roles": ["dispatcher"]},
    {"key": "tasks.claim", "description": "Claim pending tasks as a node", "allowed_roles": ["node"]},
    {"key": "tasks.checkpoint.write", "description": "Submit checkpoint for a leased task", "allowed_roles": ["node"]},
    {"key": "tasks.result.write", "description": "Submit immutable result_ref for a leased task", "allowed_roles": ["node"]},
    {"key": "tasks.cancellation_ack.write", "description": "Acknowledge cancellation for a leased task", "allowed_roles": ["node"]},
    {"key": "tasks.takeover.request", "description": "Request manual takeover", "allowed_roles": ["dispatcher"]},
    {"key": "tasks.takeover.decide", "description": "Approve or reject takeover requests", "allowed_roles": ["takeover-approver"]},
    {"key": "audit.read", "description": "Query audit events", "allowed_roles": ["auditor", "takeover-approver"]},
    {"key": "onboarding.batches.create", "description": "Create bulk node onboarding batches (one-time join codes)", "allowed_roles": ["node-manager"]},
    {"key": "onboarding.batches.read", "description": "Read onboarding batch metadata and per-node statuses", "allowed_roles": ["viewer", "dispatcher", "takeover-approver", "node-manager", "auditor"]},
    {"key": "onboarding.batches.retry", "description": "Retry failed/expired onboarding items", "allowed_roles": ["node-manager"]},
    {"key": "onboarding.status.write", "description": "Report own-node onboarding delivery/connection status", "allowed_roles": ["node", "node-manager"]},
]
PERMISSION_KEYS = {p["key"] for p in PERMISSIONS}

SECRET_KEY_RE = re.compile(r"(token|password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|private[_-]?key|cookie)", re.I)
AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,127}$")
CAP_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
CRED_RE = re.compile(r"^cred://[A-Za-z0-9._-]+/[A-Za-z0-9._/-]+$")
IFMATCH_RE = re.compile(r"^card-v[1-9][0-9]*$")
CATALOG_RE = re.compile(r"^permissions-v[1-9][0-9]*$")

TERMINAL = {"done", "dead", "cancelled"}
AGENT_STATUSES = {"online", "busy", "offline", "draining"}
# Adapter heartbeat is considered stale when no status observation (and no
# self-refresh issuance timestamp) has been seen within this window.
ADAPTER_STALE_SECONDS = 900
# Control-plane "当前工作" summaries: tasks that hold (or are giving up) a
# lease. Pending tasks are not "being worked on" yet and terminal tasks are
# history, so neither is listed here.
ACTIVE_TASK_STATES = ("leased", "running", "checkpointed", "cancelling")
# Hard caps for the input/checkpoint text previews returned by
# list_agent_active_tasks. Truncation happens server-side so a large or
# sensitive input payload can never reach the browser whole.
_PREVIEW_MAX_CHARS = 500
_PREVIEW_KEYS = ("prompt", "instruction", "text", "message", "task", "summary", "title")


def _truncate_preview(text):
    t = str(text)
    if len(t) > _PREVIEW_MAX_CHARS:
        return t[:_PREVIEW_MAX_CHARS] + "…"
    return t


def _sensitive_key(name):
    """Secret-like key check for preview extraction (mirrors reject_secrets)."""
    return bool(SECRET_KEY_RE.search(str(name))) and name not in ("token_limit", "token_budget")


def _input_preview(inp):
    """Minimal, safe text preview of a task input for the web drawer.

    Only well-known non-secret text fields (prompt/instruction/text/...) are
    surfaced, truncated. A secret-like key anywhere in the searched subtree
    suppresses the preview entirely rather than risk leaking its value, and
    arbitrary payloads are never serialised wholesale.
    """
    if not isinstance(inp, dict):
        return ""
    # Pass 1: collect the (bounded) subtree; any secret-like key anywhere
    # suppresses the preview entirely.
    nodes = []
    queue = [inp]
    while queue and len(nodes) < 64:
        cur = queue.pop(0)
        if not isinstance(cur, dict):
            continue
        nodes.append(cur)
        for k in cur:
            if _sensitive_key(k):
                return ""
        for v in cur.values():
            if isinstance(v, dict):
                queue.append(v)
    # Pass 2: first well-known non-secret text field, truncated.
    for cur in nodes:
        for key in _PREVIEW_KEYS:
            v = cur.get(key)
            if isinstance(v, str) and v.strip():
                return _truncate_preview(v)
    return ""


def reject_secrets(obj, path=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if SECRET_KEY_RE.search(str(k)) and k not in ("token_limit", "token_budget"):
                err(400, "secret_field_rejected", f"secret-like field rejected: {k}")
            reject_secrets(v, path + "/" + str(k))
    elif isinstance(obj, list):
        for v in obj:
            reject_secrets(v, path)


def valid_agent_card(card, *, is_create_expected=None):
    if not isinstance(card, dict):
        err(400, "invalid_request", "AgentCard must be an object")
    reject_secrets(card)
    required = ["agent_id", "node_id", "mode", "capabilities", "memory_scope", "status", "version", "card_hash", "updated_at"]
    for f in required:
        if f not in card:
            err(400, "invalid_request", f"missing field: {f}")
    allowed = {"agent_id", "node_id", "mode", "capabilities", "memory_scope", "status", "version", "card_hash", "updated_at",
               "display_name", "node_display_name", "skills", "credential_ref", "model_policy"}
    extra = set(card) - allowed
    if extra:
        err(400, "invalid_request", f"unknown fields: {sorted(extra)}")
    if not AGENT_ID_RE.match(str(card["agent_id"])):
        err(400, "invalid_request", "invalid agent_id")
    if not (1 <= len(str(card["node_id"])) <= 128):
        err(400, "invalid_request", "invalid node_id")
    if card["mode"] not in ("dedicated", "generic"):
        err(400, "invalid_request", "invalid mode")
    caps = card["capabilities"]
    if not isinstance(caps, list) or not (1 <= len(caps) <= 64) or len(set(caps)) != len(caps) or any(not CAP_RE.match(str(c)) for c in caps):
        err(400, "invalid_request", "invalid capabilities")
    if card["memory_scope"] != "node-local":
        err(400, "invalid_request", "memory_scope must be node-local")
    if card["status"] not in AGENT_STATUSES:
        err(400, "invalid_request", "invalid status")
    if not IFMATCH_RE.match(str(card["version"])):
        err(400, "invalid_request", "invalid version")
    if not re.match(r"^sha256:[a-f0-9]{64}$", str(card["card_hash"])):
        err(400, "card_hash_mismatch", "card_hash format invalid")
    if card_hash(card) != card["card_hash"]:
        err(400, "card_hash_mismatch", "card_hash does not match card content")
    if "credential_ref" in card and not CRED_RE.match(str(card["credential_ref"])):
        err(400, "invalid_request", "invalid credential_ref")
    if "skills" in card:
        sk = card["skills"]
        if not isinstance(sk, list) or len(sk) > 64 or any(len(str(s)) > 128 for s in sk):
            err(400, "invalid_request", "invalid skills")
    if "display_name" in card and len(str(card["display_name"])) > 128:
        err(400, "invalid_request", "display_name too long")
    if "node_display_name" in card:
        ndn = card["node_display_name"]
        if not isinstance(ndn, str) or not ndn.strip() or len(ndn) > 64:
            err(400, "invalid_request", "invalid node_display_name")
    if "model_policy" in card:
        mp = card["model_policy"]
        if not isinstance(mp, dict) or set(mp) - {"token_budget", "allowed_models"}:
            err(400, "invalid_request", "invalid model_policy")


def require_int_range(value, lo, hi, field):
    if isinstance(value, bool) or not isinstance(value, int) or not (lo <= value <= (hi if hi is not None else value)):
        err(400, "invalid_request", f"invalid {field}")
    return value


def parse_observed_at(raw):
    if not isinstance(raw, str) or not raw.strip():
        err(400, "invalid_request", "invalid observed_at")
    s = raw.strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        err(400, "invalid_request", "invalid observed_at")
    if dt.tzinfo is None:
        err(400, "invalid_request", "observed_at must include a timezone offset")
    return dt.astimezone(timezone.utc)


def validate_create_task(req, allow_workflow=False):
    if not isinstance(req, dict):
        err(400, "invalid_request", "request body must be an object")
    reject_secrets(req)
    for f in ("idempotency_key", "mode", "target", "input", "acceptance", "budget", "permission_scope"):
        if f not in req:
            err(400, "invalid_request", f"missing field: {f}")
    allowed = {"idempotency_key", "mode", "target", "input", "acceptance", "budget", "permission_scope"}
    if allow_workflow:
        allowed.add("workflow")
    if set(req) - allowed:
        err(400, "invalid_request", f"unknown fields: {sorted(set(req)-allowed)}")
    if allow_workflow and "workflow" in req:
        wf = req["workflow"]
        if (not isinstance(wf, dict) or set(wf) - {"run_id", "step_id", "attempt"}
                or not isinstance(wf.get("run_id"), str) or not wf.get("run_id")
                or not isinstance(wf.get("step_id"), str) or not wf.get("step_id")
                or isinstance(wf.get("attempt"), bool) or not isinstance(wf.get("attempt"), int)
                or wf.get("attempt", 0) < 1):
            err(400, "invalid_request", "invalid workflow")
    ik = req["idempotency_key"]
    if not isinstance(ik, str) or not (8 <= len(ik) <= 128):
        err(400, "invalid_request", "invalid idempotency_key")
    if req["mode"] not in ("dedicated", "generic"):
        err(400, "invalid_request", "invalid mode")
    t = req["target"]
    if not isinstance(t, dict) or set(t) - {"node_id", "agent_id", "required_capabilities"}:
        err(400, "invalid_request", "invalid target")
    if req["mode"] == "dedicated" and not (t.get("node_id") and t.get("agent_id")):
        err(400, "invalid_request", "dedicated target requires node_id and agent_id")
    if "agent_id" in t and not AGENT_ID_RE.match(str(t["agent_id"])):
        err(400, "invalid_request", "invalid target.agent_id")
    if "required_capabilities" in t:
        rc = t["required_capabilities"]
        if not isinstance(rc, list) or len(rc) > 64 or len(set(rc)) != len(rc) or any(len(str(c)) > 64 for c in rc):
            err(400, "invalid_request", "invalid required_capabilities")
    if not isinstance(req["input"], dict):
        err(400, "invalid_request", "input must be an object")
    acc = req["acceptance"]
    if not isinstance(acc, list) or not (1 <= len(acc) <= 64) or any(not isinstance(a, str) or len(a) > 1000 or not a for a in acc):
        err(400, "invalid_request", "invalid acceptance")
    b = req["budget"]
    if not isinstance(b, dict) or set(b) - {"token_limit", "time_limit_seconds"} or "time_limit_seconds" not in b:
        err(400, "invalid_request", "invalid budget")
    if not isinstance(b["time_limit_seconds"], int) or isinstance(b["time_limit_seconds"], bool) or b["time_limit_seconds"] < 1:
        err(400, "invalid_request", "invalid time_limit_seconds")
    if "token_limit" in b and (not isinstance(b["token_limit"], int) or isinstance(b["token_limit"], bool) or b["token_limit"] < 1):
        err(400, "invalid_request", "invalid token_limit")
    ps = req["permission_scope"]
    if not isinstance(ps, list) or not (1 <= len(ps) <= 64) or len(set(ps)) != len(ps) or any(not isinstance(p, str) or not (1 <= len(p) <= 128) for p in ps):
        err(400, "invalid_request", "invalid permission_scope")
    unknown = [p for p in ps if p not in PERMISSION_KEYS]
    if unknown:
        err(400, "unknown_permission", f"unknown permission_scope entries: {unknown}")


# ---- workflow orchestration (stage B; each step is a normal task) ----
# Templates allowed in step input strings:
#   {{run.input.<key>}}              - value from the run input (any depth key path)
#   {{steps.<id>.result_ref}}        - result_ref of a predecessor step's task
#   {{steps.<id>.summary}}           - latest checkpoint summary of that task
_TEMPLATE_RE = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")
_STEP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_RUN_INPUT_KEY_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
WORKFLOW_RUN_CONCURRENCY = 4
WORKFLOW_NODE_CONCURRENCY = 1
WORKFLOW_MAX_STEPS = 50
WORKFLOW_MAX_RETRIES = 3
_TERMINAL_STEP_STATES = ("succeeded", "failed", "cancelled", "skipped")
_ERROR_RUN_FAILED = json.dumps({"code": "workflow_run_failed"}, sort_keys=True)
_ERROR_RUN_TIMEOUT = json.dumps({"code": "run_timeout"}, sort_keys=True)
# 动态决策（ADR-0010）：allowed 值、分支 when 白名单、goto 哨兵与循环上限。
_DECISION_VALUE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_BRANCH_WHEN_KEYS = ("decision", "summary_contains", "summary_prefix", "summary_equals")
_BRANCH_SENTINELS = ("__end__", "__fail__")
WORKFLOW_DEFAULT_MAX_ITERATIONS = 3
WORKFLOW_MAX_ITERATIONS_MAX = 10
WF_STEP_DECISION_KEY = "_fleet_decision"
# ADR-0011 阶段1+2：智能体消息总线与动态任务变更上限/白名单。
MSG_MAX_PER_RUN = 20
MSG_MAX_CHAIN_DEPTH = 6
MSG_BODY_MAX_BYTES = 2048
MSG_PAYLOAD_MAX_BYTES = 4096
MSG_TTL_SECONDS = 300
MSG_LEASE_SECONDS = 60
MSG_MAX_ATTEMPTS = 3
MSG_KINDS = ("chat", "proposal", "reply")
_TERMINAL_RUN_STATES = ("succeeded", "failed", "cancelled")
DYNAMIC_ACTIONS = ("update_input", "set_next", "add_step", "cancel_step",
                   "cancel_run", "request_reassign")
_MSG_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PROPOSAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# ADR-0012 Guard：规则阈值集中定义（审计只带原因码，detail 只记模式名/计数）。
GUARD_RULE_VERSION = "guard-v1"
GUARD_CONSECUTIVE_FAILURE_LIMIT = 3
GUARD_AGENT_L1_LIMIT = 3
GUARD_AGENT_L1_WINDOW_SECONDS = 600
GUARD_DEFAULT_NODE_STALE_SECONDS = 900
GUARD_NODE_RECENT_TASK_SECONDS = 86400
GUARD_EVIDENCE_MAX_ITEMS = 20
# 精简高置信 secret 模式（思路复用 tests/scan_secrets.py）；命中内容永不入审计/日志。
_GUARD_SENSITIVE_PATTERNS = (
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9]{20,}")),
    ("api_key_gh", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("url_credential", re.compile(r"\bhttps?://[^\s/:@]+:[^\s/@]+@")),
    ("credential_assignment", re.compile(
        r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token)"
        r"\s*[:=]\s*[\"']?[^\s\"',}]{8,}")),
)


def _guard_scan_text(text):
    """Return the sensitive-pattern name hitting *text*, else None.
    The matched text itself is never returned/logged/stored."""
    if not isinstance(text, str) or not text:
        return None
    for name, pat in _GUARD_SENSITIVE_PATTERNS:
        if pat.search(text):
            return name
    return None


def _guard_scan_obj(obj):
    """Recursively scan strings (values and keys) of a JSON-ish object."""
    if isinstance(obj, str):
        return _guard_scan_text(obj)
    if isinstance(obj, dict):
        for k, v in obj.items():
            hit = _guard_scan_text(str(k)) or _guard_scan_obj(v)
            if hit:
                return hit
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            hit = _guard_scan_obj(v)
            if hit:
                return hit
    return None


def _workflow_template_refs(obj):
    """Yield every {{...}} reference inside any string value of *obj*."""
    if isinstance(obj, str):
        for m in _TEMPLATE_RE.finditer(obj):
            yield m.group(1).strip()
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _workflow_template_refs(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _workflow_template_refs(v)


def _validate_template_ref(ref, step_ids, run_input=None):
    """Validate one template reference. With *run_input* given, also
    resolve it (missing keys raise 400); without, only the syntactic
    form and step existence are checked (creation-time validation)."""
    if ref.startswith("run.input."):
        key = ref[len("run.input."):]
        if not key or not _RUN_INPUT_KEY_RE.match(key):
            err(400, "invalid_request", f"invalid template reference: {ref}")
        if run_input is not None:
            node = run_input
            for part in key.split("."):
                if not isinstance(node, dict) or part not in node:
                    err(400, "invalid_request", f"run input missing key: {key}")
                node = node[part]
            return node
        return None
    if ref.startswith("steps."):
        rest = ref[len("steps."):]
        fields = rest.rsplit(".", 1)
        if len(fields) != 2 or fields[1] not in ("result_ref", "summary"):
            err(400, "invalid_request", f"invalid template reference: {ref}")
        if fields[0] not in step_ids:
            err(400, "invalid_request", f"unknown step in template reference: {ref}")
        return None
    err(400, "invalid_request", f"invalid template reference: {ref}")
    return None


def _expand_templates(obj, run_input, step_results):
    """Expand allowed {{...}} references in every string of *obj*.

    *step_results* maps step_id -> {"result_ref": ..., "summary": ...}.
    A whole-string reference keeps the referenced value's type; embedded
    references are string-formatted (None renders as empty string)."""
    if isinstance(obj, str):
        whole = _TEMPLATE_RE.fullmatch(obj)
        if whole:
            ref = whole.group(1).strip()
            if ref.startswith("run.input."):
                return _validate_template_ref(ref, step_results, run_input)
            _validate_template_ref(ref, step_results)
            sid, field = ref[len("steps."):].rsplit(".", 1)
            return (step_results.get(sid) or {}).get(field)

        def _sub(m):
            ref = m.group(1).strip()
            if ref.startswith("run.input."):
                val = _validate_template_ref(ref, step_results, run_input)
            else:
                _validate_template_ref(ref, step_results)
                sid, field = ref[len("steps."):].rsplit(".", 1)
                val = (step_results.get(sid) or {}).get(field)
            return "" if val is None else str(val)

        return _TEMPLATE_RE.sub(_sub, obj)
    if isinstance(obj, dict):
        return {k: _expand_templates(v, run_input, step_results) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_templates(v, run_input, step_results) for v in obj]
    return obj


def _validate_branch_goto(value, step_id_set, sid, field):
    if not isinstance(value, str) or not (1 <= len(value) <= 64):
        err(400, "invalid_request", f"step {sid}: invalid {field}")
    if value in _BRANCH_SENTINELS:
        return value
    if value not in step_id_set:
        err(400, "invalid_request", f"step {sid}: {field} points to unknown step: {value}")
    return value


def _validate_step_decision(st, sid, step_id_set):
    """校验步骤 decision/branches/default_goto（ADR-0010，全部可选）。
    返回 (decision|None, branches|None, default_goto)；旧 spec 缺省
    时 branches 为 None、default_goto 为 __end__，调度行为不变。"""
    dec = st.get("decision")
    allowed = None
    if dec is not None:
        if not isinstance(dec, dict) or set(dec) - {"key", "allowed"} or "allowed" not in dec:
            err(400, "invalid_request", f"step {sid}: invalid decision")
        allowed = dec.get("allowed")
        if (not isinstance(allowed, list) or not (1 <= len(allowed) <= 8)
                or len(set(allowed)) != len(allowed)
                or any(not isinstance(v, str) or not _DECISION_VALUE_RE.match(v) for v in allowed)):
            err(400, "invalid_request", f"step {sid}: decision.allowed must be 1..8 values matching ^[a-z][a-z0-9_]{{0,31}}$")
        key = dec.get("key")
        if key is not None and (not isinstance(key, str) or not (1 <= len(key) <= 32)):
            err(400, "invalid_request", f"step {sid}: invalid decision.key")
        dec = {"allowed": list(allowed)}
        if key is not None:
            dec["key"] = key
    branches = st.get("branches")
    norm_branches = None
    if branches is not None:
        if not isinstance(branches, list):
            err(400, "invalid_request", f"step {sid}: branches must be an array")
        norm_branches = []
        for br in branches:
            if not isinstance(br, dict) or set(br) != {"when", "goto"}:
                err(400, "invalid_request", f"step {sid}: branch must contain exactly when and goto")
            when = br.get("when")
            if not isinstance(when, dict) or len(when) != 1:
                err(400, "invalid_request", f"step {sid}: branch when must contain exactly one condition")
            wkey = next(iter(when))
            wval = when[wkey]
            if wkey not in _BRANCH_WHEN_KEYS:
                err(400, "invalid_request", f"step {sid}: unknown branch condition: {wkey}")
            if wkey == "decision":
                if allowed is None:
                    err(400, "invalid_request", f"step {sid}: decision branch requires decision.allowed")
                if not isinstance(wval, str) or wval not in allowed:
                    err(400, "invalid_request", f"step {sid}: branch decision must be in decision.allowed")
            elif not isinstance(wval, str) or not (1 <= len(wval) <= 128):
                err(400, "invalid_request", f"step {sid}: branch {wkey} must be a string of length 1..128")
            norm_branches.append({"when": {wkey: wval},
                                  "goto": _validate_branch_goto(br.get("goto"), step_id_set, sid, "branches[].goto")})
    default_goto = st.get("default_goto", "__end__")
    default_goto = _validate_branch_goto(default_goto, step_id_set, sid, "default_goto")
    return dec, norm_branches, default_goto


def _validate_dynamic_spec(raw):
    """ADR-0011 §3.2：归一化 workflow spec 的 dynamic 块。缺省
    enabled=false（旧 spec 行为不变）；校验非法抛 400。"""
    if raw is None:
        return {"enabled": False, "allowed_actions": [], "max_changes": 5}
    if not isinstance(raw, dict):
        err(400, "invalid_request", "dynamic must be an object")
    extra = set(raw) - {"enabled", "allowed_actions", "max_changes"}
    if extra:
        err(400, "invalid_request", f"dynamic: unknown fields: {sorted(extra)}")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        err(400, "invalid_request", "dynamic.enabled must be a boolean")
    allowed = raw.get("allowed_actions", [])
    if (not isinstance(allowed, list) or len(set(allowed)) != len(allowed)
            or any(a not in DYNAMIC_ACTIONS for a in allowed)):
        err(400, "invalid_request", "dynamic.allowed_actions contains an unsupported action")
    max_changes = raw.get("max_changes", 5)
    if (isinstance(max_changes, bool) or not isinstance(max_changes, int)
            or not (1 <= max_changes <= 10)):
        err(400, "invalid_request", "dynamic.max_changes must be 1..10")
    if enabled and not allowed:
        err(400, "invalid_request", "dynamic.allowed_actions must be non-empty when enabled")
    return {"enabled": enabled, "allowed_actions": list(allowed), "max_changes": max_changes}


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _validate_guard_step_fields(st, sid):
    """ADR-0012：校验可选 acceptance_contains / stage / requires_evidence。
    返回归一化子字典（缺省即不含键，旧 spec 行为不变）。"""
    out = {}
    if "acceptance_contains" in st:
        ac = st["acceptance_contains"]
        if (not isinstance(ac, list) or not (1 <= len(ac) <= 5)
                or any(not isinstance(x, str) or not x or len(x) > 128 for x in ac)):
            err(400, "invalid_request", f"step {sid}: acceptance_contains must be 1..5 non-empty strings")
        out["acceptance_contains"] = list(ac)
    if "stage" in st:
        stage = st["stage"]
        if isinstance(stage, bool) or not isinstance(stage, int) or not (1 <= stage <= 6):
            err(400, "invalid_request", f"step {sid}: stage must be 1..6")
        out["stage"] = stage
    if "requires_evidence" in st:
        ev = st["requires_evidence"]
        if not isinstance(ev, list) or len(ev) > GUARD_EVIDENCE_MAX_ITEMS:
            err(400, "invalid_request", f"step {sid}: requires_evidence must be an array")
        norm = []
        for item in ev:
            if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
                err(400, "invalid_request", f"step {sid}: requires_evidence items need path+sha256 only")
            p, h = item.get("path"), item.get("sha256")
            if (not isinstance(p, str) or not p or len(p) > 512 or p.startswith("/")
                    or "\\" in p or any(part == ".." for part in p.split("/"))):
                err(400, "invalid_request", f"step {sid}: evidence path must be relative without ..")
            if not isinstance(h, str) or not _SHA256_HEX_RE.match(h):
                err(400, "invalid_request", f"step {sid}: evidence sha256 must be 64 lowercase hex")
            norm.append({"path": p, "sha256": h})
        out["requires_evidence"] = norm
    return out


def _validate_single_step(st, step_ids_for_validate, run_tl, sid_override=None):
    """复用 workflow spec 的单步校验（单步归一化，goto 校验按给定集合）。
    给 add_step 提议用：step_id_set 含已有步骤 + 新步骤本身。"""
    sid = sid_override or st.get("step_id")
    allowed_step = {"step_id", "name", "mode", "target", "input", "acceptance",
                    "budget", "permission_scope", "depends_on", "join",
                    "on_failure", "max_retries", "retry_backoff_seconds",
                    "decision", "branches", "default_goto"}
    allowed_step |= {"acceptance_contains", "stage", "requires_evidence"}
    extra = set(st) - allowed_step
    if extra:
        err(400, "invalid_request", f"step {sid}: unknown fields: {sorted(extra)}")
    sname = st.get("name", sid)
    if not isinstance(sname, str) or not sname.strip() or len(sname) > 128:
        err(400, "invalid_request", f"step {sid}: invalid name")
    deps = st.get("depends_on", [])
    if (not isinstance(deps, list) or len(set(deps)) != len(deps)
            or any(not isinstance(d, str) for d in deps)):
        err(400, "invalid_request", f"step {sid}: invalid depends_on")
    if sid in deps:
        err(400, "invalid_request", f"step {sid}: self dependency")
    unknown_deps = [d for d in deps if d not in step_ids_for_validate]
    if unknown_deps:
        err(400, "invalid_request", f"step {sid}: unknown depends_on: {unknown_deps}")
    join = st.get("join", "all")
    if join not in ("all", "any"):
        err(400, "invalid_request", f"step {sid}: join must be all or any")
    on_failure = st.get("on_failure", "fail")
    if on_failure not in ("fail", "continue"):
        err(400, "invalid_request", f"step {sid}: on_failure must be fail or continue")
    max_retries = st.get("max_retries", 0)
    if (isinstance(max_retries, bool) or not isinstance(max_retries, int)
            or not (0 <= max_retries <= WORKFLOW_MAX_RETRIES)):
        err(400, "invalid_request", f"step {sid}: max_retries must be 0..3")
    backoff = st.get("retry_backoff_seconds", 0)
    if isinstance(backoff, bool) or not isinstance(backoff, int) or not (0 <= backoff <= 3600):
        err(400, "invalid_request", f"step {sid}: invalid retry_backoff_seconds")
    probe = {"idempotency_key": "wf-extra-probe-1", "mode": st.get("mode"),
             "target": st.get("target"), "input": st.get("input"),
             "acceptance": st.get("acceptance"), "budget": st.get("budget"),
             "permission_scope": st.get("permission_scope")}
    validate_create_task(probe)
    if isinstance(st.get("budget"), dict) and isinstance(st["budget"].get("time_limit_seconds"), int):
        if st["budget"]["time_limit_seconds"] > run_tl:
            err(400, "invalid_request", f"step {sid}: budget exceeds run time_limit_seconds")
    for ref in _workflow_template_refs(st.get("input")):
        _validate_template_ref(ref, step_ids_for_validate)
    dec_norm, branches_norm, default_goto = _validate_step_decision(st, sid, step_ids_for_validate)
    norm = {"step_id": sid, "name": sname, "mode": st["mode"], "target": st["target"],
            "input": st["input"], "acceptance": st["acceptance"], "budget": st["budget"],
            "permission_scope": st["permission_scope"], "depends_on": list(deps),
            "join": join, "on_failure": on_failure, "max_retries": max_retries,
            "retry_backoff_seconds": backoff, "decision": dec_norm,
            "branches": branches_norm, "default_goto": default_goto}
    norm.update(_validate_guard_step_fields(st, sid))
    return norm


def validate_workflow_spec(spec):
    """Validate a workflow definition (§2 of the task). Returns a normalized
    spec dict with defaults applied (join/on_failure/max_retries/
    retry_backoff_seconds). Raises 400 on any violation."""
    if not isinstance(spec, dict):
        err(400, "invalid_request", "workflow spec must be an object")
    reject_secrets(spec)
    allowed_top = {"name", "time_limit_seconds", "steps", "run_input_schema", "max_iterations", "dynamic"}
    extra = set(spec) - allowed_top
    if extra:
        err(400, "invalid_request", f"unknown fields: {sorted(extra)}")
    name = spec.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 128:
        err(400, "invalid_request", "invalid name")
    tl = spec.get("time_limit_seconds")
    if isinstance(tl, bool) or not isinstance(tl, int) or not (1 <= tl <= 86400):
        err(400, "invalid_request", "run time_limit_seconds is required (1..86400)")
    if "run_input_schema" in spec and not isinstance(spec["run_input_schema"], dict):
        err(400, "invalid_request", "invalid run_input_schema")
    max_iterations = spec.get("max_iterations", WORKFLOW_DEFAULT_MAX_ITERATIONS)
    if (isinstance(max_iterations, bool) or not isinstance(max_iterations, int)
            or not (1 <= max_iterations <= WORKFLOW_MAX_ITERATIONS_MAX)):
        err(400, "invalid_request", "max_iterations must be 1..10")
    steps = spec.get("steps")
    if not isinstance(steps, list) or not steps:
        err(400, "invalid_request", "steps must be a non-empty array")
    if len(steps) > WORKFLOW_MAX_STEPS:
        err(400, "invalid_request", "steps exceeds maximum of 50")
    step_ids = []
    for st in steps:
        if not isinstance(st, dict):
            err(400, "invalid_request", "each step must be an object")
        sid = st.get("step_id")
        if not isinstance(sid, str) or not _STEP_ID_RE.match(sid or ""):
            err(400, "invalid_request", "invalid step_id")
        if sid in step_ids:
            err(400, "invalid_request", f"duplicate step_id: {sid}")
        step_ids.append(sid)
    step_id_set = set(step_ids)
    normalized = []
    for st in steps:
        sid = st["step_id"]
        allowed_step = {"step_id", "name", "mode", "target", "input", "acceptance",
                        "budget", "permission_scope", "depends_on", "join",
                        "on_failure", "max_retries", "retry_backoff_seconds",
                        "decision", "branches", "default_goto"}
        allowed_step |= {"acceptance_contains", "stage", "requires_evidence"}
        extra = set(st) - allowed_step
        if extra:
            err(400, "invalid_request", f"step {sid}: unknown fields: {sorted(extra)}")
        sname = st.get("name", sid)
        if not isinstance(sname, str) or not sname.strip() or len(sname) > 128:
            err(400, "invalid_request", f"step {sid}: invalid name")
        deps = st.get("depends_on", [])
        if (not isinstance(deps, list) or len(set(deps)) != len(deps)
                or any(not isinstance(d, str) for d in deps)):
            err(400, "invalid_request", f"step {sid}: invalid depends_on")
        if sid in deps:
            err(400, "invalid_request", f"step {sid}: self dependency")
        unknown_deps = [d for d in deps if d not in step_id_set]
        if unknown_deps:
            err(400, "invalid_request", f"step {sid}: unknown depends_on: {unknown_deps}")
        join = st.get("join", "all")
        if join not in ("all", "any"):
            err(400, "invalid_request", f"step {sid}: join must be all or any")
        on_failure = st.get("on_failure", "fail")
        if on_failure not in ("fail", "continue"):
            err(400, "invalid_request", f"step {sid}: on_failure must be fail or continue")
        max_retries = st.get("max_retries", 0)
        if (isinstance(max_retries, bool) or not isinstance(max_retries, int)
                or not (0 <= max_retries <= WORKFLOW_MAX_RETRIES)):
            err(400, "invalid_request", f"step {sid}: max_retries must be 0..3")
        backoff = st.get("retry_backoff_seconds", 0)
        if isinstance(backoff, bool) or not isinstance(backoff, int) or not (0 <= backoff <= 3600):
            err(400, "invalid_request", f"step {sid}: invalid retry_backoff_seconds")
        # Reuse validate_create_task rules for mode/target/input/acceptance/
        # budget/permission_scope (placeholder idempotency key; input
        # templates are validated separately below).
        probe = {
            "idempotency_key": "wf-probe-key-0001", "mode": st.get("mode"),
            "target": st.get("target"), "input": st.get("input"),
            "acceptance": st.get("acceptance"), "budget": st.get("budget"),
            "permission_scope": st.get("permission_scope"),
        }
        validate_create_task(probe)
        step_budget = st["budget"]["time_limit_seconds"]
        if step_budget > tl:
            err(400, "invalid_request", f"step {sid}: budget exceeds run time_limit_seconds")
        for ref in _workflow_template_refs(st.get("input")):
            _validate_template_ref(ref, step_id_set)
        dec_norm, branches_norm, default_goto = _validate_step_decision(st, sid, step_id_set)
        _norm_step = {
            "step_id": sid, "name": sname, "mode": st["mode"], "target": st["target"],
            "input": st["input"], "acceptance": st["acceptance"], "budget": st["budget"],
            "permission_scope": st["permission_scope"], "depends_on": list(deps),
            "join": join, "on_failure": on_failure, "max_retries": max_retries,
            "retry_backoff_seconds": backoff,
            "decision": dec_norm, "branches": branches_norm, "default_goto": default_goto,
        }
        _norm_step.update(_validate_guard_step_fields(st, sid))
        normalized.append(_norm_step)
    # Cycle check (Kahn): every step must be reachable from in-degree 0.
    indegree = {sid: 0 for sid in step_ids}
    children = {sid: [] for sid in step_ids}
    for st in normalized:
        for d in st["depends_on"]:
            indegree[st["step_id"]] += 1
            children[d].append(st["step_id"])
    queue = [sid for sid in step_ids if indegree[sid] == 0]
    seen = 0
    while queue:
        cur = queue.pop(0)
        seen += 1
        for nxt in children[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if seen != len(step_ids):
        err(400, "invalid_request", "workflow DAG contains a cycle")
    out = {"name": name, "time_limit_seconds": tl, "steps": normalized,
           "max_iterations": max_iterations, "dynamic": _validate_dynamic_spec(spec.get("dynamic"))}
    if "run_input_schema" in spec:
        out["run_input_schema"] = spec["run_input_schema"]
    return out


class Store:
    def __init__(self, db_path: str = ":memory:", lease_seconds: int = 300, node_probe=None,
                 evidence_root=None):
        self.db_path = db_path
        self.lease_seconds = lease_seconds
        self.node_probe = node_probe  # injectable Gateway probe (None = no calibration)
        self.evidence_root = evidence_root  # ADR-0012 evidence root override (None = env/default)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._schema()
        self.conn.commit()

    def _schema(self):
        c = self.conn
        c.executescript("""
        CREATE TABLE IF NOT EXISTS agents(
          agent_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, data TEXT NOT NULL,
          version_num INTEGER NOT NULL, status_observed_at TEXT);
        CREATE TABLE IF NOT EXISTS tasks(
          task_id TEXT PRIMARY KEY, data TEXT NOT NULL, state TEXT NOT NULL,
          fencing_token INTEGER NOT NULL DEFAULT 0, lease_node TEXT, lease_expires TEXT,
          checkpoint_seq INTEGER NOT NULL DEFAULT -1, result_ref TEXT);
        CREATE TABLE IF NOT EXISTS idempotency(
          actor TEXT NOT NULL, idem_key TEXT NOT NULL, request_hash TEXT NOT NULL,
          task_id TEXT NOT NULL, PRIMARY KEY(actor, idem_key));
        CREATE TABLE IF NOT EXISTS checkpoints(
          task_id TEXT NOT NULL, checkpoint_id TEXT NOT NULL, sequence INTEGER NOT NULL,
          summary TEXT, created_at TEXT NOT NULL, PRIMARY KEY(task_id, checkpoint_id));
        CREATE TABLE IF NOT EXISTS takeover_requests(
          request_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, actor TEXT NOT NULL,
          idem_key TEXT NOT NULL, request_hash TEXT NOT NULL, data TEXT NOT NULL,
          UNIQUE(actor, idem_key));
        CREATE TABLE IF NOT EXISTS audit(
          seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
          task_id TEXT, type TEXT NOT NULL, actor TEXT NOT NULL, payload TEXT, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS counters(name TEXT PRIMARY KEY, value INTEGER NOT NULL);
        INSERT OR IGNORE INTO counters VALUES('fencing',0);
        CREATE TABLE IF NOT EXISTS node_credentials(
          credential_id TEXT PRIMARY KEY, node_id TEXT NOT NULL,
          token_hash TEXT NOT NULL UNIQUE, audience TEXT NOT NULL,
          roles TEXT NOT NULL, issued_by TEXT NOT NULL, issued_at TEXT NOT NULL,
          expires_at TEXT NOT NULL, revoked_at TEXT);
        CREATE INDEX IF NOT EXISTS idx_node_credentials_node ON node_credentials(node_id);
        CREATE INDEX IF NOT EXISTS idx_node_credentials_hash ON node_credentials(token_hash);
        CREATE TABLE IF NOT EXISTS onboarding_batches(
          batch_id TEXT PRIMARY KEY, requested_by TEXT NOT NULL,
          transport TEXT NOT NULL, status TEXT NOT NULL,
          total INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS onboarding_items(
          enrollment_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL,
          display_name TEXT NOT NULL, node_id TEXT, transport TEXT NOT NULL,
          status TEXT NOT NULL, labels TEXT NOT NULL DEFAULT '[]',
          target TEXT, failure_code TEXT, failure_message TEXT,
          issued_at TEXT, expires_at TEXT, connected_at TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_onboarding_items_batch ON onboarding_items(batch_id);
        CREATE TABLE IF NOT EXISTS control_sessions(
          session_hash TEXT PRIMARY KEY, actor TEXT NOT NULL,
          roles TEXT NOT NULL, created_at TEXT NOT NULL,
          expires_at TEXT NOT NULL, revoked_at TEXT);
        CREATE INDEX IF NOT EXISTS idx_control_sessions_expires ON control_sessions(expires_at);
        CREATE TABLE IF NOT EXISTS workflows(
          workflow_id TEXT PRIMARY KEY, version INTEGER NOT NULL, name TEXT NOT NULL,
          spec_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS workflow_runs(
          run_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, workflow_version INTEGER NOT NULL,
          idempotency_key TEXT NOT NULL, actor TEXT NOT NULL, request_hash TEXT NOT NULL,
          state TEXT NOT NULL, input_json TEXT NOT NULL, error TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, deadline_at TEXT NOT NULL,
          UNIQUE(actor, idempotency_key));
        CREATE INDEX IF NOT EXISTS idx_workflow_runs_state ON workflow_runs(state);
        CREATE TABLE IF NOT EXISTS workflow_steps(
          run_id TEXT NOT NULL, step_id TEXT NOT NULL, state TEXT NOT NULL,
          attempt INTEGER NOT NULL DEFAULT 0, task_id TEXT, result_ref TEXT, summary TEXT,
          decision TEXT, skip_reason TEXT, selected INTEGER NOT NULL DEFAULT 1,
          visits INTEGER NOT NULL DEFAULT 0,
          updated_at TEXT NOT NULL, PRIMARY KEY(run_id, step_id));
        CREATE TABLE IF NOT EXISTS agent_messages(
          message_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, workflow_id TEXT NOT NULL,
          from_step_id TEXT NOT NULL, from_agent_id TEXT, from_node_id TEXT,
          to_step_id TEXT NOT NULL, to_agent_id TEXT,
          kind TEXT NOT NULL, body TEXT NOT NULL DEFAULT '', payload TEXT,
          correlation_id TEXT, reply_expected INTEGER NOT NULL DEFAULT 0,
          state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
          lease_expires_at TEXT, expires_at TEXT NOT NULL,
          created_at TEXT NOT NULL, delivered_at TEXT, acked_at TEXT, error TEXT,
          proposal_id TEXT, proposal_state TEXT, proposal_reason TEXT,
          reassign_target TEXT);
        CREATE INDEX IF NOT EXISTS idx_agent_messages_run ON agent_messages(run_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_agent_messages_node ON agent_messages(from_node_id, state);
        CREATE TABLE IF NOT EXISTS workflow_run_extra_steps(
          run_id TEXT NOT NULL, step_id TEXT NOT NULL, spec_json TEXT NOT NULL,
          created_at TEXT NOT NULL, PRIMARY KEY(run_id, step_id));
        CREATE TABLE IF NOT EXISTS workflow_step_inputs(
          run_id TEXT NOT NULL, step_id TEXT NOT NULL, input_json TEXT NOT NULL,
          PRIMARY KEY(run_id, step_id));
        CREATE TABLE IF NOT EXISTS workflow_step_gotos(
          run_id TEXT NOT NULL, step_id TEXT NOT NULL, goto TEXT NOT NULL,
          PRIMARY KEY(run_id, step_id));
        CREATE TABLE IF NOT EXISTS guard_events(
          id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, step_id TEXT,
          message_id TEXT, node_id TEXT, agent_id TEXT,
          level TEXT NOT NULL, rule TEXT NOT NULL, action TEXT NOT NULL,
          detail_json TEXT, created_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_guard_events_run ON guard_events(run_id, id);
        CREATE INDEX IF NOT EXISTS idx_guard_events_agent ON guard_events(agent_id, level, created_at);
        CREATE TABLE IF NOT EXISTS guard_quarantine(
          kind TEXT NOT NULL, target_id TEXT NOT NULL, reason TEXT NOT NULL,
          created_at TEXT NOT NULL, released_at TEXT,
          active INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(kind, target_id));
        """)
        # ADR-0010 幂等迁移：旧库补列（新库建表已含）。
        cols = {r[1] for r in c.execute("PRAGMA table_info(workflow_steps)").fetchall()}
        for col, ddl in (("decision", "TEXT"), ("skip_reason", "TEXT"),
                         ("selected", "INTEGER NOT NULL DEFAULT 1"),
                         ("visits", "INTEGER NOT NULL DEFAULT 0")):
            if col not in cols:
                c.execute(f"ALTER TABLE workflow_steps ADD COLUMN {col} {ddl}")
        run_cols = {r[1] for r in c.execute("PRAGMA table_info(workflow_runs)").fetchall()}
        if "iterations" not in run_cols:
            c.execute("ALTER TABLE workflow_runs ADD COLUMN iterations INTEGER NOT NULL DEFAULT 0")

    # ---- helpers
    def _next_fencing(self):
        self.conn.execute("UPDATE counters SET value=value+1 WHERE name='fencing'")
        return self.conn.execute("SELECT value FROM counters WHERE name='fencing'").fetchone()[0]

    def _audit(self, task_id, typ, actor, payload=None):
        eid = "evt-" + uuid.uuid4().hex
        cur = self.conn.execute(
            "INSERT INTO audit(event_id,task_id,type,actor,payload,created_at) VALUES(?,?,?,?,?,?)",
            (eid, task_id, typ, actor, json.dumps(payload or {}, sort_keys=True), now_iso()))
        return cur.lastrowid

    def _task_audit_seq(self, task_id):
        row = self.conn.execute("SELECT COALESCE(MAX(seq),0) m FROM audit WHERE task_id=?", (task_id,)).fetchone()
        return int(row["m"])

    def _save_task(self, task: dict):
        lease = task.get("lease") or {}
        self.conn.execute("""INSERT INTO tasks(task_id,data,state,fencing_token,lease_node,lease_expires,checkpoint_seq,result_ref)
          VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET data=excluded.data,state=excluded.state,
          fencing_token=excluded.fencing_token,lease_node=excluded.lease_node,lease_expires=excluded.lease_expires,
          checkpoint_seq=excluded.checkpoint_seq,result_ref=excluded.result_ref""",
          (task["task_id"], canonical(task), task["state"], int(lease.get("fencing_token", 0)),
           lease.get("node_id"), lease.get("expires_at"),
           int((task.get("checkpoint") or {}).get("sequence", -1)) if task.get("checkpoint") else -1,
           task.get("result_ref")))
        task["sequence"] = self._task_audit_seq(task["task_id"])

    def _bump(self, task, typ, actor, payload=None):
        task["updated_at"] = now_iso()
        self._audit(task["task_id"], typ, actor, payload or {"state": task["state"]})
        # sequence mirrors latest audit seq for this task (monotonic per task)
        task["sequence"] = self._task_audit_seq(task["task_id"])
        self._save_task(task)
        task["sequence"] = self._task_audit_seq(task["task_id"])
        return task

    # ---- ADR-0012 Guard -------------------------------------------------
    def _guard_node_stale_seconds(self):
        raw = os.environ.get("AGENT_FLEET_GUARD_NODE_STALE_SECONDS", "")
        try:
            v = int(raw)
            return v if v > 0 else GUARD_DEFAULT_NODE_STALE_SECONDS
        except (TypeError, ValueError):
            return GUARD_DEFAULT_NODE_STALE_SECONDS

    def _guard_evidence_root(self):
        if getattr(self, "evidence_root", None):
            return Path(self.evidence_root)
        env = os.environ.get("AGENT_FLEET_EVIDENCE_ROOT", "")
        if env:
            return Path(env)
        return Path(__file__).resolve().parents[2] / "state" / "evidence"

    def _guard_record(self, actor, level, rule, action, run_id=None, step_id=None,
                      message_id=None, node_id=None, agent_id=None, detail=None):
        """Append a guard_events row + matching guard.* audit (metadata only,
        never body/prompt/secret text). Lock must be held by caller."""
        det = {"rule_version": GUARD_RULE_VERSION}
        if detail:
            det.update(detail)
        self.conn.execute(
            "INSERT INTO guard_events(run_id,step_id,message_id,node_id,agent_id,level,rule,action,detail_json,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (run_id, step_id, message_id, node_id, agent_id, level, rule, action,
             json.dumps(det, sort_keys=True), now_iso()))
        audit_type = {"rejected": "guard.rejected", "paused": "guard.tripped",
                      "failed": "guard.tripped", "quarantined": "guard.quarantined",
                      "resumed": "guard.resumed", "released": "guard.released"}.get(action, "guard.tripped")
        payload = {"level": level, "rule": rule, "action": action,
                   "run_id": run_id, "step_id": step_id, "message_id": message_id,
                   "node_id": node_id, "agent_id": agent_id}
        for k in ("attempt", "count", "pattern"):
            if k in det:
                payload[k] = det[k]
        self._wf_audit(audit_type, actor, payload)

    def _guard_is_quarantined(self, kind, target_id):
        if not target_id:
            return False
        row = self.conn.execute(
            "SELECT active FROM guard_quarantine WHERE kind=? AND target_id=?",
            (kind, str(target_id))).fetchone()
        return bool(row and row["active"])

    def _guard_quarantine(self, kind, target_id, reason, actor="system:guard",
                          run_id=None, step_id=None, detail=None):
        """Idempotent quarantine upsert; returns True when newly quarantined."""
        if not target_id:
            return False
        target_id = str(target_id)
        existing = self.conn.execute(
            "SELECT active FROM guard_quarantine WHERE kind=? AND target_id=?",
            (kind, target_id)).fetchone()
        if existing and existing["active"]:
            return False
        ts = now_iso()
        self.conn.execute(
            """INSERT INTO guard_quarantine(kind,target_id,reason,created_at,released_at,active)
               VALUES(?,?,?,?,NULL,1) ON CONFLICT(kind,target_id) DO UPDATE SET
               reason=excluded.reason, created_at=excluded.created_at,
               released_at=NULL, active=1""",
            (kind, target_id, str(reason), ts))
        self._guard_record(actor, "L3", str(reason), "quarantined", run_id=run_id,
                           step_id=step_id,
                           node_id=target_id if kind == "node" else None,
                           agent_id=target_id if kind == "agent" else None,
                           detail=detail)
        return True

    def _guard_trip_run(self, run_id, rule, actor="system:guard", step_id=None,
                        node_id=None, agent_id=None, message_id=None, detail=None):
        """L2: pause a run (idempotent while already paused/terminal).
        Cancels live step tasks via the existing cancellation flow."""
        row = self._wf_get_run_row(str(run_id)) if run_id else None
        if not row or row["state"] in ("paused", "succeeded", "failed", "cancelled", "cancelling"):
            return False
        for sr in self.conn.execute(
                "SELECT * FROM workflow_steps WHERE run_id=?", (str(run_id),)).fetchall():
            if not sr["task_id"] or sr["state"] not in ("running", "ready", "pending"):
                continue
            try:
                _trow = self.conn.execute(
                    "SELECT state FROM tasks WHERE task_id=?", (sr["task_id"],)).fetchone()
            except Exception:
                _trow = None
            if _trow and _trow["state"] in TERMINAL:
                continue  # already finished (e.g. tripping failure); keep outcome
            if _trow and _trow["state"] == "failed":
                continue  # tripping failure already recorded; never rewrite it
            try:
                    self.cancel_task(sr["task_id"], actor)
            except ApiError:
                pass
        self._wf_set_run_state(str(run_id), "paused",
                               {"code": "guard_tripped", "rule": rule})
        self._guard_record(actor, "L2", rule, "paused", run_id=str(run_id),
                           step_id=step_id, message_id=message_id,
                           node_id=node_id, agent_id=agent_id, detail=detail)
        return True

    def _guard_maybe_quarantine_agent_from_l1(self, agent_id, node_id=None):
        """L3: same agent with >=3 L1 hits in 10 minutes -> quarantine agent."""
        if not agent_id or self._guard_is_quarantined("agent", agent_id):
            return False
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(
                seconds=GUARD_AGENT_L1_WINDOW_SECONDS)).isoformat().replace("+00:00", "Z")
        except Exception:
            return False
        cnt = int(self.conn.execute(
            "SELECT COUNT(*) c FROM guard_events WHERE agent_id=? AND level='L1' AND created_at>=?",
            (str(agent_id), cutoff)).fetchone()["c"])
        if cnt >= GUARD_AGENT_L1_LIMIT:
            return self._guard_quarantine(
                "agent", agent_id, "repeated_l1",
                detail={"count": cnt})
        return False

    def _guard_record_l1(self, actor, rule, run_id=None, step_id=None, message_id=None,
                         node_id=None, agent_id=None, detail=None):
        det = {"pattern": rule} if rule == "sensitive_pattern" and detail is None else detail
        self._guard_record(actor, "L1", rule, "rejected", run_id=run_id, step_id=step_id,
                           message_id=message_id, node_id=node_id, agent_id=agent_id, detail=det)
        try:
            self._guard_maybe_quarantine_agent_from_l1(agent_id, node_id=node_id)
        except Exception:
            pass

    def guard_scan_pending_nodes(self, actor="system:guard"):
        """L3 node staleness sweep (opt-in; called from the scheduler tick).
        Quarantines a node whose adapter_last_seen exceeds the threshold
        while tasks are in-flight/recent. Returns newly quarantined node ids."""
        threshold = self._guard_node_stale_seconds()
        with self.lock:
            try:
                summary = self.map_summary()
            except Exception:
                return []
            now_dt = datetime.now(timezone.utc)
            quarantined = []
            for n in summary.get("nodes", []):
                nid = n.get("node_id")
                if not nid or self._guard_is_quarantined("node", nid):
                    continue
                seen_raw = n.get("adapter_last_seen")
                seen_dt = None
                if seen_raw:
                    try:
                        seen_dt = parse_observed_at(seen_raw)
                    except Exception:
                        seen_dt = None
                stale = (seen_dt is None
                         or (now_dt - seen_dt).total_seconds() > threshold)
                if not stale:
                    continue
                # Condition: in-flight task on this node OR a recent task
                # (created/updated within GUARD_NODE_RECENT_TASK_SECONDS).
                has_task = False
                cutoff = (now_dt - timedelta(seconds=GUARD_NODE_RECENT_TASK_SECONDS)).isoformat().replace("+00:00", "Z")
                rows = self.conn.execute(
                    "SELECT data FROM tasks ORDER BY rowid DESC LIMIT 500").fetchall()
                for r in rows:
                    try:
                        t = json.loads(r["data"])
                    except Exception:
                        continue
                    tgt = t.get("target") or {}
                    lease = t.get("lease") or {}
                    if tgt.get("node_id") != nid and lease.get("node_id") != nid:
                        continue
                    if t.get("state") in ACTIVE_TASK_STATES:
                        has_task = True
                        break
                    stamp = str(t.get("updated_at") or t.get("created_at") or "")
                    if stamp and stamp >= cutoff:
                        has_task = True
                        break
                if not has_task:
                    continue
                if self._guard_quarantine("node", nid, "node_stale",
                                           detail={"stale_seconds": threshold}):
                    quarantined.append(nid)
            self.conn.commit()
            return quarantined

    def list_guard_events(self, run_id=None, limit=50):
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 500):
            err(400, "invalid_request", "invalid limit")
        with self.lock:
            if run_id:
                rows = self.conn.execute(
                    "SELECT * FROM guard_events WHERE run_id=? ORDER BY id DESC LIMIT ?",
                    (str(run_id), limit)).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM guard_events ORDER BY id DESC LIMIT ?",
                    (limit,)).fetchall()
            items = []
            for r in rows:
                try:
                    det = json.loads(r["detail_json"]) if r["detail_json"] else {}
                except Exception:
                    det = {}
                items.append({"id": int(r["id"]), "run_id": r["run_id"], "step_id": r["step_id"],
                              "message_id": r["message_id"], "node_id": r["node_id"],
                              "agent_id": r["agent_id"], "level": r["level"], "rule": r["rule"],
                              "action": r["action"], "detail": det, "created_at": r["created_at"]})
            return {"items": items}

    def list_guard_quarantine(self):
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM guard_quarantine ORDER BY kind, target_id").fetchall()
            items = [{"kind": r["kind"], "target_id": r["target_id"], "reason": r["reason"],
                      "created_at": r["created_at"], "released_at": r["released_at"],
                      "active": bool(r["active"])} for r in rows]
            return {"items": items}

    def resume_workflow_run(self, run_id, actor):
        with self.lock:
            row = self._wf_get_run_row(str(run_id))
            if not row:
                err(404, "not_found", "workflow run not found")
            if row["state"] != "paused":
                err(409, "invalid_state_conflict", "only a paused run can be resumed")
            # Re-dispatch: cancelled step tasks are detached; failed steps
            # re-ready for a fresh attempt (attempt increments on launch).
            for sr in self.conn.execute(
                    "SELECT * FROM workflow_steps WHERE run_id=?", (str(run_id),)).fetchall():
                if sr["state"] == "cancelled" and sr["task_id"]:
                    self._wf_set_step(str(run_id), sr["step_id"], state="ready",
                                      task_id=None, result_ref=None)
                elif sr["state"] == "failed":
                    self._wf_set_step(str(run_id), sr["step_id"], state="ready",
                                      task_id=None, result_ref=None)
                elif sr["task_id"]:
                    # Step mirrored as still-running but its task already
                    # failed/done/cancelled (tripped mid-flight): detach a
                    # failed tripping task for a fresh attempt; leave live
                    # leases (pending/leased/running/checkpointed) alone.
                    _trow = self.conn.execute(
                        "SELECT state FROM tasks WHERE task_id=?", (sr["task_id"],)).fetchone()
                    if _trow and _trow["state"] == "failed":
                        self._wf_set_step(str(run_id), sr["step_id"], state="ready",
                                          task_id=None, result_ref=None)
            self._wf_set_run_state(str(run_id), "running", None)
            self.conn.execute("UPDATE workflow_runs SET error=NULL WHERE run_id=?", (str(run_id),))
            self._guard_record(actor, "L2", "manual_resume", "resumed", run_id=str(run_id))
            self.conn.commit()
            return self._wf_public_run(str(run_id))

    def release_guard_quarantine(self, kind, target_id, actor):
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM guard_quarantine WHERE kind=? AND target_id=?",
                (kind, str(target_id))).fetchone()
            if not row:
                if kind == "agent":
                    arow = self.conn.execute(
                        "SELECT agent_id FROM agents WHERE agent_id=?", (str(target_id),)).fetchone()
                    if not arow:
                        err(404, "not_found", "agent not found")
                else:
                    arow = self.conn.execute(
                        "SELECT agent_id FROM agents WHERE node_id=? LIMIT 1", (str(target_id),)).fetchone()
                    if not arow:
                        err(404, "not_found", "node not found")
                return {"kind": kind, "target_id": str(target_id), "released": False}
            if not row["active"]:
                return {"kind": kind, "target_id": str(target_id), "reason": row["reason"],
                        "created_at": row["created_at"], "released_at": row["released_at"],
                        "active": False, "released": False}
            ts = now_iso()
            self.conn.execute(
                "UPDATE guard_quarantine SET active=0, released_at=? WHERE kind=? AND target_id=?",
                (ts, kind, str(target_id)))
            self._guard_record(actor, "L3", row["reason"], "released",
                               node_id=str(target_id) if kind == "node" else None,
                               agent_id=str(target_id) if kind == "agent" else None)
            self.conn.commit()
            return {"kind": kind, "target_id": str(target_id), "reason": row["reason"],
                    "created_at": row["created_at"], "released_at": ts,
                    "active": False, "released": True}

    def get_task_row(self, task_id):
        row = self.conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return row

    def get_task(self, task_id):
        row = self.get_task_row(task_id)
        if not row:
            err(404, "not_found", "task not found")
        return json.loads(row["data"])

    # ---- agents
    def register_agent(self, card, if_match, actor):
        with self.lock:
            valid_agent_card(card)
            agent_id = card["agent_id"]
            row = self.conn.execute("SELECT * FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
            if row is None:
                if if_match:
                    err(409, "version_conflict", "new AgentCard must not carry If-Match")
                ver_num = int(str(card["version"]).split("-v")[1])
                if ver_num != 1:
                    # Normalize: server-owned version starts at card-v1 on create.
                    card = dict(card)
                    card["version"] = "card-v1"
                    card["card_hash"] = card_hash(card)
                    ver_num = 1
                card["updated_at"] = now_iso()
                self.conn.execute("INSERT INTO agents(agent_id,node_id,data,version_num,status_observed_at) VALUES(?,?,?,?,?)",
                                  (agent_id, card["node_id"], canonical(card), ver_num, None))
                self._audit(None, "agent.registered", actor, {"agent_id": agent_id})
                self.conn.commit()
                return dict(card), 201
            existing = json.loads(row["data"])
            if not if_match:
                err(409, "version_conflict", "update requires If-Match")
            if if_match != existing["version"]:
                err(409, "version_conflict", "If-Match does not equal current version")
            # node binding: updates keep original node_id (card_hash covers node_id too)
            if card["node_id"] != existing["node_id"]:
                err(403, "node_binding_mismatch", "AgentCard node_id is immutable after registration")
            ver_num = int(existing["version"].split("-v")[1]) + 1
            new_card = dict(card)
            new_card["version"] = f"card-v{ver_num}"
            # status/updated_at are server-maintained in SPEC; preserve existing status on config update
            new_card["status"] = existing["status"]
            new_card["updated_at"] = now_iso()
            new_card["card_hash"] = card_hash(new_card)
            self.conn.execute("UPDATE agents SET node_id=?,data=?,version_num=? WHERE agent_id=?",
                              (new_card["node_id"], canonical(new_card), ver_num, agent_id))
            self._audit(None, "agent.updated", actor, {"agent_id": agent_id, "version": new_card["version"]})
            self.conn.commit()
            return new_card, 200

    # ---- live node-connection calibration (nodeprobe.py) ----
    def _probe_connection(self, node_id):
        """Return {connection, observed_at, source} or None when no probe.

        Any probe exception degrades to unknown (never raises into reads,
        never reuses a stale cached observation as fresh)."""
        probe = getattr(self, "node_probe", None)
        if probe is None:
            return None
        try:
            info = probe.get_node_connection(node_id)
        except Exception:
            return {"connection": "unknown", "observed_at": None, "source": "gateway"}
        if not isinstance(info, dict) or info.get("connection") not in ("connected", "disconnected", "unknown"):
            return {"connection": "unknown", "observed_at": None, "source": "gateway"}
        return {"connection": info["connection"],
                "observed_at": info.get("observed_at"),
                "source": info.get("source") or "gateway"}

    @staticmethod
    def _availability(logical_status, connection):
        """Effective availability: logical status calibrated by live connection.

        disconnected -> offline (whatever the card claims); unknown ->
        unknown; connected -> the card status unchanged."""
        if connection == "disconnected":
            return "offline"
        if connection == "unknown":
            return "unknown"
        return logical_status

    def _calibrate_card(self, card, cache=None):
        """Return a copy of *card* with node_connection/node_observed_at/
        availability added. The stored logical ``status`` never changes.
        Without a probe these fields are None and availability=status."""
        out = dict(card)
        node_id = card.get("node_id")
        if cache is not None and node_id in cache:
            info = cache[node_id]
        else:
            info = self._probe_connection(node_id)
        if info is None:
            out["node_connection"] = None
            out["node_observed_at"] = None
            out["availability"] = card.get("status")
            return out
        if cache is not None:
            cache[node_id] = info
        out["node_connection"] = info["connection"]
        out["node_observed_at"] = info.get("observed_at")
        out["availability"] = self._availability(card.get("status"), info["connection"])
        return out

    def _require_node_available(self, node_id):
        """Dispatch gate: with a probe configured, a dedicated target node
        that is disconnected/unknown rejects with 409 node_unavailable
        (carrying node_id, nothing secret). No probe -> no gate."""
        info = self._probe_connection(node_id)
        if info is None:
            return
        if info["connection"] != "connected":
            raise _node_unavailable(node_id, info["connection"])

    def get_agent(self, agent_id):
        row = self.conn.execute("SELECT data FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
        if not row:
            err(404, "not_found", "agent not found")
        return self._calibrate_card(json.loads(row["data"]))

    def list_agent_active_tasks(self, agent_id):
        """Control-plane active-task summaries for one agent.

        Backs GET /v1/agents/{id}/active-tasks. Read-only and minimal: only
        tasks in ACTIVE_TASK_STATES whose target (or current lease) names
        *agent_id* are returned, as safe summaries carrying
        task_id/state/sequence/timestamps/lease.fencing_token, a truncated
        checkpoint summary and a truncated text preview of the input. Full
        input payloads, credentials and tokens are never returned. Unknown
        agent -> 404 (same as get_agent). No ledger mutation (no
        lease-expiry sweep, no audit writes), mirroring
        list_node_active_tasks.
        """
        with self.lock:
            row = self.conn.execute("SELECT data FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
            if not row:
                err(404, "not_found", "agent not found")
            ph = ",".join("?" for _ in ACTIVE_TASK_STATES)
            rows = self.conn.execute(
                f"SELECT data FROM tasks WHERE state IN ({ph}) ORDER BY task_id",
                ACTIVE_TASK_STATES).fetchall()
            out = []
            for r in rows:
                try:
                    task = json.loads(r["data"])
                except Exception:
                    continue
                target = task.get("target") if isinstance(task.get("target"), dict) else {}
                lease = task.get("lease") if isinstance(task.get("lease"), dict) else {}
                if target.get("agent_id") != agent_id and lease.get("agent_id") != agent_id:
                    continue
                cp = task.get("checkpoint") if isinstance(task.get("checkpoint"), dict) else None
                checkpoint = None
                if cp:
                    checkpoint = {
                        "checkpoint_id": cp.get("checkpoint_id"),
                        "sequence": cp.get("sequence"),
                        "created_at": cp.get("created_at"),
                    }
                    if isinstance(cp.get("summary"), str) and cp.get("summary"):
                        checkpoint["summary"] = _truncate_preview(cp["summary"])
                out.append({
                    "task_id": task.get("task_id"),
                    "state": task.get("state"),
                    "sequence": task.get("sequence") if isinstance(task.get("sequence"), int) else 0,
                    "created_at": task.get("created_at"),
                    "updated_at": task.get("updated_at"),
                    "lease": {"fencing_token": lease.get("fencing_token")},
                    "checkpoint": checkpoint,
                    "input_preview": _input_preview(task.get("input")),
                })
            return {"agent_id": agent_id, "tasks": out}

    def list_agents(self, node_id=None, capability=None, status=None, limit=50, cursor=None):
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 200):
            err(400, "invalid_request", "invalid limit")
        if cursor is not None and cursor != "":
            if not isinstance(cursor, str) or not re.fullmatch(r"\d+", cursor):
                err(400, "invalid_request", "invalid cursor")
            start = int(cursor)
        else:
            start = 0
        rows = self.conn.execute("SELECT data FROM agents ORDER BY agent_id").fetchall()
        cache = {}
        items = [self._calibrate_card(json.loads(r["data"]), cache) for r in rows]
        if node_id:
            items = [a for a in items if a["node_id"] == node_id]
        if capability:
            items = [a for a in items if capability in a.get("capabilities", [])]
        if status:
            items = [a for a in items if a["status"] == status]
        page = items[start:start + limit]
        nxt = str(start + limit) if start + limit < len(items) else None
        return {"items": page, "next_cursor": nxt}

    def update_agent_status(self, agent_id, status, observed_at, node_id_auth):
        with self.lock:
            if status not in AGENT_STATUSES:
                err(400, "invalid_request", "invalid status")
            row = self.conn.execute("SELECT * FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
            if not row:
                err(404, "not_found", "agent not found")
            card = json.loads(row["data"])
            if card["node_id"] != node_id_auth:
                err(403, "forbidden", "node identity does not own this AgentCard")
            dt = parse_observed_at(observed_at)
            prev_obs = row["status_observed_at"]
            if prev_obs:
                try:
                    prev_dt = parse_observed_at(prev_obs)
                except ApiError:
                    prev_dt = None
                if prev_dt is not None and dt < prev_dt:
                    err(409, "stale_status_heartbeat", "heartbeat is older than last applied heartbeat")
            prev_status = card.get("status")
            card["status"] = status
            # updated_at is server-maintained; do not recompute card_hash (status excluded)
            card["updated_at"] = now_iso()
            self.conn.execute("UPDATE agents SET data=?,status_observed_at=? WHERE agent_id=?",
                              (canonical(card), dt.isoformat().replace("+00:00", "Z"), agent_id))
            # Heartbeat freshness (status/status_observed_at above) is
            # updated on every report, but the agent.status audit event
            # is written only on a genuine status change.  Adapters
            # re-report busy/online(standby) every heartbeat cycle, so
            # auditing repeats would flood the audit trail (dozens of
            # cards x every 30s) without recording any new information.
            if prev_status != status:
                self._audit(None, "agent.status", f"node:{node_id_auth}", {"agent_id": agent_id, "status": status})
            self.conn.commit()
            return card

    def map_summary(self):
        rows = self.conn.execute("SELECT data,status_observed_at FROM agents").fetchall()
        cache = {}
        cards = [self._calibrate_card(json.loads(r["data"]), cache) for r in rows]
        # Adapter heartbeat visibility: last status observation per node,
        # plus self-refreshed credential issuance, lets the map distinguish
        # "Gateway connected but adapter silent" from a healthy idle node.
        # All parsing is fault-tolerant: a bad timestamp degrades to stale
        # instead of failing the whole summary.
        adapter_last_seen = {}
        observed_by_node = {}
        for r in rows:
            try:
                card = json.loads(r["data"])
            except Exception:
                continue
            nid = card.get("node_id")
            seen = r["status_observed_at"]
            if nid and seen:
                observed_by_node.setdefault(nid, []).append(seen)
        try:
            cred_rows = self.conn.execute(
                "SELECT node_id,issued_by,issued_at,expires_at FROM node_credentials "
                "WHERE revoked_at IS NULL").fetchall()
        except Exception:
            cred_rows = []
        credential_expires_at = {}
        issued_by_node = {}
        for cr in cred_rows:
            try:
                nid = cr["node_id"]
                # expires_at values are ISO-Z strings; max() is chronological
                # for a single consistent format, so plain string max is safe
                # (and fault-tolerant) here.
                exp = cr["expires_at"]
                if exp and (nid not in credential_expires_at
                            or str(exp) > str(credential_expires_at[nid])):
                    credential_expires_at[nid] = exp
                # Adapter heartbeat evidence from credentials: only the
                # node's own self-refresh issuances (issued_by=node:<id>).
                if cr["issued_by"] == f"node:{nid}":
                    issued_by_node.setdefault(nid, []).append(cr["issued_at"])
            except Exception:
                continue
        now_dt = datetime.now(timezone.utc)

        def _parse_iso(raw):
            try:
                return parse_observed_at(raw)
            except Exception:
                return None

        candidates = dict(observed_by_node)
        for nid, stamps in issued_by_node.items():
            candidates.setdefault(nid, []).extend(stamps)
        for nid, stamps in candidates.items():
            parsed = [(dt, raw) for raw in stamps
                      if (dt := _parse_iso(raw)) is not None]
            if parsed:
                best_dt, best_raw = max(parsed, key=lambda p: p[0])
                adapter_last_seen[nid] = best_dt.isoformat().replace("+00:00", "Z")
        # Map counts use effective availability, never raw logical status.
        counts = {"online": 0, "busy": 0, "offline": 0, "draining": 0, "unknown": 0}
        nodes = {}
        for c in cards:
            avail = c.get("availability") or c["status"]
            counts[avail] = counts.get(avail, 0) + 1
            n = nodes.setdefault(c["node_id"], {"node_id": c["node_id"], "node_display_name": c.get("node_display_name"), "registered_total": 0, "online": 0, "busy": 0, "offline": 0, "draining": 0, "unknown": 0, "connection": "unknown", "observed_at": None, "adapter_last_seen": None, "adapter_stale": True, "credential_expires_at": None})
            if not n.get("node_display_name") and c.get("node_display_name"):
                n["node_display_name"] = c["node_display_name"]
            n["registered_total"] += 1
            n[avail] = n.get(avail, 0) + 1
            # Per-node connection/observed_at: first calibrated card wins
            # (all cards on a node share one probe observation via cache).
            if n.get("connection") == "unknown":
                n["connection"] = c.get("node_connection") or "unknown"
                n["observed_at"] = c.get("node_observed_at")
        for n in nodes.values():
            seen = adapter_last_seen.get(n["node_id"])
            n["adapter_last_seen"] = seen
            seen_dt = _parse_iso(seen) if seen else None
            n["adapter_stale"] = bool(
                seen_dt is None
                or (now_dt - seen_dt).total_seconds() > ADAPTER_STALE_SECONDS)
            n["credential_expires_at"] = credential_expires_at.get(n["node_id"])
        return {"registered_total": len(cards), **counts, "nodes": sorted(nodes.values(), key=lambda x: x["node_id"])}

    # ---- tasks
    def create_task(self, req, actor, workflow=None):
        if workflow is not None:
            if isinstance(req, dict):
                req = dict(req)
                req["workflow"] = workflow
            validate_create_task(req, allow_workflow=True)
        else:
            validate_create_task(req)
        with self.lock:
            # ADR-0012 L3: quarantined dedicated target gets no new task.
            if req.get("mode") == "dedicated":
                _tgt = req.get("target") or {}
                if self._guard_is_quarantined("node", str(_tgt.get("node_id") or "")) \
                        or self._guard_is_quarantined("agent", str(_tgt.get("agent_id") or "")):
                    err(409, "node_unavailable",
                        f"node {_tgt.get('node_id')} is quarantined; dedicated dispatch rejected",
                        retryable=True)
            # Dispatch gate (before idempotency/task creation): a dedicated
            # task to an explicitly disconnected/unknown node is rejected
            # and no task is created. Generic tasks stay unpinned here;
            # claim still re-checks the claiming node below.
            if req.get("mode") == "dedicated":
                target_node = (req.get("target") or {}).get("node_id")
                if target_node:
                    self._require_node_available(str(target_node))
            req_hash = sha256_hex(canonical(req))
            existing = self.conn.execute("SELECT * FROM idempotency WHERE actor=? AND idem_key=?",
                                         (actor, req["idempotency_key"])).fetchone()
            if existing:
                if existing["request_hash"] != req_hash:
                    err(409, "idempotency_conflict", "idempotency_key reused with different payload")
                return self.get_task(existing["task_id"]), 200
            ts = now_iso()
            task_id = "task-" + uuid.uuid4().hex
            task = {
                "task_id": task_id, "idempotency_key": req["idempotency_key"], "mode": req["mode"],
                "target": req["target"], "input": req["input"], "acceptance": req["acceptance"],
                "budget": req["budget"], "permission_scope": req["permission_scope"],
                "permission_catalog_version": CATALOG_VERSION, "state": "pending",
                "sequence": 0, "created_at": ts, "updated_at": ts,
            }
            if workflow is not None:
                task["workflow"] = {"run_id": workflow["run_id"], "step_id": workflow["step_id"], "attempt": workflow["attempt"]}
            self.conn.execute("INSERT INTO tasks(task_id,data,state,fencing_token,checkpoint_seq) VALUES(?,?,?,?,?)",
                              (task_id, canonical(task), "pending", 0, -1))
            self.conn.execute("INSERT INTO idempotency(actor,idem_key,request_hash,task_id) VALUES(?,?,?,?)",
                              (actor, req["idempotency_key"], req_hash, task_id))
            self._audit(task_id, "task.created", actor, {"mode": task["mode"]})
            task["sequence"] = self._task_audit_seq(task_id)
            self._save_task(task)
            task["sequence"] = self._task_audit_seq(task_id)
            self.conn.commit()
            return task, 202

    def claim_tasks(self, node_id, capabilities, max_tasks, node_auth):
        if node_id != node_auth:
            err(403, "forbidden", "authenticated node_id does not match request node_id")
        if not isinstance(capabilities, list) or any(not isinstance(c, str) or len(c) > 64 for c in capabilities):
            err(400, "invalid_request", "capabilities must be an array of strings")
        if isinstance(max_tasks, bool) or not isinstance(max_tasks, int) or not (1 <= max_tasks <= 100):
            err(400, "invalid_request", "invalid max_tasks")
        with self.lock:
            # ADR-0012 L3: quarantined node claims nothing (existing leases
            # are untouched until they finish; paused runs re-dispatch only
            # after release).
            if self._guard_is_quarantined("node", str(node_id)):
                return []
            # Claim gate: re-check live connection at claim time so a task
            # created while the node was up cannot be claimed after shutdown.
            self._require_node_available(str(node_id))
            now = datetime.now(timezone.utc)
            # Expire stale leases for generic tasks -> pending (re-claimable); dedicated stay frozen unless expired+same node? SPEC: dedicated must not silently migrate; expiry returns to pending but only same node/agent can claim.
            rows = self.conn.execute("SELECT * FROM tasks WHERE state IN ('leased','running','checkpointed','cancelling')").fetchall()
            for r in rows:
                t = json.loads(r["data"])
                exp = (t.get("lease") or {}).get("expires_at")
                if exp and t["state"] != "cancelling":
                    try:
                        exp_dt = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
                    except ValueError:
                        continue
                    if exp_dt <= now:
                        t["state"] = "pending"
                        t.pop("lease", None)
                        self._bump(t, "task.lease_expired", "system:lease-expiry", {})
            rows = self.conn.execute("SELECT * FROM tasks WHERE state='pending'").fetchall()
            rows = sorted(rows, key=lambda r: (json.loads(r["data"]).get("created_at", ""), r["task_id"]))
            claimed = []
            _quarantined_agents = set()
            for r in rows:
                if len(claimed) >= max_tasks:
                    break
                t = json.loads(r["data"])
                target = t.get("target") or {}
                # ADR-0012 L3: a quarantined agent never receives new tasks.
                _tgt_agent = target.get("agent_id") if isinstance(target, dict) else None
                if _tgt_agent:
                    if _tgt_agent not in _quarantined_agents:
                        _quarantined_agents.add(_tgt_agent)
                    if self._guard_is_quarantined("agent", _tgt_agent):
                        continue
                if t["mode"] == "dedicated":
                    if target.get("node_id") != node_id:
                        continue
                    # Dedicated: target.node_id (+ agent_id) is the strict
                    # routing pin; required_capabilities is a display/search
                    # label copied from the agent card and must NOT gate
                    # claiming (node-reported caps are node-level, e.g.
                    # ["research"], while the card may say "orchestration").
                    # Gating here left dedicated tasks pending forever.
                    # The task still cannot migrate: only the named node
                    # can claim it. Generic tasks keep the capability filter.
                else:
                    if target.get("node_id") and target.get("node_id") != node_id:
                        continue
                    req_caps = target.get("required_capabilities") or []
                    if req_caps and not set(req_caps) <= set(capabilities):
                        continue
                fence = self._next_fencing()
                expires = (now + timedelta(seconds=self.lease_seconds)).isoformat().replace("+00:00", "Z")
                lease = {"node_id": node_id, "fencing_token": fence, "expires_at": expires}
                if t["mode"] == "dedicated" and target.get("agent_id"):
                    lease["agent_id"] = target["agent_id"]
                elif target.get("agent_id"):
                    lease["agent_id"] = target["agent_id"]
                t["lease"] = lease
                t["state"] = "leased"
                self._bump(t, "task.claimed", f"node:{node_id}", {"fencing_token": fence})
                claimed.append(t)
            self.conn.commit()
            return claimed

    def get_task_for_node(self, task_id, node_auth, fencing_token):
        """ADR-0004: node-readable task state for the current lease owner only.

        Non-owner -> 404 (no existence leak); owner with stale/mismatched
        fencing -> 409 stale_fencing_token.
        """
        with self.lock:
            row = self.get_task_row(task_id)
            if row is None:
                err(404, "not_found", "task not found")
            task = json.loads(row["data"])
            lease = task.get("lease") or {}
            if lease.get("node_id") != node_auth:
                err(404, "not_found", "task not found")
            if int(fencing_token) != int(lease.get("fencing_token", 0)):
                err(409, "stale_fencing_token", "fencing token is stale or mismatched")
            return task

    def list_node_active_tasks(self, node_id):
        """Node-scoped active-task summaries for status heartbeats (ADR-0006).

        Only tasks in ('leased','running','checkpointed','cancelling') whose
        current lease belongs to *node_id* are returned, as minimal
        summaries (task_id/state/agent_id/fencing_token).  Task input,
        credentials and full task payloads are never included.  agent_id
        comes from target.agent_id and may be None for generic tasks that
        do not name an agent.  The result is read-only: it never mutates
        the ledger (no lease-expiry sweep, no audit writes).
        """
        with self.lock:
            rows = self.conn.execute(
                "SELECT data FROM tasks WHERE state IN "
                "('leased','running','checkpointed','cancelling') "
                "AND lease_node=? ORDER BY task_id", (str(node_id),)).fetchall()
            out = []
            for r in rows:
                task = json.loads(r["data"])
                lease = task.get("lease") or {}
                if lease.get("node_id") != str(node_id):
                    continue  # defensive: lease_node column mirrors lease.node_id
                target = task.get("target") or {}
                agent_id = target.get("agent_id") if isinstance(target, dict) else None
                out.append({
                    "task_id": task.get("task_id"),
                    "state": task.get("state"),
                    "agent_id": agent_id if isinstance(agent_id, str) and agent_id else None,
                    "fencing_token": lease.get("fencing_token"),
                })
            return out

    def _check_lease(self, task, node_auth, fencing_token):
        lease = task.get("lease") or {}
        if not lease:
            err(409, "terminal_state_conflict" if task["state"] in TERMINAL else "invalid_state_conflict", "task has no active lease")
        if lease.get("node_id") != node_auth:
            err(403, "forbidden", "node identity does not own this lease")
        if int(fencing_token) != int(lease.get("fencing_token", 0)):
            err(409, "stale_fencing_token", "fencing token is stale or mismatched")

    def report_checkpoint(self, task_id, req, node_auth):
        for f in ("checkpoint_id", "sequence", "fencing_token", "summary"):
            if f not in req:
                err(400, "invalid_request", f"missing field: {f}")
        if not isinstance(req["sequence"], int) or req["sequence"] < 0:
            err(400, "invalid_request", "invalid sequence")
        if not isinstance(req["fencing_token"], int) or req["fencing_token"] < 1:
            err(400, "invalid_request", "invalid fencing_token")
        if len(str(req["summary"])) > 2000:
            err(400, "invalid_request", "summary too long")
        with self.lock:
            task = self.get_task(task_id)
            # Replay check first (same checkpoint_id + same sequence/summary)
            existing = self.conn.execute("SELECT * FROM checkpoints WHERE task_id=? AND checkpoint_id=?",
                                         (task_id, str(req["checkpoint_id"]))).fetchone()
            if existing:
                if int(existing["sequence"]) == int(req["sequence"]) and (existing["summary"] or "") == str(req["summary"]):
                    # Replay is still lease-bound: verify original lease node+fencing first.
                    self._check_lease(task, node_auth, req["fencing_token"])
                    cp = {"checkpoint_id": existing["checkpoint_id"], "sequence": int(existing["sequence"]),
                          "created_at": existing["created_at"], "summary": existing["summary"] or ""}
                    return {"accepted": True, "replayed": True, "checkpoint": cp}
                err(409, "checkpoint_id_conflict", "checkpoint_id reused with different content")
            if task["state"] in TERMINAL:
                err(409, "terminal_state_conflict", "task is terminal")
            if task["state"] not in ("running", "checkpointed"):
                err(409, "invalid_state_conflict", f"cannot checkpoint from {task['state']}")
            self._check_lease(task, node_auth, req["fencing_token"])
            cur_seq = int(task.get("checkpoint", {}).get("sequence", -1)) if task.get("checkpoint") else -1
            if int(req["sequence"]) <= cur_seq:
                err(409, "stale_checkpoint_sequence", "checkpoint sequence is not newer than last accepted")
            ts = now_iso()
            self.conn.execute("INSERT INTO checkpoints(task_id,checkpoint_id,sequence,summary,created_at) VALUES(?,?,?,?,?)",
                              (task_id, str(req["checkpoint_id"]), int(req["sequence"]), str(req["summary"]), ts))
            task["checkpoint"] = {"checkpoint_id": str(req["checkpoint_id"]), "sequence": int(req["sequence"]),
                                  "created_at": ts, "summary": str(req["summary"])}
            task["state"] = "checkpointed"
            self._bump(task, "task.checkpointed", f"node:{node_auth}", {"checkpoint_id": req["checkpoint_id"], "sequence": req["sequence"]})
            self.conn.commit()
            return {"accepted": True, "replayed": False, "checkpoint": task["checkpoint"]}

    def submit_result(self, task_id, req, node_auth):
        for f in ("fencing_token", "result_ref"):
            if f not in req:
                err(400, "invalid_request", f"missing field: {f}")
        if not (1 <= len(str(req["result_ref"])) <= 1024):
            err(400, "invalid_request", "invalid result_ref")
        extra = set(req) - {"fencing_token", "result_ref", "summary", "decision"}
        if extra:
            err(400, "invalid_request", f"unknown fields: {sorted(extra)}")
        decision = req.get("decision")
        if decision is not None and not (isinstance(decision, str) and 1 <= len(decision) <= 32):
            err(400, "invalid_request", "invalid decision")
        with self.lock:
            task = self.get_task(task_id)
            # ADR-0010：带 _fleet_decision 的任务，decision 必须在 allowed
            # 内；不带该字段的任务传 decision 一律拒绝（适配器不应上报）。
            # 校验在状态变更前完成，400 不改任务。
            fleet_dec = ((task.get("input") or {}).get(WF_STEP_DECISION_KEY)
                         if isinstance(task.get("input"), dict) else None)
            allowed_dec = fleet_dec.get("allowed") if isinstance(fleet_dec, dict) else None
            if decision is not None:
                if not allowed_dec or decision not in allowed_dec:
                    err(400, "invalid_decision", "decision is not in the allowed set for this task")
            if fleet_dec is not None and decision is None and allowed_dec:
                pass  # 允许缺省：控制面用 summary 规则/default 兜底
            if task["state"] == "done":
                # Replay must prove original lease ownership before returning the task.
                self._check_lease(task, node_auth, req["fencing_token"])
                if task.get("result_ref") == str(req["result_ref"]):
                    return task  # idempotent replay
                err(409, "result_conflict", "task already completed with different result_ref")
            if task["state"] in TERMINAL:
                err(409, "terminal_state_conflict", "task is terminal")
            if task["state"] not in ("running", "checkpointed"):
                err(409, "invalid_state_conflict", f"cannot submit result from {task['state']}")
            self._check_lease(task, node_auth, req["fencing_token"])
            task["result_ref"] = str(req["result_ref"])
            if decision is not None:
                task["decision"] = decision
            task["state"] = "done"
            # Keep lease snapshot? Schema: lease required only for leased/running/checkpointed/cancelling; done may keep or drop. Drop to keep done minimal? Keep for auditability of owner - schema allows lease in done. Keep it.
            self._bump(task, "task.done", f"node:{node_auth}", {"result_ref": task["result_ref"]})
            # ADR-0012 L1: a workflow step's checkpoint summary carrying a
            # high-confidence secret pattern trips the run (L2). The task
            # stays done; the run pauses for approver review. The matched
            # text is never copied into audit/guard detail.
            _wf = task.get("workflow") if isinstance(task.get("workflow"), dict) else None
            _cp = task.get("checkpoint") if isinstance(task.get("checkpoint"), dict) else None
            if _wf and _cp and isinstance(_cp.get("summary"), str):
                _hit = _guard_scan_text(_cp["summary"])
                if _hit:
                    _tgt = task.get("target") or {}
                    self._guard_record("system:guard", "L1", "sensitive_pattern", "rejected",
                                       run_id=_wf.get("run_id"), step_id=_wf.get("step_id"),
                                       node_id=node_auth, agent_id=_tgt.get("agent_id"),
                                       detail={"pattern": _hit})
                    self._guard_trip_run(_wf.get("run_id"), "sensitive_pattern",
                                         step_id=_wf.get("step_id"), node_id=node_auth,
                                         agent_id=_tgt.get("agent_id"),
                                         detail={"pattern": _hit})
                    try:
                        self._guard_maybe_quarantine_agent_from_l1(_tgt.get("agent_id"), node_id=node_auth)
                    except Exception:
                        pass
            self.conn.commit()
            return task

    def cancel_task(self, task_id, actor):
        with self.lock:
            task = self.get_task(task_id)
            if task["state"] in TERMINAL:
                err(409, "terminal_state_conflict", "task is terminal")
            if task["state"] == "pending":
                task["state"] = "cancelled"
                task.pop("lease", None)
            elif task["state"] in ("leased", "running", "checkpointed"):
                task["state"] = "cancelling"
            elif task["state"] == "cancelling":
                return task  # already cancelling, idempotent
            elif task["state"] in ("failed", "retrying"):
                task["state"] = "cancelled"
                task.pop("lease", None)
            else:
                err(409, "invalid_state_conflict", f"cannot cancel from {task['state']}")
            self._bump(task, "task.cancel_requested", actor, {"state": task["state"]})
            self.conn.commit()
            return task

    def cancellation_ack(self, task_id, req, node_auth):
        for f in ("fencing_token", "outcome"):
            if f not in req:
                err(400, "invalid_request", f"missing field: {f}")
        if req["outcome"] not in ("stopped", "not_started"):
            err(400, "invalid_request", "invalid outcome")
        with self.lock:
            task = self.get_task(task_id)
            if task["state"] == "cancelled":
                # Replay must prove original lease ownership before returning the task.
                if task.get("lease"):
                    self._check_lease(task, node_auth, req["fencing_token"])
                else:
                    err(409, "invalid_state_conflict", "task was cancelled without a lease; nothing to acknowledge")
                return task  # idempotent replay
            if task["state"] in TERMINAL:
                err(409, "terminal_state_conflict", "task is terminal")
            if task["state"] != "cancelling":
                err(409, "invalid_state_conflict", "task is not cancelling")
            self._check_lease(task, node_auth, req["fencing_token"])
            task["state"] = "cancelled"
            self._bump(task, "task.cancellation_ack", f"node:{node_auth}", {"outcome": req["outcome"]})
            self.conn.commit()
            return task

    def retry_task(self, task_id, actor):
        with self.lock:
            task = self.get_task(task_id)
            if task["state"] in TERMINAL:
                err(409, "terminal_state_conflict", "task is terminal")
            if task["state"] not in ("failed", "retrying"):
                err(409, "invalid_state_conflict", f"cannot retry from {task['state']}")
            task["state"] = "pending"
            task.pop("lease", None)
            self._bump(task, "task.retry_requested", actor, {})
            self.conn.commit()
            return task

    # HTTP wiring is in app.py: POST /v1/tasks/{id}/running and /failed
    # (ADR-0003 / D-09, D-10). These Store methods back those endpoints.
    def mark_running(self, task_id, node_auth, fencing_token):
        if isinstance(fencing_token, bool) or not isinstance(fencing_token, int) or fencing_token < 1:
            err(400, "invalid_request", "invalid fencing_token")
        with self.lock:
            task = self.get_task(task_id)
            if task["state"] == "running":
                self._check_lease(task, node_auth, fencing_token)
                return task
            if task["state"] in TERMINAL or task["state"] in ("failed", "retrying", "pending", "cancelling"):
                err(409, "terminal_state_conflict" if task["state"] in TERMINAL else "invalid_state_conflict",
                    f"cannot start from {task['state']}")
            if task["state"] not in ("leased", "checkpointed"):
                err(409, "invalid_state_conflict", f"cannot start from {task['state']}")
            self._check_lease(task, node_auth, fencing_token)
            task["state"] = "running"
            self._bump(task, "task.running", f"node:{node_auth}", {})
            self.conn.commit()
            return task

    def mark_failed(self, task_id, node_auth, fencing_token, error=None, **kw):
        # kw accepts legacy code/message/retryable kwargs for internal callers.
        if error is None and kw:
            error = {"code": kw.get("code", "node_error"), "message": kw.get("message", "node reported failure"),
                     "retryable": kw.get("retryable", True)}
        if isinstance(fencing_token, bool) or not isinstance(fencing_token, int) or fencing_token < 1:
            err(400, "invalid_request", "invalid fencing_token")
        if not isinstance(error, dict):
            err(400, "invalid_request", "error must be an object")
        reject_secrets(error)
        if set(error) - {"code", "message", "retryable"}:
            err(400, "invalid_request", "unknown error fields")
        code = error.get("code"); message = error.get("message")
        if not isinstance(code, str) or not code or len(code) > 64:
            err(400, "invalid_request", "invalid error.code")
        if not isinstance(message, str) or not message or len(message) > 2000:
            err(400, "invalid_request", "invalid error.message")
        retryable = error.get("retryable", True)
        if not isinstance(retryable, bool):
            err(400, "invalid_request", "invalid error.retryable")
        norm_error = {"code": code, "message": message, "retryable": retryable}
        with self.lock:
            task = self.get_task(task_id)
            if task["state"] == "failed":
                self._check_lease(task, node_auth, fencing_token)
                cur = task.get("error") or {}
                same = (cur.get("code") == code and cur.get("message") == message
                        and bool(cur.get("retryable", True)) == retryable)
                if same:
                    return task
                err(409, "failure_conflict", "task already failed with a different error")
            if task["state"] in TERMINAL:
                err(409, "terminal_state_conflict", "task is terminal")
            if task["state"] not in ("leased", "running", "checkpointed"):
                err(409, "invalid_state_conflict", f"cannot fail from {task['state']}")
            self._check_lease(task, node_auth, fencing_token)
            task["state"] = "failed"
            task["error"] = norm_error
            self._bump(task, "task.failed", f"node:{node_auth}", {"code": code})
            # ADR-0012 L2: 3rd consecutive failure of the same workflow
            # step trips (pauses) the run; the failure itself stays recorded.
            # Counting is on the workflow step attempt (attempt>=3 and the
            # step has no later success), so a single drive_failed call is
            # enough — the scheduler's retry loop is not required.
            _wf = task.get("workflow") if isinstance(task.get("workflow"), dict) else None
            if _wf and _wf.get("run_id") and _wf.get("step_id"):
                try:
                    _att = int(_wf.get("attempt") or 0)
                except (TypeError, ValueError):
                    _att = 0
                _srow = self.conn.execute(
                    "SELECT attempt,state FROM workflow_steps WHERE run_id=? AND step_id=?",
                    (str(_wf["run_id"]), str(_wf["step_id"]))).fetchone()
                _step_att = int(_srow["attempt"]) if _srow else _att
                if _step_att >= GUARD_CONSECUTIVE_FAILURE_LIMIT:
                    _tgt = task.get("target") or {}
                    self._guard_trip_run(_wf["run_id"], "consecutive_failures",
                                         step_id=_wf["step_id"], node_id=node_auth,
                                         agent_id=_tgt.get("agent_id"),
                                         detail={"attempt": _step_att})
            self.conn.commit()
            return task

    # ---- takeover
    def request_takeover(self, task_id, req, actor):
        for f in ("idempotency_key", "reason", "target_node_id"):
            if f not in req:
                err(400, "invalid_request", f"missing field: {f}")
        if not (8 <= len(str(req["idempotency_key"])) <= 128):
            err(400, "invalid_request", "invalid idempotency_key")
        if not (1 <= len(str(req["reason"])) <= 2000):
            err(400, "invalid_request", "invalid reason")
        with self.lock:
            task = self.get_task(task_id)
            if task["state"] in TERMINAL:
                err(409, "terminal_state_conflict", "task is terminal")
            req_hash = sha256_hex(canonical({k: req[k] for k in req if k in ("idempotency_key", "reason", "target_node_id", "target_agent_id")}))
            existing = self.conn.execute("SELECT * FROM takeover_requests WHERE actor=? AND idem_key=?",
                                         (actor, str(req["idempotency_key"]))).fetchone()
            if existing:
                if existing["request_hash"] != req_hash:
                    err(409, "idempotency_conflict", "takeover idempotency_key reused with different payload")
                return json.loads(existing["data"]), 200
            rid = "tko-" + uuid.uuid4().hex
            treq = {"request_id": rid, "task_id": task_id, "idempotency_key": str(req["idempotency_key"]),
                    "reason": str(req["reason"]), "target_node_id": str(req["target_node_id"]),
                    "requested_by": actor, "status": "pending", "created_at": now_iso()}
            if req.get("target_agent_id"):
                if not AGENT_ID_RE.match(str(req["target_agent_id"])):
                    err(400, "invalid_request", "invalid target_agent_id")
                treq["target_agent_id"] = str(req["target_agent_id"])
            self.conn.execute("INSERT INTO takeover_requests(request_id,task_id,actor,idem_key,request_hash,data) VALUES(?,?,?,?,?,?)",
                              (rid, task_id, actor, str(req["idempotency_key"]), req_hash, canonical(treq)))
            self._audit(task_id, "task.takeover_requested", actor, {"request_id": rid, "target_node_id": treq["target_node_id"]})
            # bump task sequence visibility
            task["sequence"] = self._task_audit_seq(task_id)
            self._save_task(task)
            self.conn.commit()
            return treq, 202

    def decide_takeover(self, task_id, request_id, req, actor):
        if req.get("decision") not in ("approve", "reject"):
            err(400, "invalid_request", "decision must be approve or reject")
        if not (1 <= len(str(req.get("reason", ""))) <= 2000):
            err(400, "invalid_request", "invalid reason")
        with self.lock:
            task = self.get_task(task_id)
            row = self.conn.execute("SELECT * FROM takeover_requests WHERE request_id=? AND task_id=?",
                                    (request_id, task_id)).fetchone()
            if not row:
                err(404, "not_found", "takeover request not found")
            treq = json.loads(row["data"])
            if treq["status"] != "pending":
                decided = "approve" if treq["status"] == "approved" else "reject"
                if req["decision"] == decided and str(req.get("reason", "")) == str(treq.get("decision_reason", "")):
                    return {"request": treq, "task": task}
                err(409, "decision_conflict", "takeover request already decided with a different decision")
            if req["decision"] == "reject":
                treq["status"] = "rejected"; treq["decision_reason"] = str(req["reason"])
                treq["decided_by"] = actor; treq["decided_at"] = now_iso()
                self.conn.execute("UPDATE takeover_requests SET data=? WHERE request_id=?", (canonical(treq), request_id))
                self._audit(task_id, "task.takeover_rejected", actor, {"request_id": request_id})
                task["sequence"] = self._task_audit_seq(task_id); self._save_task(task)
                self.conn.commit()
                return {"request": treq, "task": task}
            # approve
            if task["mode"] == "dedicated":
                orig_node = (task.get("target") or {}).get("node_id") or (task.get("lease") or {}).get("node_id")
                if treq["target_node_id"] != orig_node:
                    err(409, "dedicated_cross_node_forbidden", "dedicated task may only restart on the same node")
            treq["status"] = "approved"; treq["decision_reason"] = str(req["reason"])
            treq["decided_by"] = actor; treq["decided_at"] = now_iso()
            self.conn.execute("UPDATE takeover_requests SET data=? WHERE request_id=?", (canonical(treq), request_id))
            # approved -> pending with larger fencing on next claim (clear lease now)
            task["state"] = "pending"
            task.pop("lease", None)
            task.pop("error", None)
            if task["mode"] == "generic":
                if treq["target_node_id"]:
                    task["target"] = dict(task.get("target") or {})
                    task["target"]["node_id"] = treq["target_node_id"]
                if treq.get("target_agent_id"):
                    task["target"]["agent_id"] = treq["target_agent_id"]
            self._audit(task_id, "task.takeover_approved", actor, {"request_id": request_id, "target_node_id": treq["target_node_id"]})
            task["sequence"] = self._task_audit_seq(task_id)
            self._save_task(task)
            task["sequence"] = self._task_audit_seq(task_id)
            self.conn.commit()
            return {"request": treq, "task": task}

    # ---- node credentials (PoC: opaque bearer, hash-only storage)
    CREDENTIAL_AUDIENCE = "agent-fleet-control"
    CREDENTIAL_ROLES = ["node"]
    DEFAULT_CREDENTIAL_TTL = 900
    MIN_CREDENTIAL_TTL = 60
    MAX_CREDENTIAL_TTL = 604800  # 7 days: survives >1h node sleep/shutdown
    # Server-side floor for node self-refresh: deployed adapters that still
    # request the old 3600s ceiling receive a 7-day credential on their next
    # refresh, without waiting for a node-side code update.
    NODE_CREDENTIAL_REFRESH_MIN_TTL = 604800

    @staticmethod
    def _validate_credential_ttl(body):
        if body is None:
            return Store.DEFAULT_CREDENTIAL_TTL
        if not isinstance(body, dict):
            err(400, "invalid_request", "request body must be a JSON object")
        extra = set(body) - {"ttl_seconds"}
        if extra:
            err(400, "invalid_request", f"unknown fields: {sorted(extra)}")
        ttl = body.get("ttl_seconds", Store.DEFAULT_CREDENTIAL_TTL)
        if isinstance(ttl, bool) or not isinstance(ttl, int) or not (Store.MIN_CREDENTIAL_TTL <= ttl <= Store.MAX_CREDENTIAL_TTL):
            err(400, "invalid_request", "invalid ttl_seconds")
        return ttl

    def _node_registered(self, node_id):
        return self.conn.execute("SELECT 1 FROM agents WHERE node_id=? LIMIT 1", (node_id,)).fetchone() is not None

    def issue_node_credential(self, node_id, body, actor):
        """Issue a new node credential. Assumes self.lock held & node registered checked by caller ordering.
        Returns (public_dict_incl_token_once, plain_token). Never stores plaintext."""
        ttl = self._validate_credential_ttl(body)
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        cred_id = "cred-" + uuid.uuid4().hex
        now = datetime.now(timezone.utc)
        issued_at = now.isoformat().replace("+00:00", "Z")
        expires_at = (now + timedelta(seconds=ttl)).isoformat().replace("+00:00", "Z")
        self.conn.execute(
            "INSERT INTO node_credentials(credential_id,node_id,token_hash,audience,roles,issued_by,issued_at,expires_at,revoked_at) VALUES(?,?,?,?,?,?,?,?,NULL)",
            (cred_id, node_id, token_hash, self.CREDENTIAL_AUDIENCE, json.dumps(self.CREDENTIAL_ROLES), actor, issued_at, expires_at))
        return {"credential_id": cred_id, "node_id": node_id, "audience": self.CREDENTIAL_AUDIENCE,
                "roles": list(self.CREDENTIAL_ROLES), "expires_at": expires_at,
                "token_type": "Bearer", "token": token}

    def create_node_credential(self, node_id, body, actor):
        with self.lock:
            if not isinstance(node_id, str) or not node_id or len(node_id) > 128:
                err(400, "invalid_request", "invalid node_id")
            self._validate_credential_ttl(body)  # validate before registration check to keep errors stable
            if not self._node_registered(node_id):
                err(404, "not_found", "node not registered")
            out = self.issue_node_credential(node_id, body, actor)
            self._audit(None, "node_credential.issued", actor, {"credential_id": out["credential_id"], "node_id": node_id, "result": "issued"})
            self.conn.commit()
            return out, 201

    def refresh_node_credential(self, node_id, body, actor):
        """Self-service refresh: issue a NEW credential for the authenticated
        node without revoking the old one (old credential stays usable until
        its natural expiry/revocation). Caller (app._node) has already
        authenticated the requesting node bearer; node_id is taken from that
        authentication, never from the request body. Audit payload carries
        credential/node ids only -- never the token or its digest."""
        with self.lock:
            if not isinstance(node_id, str) or not node_id or len(node_id) > 128:
                err(400, "invalid_request", "invalid node_id")
            self._validate_credential_ttl(body)  # same 60..604800 validation as issuance
            ttl = max(self._validate_credential_ttl(body),
                      self.NODE_CREDENTIAL_REFRESH_MIN_TTL)
            out = self.issue_node_credential(node_id, {"ttl_seconds": ttl}, actor)
            self._audit(None, "node_credential.refreshed", actor, {"credential_id": out["credential_id"], "node_id": node_id, "result": "refreshed"})
            self.conn.commit()
            return out, 201

    def list_node_credentials(self, node_id):
        with self.lock:
            rows = self.conn.execute("SELECT credential_id,node_id,audience,roles,issued_by,issued_at,expires_at,revoked_at FROM node_credentials WHERE node_id=? ORDER BY issued_at,credential_id", (node_id,)).fetchall()
            items = []
            for r in rows:
                try:
                    roles = json.loads(r["roles"])
                except Exception:
                    roles = []
                items.append({"credential_id": r["credential_id"], "node_id": r["node_id"], "audience": r["audience"],
                              "roles": roles, "issued_by": r["issued_by"], "issued_at": r["issued_at"],
                              "expires_at": r["expires_at"], "revoked_at": r["revoked_at"]})
            return {"items": items}

    def validate_empty_credential_body(self, body):
        if body is None:
            return
        if not isinstance(body, dict):
            err(400, "invalid_request", "request body must be a JSON object")
        extra = sorted(set(body))
        if extra:
            err(400, "invalid_request", f"unknown fields: {extra}")

    def revoke_node_credential(self, credential_id, actor, body=None):
        self.validate_empty_credential_body(body)
        with self.lock:
            row = self.conn.execute("SELECT * FROM node_credentials WHERE credential_id=?", (credential_id,)).fetchone()
            if not row:
                err(404, "not_found", "credential not found")
            d = dict(row)
            if d["revoked_at"] is None:
                ts = now_iso()
                self.conn.execute("UPDATE node_credentials SET revoked_at=? WHERE credential_id=? AND revoked_at IS NULL", (ts, credential_id))
                d["revoked_at"] = ts
                self._audit(None, "node_credential.revoked", actor, {"credential_id": credential_id, "node_id": d["node_id"], "result": "revoked"})
                self.conn.commit()
            try:
                roles = json.loads(d["roles"])
            except Exception:
                roles = []
            return {"credential_id": d["credential_id"], "node_id": d["node_id"], "audience": d["audience"],
                    "roles": roles, "issued_by": d["issued_by"], "issued_at": d["issued_at"],
                    "expires_at": d["expires_at"], "revoked_at": d["revoked_at"]}

    def rotate_node_credential(self, credential_id, body, actor):
        with self.lock:
            self._validate_credential_ttl(body)
            row = self.conn.execute("SELECT * FROM node_credentials WHERE credential_id=?", (credential_id,)).fetchone()
            if not row:
                err(404, "not_found", "credential not found")
            old = dict(row)
            if old["revoked_at"] is not None:
                err(409, "invalid_state_conflict", "credential already revoked")
            # expiry check: rotating an expired credential is allowed? No - treat as conflict to force fresh issue? Proposal: rotation revokes old and issues new. Expired old is already unusable; allowing rotation would resurrect. Require explicit issue for expired. Keep strict: if expired, 409.
            exp = parse_observed_at(old["expires_at"]) if old.get("expires_at") else None
            if exp is not None and exp <= datetime.now(timezone.utc):
                err(409, "invalid_state_conflict", "credential expired")
            ts = now_iso()
            self.conn.execute("UPDATE node_credentials SET revoked_at=? WHERE credential_id=? AND revoked_at IS NULL", (ts, credential_id))
            new_out = self.issue_node_credential(old["node_id"], body, actor)
            self._audit(None, "node_credential.rotated", actor, {"credential_id": new_out["credential_id"], "old_credential_id": credential_id, "node_id": old["node_id"], "result": "rotated"})
            self.conn.commit()
            return new_out, 201

    def authenticate_node_credential(self, token):
        """Return node_id if token is a valid persisted credential, else None.
        Uses constant-time hash comparison; checks audience/roles/expiry/revocation."""
        if not token or not isinstance(token, str):
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self.lock:
            row = self.conn.execute("SELECT * FROM node_credentials WHERE token_hash=?", (digest,)).fetchone()
            if not row:
                return None
            d = dict(row)
            if not secrets.compare_digest(str(d.get("token_hash", "")), digest):
                return None
            if d.get("revoked_at"):
                return None
            if d.get("audience") != self.CREDENTIAL_AUDIENCE:
                return None
            try:
                roles = json.loads(d.get("roles") or "[]")
            except Exception:
                return None
            if roles != self.CREDENTIAL_ROLES:
                return None
            try:
                exp = parse_observed_at(d.get("expires_at"))
            except Exception:
                return None
            if exp <= datetime.now(timezone.utc):
                return None
            return d.get("node_id")

    # ---- bulk onboarding (metadata only; secrets NEVER stored) ------------
    # Columns deliberately exclude join_url/command/token/password/key.
    # Items are returned as plain dicts the service mutates in memory; the
    # service persists them back via update_onboarding_batch().
    ONBOARDING_ITEM_STATUSES = {"pending", "issued", "delivered", "connected", "failed", "expired"}

    def _onboarding_item_row(self, row):
        item = {
            "enrollment_id": row["enrollment_id"], "batch_id": row["batch_id"],
            "display_name": row["display_name"], "node_id": row["node_id"],
            "transport": row["transport"], "status": row["status"],
            "issued_at": row["issued_at"], "expires_at": row["expires_at"],
            "connected_at": row["connected_at"], "created_at": row["created_at"],
        }
        try:
            item["labels"] = json.loads(row["labels"] or "[]")
        except Exception:
            item["labels"] = []
        if row["target"]:
            item["target"] = row["target"]
        if row["failure_code"]:
            item["failure_code"] = row["failure_code"]
        if row["failure_message"]:
            item["failure_message"] = row["failure_message"]
        return item

    def _batch_status_from_counts(self, counts):
        total = counts.get("total", 0)
        if total and counts.get("connected", 0) == total:
            return "connected"
        if total and counts.get("failed", 0) + counts.get("expired", 0) == total:
            return "failed"
        if (counts.get("failed", 0) or counts.get("expired", 0)) and \
                (counts.get("issued", 0) or counts.get("delivered", 0) or counts.get("connected", 0)):
            return "partial"
        return "issued"

    def create_onboarding_batch(self, transport, specs, actor, now_dt):
        """Insert a batch + pending items. Caller (service) mints and then
        persists via update_onboarding_batch(); only metadata is stored."""
        with self.lock:
            batch_id = "ob-" + uuid.uuid4().hex
            ts = now_dt.isoformat().replace("+00:00", "Z")
            items = []
            for spec in specs:
                eid = "oe-" + uuid.uuid4().hex
                item = {
                    "enrollment_id": eid, "batch_id": batch_id,
                    "display_name": spec["display_name"],
                    "node_id": spec.get("node_id"),
                    "transport": spec.get("transport", transport),
                    "status": "pending", "labels": list(spec.get("labels") or []),
                    "issued_at": None, "expires_at": None, "connected_at": None,
                    "created_at": ts,
                }
                if spec.get("target"):
                    item["target"] = spec["target"]
                items.append(item)
            batch = {
                "batch_id": batch_id, "requested_by": actor,
                "transport": transport, "status": "pending",
                "created_at": ts, "updated_at": ts, "items": items,
            }
            self.conn.execute(
                "INSERT INTO onboarding_batches(batch_id,requested_by,transport,status,total,created_at,updated_at,data) VALUES(?,?,?,?,?,?,?,?)",
                (batch_id, actor, transport, "pending", len(items), ts, ts,
                 canonical({k: v for k, v in batch.items() if k != "items"})))
            for item in items:
                self.conn.execute(
                    "INSERT INTO onboarding_items(enrollment_id,batch_id,display_name,node_id,transport,status,labels,target,failure_code,failure_message,issued_at,expires_at,connected_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (item["enrollment_id"], batch_id, item["display_name"], item.get("node_id"),
                     item["transport"], item["status"], json.dumps(item.get("labels") or []),
                     item.get("target"), None, None, None, None, None, ts, ts))
            self._audit(None, "onboarding.batch_created", actor,
                        {"batch_id": batch_id, "total": len(items)})
            self.conn.commit()
            return batch

    def get_onboarding_batch(self, batch_id):
        with self.lock:
            row = self.conn.execute("SELECT * FROM onboarding_batches WHERE batch_id=?", (batch_id,)).fetchone()
            if not row:
                err(404, "not_found", "onboarding batch not found")
            meta = json.loads(row["data"])
            irows = self.conn.execute(
                "SELECT * FROM onboarding_items WHERE batch_id=? ORDER BY created_at,enrollment_id",
                (batch_id,)).fetchall()
            meta["items"] = [self._onboarding_item_row(r) for r in irows]
            return meta

    def list_onboarding_batches(self):
        with self.lock:
            rows = self.conn.execute(
                "SELECT batch_id,requested_by,transport,status,total,created_at,updated_at FROM onboarding_batches ORDER BY created_at,batch_id").fetchall()
            return [dict(r) for r in rows]

    def update_onboarding_batch(self, batch, actor):
        """Persist item statuses/metadata (never secrets) + sanitized audit."""
        with self.lock:
            ts = now_iso()
            counts = {"total": 0, "issued": 0, "delivered": 0, "connected": 0, "failed": 0, "expired": 0, "pending": 0}
            for item in batch.get("items", []):
                st = item.get("status", "pending")
                if st not in self.ONBOARDING_ITEM_STATUSES:
                    st = "pending"
                counts["total"] += 1
                counts[st] = counts.get(st, 0) + 1
                self.conn.execute(
                    """UPDATE onboarding_items SET node_id=?,transport=?,status=?,labels=?,target=?,
                       failure_code=?,failure_message=?,issued_at=?,expires_at=?,connected_at=?,updated_at=?
                       WHERE enrollment_id=?""",
                    (item.get("node_id"), item.get("transport", "manual"), st,
                     json.dumps(item.get("labels") or []), item.get("target"),
                     item.get("failure_code"), item.get("failure_message"),
                     item.get("issued_at"), item.get("expires_at"), item.get("connected_at"),
                     ts, item["enrollment_id"]))
            status = self._batch_status_from_counts(counts)
            batch["status"] = status
            self.conn.execute(
                "UPDATE onboarding_batches SET status=?,total=?,updated_at=?,data=? WHERE batch_id=?",
                (status, counts["total"], ts,
                 canonical({k: v for k, v in batch.items() if k != "items"}), batch["batch_id"]))
            self._audit(None, "onboarding.batch_updated", actor,
                        {"batch_id": batch["batch_id"], "status": status, "counts": counts})
            self.conn.commit()
            return batch

    # ---- control-plane browser sessions (cookie login)
    # Only the SHA-256 digest of the random session id is stored; the
    # plaintext session id exists solely in the HttpOnly cookie. Default
    # TTL is 8 hours (28800s).
    SESSION_DEFAULT_TTL_SECONDS = 28800

    @staticmethod
    def _session_hash(session_id):
        return hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()

    def create_control_session(self, actor, roles, ttl_seconds=None):
        """Mint a browser session for an authenticated control-plane actor.
        Returns (session_id, expires_at_iso). Only the digest is persisted."""
        ttl = self.SESSION_DEFAULT_TTL_SECONDS if ttl_seconds is None else int(ttl_seconds)
        if ttl < 1:
            err(400, "invalid_request", "invalid session ttl")
        sid = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(seconds=ttl)).isoformat().replace("+00:00", "Z")
        with self.lock:
            self.conn.execute(
                "INSERT INTO control_sessions(session_hash,actor,roles,created_at,expires_at) VALUES(?,?,?,?,?)",
                (self._session_hash(sid), str(actor), json.dumps(sorted(set(roles))),
                 now.isoformat().replace("+00:00", "Z"), expires))
            self._audit(None, "session.login", str(actor), {})
            self.conn.commit()
        return sid, expires

    def get_control_session(self, session_id):
        """Return {actor, roles, expires_at} for a live session, else None.
        Expired sessions are lazily revoked. Never raises for bad input."""
        if not session_id or not isinstance(session_id, str):
            return None
        digest = self._session_hash(session_id)
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM control_sessions WHERE session_hash=?", (digest,)).fetchone()
            if not row:
                return None
            d = dict(row)
            if not secrets.compare_digest(str(d.get("session_hash", "")), digest):
                return None
            if d.get("revoked_at"):
                return None
            try:
                exp = parse_observed_at(d.get("expires_at"))
            except Exception:
                return None
            if exp <= datetime.now(timezone.utc):
                self.conn.execute(
                    "UPDATE control_sessions SET revoked_at=? WHERE session_hash=?",
                    (now_iso(), digest))
                self.conn.commit()
                return None
            try:
                roles = json.loads(d.get("roles") or "[]")
            except Exception:
                return None
            return {"actor": d.get("actor"), "roles": sorted(set(roles)),
                    "expires_at": d.get("expires_at")}

    def revoke_control_session(self, session_id):
        """Revoke a session if present and live. Returns True if one was revoked."""
        if not session_id or not isinstance(session_id, str):
            return False
        digest = self._session_hash(session_id)
        with self.lock:
            row = self.conn.execute(
                "SELECT revoked_at FROM control_sessions WHERE session_hash=?", (digest,)).fetchone()
            if not row or row["revoked_at"]:
                return False
            self.conn.execute(
                "UPDATE control_sessions SET revoked_at=? WHERE session_hash=?",
                (now_iso(), digest))
            self.conn.commit()
            return True

    # ---- workflow orchestration (stage B)
    # Every step runs as an ordinary task; this layer only expands
    # templates, enforces DAG readiness / concurrency / retries, and
    # mirrors task outcomes into workflow_steps. Audit events carry
    # ids/state/timestamps only -- never prompt text or tokens.
    def _wf_audit(self, typ, actor, payload):
        self._audit(None, typ, actor, payload)

    def _wf_get_workflow_row(self, workflow_id):
        return self.conn.execute("SELECT * FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()

    def _wf_public_workflow(self, row):
        spec = json.loads(row["spec_json"])
        return {"workflow_id": row["workflow_id"], "version": row["version"],
                "name": row["name"], "spec": spec,
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def create_workflow(self, spec, actor):
        norm = validate_workflow_spec(spec)
        with self.lock:
            ts = now_iso()
            wid = "wf-" + uuid.uuid4().hex
            self.conn.execute(
                "INSERT INTO workflows(workflow_id,version,name,spec_json,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (wid, 1, norm["name"], canonical(norm), ts, ts))
            self._wf_audit("workflow.created", actor,
                           {"workflow_id": wid, "version": 1, "created_at": ts})
            self.conn.commit()
            return self._wf_public_workflow(self._wf_get_workflow_row(wid)), 201

    def list_workflows(self):
        with self.lock:
            rows = self.conn.execute("SELECT * FROM workflows ORDER BY created_at, workflow_id").fetchall()
            return {"items": [self._wf_public_workflow(r) for r in rows]}

    def get_workflow(self, workflow_id):
        with self.lock:
            row = self._wf_get_workflow_row(str(workflow_id))
            if not row:
                err(404, "not_found", "workflow not found")
            return self._wf_public_workflow(row)

    def _wf_get_run_row(self, run_id):
        return self.conn.execute("SELECT * FROM workflow_runs WHERE run_id=?", (run_id,)).fetchone()

    def create_workflow_run(self, workflow_id, req, actor):
        if not isinstance(req, dict):
            err(400, "invalid_request", "request body must be an object")
        reject_secrets(req)
        extra = set(req) - {"idempotency_key", "input"}
        if extra:
            err(400, "invalid_request", f"unknown fields: {sorted(extra)}")
        ik = req.get("idempotency_key")
        if not isinstance(ik, str) or not (8 <= len(ik) <= 128):
            err(400, "invalid_request", "invalid idempotency_key")
        run_input = req.get("input", {})
        if not isinstance(run_input, dict):
            err(400, "invalid_request", "input must be an object")
        with self.lock:
            wrow = self._wf_get_workflow_row(str(workflow_id))
            if not wrow:
                err(404, "not_found", "workflow not found")
            spec = json.loads(wrow["spec_json"])
            # Fail fast on run.input keys the declared schema does not know
            # (only when a schema was declared); undeclared extras still
            # store fine but can never be referenced unless declared.
            schema = spec.get("run_input_schema")
            if isinstance(schema, dict) and schema:
                bad = [k for k in run_input if k not in schema]
                if bad:
                    err(400, "invalid_request", f"run input keys not in run_input_schema: {bad}")
            payload = {"workflow_id": str(workflow_id), "input": run_input}
            req_hash = sha256_hex(canonical(payload))
            existing = self.conn.execute(
                "SELECT * FROM workflow_runs WHERE actor=? AND idempotency_key=?",
                (actor, ik)).fetchone()
            if existing:
                if existing["request_hash"] != req_hash:
                    err(409, "idempotency_conflict", "idempotency_key reused with different payload")
                return self._wf_public_run(existing["run_id"]), 200
            now = datetime.now(timezone.utc)
            ts = now.isoformat().replace("+00:00", "Z")
            deadline = (now + timedelta(seconds=spec["time_limit_seconds"])).isoformat().replace("+00:00", "Z")
            run_id = "run-" + uuid.uuid4().hex
            self.conn.execute(
                """INSERT INTO workflow_runs(run_id,workflow_id,workflow_version,idempotency_key,actor,
                   request_hash,state,input_json,error,created_at,updated_at,deadline_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, str(workflow_id), int(wrow["version"]), ik, actor, req_hash,
                 "pending", canonical(run_input), None, ts, ts, deadline))
            # ADR-0010：被任一步骤 branches/default_goto 指向的步骤初始
            # selected=0（等待分支选中）；其余步骤 selected=1。
            branch_targets = set()
            for st in spec["steps"]:
                for br in (st.get("branches") or []):
                    if br.get("goto") not in _BRANCH_SENTINELS and br.get("goto"):
                        branch_targets.add(br["goto"])
                if st.get("default_goto") not in _BRANCH_SENTINELS and st.get("default_goto"):
                    branch_targets.add(st["default_goto"])
            for st in spec["steps"]:
                self.conn.execute(
                    "INSERT INTO workflow_steps(run_id,step_id,state,attempt,task_id,result_ref,summary,selected,updated_at) VALUES(?,?,?,?,NULL,NULL,NULL,?,?)",
                    (run_id, st["step_id"], "pending", 0,
                     0 if st["step_id"] in branch_targets else 1, ts))
            self._wf_audit("workflow_run.started", actor,
                           {"run_id": run_id, "workflow_id": str(workflow_id), "created_at": ts})
            self.conn.commit()
            return self._wf_public_run(run_id), 201

    def _wf_public_run(self, run_id):
        row = self._wf_get_run_row(run_id)
        if not row:
            err(404, "not_found", "workflow run not found")
        srows = self.conn.execute(
            "SELECT * FROM workflow_steps WHERE run_id=? ORDER BY step_id", (run_id,)).fetchall()
        steps = [{"step_id": r["step_id"], "state": r["state"], "attempt": r["attempt"],
                  "task_id": r["task_id"], "result_ref": r["result_ref"],
                  "summary": r["summary"], "updated_at": r["updated_at"],
                  "decision": r["decision"], "skip_reason": r["skip_reason"],
                  "visits": r["visits"], "selected": bool(r["selected"])} for r in srows]
        try:
            mcnt = int(self.conn.execute("SELECT COUNT(*) c FROM agent_messages WHERE run_id=?", (run_id,)).fetchone()["c"])
            ccnt = int(self.conn.execute("SELECT COUNT(*) c FROM agent_messages WHERE run_id=? AND proposal_state IS NOT NULL", (run_id,)).fetchone()["c"])
            gcnt = int(self.conn.execute("SELECT COUNT(*) c FROM guard_events WHERE run_id=?", (run_id,)).fetchone()["c"])
        except Exception:
            mcnt, ccnt, gcnt = 0, 0, 0
        return {"run_id": row["run_id"], "workflow_id": row["workflow_id"],
                "workflow_version": row["workflow_version"], "state": row["state"],
                "iterations": row["iterations"],
                "messages": mcnt, "changes": ccnt, "guard_events": gcnt,
                "input": json.loads(row["input_json"]),
                "error": json.loads(row["error"]) if row["error"] else None,
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "deadline_at": row["deadline_at"], "steps": steps}

    def get_workflow_run(self, run_id):
        with self.lock:
            return self._wf_public_run(str(run_id))

    def _wf_public_run_summary(self, row, srows):
        try:
            mcnt = int(self.conn.execute("SELECT COUNT(*) c FROM agent_messages WHERE run_id=?", (row["run_id"],)).fetchone()["c"])
            gcnt = int(self.conn.execute("SELECT COUNT(*) c FROM guard_events WHERE run_id=?", (row["run_id"],)).fetchone()["c"])
        except Exception:
            mcnt, gcnt = 0, 0
        return {"run_id": row["run_id"], "workflow_id": row["workflow_id"],
                "workflow_version": row["workflow_version"], "state": row["state"],
                "messages": mcnt, "guard_events": gcnt,
                "error": json.loads(row["error"]) if row["error"] else None,
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "steps": [{"step_id": r["step_id"], "state": r["state"],
                           "attempt": r["attempt"], "task_id": r["task_id"],
                           "decision": r["decision"], "skip_reason": r["skip_reason"],
                           "visits": r["visits"]}
                          for r in srows]}

    def list_workflow_runs(self, workflow_id=None, limit=50):
        """Summaries of past runs, newest first (created_at DESC, insertion
        order as tie-break). workflow_id=None lists every run; an unknown
        workflow_id simply yields an empty list (no 404, so the history
        panel can render its empty state after a workflow is opened)."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 200):
            err(400, "invalid_request", "invalid limit")
        with self.lock:
            if workflow_id is None:
                rows = self.conn.execute(
                    "SELECT * FROM workflow_runs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (limit,)).fetchall()
            else:
                rows = self.conn.execute(
                    """SELECT * FROM workflow_runs WHERE workflow_id=?
                       ORDER BY created_at DESC, rowid DESC LIMIT ?""",
                    (str(workflow_id), limit)).fetchall()
            items = []
            for row in rows:
                srows = self.conn.execute(
                    "SELECT * FROM workflow_steps WHERE run_id=? ORDER BY step_id",
                    (row["run_id"],)).fetchall()
                items.append(self._wf_public_run_summary(row, srows))
            return {"items": items}

    def cancel_workflow_run(self, run_id, actor):
        with self.lock:
            row = self._wf_get_run_row(str(run_id))
            if not row:
                err(404, "not_found", "workflow run not found")
            if row["state"] in ("succeeded", "failed", "cancelled"):
                err(409, "terminal_state_conflict", f"workflow run is {row['state']}")
            if row["state"] == "cancelling":
                return self._wf_public_run(str(run_id))
            ts = now_iso()
            self.conn.execute("UPDATE workflow_runs SET state='cancelling',updated_at=? WHERE run_id=?",
                              (ts, str(run_id)))
            srows = self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (str(run_id),)).fetchall()
            for sr in srows:
                if sr["task_id"]:
                    try:
                        self.cancel_task(sr["task_id"], actor)
                    except ApiError:
                        pass  # terminal tasks keep their outcome; never faked
                elif sr["state"] not in _TERMINAL_STEP_STATES:
                    self.conn.execute(
                        "UPDATE workflow_steps SET state='cancelled',updated_at=? WHERE run_id=? AND step_id=?",
                        (ts, str(run_id), sr["step_id"]))
            self.conn.commit()
            # A pending run with no live tasks confirms immediately.
            self._wf_sync_run_state(str(run_id))
            self.conn.commit()
            return self._wf_public_run(str(run_id))

    # ---- ADR-0011 消息总线与动态变更 --------------------------------------
    def _msg_public(self, row):
        try:
            payload = json.loads(row["payload"]) if row["payload"] else None
        except Exception:
            payload = None
        out = {"message_id": row["message_id"], "run_id": row["run_id"],
               "workflow_id": row["workflow_id"], "from_step_id": row["from_step_id"],
               "from_agent_id": row["from_agent_id"], "from_node_id": row["from_node_id"],
               "to_step_id": row["to_step_id"], "to_agent_id": row["to_agent_id"],
               "kind": row["kind"], "body": row["body"], "payload": payload,
               "correlation_id": row["correlation_id"],
               "reply_expected": bool(row["reply_expected"]), "state": row["state"],
               "attempts": int(row["attempts"]), "lease_expires_at": row["lease_expires_at"],
               "expires_at": row["expires_at"], "created_at": row["created_at"],
               "delivered_at": row["delivered_at"], "acked_at": row["acked_at"],
               "error": row["error"], "proposal_id": row["proposal_id"],
               "proposal_state": row["proposal_state"], "proposal_reason": row["proposal_reason"],
               "reassign_target": row["reassign_target"]}
        return out

    def _wf_effective_spec(self, run_id, spec):
        """合并 run 级覆盖（extra steps + input/goto 覆盖），供调度使用。"""
        extra_rows = self.conn.execute(
            "SELECT step_id, spec_json FROM workflow_run_extra_steps WHERE run_id=?", (run_id,)).fetchall()
        if not extra_rows:
            # 仍需应用 input/goto 覆盖（无 extra 时也可能有）
            steps = [dict(s) for s in spec.get("steps", [])]
        else:
            steps = [dict(s) for s in spec.get("steps", [])]
            for r in extra_rows:
                try:
                    steps.append(json.loads(r["spec_json"]))
                except Exception:
                    pass
        by_id = {}
        for s in steps:
            by_id[s["step_id"]] = s
        # extra 与基础步同名时 extra 覆盖（reassign 写覆盖行）
        if extra_rows:
            for r in extra_rows:
                try:
                    es = json.loads(r["spec_json"])
                    by_id[es["step_id"]] = es
                except Exception:
                    pass
            steps = list(by_id.values())
        for r in self.conn.execute("SELECT step_id, input_json FROM workflow_step_inputs WHERE run_id=?", (run_id,)).fetchall():
            if r["step_id"] in by_id:
                try:
                    by_id[r["step_id"]]["input"] = json.loads(r["input_json"])
                except Exception:
                    pass
        for r in self.conn.execute("SELECT step_id, goto FROM workflow_step_gotos WHERE run_id=?", (run_id,)).fetchall():
            if r["step_id"] in by_id:
                by_id[r["step_id"]]["default_goto"] = r["goto"]
        out = dict(spec)
        out["steps"] = steps
        return out

    def _wf_spec_by_id_merged(self, run_id, spec):
        eff = self._wf_effective_spec(run_id, spec)
        return {s["step_id"]: s for s in eff.get("steps", [])}, eff

    def _wf_run_agent_of_step(self, run_id, spec, step_id):
        """返回 (node_id, agent_id) 或 (None,None)。"""
        by_id, _ = self._wf_spec_by_id_merged(run_id, spec)
        st = by_id.get(step_id)
        if not st:
            return (None, None)
        tgt = st.get("target") or {}
        return (tgt.get("node_id"), tgt.get("agent_id"))

    def _msg_count_applied_changes(self, run_id):
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM agent_messages WHERE run_id=? AND proposal_state IN ('applied','pending_approval')", (run_id,)).fetchone()
        return int(row["c"]) if row else 0

    def _msg_chain_depth(self, correlation_id):
        """沿 correlation_id 回溯深度（原消息深度 0）。"""
        depth = 0
        cur = correlation_id
        seen = set()
        while cur and cur not in seen:
            seen.add(cur)
            row = self.conn.execute("SELECT correlation_id FROM agent_messages WHERE message_id=?", (cur,)).fetchone()
            if not row:
                break
            depth += 1
            cur = row["correlation_id"]
            if depth > 20:
                break
        return depth

    def _expire_one_message(self, row, actor="system:messaging"):
        self.conn.execute("UPDATE agent_messages SET state='expired', error=COALESCE(error,'expired') WHERE message_id=?", (row["message_id"],))
        self._wf_audit("agent_message.expired", actor,
                       {"message_id": row["message_id"], "run_id": row["run_id"],
                        "from_step_id": row["from_step_id"], "to_step_id": row["to_step_id"],
                        "kind": row["kind"], "state": "expired"})

    def expire_messages(self, actor="system:messaging", now_dt=None):
        """过期扫描：queued/delivered 超 expires_at → expired + 审计。
        now_dt 可注入（测试假时钟）；缺省真实 now。"""
        with self.lock:
            _now = now_dt if isinstance(now_dt, datetime) else datetime.now(timezone.utc)
            now_s = _now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            rows = self.conn.execute(
                "SELECT * FROM agent_messages WHERE state IN ('queued','delivered') AND expires_at<=?", (now_s,)).fetchall()
            for r in rows:
                self.conn.execute("UPDATE agent_messages SET state='expired', error=COALESCE(error,'expired') WHERE message_id=?", (r["message_id"],))
                self._wf_audit("agent_message.expired", actor,
                               {"message_id": r["message_id"], "run_id": r["run_id"],
                                "from_step_id": r["from_step_id"], "to_step_id": r["to_step_id"],
                                "kind": r["kind"], "state": "expired"})
            self.conn.commit()
            return len(rows)

    def create_message(self, run_id, req, actor, node_auth=None):
        """创建消息并（proposal 时）裁决。幂等 message_id / proposal_id。
        node_auth 非 None 时校验 from 归属节点凭证（不可冒充）。"""
        if not isinstance(req, dict):
            err(400, "invalid_request", "request body must be an object")
        reject_secrets(req)
        allowed = {"message_id", "from_step_id", "to_step_id", "kind", "body",
                   "payload", "correlation_id", "reply_expected"}
        extra = set(req) - allowed
        if extra:
            err(400, "invalid_request", f"unknown fields: {sorted(extra)}")
        kind = req.get("kind")
        if kind not in MSG_KINDS:
            err(400, "invalid_request", "kind must be chat|proposal|reply")
        from_step = req.get("from_step_id")
        to_step = req.get("to_step_id")
        if not isinstance(from_step, str) or not from_step or not isinstance(to_step, str) or not to_step:
            err(400, "invalid_request", "from_step_id and to_step_id required")
        body = req.get("body", "")
        if body is None:
            body = ""
        if not isinstance(body, str):
            err(400, "invalid_request", "body must be a string")
        if len(body.encode("utf-8")) > MSG_BODY_MAX_BYTES:
            err(400, "invalid_request", "body exceeds 2048 bytes")
        payload = req.get("payload")
        payload_json = None
        if payload is not None:
            if not isinstance(payload, dict):
                err(400, "invalid_request", "payload must be an object")
            try:
                payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            except (TypeError, ValueError):
                err(400, "invalid_request", "payload must be JSON serialisable")
            if len(payload_json.encode("utf-8")) > MSG_PAYLOAD_MAX_BYTES:
                err(400, "invalid_request", "payload exceeds 4096 bytes")
        corr = req.get("correlation_id")
        if corr is not None and not isinstance(corr, str):
            err(400, "invalid_request", "correlation_id must be a string")
        reply_expected = req.get("reply_expected", False)
        if not isinstance(reply_expected, bool):
            err(400, "invalid_request", "reply_expected must be a boolean")
        with self.lock:
            # 幂等：message_id 已存在直接返回原消息（不重复裁决）
            mid_in = req.get("message_id")
            if mid_in is not None:
                if not isinstance(mid_in, str) or not _MSG_ID_RE.match(mid_in):
                    err(400, "invalid_request", "invalid message_id")
                existing = self.conn.execute("SELECT * FROM agent_messages WHERE message_id=?", (mid_in,)).fetchone()
                if existing:
                    if existing["run_id"] != str(run_id):
                        err(409, "idempotency_conflict", "message_id reused in another run")
                    return self._msg_public(existing), 200
            row_run = self._wf_get_run_row(str(run_id))
            if not row_run:
                err(404, "not_found", "workflow run not found")
            # proposal 幂等：同 proposal_id 已裁决则返回原消息
            proposal = payload if kind == "proposal" else None
            proposal_state = None
            proposal_reason = None
            if kind == "proposal":
                if not isinstance(proposal, dict):
                    err(400, "invalid_request", "proposal payload required")
                pid = proposal.get("proposal_id")
                if not isinstance(pid, str) or not _PROPOSAL_ID_RE.match(pid):
                    err(400, "invalid_request", "proposal payload requires proposal_id")
                ex = self.conn.execute("SELECT message_id FROM agent_messages WHERE proposal_id=?", (pid,)).fetchone()
                if ex:
                    erow = self.conn.execute("SELECT * FROM agent_messages WHERE message_id=?", (ex["message_id"],)).fetchone()
                    return self._msg_public(erow), 200
            # run 非终态
            if row_run["state"] in _TERMINAL_RUN_STATES:
                if kind == "proposal":
                    proposal_state, proposal_reason = "rejected", "run_terminal"
                else:
                    err(409, "terminal_state_conflict", f"workflow run is {row_run['state']}")
            # ADR-0012：paused run 拒绝新消息（恢复后可继续）。
            if row_run["state"] == "paused":
                if kind == "proposal":
                    proposal_state, proposal_reason = "rejected", "run_paused"
                else:
                    err(409, "invalid_state_conflict", "workflow run is paused")
            wrow = self._wf_get_workflow_row(row_run["workflow_id"])
            spec = json.loads(wrow["spec_json"]) if wrow else {"steps": []}
            spec_by_id, eff_spec = self._wf_spec_by_id_merged(str(run_id), spec)
            # from/to 属于同一 run（合并后规格）
            srow_from = self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=? AND step_id=?", (str(run_id), from_step)).fetchone()
            srow_to = self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=? AND step_id=?", (str(run_id), to_step)).fetchone()
            if not srow_from or from_step not in spec_by_id:
                err(400, "invalid_request", f"from_step_id not in this run: {from_step}")
            if srow_from["state"] not in ("running", "succeeded"):
                err(400, "invalid_request", f"from_step must be running/succeeded (is {srow_from['state']})")
            if not srow_to or to_step not in spec_by_id:
                err(400, "invalid_request", f"to_step_id not in this run: {to_step}")
            # itr-1 修复：同节点自发消息允许 from==to（目标即发送步本身）
            # 节点凭证绑定：from 节点须为凭证节点（不可冒充）
            from_node, from_agent = self._wf_run_agent_of_step(str(run_id), spec, from_step)
            to_node, to_agent = self._wf_run_agent_of_step(str(run_id), spec, to_step)
            if node_auth is not None and from_node is not None and from_node != node_auth:
                err(403, "forbidden", "from_step does not belong to the authenticated node")
            # ADR-0012 L1：正文/payload 敏感模式命中 → 拒绝消息（不落正文）。
            # 位置在 proposal 裁决之前，保证被拒提议绝不应用。
            _hit = _guard_scan_text(body) if body else None
            if not _hit and payload is not None:
                _hit = _guard_scan_obj(payload)
            if _hit:
                self._guard_record_l1("system:guard", "sensitive_pattern",
                                      run_id=str(run_id), step_id=from_step,
                                      message_id=(mid_in or None),
                                      node_id=from_node, agent_id=from_agent,
                                      detail={"pattern": _hit})
                self.conn.commit()
                err(400, "guard_rejected", "message rejected by guard (sensitive_pattern)")
            # 单 run 上限 20（proposal 被拒也计数前先检查 chat/reply 超限拒绝）
            cnt = int(self.conn.execute("SELECT COUNT(*) c FROM agent_messages WHERE run_id=?", (str(run_id),)).fetchone()["c"])
            # correlation 深度上限 6
            depth = self._msg_chain_depth(corr) if corr else 0
            if cnt >= MSG_MAX_PER_RUN or depth > MSG_MAX_CHAIN_DEPTH:
                if kind == "proposal":
                    proposal_state, proposal_reason = "rejected", "limit_exceeded"
                else:
                    self._wf_audit("agent_message.limit_exceeded", actor,
                                   {"run_id": str(run_id), "from_step_id": from_step, "to_step_id": to_step,
                                    "kind": kind, "reason": "limit_exceeded",
                                    "count": cnt, "depth": depth})
                    self.conn.commit()
                    err(400, "invalid_request", "message limit exceeded for this run")
            # correlation 必须同 run（防跨 run 链）
            if corr:
                crow = self.conn.execute("SELECT run_id FROM agent_messages WHERE message_id=?", (corr,)).fetchone()
                if crow and crow["run_id"] != str(run_id):
                    err(400, "invalid_request", "correlation_id belongs to another run")
            # proposal 裁决（在插入前决定，避免半应用）
            reassign_target = None
            if kind == "proposal" and proposal_state is None:
                proposal_state, proposal_reason, reassign_target = self._wf_decide_proposal(
                    str(run_id), spec, eff_spec, spec_by_id, proposal, actor)
                # _wf_decide_proposal 已做校验与（允许时）应用；若拒绝仅记录状态
            elif kind == "proposal" and proposal_state == "rejected":
                # run 终态：审计 rejected
                self._wf_audit("workflow_change.rejected", actor,
                               {"run_id": str(run_id), "proposal_id": (proposal or {}).get("proposal_id"),
                                "action": (proposal or {}).get("action"), "target_step": (proposal or {}).get("target_step"),
                                "reason": proposal_reason, "from_step_id": from_step})
            # 生成 message_id
            message_id = mid_in or ("msg-" + uuid.uuid4().hex)
            now_dt = datetime.now(timezone.utc)
            ts = now_dt.isoformat().replace("+00:00", "Z")
            exp = (now_dt + timedelta(seconds=MSG_TTL_SECONDS)).isoformat().replace("+00:00", "Z")
            pid_val = proposal.get("proposal_id") if isinstance(proposal, dict) else None
            self.conn.execute(
                """INSERT INTO agent_messages(message_id,run_id,workflow_id,from_step_id,from_agent_id,from_node_id,
                   to_step_id,to_agent_id,kind,body,payload,correlation_id,reply_expected,state,attempts,
                   lease_expires_at,expires_at,created_at,delivered_at,acked_at,error,proposal_id,proposal_state,proposal_reason,reassign_target)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',0,NULL,?,?,NULL,NULL,NULL,?,?,?,?)""",
                (message_id, str(run_id), row_run["workflow_id"], from_step, from_agent, from_node,
                 to_step, to_agent, kind, body, payload_json, corr, 1 if reply_expected else 0,
                 exp, ts, pid_val, proposal_state if kind == "proposal" else None,
                 proposal_reason, reassign_target))
            self._wf_audit("agent_message.created", actor,
                           {"message_id": message_id, "run_id": str(run_id),
                            "from_step_id": from_step, "to_step_id": to_step, "kind": kind,
                            "body_bytes": len(body.encode("utf-8")),
                            "payload_bytes": len(payload_json.encode("utf-8")) if payload_json else 0,
                            "state": proposal_state if kind == "proposal" else "queued"})
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM agent_messages WHERE message_id=?", (message_id,)).fetchone()
            return self._msg_public(row), 201

    def _wf_decide_proposal(self, run_id, spec, eff_spec, spec_by_id, proposal, actor):
        """裁决 proposal：返回 (state, reason, reassign_target)。允许时立即应用
        并审计；拒绝写 workflow_change.rejected。调用方随后插入消息行。"""
        pid = proposal.get("proposal_id")
        action = proposal.get("action")
        target_step = proposal.get("target_step")
        dyn = eff_spec.get("dynamic") or spec.get("dynamic") or {"enabled": False, "allowed_actions": [], "max_changes": 5}
        # dynamic 归一化可能缺失（旧库 spec 无 dynamic）→ enabled=false
        if not isinstance(dyn, dict) or not dyn.get("enabled"):
            self._wf_audit("workflow_change.rejected", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action,
                            "target_step": target_step, "reason": "dynamic_disabled"})
            return ("rejected", "dynamic_disabled", None)
        if action not in DYNAMIC_ACTIONS:
            self._wf_audit("workflow_change.rejected", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action,
                            "target_step": target_step, "reason": "unknown_action"})
            return ("rejected", "unknown_action", None)
        allowed_actions = dyn.get("allowed_actions") or []
        if action not in allowed_actions:
            self._wf_audit("workflow_change.rejected", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action,
                            "target_step": target_step, "reason": "action_not_allowed"})
            return ("rejected", "action_not_allowed", None)
        max_changes = dyn.get("max_changes", 5)
        if self._msg_count_applied_changes(run_id) >= int(max_changes):
            self._wf_audit("workflow_change.rejected", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action,
                            "target_step": target_step, "reason": "max_changes_exceeded"})
            return ("rejected", "max_changes_exceeded", None)
        run_row = self._wf_get_run_row(run_id)
        if run_row and run_row["state"] in _TERMINAL_RUN_STATES:
            self._wf_audit("workflow_change.rejected", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action,
                            "target_step": target_step, "reason": "run_terminal"})
            return ("rejected", "run_terminal", None)
        def _rej(reason):
            self._wf_audit("workflow_change.rejected", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action,
                            "target_step": target_step, "reason": reason})
            return ("rejected", reason, None)
        # 各 action
        if action == "update_input":
            if not isinstance(target_step, str) or target_step not in spec_by_id:
                return _rej("unknown_target_step")
            srow = self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=? AND step_id=?", (run_id, target_step)).fetchone()
            if not srow or srow["state"] not in ("pending", "ready") or srow["task_id"]:
                return _rej("target_not_editable")
            new_input = proposal.get("input")
            if not isinstance(new_input, dict):
                return _rej("invalid_input")
            try:
                reject_secrets(new_input)
                for ref in _workflow_template_refs(new_input):
                    _validate_template_ref(ref, set(spec_by_id.keys()))
            except ApiError:
                return _rej("invalid_input_template")
            self.conn.execute("INSERT OR REPLACE INTO workflow_step_inputs(run_id,step_id,input_json) VALUES(?,?,?)",
                              (run_id, target_step, canonical(new_input)))
            self._wf_audit("workflow_step.updated", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action, "target_step": target_step})
            self._wf_audit("workflow_change.applied", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action, "target_step": target_step})
            return ("applied", None, None)
        if action == "set_next":
            if not isinstance(target_step, str) or target_step not in spec_by_id:
                return _rej("unknown_target_step")
            srow = self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=? AND step_id=?", (run_id, target_step)).fetchone()
            if not srow or srow["state"] not in ("pending", "ready") or srow["task_id"]:
                return _rej("target_not_editable")
            payload_goto = proposal.get("goto", proposal.get("default_goto"))
            if payload_goto is None:
                payload_goto = proposal.get("input", {}).get("goto") if isinstance(proposal.get("input"), dict) else None
            if payload_goto is None:
                return _rej("invalid_goto")
            try:
                _validate_branch_goto(payload_goto, set(spec_by_id.keys()), target_step, "default_goto")
            except ApiError:
                return _rej("invalid_goto")
            self.conn.execute("INSERT OR REPLACE INTO workflow_step_gotos(run_id,step_id,goto) VALUES(?,?,?)",
                              (run_id, target_step, payload_goto))
            self._wf_audit("workflow_step.updated", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action, "target_step": target_step, "goto": payload_goto})
            self._wf_audit("workflow_change.applied", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action, "target_step": target_step})
            return ("applied", None, None)
        if action == "add_step":
            step_def = proposal.get("step")
            if not isinstance(step_def, dict):
                return _rej("invalid_step")
            new_sid = step_def.get("step_id")
            if not isinstance(new_sid, str) or not _STEP_ID_RE.match(new_sid or ""):
                return _rej("invalid_step")
            if new_sid in spec_by_id:
                return _rej("duplicate_step_id")
            run_tl = int(eff_spec.get("time_limit_seconds") or spec.get("time_limit_seconds") or 600)
            try:
                norm = _validate_single_step(step_def, set(spec_by_id.keys()) | {new_sid}, run_tl)
            except ApiError:
                return _rej("invalid_step")
            # 专属步骤目标节点须在线校验：节点未知连接不拦截（无 probe 时放行，
            # 与既有 dedicated dispatch 的 node_probe 门禁一致）；
            # 已注册智能体（若有）须属于目标节点——此处不静默改节点。
            ts = now_iso()
            self.conn.execute("INSERT INTO workflow_run_extra_steps(run_id,step_id,spec_json,created_at) VALUES(?,?,?,?)",
                              (run_id, new_sid, canonical(norm), ts))
            self.conn.execute("INSERT INTO workflow_steps(run_id,step_id,state,attempt,task_id,result_ref,summary,selected,updated_at) VALUES(?,?,?,?,NULL,NULL,NULL,1,?)",
                              (run_id, new_sid, "pending", 0, ts))
            self._wf_audit("workflow_step.added", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action, "target_step": new_sid})
            self._wf_audit("workflow_change.applied", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action, "target_step": new_sid})
            return ("applied", None, None)
        if action == "cancel_step":
            if not isinstance(target_step, str) or target_step not in spec_by_id:
                return _rej("unknown_target_step")
            srow = self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=? AND step_id=?", (run_id, target_step)).fetchone()
            if not srow:
                return _rej("unknown_target_step")
            if srow["state"] in _TERMINAL_STEP_STATES:
                return _rej("target_terminal")
            if srow["state"] == "running" and srow["task_id"]:
                try:
                    self.cancel_task(srow["task_id"], actor)
                except ApiError:
                    return _rej("cancel_failed")
            elif srow["state"] in ("pending", "ready"):
                self._wf_set_step(run_id, target_step, state="cancelled")
            else:
                self._wf_set_step(run_id, target_step, state="cancelled")
            self._wf_audit("workflow_step.cancelled", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action, "target_step": target_step})
            self._wf_audit("workflow_change.applied", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action, "target_step": target_step})
            return ("applied", None, None)
        if action == "cancel_run":
            try:
                self.cancel_workflow_run(run_id, actor)
            except ApiError as e:
                return _rej(f"cancel_run_failed:{e.code}")
            self._wf_audit("workflow_change.applied", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action, "target_step": target_step})
            return ("applied", None, None)
        if action == "request_reassign":
            # 只记录待审批，不自动生效；重派目标在 payload 中（new_node_id/new_agent_id）
            tgt_node = proposal.get("new_node_id") or proposal.get("target_node_id") or ""
            tgt_agent = proposal.get("new_agent_id") or proposal.get("target_agent_id") or ""
            reassign_target = f"{tgt_node}:{tgt_agent}" if (tgt_node or tgt_agent) else None
            self._wf_audit("workflow_change.pending_approval", actor,
                           {"run_id": run_id, "proposal_id": pid, "action": action,
                            "target_step": target_step, "reassign_target": reassign_target})
            return ("pending_approval", None, reassign_target)
        return _rej("unknown_action")

    def list_messages(self, run_id):
        with self.lock:
            if not self._wf_get_run_row(str(run_id)):
                err(404, "not_found", "workflow run not found")
            rows = self.conn.execute("SELECT * FROM agent_messages WHERE run_id=? ORDER BY created_at, message_id", (str(run_id),)).fetchall()
            return {"items": [self._msg_public(r) for r in rows], "count": len(rows)}

    def claim_node_messages(self, node_id, limit=20):
        """领取本节点待投递消息：queued 或 delivered 且租约过期且 attempts<3。
        置 delivered、attempts+1、lease 60s。先做过期扫描。"""
        if not isinstance(node_id, str) or not node_id:
            err(400, "invalid_request", "invalid node_id")
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 100):
            err(400, "invalid_request", "invalid limit")
        with self.lock:
            self.expire_messages()
            now_dt = datetime.now(timezone.utc)
            now_s = now_dt.isoformat().replace("+00:00", "Z")
            lease_exp = (now_dt + timedelta(seconds=MSG_LEASE_SECONDS)).isoformat().replace("+00:00", "Z")
            # 目标节点 = to 节点（无 to_node 时按 to_agent 注册节点回退）
            rows = self.conn.execute(
                """SELECT * FROM agent_messages WHERE state='queued' AND attempts<?
                   ORDER BY created_at LIMIT ?""", (MSG_MAX_ATTEMPTS, limit)).fetchall()
            claimed = []
            for r in rows:
                # 计算目标节点
                tgt_node = self._msg_target_node(r)
                if tgt_node != node_id:
                    continue
                self.conn.execute("UPDATE agent_messages SET state='delivered', attempts=attempts+1, lease_expires_at=?, delivered_at=? WHERE message_id=?",
                                  (lease_exp, now_s, r["message_id"]))
                self._wf_audit("agent_message.delivered", "system:messaging",
                               {"message_id": r["message_id"], "run_id": r["run_id"],
                                "from_step_id": r["from_step_id"], "to_step_id": r["to_step_id"],
                                "kind": r["kind"], "attempts": int(r["attempts"]) + 1})
                claimed.append(r["message_id"])
                if len(claimed) >= limit:
                    break
            # 租约过期重投
            if len(claimed) < limit:
                rows2 = self.conn.execute(
                    "SELECT * FROM agent_messages WHERE state='delivered' AND attempts<? AND (lease_expires_at IS NULL OR lease_expires_at<=?) ORDER BY created_at LIMIT ?",
                    (MSG_MAX_ATTEMPTS, now_s, limit)).fetchall()
                for r in rows2:
                    if r["message_id"] in claimed:
                        continue
                    tgt_node = self._msg_target_node(r)
                    if tgt_node != node_id:
                        continue
                    self.conn.execute("UPDATE agent_messages SET state='delivered', attempts=attempts+1, lease_expires_at=?, delivered_at=? WHERE message_id=?",
                                      (lease_exp, now_s, r["message_id"]))
                    self._wf_audit("agent_message.delivered", "system:messaging",
                                   {"message_id": r["message_id"], "run_id": r["run_id"],
                                    "from_step_id": r["from_step_id"], "to_step_id": r["to_step_id"],
                                    "kind": r["kind"], "attempts": int(r["attempts"]) + 1})
                    claimed.append(r["message_id"])
                    if len(claimed) >= limit:
                        break
            self.conn.commit()
            out = []
            for mid in claimed:
                row = self.conn.execute("SELECT * FROM agent_messages WHERE message_id=?", (mid,)).fetchone()
                if row:
                    out.append(self._msg_public(row))
            return {"items": out, "count": len(out)}

    def _msg_target_node(self, row):
        """消息目标节点：优先目标步骤 spec 的 node；否则按 to_agent 注册表。"""
        run_row = self._wf_get_run_row(row["run_id"])
        if run_row:
            wrow = self._wf_get_workflow_row(run_row["workflow_id"])
            if wrow:
                spec = json.loads(wrow["spec_json"])
                by_id, _ = self._wf_spec_by_id_merged(row["run_id"], spec)
                st = by_id.get(row["to_step_id"])
                if st:
                    tgt = st.get("target") or {}
                    if tgt.get("node_id"):
                        return tgt.get("node_id")
        if row["to_agent_id"]:
            arow = self.conn.execute("SELECT node_id FROM agents WHERE agent_id=?", (row["to_agent_id"],)).fetchone()
            if arow:
                return arow["node_id"]
        # itr-1 修复：目标步不存在/无 node 时按发送步节点回退（仍须领取节点一致才投递由 claim 决定）
        if row["from_node_id"]:
            return row["from_node_id"]
        return None

    def ack_message(self, message_id, node_id, status, error=None):
        if status not in ("delivered", "acked", "failed"):
            err(400, "invalid_request", "status must be delivered|acked|failed")
        with self.lock:
            row = self.conn.execute("SELECT * FROM agent_messages WHERE message_id=?", (message_id,)).fetchone()
            if not row:
                err(404, "not_found", "message not found")
            tgt_node = self._msg_target_node(row)
            if tgt_node is not None and tgt_node != node_id:
                err(403, "forbidden", "message does not belong to this node")
            if row["state"] in ("acked", "expired"):
                return self._msg_public(row)  # 幂等终态重放
            now_dt = datetime.now(timezone.utc)
            now_s = now_dt.isoformat().replace("+00:00", "Z")
            err_str = None
            if error is not None:
                err_str = str(error)[:500]
            if status == "delivered":
                lease_exp = (now_dt + timedelta(seconds=MSG_LEASE_SECONDS)).isoformat().replace("+00:00", "Z")
                self.conn.execute("UPDATE agent_messages SET state='delivered', lease_expires_at=?, error=? WHERE message_id=?",
                                  (lease_exp, err_str, message_id))
                self._wf_audit("agent_message.delivered", "system:messaging",
                               {"message_id": message_id, "run_id": row["run_id"], "kind": row["kind"], "attempts": int(row["attempts"])})
            elif status == "acked":
                self.conn.execute("UPDATE agent_messages SET state='acked', acked_at=?, error=NULL WHERE message_id=?", (now_s, message_id))
                self._wf_audit("agent_message.acked", f"node:{node_id}",
                               {"message_id": message_id, "run_id": row["run_id"], "kind": row["kind"],
                                "from_step_id": row["from_step_id"], "to_step_id": row["to_step_id"]})
            else:  # failed
                # attempts 已在 claim 时 +1；达上限或显式 failed → failed
                # 可重试：回到 queued 等租约/重投（仅当 attempts<3 且未过期）
                attempts = int(row["attempts"])
                if attempts >= MSG_MAX_ATTEMPTS:
                    self.conn.execute("UPDATE agent_messages SET state='failed', error=? WHERE message_id=?", (err_str or "failed", message_id))
                    self._wf_audit("agent_message.failed", f"node:{node_id}",
                                   {"message_id": message_id, "run_id": row["run_id"], "kind": row["kind"], "error": err_str})
                else:
                    self.conn.execute("UPDATE agent_messages SET state='queued', lease_expires_at=NULL, error=? WHERE message_id=?", (err_str or "failed", message_id))
                    self._wf_audit("agent_message.failed", f"node:{node_id}",
                                   {"message_id": message_id, "run_id": row["run_id"], "kind": row["kind"], "error": err_str, "will_retry": True})
            self.conn.commit()
            row2 = self.conn.execute("SELECT * FROM agent_messages WHERE message_id=?", (message_id,)).fetchone()
            return self._msg_public(row2)

    def decide_change_proposal(self, run_id, proposal_id, approve, actor):
        """request_reassign 审批：approve 时改 target（同租户已注册且节点在线的步骤）。"""
        with self.lock:
            row = self.conn.execute("SELECT * FROM agent_messages WHERE run_id=? AND proposal_id=?", (str(run_id), proposal_id)).fetchone()
            if not row:
                err(404, "not_found", "proposal not found")
            if row["proposal_state"] != "pending_approval":
                err(409, "invalid_state_conflict", f"proposal is {row['proposal_state']}")
            if not approve:
                self.conn.execute("UPDATE agent_messages SET proposal_state='rejected', proposal_reason='approval_rejected' WHERE message_id=?", (row["message_id"],))
                self._wf_audit("workflow_change.rejected", actor,
                               {"run_id": str(run_id), "proposal_id": proposal_id, "action": "request_reassign",
                                "target_step": row["to_step_id"], "reason": "approval_rejected"})
                self.conn.commit()
                r2 = self.conn.execute("SELECT * FROM agent_messages WHERE message_id=?", (row["message_id"],)).fetchone()
                return self._msg_public(r2)
            # approve：解析目标（payload new_node/new_agent 或 reassign_target 列）
            tgt_str = row["reassign_target"] or ""
            new_node, _, new_agent = tgt_str.partition(":")
            try:
                payload = json.loads(row["payload"]) if row["payload"] else {}
            except Exception:
                payload = {}
            new_node = new_node or payload.get("new_node_id") or payload.get("target_node_id") or ""
            new_agent = new_agent or payload.get("new_agent_id") or payload.get("target_agent_id") or ""
            target_step = payload.get("target_step") or row["to_step_id"]
            # 校验：target_step 存在且未开始（pending/ready、无 task）
            srow = self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=? AND step_id=?", (str(run_id), target_step)).fetchone()
            if not srow:
                err(400, "invalid_request", "target step not found")
            if srow["state"] not in ("pending", "ready") or srow["task_id"]:
                err(409, "invalid_state_conflict", "target step already started")
            run_row = self._wf_get_run_row(str(run_id))
            if not run_row or run_row["state"] in _TERMINAL_RUN_STATES:
                err(409, "terminal_state_conflict", "workflow run is terminal")
            wrow = self._wf_get_workflow_row(run_row["workflow_id"])
            spec = json.loads(wrow["spec_json"]) if wrow else {"steps": []}
            spec_by_id, eff_spec = self._wf_spec_by_id_merged(str(run_id), spec)
            cur_step = spec_by_id.get(target_step)
            if not cur_step:
                err(400, "invalid_request", "target step not in spec")
            old_node = (cur_step.get("target") or {}).get("node_id")
            old_agent = (cur_step.get("target") or {}).get("target_agent_id") or (cur_step.get("target") or {}).get("agent_id")
            # 专属不静默跨节点：approve 必须显式指定新节点/智能体，且与原不同时
            # 要求目标已注册且可用（节点在线：无 probe 时以 agents 注册表为准）。
            if not new_node and not new_agent:
                err(400, "invalid_request", "reassign target required")
            # 目标智能体已注册校验
            cand_agent = new_agent or old_agent
            cand_node = new_node or old_node
            if cand_agent:
                arow = self.conn.execute("SELECT data, node_id FROM agents WHERE agent_id=?", (cand_agent,)).fetchone()
                if not arow:
                    err(400, "invalid_request", "reassign agent not registered")
                if cand_node and arow["node_id"] != cand_node:
                    err(400, "invalid_request", "reassign agent does not belong to target node")
                cand_node = arow["node_id"]
                # 节点在线：probe 存在时须 connected；无 probe 时以卡片状态为准（非 offline）
                card = json.loads(arow["data"])
                if card.get("status") == "offline":
                    err(409, "node_unavailable", "reassign node is offline")
                info = self._probe_connection(cand_node) if cand_node else None
                if info is not None and info["connection"] != "connected":
                    raise _node_unavailable(cand_node, info["connection"])
            # 应用：写 run 级 target 覆盖（复用 extra 表存完整 step）
            new_step = dict(cur_step)
            new_target = dict(cur_step.get("target") or {})
            if cand_node:
                new_target["node_id"] = cand_node
            if cand_agent:
                new_target["agent_id"] = cand_agent
            new_step["target"] = new_target
            # 若原步来自 extra 表则更新该行；否则插入覆盖行（合并时以 extra 优先需防重）
            ex = self.conn.execute("SELECT step_id FROM workflow_run_extra_steps WHERE run_id=? AND step_id=?", (str(run_id), target_step)).fetchone()
            ts = now_iso()
            if ex:
                self.conn.execute("UPDATE workflow_run_extra_steps SET spec_json=? WHERE run_id=? AND step_id=?", (canonical(new_step), str(run_id), target_step))
            else:
                self.conn.execute("INSERT INTO workflow_run_extra_steps(run_id,step_id,spec_json,created_at) VALUES(?,?,?,?)",
                                  (str(run_id), target_step, canonical(new_step), ts))
            self.conn.execute("UPDATE agent_messages SET proposal_state='applied' WHERE message_id=?", (row["message_id"],))
            self._wf_audit("workflow_step.updated", actor,
                           {"run_id": str(run_id), "proposal_id": proposal_id, "action": "request_reassign",
                            "target_step": target_step, "from_node": old_node, "to_node": cand_node})
            self._wf_audit("workflow_change.applied", actor,
                           {"run_id": str(run_id), "proposal_id": proposal_id, "action": "request_reassign", "target_step": target_step})
            self.conn.commit()
            r2 = self.conn.execute("SELECT * FROM agent_messages WHERE message_id=?", (row["message_id"],)).fetchone()
            return self._msg_public(r2)

    # ---- scheduler ----
    def _wf_set_step(self, run_id, step_id, **cols):
        sets = ", ".join(f"{k}=?" for k in cols)
        self.conn.execute(f"UPDATE workflow_steps SET {sets},updated_at=? WHERE run_id=? AND step_id=?",
                          (*cols.values(), now_iso(), run_id, step_id))

    def _wf_set_run_state(self, run_id, state, error=None):
        ts = now_iso()
        if error is not None:
            self.conn.execute("UPDATE workflow_runs SET state=?,error=?,updated_at=? WHERE run_id=?",
                              (state, canonical(error) if isinstance(error, dict) else error, ts, run_id))
        else:
            self.conn.execute("UPDATE workflow_runs SET state=?,updated_at=? WHERE run_id=?", (state, ts, run_id))

    def _wf_sync_run_state(self, run_id):
        """Recompute the run state from its steps (lock held). Returns True
        if the run advanced. Never fabricates node confirmation: a
        cancelling run stays cancelling while any active task remains."""
        row = self._wf_get_run_row(run_id)
        # ADR-0012：paused 由 Guard 熔断冻结，同步不得覆盖（恢复走 resume）。
        if not row or row["state"] in ("succeeded", "failed", "cancelled", "paused"):
            return False
        srows = self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall()
        states = [r["state"] for r in srows]
        if row["state"] == "cancelling":
            live = False
            for sr in srows:
                if sr["task_id"]:
                    trow = self.conn.execute("SELECT state FROM tasks WHERE task_id=?", (sr["task_id"],)).fetchone()
                    if trow and trow["state"] not in TERMINAL:
                        live = True
                        break
            if live:
                return False
            # Confirmed: every active task is terminal (nodes acked or
            # tasks ended meanwhile). Non-succeeded steps read cancelled.
            for sr in srows:
                if sr["state"] != "succeeded":
                    self._wf_set_step(run_id, sr["step_id"], state="cancelled")
            self._wf_set_run_state(run_id, "cancelled")
            self._wf_audit("workflow_run.cancelled", "system:workflow", {"run_id": run_id, "state": "cancelled"})
            return True
        # A failed step only fails the run when its own on_failure is
        # "fail" (checked by the caller before syncing); on_failure=
        # "continue" failures are recorded on the step and the run
        # proceeds (all-join successors are skipped, any-join may run).
        if self._wf_run_should_fail(run_id, srows):
            self._wf_set_run_state(run_id, "failed", {"code": "workflow_run_failed"})
            self._wf_audit("workflow_run.failed", "system:workflow", {"run_id": run_id, "state": "failed"})
            return True
        if "cancelled" in states and not any(s in ("pending", "ready", "running") for s in states):
            busy = False
            for sr in srows:
                if sr["task_id"]:
                    trow = self.conn.execute("SELECT state FROM tasks WHERE task_id=?", (sr["task_id"],)).fetchone()
                    if trow and trow["state"] not in TERMINAL:
                        busy = True
                        break
            if not busy:
                for sr in srows:
                    if sr["state"] not in ("succeeded", "failed"):
                        self._wf_set_step(run_id, sr["step_id"], state="cancelled")
                self._wf_set_run_state(run_id, "cancelled")
                self._wf_audit("workflow_run.cancelled", "system:workflow", {"run_id": run_id, "state": "cancelled"})
                return True
            return False
        if states and all(s in _TERMINAL_STEP_STATES for s in states):
            # Every step terminal and no fail-failure (checked above):
            # succeeded when no step was skipped for a non-branch reason
            # (branch_not_taken skipped does not fail the run, ADR-0010).
            bad_skip = any(r["state"] == "skipped" and r["skip_reason"] != "branch_not_taken"
                           for r in srows)
            if bad_skip:
                self._wf_set_run_state(run_id, "failed", {"code": "workflow_run_failed"})
                self._wf_audit("workflow_run.failed", "system:workflow", {"run_id": run_id, "state": "failed"})
            else:
                self._wf_set_run_state(run_id, "succeeded")
                self._wf_audit("workflow_run.succeeded", "system:workflow", {"run_id": run_id, "state": "succeeded"})
            return True
        if row["state"] == "pending" and any(s in ("ready", "running") for s in states):
            self._wf_set_run_state(run_id, "running")
        return False

    def _wf_run_should_fail(self, run_id, srows=None):
        """True when any failed step has on_failure=fail (spec lookup)."""
        row = self._wf_get_run_row(run_id)
        if not row:
            return False
        wrow = self._wf_get_workflow_row(row["workflow_id"])
        if not wrow:
            return False
        spec_by_id, _eff = self._wf_spec_by_id_merged(run_id, json.loads(wrow["spec_json"]))
        if srows is None:
            srows = self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall()
        for sr in srows:
            if sr["state"] == "failed" and spec_by_id.get(sr["step_id"], {}).get("on_failure", "fail") == "fail":
                return True
            # 分支未选中 skipped 不导致失败；其余 skipped 仍失败 run。
            if sr["state"] == "skipped" and sr["skip_reason"] != "branch_not_taken":
                return True
        return False

    def _wf_step_results(self, run_id):
        out = {}
        for sr in self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall():
            entry = {"result_ref": sr["result_ref"], "summary": sr["summary"]}
            if sr["task_id"]:
                trow = self.conn.execute("SELECT data FROM tasks WHERE task_id=?", (sr["task_id"],)).fetchone()
                if trow:
                    t = json.loads(trow["data"])
                    if entry["result_ref"] is None:
                        entry["result_ref"] = t.get("result_ref")
                    if entry["summary"] is None and isinstance(t.get("checkpoint"), dict):
                        entry["summary"] = t["checkpoint"].get("summary")
            out[sr["step_id"]] = entry
        return out

    def _wf_task_outcome(self, run_id, spec_by_id, sr):
        """Mirror a step's current task outcome. Lock held. Returns True
        if the step state changed."""
        if not sr["task_id"] or sr["state"] in _TERMINAL_STEP_STATES:
            return False
        trow = self.conn.execute("SELECT data,state FROM tasks WHERE task_id=?", (sr["task_id"],)).fetchone()
        if not trow:
            return False
        tstate = trow["state"]
        if tstate not in TERMINAL and tstate != "failed":
            # Refresh summary from the latest checkpoint while alive.
            if tstate in ("checkpointed", "running"):
                t = json.loads(trow["data"])
                cp = t.get("checkpoint") if isinstance(t.get("checkpoint"), dict) else None
                if sr["state"] == "running" and cp and cp.get("summary"):
                    self._wf_set_step(run_id, sr["step_id"], summary=cp.get("summary"))
                    return True
            return False
        t = json.loads(trow["data"])
        cp = t.get("checkpoint") if isinstance(t.get("checkpoint"), dict) else None
        summary = cp.get("summary") if cp else sr["summary"]
        if tstate == "done":
            # ADR-0010：任务上报的合法 decision 记入步骤（镜像在评估时读）。
            self._wf_set_step(run_id, sr["step_id"], state="succeeded",
                              result_ref=t.get("result_ref"), summary=summary,
                              decision=t.get("decision"))
            self._wf_audit("workflow_step.succeeded", "system:workflow",
                           {"run_id": run_id, "step_id": sr["step_id"], "task_id": sr["task_id"]})
            # ADR-0012 L2: 验收/证据守门（步骤 succeeded 后校验）。
            self._guard_check_step_success(run_id, spec_by_id.get(sr["step_id"]) or {},
                                           sr["step_id"], summary, t)
            return True
        if tstate == "cancelled":
            self._wf_set_step(run_id, sr["step_id"], state="cancelled", summary=summary)
            return True
        # failed
        spec_step = spec_by_id[sr["step_id"]]
        attempt = int(sr["attempt"] or 1)
        if attempt <= spec_step.get("max_retries", 0):
            # Re-ready for the next attempt. step.attempt keeps the last
            # launched attempt number; the launcher increments it.
            self._wf_set_step(run_id, sr["step_id"], state="ready", task_id=None,
                              result_ref=None, summary=summary)
            return True
        self._wf_set_step(run_id, sr["step_id"], state="failed", summary=summary)
        self._wf_audit("workflow_step.failed", "system:workflow",
                       {"run_id": run_id, "step_id": sr["step_id"], "task_id": sr["task_id"],
                        "on_failure": spec_step.get("on_failure", "fail")})
        return True

    def _guard_check_step_success(self, run_id, spec_step, step_id, summary, task):
        """ADR-0012 L2 checks after a step succeeds (lock held).
        acceptance_contains: summary must contain at least one needle.
        requires_evidence: every {path, sha256} must exist under the
        evidence root and hash-match. Any failure trips the run to paused
        (never fakes a pass). Detail carries only paths/rule codes."""
        if not isinstance(spec_step, dict):
            return
        needles = spec_step.get("acceptance_contains")
        if needles:
            hay = summary if isinstance(summary, str) else ""
            if not any(n in hay for n in needles):
                tgt = (task.get("target") or {}) if isinstance(task, dict) else {}
                self._guard_trip_run(run_id, "acceptance_mismatch", step_id=step_id,
                                     agent_id=tgt.get("agent_id"),
                                     detail={"matched": 0})
                return
        evidence = spec_step.get("requires_evidence")
        if evidence:
            root = self._guard_evidence_root()
            for item in evidence:
                rel = item.get("path") if isinstance(item, dict) else None
                want = item.get("sha256") if isinstance(item, dict) else None
                ok = False
                if isinstance(rel, str) and rel and not rel.startswith("/") \
                        and "\\" not in rel \
                        and not any(p == ".." for p in rel.split("/")):
                    try:
                        target = (root / rel).resolve()
                        root_r = root.resolve()
                        if (target == root_r or root_r in target.parents) and target.is_file():
                            h = hashlib.sha256(target.read_bytes()).hexdigest()
                            ok = (h == want)
                    except Exception:
                        ok = False
                if not ok:
                    tgt = (task.get("target") or {}) if isinstance(task, dict) else {}
                    self._guard_trip_run(run_id, "stage_evidence_missing", step_id=step_id,
                                         agent_id=tgt.get("agent_id"),
                                         detail={"path": str(rel) if rel else None})
                    return

    # ---- ADR-0010 动态决策 ---------------------------------------------
    def _wf_branch_context(self, spec_by_id):
        """返回 (targets, dependents_cache 建图所需边, topo 顺序)。"""
        targets = set()
        for st in spec_by_id.values():
            for br in (st.get("branches") or []):
                if br.get("goto") not in _BRANCH_SENTINELS and br.get("goto"):
                    targets.add(br["goto"])
            if st.get("default_goto") not in _BRANCH_SENTINELS and st.get("default_goto"):
                targets.add(st["default_goto"])
        return targets

    def _wf_topo_order(self, spec_by_id):
        indeg = {sid: 0 for sid in spec_by_id}
        children = {sid: [] for sid in spec_by_id}
        for sid, st in spec_by_id.items():
            for d in st.get("depends_on", []):
                indeg[sid] += 1
                children[d].append(sid)
        queue = sorted(s for s, v in indeg.items() if v == 0)
        order = []
        while queue:
            cur = queue.pop(0)
            order.append(cur)
            for nxt in sorted(children[cur]):
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    queue.append(nxt)
            queue.sort()
        for sid in spec_by_id:  # 规格已校验无环，兜底收尾
            if sid not in order:
                order.append(sid)
        return order

    def _wf_dependents_map(self, spec_by_id):
        deps = {sid: [] for sid in spec_by_id}
        for sid, st in spec_by_id.items():
            for d in st.get("depends_on", []):
                deps[d].append(sid)
        return deps

    def _wf_closure(self, start, edges):
        seen, stack = set(), list(edges.get(start, []))
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(edges.get(cur, []))
        return seen

    def _wf_skip_step(self, run_id, sid, reason):
        cur = self.conn.execute("SELECT state, skip_reason FROM workflow_steps WHERE run_id=? AND step_id=?",
                                (run_id, sid)).fetchone()
        if not cur or cur["state"] in _TERMINAL_STEP_STATES:
            return
        self._wf_set_step(run_id, sid, state="skipped", skip_reason=reason)
        self._wf_audit("workflow_step.skipped", "system:workflow",
                       {"run_id": run_id, "step_id": sid, "skip_reason": reason})

    def _wf_evaluate_branch(self, spec_step, decision, summary):
        """按优先级评估：decision 规则 → summary 规则 → default_goto。
        返回 (goto, matched_rule 描述)。"""
        branches = spec_step.get("branches") or []
        for br in branches:
            when = br.get("when") or {}
            if "decision" in when and decision is not None and when["decision"] == decision:
                return br["goto"], {"decision": decision}
        for br in branches:
            when = br.get("when") or {}
            for wk in ("summary_contains", "summary_prefix", "summary_equals"):
                if wk in when:
                    needle = when[wk]
                    hay = summary or ""
                    hit = (needle in hay if wk == "summary_contains"
                           else hay.startswith(needle) if wk == "summary_prefix"
                           else hay == needle)
                    if hit:
                        return br["goto"], {wk: needle}
        return spec_step.get("default_goto") or "__end__", {"default": True}

    def _wf_reset_for_loop(self, run_id, spec_by_id, from_sid, target_sid, ts):
        """回边：目标及其拓扑下游重置 pending（清 task/result/summary/
        decision/skip，attempt 保留、下次 launch +1），run.iterations+1。"""
        order = self._wf_topo_order(spec_by_id)
        idx = {sid: i for i, sid in enumerate(order)}
        downstream = self._wf_closure(target_sid, self._wf_dependents_map(spec_by_id))
        reset_ids = [target_sid] + [s for s in order if s in downstream]
        # 来源步 itself 不在下游闭包中则不重置；若来源位于闭包内（回边
        # 链下游）一并重置以便下一轮重跑（从源步之后重新执行）。来源==目标时不重置。
        for sid in reset_ids:
            if sid == from_sid and sid == target_sid:
                continue
            self._wf_set_step(run_id, sid, state="pending", task_id=None, result_ref=None,
                              summary=None, decision=None, skip_reason=None, selected=1)
        self.conn.execute("UPDATE workflow_runs SET iterations=COALESCE(iterations,0)+1,updated_at=? WHERE run_id=?",
                          (ts, run_id))
        return reset_ids

    def _wf_apply_branch_decisions(self, run_id, spec, spec_by_id):
        """分支步骤成功后评估一次（以 decision+summary+goto 指纹去重）。
        返回 True 表示触发了 __fail__/loop 上限等终局动作。
        在 _wf_advance_run 镜像 outcome 后、失败传播前调用。"""
        row = self._wf_get_run_row(run_id)
        if not row:
            return False
        ts = now_iso()
        targets = self._wf_branch_context(spec_by_id)
        order = self._wf_topo_order(spec_by_id)
        pos = {sid: i for i, sid in enumerate(order)}
        dependents = self._wf_dependents_map(spec_by_id)
        max_iter = spec.get("max_iterations", WORKFLOW_DEFAULT_MAX_ITERATIONS)
        # 已审计过的 (step, decision, summary, visits) 指纹，防重复评估。
        seen_fp = set()
        for a in self.conn.execute("SELECT payload FROM audit WHERE type='workflow_step.decision'").fetchall():
            try:
                p = json.loads(a["payload"] or "{}")
            except Exception:
                continue
            if p.get("run_id") == run_id:
                seen_fp.add((p.get("step_id"), p.get("decision"), p.get("goto")))
        steps = {r["step_id"]: dict(r) for r in
                 self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall()}
        for sid in order:
            sspec = spec_by_id[sid]
            if not sspec.get("branches") and not sspec.get("decision"):
                continue
            cur = steps.get(sid)
            if not cur or cur["state"] != "succeeded":
                continue
            # 仅当该步是 branch target 且未被选中时，不评估（它还没跑）。
            if sid in targets and not cur["selected"]:
                # 仍可能 succeeded 吗？未选中不会跑；防御性跳过。
                if cur["state"] != "succeeded":
                    continue
            fp = (sid, cur.get("decision"), cur.get("summary"))
            # 指纹去重：用 audit 中已记录组合粗判；summary 变化走新评估。
            goto, matched = self._wf_evaluate_branch(sspec, cur.get("decision"), cur.get("summary"))
            audit_key = (sid, cur.get("decision"), goto)
            if audit_key in seen_fp and cur.get("visits"):
                # 回边复跑同一决策时 visits 已递增，允许重复审计（新一轮）。
                pass
            elif audit_key in seen_fp:
                continue
            seen_fp.add(audit_key)
            self._wf_set_step(run_id, sid, decision=cur.get("decision"))
            self._wf_audit("workflow_step.decision", "system:workflow",
                           {"run_id": run_id, "step_id": sid, "decision": cur.get("decision"),
                            "matched_rule": matched, "goto": goto})
            # --- goto 处理 ---
            if goto == "__fail__":
                # 取消在跑兄弟、清理 pending，run 以 branch_fail 失败。
                for sr in self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall():
                    if sr["step_id"] == sid:
                        continue
                    if sr["task_id"] and sr["state"] in ("running", "ready"):
                        try:
                            self.cancel_task(sr["task_id"], "system:workflow")
                        except ApiError:
                            pass
                    elif sr["state"] in ("pending", "ready") and not sr["task_id"]:
                        self._wf_skip_step(run_id, sr["step_id"], "branch_not_taken")
                self._wf_set_run_state(run_id, "failed",
                                       {"code": "branch_fail", "step_id": sid})
                self._wf_audit("workflow_run.failed", "system:workflow",
                               {"run_id": run_id, "state": "failed", "error": "branch_fail"})
                return True
            if goto == "__end__":
                # 后续未被任何已评估分支选中的步骤全部 branch_not_taken 跳过，
                # 但仍可能被更早步骤的分支选中：保守按拓扑序只跳过其后
                # 且未被已选目标覆盖的步骤（由后续 skip 传播统一处理）。
                for later in order[pos[sid] + 1:]:
                    lc = self.conn.execute("SELECT state, selected FROM workflow_steps WHERE run_id=? AND step_id=?",
                                           (run_id, later)).fetchone()
                    if lc and lc["state"] == "pending" and not lc["selected"]:
                        self._wf_skip_step(run_id, later, "branch_not_taken")
                continue
            # goto 为具体步骤：选中它（及其必要的？仅它本身；其 depends_on
            # 未满足的由 readiness 处理）。未选中的同源竞争分支步骤跳过。
            tgt = steps.get(goto)
            if tgt is not None:
                self._wf_set_step(run_id, goto, selected=1, skip_reason=None, visits=int(tgt.get("visits") or 0) + 1)
            # 回边判定：仅目标拓扑位置 <= 当前步才算回边（重置/计 iterations）。
            # 前向目标即使已 succeeded 也不再重置重跑（Bug 2：门控后它本不会抢跑）。
            is_back = (goto in pos and pos[goto] <= pos[sid])
            if is_back:
                cur_iter = int(row["iterations"] or 0) if row else 0
                if cur_iter + 1 > max_iter:
                    for sr in self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall():
                        if sr["task_id"] and sr["state"] in ("running", "ready"):
                            try:
                                self.cancel_task(sr["task_id"], "system:workflow")
                            except ApiError:
                                pass
                    self._wf_set_run_state(run_id, "failed",
                                           {"code": "loop_limit_exceeded", "step_id": sid,
                                            "max_iterations": max_iter})
                    self._wf_audit("workflow_run.failed", "system:workflow",
                                   {"run_id": run_id, "state": "failed", "error": "loop_limit_exceeded"})
                    return True
                self._wf_reset_for_loop(run_id, spec_by_id, sid, goto, ts)
            # 竞争分支跳过：同一来源步的其他 goto 目标（未被本步以外的已
            # 成功分支选中）标记 branch_not_taken；其下游若仅依赖它们亦跳。
            others = set()
            for br in (sspec.get("branches") or []):
                g = br.get("goto")
                if g not in _BRANCH_SENTINELS and g and g != goto:
                    others.add(g)
            if sspec.get("default_goto") not in _BRANCH_SENTINELS and sspec.get("default_goto") and sspec.get("default_goto") != goto:
                others.add(sspec["default_goto"])
            for o in others:
                oc = self.conn.execute("SELECT state, selected FROM workflow_steps WHERE run_id=? AND step_id=?",
                                       (run_id, o)).fetchone()
                if oc and oc["state"] == "pending" and not oc["selected"]:
                    self._wf_skip_step(run_id, o, "branch_not_taken")
        return False

    def _wf_propagate_branch_skips(self, run_id, spec_by_id):
        """已终结（succeeded/failed/skipped 或 __end__ 后）依赖传播：
        pending 且 selected=0 的步骤若其 depends_on 全部终结 →
        branch_not_taken skip；selected=1 的步骤依赖全部终结但未就绪
        （any 未命中等）按原规则在 readiness 中处理，这里不覆盖。"""
        changed = True
        guard = 0
        while changed and guard < 100:
            changed = False
            guard += 1
            steps = {r["step_id"]: dict(r) for r in
                     self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall()}
            for sid, sspec in spec_by_id.items():
                cur = steps.get(sid)
                if not cur or cur["state"] != "pending" or cur["selected"]:
                    continue
                deps = sspec.get("depends_on", [])
                if deps and not all((steps.get(d) or {}).get("state") in _TERMINAL_STEP_STATES for d in deps):
                    continue
                if not deps:
                    # 无依赖的分支目标只可能被分支选中；若没有任何已评估
                    # 分支指向它，此处不跳（等待评估）。已 __end__ 的由
                    # 评估阶段跳过。
                    continue
                self._wf_skip_step(run_id, sid, "branch_not_taken")
                changed = True

    def advance_workflow_runs(self):
        """One scheduler tick over all non-terminal runs. Idempotent and
        re-entrant: safe under the store lock, safe to call repeatedly."""
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM workflow_runs WHERE state IN ('pending','running','cancelling') ORDER BY created_at, run_id").fetchall()
            for row in rows:
                self._wf_advance_run(row["run_id"])
            self.conn.commit()

    def _wf_advance_run(self, run_id):
        row = self._wf_get_run_row(run_id)
        # ADR-0012：paused run 冻结，调度器跳过（恢复走 POST resume）。
        if not row or row["state"] in ("succeeded", "failed", "cancelled", "paused"):
            return
        wrow = self._wf_get_workflow_row(row["workflow_id"])
        if not wrow:
            return
        spec = json.loads(wrow["spec_json"])
        spec_by_id, eff_spec = self._wf_spec_by_id_merged(run_id, spec)
        spec = eff_spec
        # --- run deadline -------------------------------------------------
        if row["state"] in ("pending", "running"):
            try:
                deadline_dt = parse_observed_at(row["deadline_at"])
            except Exception:
                deadline_dt = None
            if deadline_dt is not None and datetime.now(timezone.utc) >= deadline_dt:
                # Cancel active tasks first (existing cancellation flow),
                # then mark the run failed with run_timeout. Tasks that
                # were never started are recorded cancelled; steps of
                # tasks still confirming cancellation keep their mirror
                # outcome on later ticks (run state is already terminal
                # failed, so no new tasks are launched).
                for sr in self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall():
                    if sr["task_id"]:
                        try:
                            self.cancel_task(sr["task_id"], "system:workflow")
                        except ApiError:
                            pass
                    elif sr["state"] not in _TERMINAL_STEP_STATES:
                        self._wf_set_step(run_id, sr["step_id"], state="cancelled")
                self._wf_set_run_state(run_id, "failed", {"code": "run_timeout"})
                self._wf_audit("workflow_run.failed", "system:workflow",
                               {"run_id": run_id, "state": "failed", "error": "run_timeout"})
                return
        # --- mirror task outcomes into steps ------------------------------
        for sr in list(self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall()):
            self._wf_task_outcome(run_id, spec_by_id, sr)
        if row["state"] == "cancelling":
            self._wf_sync_run_state(run_id)
            return
        # --- ADR-0010 分支决策评估（成功步骤 → goto/跳过/回边）----------
        if self._wf_apply_branch_decisions(run_id, spec, spec_by_id):
            self.conn.commit()
            return
        row = self._wf_get_run_row(run_id)
        if row and row["state"] in ("succeeded", "failed", "cancelled"):
            return
        self._wf_propagate_branch_skips(run_id, spec_by_id)
        # --- failure propagation ------------------------------------------
        failed_fail = False
        for sr in self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall():
            if sr["state"] == "failed" and spec_by_id[sr["step_id"]].get("on_failure", "fail") == "fail":
                failed_fail = True
                break
        if failed_fail:
            # Cancel live siblings, skip never-started steps, then the
            # state sync marks the run failed. 已 branch_not_taken 的步骤
            # 保持原 skip_reason（语义不变：非分支 skipped 才失败 run）。
            for sr in self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall():
                if sr["task_id"] and sr["state"] in ("running", "ready"):
                    try:
                        self.cancel_task(sr["task_id"], "system:workflow")
                    except ApiError:
                        pass
                elif sr["state"] in ("pending", "ready") and not sr["task_id"]:
                    if sr["skip_reason"] != "branch_not_taken":
                        self._wf_set_step(run_id, sr["step_id"], state="skipped")
            self._wf_sync_run_state(run_id)
            return
        # --- readiness ------------------------------------------------------
        steps_now = {r["step_id"]: dict(r) for r in self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall()}
        for sid, sspec in spec_by_id.items():
            cur = steps_now.get(sid)
            if not cur or cur["state"] != "pending":
                continue
            deps = sspec.get("depends_on", [])
            if not deps:
                # Bug 1 前向分支门控：无依赖步骤若是某步 branches[].goto /
                # default_goto 目标（_wf_branch_context.targets），且存在前向
                # 来源（来源步在 _wf_topo_order 中的位置 < 目标位置，即来源
                # 在前、目标在后；任务描述的 > 方向按位置数值即来源先行）：
                #   selected=1 → ready（已被选中）；
                #   selected=0 且所有前向来源已终结 → branch_not_taken 跳过；
                #   否则等分支评估（不抢跑）。
                # 只有回边来源（位置 >= 目标）的目标保持入口就绪（循环入口）。
                targets = self._wf_branch_context(spec_by_id)
                if sid in targets:
                    _order = self._wf_topo_order(spec_by_id)
                    _pos = {x: i for i, x in enumerate(_order)}
                    _tpos = _pos.get(sid, -1)
                    def _is_fwd_src(_src):
                        return _src in _pos and _pos[_src] < _tpos
                    srcs_all = [s["step_id"] for s in spec_by_id.values()
                                if any(br.get("goto") == sid for br in (s.get("branches") or []))
                                or s.get("default_goto") == sid]
                    fwd_srcs = [x for x in srcs_all if _is_fwd_src(x)]
                else:
                    fwd_srcs = []
                if fwd_srcs:
                    if cur["selected"]:
                        ready = True
                    elif all((steps_now.get(x) or {}).get("state") in _TERMINAL_STEP_STATES
                             for x in fwd_srcs):
                        self._wf_skip_step(run_id, sid, "branch_not_taken")
                        cur["state"] = "skipped"
                        continue
                    else:
                        ready = False
                else:
                    ready = True
            else:
                dep_states = [(steps_now.get(d) or {}).get("state") for d in deps]
                if sspec.get("join", "all") == "any":
                    ready = any(s == "succeeded" for s in dep_states)
                else:
                    ready = all(s == "succeeded" for s in dep_states)
                if not ready and sspec.get("join", "all") == "all":
                    # A failed/cancelled/skipped predecessor under all-join
                    # (on_failure=continue on that predecessor) means this
                    # step can never run: skip it without faking a result.
                    # 分支跳过（branch_not_taken 前驱）同样使下游无法跑，
                    # 但下游若也是分支目标则以 branch_not_taken 传播。
                    if any(s in ("failed", "cancelled", "skipped") for s in dep_states):
                        dep_not_taken = any(
                            (steps_now.get(d) or {}).get("skip_reason") == "branch_not_taken"
                            for d in deps)
                        if not cur["selected"] or dep_not_taken:
                            reason = "branch_not_taken" if (dep_not_taken and not cur["selected"]) else None
                            if reason:
                                self._wf_skip_step(run_id, sid, reason)
                                cur["state"] = "skipped"
                                continue
                        self._wf_set_step(run_id, sid, state="skipped")
                        cur["state"] = "skipped"
            if ready:
                self._wf_set_step(run_id, sid, state="ready")
                self._wf_audit("workflow_step.ready", "system:workflow",
                               {"run_id": run_id, "step_id": sid, "state": "ready"})
                cur["state"] = "ready"
        # --- launch ready steps (concurrency caps) --------------------------
        steps_now = {r["step_id"]: dict(r) for r in self.conn.execute("SELECT * FROM workflow_steps WHERE run_id=?", (run_id,)).fetchall()}
        active = sum(1 for s in steps_now.values() if s["state"] == "running")
        node_active = {}
        for s in steps_now.values():
            if s["state"] == "running" and s["task_id"]:
                trow = self.conn.execute("SELECT data FROM tasks WHERE task_id=?", (s["task_id"],)).fetchone()
                if trow:
                    t = json.loads(trow["data"])
                    nid = ((t.get("target") or {}).get("node_id") or (t.get("lease") or {}).get("node_id"))
                    if nid:
                        node_active[nid] = node_active.get(nid, 0) + 1
        run_input = json.loads(row["input_json"])
        results = self._wf_step_results(run_id)
        for sid in sorted(spec_by_id):
            cur = steps_now.get(sid)
            if not cur or cur["state"] != "ready" or cur["task_id"]:
                continue
            if active >= WORKFLOW_RUN_CONCURRENCY:
                break
            sspec = spec_by_id[sid]
            target = sspec.get("target") or {}
            node_id = target.get("node_id")
            if node_id and node_active.get(node_id, 0) >= WORKFLOW_NODE_CONCURRENCY:
                continue
            attempt = int(cur["attempt"] or 0) + 1
            # Retry backoff: a re-readied step waits until its recorded
            # updated_at + backoff has elapsed (created_at anchored);
            # attempt 1 never waits.
            backoff_secs = sspec.get("retry_backoff_seconds", 0)
            if attempt > 1 and backoff_secs:
                try:
                    ready_at = parse_observed_at(cur["updated_at"])
                except Exception:
                    ready_at = None
                if ready_at is not None and datetime.now(timezone.utc) < ready_at + timedelta(seconds=backoff_secs):
                    continue
            expanded_input = _expand_templates(sspec.get("input"), run_input, results)
            # ADR-0010：声明了 decision 的步骤在 task input 写入受控保留
            # 字段 _fleet_decision（仅 key/allowed），不进入 prompt 模板。
            dec_decl = sspec.get("decision")
            if isinstance(dec_decl, dict) and isinstance(expanded_input, dict):
                fleet_dec = {"allowed": list(dec_decl.get("allowed") or [])}
                if dec_decl.get("key"):
                    fleet_dec["key"] = dec_decl["key"]
                expanded_input = dict(expanded_input)
                expanded_input[WF_STEP_DECISION_KEY] = fleet_dec
            task_req = {
                "idempotency_key": f"wf:{run_id}:{sid}:{attempt}",
                "mode": sspec["mode"], "target": target,
                "input": expanded_input, "acceptance": sspec["acceptance"],
                "budget": sspec["budget"], "permission_scope": sspec["permission_scope"],
            }
            # Dedicated dispatch to a down node raises 409 node_unavailable
            # in create_task; keep the step ready and retry next tick
            # instead of failing the whole run for a transient outage.
            try:
                created, _status = self.create_task(
                    task_req, "system:workflow",
                    workflow={"run_id": run_id, "step_id": sid, "attempt": attempt})
            except ApiError:
                continue
            self._wf_set_step(run_id, sid, state="running", attempt=attempt, task_id=created["task_id"],
                              visits=int(cur.get("visits") or 0) + (0 if dec_decl else 1),
                              selected=1, skip_reason=None)
            self._wf_audit("workflow_step.task_created", "system:workflow",
                           {"run_id": run_id, "step_id": sid, "task_id": created["task_id"], "attempt": attempt})
            active += 1
            if node_id:
                node_active[node_id] = node_active.get(node_id, 0) + 1
        # --- run-level sync ---------------------------------------------------
        self._wf_sync_run_state(run_id)

    # ---- audit
    def list_audit(self, task_id=None, after_sequence=0, limit=100):
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            err(400, "invalid_request", "invalid after_sequence")
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 500):
            err(400, "invalid_request", "invalid limit")
        q = "SELECT * FROM audit WHERE seq > ?"
        args = [after_sequence]
        if task_id:
            q += " AND task_id=?"; args.append(task_id)
        q += " ORDER BY seq LIMIT ?"; args.append(limit)
        rows = self.conn.execute(q, args).fetchall()
        items = []
        for r in rows:
            try:
                payload = json.loads(r["payload"]) if r["payload"] else {}
            except Exception:
                payload = {}
            items.append({"event_id": r["event_id"], "task_id": r["task_id"], "sequence": int(r["seq"]),
                          "type": r["type"], "actor": r["actor"], "payload": payload, "created_at": r["created_at"]})
        # AuditEvent schema requires task_id; filter out null-task events when returning schema-shaped items? Keep only task events for API, but audit.read tests use task_id filter. For unfiltered, include with task_id="" would violate? Schema only in openapi components (task_id required string). To stay schema-valid, exclude non-task audit events from API output.
        items = [i for i in items if i["task_id"]]
        return {"items": items}

    def close(self):
        with self.lock:
            self.conn.close()
