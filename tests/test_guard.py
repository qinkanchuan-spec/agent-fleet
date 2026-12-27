"""ADR-0012 Guard tests: L1 sensitive rejection, L2 trip conditions,
L3 quarantine/release, audit metadata, legacy-spec compatibility."""
from __future__ import annotations

import hashlib
import json
import os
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
from agent_fleet.store import card_hash, now_iso, validate_workflow_spec  # noqa: E402


def make_card(agent_id, node_id, caps=("research",)):
    card = {"agent_id": agent_id, "node_id": node_id, "mode": "dedicated",
            "capabilities": list(caps), "memory_scope": "node-local",
            "status": "online", "version": "card-v1",
            "updated_at": "2026-01-01T00:00:00Z", "display_name": agent_id}
    card["card_hash"] = card_hash(card)
    return card


def step(sid, nid, aid, deps=(), **kw):
    st = {"step_id": sid, "name": sid, "mode": "dedicated",
          "target": {"node_id": nid, "agent_id": aid, "required_capabilities": ["research"]},
          "input": {"prompt": f"do {sid}" + (" {{run.input.text}}" if sid == "s1" else "")},
          "acceptance": ["returns summary"],
          "budget": {"time_limit_seconds": 120, "token_limit": 1000},
          "permission_scope": ["tasks.create", "tasks.read"],
          "depends_on": list(deps)}
    st.update(kw)
    return st


def spec(steps, **kw):
    out = {"name": "WF", "time_limit_seconds": 600, "steps": steps}
    out.update(kw)
    return out


SECRET = "sk-" + "A" * 24


class GuardCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.evidence_root = Path(self._tmpdir.name) / "evidence"
        self.evidence_root.mkdir(parents=True, exist_ok=True)
        self.server = create_server(host="127.0.0.1", port=0, db_path=":memory:", lease_seconds=300)
        # Inject evidence root directly on the store (no env pollution).
        self.server.store_obj.evidence_root = str(self.evidence_root)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.control = self.server.dev_tokens["control"]
        self.store = self.server.store_obj
        self.nodes = {}
        for nid, aid in (("node-a", "agent-one"), ("node-b", "agent-two")):
            st, body = self.call("POST", "/v1/agents", make_card(aid, nid), control=self.control)
            self.assertEqual(st, 201, body)
            self.nodes[nid] = self.server.register_dev_node(nid)
        self.viewer = self.server.register_dev_control(["viewer"])
        self.approver = self.server.register_dev_control(["takeover-approver"])

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.store.close()
        self._tmpdir.cleanup()

    def call(self, method, path, body=None, control=None, node=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        tok = control if control is not None else node
        if tok:
            req.add_header("Authorization", "Bearer " + tok)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw or "{}")
            except Exception:
                return e.code, {"raw": raw}

    def create_wf(self, body):
        st, resp = self.call("POST", "/v1/workflows", body, control=self.control)
        self.assertEqual(st, 201, resp)
        return resp

    def create_run(self, wf_id, idem="run-idem-0001"):
        st, resp = self.call("POST", f"/v1/workflows/{wf_id}/runs",
                             {"idempotency_key": idem, "input": {"text": "hello"}}, control=self.control)
        self.assertEqual(st, 201, resp)
        return resp

    def advance(self):
        self.store.advance_workflow_runs()

    def run_view(self, run_id):
        st, resp = self.call("GET", f"/v1/workflow-runs/{run_id}", control=self.control)
        self.assertEqual(st, 200, resp)
        return resp

    def claim_one(self, node_id):
        nv = self.nodes[node_id]
        st, body = self.call("POST", "/v1/node/tasks/claim",
                             {"node_id": node_id, "capabilities": ["research"], "max_tasks": 10}, node=nv)
        self.assertEqual(st, 200, body)
        self.assertTrue(body["tasks"], f"no claimable task for {node_id}: {body}")
        t = body["tasks"][0]
        return t["task_id"], t["lease"]["fencing_token"]

    def drive_running(self, node_id):
        task_id, fence = self.claim_one(node_id)
        st, body = self.call("POST", f"/v1/tasks/{task_id}/running",
                             {"fencing_token": fence}, node=self.nodes[node_id])
        self.assertEqual(st, 200, body)
        return task_id, fence

    def drive_done(self, task_id, node_id, fence, summary="done-summary", result_ref="r://x"):
        st, body = self.call("POST", f"/v1/tasks/{task_id}/checkpoints",
                             {"checkpoint_id": "cp-1", "sequence": 1, "fencing_token": fence,
                              "summary": summary}, node=self.nodes[node_id])
        self.assertEqual(st, 200, body)
        st, body = self.call("POST", f"/v1/tasks/{task_id}/result",
                             {"fencing_token": fence, "result_ref": result_ref}, node=self.nodes[node_id])
        self.assertEqual(st, 200, body)
        self.assertEqual(body["state"], "done")
        return body

    def drive_failed(self, task_id, node_id, fence):
        st, body = self.call("POST", f"/v1/tasks/{task_id}/failed",
                             {"fencing_token": fence,
                              "error": {"code": "node_error", "message": "boom", "retryable": True}},
                             node=self.nodes[node_id])
        self.assertEqual(st, 200, body)
        self.assertEqual(body["state"], "failed")
        return body

    def step_task(self, run_id, step_id):
        for s in self.run_view(run_id)["steps"]:
            if s["step_id"] == step_id:
                return s
        self.fail(f"step {step_id} missing")

    def drive_running_step(self, run_id, step_id, node_id):
        """Claim+running the workflow step's current task; return (task_id, fence)."""
        sv = self.step_task(run_id, step_id)
        task_id = sv["task_id"]
        self.assertTrue(task_id, f"step {step_id} has no task: {sv}")
        nv = self.nodes[node_id]
        st, body = self.call("POST", "/v1/node/tasks/claim",
                             {"node_id": node_id, "capabilities": ["research"], "max_tasks": 10}, node=nv)
        self.assertEqual(st, 200, body)
        claimed = [t for t in body["tasks"] if t["task_id"] == task_id]
        self.assertTrue(claimed, f"step task {task_id} not claimable by {node_id}: {body}")
        fence = claimed[0]["lease"]["fencing_token"]
        st, body = self.call("POST", f"/v1/tasks/{task_id}/running",
                             {"fencing_token": fence}, node=nv)
        self.assertEqual(st, 200, body)
        return task_id, fence

    def setup_running(self, steps=None, idem="run-idem-0001"):
        s1 = step("s1", "node-a", "agent-one")
        s2 = step("s2", "node-b", "agent-two", deps=["s1"])
        wf = self.create_wf(spec(steps or [s1, s2]))
        run = self.create_run(wf["workflow_id"], idem=idem)
        self.advance()
        task1, fence1 = self.drive_running("node-a")
        self.advance()
        return run["run_id"], task1, fence1

    def post_msg(self, run_id, payload, node="node-a"):
        return self.call("POST", f"/v1/workflow-runs/{run_id}/messages", payload, node=self.nodes[node])

    def audit_rows(self):
        with self.store.lock:
            rows = self.store.conn.execute("SELECT type, payload FROM audit ORDER BY seq").fetchall()
        return [(r["type"], json.loads(r["payload"] or "{}")) for r in rows]

    def guard_events(self, run_id=None):
        with self.store.lock:
            if run_id:
                rows = self.store.conn.execute(
                    "SELECT * FROM guard_events WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
            else:
                rows = self.store.conn.execute("SELECT * FROM guard_events ORDER BY id").fetchall()
        return [dict(r) for r in rows]


class TestGuardSpecValidation(unittest.TestCase):
    def test_legacy_step_unchanged(self):
        norm = validate_workflow_spec(spec([step("s1", "n1", "a-one")]))
        s = norm["steps"][0]
        self.assertNotIn("acceptance_contains", s)
        self.assertNotIn("stage", s)
        self.assertNotIn("requires_evidence", s)

    def test_guard_fields_accepted(self):
        h = "a" * 64
        norm = validate_workflow_spec(spec([step(
            "s1", "n1", "a-one", acceptance_contains=["OK", "DONE"], stage=5,
            requires_evidence=[{"path": "stage5/out.txt", "sha256": h}])]))
        s = norm["steps"][0]
        self.assertEqual(s["acceptance_contains"], ["OK", "DONE"])
        self.assertEqual(s["stage"], 5)
        self.assertEqual(s["requires_evidence"][0]["sha256"], h)

    def test_guard_fields_rejected(self):
        bad = [
            {"acceptance_contains": []},
            {"acceptance_contains": ["a"] * 6},
            {"acceptance_contains": [""]},
            {"acceptance_contains": "OK"},
            {"stage": 0}, {"stage": 7}, {"stage": "5"}, {"stage": True},
            {"requires_evidence": [{"path": "../x.txt", "sha256": "a" * 64}]},
            {"requires_evidence": [{"path": "/abs.txt", "sha256": "a" * 64}]},
            {"requires_evidence": [{"path": "a.txt", "sha256": "zz"}]},
            {"requires_evidence": [{"path": "a.txt"}]},
            {"requires_evidence": [{"path": "a.txt", "sha256": "a" * 64, "extra": 1}]},
        ]
        for kw in bad:
            with self.assertRaises(Exception, msg=str(kw)):
                validate_workflow_spec(spec([step("s1", "n1", "a-one", **kw)]))


class TestL1MessageRejection(GuardCase):
    def test_secret_body_rejected_not_stored(self):
        run_id, _t, _f = self.setup_running()
        st, resp = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2",
                                          "kind": "chat", "body": f"leak {SECRET} end"})
        self.assertEqual(st, 400, resp)
        self.assertEqual(resp["code"], "guard_rejected")
        # run continues; message never landed
        self.assertEqual(self.run_view(run_id)["state"], "running")
        with self.store.lock:
            cnt = self.store.conn.execute(
                "SELECT COUNT(*) c FROM agent_messages WHERE run_id=?", (run_id,)).fetchone()["c"]
        self.assertEqual(cnt, 0)
        # guard event recorded, secret text absent everywhere
        evs = self.guard_events(run_id)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["level"], "L1")
        self.assertEqual(evs[0]["action"], "rejected")
        self.assertEqual(evs[0]["rule"], "sensitive_pattern")
        self.assertNotIn(SECRET, json.dumps(evs))
        for _typ, payload in self.audit_rows():
            self.assertNotIn(SECRET, json.dumps(payload))

    def test_clean_body_passes(self):
        run_id, _t, _f = self.setup_running()
        st, resp = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2",
                                          "kind": "chat", "body": "plain hello"})
        self.assertEqual(st, 201, resp)
        self.assertEqual(self.guard_events(run_id), [])

    def test_secret_in_proposal_payload_rejected(self):
        run_id, _t, _f = self.setup_running()
        dyn = {"enabled": True, "allowed_actions": ["update_input"], "max_changes": 5}
        # (payload secret must be rejected before adjudication/application)
        st, resp = self.post_msg(run_id, {
            "from_step_id": "s1", "to_step_id": "s2", "kind": "proposal",
            "payload": {"proposal_id": "prop-guard-1", "action": "update_input",
                        "target_step": "s2", "input": {"note": SECRET}}})
        self.assertEqual(st, 400, resp)
        self.assertEqual(resp["code"], "guard_rejected")
        with self.store.lock:
            cnt = self.store.conn.execute(
                "SELECT COUNT(*) c FROM agent_messages WHERE run_id=?", (run_id,)).fetchone()["c"]
        self.assertEqual(cnt, 0)
        self.assertNotIn(SECRET, json.dumps(self.guard_events(run_id)))

    def test_repeated_l1_quarantines_agent(self):
        run_id, _t, _f = self.setup_running()
        for i in range(3):
            st, resp = self.post_msg(run_id, {"message_id": f"msg-leak-{i}",
                                              "from_step_id": "s1", "to_step_id": "s2",
                                              "kind": "chat", "body": f"x {SECRET} {i}"})
            self.assertEqual(st, 400, resp)
        st, resp = self.call("GET", "/v1/guard/quarantine", control=self.viewer)
        self.assertEqual(st, 200, resp)
        active = [q for q in resp["items"] if q["active"] and q["target_id"] == "agent-one"]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["kind"], "agent")
        # quarantined agent receives no new tasks: finish s1, advance, s2 is
        # agent-two (fine) — instead verify via a fresh dedicated task claim.
        # agent-one already holds s1 task; claim must skip its future tasks.
        self.drive_done(_t, "node-a", _f)
        self.advance()
        # s2 (node-b/agent-two) still dispatches normally.
        _t2, _f2 = self.drive_running("node-b")
        self.assertEqual(self.run_view(run_id)["state"], "running")


class TestL2ConsecutiveFailures(GuardCase):
    def test_third_failure_pauses_and_resume_redispatches(self):
        s1 = step("s1", "node-a", "agent-one", max_retries=3)
        wf = self.create_wf(spec([s1]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        # attempts 1, 2 fail -> retry ready, NOT paused
        for attempt in (1, 2):
            self.advance()
            task_id, fence = self.drive_running_step(run_id, "s1", "node-a")
            self.drive_failed(task_id, "node-a", fence)
            self.advance()
            self.assertNotEqual(self.run_view(run_id)["state"], "paused",
                                f"paused early at attempt {attempt}")
        # attempt 3 fails -> paused (guard_tripped/consecutive_failures)
        self.advance()
        task_id, fence = self.drive_running_step(run_id, "s1", "node-a")
        self.drive_failed(task_id, "node-a", fence)
        view = self.run_view(run_id)
        self.assertEqual(view["state"], "paused")
        self.assertEqual(view["error"]["code"], "guard_tripped")
        self.assertEqual(view["error"]["rule"], "consecutive_failures")
        evs = [e for e in self.guard_events(run_id) if e["rule"] == "consecutive_failures"]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["level"], "L2")
        # scheduler must skip paused runs (no new task dispatched)
        self.advance()
        with self.store.lock:
            st_pending = self.store.conn.execute(
                "SELECT COUNT(*) c FROM tasks WHERE state='pending' AND data LIKE '%\"s1\"%'").fetchone()["c"]
        # (step task re-dispatch only happens after resume; pending wf tasks: 0 new)
        self.assertEqual(st_pending, 0)
        # viewer cannot resume; approver can
        st, resp = self.call("POST", f"/v1/workflow-runs/{run_id}/resume", {}, control=self.viewer)
        self.assertEqual(st, 403, resp)
        st, resp = self.call("POST", f"/v1/workflow-runs/{run_id}/resume", {}, control=self.approver)
        self.assertEqual(st, 200, resp)
        self.assertEqual(resp["state"], "running")
        self.assertIsNone(resp["error"])
        self.assertTrue(any(t == "guard.resumed" for t, _p in self.audit_rows()))
        # resume on non-paused -> 409
        st, resp = self.call("POST", f"/v1/workflow-runs/{run_id}/resume", {}, control=self.approver)
        self.assertEqual(st, 409, resp)
        # re-dispatch: attempt 4 task appears and can complete the run
        self.advance()
        task_id, fence = self.drive_running_step(run_id, "s1", "node-a")
        self.drive_done(task_id, "node-a", fence, summary="finally ok")
        self.advance()
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")


class TestL2AcceptanceAndEvidence(GuardCase):
    def _single_step_run(self, **step_kw):
        s1 = step("s1", "node-a", "agent-one", **step_kw)
        wf = self.create_wf(spec([s1]))
        run = self.create_run(wf["workflow_id"])
        self.advance()
        task_id, fence = self.drive_running("node-a")
        return run["run_id"], task_id, fence

    def test_acceptance_mismatch_pauses_match_passes(self):
        run_id, task_id, fence = self._single_step_run(acceptance_contains=["VERIFIED"])
        self.drive_done(task_id, "node-a", fence, summary="nothing relevant here")
        self.advance()
        view = self.run_view(run_id)
        self.assertEqual(view["state"], "paused")
        self.assertEqual(view["error"]["rule"], "acceptance_mismatch")
        evs = [e for e in self.guard_events(run_id) if e["rule"] == "acceptance_mismatch"]
        self.assertEqual(len(evs), 1)
        # resume allowed; step already succeeded so run completes next tick
        st, resp = self.call("POST", f"/v1/workflow-runs/{run_id}/resume", {}, control=self.approver)
        self.assertEqual(st, 200, resp)
        self.advance()
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")

    def test_acceptance_match_passes(self):
        run_id, task_id, fence = self._single_step_run(acceptance_contains=["VERIFIED"])
        self.drive_done(task_id, "node-a", fence, summary="result VERIFIED ok")
        self.advance()
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")
        self.assertEqual([e for e in self.guard_events(run_id)
                          if e["rule"] == "acceptance_mismatch"], [])

    def test_evidence_missing_pauses(self):
        h = hashlib.sha256(b"evidence-bytes").hexdigest()
        run_id, task_id, fence = self._single_step_run(
            stage=6, requires_evidence=[{"path": "deliver/out.txt", "sha256": h}])
        self.drive_done(task_id, "node-a", fence, summary="done")
        self.advance()
        view = self.run_view(run_id)
        self.assertEqual(view["state"], "paused")
        self.assertEqual(view["error"]["rule"], "stage_evidence_missing")
        evs = [e for e in self.guard_events(run_id) if e["rule"] == "stage_evidence_missing"]
        self.assertEqual(len(evs), 1)
        self.assertEqual(json.loads(evs[0]["detail_json"]).get("path"), "deliver/out.txt")

    def test_evidence_hash_mismatch_pauses(self):
        target = self.evidence_root / "deliver" / "out.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"tampered")
        good = hashlib.sha256(b"original").hexdigest()
        run_id, task_id, fence = self._single_step_run(
            stage=6, requires_evidence=[{"path": "deliver/out.txt", "sha256": good}])
        self.drive_done(task_id, "node-a", fence, summary="done")
        self.advance()
        self.assertEqual(self.run_view(run_id)["state"], "paused")
        self.assertEqual(self.run_view(run_id)["error"]["rule"], "stage_evidence_missing")

    def test_evidence_match_passes(self):
        target = self.evidence_root / "deliver" / "out.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        data = b"release-manifest"
        target.write_bytes(data)
        h = hashlib.sha256(data).hexdigest()
        run_id, task_id, fence = self._single_step_run(
            stage=6, requires_evidence=[{"path": "deliver/out.txt", "sha256": h}])
        self.drive_done(task_id, "node-a", fence, summary="done")
        self.advance()
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")
        self.assertEqual(self.guard_events(run_id), [])


class TestL1StepSummaryTrip(GuardCase):
    def test_secret_summary_trips_run(self):
        s1 = step("s1", "node-a", "agent-one")
        wf = self.create_wf(spec([s1]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        task_id, fence = self.drive_running("node-a")
        self.drive_done(task_id, "node-a", fence, summary=f"oops {SECRET} leaked")
        self.advance()
        view = self.run_view(run_id)
        self.assertEqual(view["state"], "paused")
        self.assertEqual(view["error"]["rule"], "sensitive_pattern")
        evs = self.guard_events(run_id)
        self.assertTrue(any(e["level"] == "L1" and e["rule"] == "sensitive_pattern" for e in evs))
        self.assertTrue(any(e["level"] == "L2" and e["rule"] == "sensitive_pattern" for e in evs))
        blob = json.dumps(evs) + json.dumps(self.audit_rows())
        self.assertNotIn(SECRET, blob)


class TestL3QuarantineRelease(GuardCase):
    def test_node_stale_quarantine_blocks_claim_then_release(self):
        # dedicated task pending for node-a; make adapter stale with a task present
        s1 = step("s1", "node-a", "agent-one")
        wf = self.create_wf(spec([s1]))
        run = self.create_run(wf["workflow_id"], idem="run-quar-0001")
        self.advance()
        # Backdate the heartbeat far into the past.
        old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat().replace("+00:00", "Z")
        with self.store.lock:
            self.store.conn.execute(
                "UPDATE agents SET status_observed_at=? WHERE node_id='node-a'", (old,))
            self.store.conn.commit()
        quarantined = self.store.guard_scan_pending_nodes()
        self.assertIn("node-a", quarantined)
        # claim returns nothing for the quarantined node
        st, resp = self.call("POST", "/v1/node/tasks/claim",
                             {"node_id": "node-a", "capabilities": ["research"], "max_tasks": 5},
                             node=self.nodes["node-a"])
        self.assertEqual(st, 200, resp)
        self.assertEqual(resp["tasks"], [])
        # quarantine listing + audit
        st, resp = self.call("GET", "/v1/guard/quarantine", control=self.viewer)
        self.assertEqual(st, 200, resp)
        self.assertTrue(any(q["kind"] == "node" and q["target_id"] == "node-a" and q["active"]
                            for q in resp["items"]))
        self.assertTrue(any(t == "guard.quarantined" for t, _p in self.audit_rows()))
        # release requires approver/dispatcher; viewer forbidden
        st, resp = self.call("POST", "/v1/nodes/node-a/release", {}, control=self.viewer)
        self.assertEqual(st, 403, resp)
        st, resp = self.call("POST", "/v1/nodes/node-a/release", {}, control=self.approver)
        self.assertEqual(st, 200, resp)
        self.assertTrue(resp["released"])
        self.assertTrue(any(t == "guard.released" for t, _p in self.audit_rows()))
        # after release the pending task is claimable again
        task_id, fence = self.claim_one("node-a")
        self.assertTrue(task_id)

    def test_agent_release_unknown_agent_404(self):
        st, resp = self.call("POST", "/v1/agents/ghost-agent/release", {}, control=self.approver)
        self.assertEqual(st, 404, resp)

    def test_fresh_node_not_quarantined(self):
        s1 = step("s1", "node-a", "agent-one")
        wf = self.create_wf(spec([s1]))
        self.create_run(wf["workflow_id"], idem="run-fresh-0001")
        self.advance()
        now = now_iso()
        with self.store.lock:
            self.store.conn.execute(
                "UPDATE agents SET status_observed_at=? WHERE node_id='node-a'", (now,))
            self.store.conn.commit()
        self.assertNotIn("node-a", self.store.guard_scan_pending_nodes())

    def test_guard_events_endpoint_and_count(self):
        run_id, task1, fence1 = self.setup_running()
        st, _r = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2",
                                        "kind": "chat", "body": f"bad {SECRET}"})
        self.assertEqual(st, 400)
        st, resp = self.call("GET", f"/v1/guard/events?run_id={run_id}&limit=10", control=self.viewer)
        self.assertEqual(st, 200, resp)
        self.assertEqual(len(resp["items"]), 1)
        self.assertEqual(resp["items"][0]["rule"], "sensitive_pattern")
        self.assertNotIn(SECRET, json.dumps(resp))
        self.assertEqual(self.run_view(run_id)["guard_events"], 1)
        # node token cannot read guard events
        st, resp = self.call("GET", "/v1/guard/events", node=self.nodes["node-a"])
        self.assertEqual(st, 401, resp)


class TestLegacyUnchanged(GuardCase):
    def test_plain_workflow_still_succeeds(self):
        run_id, task1, fence1 = self.setup_running()
        self.drive_done(task1, "node-a", fence1, summary="plain summary")
        self.advance()
        task2, fence2 = self.drive_running("node-b")
        self.drive_done(task2, "node-b", fence2, summary="plain summary 2")
        self.advance()
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")
        self.assertEqual(self.guard_events(run_id), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
