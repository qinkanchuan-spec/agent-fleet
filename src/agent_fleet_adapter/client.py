"""Minimal control-plane HTTP client for the node adapter.

Error taxonomy (never swallowed):
  AuthError      401/403 - credential/permission problem; do not retry as-is
  ConflictError  409 with machine code (stale fencing, terminal, conflicts)
  TransientError network errors / 5xx - retryable with backoff via outbox
  BadRequestError 400 - caller bug; not retried automatically
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from urllib.parse import quote


class ControlPlaneError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


class AuthError(ControlPlaneError):
    pass


class ConflictError(ControlPlaneError):
    pass


class TransientError(ControlPlaneError):
    pass


class BadRequestError(ControlPlaneError):
    pass


class Client:
    def __init__(self, base_url: str, node_token: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self._token = node_token  # memory only; never logged/persisted
        self.timeout = timeout

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        url = self.base_url + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self._token)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            code, message = "http_error", f"HTTP {e.code}"
            try:
                payload = json.loads(e.read().decode("utf-8") or "{}")
                code = str(payload.get("code") or code)
                message = str(payload.get("message") or message)
            except Exception:
                pass
            if e.code in (401, 403):
                raise AuthError(e.code, code, message)
            if e.code == 409:
                raise ConflictError(e.code, code, message)
            if e.code == 400:
                raise BadRequestError(e.code, code, message)
            if e.code >= 500:
                raise TransientError(e.code, code, message)
            raise ControlPlaneError(e.code, code, message)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            raise TransientError(0, "network_error", type(e).__name__)

    def set_token(self, token: str) -> None:
        """Replace the in-memory node token (credential self-refresh).

        The token stays memory-only: never logged, persisted by the client,
        or included in reprs/errors. Callers that persist it (StatusReporter
        token file) are responsible for safe storage."""
        if not isinstance(token, str) or not token:
            raise ValueError("node token must be a non-empty string")
        self._token = token

    def refresh_credential(self, ttl_seconds: int = 604800) -> dict:
        """Self-service credential refresh (POST /v1/node/credentials/refresh).

        Uses the current in-memory token; the control plane issues a NEW
        credential for this node without revoking the old one. Returns the
        issuance-shaped response dict (including the new token once).
        Error taxonomy matches _call: AuthError on 401/403, TransientError
        on network/5xx, BadRequestError on 400 (e.g. TTL out of range)."""
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not (60 <= ttl_seconds <= 604800):
            raise ValueError("ttl_seconds must be an integer in 60..604800")
        return self._call("POST", "/v1/node/credentials/refresh",
                          {"ttl_seconds": int(ttl_seconds)})

    def claim(self, node_id: str, capabilities, max_tasks: int = 1):
        resp = self._call("POST", "/v1/node/tasks/claim",
                          {"node_id": node_id, "capabilities": list(capabilities), "max_tasks": max_tasks})
        return resp.get("tasks") or []

    def post_running(self, task_id: str, fencing_token: int):
        return self._call("POST", f"/v1/tasks/{task_id}/running", {"fencing_token": fencing_token})

    def post_checkpoint(self, task_id: str, payload: dict):
        return self._call("POST", f"/v1/tasks/{task_id}/checkpoints", payload)

    def post_result(self, task_id: str, fencing_token: int, result_ref: str, decision: str | None = None):
        body = {"fencing_token": fencing_token, "result_ref": result_ref}
        if decision is not None:
            body["decision"] = decision
        return self._call("POST", f"/v1/tasks/{task_id}/result", body)

    def post_failed(self, task_id: str, fencing_token: int, error: dict):
        return self._call("POST", f"/v1/tasks/{task_id}/failed",
                          {"fencing_token": fencing_token, "error": error})

    def post_cancellation_ack(self, task_id: str, fencing_token: int, outcome: str):
        return self._call("POST", f"/v1/tasks/{task_id}/cancellation-ack",
                          {"fencing_token": fencing_token, "outcome": outcome})

    def get_active_tasks(self):
        """This node's active-task summaries (GET /v1/node/tasks/active).

        Returns the ``tasks`` list (each: task_id/state/agent_id/
        fencing_token; never task input or credentials).  A malformed
        response envelope (non-dict body or non-list ``tasks``) raises
        ControlPlaneError so callers fail closed instead of treating a
        broken payload as "no active tasks".  Error taxonomy matches
        _call: AuthError on 401/403, TransientError on network/5xx."""
        resp = self._call("GET", "/v1/node/tasks/active")
        if not isinstance(resp, dict) or not isinstance(resp.get("tasks"), list):
            raise ControlPlaneError(0, "invalid_active_tasks_response",
                                    "malformed active-tasks response")
        return resp["tasks"]

    # --- ADR-0011 消息总线（节点侧） -----------------------------------------
    def claim_messages(self, node_id: str, limit: int = 20):
        resp = self._call("GET", f"/v1/node/messages?node_id={quote(str(node_id), safe='')}&limit={int(limit)}")
        if not isinstance(resp, dict) or not isinstance(resp.get("items"), list):
            raise ControlPlaneError(0, "invalid_messages_response", "malformed messages response")
        return resp["items"]

    def ack_message(self, message_id: str, status: str, error: str | None = None):
        body = {"status": status}
        if error is not None:
            body["error"] = error
        return self._call("POST", f"/v1/node/messages/{quote(str(message_id), safe='')}/ack", body)

    def create_message(self, run_id: str, payload: dict):
        return self._call("POST", f"/v1/workflow-runs/{quote(str(run_id), safe='')}/messages", payload)

    def get_node_task_state(self, task_id: str, fencing_token: int):
        """ADR-0004 node-readable task state (lease owner + fencing only).
        Non-owner -> ControlPlaneError 404; stale fencing -> ConflictError."""
        return self._call("GET", f"/v1/node/tasks/{task_id}?fencing_token={int(fencing_token)}")

    def get_task(self, task_id: str):
        """Control-plane task read (requires a control-plane role;
        node tokens get 401/403 - callers must handle AuthError)."""
        return self._call("GET", f"/v1/tasks/{task_id}")

    def patch_agent_status(self, agent_id: str, status: str, observed_at: str):
        """Report one AgentCard status heartbeat (ADR-0006).

        The node identity comes from the node token; the control plane
        enforces ownership and rejects stale observed_at values.
        """
        if status not in ("online", "busy", "offline", "draining"):
            raise ValueError("unsupported agent status")
        return self._call(
            "PATCH",
            f"/v1/agents/{quote(str(agent_id), safe='')}/status",
            {"status": status, "observed_at": observed_at},
        )
