"""Phase-1 local control-plane HTTP API (Python standard library only).

Auth tokens are read ONLY from environment variables at runtime:
  AGENT_FLEET_CONTROL_TOKEN     -> ControlPlaneBearer (broad local roles)
  AGENT_FLEET_CONTROL_TOKENS    -> JSON mapping token->roles (env only, never logged)
  AGENT_FLEET_NODE_TOKENS       -> JSON mapping token->node_id (env only, never logged)
Invalid token-map JSON fails fast at startup (no silent fallback).

For local thin-slice testing, if none of the above are set, runtime-generated
ephemeral tokens are created in-memory and exposed ONLY via the server object
returned by create_server() (attribute ``dev_tokens``) — never written to disk,
logs, or source. Production use must set env tokens.

Each server carries its own store/token state on the server instance
(``self.server`` in handlers); there is no shared class-level per-server state,
so multiple servers in one process are isolated.

Endpoints mirror docs/api/openapi.yaml stage-1 paths (incl. ADR-0003 D-09/D-10
running/failed reports). No real node Gateway calls.

Browser login: POST /v1/session/login accepts the control-plane token ONLY
via the Authorization: Bearer header, validates it against control_tokens,
and issues a random session id in a Secure/HttpOnly/SameSite=Strict cookie
(plaintext never stored; only its SHA-256 digest lives in the Store).
GET /v1/session reports login state/roles; POST /v1/session/logout revokes
it. Control-plane APIs accept Bearer OR a valid session cookie. Tokens and
session ids are never written to localStorage/sessionStorage/URL/logs.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

from .store import Store, ApiError, PERMISSIONS, CATALOG_VERSION
from .nodeprobe import build_probe_from_env
from .onboarding import (OnboardingService, SubprocessJoinCodeIssuer,
                         build_issuer_from_env, validate_batch_body)

MAX_BODY_BYTES = 1024 * 1024
SESSION_COOKIE_NAME = "af_session"
SESSION_COOKIE_PATH = "/"
WEB_ROOT = Path(__file__).resolve().parents[2] / "web"
_STATIC_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}


def _parse_token_map(env_name: str, raw: str):
    try:
        data = json.loads(raw)
    except Exception:
        raise RuntimeError(f"invalid JSON in environment variable {env_name}")
    if not isinstance(data, dict):
        raise RuntimeError(f"environment variable {env_name} must be a JSON object")
    for k, v in data.items():
        if not isinstance(k, str) or not k:
            raise RuntimeError(f"environment variable {env_name} has an invalid token key")
        if env_name == "AGENT_FLEET_CONTROL_TOKENS":
            ok = (isinstance(v, list) and v and all(isinstance(r, str) and r for r in v)) or (isinstance(v, str) and v)
            if not ok:
                raise RuntimeError(f"environment variable {env_name} has invalid roles for a token")
        else:
            if not isinstance(v, str) or not v:
                raise RuntimeError(f"environment variable {env_name} has an invalid node_id for a token")
    return data


def _load_token_maps():
    control = {}   # token -> set(roles)
    nodes = {}     # token -> node_id
    raw_c = os.environ.get("AGENT_FLEET_CONTROL_TOKENS", "")
    if raw_c:
        for tok, roles in _parse_token_map("AGENT_FLEET_CONTROL_TOKENS", raw_c).items():
            control[str(tok)] = set(roles) if isinstance(roles, list) else {str(roles)}
    single = os.environ.get("AGENT_FLEET_CONTROL_TOKEN", "")
    if single:
        control.setdefault(single, {"viewer", "dispatcher", "takeover-approver", "node-manager", "auditor"})
    raw_n = os.environ.get("AGENT_FLEET_NODE_TOKENS", "")
    if raw_n:
        for tok, nid in _parse_token_map("AGENT_FLEET_NODE_TOKENS", raw_n).items():
            nodes[str(tok)] = str(nid)
    return control, nodes


def _actor_for_token(token: str) -> str:
    """Stable, unique-per-token, one-way actor identity (never returns the token)."""
    fp = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    return f"control:{fp}"


class Handler(BaseHTTPRequestHandler):
    # No class-level store/token state: everything lives on self.server.

    def log_message(self, fmt, *args):  # suppress token-bearing logs
        pass

    def _send(self, status, obj, extra_headers=None):
        body = json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, e: ApiError):
        self._send(e.status, {"code": e.code, "message": e.message, "retryable": e.retryable})

    def _internal_error(self, exc: Exception):
        # Desensitized internal log: exception type only, never message/paths/SQL.
        try:
            sys.stderr.write(f"internal_error type={type(exc).__name__}\n")
            sys.stderr.flush()
        except Exception:
            pass
        self._send(500, {"code": "internal_error", "message": "internal error", "retryable": False})

    def _body(self):
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len == "":
            return {}
        try:
            length = int(raw_len)
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_request", "invalid Content-Length")
        if length < 0 or length > MAX_BODY_BYTES:
            raise ApiError(400, "invalid_request", "request body too large")
        if length == 0:
            return {}
        raw = self.rfile.read(length)

        def _no_dupes(pairs):
            obj = {}
            for k, v in pairs:
                if k in obj:
                    raise ValueError("duplicate key")
                obj[k] = v
            return obj

        def _bad_constant(_x):
            raise ValueError("invalid constant")

        try:
            data = json.loads(raw.decode("utf-8") or "{}",
                               object_pairs_hook=_no_dupes,
                               parse_constant=_bad_constant)
        except Exception:
            raise ApiError(400, "invalid_request", "invalid JSON body")
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_request", "request body must be a JSON object")
        return data

    def _bearer(self):
        h = self.headers.get("Authorization") or ""
        if h.lower().startswith("bearer "):
            return h[7:].strip()
        return ""

    def _session_cookie(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            part = part.strip()
            if part.startswith(SESSION_COOKIE_NAME + "="):
                return part[len(SESSION_COOKIE_NAME) + 1:].strip()
        return ""

    def _control(self, *roles):
        tokens = self.server.control_tokens
        tok = self._bearer()
        if tok and tok in tokens:
            have = tokens[tok]
            actor = _actor_for_token(tok)
        else:
            # Browser session cookie (issued by POST /v1/session/login).
            sess = None
            sid = self._session_cookie()
            if sid:
                try:
                    sess = self.server.store_obj.get_control_session(sid)
                except Exception:
                    sess = None
            if not sess:
                raise ApiError(401, "unauthorized", "missing or invalid control-plane token")
            have = set(sess["roles"])
            actor = sess["actor"]
        if roles and not (have & set(roles)):
            raise ApiError(403, "forbidden", "control-plane role not permitted")
        return actor, have

    def _optional_control(self):
        """Return (actor, roles) for Bearer or a live session cookie, else None.
        Used by GET /v1/session which reports logged-out state instead of 401."""
        tok = self._bearer()
        tokens = self.server.control_tokens
        if tok and tok in tokens:
            return _actor_for_token(tok), sorted(tokens[tok])
        sid = self._session_cookie()
        if sid:
            try:
                sess = self.server.store_obj.get_control_session(sid)
            except Exception:
                sess = None
            if sess:
                return sess["actor"], list(sess["roles"])
        return None

    @staticmethod
    def _session_cookie_header(session_id, max_age):
        return (f"af_session={session_id}; Path=/; Max-Age={int(max_age)}; "
                "HttpOnly; Secure; SameSite=Strict")

    @classmethod
    def _clear_session_cookie_header(cls):
        return "af_session=; Path=/; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; HttpOnly; Secure; SameSite=Strict"

    def _node(self):
        tok = self._bearer()
        tokens = self.server.node_tokens
        if tok and tok in tokens:
            nid = tokens[tok]
            return nid, f"node:{nid}"
        # Persisted PoC credentials (hash-only in Store). Env map remains compat path.
        try:
            nid = self.server.store_obj.authenticate_node_credential(tok)
        except Exception:
            nid = None
        if nid:
            return nid, f"node:{nid}"
        raise ApiError(401, "unauthorized", "missing or invalid node token")

    @staticmethod
    def _int_query(qs, name, default, lo, hi=None):
        raw = qs.get(name)
        if raw is None or raw == "":
            return default
        if not re.fullmatch(r"-?\d+", str(raw)):
            raise ApiError(400, "invalid_request", f"invalid {name}")
        v = int(raw)
        if v < lo or (hi is not None and v > hi):
            raise ApiError(400, "invalid_request", f"invalid {name}")
        return v

    def do_GET(self):
        try:
            self._route("GET")
        except ApiError as e:
            self._error(e)
        except Exception as e:  # pragma: no cover
            self._internal_error(e)

    def do_POST(self):
        try:
            self._route("POST")
        except ApiError as e:
            self._error(e)
        except Exception as e:  # pragma: no cover
            self._internal_error(e)

    def do_PATCH(self):
        try:
            self._route("PATCH")
        except ApiError as e:
            self._error(e)
        except Exception as e:  # pragma: no cover
            self._internal_error(e)

    # --- static web preview (same-origin, loopback dev-token injection only)
    def _is_loopback_bind(self):
        try:
            return ipaddress.ip_address(self.server.server_address[0]).is_loopback
        except Exception:
            return False

    def _send_bytes(self, status, data: bytes, ctype: str):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _serve_static(self, rel: str):
        rel = unquote(rel or "")
        if not rel or rel == ".":
            rel = "index.html"
        if "\\" in rel or rel.startswith("/"):
            raise ApiError(404, "not_found", "asset not found")
        parts = [p for p in rel.split("/")]
        if any(p in ("", ".", "..") for p in parts):
            raise ApiError(404, "not_found", "asset not found")
        root = self.server.web_root_obj  # type: ignore[attr-defined]
        target = (root / rel).resolve()
        if root.resolve() not in target.parents and target != root.resolve():
            raise ApiError(404, "not_found", "asset not found")
        if not target.is_file():
            raise ApiError(404, "not_found", "asset not found")
        ctype = _STATIC_TYPES.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        data = target.read_bytes()
        if target.name == "index.html":
            text = data.decode("utf-8")
            dev = getattr(self.server, "dev_tokens", None)
            injected = ""
            if dev and self._is_loopback_bind():
                injected = '<script>window.__AF_DEV_TOKEN__=' + json.dumps(dev["control"]) + ';</script>'
            text = text.replace("<!-- __AF_DEV_TOKEN__ -->", injected)
            data = text.encode("utf-8")
        self._send_bytes(200, data, ctype)

    def _route(self, method):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        s = self.server.store_obj

        # Static web preview (unauthenticated shell; API below stays protected).
        if method == "GET" and path in ("/", "/index.html"):
            self._serve_static("index.html"); return
        if method == "GET" and path.startswith("/assets/"):
            self._serve_static(path[len("/assets/"):]); return
        if method == "GET" and path.startswith("/web/"):
            self._serve_static(path[len("/web/"):]); return

        # --- browser session (cookie login for the official website) ---
        # Login credential travels ONLY in the Authorization header; the
        # response sets a Secure/HttpOnly/SameSite=Strict cookie and never
        # returns the control token or session id in the JSON body.
        if method == "POST" and path == "/v1/session/login":
            tok = self._bearer()
            tokens = self.server.control_tokens
            if not tok or tok not in tokens:
                raise ApiError(401, "unauthorized", "missing or invalid control-plane token")
            # Drain any (ignored) empty body so the connection stays in sync.
            self._body()
            actor = _actor_for_token(tok)
            roles = sorted(tokens[tok])
            ttl = getattr(self.server, "session_ttl_seconds", Store.SESSION_DEFAULT_TTL_SECONDS) or Store.SESSION_DEFAULT_TTL_SECONDS
            sid, expires_at = s.create_control_session(actor, roles, ttl_seconds=ttl)
            self._send(200, {"authenticated": True, "roles": roles, "expires_at": expires_at},
                       extra_headers=[("Set-Cookie", self._session_cookie_header(sid, ttl))])
            return
        if method == "GET" and path == "/v1/session":
            found = self._optional_control()
            if not found:
                self._send(200, {"authenticated": False, "roles": []}); return
            actor, roles = found
            self._send(200, {"authenticated": True, "roles": list(roles), "actor": actor}); return
        if method == "POST" and path == "/v1/session/logout":
            sid = self._session_cookie()
            if sid:
                try:
                    s.revoke_control_session(sid)
                except Exception:
                    pass
            self._body()  # drain/ignore any body
            self._send(200, {"authenticated": False, "roles": []},
                       extra_headers=[("Set-Cookie", self._clear_session_cookie_header())])
            return

        if method == "GET" and path == "/v1/agents":
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            limit = self._int_query(qs, "limit", 50, 1, 200)
            cursor = qs.get("cursor")
            if cursor is not None and cursor != "" and not re.fullmatch(r"\d+", cursor):
                raise ApiError(400, "invalid_request", "invalid cursor")
            self._send(200, s.list_agents(qs.get("node_id"), qs.get("capability"), qs.get("status"), limit, cursor or None))
            return
        if method == "POST" and path == "/v1/agents":
            actor, _ = self._control("node-manager")
            card = self._body()
            out, status = s.register_agent(card, self.headers.get("If-Match"), actor)
            self._send(status, out); return
        m = re.match(r"^/v1/agents/([^/]+)/status$", path)
        if method == "PATCH" and m:
            node_id, _ = self._node()
            body = self._body()
            if "status" not in body or "observed_at" not in body:
                raise ApiError(400, "invalid_request", "status and observed_at required")
            self._send(200, s.update_agent_status(m.group(1), body["status"], body["observed_at"], node_id)); return
        # Control-plane read-only active-task summaries for one agent: powers
        # the web drawer's "当前工作" section. Roles mirror GET /v1/tasks/{id}
        # (viewer/dispatcher/takeover-approver/auditor) — deliberately NOT
        # node-manager and never NodeBearer. This is a distinct route from
        # the node-only GET /v1/node/tasks/active (unchanged below); the
        # summary is server-side truncated and never carries tokens,
        # credentials or full input payloads. Place before the /v1/agents/{id}
        # pattern so the suffix is not swallowed by it.
        m = re.match(r"^/v1/agents/([^/]+)/active-tasks$", path)
        if method == "GET" and m:
            self._control("viewer", "dispatcher", "takeover-approver", "auditor")
            self._send(200, s.list_agent_active_tasks(unquote(m.group(1)))); return
        m = re.match(r"^/v1/agents/([^/]+)$", path)
        if method == "GET" and m:
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            self._send(200, s.get_agent(m.group(1))); return

        if method == "GET" and path == "/v1/map/summary":
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            self._send(200, s.map_summary()); return

        # --- workflow orchestration (stage B; steps are ordinary tasks) ---
        if method == "POST" and path == "/v1/workflows":
            actor, _ = self._control("dispatcher")
            out, status = s.create_workflow(self._body(), actor)
            self._send(status, out); return
        if method == "GET" and path == "/v1/workflows":
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            self._send(200, s.list_workflows()); return
        m = re.match(r"^/v1/workflows/([^/]+)/runs$", path)
        if method == "POST" and m:
            actor, _ = self._control("dispatcher")
            out, status = s.create_workflow_run(unquote(m.group(1)), self._body(), actor)
            self._send(status, out); return
        m = re.match(r"^/v1/workflows/([^/]+)$", path)
        if method == "GET" and m:
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            self._send(200, s.get_workflow(unquote(m.group(1)))); return
        # History list must match BEFORE /v1/workflow-runs/{id}: the exact
        # path compares equal here, so the {id} pattern below (which
        # requires a non-empty segment) never swallows it. Summaries
        # carry no run input / prompt bodies.
        if method == "GET" and path == "/v1/workflow-runs":
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            limit = self._int_query(qs, "limit", 50, 1, 200)
            self._send(200, s.list_workflow_runs(qs.get("workflow_id") or None, limit)); return
        m = re.match(r"^/v1/workflow-runs/([^/]+)/messages$", path)
        if method == "POST" and m:
            body = self._body()
            tok = self._bearer()
            is_node = False
            try:
                node_id, _nactor = self._node()
                is_node = True
            except ApiError:
                node_id = None
            if is_node:
                out, status = s.create_message(unquote(m.group(1)), body, f"node:{node_id}", node_auth=node_id)
            else:
                actor, _ = self._control("dispatcher")
                out, status = s.create_message(unquote(m.group(1)), body, actor)
            self._send(status, out); return
        if method == "GET" and m:
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            try:
                s.expire_messages()
            except Exception:
                pass
            self._send(200, s.list_messages(unquote(m.group(1)))); return
        m = re.match(r"^/v1/workflow-runs/([^/]+)/changes/([^/]+)/approve$", path)
        if method == "POST" and m:
            actor, _ = self._control("takeover-approver", "dispatcher")
            self._body()
            self._send(200, s.decide_change_proposal(unquote(m.group(1)), unquote(m.group(2)), True, actor)); return
        m = re.match(r"^/v1/workflow-runs/([^/]+)/changes/([^/]+)/reject$", path)
        if method == "POST" and m:
            actor, _ = self._control("takeover-approver", "dispatcher")
            self._body()
            self._send(200, s.decide_change_proposal(unquote(m.group(1)), unquote(m.group(2)), False, actor)); return
        if method == "GET" and path == "/v1/node/messages":
            node_id, _ = self._node()
            limit = self._int_query(qs, "limit", 20, 1, 100)
            self._send(200, s.claim_node_messages(node_id, limit)); return
        m = re.match(r"^/v1/node/messages/([^/]+)/ack$", path)
        if method == "POST" and m:
            node_id, _ = self._node()
            body = self._body()
            if "status" not in body:
                raise ApiError(400, "invalid_request", "status required")
            self._send(200, s.ack_message(unquote(m.group(1)), node_id, body.get("status"), body.get("error"))); return
        m = re.match(r"^/v1/workflow-runs/([^/]+)/cancel$", path)
        if method == "POST" and m:
            actor, _ = self._control("dispatcher")
            self._body()  # cancel takes no payload fields (drained for framing)
            out = s.cancel_workflow_run(unquote(m.group(1)), actor)
            self._send(202, out); return
        # ADR-0012 Guard: resume a paused run (approver/dispatcher).
        m = re.match(r"^/v1/workflow-runs/([^/]+)/resume$", path)
        if method == "POST" and m:
            actor, _ = self._control("takeover-approver", "dispatcher")
            self._body()
            self._send(200, s.resume_workflow_run(unquote(m.group(1)), actor)); return
        # ADR-0012 Guard read endpoints (viewer+).
        if method == "GET" and path == "/v1/guard/events":
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            limit = self._int_query(qs, "limit", 50, 1, 500)
            self._send(200, s.list_guard_events(qs.get("run_id") or None, limit)); return
        if method == "GET" and path == "/v1/guard/quarantine":
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            self._send(200, s.list_guard_quarantine()); return
        # ADR-0012 Guard release endpoints (approver/dispatcher).
        m = re.match(r"^/v1/agents/([^/]+)/release$", path)
        if method == "POST" and m:
            actor, _ = self._control("takeover-approver", "dispatcher")
            self._body()
            self._send(200, s.release_guard_quarantine("agent", unquote(m.group(1)), actor)); return
        m = re.match(r"^/v1/nodes/([^/]+)/release$", path)
        if method == "POST" and m:
            actor, _ = self._control("takeover-approver", "dispatcher")
            self._body()
            self._send(200, s.release_guard_quarantine("node", unquote(m.group(1)), actor)); return
        m = re.match(r"^/v1/workflow-runs/([^/]+)$", path)
        if method == "GET" and m:
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            self._send(200, s.get_workflow_run(unquote(m.group(1)))); return

        m = re.match(r"^/v1/nodes/([^/]+)/credentials$", path)
        if m and method == "POST":
            actor, _ = self._control("node-manager")
            out, status = s.create_node_credential(unquote(m.group(1)), self._body(), actor)
            self._send(status, out); return
        if m and method == "GET":
            self._control("node-manager")
            self._send(200, s.list_node_credentials(unquote(m.group(1)))); return
        m = re.match(r"^/v1/node/credentials/([^/]+)/rotate$", path)
        if method == "POST" and m:
            actor, _ = self._control("node-manager")
            out, _st = s.rotate_node_credential(unquote(m.group(1)), self._body(), actor)
            self._send(201, out); return
        # Node self-service credential refresh: NodeBearer only (via _node());
        # control-plane tokens and session cookies are NOT accepted. The node
        # identity comes from the authenticated bearer, never from the body.
        # Body may contain only optional ttl_seconds (60..604800, Store-checked;
        # server floors self-refresh at 7 days for legacy adapters).
        # Issues a NEW credential without revoking the old one; the response
        # carries the new token plaintext exactly once, like issuance.
        if method == "POST" and path == "/v1/node/credentials/refresh":
            node_id, actor = self._node()
            out, _st = s.refresh_node_credential(node_id, self._body(), actor)
            self._send(201, out); return
        m = re.match(r"^/v1/node/credentials/([^/]+)/revoke$", path)
        if method == "POST" and m:
            actor, _ = self._control("node-manager")
            body = self._body()  # only an empty JSON object / empty body is accepted
            self._send(200, s.revoke_node_credential(unquote(m.group(1)), actor, body)); return

        if method == "GET" and path == "/v1/permissions":
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            self._send(200, {"catalog_version": CATALOG_VERSION, "items": PERMISSIONS}); return

        # --- bulk node onboarding (docs/specs/bulk-onboarding.md) ---
        # One-time join codes are returned ONLY in create/retry responses
        # (secret_once=true); GET/list never include them. Secrets are never
        # written to the DB, audit payloads, or logs by this layer.
        ob = self.server.onboarding_obj  # type: ignore[attr-defined]
        if method == "POST" and path == "/v1/onboarding/batches":
            actor, _ = self._control("node-manager")
            body = self._body()
            transport, specs = validate_batch_body(body)
            out, status = ob.create_batch(transport, specs, actor)
            self._send(status, out); return
        if method == "GET" and path == "/v1/onboarding/batches":
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            limit = self._int_query(qs, "limit", 50, 1, 200)
            cursor = qs.get("cursor")
            if cursor is not None and cursor != "" and not re.fullmatch(r"\d+", cursor):
                raise ApiError(400, "invalid_request", "invalid cursor")
            self._send(200, ob.list_batches(status=qs.get("status"), limit=limit, cursor=cursor or None)); return
        m = re.match(r"^/v1/onboarding/batches/([^/]+)/retry$", path)
        if method == "POST" and m:
            actor, _ = self._control("node-manager")
            out, _st = ob.retry_batch(unquote(m.group(1)), actor)
            self._send(200, out); return
        m = re.match(r"^/v1/onboarding/batches/([^/]+)/revoke$", path)
        if method == "POST" and m:
            actor, _ = self._control("node-manager")
            self._send(200, ob.revoke_batch(unquote(m.group(1)), actor)); return
        m = re.match(r"^/v1/onboarding/batches/([^/]+)/items/([^/]+)/status$", path)
        if method == "POST" and m:
            body = self._body()
            tok = self._bearer()
            if (tok and tok in self.server.control_tokens) or self._session_cookie():
                actor, have = self._control("node-manager")
                node_identity = None
            else:
                node_identity, actor = self._node()
            self._send(200, ob.update_item_status(
                unquote(m.group(1)), unquote(m.group(2)), body, actor,
                node_identity=node_identity)); return
        m = re.match(r"^/v1/onboarding/batches/([^/]+)$", path)
        if method == "GET" and m:
            self._control("viewer", "dispatcher", "takeover-approver", "node-manager", "auditor")
            self._send(200, ob.get_batch(unquote(m.group(1)))); return

        if method == "GET" and path == "/v1/audit/events":
            self._control("auditor", "takeover-approver")
            after = self._int_query(qs, "after_sequence", 0, 0, None)
            limit = self._int_query(qs, "limit", 100, 1, 500)
            self._send(200, s.list_audit(qs.get("task_id"), after, limit)); return

        if method == "POST" and path == "/v1/node/tasks/claim":
            node_id, _ = self._node()
            body = self._body()
            if "node_id" not in body or "capabilities" not in body:
                raise ApiError(400, "invalid_request", "node_id and capabilities required")
            if not isinstance(body["node_id"], str) or not body["node_id"]:
                raise ApiError(400, "invalid_request", "invalid node_id")
            caps = body["capabilities"]
            if not isinstance(caps, list) or any(not isinstance(c, str) or len(c) > 64 for c in caps):
                raise ApiError(400, "invalid_request", "invalid capabilities")
            max_tasks = body.get("max_tasks", 1)
            if isinstance(max_tasks, bool) or not isinstance(max_tasks, int) or not (1 <= max_tasks <= 100):
                raise ApiError(400, "invalid_request", "invalid max_tasks")
            claimed = s.claim_tasks(str(body["node_id"]), caps, max_tasks, node_id)
            self._send(200, {"tasks": claimed}); return

        # Node-scoped active-task summaries (ADR-0006): the heartbeat's
        # lighting source for the standalone status_reporter process,
        # which runs no NodeAdapter and therefore has an empty in-memory
        # active set.  NodeBearer only; identity comes from _node(),
        # never from the request.  This route MUST stay above the
        # /v1/node/tasks/{id} pattern below.  Read-only minimal summaries
        # (no input, no credentials, no full task payload).
        if method == "GET" and path == "/v1/node/tasks/active":
            node_id, _ = self._node()
            self._send(200, {"tasks": s.list_node_active_tasks(node_id)}); return

        m = re.match(r"^/v1/node/tasks/([^/]+)$", path)
        if method == "GET" and m:
            # ADR-0004 node cancellation-awareness read path (NodeBearer only).
            node_id, _ = self._node()
            raw_fence = qs.get("fencing_token")
            if raw_fence is None or not re.fullmatch(r"\d+", raw_fence or ""):
                raise ApiError(400, "invalid_request", "fencing_token query parameter is required")
            fence = int(raw_fence)
            if fence < 1:
                raise ApiError(400, "invalid_request", "invalid fencing_token")
            task = s.get_task_for_node(m.group(1), node_id, fence)
            self._send(200, task); return

        if method == "POST" and path == "/v1/tasks":
            actor, _ = self._control("dispatcher")
            task, status = s.create_task(self._body(), actor)
            self._send(status, task); return

        m = re.match(r"^/v1/tasks/([^/]+)/running$", path)
        if method == "POST" and m:
            node_id, _ = self._node()
            body = self._body()
            if "fencing_token" not in body:
                raise ApiError(400, "invalid_request", "fencing_token required")
            self._send(200, s.mark_running(m.group(1), node_id, body["fencing_token"])); return

        m = re.match(r"^/v1/tasks/([^/]+)/failed$", path)
        if method == "POST" and m:
            node_id, _ = self._node()
            body = self._body()
            if "fencing_token" not in body or "error" not in body:
                raise ApiError(400, "invalid_request", "fencing_token and error required")
            self._send(200, s.mark_failed(m.group(1), node_id, body["fencing_token"], body["error"])); return

        m = re.match(r"^/v1/tasks/([^/]+)/checkpoints$", path)
        if method == "POST" and m:
            node_id, _ = self._node()
            self._send(200, s.report_checkpoint(m.group(1), self._body(), node_id)); return

        m = re.match(r"^/v1/tasks/([^/]+)/result$", path)
        if method == "POST" and m:
            node_id, _ = self._node()
            self._send(200, s.submit_result(m.group(1), self._body(), node_id)); return

        m = re.match(r"^/v1/tasks/([^/]+)/cancellation-ack$", path)
        if method == "POST" and m:
            node_id, _ = self._node()
            self._send(200, s.cancellation_ack(m.group(1), self._body(), node_id)); return

        m = re.match(r"^/v1/tasks/([^/]+)/cancel$", path)
        if method == "POST" and m:
            actor, _ = self._control("dispatcher")
            self._send(202, s.cancel_task(m.group(1), actor)); return

        m = re.match(r"^/v1/tasks/([^/]+)/retry$", path)
        if method == "POST" and m:
            actor, _ = self._control("dispatcher")
            self._send(202, s.retry_task(m.group(1), actor)); return

        m = re.match(r"^/v1/tasks/([^/]+)/takeover-requests/([^/]+)/decision$", path)
        if method == "POST" and m:
            actor, _ = self._control("takeover-approver")
            self._send(200, s.decide_takeover(m.group(1), m.group(2), self._body(), actor)); return

        m = re.match(r"^/v1/tasks/([^/]+)/takeover-requests$", path)
        if method == "POST" and m:
            actor, _ = self._control("dispatcher")
            out, status = s.request_takeover(m.group(1), self._body(), actor)
            self._send(status, out); return

        m = re.match(r"^/v1/tasks/([^/]+)$", path)
        if method == "GET" and m:
            self._control("viewer", "dispatcher", "takeover-approver", "auditor")
            self._send(200, s.get_task(m.group(1))); return

        raise ApiError(404, "not_found", "route not found")


def create_server(host="127.0.0.1", port=0, db_path=":memory:", lease_seconds=300, store=None,
                  control_tokens=None, node_tokens=None, web_root=None, onboarding_issuer=None,
                  onboarding_confirmer=None, session_ttl_seconds=None, session_cookie_secure=True,
                  node_probe=None):
    """Create (but do not serve) an isolated ThreadingHTTPServer.

    State (store, control_tokens, node_tokens) lives on the returned server
    instance only. If no env/injected tokens are configured, ephemeral
    in-memory dev tokens are generated and attached as ``server.dev_tokens``.
    """
    _probe = node_probe if node_probe is not None else build_probe_from_env()
    st = store or Store(db_path=db_path, lease_seconds=lease_seconds, node_probe=_probe)
    if store is not None and node_probe is not None:
        st.node_probe = node_probe
    control, nodes = _load_token_maps()
    if control_tokens is not None:
        control = {str(k): (set(v) if isinstance(v, (list, set)) else {str(v)}) for k, v in dict(control_tokens).items()}
    if node_tokens is not None:
        nodes = {str(k): str(v) for k, v in dict(node_tokens).items()}
    dev = None
    if not control and not nodes:
        dev = {
            "control": secrets.token_urlsafe(32),
            "node_tokens": {},
            "roles": ["viewer", "dispatcher", "takeover-approver", "node-manager", "auditor"],
        }
        control[dev["control"]] = set(dev["roles"])
    server = ThreadingHTTPServer((host, port), Handler)
    server.web_root_obj = Path(web_root) if web_root is not None else WEB_ROOT  # type: ignore[attr-defined]
    server.store_obj = st  # type: ignore[attr-defined]
    # Onboarding issuer: explicit injection wins; otherwise env-configured
    # absolute CLI path; otherwise None (fail-closed per-item failures).
    _issuer = onboarding_issuer
    if _issuer is None:
        try:
            _issuer = build_issuer_from_env()
        except Exception:
            _issuer = None
    server.onboarding_obj = OnboardingService(st, _issuer, confirmer=onboarding_confirmer)  # type: ignore[attr-defined]
    server.dev_tokens = dev  # type: ignore[attr-defined]
    server.control_tokens = control  # type: ignore[attr-defined]
    server.node_tokens = nodes  # type: ignore[attr-defined]
    server.session_ttl_seconds = (Store.SESSION_DEFAULT_TTL_SECONDS if session_ttl_seconds is None
                                  else int(session_ttl_seconds))  # type: ignore[attr-defined]
    server.session_cookie_secure = bool(session_cookie_secure)  # type: ignore[attr-defined]
    server.node_probe_obj = getattr(st, "node_probe", None)  # type: ignore[attr-defined]

    def register_dev_node(node_id):
        tok = secrets.token_urlsafe(32)
        nodes[tok] = node_id
        if dev is not None:
            dev["node_tokens"][node_id] = tok
        return tok

    def register_dev_control(roles=None):
        tok = secrets.token_urlsafe(32)
        control[tok] = set(roles or ["viewer", "dispatcher", "takeover-approver", "node-manager", "auditor"])
        return tok

    server.register_dev_node = register_dev_node  # type: ignore[attr-defined]
    server.register_dev_control = register_dev_control  # type: ignore[attr-defined]
    return server


def _start_workflow_scheduler(store, interval_seconds=1.0):
    """Daemon scheduler thread (main() only): tick the DAG every second.
    Tests never start it; they call store.advance_workflow_runs() directly.
    每 10 轮额外调用一次 guard 节点扫描（Bug 3 接入）；异常不得杀死线程。"""
    stop = threading.Event()

    def _loop():
        tick = 0
        while not stop.wait(interval_seconds):
            tick += 1
            try:
                store.advance_workflow_runs()
            except Exception:
                pass  # ledger errors must not kill the daemon; retried next tick
            if tick % 10 == 0:
                try:
                    store.guard_scan_pending_nodes()
                except Exception:
                    pass  # guard 扫描异常不得杀死调度线程，下轮重试

    t = threading.Thread(target=_loop, daemon=True, name="workflow-scheduler")
    t.start()
    return stop


def main():
    host = os.environ.get("AGENT_FLEET_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("AGENT_FLEET_PORT", "8765"))
    except ValueError:
        raise SystemExit("invalid AGENT_FLEET_PORT")
    db = os.environ.get("AGENT_FLEET_DB", "agent-fleet-phase1.db")
    server = create_server(host=host, port=port, db_path=db)
    _start_workflow_scheduler(server.store_obj)
    print(f"agent-fleet phase1 listening on http://{host}:{server.server_address[1]} db={db}")
    print(f"web preview: http://{host}:{server.server_address[1]}/")
    if getattr(server, "dev_tokens", None):
        print("WARNING: no env tokens configured; ephemeral dev tokens generated in-memory only (not printed).")
        print("Set AGENT_FLEET_CONTROL_TOKEN / AGENT_FLEET_CONTROL_TOKENS / AGENT_FLEET_NODE_TOKENS for real use.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()