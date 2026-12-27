"""Node credential PoC tests. Local temporary SQLite/HTTP only; no real Gateway."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_fleet.app import create_server  # noqa: E402
from agent_fleet.store import Store, card_hash  # noqa: E402


def make_card(agent_id="agent-one", node_id="node-a"):
    card = {
        "agent_id": agent_id, "node_id": node_id, "mode": "dedicated",
        "capabilities": ["research"], "memory_scope": "node-local",
        "status": "online", "version": "card-v1",
        "updated_at": "2026-01-01T00:00:00Z", "display_name": "Agent One",
    }
    card["card_hash"] = card_hash(card)
    return card


def task_req(idem):
    return {
        "idempotency_key": idem, "mode": "dedicated",
        "target": {"node_id": "node-a", "agent_id": "agent-one", "required_capabilities": ["research"]},
        "input": {"prompt": "hello"}, "acceptance": ["returns summary"],
        "budget": {"time_limit_seconds": 120, "token_limit": 1000},
        "permission_scope": ["tasks.create", "tasks.read"],
    }


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class CredCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "fleet.db")
        self.server = create_server(host="127.0.0.1", port=0, db_path=self.db, lease_seconds=300)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.control = self.server.dev_tokens["control"]
        self.env_node = self.server.register_dev_node("node-a")
        st, body = self.call("POST", "/v1/agents", make_card(), control=self.control)
        self.assertEqual(st, 201, body)

    def tearDown(self):
        self.server.shutdown(); self.server.server_close()
        try: self.server.store_obj.close()
        except Exception: pass
        self.tmp.cleanup()

    def call(self, method, path, body=None, control=None, node=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        tok = control if control is not None else node
        if tok: req.add_header("Authorization", "Bearer " + tok)
        if data: req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try: return e.code, json.loads(raw or "{}")
            except Exception: return e.code, {"raw": raw}

    def issue(self, node_id="node-a", body=None, control=None):
        return self.call("POST", f"/v1/nodes/{node_id}/credentials", body if body is not None else {}, control=control or self.control)


class TestIssuance(CredCase):
    def test_default_ttl_900(self):
        before = datetime.now(timezone.utc)
        st, b = self.issue()
        after = datetime.now(timezone.utc)
        self.assertEqual(st, 201, b)
        self.assertEqual(set(b), {"credential_id", "node_id", "audience", "roles", "expires_at", "token_type", "token"})
        self.assertEqual(b["node_id"], "node-a")
        self.assertEqual(b["audience"], "agent-fleet-control")
        self.assertEqual(b["roles"], ["node"])
        self.assertEqual(b["token_type"], "Bearer")
        self.assertTrue(b["credential_id"])
        self.assertTrue(b["token"])
        delta = (parse_iso(b["expires_at"]) - before).total_seconds()
        self.assertTrue(890 <= delta <= 910, delta)
        self.assertLessEqual(before.timestamp(), after.timestamp())

    def test_ttl_boundaries(self):
        for ttl in (60, 604800):
            st, b = self.issue(body={"ttl_seconds": ttl})
            self.assertEqual(st, 201, b)
            delta_ceil = (parse_iso(b["expires_at"]) - datetime.now(timezone.utc)).total_seconds()
            self.assertTrue(ttl - 5 <= delta_ceil <= ttl + 5, (ttl, delta_ceil))
        for ttl in (0, 59, 604801, -1, "900", 900.5, True, None):
            st, b = self.issue(body={"ttl_seconds": ttl})
            self.assertEqual(st, 400, (ttl, b))

    def test_rejects_extra_fields(self):
        for body in ({"roles": ["dispatcher"]}, {"audience": "x"}, {"actor": "x"}, {"node_id": "node-b"}, {"ttl_seconds": 900, "extra": 1}):
            st, b = self.issue(body=body)
            self.assertEqual(st, 400, (body, b))

    def test_unregistered_node_404(self):
        st, b = self.issue(node_id="node-zzz")
        self.assertEqual(st, 404, b)
        self.assertNotIn("token", b)

    def test_only_node_manager_can_issue(self):
        viewer = self.server.register_dev_control(["viewer"])
        st, _ = self.issue(control=viewer)
        self.assertEqual(st, 403)
        # node token cannot issue
        st, b = self.call("POST", "/v1/nodes/node-a/credentials", {}, node=self.env_node)
        self.assertEqual(st, 401, b)

    def test_list_redacted(self):
        st, issued = self.issue()
        self.assertEqual(st, 201)
        st, listing = self.call("GET", "/v1/nodes/node-a/credentials", control=self.control)
        self.assertEqual(st, 200, listing)
        raw = json.dumps(listing)
        self.assertNotIn(issued["token"], raw)
        self.assertNotIn(hashlib.sha256(issued["token"].encode()).hexdigest(), raw)
        self.assertEqual(len(listing["items"]), 1)
        item = listing["items"][0]
        self.assertEqual(item["credential_id"], issued["credential_id"])
        self.assertNotIn("token", item)
        self.assertNotIn("token_hash", item)
        # DB contains no plaintext anywhere in credentials table
        store = self.server.store_obj
        with store.lock:
            rows = store.conn.execute("SELECT * FROM node_credentials").fetchall()
            for r in rows:
                vals = " ".join(str(r[k]) for k in r.keys())
                self.assertNotIn(issued["token"], vals)
            # hash present in DB (expected) but not exposed via API above
            self.assertEqual(rows[0]["token_hash"], hashlib.sha256(issued["token"].encode()).hexdigest())
            # audit payloads contain no token/hash
            arows = store.conn.execute("SELECT payload FROM audit").fetchall()
            for r in arows:
                self.assertNotIn(issued["token"], r["payload"] or "")
                self.assertNotIn(hashlib.sha256(issued["token"].encode()).hexdigest(), r["payload"] or "")

    def test_issue_requires_auth(self):
        st, _ = self.call("POST", "/v1/nodes/node-a/credentials", {})
        self.assertEqual(st, 401)


class TestLifecycle(CredCase):
    def test_revoke_and_idempotency(self):
        st, issued = self.issue()
        cid = issued["credential_id"]
        # before revoke works (claim empty ok)
        st, b = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-a", "capabilities": ["research"], "max_tasks": 1}, node=issued["token"])
        self.assertEqual(st, 200, b)
        st, rev = self.call("POST", f"/v1/node/credentials/{cid}/revoke", {}, control=self.control)
        self.assertEqual(st, 200, rev)
        self.assertTrue(rev["revoked_at"])
        self.assertNotIn("token", rev)
        # immediately invalid
        st, b = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-a", "capabilities": ["research"], "max_tasks": 1}, node=issued["token"])
        self.assertEqual(st, 401, b)
        # duplicate revoke idempotent, revoked_at unchanged
        st, rev2 = self.call("POST", f"/v1/node/credentials/{cid}/revoke", {}, control=self.control)
        self.assertEqual(st, 200, rev2)
        self.assertEqual(rev2["revoked_at"], rev["revoked_at"])

    def test_rotate_old_invalid_new_works(self):
        st, issued = self.issue()
        cid = issued["credential_id"]
        st, rotated = self.call("POST", f"/v1/node/credentials/{cid}/rotate", {"ttl_seconds": 600}, control=self.control)
        self.assertEqual(st, 201, rotated)
        self.assertNotEqual(rotated["credential_id"], cid)
        self.assertNotEqual(rotated["token"], issued["token"])
        self.assertIn("token", rotated)
        delta = (parse_iso(rotated["expires_at"]) - datetime.now(timezone.utc)).total_seconds()
        self.assertTrue(590 <= delta <= 610, delta)
        # old dead
        st, _ = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-a", "capabilities": [], "max_tasks": 1}, node=issued["token"])
        self.assertEqual(st, 401)
        # new works
        st, _ = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-a", "capabilities": [], "max_tasks": 1}, node=rotated["token"])
        self.assertEqual(st, 200)
        # rotating revoked -> 409
        st, _ = self.call("POST", f"/v1/node/credentials/{cid}/rotate", {}, control=self.control)
        self.assertEqual(st, 409)

    def test_rotate_unknown_404(self):
        st, b = self.call("POST", "/v1/node/credentials/cred-nope/rotate", {}, control=self.control)
        self.assertEqual(st, 404)

    def test_revoke_unknown_404(self):
        st, _ = self.call("POST", "/v1/node/credentials/cred-nope/revoke", {}, control=self.control)
        self.assertEqual(st, 404)

    def test_revoke_rejects_nonempty_body_without_side_effect(self):
        st, issued = self.issue()
        cid = issued["credential_id"]
        for body in ({"roles": ["node"]}, {"actor": "someone"}, {"ttl_seconds": 900}, {"extra": 1}):
            st, b = self.call("POST", f"/v1/node/credentials/{cid}/revoke", body, control=self.control)
            self.assertEqual(st, 400, (body, b))
            # still not revoked: token remains usable
            st, b = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-a", "capabilities": [], "max_tasks": 1}, node=issued["token"])
            self.assertEqual(st, 200, b)
            st, listing = self.call("GET", "/v1/nodes/node-a/credentials", control=self.control)
            self.assertEqual(st, 200, listing)
            self.assertIsNone(listing["items"][0]["revoked_at"])
        # empty body still revokes
        st, rev = self.call("POST", f"/v1/node/credentials/{cid}/revoke", {}, control=self.control)
        self.assertEqual(st, 200, rev)
        self.assertTrue(rev["revoked_at"])

    def test_expired_token_rejected(self):
        st, issued = self.issue(body={"ttl_seconds": 60})
        self.assertEqual(st, 201)
        store = self.server.store_obj
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
        with store.lock:
            store.conn.execute("UPDATE node_credentials SET expires_at=? WHERE credential_id=?", (past, issued["credential_id"]))
            store.conn.commit()
        st, _ = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-a", "capabilities": [], "max_tasks": 1}, node=issued["token"])
        self.assertEqual(st, 401)
        # rotating expired -> 409 (must issue fresh)
        st, _ = self.call("POST", f"/v1/node/credentials/{issued['credential_id']}/rotate", {}, control=self.control)
        self.assertEqual(st, 409)

    def test_wrong_audience_roles_rejected(self):
        st, issued = self.issue()
        store = self.server.store_obj
        with store.lock:
            store.conn.execute("UPDATE node_credentials SET audience='wrong' WHERE credential_id=?", (issued["credential_id"],))
            store.conn.commit()
        st, _ = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-a", "capabilities": [], "max_tasks": 1}, node=issued["token"])
        self.assertEqual(st, 401)
        with store.lock:
            store.conn.execute("UPDATE node_credentials SET audience='agent-fleet-control', roles=? WHERE credential_id=?", (json.dumps(["dispatcher"]), issued["credential_id"]))
            store.conn.commit()
        st, _ = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-a", "capabilities": [], "max_tasks": 1}, node=issued["token"])
        self.assertEqual(st, 401)

    def test_node_binding(self):
        st, issued = self.issue()
        # token bound to node-a cannot claim as node-b / claim for another node
        st, _ = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-b", "capabilities": [], "max_tasks": 1}, node=issued["token"])
        self.assertEqual(st, 403)

    def test_restart_persistence(self):
        st, issued = self.issue()
        cid = issued["credential_id"]
        token = issued["token"]
        # shut down server, reopen same DB file
        self.server.shutdown(); self.server.server_close(); self.server.store_obj.close()
        self.server = create_server(host="127.0.0.1", port=0, db_path=self.db, lease_seconds=300,
                                    control_tokens={self.control: ["viewer", "dispatcher", "takeover-approver", "node-manager", "auditor"]})
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        # token still works after restart
        st, b = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-a", "capabilities": [], "max_tasks": 1}, node=token)
        self.assertEqual(st, 200, b)
        # revoked state persists: revoke then restart again quickly check via list
        st, _ = self.call("POST", f"/v1/node/credentials/{cid}/revoke", {}, control=self.control)
        self.assertEqual(st, 200)
        st, listing = self.call("GET", "/v1/nodes/node-a/credentials", control=self.control)
        self.assertEqual(st, 200)
        self.assertTrue(listing["items"][0]["revoked_at"])


class TestRoleIsolationAndFlow(CredCase):
    def test_node_cannot_manage_or_dispatch(self):
        st, issued = self.issue()
        tok = issued["token"]
        # task create
        st, _ = self.call("POST", "/v1/tasks", task_req("idem-role-001"), node=tok)
        self.assertEqual(st, 401)
        # agent register
        card = make_card("agent-two", "node-a")
        st, _ = self.call("POST", "/v1/agents", card, node=tok)
        self.assertEqual(st, 401)
        # credential management
        st, _ = self.call("POST", "/v1/nodes/node-a/credentials", {}, node=tok)
        self.assertEqual(st, 401)
        st, _ = self.call("GET", "/v1/nodes/node-a/credentials", node=tok)
        self.assertEqual(st, 401)
        st, _ = self.call("POST", f"/v1/node/credentials/{issued['credential_id']}/revoke", {}, node=tok)
        self.assertEqual(st, 401)
        # audit
        st, _ = self.call("GET", "/v1/audit/events", node=tok)
        self.assertEqual(st, 401)

    def test_full_roundtrip_with_new_token(self):
        st, issued = self.issue()
        tok = issued["token"]
        # create task as dispatcher
        st, task = self.call("POST", "/v1/tasks", task_req("idem-round-001"), control=self.control)
        self.assertEqual(st, 202, task)
        tid = task["task_id"]
        # claim
        st, claimed = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-a", "capabilities": ["research"], "max_tasks": 1}, node=tok)
        self.assertEqual(st, 200, claimed)
        self.assertEqual(len(claimed["tasks"]), 1)
        fence = claimed["tasks"][0]["lease"]["fencing_token"]
        # status heartbeat for own agent
        st, b = self.call("PATCH", "/v1/agents/agent-one/status", {"status": "busy", "observed_at": "2027-01-01T00:00:00Z"}, node=tok)
        self.assertEqual(st, 200, b)
        # running (requirement: POST /v1/tasks/{id}/running exists in phase1)
        st, b = self.call("POST", f"/v1/tasks/{tid}/running", {"fencing_token": fence}, node=tok)
        self.assertEqual(st, 200, b)
        # checkpoint
        st, b = self.call("POST", f"/v1/tasks/{tid}/checkpoints", {"checkpoint_id": "cp-1", "sequence": 1, "fencing_token": fence, "summary": "half"}, node=tok)
        self.assertEqual(st, 200, b)
        # result
        st, b = self.call("POST", f"/v1/tasks/{tid}/result", {"fencing_token": fence, "result_ref": "cred://node-a/result-1"}, node=tok)
        self.assertEqual(st, 200, b)
        self.assertEqual(b["state"], "done")

    def test_env_node_token_still_works(self):
        st, b = self.call("POST", "/v1/node/tasks/claim", {"node_id": "node-a", "capabilities": [], "max_tasks": 1}, node=self.env_node)
        self.assertEqual(st, 200, b)

    def test_audit_events_recorded_without_secrets(self):
        st, issued = self.issue()
        token = issued["token"]; digest = hashlib.sha256(token.encode()).hexdigest()
        st, rotated = self.call("POST", f"/v1/node/credentials/{issued['credential_id']}/rotate", {}, control=self.control)
        self.assertEqual(st, 201, rotated)
        st, _ = self.call("POST", f"/v1/node/credentials/{rotated['credential_id']}/revoke", {}, control=self.control)
        self.assertEqual(st, 200)
        store = self.server.store_obj
        with store.lock:
            types = [r["type"] for r in store.conn.execute("SELECT type FROM audit WHERE type LIKE 'node_credential.%' ORDER BY seq").fetchall()]
            payloads = " ".join((r["payload"] or "") for r in store.conn.execute("SELECT payload FROM audit WHERE type LIKE 'node_credential.%'").fetchall())
        self.assertEqual(types, ["node_credential.issued", "node_credential.rotated", "node_credential.revoked"])
        self.assertNotIn(token, payloads)
        self.assertNotIn(digest, payloads)
        self.assertNotIn(rotated["token"], payloads)


class TestSelfRefresh(CredCase):
    """POST /v1/node/credentials/refresh: node-bearer self-service only."""

    def refresh(self, body=None, node=None):
        return self.call("POST", "/v1/node/credentials/refresh",
                         body if body is not None else {}, node=node)

    def claim_ok(self, tok):
        st, b = self.call("POST", "/v1/node/tasks/claim",
                          {"node_id": "node-a", "capabilities": [], "max_tasks": 1}, node=tok)
        self.assertEqual(st, 200, b)

    def test_refresh_issues_new_and_old_still_valid(self):
        st, issued = self.issue(body={"ttl_seconds": 60})
        self.assertEqual(st, 201, issued)
        st, refreshed = self.refresh(body={"ttl_seconds": 3600}, node=issued["token"])
        self.assertEqual(st, 201, refreshed)
        self.assertEqual(set(refreshed), {"credential_id", "node_id", "audience", "roles", "expires_at", "token_type", "token"})
        self.assertEqual(refreshed["node_id"], "node-a")
        self.assertNotEqual(refreshed["credential_id"], issued["credential_id"])
        self.assertNotEqual(refreshed["token"], issued["token"])
        # Server floor: legacy adapters requesting 3600s receive 7 days.
        delta = (parse_iso(refreshed["expires_at"]) - datetime.now(timezone.utc)).total_seconds()
        self.assertTrue(604790 <= delta <= 604810, delta)
        # Old credential is NOT revoked by refresh: usable until natural expiry.
        self.claim_ok(issued["token"])
        self.claim_ok(refreshed["token"])
        # Neither credential appears revoked in the listing.
        st, listing = self.call("GET", "/v1/nodes/node-a/credentials", control=self.control)
        self.assertEqual(st, 200, listing)
        self.assertEqual(len(listing["items"]), 2)
        self.assertTrue(all(i["revoked_at"] is None for i in listing["items"]))

    def test_refresh_ttl_boundaries(self):
        st, issued = self.issue()
        self.assertEqual(st, 201, issued)
        # Validation range is 60..604800; the effective refresh TTL is
        # floored at NODE_CREDENTIAL_REFRESH_MIN_TTL (604800) so any valid
        # request (including legacy 3600) yields a 7-day credential.
        for ttl in (60, 3600, 604800):
            st, b = self.refresh(body={"ttl_seconds": ttl}, node=issued["token"])
            self.assertEqual(st, 201, (ttl, b))
            delta = (parse_iso(b["expires_at"]) - datetime.now(timezone.utc)).total_seconds()
            self.assertTrue(604800 - 5 <= delta <= 604800 + 5, (ttl, delta))
        for ttl in (0, 59, 604801, -1, "900", 900.5, True, None):
            st, b = self.refresh(body={"ttl_seconds": ttl}, node=issued["token"])
            self.assertEqual(st, 400, (ttl, b))
        # Empty body -> validated default (900), floored to 7 days on issue.
        st, b = self.refresh(body={}, node=issued["token"])
        self.assertEqual(st, 201, b)
        delta = (parse_iso(b["expires_at"]) - datetime.now(timezone.utc)).total_seconds()
        self.assertTrue(604800 - 5 <= delta <= 604800 + 5, delta)

    def test_refresh_rejects_extra_fields_and_wrong_node(self):
        st, issued = self.issue()
        for body in ({"node_id": "node-b"}, {"ttl_seconds": 900, "extra": 1}, {"token": "x"}):
            st, b = self.refresh(body=body, node=issued["token"])
            self.assertEqual(st, 400, (body, b))
        # The refreshed credential is bound to the authenticated node only.
        st, refreshed = self.refresh(body={}, node=issued["token"])
        self.assertEqual(st, 201, refreshed)
        st, _ = self.call("POST", "/v1/node/tasks/claim",
                          {"node_id": "node-b", "capabilities": [], "max_tasks": 1}, node=refreshed["token"])
        self.assertEqual(st, 403)

    def test_refresh_only_node_bearer(self):
        st, issued = self.issue()
        # No auth -> 401
        st, _ = self.refresh(body={}, node=None)
        self.assertEqual(st, 401)
        # Control-plane bearer is NOT a node bearer -> 401
        st, _ = self.call("POST", "/v1/node/credentials/refresh", {}, control=self.control)
        self.assertEqual(st, 401)
        # Control-plane session cookie is NOT accepted either: login then
        # present only the cookie (no Bearer) -> 401.
        import urllib.request as _u
        req = _u.Request(f"http://127.0.0.1:{self.port}/v1/session/login",
                         data=json.dumps({}).encode(), method="POST")
        req.add_header("Authorization", "Bearer " + self.control)
        req.add_header("Content-Type", "application/json")
        with _u.urlopen(req, timeout=5) as r:
            cookie = r.headers.get("Set-Cookie", "")
        # urllib equivalent client (CredCase.call) only sends Bearer, so drive
        # the cookie-only request manually with http.client via urllib.
        sid = cookie.split(";")[0].split("=", 1)[1] if "=" in cookie else ""
        req2 = _u.Request(f"http://127.0.0.1:{self.port}/v1/node/credentials/refresh",
                          data=json.dumps({}).encode(), method="POST")
        req2.add_header("Cookie", f"af_session={sid}")
        req2.add_header("Content-Type", "application/json")
        try:
            with _u.urlopen(req2, timeout=5) as r2:
                code = r2.status
        except Exception as e:
            code = getattr(e, "code", None)
        self.assertEqual(code, 401)

    def test_refresh_with_env_node_token(self):
        # Env-map node tokens (AGENT_FLEET_NODE_TOKENS compat path) can also
        # self-refresh; the new credential is a persisted node credential.
        st, refreshed = self.refresh(body={"ttl_seconds": 600}, node=self.env_node)
        self.assertEqual(st, 201, refreshed)
        self.assertEqual(refreshed["node_id"], "node-a")
        self.claim_ok(refreshed["token"])
        self.claim_ok(self.env_node)

    def test_refresh_audit_event_without_secrets(self):
        st, issued = self.issue()
        st, refreshed = self.refresh(body={}, node=issued["token"])
        self.assertEqual(st, 201, refreshed)
        store = self.server.store_obj
        with store.lock:
            rows = store.conn.execute(
                "SELECT type,actor,payload FROM audit WHERE type='node_credential.refreshed' ORDER BY seq").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor"], "node:node-a")
        payload = rows[0]["payload"] or ""
        self.assertIn(refreshed["credential_id"], payload)
        self.assertIn("node-a", payload)
        for secret in (issued["token"], refreshed["token"],
                       hashlib.sha256(refreshed["token"].encode()).hexdigest(),
                       hashlib.sha256(issued["token"].encode()).hexdigest()):
            self.assertNotIn(secret, payload)

    def test_refresh_expired_old_token_rejected(self):
        st, issued = self.issue(body={"ttl_seconds": 60})
        store = self.server.store_obj
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
        with store.lock:
            store.conn.execute("UPDATE node_credentials SET expires_at=? WHERE credential_id=?", (past, issued["credential_id"]))
            store.conn.commit()
        st, _ = self.refresh(body={}, node=issued["token"])
        self.assertEqual(st, 401)


class TestMapSummaryAdapterVisibility(unittest.TestCase):
    """map_summary adapter_last_seen/adapter_stale/credential_expires_at."""

    def setUp(self):
        self.store = Store(":memory:")
        self.store.register_agent(make_card(), None, "node-manager")

    def tearDown(self):
        self.store.close()

    def _node(self, node_id="node-a", summary=None):
        summary = summary or self.store.map_summary()
        return next(n for n in summary["nodes"] if n["node_id"] == node_id)

    def test_no_heartbeat_is_stale_and_no_expiry(self):
        n = self._node()
        self.assertIsNone(n["adapter_last_seen"])
        self.assertTrue(n["adapter_stale"])
        self.assertIsNone(n["credential_expires_at"])

    def test_fresh_status_observed_at_not_stale(self):
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        st = self.store
        with st.lock:
            st.conn.execute("UPDATE agents SET status_observed_at=? WHERE agent_id='agent-one'", (now_iso,))
            st.conn.commit()
        n = self._node()
        self.assertEqual(n["adapter_last_seen"], now_iso)
        self.assertFalse(n["adapter_stale"])

    def test_old_status_observed_at_is_stale(self):
        old = (datetime.now(timezone.utc) - timedelta(seconds=901)).isoformat().replace("+00:00", "Z")
        st = self.store
        with st.lock:
            st.conn.execute("UPDATE agents SET status_observed_at=? WHERE agent_id='agent-one'", (old,))
            st.conn.commit()
        n = self._node()
        self.assertEqual(n["adapter_last_seen"], old)
        self.assertTrue(n["adapter_stale"])

    def test_self_refresh_issuance_counts_as_seen_and_expiry_max(self):
        # Node self-refresh (issued_by=node:<id>) fresher than any status
        # observation wins; credential_expires_at is the max unrevoked expiry.
        st, refreshed = None, None
        from agent_fleet.store import Store as _Store
        out, _ = self.store.refresh_node_credential("node-a", {"ttl_seconds": 3600}, "node:node-a")
        # Legacy 3600 request must still yield a 7-day credential (floor).
        delta = (parse_iso(out["expires_at"]) - datetime.now(timezone.utc)).total_seconds()
        self.assertTrue(604800 - 5 <= delta <= 604800 + 5, delta)
        n = self._node()
        self.assertIsNotNone(n["adapter_last_seen"])
        self.assertFalse(n["adapter_stale"])
        self.assertEqual(n["credential_expires_at"], out["expires_at"])

    def test_malformed_timestamps_degrade_to_stale_not_error(self):
        st = self.store
        with st.lock:
            st.conn.execute("UPDATE agents SET status_observed_at='not-a-date' WHERE agent_id='agent-one'")
            st.conn.execute(
                "INSERT INTO node_credentials VALUES('cred-bad','node-a','deadbeef',"
                "'agent-fleet-control','[\"node\"]','node:node-a','bogus','alsobogus',NULL)")
            st.conn.commit()
        n = self._node()  # must not raise
        self.assertIsNone(n["adapter_last_seen"])
        self.assertTrue(n["adapter_stale"])
        self.assertEqual(n["credential_expires_at"], "alsobogus")


if __name__ == "__main__":
    unittest.main()
