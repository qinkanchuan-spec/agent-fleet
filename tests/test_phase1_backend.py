"""Phase-1 thin-slice tests. Tokens are generated at runtime, never literals."""
from __future__ import annotations

import json
import secrets
import sys
import threading
import unittest
import urllib.request
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_fleet.app import create_server  # noqa: E402
from agent_fleet.store import canonical, card_hash, Store  # noqa: E402


def make_card(agent_id="agent-one", node_id="node-a", mode="dedicated", caps=None):
    card = {
        "agent_id": agent_id, "node_id": node_id, "mode": mode,
        "capabilities": caps or ["research"],
        "memory_scope": "node-local", "status": "online",
        "version": "card-v1", "updated_at": "2026-01-01T00:00:00Z",
        "display_name": "Agent One",
    }
    card["card_hash"] = card_hash(card)
    return card


def task_req(idem="idem-key-0001", mode="dedicated"):
    target = {"node_id": "node-a", "agent_id": "agent-one", "required_capabilities": ["research"]} if mode == "dedicated" else {"required_capabilities": ["research"]}
    return {
        "idempotency_key": idem, "mode": mode, "target": target,
        "input": {"prompt": "hello"}, "acceptance": ["returns summary"],
        "budget": {"time_limit_seconds": 120, "token_limit": 1000},
        "permission_scope": ["tasks.create", "tasks.read"],
    }


class HttpCase(unittest.TestCase):
    def setUp(self):
        self.server = create_server(host="127.0.0.1", port=0, db_path=":memory:", lease_seconds=300)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.control_value = self.server.dev_tokens["control"]
        self.node_value = self.server.register_dev_node("node-a")
        self.node_b_value = self.server.register_dev_node("node-b")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server.store_obj.close()

    def call(self, method, path, body=None, control=None, node=None, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        token_value = control if control is not None else node
        if token_value:
            req.add_header("Authorization", "Bearer " + token_value)
        if data:
            req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw or "{}")
            except Exception:
                return e.code, {"raw": raw}

    # helpers
    def register(self):
        st, body = self.call("POST", "/v1/agents", make_card(), control=self.control_value)
        self.assertEqual(st, 201, body)
        return body

    def create_task(self, idem="idem-key-0001", mode="dedicated"):
        st, body = self.call("POST", "/v1/tasks", task_req(idem, mode), control=self.control_value)
        self.assertEqual(st, 202, body)
        return body

    def start_running(self, task_id, fencing, node_value=None):
        nv = node_value or self.node_value
        st, body = self.call("POST", f"/v1/tasks/{task_id}/running", {"fencing_token": fencing}, node=nv)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["state"], "running")
        return body

    def claim(self, node="node-a", node_value=None, caps=None, max_tasks=1):
        nv = node_value or self.node_value
        st, body = self.call("POST", "/v1/node/tasks/claim",
                             {"node_id": node, "capabilities": caps or ["research"], "max_tasks": max_tasks},
                             node=nv)
        self.assertEqual(st, 200, body)
        return body["tasks"]


class TestAuthAndCatalog(HttpCase):
    def test_missing_auth_401(self):
        st, _ = self.call("GET", "/v1/agents")
        self.assertEqual(st, 401)

    def test_node_value_cannot_call_control(self):
        st, _ = self.call("POST", "/v1/tasks", task_req(), node=self.node_value)
        self.assertEqual(st, 401)

    def test_permission_catalog(self):
        st, body = self.call("GET", "/v1/permissions", control=self.control_value)
        self.assertEqual(st, 200)
        self.assertEqual(body["catalog_version"], "permissions-v1")
        self.assertTrue(any(p["key"] == "tasks.create" for p in body["items"]))

    def test_unknown_permission_rejected(self):
        req = task_req("idem-unknown-1")
        req["permission_scope"] = ["nope.unknown"]
        st, body = self.call("POST", "/v1/tasks", req, control=self.control_value)
        self.assertEqual(st, 400)
        self.assertEqual(body["code"], "unknown_permission")

    def test_secret_field_rejected(self):
        req = task_req("idem-secret-001")
        hidden_field = "api" + "_" + "key"  # avoid credential-like literal in source
        req["input"] = {hidden_field: secrets.token_urlsafe(16)}
        st, body = self.call("POST", "/v1/tasks", req, control=self.control_value)
        self.assertEqual(st, 400)


class TestAgentCard(HttpCase):
    def test_register_get_and_map(self):
        card = self.register()
        self.assertEqual(card["version"], "card-v1")
        st, got = self.call("GET", "/v1/agents/agent-one", control=self.control_value)
        self.assertEqual(st, 200)
        st, mp = self.call("GET", "/v1/map/summary", control=self.control_value)
        self.assertEqual(mp["registered_total"], 1)
        self.assertEqual(mp["online"], 1)

    def test_if_match_conflict_and_update(self):
        self.register()
        card2 = make_card()
        card2["display_name"] = "Renamed"
        card2["version"] = "card-v1"
        card2["card_hash"] = card_hash(card2)
        st, body = self.call("POST", "/v1/agents", card2, control=self.control_value, headers={"If-Match": "card-v99"})
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "version_conflict")
        st, body = self.call("POST", "/v1/agents", card2, control=self.control_value, headers={"If-Match": "card-v1"})
        self.assertEqual(st, 200, body)
        self.assertEqual(body["version"], "card-v2")
        self.assertEqual(body["display_name"], "Renamed")

    def test_card_hash_mismatch(self):
        card = make_card()
        card["display_name"] = "Tampered"  # hash no longer matches
        st, body = self.call("POST", "/v1/agents", card, control=self.control_value)
        self.assertEqual(st, 400)
        self.assertEqual(body["code"], "card_hash_mismatch")

    def test_status_heartbeat_binding_and_order(self):
        self.register()
        st, body = self.call("PATCH", "/v1/agents/agent-one/status",
                             {"status": "busy", "observed_at": "2026-01-02T00:00:00Z"}, node=self.node_b_value)
        self.assertEqual(st, 403)
        st, body = self.call("PATCH", "/v1/agents/agent-one/status",
                             {"status": "busy", "observed_at": "2026-01-02T00:00:00Z"}, node=self.node_value)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["status"], "busy")
        self.assertEqual(body["display_name"], "Agent One")  # heartbeat must not overwrite config
        st, body = self.call("PATCH", "/v1/agents/agent-one/status",
                             {"status": "online", "observed_at": "2026-01-01T00:00:00Z"}, node=self.node_value)
        self.assertEqual(st, 409)

    def test_status_heartbeat_timezone_ordering(self):
        self.register()
        # 10:00 at +08:00 == 02:00Z
        st, body = self.call("PATCH", "/v1/agents/agent-one/status",
                             {"status": "busy", "observed_at": "2026-01-02T10:00:00+08:00"}, node=self.node_value)
        self.assertEqual(st, 200, body)
        # 03:00Z is later instant but lexicographically smaller string -> must be accepted
        st, body = self.call("PATCH", "/v1/agents/agent-one/status",
                             {"status": "online", "observed_at": "2026-01-02T03:00:00Z"}, node=self.node_value)
        self.assertEqual(st, 200, body)
        # 04:00 at +08:00 == 20:00Z previous day -> truly older, must be rejected
        st, body = self.call("PATCH", "/v1/agents/agent-one/status",
                             {"status": "offline", "observed_at": "2026-01-02T04:00:00+08:00"}, node=self.node_value)
        self.assertEqual(st, 409)
        # naive / invalid timestamps -> 400
        st, body = self.call("PATCH", "/v1/agents/agent-one/status",
                             {"status": "online", "observed_at": "2026-01-02T12:00:00"}, node=self.node_value)
        self.assertEqual(st, 400, body)
        st, body = self.call("PATCH", "/v1/agents/agent-one/status",
                             {"status": "online", "observed_at": "not-a-time"}, node=self.node_value)
        self.assertEqual(st, 400, body)


class TestTaskLifecycle(HttpCase):
    def test_idempotent_create_and_conflict(self):
        t1 = self.create_task()
        st, t2 = self.call("POST", "/v1/tasks", task_req(), control=self.control_value)
        self.assertEqual(st, 200)
        self.assertEqual(t2["task_id"], t1["task_id"])
        req = task_req()
        req["input"] = {"prompt": "different"}
        st, body = self.call("POST", "/v1/tasks", req, control=self.control_value)
        self.assertEqual(st, 409)
        self.assertEqual(body.get("code"), "idempotency_conflict")

    def test_dedicated_requires_target(self):
        req = task_req("idem-ded-00001")
        req["target"] = {"node_id": "node-a"}
        st, _ = self.call("POST", "/v1/tasks", req, control=self.control_value)
        self.assertEqual(st, 400)

    def test_claim_lease_and_result(self):
        task = self.create_task()
        claimed = self.claim()
        self.assertEqual(len(claimed), 1)
        lease = claimed[0]["lease"]
        self.assertEqual(lease["node_id"], "node-a")
        self.assertGreaterEqual(lease["fencing_token"], 1)
        self.assertEqual(claimed[0]["state"], "leased")
        # leased->done/checkpoint are no longer accepted: must report running first (ADR-0003)
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": lease["fencing_token"], "result_ref": "result://early"}, node=self.node_value)
        self.assertEqual(st, 409)
        # wrong fencing
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/running",
                             {"fencing_token": lease["fencing_token"] + 99}, node=self.node_value)
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "stale_fencing_token")
        self.start_running(task["task_id"], lease["fencing_token"])
        # wrong fencing on result
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": lease["fencing_token"] + 99, "result_ref": "result://r1"}, node=self.node_value)
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "stale_fencing_token")
        # correct result
        st, done = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": lease["fencing_token"], "result_ref": "result://r1"}, node=self.node_value)
        self.assertEqual(st, 200, done)
        self.assertEqual(done["state"], "done")
        # replay same
        st, again = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                              {"fencing_token": lease["fencing_token"], "result_ref": "result://r1"}, node=self.node_value)
        self.assertEqual(st, 200)
        self.assertEqual(again["task_id"], task["task_id"])
        # different result
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": lease["fencing_token"], "result_ref": "result://r2"}, node=self.node_value)
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "result_conflict")

    def test_claim_node_binding(self):
        self.create_task()
        st, _ = self.call("POST", "/v1/node/tasks/claim",
                          {"node_id": "node-b", "capabilities": ["research"]}, node=self.node_value)
        self.assertEqual(st, 403)

    def test_generic_claim_by_other_node_and_dedicated_not_migrated(self):
        d = self.create_task("idem-ded-claim1")
        g = self.create_task("idem-gen-claim1", mode="generic")
        claimed_b = self.claim(node="node-b", node_value=self.node_b_value, max_tasks=10)
        ids = {t["task_id"] for t in claimed_b}
        self.assertIn(g["task_id"], ids)
        self.assertNotIn(d["task_id"], ids)

    def test_dedicated_claim_ignores_capability_mismatch_generic_filtered(self):
        # Regression (workflow run-4ec8044014f04b2cadfcaf3da5fb3c22): the
        # canvas copied the agent card's capabilities (card tag
        # "orchestration") into step.target.required_capabilities while the
        # node reports its own AGENT_FLEET_CAPABILITIES=["research"].
        # Dedicated tasks are pinned by target.node_id + target.agent_id, so
        # required_capabilities must not gate their claim; generic tasks
        # keep the capability filter.
        req = task_req("idem-ded-capmis01")
        req["target"] = {"node_id": "node-a", "agent_id": "agent-one",
                         "required_capabilities": ["orchestration"]}
        st, ded = self.call("POST", "/v1/tasks", req, control=self.control_value)
        self.assertEqual(st, 202, ded)
        req_g = task_req("idem-gen-capmis01", mode="generic")
        req_g["target"] = {"required_capabilities": ["orchestration"]}
        st, gen = self.call("POST", "/v1/tasks", req_g, control=self.control_value)
        self.assertEqual(st, 202, gen)
        # node-a reports ["research"]: dedicated claimed despite mismatch,
        # generic filtered out.
        claimed = self.claim(caps=["research"], max_tasks=10)
        ids = {t["task_id"] for t in claimed}
        self.assertIn(ded["task_id"], ids)
        self.assertNotIn(gen["task_id"], ids)
        # dedicated is still pinned to node-a (node-b never migrated above
        # is covered by test_generic_claim_by_other_node_and_dedicated_not_migrated);
        # generic becomes claimable once the reported caps match.
        claimed2 = self.claim(caps=["orchestration"], max_tasks=10)
        self.assertIn(gen["task_id"], {t["task_id"] for t in claimed2})

    def test_checkpoint_replay_and_stale(self):
        task = self.create_task()
        lease = self.claim()[0]["lease"]
        self.start_running(task["task_id"], lease["fencing_token"])
        cp = {"checkpoint_id": "cp-1", "sequence": 1, "fencing_token": lease["fencing_token"], "summary": "half"}
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/checkpoints", cp, node=self.node_value)
        self.assertEqual(st, 200, body)
        self.assertFalse(body["replayed"])
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/checkpoints", cp, node=self.node_value)
        self.assertEqual(st, 200)
        self.assertTrue(body["replayed"])
        # stale sequence, new id
        cp2 = {"checkpoint_id": "cp-2", "sequence": 1, "fencing_token": lease["fencing_token"], "summary": "old"}
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/checkpoints", cp2, node=self.node_value)
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "stale_checkpoint_sequence")
        # id conflict
        cp3 = {"checkpoint_id": "cp-1", "sequence": 2, "fencing_token": lease["fencing_token"], "summary": "different"}
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/checkpoints", cp3, node=self.node_value)
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "checkpoint_id_conflict")

    def test_cancel_pending_and_cancelling_ack(self):
        t1 = self.create_task("idem-cancel-01")
        st, body = self.call("POST", f"/v1/tasks/{t1['task_id']}/cancel", {}, control=self.control_value)
        self.assertEqual(st, 202)
        self.assertEqual(body["state"], "cancelled")

        t2 = self.create_task("idem-cancel-02")
        lease = self.claim()[0]["lease"]  # claim may pick t2 (earliest pending is t2 now)
        # ensure lease belongs to t2; if claim picked other, fetch
        if lease.get("_task") or True:
            pass
        # claim returns tasks; find t2 lease by claiming info: re-fetch task
        st, cur = self.call("GET", f"/v1/tasks/{t2['task_id']}", control=self.control_value)
        if cur["state"] == "pending":
            claimed = self.claim()
            lease = claimed[0]["lease"]; tid = claimed[0]["task_id"]
        else:
            lease = cur["lease"]; tid = t2["task_id"]
        st, body = self.call("POST", f"/v1/tasks/{tid}/cancel", {}, control=self.control_value)
        self.assertEqual(body["state"], "cancelling")
        st, body = self.call("POST", f"/v1/tasks/{tid}/cancellation-ack",
                             {"fencing_token": lease["fencing_token"], "outcome": "stopped"}, node=self.node_value)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["state"], "cancelled")

    def test_takeover_generic_approve_and_dedicated_cross_node_reject(self):
        # generic
        g = self.create_task("idem-tko-gen-01", mode="generic")
        st, treq = self.call("POST", f"/v1/tasks/{g['task_id']}/takeover-requests",
                             {"idempotency_key": "tko-gen-0001", "reason": "stalled", "target_node_id": "node-b"},
                             control=self.control_value)
        self.assertEqual(st, 202, treq)
        st, dec = self.call("POST", f"/v1/tasks/{g['task_id']}/takeover-requests/{treq['request_id']}/decision",
                            {"decision": "approve", "reason": "ok"}, control=self.control_value)
        self.assertEqual(st, 200, dec)
        self.assertEqual(dec["request"]["status"], "approved")
        self.assertEqual(dec["task"]["state"], "pending")
        self.assertEqual(dec["task"]["target"]["node_id"], "node-b")

        # dedicated cross-node forbidden
        d = self.create_task("idem-tko-ded-01")
        st, treq = self.call("POST", f"/v1/tasks/{d['task_id']}/takeover-requests",
                             {"idempotency_key": "tko-ded-0001", "reason": "stalled", "target_node_id": "node-b"},
                             control=self.control_value)
        self.assertEqual(st, 202, treq)
        st, body = self.call("POST", f"/v1/tasks/{d['task_id']}/takeover-requests/{treq['request_id']}/decision",
                             {"decision": "approve", "reason": "ok"}, control=self.control_value)
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "dedicated_cross_node_forbidden")

    def test_audit_query(self):
        task = self.create_task()
        st, body = self.call("GET", f"/v1/audit/events?task_id={task['task_id']}", control=self.control_value)
        self.assertEqual(st, 200)
        self.assertTrue(any(e["type"] == "task.created" for e in body["items"]))


class TestIsolationAndAuth(HttpCase):
    def test_two_servers_isolated(self):
        other = create_server(host="127.0.0.1", port=0, db_path=":memory:")
        thread = threading.Thread(target=other.serve_forever, daemon=True)
        thread.start()
        try:
            self.register()
            other_control = other.dev_tokens["control"]
            st, body = self.call("GET", "/v1/permissions", control=self.control_value)
            self.assertEqual(st, 200)
            # other server must not see agent-one nor accept this server's control token
            url = f"http://127.0.0.1:{other.server_address[1]}/v1/agents"
            req = urllib.request.Request(url, method="GET")
            req.add_header("Authorization", "Bearer " + self.control_value)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    st2 = resp.status
            except urllib.error.HTTPError as e:
                st2 = e.code
            self.assertEqual(st2, 401)
            req2 = urllib.request.Request(url, method="GET")
            req2.add_header("Authorization", "Bearer " + other_control)
            with urllib.request.urlopen(req2, timeout=5) as resp:
                body2 = json.loads(resp.read().decode())
            self.assertEqual(body2["items"], [])
        finally:
            other.shutdown(); other.server_close(); other.store_obj.close()

    def test_two_control_tokens_same_key_no_conflict(self):
        second = self.server.register_dev_control(["dispatcher", "viewer", "auditor", "takeover-approver", "node-manager"])
        st, t1 = self.call("POST", "/v1/tasks", task_req("shared-idem-001"), control=self.control_value)
        self.assertEqual(st, 202, t1)
        st, t2 = self.call("POST", "/v1/tasks", task_req("shared-idem-001"), control=second)
        self.assertEqual(st, 202, t2)
        self.assertNotEqual(t1["task_id"], t2["task_id"])
        # actor fingerprint must not leak/echo either token
        _, audit = self.call("GET", f"/v1/audit/events?task_id={t1['task_id']}", control=self.control_value)
        for ev in audit["items"]:
            self.assertNotIn(self.control_value, ev["actor"])
            self.assertNotIn(second, ev["actor"])

    def test_result_replay_requires_original_lease(self):
        task = self.create_task("idem-replay-res1")
        lease = self.claim()[0]["lease"]
        self.start_running(task["task_id"], lease["fencing_token"])
        st, done = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": lease["fencing_token"], "result_ref": "result://r1"}, node=self.node_value)
        self.assertEqual(st, 200, done)
        # other node replay must be rejected (403/409), not return task
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": lease["fencing_token"], "result_ref": "result://r1"}, node=self.node_b_value)
        self.assertIn(st, (403, 409))
        # right node wrong fencing
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": lease["fencing_token"] + 9, "result_ref": "result://r1"}, node=self.node_value)
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "stale_fencing_token")
        # rightful replay still ok
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                          {"fencing_token": lease["fencing_token"], "result_ref": "result://r1"}, node=self.node_value)
        self.assertEqual(st, 200)

    def test_checkpoint_replay_requires_original_lease(self):
        task = self.create_task("idem-replay-cp01")
        lease = self.claim()[0]["lease"]
        self.start_running(task["task_id"], lease["fencing_token"])
        cp = {"checkpoint_id": "cp-1", "sequence": 1, "fencing_token": lease["fencing_token"], "summary": "half"}
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/checkpoints", cp, node=self.node_value)
        self.assertEqual(st, 200)
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/checkpoints", cp, node=self.node_b_value)
        self.assertIn(st, (403, 409))
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/checkpoints", cp, node=self.node_value)
        self.assertEqual(st, 200)
        self.assertTrue(body["replayed"])

    def test_cancellation_ack_replay_requires_original_lease(self):
        task = self.create_task("idem-replay-ca1")
        lease = self.claim()[0]["lease"]
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/cancel", {}, control=self.control_value)
        self.assertEqual(st, 202)
        ack = {"fencing_token": lease["fencing_token"], "outcome": "stopped"}
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/cancellation-ack", ack, node=self.node_b_value)
        self.assertIn(st, (403, 409))
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/cancellation-ack", ack, node=self.node_value)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["state"], "cancelled")
        # replay by other node must now be rejected
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/cancellation-ack", ack, node=self.node_b_value)
        self.assertIn(st, (403, 409))
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/cancellation-ack", ack, node=self.node_value)
        self.assertEqual(st, 200)

    def test_takeover_decision_replay(self):
        g = self.create_task("idem-tko-replay1", mode="generic")
        st, treq = self.call("POST", f"/v1/tasks/{g['task_id']}/takeover-requests",
                             {"idempotency_key": "tko-replay-01", "reason": "stalled", "target_node_id": "node-b"},
                             control=self.control_value)
        self.assertEqual(st, 202, treq)
        path = f"/v1/tasks/{g['task_id']}/takeover-requests/{treq['request_id']}/decision"
        st, dec = self.call("POST", path, {"decision": "approve", "reason": "ok"}, control=self.control_value)
        self.assertEqual(st, 200, dec)
        st, again = self.call("POST", path, {"decision": "approve", "reason": "ok"}, control=self.control_value)
        self.assertEqual(st, 200, again)
        self.assertEqual(again["request"]["status"], "approved")
        self.assertEqual(again["request"]["request_id"], treq["request_id"])
        st, body = self.call("POST", path, {"decision": "reject", "reason": "ok"}, control=self.control_value)
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "decision_conflict")

    def test_invalid_query_and_body_boundaries(self):
        st, _ = self.call("GET", "/v1/agents?limit=abc", control=self.control_value)
        self.assertEqual(st, 400)
        st, _ = self.call("GET", "/v1/agents?limit=9999", control=self.control_value)
        self.assertEqual(st, 400)
        st, _ = self.call("GET", "/v1/agents?cursor=xyz", control=self.control_value)
        self.assertEqual(st, 400)
        st, _ = self.call("GET", "/v1/audit/events?after_sequence=-1", control=self.control_value)
        self.assertEqual(st, 400)
        st, _ = self.call("POST", "/v1/node/tasks/claim",
                          {"node_id": "node-a", "capabilities": ["research"], "max_tasks": "x"}, node=self.node_value)
        self.assertEqual(st, 400)
        # non-object body
        url = f"http://127.0.0.1:{self.port}/v1/tasks"
        req = urllib.request.Request(url, data=json.dumps([1, 2]).encode(), method="POST")
        req.add_header("Authorization", "Bearer " + self.control_value)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                st = resp.status
        except urllib.error.HTTPError as e:
            st = e.code
        self.assertEqual(st, 400)

    def test_500_response_is_generic(self):
        # Break store to force internal error; response must not leak exception text
        orig = self.server.store_obj.get_task
        def boom(_tid):
            raise RuntimeError("leak-marker-should-not-appear")
        self.server.store_obj.get_task = boom  # type: ignore
        try:
            st, body = self.call("GET", "/v1/tasks/task-" + "0" * 32, control=self.control_value)
        finally:
            self.server.store_obj.get_task = orig  # type: ignore
        self.assertEqual(st, 500)
        self.assertEqual(body.get("code"), "internal_error")
        self.assertNotIn("leak-marker", json.dumps(body))


class TestRuntimeEvents(HttpCase):
    """AT-112 / AT-113 (ADR-0003 D-09/D-10)."""

    def test_running_transitions_and_idempotent_replay(self):
        task = self.create_task("idem-run-00001")
        lease = self.claim()[0]["lease"]
        # leased -> running
        body = self.start_running(task["task_id"], lease["fencing_token"])
        self.assertEqual(body["state"], "running")
        # repeat same fencing: idempotent, returns current task
        again = self.start_running(task["task_id"], lease["fencing_token"])
        self.assertEqual(again["task_id"], task["task_id"])
        self.assertEqual(again["state"], "running")
        # checkpointed -> running (resume)
        cp = {"checkpoint_id": "cp-1", "sequence": 1, "fencing_token": lease["fencing_token"], "summary": "half"}
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/checkpoints", cp, node=self.node_value)
        self.assertEqual(st, 200, body)
        resumed = self.start_running(task["task_id"], lease["fencing_token"])
        self.assertEqual(resumed["state"], "running")

    def test_running_stale_fencing_and_wrong_node(self):
        task = self.create_task("idem-run-00002")
        lease = self.claim()[0]["lease"]
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/running",
                             {"fencing_token": lease["fencing_token"] + 5}, node=self.node_value)
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "stale_fencing_token")
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/running",
                          {"fencing_token": lease["fencing_token"]}, node=self.node_b_value)
        self.assertIn(st, (403, 409))
        # invalid fencing types -> 400
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/running", {"fencing_token": "x"}, node=self.node_value)
        self.assertEqual(st, 400)
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/running", {}, node=self.node_value)
        self.assertEqual(st, 400)
        # done task cannot go back to running
        self.start_running(task["task_id"], lease["fencing_token"])
        st, done = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": lease["fencing_token"], "result_ref": "result://r"}, node=self.node_value)
        self.assertEqual(st, 200, done)
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/running",
                          {"fencing_token": lease["fencing_token"]}, node=self.node_value)
        self.assertEqual(st, 409)

    def test_failed_from_leased_running_checkpointed(self):
        err = {"code": "tool_error", "message": "boom", "retryable": True}
        # from leased
        t1 = self.create_task("idem-fail-00001")
        lease1 = self.claim()[0]["lease"]
        st, body = self.call("POST", f"/v1/tasks/{t1['task_id']}/failed",
                             {"fencing_token": lease1["fencing_token"], "error": err}, node=self.node_value)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["state"], "failed")
        self.assertEqual(body["error"]["code"], "tool_error")
        # retry -> pending; then checkpointed->failed path on a second task
        t2 = self.create_task("idem-fail-00002")
        lease2 = self.claim()[0]["lease"]
        self.start_running(t2["task_id"], lease2["fencing_token"])
        cp = {"checkpoint_id": "cp-1", "sequence": 1, "fencing_token": lease2["fencing_token"], "summary": "s"}
        st, _ = self.call("POST", f"/v1/tasks/{t2['task_id']}/checkpoints", cp, node=self.node_value)
        self.assertEqual(st, 200)
        st, body = self.call("POST", f"/v1/tasks/{t2['task_id']}/failed",
                             {"fencing_token": lease2["fencing_token"], "error": err}, node=self.node_value)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["state"], "failed")

    def test_failed_replay_and_conflict(self):
        task = self.create_task("idem-fail-00003")
        lease = self.claim()[0]["lease"]
        self.start_running(task["task_id"], lease["fencing_token"])
        err = {"code": "tool_error", "message": "boom", "retryable": False}
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/failed",
                             {"fencing_token": lease["fencing_token"], "error": err}, node=self.node_value)
        self.assertEqual(st, 200, body)
        # same fencing + same error -> replay
        st, again = self.call("POST", f"/v1/tasks/{task['task_id']}/failed",
                              {"fencing_token": lease["fencing_token"], "error": err}, node=self.node_value)
        self.assertEqual(st, 200, again)
        self.assertEqual(again["state"], "failed")
        # different error -> failure_conflict
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/failed",
                             {"fencing_token": lease["fencing_token"],
                              "error": {"code": "other", "message": "boom", "retryable": False}}, node=self.node_value)
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "failure_conflict")
        # stale fencing on replay -> rejected before conflict check
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/failed",
                          {"fencing_token": lease["fencing_token"] + 3, "error": err}, node=self.node_value)
        self.assertEqual(st, 409)
        # retry path still works from failed
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/retry", {}, control=self.control_value)
        self.assertEqual(st, 202, body)
        self.assertEqual(body["state"], "pending")

    def test_failed_error_field_boundaries(self):
        task = self.create_task("idem-fail-00004")
        lease = self.claim()[0]["lease"]
        f = lease["fencing_token"]
        bad_bodies = [
            {"fencing_token": f},  # missing error
            {"fencing_token": f, "error": "boom"},  # error not object
            {"fencing_token": f, "error": {"message": "x"}},  # missing code
            {"fencing_token": f, "error": {"code": "c"}},  # missing message
            {"fencing_token": f, "error": {"code": "c" * 65, "message": "x"}},  # code too long
            {"fencing_token": f, "error": {"code": "c", "message": "x" * 2001}},  # message too long
            {"fencing_token": f, "error": {"code": "c", "message": "x", "retryable": "yes"}},  # retryable not bool
            {"fencing_token": f, "error": {"code": "c", "message": "x", "extra": 1}},  # unknown field
            {"fencing_token": "x", "error": {"code": "c", "message": "x"}},  # bad fencing type
            {"fencing_token": 0, "error": {"code": "c", "message": "x"}},  # fencing < 1
        ]
        for bad in bad_bodies:
            st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/failed", bad, node=self.node_value)
            self.assertEqual(st, 400, (bad, body))
        # secret-like field inside error -> 400
        hidden = "api" + "_" + "key"
        bad = {"fencing_token": f, "error": {"code": "c", "message": "x", hidden: secrets.token_urlsafe(8)}}
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/failed", bad, node=self.node_value)
        self.assertEqual(st, 400)
        # valid minimal error (retryable omitted -> defaults true) still works
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/failed",
                             {"fencing_token": f, "error": {"code": "c", "message": "x"}}, node=self.node_value)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["state"], "failed")
        self.assertTrue(body["error"]["retryable"])

    def test_checkpoint_and_result_require_running(self):
        task = self.create_task("idem-reqrun-0001")
        lease = self.claim()[0]["lease"]
        f = lease["fencing_token"]
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/checkpoints",
                          {"checkpoint_id": "cp-1", "sequence": 1, "fencing_token": f, "summary": "s"}, node=self.node_value)
        self.assertEqual(st, 409)
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                          {"fencing_token": f, "result_ref": "result://r"}, node=self.node_value)
        self.assertEqual(st, 409)


class TestWebPreview(unittest.TestCase):
    """Static hosting, traversal guard, dev-token injection boundary."""

    def _start(self, **kw):
        srv = create_server(host="127.0.0.1", port=0, db_path=":memory:", **kw)
        th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
        return srv

    def _stop(self, srv):
        srv.shutdown(); srv.server_close(); srv.store_obj.close()

    def _get_raw(self, srv, path):
        port = srv.server_address[1]
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode("utf-8", "replace"), r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace"), e.headers.get("Content-Type", "") if e.headers else ""

    def test_static_shell_and_assets(self):
        srv = self._start()
        try:
            st, body, _ = self._get_raw(srv, "/")
            self.assertEqual(st, 200)
            self.assertIn("Agent Fleet", body)
            self.assertIn("/assets/styles.css", body)
            self.assertIn("/assets/app-20261223-2114.js", body)
            st, css, ct = self._get_raw(srv, "/assets/styles.css")
            self.assertEqual(st, 200); self.assertIn("backdrop-filter", css); self.assertIn("text/css", ct)
            st, js, _ = self._get_raw(srv, "/web/app.js")
            self.assertEqual(st, 200); self.assertIn("mapCanvas", js); self.assertIn("prefers-reduced-motion", js)
            self.assertIn("演示模式（?demo=1", js)  # opt-in banner only
        finally:
            self._stop(srv)

    def test_path_traversal_blocked(self):
        srv = self._start()
        try:
            for p in ("/assets/../app.py", "/assets/%2e%2e/%2e%2e/src/agent_fleet/app.py",
                      "/web/../../docs/specs/SPEC.md", "/assets//etc/passwd", "/assets/%2e%2e%5capp.py"):
                st, body, _ = self._get_raw(srv, p)
                self.assertEqual(st, 404, (p, st))
                self.assertNotIn("ControlPlaneBearer", body)
            st, _, _ = self._get_raw(srv, "/assets/does-not-exist.js")
            self.assertEqual(st, 404)
        finally:
            self._stop(srv)

    def test_dev_token_injected_only_for_loopback_dev(self):
        srv = self._start()
        try:
            st, body, _ = self._get_raw(srv, "/")
            self.assertEqual(st, 200)
            self.assertIn("window.__AF_DEV_TOKEN__", body)
            self.assertIn(srv.dev_tokens["control"], body)  # ephemeral, in-memory only
            # other assets must not contain the token
            _, js, _ = self._get_raw(srv, "/assets/app-20261223-2114.js")
            self.assertNotIn(srv.dev_tokens["control"], js)
        finally:
            self._stop(srv)

    def test_admin_ui_static_contract(self):
        srv = self._start()
        try:
            st, body, _ = self._get_raw(srv, "/")
            self.assertEqual(st, 200)
            for marker in ("tab-overview", "tab-register", "tab-tasks", "tab-audit", "tokenBtn",
                           "canonical.js", "app-20261223-2114.js", "AGENT_FLEET_NODE_TOKENS"):
                self.assertIn(marker, body)
            st, js, _ = self._get_raw(srv, "/assets/app-20261223-2114.js")
            self.assertEqual(st, 200)
            for marker in ("/v1/agents", "/v1/tasks", "/v1/permissions", "/v1/audit/events",
                           "sessionStorage", "af-last-task-id"):
                self.assertIn(marker, js)
            # token must never be persisted to web storage (actual calls, not comment mentions)
            self.assertNotIn("localStorage.", js)
            self.assertNotIn("localStorage[", js)
            self.assertNotIn("sessionStorage.setItem(\"af-token", js)
            self.assertNotIn('sessionStorage.setItem("af-token', js)
            st, canon, _ = self._get_raw(srv, "/assets/canonical.js")
            self.assertEqual(st, 200)
            self.assertIn("cardHash", canon)
        finally:
            self._stop(srv)

    def test_no_token_injected_with_env_tokens(self):
        env_like = "env" + "-token-" + secrets.token_urlsafe(12)
        srv = self._start(control_tokens={env_like: ["viewer", "dispatcher"]},
                          node_tokens={})
        try:
            self.assertIsNone(srv.dev_tokens)
            st, body, _ = self._get_raw(srv, "/")
            self.assertEqual(st, 200)
            self.assertNotIn(env_like, body)
            self.assertNotIn("window.__AF_DEV_TOKEN__=", body)
            self.assertNotIn("__AF_DEV_TOKEN__ -->", body)  # placeholder replaced with empty
        finally:
            self._stop(srv)


class TestSourceStateDecision(unittest.TestCase):
    """Executable JS state-decision tests (web/source-state.js via Node),
    plus the authenticated-empty-registry HTTP behaviour behind them."""

    def _node_decide(self, cases):
        import subprocess
        script = (
            "const s=require('./web/source-state.js');"
            "const cases=" + json.dumps(cases) + ";"
            "cases.forEach(function(c){console.log(JSON.stringify(s.decideSource(c)));});")
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20, cwd=str(ROOT))
        self.assertEqual(r.returncode, 0, r.stderr)
        return [json.loads(x) for x in r.stdout.strip().splitlines() if x.strip()]

    def test_decide_source_three_states(self):
        import shutil
        if shutil.which("node") is None:
            self.skipTest("node not available")
        cases = [
            {"authed": True, "outcome": "ok", "count": 0},     # authenticated empty -> live, writable
            {"authed": True, "outcome": "ok", "count": 3},     # authenticated live
            {"authed": True, "outcome": "error", "count": 0},  # authed API failure -> error-live, no demo, no writes
            {"authed": False, "outcome": "ok", "count": 0},    # unauthed ok-empty -> empty (owner: NO default demo)
            {"authed": False, "outcome": "error", "count": 0}, # unauthed error -> empty (never demo)
        ]
        got = self._node_decide(cases)
        self.assertEqual(got[0], {"source": "live", "useDemo": False, "canWrite": True, "empty": True, "reason": "authenticated-empty"})
        self.assertEqual(got[1]["source"], "live"); self.assertTrue(got[1]["canWrite"]); self.assertFalse(got[1]["empty"])
        self.assertEqual(got[2], {"source": "error-live", "useDemo": False, "canWrite": False, "empty": True, "reason": "api-error"})
        self.assertEqual(got[3], {"source": "empty", "useDemo": False, "canWrite": False, "empty": True, "reason": "unauthenticated"})
        self.assertEqual(got[4], {"source": "empty", "useDemo": False, "canWrite": False, "empty": True, "reason": "unauthenticated"})

    def test_authenticated_empty_registry_still_writable_via_api(self):
        # HTTP-level counterpart: an authenticated server with an empty registry
        # accepts the first AgentCard registration (the flow the UI must not block).
        import shutil
        if shutil.which("node") is None:
            self.skipTest("node not available")
        srv = create_server(host="127.0.0.1", port=0, db_path=":memory:")
        th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
        try:
            ctrl = srv.dev_tokens["control"]
            # mirrors the page's authenticated fetch of the empty registry
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/v1/agents?limit=200")
            req.add_header("Authorization", "Bearer " + ctrl)
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(json.loads(r.read().decode())["items"], [])
            # and the first registration succeeds against the same server
            req2 = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/v1/agents",
                                          data=json.dumps(make_card()).encode(), method="POST")
            req2.add_header("Authorization", "Bearer " + ctrl)
            req2.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(req2, timeout=5) as r:
                self.assertEqual(r.status, 201)
        finally:
            srv.shutdown(); srv.server_close(); srv.store_obj.close()

    def test_app_uses_decide_source(self):
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("AgentFleetSource.decideSource", js)
        self.assertIn("注册第一个智能体", js)
        self.assertIn("空注册表", js)
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("/assets/source-state.js", html)


class TestCanonicalParity(unittest.TestCase):
    """JS canonicalization (web/canonical.js) must match the Python store."""

    def _node(self, script):
        import subprocess
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20,
                           cwd=str(ROOT))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_cardhash_js_python_parity(self):
        import shutil
        if shutil.which("node") is None:
            self.skipTest("node not available")
        card = make_card()
        py_hash = card_hash(card)
        script = (
            "const c=require('./web/canonical.js');"
            "const card=" + json.dumps(card) + ";"
            "console.log(c.cardHash(card));"
            "console.log(c.canonical({b:1,a:2}));"
            "console.log(c.canonical([1,1.5,1e21,1e-7]));"
            "console.log(c.canonical('héllo'));")
        lines = self._node(script).splitlines()
        self.assertEqual(lines[0], py_hash)
        self.assertEqual(lines[1], canonical({"b": 1, "a": 2}))
        self.assertEqual(lines[2], canonical([1, 1.5, 1e21, 1e-7]))
        self.assertEqual(lines[3], canonical("héllo"))


class TestCanonicalization(unittest.TestCase):
    def test_numbers_and_unicode(self):
        self.assertEqual(canonical(1.0), "1")
        self.assertEqual(canonical(1), "1")
        self.assertEqual(canonical(1e21), "1e+21")
        self.assertEqual(canonical(1e-7), "1e-7")
        self.assertEqual(canonical(0.000001), "0.000001")
        self.assertEqual(canonical(-0.0), "0")
        self.assertEqual(canonical({"b": 1, "a": 2}), '{"a":2,"b":1}')
        self.assertEqual(canonical({"x": "héllo"}), '{"x":"héllo"}')
        self.assertEqual(canonical([True, None, "a\\nb"]), '[true,null,"a\\\\nb"]')


class TestStoreDirect(unittest.TestCase):
    def test_persistence_roundtrip(self):
        import tempfile, os
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            s1 = Store(db_path=path)
            task, _ = s1.create_task(task_req("idem-persist-1"), "control:dispatcher")
            tid = task["task_id"]
            s1.close()
            s2 = Store(db_path=path)
            got = s2.get_task(tid)
            self.assertEqual(got["task_id"], tid)
            s2.close()
        finally:
            for suf in ("", "-wal", "-shm"):
                try:
                    Path(path + suf).unlink()
                except FileNotFoundError:
                    pass


if __name__ == "__main__":
    unittest.main()


class TestResultDecision(HttpCase):
    """ADR-0010：POST /v1/tasks/{id}/result 的 decision 校验。"""

    def _running_dedicated(self, idem, inp=None):
        self.register()
        req = task_req(idem)
        if inp is not None:
            req["input"] = inp
        st, task = self.call("POST", "/v1/tasks", req, control=self.control_value)
        self.assertEqual(st, 202, task)
        claimed = self.claim(max_tasks=10)
        mine = [t for t in claimed if t["task_id"] == task["task_id"]]
        self.assertTrue(mine, claimed)
        fence = mine[0]["lease"]["fencing_token"]
        self.start_running(task["task_id"], fence)
        return task, fence

    def test_decision_without_fleet_field_rejected(self):
        task, fence = self._running_dedicated("idem-dec-0001")
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": fence, "result_ref": "result://d1",
                              "decision": "approve"}, node=self.node_value)
        self.assertEqual(st, 400, body)
        self.assertEqual(body["code"], "invalid_decision")
        # 任务状态不变：仍可正常提交无 decision 的结果
        got = self.server.store_obj.get_task(task["task_id"])
        self.assertEqual(got["state"], "running")
        st, done = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": fence, "result_ref": "result://d1"}, node=self.node_value)
        self.assertEqual(st, 200, done)
        self.assertNotIn("decision", done)

    def test_decision_with_fleet_field_validated(self):
        inp = {"prompt": "x", "_fleet_decision": {"key": "route", "allowed": ["approve", "reject"]}}
        task, fence = self._running_dedicated("idem-dec-0002", inp=inp)
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": fence, "result_ref": "result://d2",
                              "decision": "maybe"}, node=self.node_value)
        self.assertEqual(st, 400, body)
        self.assertEqual(body["code"], "invalid_decision")
        got = self.server.store_obj.get_task(task["task_id"])
        self.assertEqual(got["state"], "running")
        st, done = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                             {"fencing_token": fence, "result_ref": "result://d2",
                              "decision": "approve"}, node=self.node_value)
        self.assertEqual(st, 200, done)
        self.assertEqual(done.get("decision"), "approve")
        self.assertEqual(done["state"], "done")
