"""Stage-B workflow orchestration tests.

Drives tasks the way a node would (claim -> running -> checkpoint ->
done/failed) against an in-memory store/server, advancing the DAG by
calling store.advance_workflow_runs() directly (the 1s daemon thread
runs only under app.main()).
"""
from __future__ import annotations

import json
import sys
import threading
import unittest
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_fleet.app import create_server  # noqa: E402
from agent_fleet.store import card_hash  # noqa: E402


def make_card(agent_id, node_id, caps=("research",)):
    card = {
        "agent_id": agent_id, "node_id": node_id, "mode": "dedicated",
        "capabilities": list(caps), "memory_scope": "node-local",
        "status": "online", "version": "card-v1",
        "updated_at": "2026-01-01T00:00:00Z", "display_name": agent_id,
    }
    card["card_hash"] = card_hash(card)
    return card


def step(step_id, node_id, agent_id, prompt="do {{run.input.text}}", deps=(), **kw):
    st = {
        "step_id": step_id, "name": step_id, "mode": "dedicated",
        "target": {"node_id": node_id, "agent_id": agent_id, "required_capabilities": ["research"]},
        "input": {"prompt": prompt}, "acceptance": ["returns summary"],
        "budget": {"time_limit_seconds": 120, "token_limit": 1000},
        "permission_scope": ["tasks.create", "tasks.read"],
        "depends_on": list(deps),
    }
    st.update(kw)
    return st


def spec(steps, **kw):
    out = {"name": "WF", "time_limit_seconds": 600, "steps": steps}
    out.update(kw)
    return out


class WorkflowCase(unittest.TestCase):
    def setUp(self):
        self.server = create_server(host="127.0.0.1", port=0, db_path=":memory:", lease_seconds=300)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.control = self.server.dev_tokens["control"]
        self.store = self.server.store_obj
        self.nodes = {}
        for nid, aid in (("node-a", "agent-one"), ("node-b", "agent-two"),
                         ("node-c", "agent-three"), ("node-d", "agent-four")):
            st, body = self.call("POST", "/v1/agents", make_card(aid, nid), control=self.control)
            self.assertEqual(st, 201, body)
            self.nodes[nid] = self.server.register_dev_node(nid)
        self.viewer = self.server.register_dev_control(["viewer"])
        self.guest = self.server.register_dev_control(["auditor"])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.store.close()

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

    # --- workflow helpers ---
    def create_wf(self, body):
        st, resp = self.call("POST", "/v1/workflows", body, control=self.control)
        self.assertEqual(st, 201, resp)
        return resp

    def create_run(self, wf_id, idem="run-idem-0001", inp=None):
        st, resp = self.call("POST", f"/v1/workflows/{wf_id}/runs",
                             {"idempotency_key": idem, "input": inp or {"text": "hello"}},
                             control=self.control)
        self.assertEqual(st, 201, resp)
        return resp

    def advance(self):
        self.store.advance_workflow_runs()

    def run_view(self, run_id):
        st, resp = self.call("GET", f"/v1/workflow-runs/{run_id}", control=self.control)
        self.assertEqual(st, 200, resp)
        return resp

    def step_view(self, run_id, step_id):
        for s in self.run_view(run_id)["steps"]:
            if s["step_id"] == step_id:
                return s
        self.fail(f"step {step_id} missing")

    def drive_done(self, task_id, node_id, result_ref, summary="done-summary", decision=None):
        """Fake node: claim+running+checkpoint+done for one task."""
        nv = self.nodes[node_id]
        st, body = self.call("POST", "/v1/node/tasks/claim",
                             {"node_id": node_id, "capabilities": ["research"], "max_tasks": 10},
                             node=nv)
        self.assertEqual(st, 200, body)
        claimed = [t for t in body["tasks"] if t["task_id"] == task_id]
        self.assertTrue(claimed, f"task {task_id} not claimable by {node_id}: {body}")
        fence = claimed[0]["lease"]["fencing_token"]
        st, body = self.call("POST", f"/v1/tasks/{task_id}/running", {"fencing_token": fence}, node=nv)
        self.assertEqual(st, 200, body)
        st, body = self.call("POST", f"/v1/tasks/{task_id}/checkpoints",
                             {"checkpoint_id": "cp-1", "sequence": 1, "fencing_token": fence,
                              "summary": summary}, node=nv)
        self.assertEqual(st, 200, body)
        body_req = {"fencing_token": fence, "result_ref": result_ref}
        if decision is not None:
            body_req["decision"] = decision
        st, body = self.call("POST", f"/v1/tasks/{task_id}/result", body_req, node=nv)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["state"], "done")
        return body

    def drive_failed(self, task_id, node_id, code="node_error"):
        nv = self.nodes[node_id]
        st, body = self.call("POST", "/v1/node/tasks/claim",
                             {"node_id": node_id, "capabilities": ["research"], "max_tasks": 10},
                             node=nv)
        self.assertEqual(st, 200, body)
        claimed = [t for t in body["tasks"] if t["task_id"] == task_id]
        self.assertTrue(claimed, f"task {task_id} not claimable by {node_id}")
        fence = claimed[0]["lease"]["fencing_token"]
        st, body = self.call("POST", f"/v1/tasks/{task_id}/running", {"fencing_token": fence}, node=nv)
        self.assertEqual(st, 200, body)
        st, body = self.call("POST", f"/v1/tasks/{task_id}/failed",
                             {"fencing_token": fence,
                              "error": {"code": code, "message": "boom", "retryable": True}},
                             node=nv)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["state"], "failed")
        return body

    def audit_rows(self):
        with self.store.lock:
            rows = self.store.conn.execute(
                "SELECT type, payload FROM audit ORDER BY seq").fetchall()
        return [(r["type"], json.loads(r["payload"] or "{}")) for r in rows]


class TestWorkflowValidation(WorkflowCase):
    def test_cycle_rejected(self):
        body = spec([step("s1", "node-a", "agent-one", deps=["s2"]),
                     step("s2", "node-b", "agent-two", deps=["s1"])])
        st, resp = self.call("POST", "/v1/workflows", body, control=self.control)
        self.assertEqual(st, 400, resp)

    def test_self_dependency_rejected(self):
        st, resp = self.call("POST", "/v1/workflows",
                             spec([step("s1", "node-a", "agent-one", deps=["s1"])]),
                             control=self.control)
        self.assertEqual(st, 400, resp)

    def test_unknown_dependency_rejected(self):
        st, resp = self.call("POST", "/v1/workflows",
                             spec([step("s1", "node-a", "agent-one", deps=["ghost"])]),
                             control=self.control)
        self.assertEqual(st, 400, resp)

    def test_unknown_template_rejected(self):
        bad_prompts = [
            "x {{steps.ghost.result_ref}} y",      # unknown step
            "x {{steps.s1.body}} y",               # unknown field
            "x {{run.prompt}} y",                  # only run.input.* allowed
            "x {{node.token}} y",                  # entirely different namespace
        ]
        for prompt in bad_prompts:
            st, resp = self.call("POST", "/v1/workflows",
                                 spec([step("s1", "node-a", "agent-one", prompt=prompt)]),
                                 control=self.control)
            self.assertEqual(st, 400, f"{prompt!r} -> {resp}")

    def test_invalid_join_on_failure_retries_rejected(self):
        for kw in ({"join": "majority"}, {"on_failure": "explode"}, {"max_retries": 4},
                   {"max_retries": -1}):
            st, resp = self.call("POST", "/v1/workflows",
                                 spec([step("s1", "node-a", "agent-one", **kw)]),
                                 control=self.control)
            self.assertEqual(st, 400, f"{kw} -> {resp}")

    def test_dedicated_without_target_rejected(self):
        s = step("s1", "node-a", "agent-one")
        s["target"] = {"node_id": "node-a"}  # dedicated requires agent_id too
        st, resp = self.call("POST", "/v1/workflows", spec([s]), control=self.control)
        self.assertEqual(st, 400, resp)

    def test_too_many_steps_and_missing_run_limit(self):
        many = [step(f"s{i}", "node-a", "agent-one") for i in range(51)]
        st, resp = self.call("POST", "/v1/workflows", spec(many), control=self.control)
        self.assertEqual(st, 400, resp)
        no_limit = spec([step("s1", "node-a", "agent-one")])
        del no_limit["time_limit_seconds"]
        st, resp = self.call("POST", "/v1/workflows", no_limit, control=self.control)
        self.assertEqual(st, 400, resp)

    def test_step_budget_exceeds_run_limit_rejected(self):
        s = step("s1", "node-a", "agent-one")
        s["budget"] = {"time_limit_seconds": 99999}
        st, resp = self.call("POST", "/v1/workflows", spec([s]), control=self.control)
        self.assertEqual(st, 400, resp)

    def test_unknown_permission_rejected(self):
        s = step("s1", "node-a", "agent-one", permission_scope=["nope.unknown"])
        st, resp = self.call("POST", "/v1/workflows", spec([s]), control=self.control)
        self.assertEqual(st, 400, resp)
        self.assertEqual(resp["code"], "unknown_permission")

    def test_create_and_read_workflow(self):
        wf = self.create_wf(spec([step("s1", "node-a", "agent-one")]))
        self.assertEqual(wf["version"], 1)
        st, got = self.call("GET", f"/v1/workflows/{wf['workflow_id']}", control=self.viewer)
        self.assertEqual(st, 200, got)
        self.assertEqual(got["spec"]["steps"][0]["step_id"], "s1")
        st, listing = self.call("GET", "/v1/workflows", control=self.viewer)
        self.assertEqual(st, 200)
        self.assertTrue(any(w["workflow_id"] == wf["workflow_id"] for w in listing["items"]))

    def test_roles_enforced(self):
        # viewer may read but not create/run
        st, _ = self.call("POST", "/v1/workflows",
                          spec([step("s1", "node-a", "agent-one")]), control=self.viewer)
        self.assertEqual(st, 403)
        wf = self.create_wf(spec([step("s1", "node-a", "agent-one")]))
        st, _ = self.call("POST", f"/v1/workflows/{wf['workflow_id']}/runs",
                          {"idempotency_key": "run-idem-9001", "input": {}}, control=self.viewer)
        self.assertEqual(st, 403)
        run = self.create_run(wf["workflow_id"])
        st, _ = self.call("POST", f"/v1/workflow-runs/{run['run_id']}/cancel", {},
                          control=self.viewer)
        self.assertEqual(st, 403)
        # auditor cannot create either
        st, _ = self.call("POST", "/v1/workflows",
                          spec([step("s1", "node-a", "agent-one")]), control=self.guest)
        self.assertEqual(st, 403)

    def test_external_task_workflow_field_rejected(self):
        req = {
            "idempotency_key": "ext-wf-field-01", "mode": "generic",
            "target": {"required_capabilities": ["research"]},
            "input": {"prompt": "x"}, "acceptance": ["ok"],
            "budget": {"time_limit_seconds": 60},
            "permission_scope": ["tasks.create"],
            "workflow": {"run_id": "run-x", "step_id": "s1", "attempt": 1},
        }
        st, resp = self.call("POST", "/v1/tasks", req, control=self.control)
        self.assertEqual(st, 400, resp)


class TestWorkflowExecution(WorkflowCase):
    def test_serial_three_steps_succeeds(self):
        wf = self.create_wf(spec([
            step("s1", "node-a", "agent-one"),
            step("s2", "node-b", "agent-two", prompt="next {{steps.s1.result_ref}}", deps=["s1"]),
            step("s3", "node-c", "agent-three", prompt="end {{steps.s2.summary}}", deps=["s2"]),
        ]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        s1 = self.step_view(run_id, "s1")
        self.assertEqual(s1["state"], "running")
        self.assertIsNotNone(s1["task_id"])
        task1 = self.store.get_task(s1["task_id"])
        self.assertEqual(task1["workflow"], {"run_id": run_id, "step_id": "s1", "attempt": 1})
        # run.input template expanded
        self.assertIn("hello", task1["input"]["prompt"])
        self.drive_done(s1["task_id"], "node-a", "cred://node-a/results/r1", summary="first done")
        self.advance()
        s2 = self.step_view(run_id, "s2")
        self.assertEqual(s2["state"], "running")
        task2 = self.store.get_task(s2["task_id"])
        self.assertIn("cred://node-a/results/r1", task2["input"]["prompt"])
        self.drive_done(s2["task_id"], "node-b", "cred://node-b/results/r2", summary="second done")
        self.advance()
        s3 = self.step_view(run_id, "s3")
        self.assertEqual(s3["state"], "running")
        task3 = self.store.get_task(s3["task_id"])
        self.assertIn("second done", task3["input"]["prompt"])
        self.drive_done(s3["task_id"], "node-c", "cred://node-c/results/r3")
        self.advance()
        final = self.run_view(run_id)
        self.assertEqual(final["state"], "succeeded")
        self.assertTrue(all(s["state"] == "succeeded" for s in final["steps"]))

    def test_parallel_fanout_all_join(self):
        wf = self.create_wf(spec([
            step("a", "node-a", "agent-one"),
            step("b", "node-b", "agent-two"),
            step("c", "node-c", "agent-three", prompt="join {{steps.a.result_ref}} {{steps.b.result_ref}}",
                 deps=["a", "b"], join="all"),
        ]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        a, b = self.step_view(run_id, "a"), self.step_view(run_id, "b")
        self.assertEqual((a["state"], b["state"]), ("running", "running"))
        self.assertIsNone(self.step_view(run_id, "c")["task_id"])
        self.drive_done(a["task_id"], "node-a", "cred://node-a/results/ra")
        self.advance()
        # all-join: downstream still waits for b
        self.assertIsNone(self.step_view(run_id, "c")["task_id"])
        self.drive_done(b["task_id"], "node-b", "cred://node-b/results/rb")
        self.advance()
        c = self.step_view(run_id, "c")
        self.assertEqual(c["state"], "running")
        task_c = self.store.get_task(c["task_id"])
        self.assertIn("cred://node-a/results/ra", task_c["input"]["prompt"])
        self.assertIn("cred://node-b/results/rb", task_c["input"]["prompt"])
        self.drive_done(c["task_id"], "node-c", "cred://node-c/results/rc")
        self.advance()
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")

    def test_any_join_runs_after_one_success(self):
        wf = self.create_wf(spec([
            step("a", "node-a", "agent-one"),
            step("b", "node-b", "agent-two", on_failure="continue"),
            step("c", "node-c", "agent-three", prompt="any", deps=["a", "b"], join="any"),
        ]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        a, b = self.step_view(run_id, "a"), self.step_view(run_id, "b")
        self.drive_failed(b["task_id"], "node-b")
        self.advance()
        # b failed with continue; c still waiting for a (any not satisfied yet)
        self.assertEqual(self.step_view(run_id, "b")["state"], "failed")
        self.assertIsNone(self.step_view(run_id, "c")["task_id"])
        self.drive_done(a["task_id"], "node-a", "cred://node-a/results/ra")
        self.advance()
        c = self.step_view(run_id, "c")
        self.assertEqual(c["state"], "running")
        self.drive_done(c["task_id"], "node-c", "cred://node-c/results/rc")
        self.advance()
        # continue-failure does not fail the run; c succeeded via any-join
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")

    def test_retry_then_success(self):
        wf = self.create_wf(spec([
            step("s1", "node-a", "agent-one", max_retries=1),
            step("s2", "node-b", "agent-two", deps=["s1"]),
        ]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        s1 = self.step_view(run_id, "s1")
        first_task = s1["task_id"]
        self.drive_failed(first_task, "node-a")
        self.advance()
        s1 = self.step_view(run_id, "s1")
        self.assertEqual(s1["state"], "running")
        self.assertEqual(s1["attempt"], 2)
        self.assertNotEqual(s1["task_id"], first_task)
        task2 = self.store.get_task(s1["task_id"])
        self.assertEqual(task2["workflow"]["attempt"], 2)
        self.assertEqual(task2["idempotency_key"], f"wf:{run_id}:s1:2")
        self.drive_done(s1["task_id"], "node-a", "cred://node-a/results/retry-ok")
        self.advance()
        s2 = self.step_view(run_id, "s2")
        self.assertEqual(s2["state"], "running")
        self.drive_done(s2["task_id"], "node-b", "cred://node-b/results/r2")
        self.advance()
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")

    def test_failure_without_retry_fails_run(self):
        wf = self.create_wf(spec([
            step("s1", "node-a", "agent-one"),
            step("s2", "node-b", "agent-two", deps=["s1"]),
        ]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        s1 = self.step_view(run_id, "s1")
        self.drive_failed(s1["task_id"], "node-a")
        self.advance()
        final = self.run_view(run_id)
        self.assertEqual(final["state"], "failed")
        self.assertEqual(self.step_view(run_id, "s1")["state"], "failed")
        self.assertEqual(self.step_view(run_id, "s2")["state"], "skipped")
        self.assertIsNone(self.step_view(run_id, "s2")["task_id"])

    def test_cancel_running_run(self):
        wf = self.create_wf(spec([
            step("s1", "node-a", "agent-one"),
            step("s2", "node-b", "agent-two", deps=["s1"]),
        ]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        s1 = self.step_view(run_id, "s1")
        task_id = s1["task_id"]
        # node claims so an ack path exists
        nv = self.nodes["node-a"]
        st, body = self.call("POST", "/v1/node/tasks/claim",
                             {"node_id": "node-a", "capabilities": ["research"], "max_tasks": 1},
                             node=nv)
        self.assertEqual(st, 200, body)
        fence = body["tasks"][0]["lease"]["fencing_token"]
        st, resp = self.call("POST", f"/v1/workflow-runs/{run_id}/cancel", {}, control=self.control)
        self.assertEqual(st, 202, resp)
        self.assertEqual(resp["state"], "cancelling")
        # run must NOT be faked cancelled before node ack
        self.assertEqual(self.run_view(run_id)["state"], "cancelling")
        task = self.store.get_task(task_id)
        self.assertEqual(task["state"], "cancelling")
        st, body = self.call("POST", f"/v1/tasks/{task_id}/cancellation-ack",
                             {"fencing_token": fence, "outcome": "stopped"}, node=nv)
        self.assertEqual(st, 200, body)
        self.advance()
        final = self.run_view(run_id)
        self.assertEqual(final["state"], "cancelled")
        self.assertEqual(self.step_view(run_id, "s2")["state"], "cancelled")

    def test_run_timeout(self):
        s = step("s1", "node-a", "agent-one")
        s["budget"] = {"time_limit_seconds": 30, "token_limit": 1000}
        wf = self.create_wf(spec([s], time_limit_seconds=60))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        # Force the deadline into the past, then tick.
        past = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
        with self.store.lock:
            self.store.conn.execute("UPDATE workflow_runs SET deadline_at=? WHERE run_id=?",
                                    (past, run_id))
            self.store.conn.commit()
        self.advance()
        final = self.run_view(run_id)
        self.assertEqual(final["state"], "failed")
        self.assertEqual(final["error"], {"code": "run_timeout"})


class TestWorkflowIdempotencyAndAudit(WorkflowCase):
    def test_run_idempotent_replay_and_conflict(self):
        wf = self.create_wf(spec([step("s1", "node-a", "agent-one")]))
        r1 = self.create_run(wf["workflow_id"], idem="run-idem-7777", inp={"text": "one"})
        st, r2 = self.call("POST", f"/v1/workflows/{wf['workflow_id']}/runs",
                           {"idempotency_key": "run-idem-7777", "input": {"text": "one"}},
                           control=self.control)
        self.assertEqual(st, 200, r2)
        self.assertEqual(r2["run_id"], r1["run_id"])
        st, r3 = self.call("POST", f"/v1/workflows/{wf['workflow_id']}/runs",
                           {"idempotency_key": "run-idem-7777", "input": {"text": "two"}},
                           control=self.control)
        self.assertEqual(st, 409, r3)
        self.assertEqual(r3["code"], "idempotency_conflict")

    def test_dedicated_step_cross_node_takeover_rejected(self):
        wf = self.create_wf(spec([step("s1", "node-a", "agent-one")]))
        run = self.create_run(wf["workflow_id"])
        self.advance()
        s1 = self.step_view(run["run_id"], "s1")
        task_id = s1["task_id"]
        # node-b tries to claim a dedicated node-a task: gets nothing
        st, body = self.call("POST", "/v1/node/tasks/claim",
                             {"node_id": "node-b", "capabilities": ["research"], "max_tasks": 10},
                             node=self.nodes["node-b"])
        self.assertEqual(st, 200, body)
        self.assertNotIn(task_id, [t["task_id"] for t in body["tasks"]])
        # takeover of the dedicated task to another node -> 409
        self.drive_failed(task_id, "node-a") if False else None
        st, tq = self.call("POST", f"/v1/tasks/{task_id}/takeover-requests",
                           {"idempotency_key": "tko-wf-0001", "reason": "node down",
                            "target_node_id": "node-b"}, control=self.control)
        self.assertEqual(st, 202, tq)
        st, resp = self.call("POST",
                             f"/v1/tasks/{task_id}/takeover-requests/{tq['request_id']}/decision",
                             {"decision": "approve", "reason": "go"},
                             control=self.server.register_dev_control(["takeover-approver"]))
        self.assertEqual(st, 409, resp)
        self.assertEqual(resp["code"], "dedicated_cross_node_forbidden")

    def test_audit_events_present_and_prompt_free(self):
        wf = self.create_wf(spec([step("s1", "node-a", "agent-one", prompt="SECRET-TEXT do it")]))
        run = self.create_run(wf["workflow_id"], inp={"text": "SECRET-TEXT"})
        run_id = run["run_id"]
        self.advance()
        s1 = self.step_view(run_id, "s1")
        self.drive_done(s1["task_id"], "node-a", "cred://node-a/results/r1")
        self.advance()
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")
        rows = self.audit_rows()
        types = [t for t, _ in rows]
        for expected in ("workflow.created", "workflow_run.started", "workflow_step.ready",
                         "workflow_step.task_created", "workflow_step.succeeded",
                         "workflow_run.succeeded"):
            self.assertIn(expected, types)
        # task's own audit chain still exists
        for expected in ("task.created", "task.claimed", "task.running",
                         "task.checkpointed", "task.done"):
            self.assertIn(expected, types)
        blob = json.dumps(rows, ensure_ascii=False)
        self.assertNotIn("SECRET-TEXT", blob)

    def test_run_detail_shape_and_sensitivity(self):
        wf = self.create_wf(spec([step("s1", "node-a", "agent-one")]))
        run = self.create_run(wf["workflow_id"])
        detail = self.run_view(run["run_id"])
        for key in ("run_id", "workflow_id", "workflow_version", "state", "steps",
                    "created_at", "updated_at", "deadline_at"):
            self.assertIn(key, detail)
        s = detail["steps"][0]
        for key in ("step_id", "state", "attempt", "task_id", "result_ref", "summary"):
            self.assertIn(key, s)
        self.assertNotIn("actor_token", json.dumps(detail))


class TestWorkflowRunHistory(WorkflowCase):
    """GET /v1/workflow-runs summaries: newest-first order, workflow_id
    filter, limit validation, step rollup shape, prompt-free payload."""

    def list_runs(self, qs="", control=None):
        return self.call("GET", f"/v1/workflow-runs{qs}", control=control or self.control)

    def test_list_empty_history_and_unknown_workflow(self):
        st, resp = self.list_runs()
        self.assertEqual(st, 200, resp)
        self.assertEqual(resp, {"items": []})
        # Unknown workflow_id -> empty list, deliberately no 404.
        st, resp = self.list_runs("?workflow_id=wf-does-not-exist")
        self.assertEqual(st, 200, resp)
        self.assertEqual(resp["items"], [])

    def test_list_newest_first_filter_and_step_summary(self):
        wf1 = self.create_wf(spec([
            step("s1", "node-a", "agent-one"),
            step("s2", "node-b", "agent-two", prompt="next", deps=["s1"]),
        ]))
        wf2 = self.create_wf(spec([step("only", "node-c", "agent-three")]))
        r1 = self.create_run(wf1["workflow_id"], idem="hist-idem-0001")
        r2 = self.create_run(wf1["workflow_id"], idem="hist-idem-0002")
        # Drive r1's first step so the summary carries a task_id/attempt.
        self.advance()
        s1 = self.step_view(r1["run_id"], "s1")
        self.assertEqual(s1["state"], "running")
        r3 = self.create_run(wf2["workflow_id"], idem="hist-idem-0003")
        st, resp = self.list_runs()
        self.assertEqual(st, 200, resp)
        ids = [i["run_id"] for i in resp["items"]]
        self.assertEqual(ids, [r3["run_id"], r2["run_id"], r1["run_id"]])
        # Filter to one workflow.
        st, resp = self.list_runs(f"?workflow_id={wf1['workflow_id']}")
        self.assertEqual([i["run_id"] for i in resp["items"]],
                         [r2["run_id"], r1["run_id"]])
        by_id = {i["run_id"]: i for i in resp["items"]}
        summ = by_id[r1["run_id"]]
        for key in ("run_id", "workflow_id", "workflow_version", "state",
                    "error", "created_at", "updated_at", "steps"):
            self.assertIn(key, summ)
        self.assertEqual(summ["workflow_id"], wf1["workflow_id"])
        self.assertIsNone(summ["error"])
        s1s = [s for s in summ["steps"] if s["step_id"] == "s1"][0]
        self.assertEqual(set(s1s), {"step_id", "state", "attempt", "task_id",
                                    "decision", "skip_reason", "visits"})
        self.assertEqual(s1s["state"], "running")
        self.assertEqual(s1s["attempt"], 1)
        self.assertEqual(s1s["task_id"], s1["task_id"])
        # No run input / prompt bodies in summaries.
        self.assertNotIn("input", summ)
        self.assertNotIn("hello", json.dumps(resp))

    def test_list_limit_validation_and_store_guard(self):
        wf = self.create_wf(spec([step("s1", "node-a", "agent-one")]))
        for i in range(3):
            self.create_run(wf["workflow_id"], idem=f"hist-limit-{i:04d}")
        st, resp = self.list_runs(f"?workflow_id={wf['workflow_id']}&limit=2")
        self.assertEqual(st, 200, resp)
        self.assertEqual(len(resp["items"]), 2)
        for bad in ("0", "201", "-1", "abc", "1.5"):
            st, resp = self.list_runs(f"?limit={bad}")
            self.assertEqual(st, 400, (bad, resp))
            self.assertEqual(resp["code"], "invalid_request")
        # Store-level guard: bool / non-int / out-of-range all rejected.
        for bad in (0, 201, -1, True, "50", None, 2.5):
            with self.assertRaises(Exception) as cm:
                self.store.list_workflow_runs(limit=bad)
            self.assertEqual(cm.exception.status, 400)
        # Default limit 50 covers all three.
        self.assertEqual(len(self.store.list_workflow_runs()["items"]), 3)

    def test_list_roles_and_detail_route_unaffected(self):
        wf = self.create_wf(spec([step("s1", "node-a", "agent-one")]))
        run = self.create_run(wf["workflow_id"])
        # viewer/auditor may read history (same roles as GET run detail).
        for tok in (self.viewer, self.guest):
            st, resp = self.list_runs(control=tok)
            self.assertEqual(st, 200, resp)
            self.assertEqual([i["run_id"] for i in resp["items"]], [run["run_id"]])
        # No token at all -> 401.
        st, _ = self.call("GET", "/v1/workflow-runs")
        self.assertEqual(st, 401)
        # The {id} detail route still wins for a real run id...
        detail = self.run_view(run["run_id"])
        self.assertIn("deadline_at", detail)
        # ...and an unknown id still 404s there (not swallowed by the list).
        st, resp = self.call("GET", "/v1/workflow-runs/run-nope", control=self.control)
        self.assertEqual(st, 404, resp)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestWorkflowDynamicDecision(WorkflowCase):
    """ADR-0010：decision/branches/default_goto/max_iterations。"""

    def branch_wf(self, first_kw=None, **spec_kw):
        first_kw = first_kw or {}
        s1 = step("s1", "node-a", "agent-one",
                  decision={"key": "route", "allowed": ["approve", "reject"]},
                  branches=[{"when": {"decision": "approve"}, "goto": "s2"},
                            {"when": {"decision": "reject"}, "goto": "s3"}],
                  default_goto="__end__", **first_kw)
        s2 = step("s2", "node-b", "agent-two", prompt="approved path", deps=["s1"])
        s3 = step("s3", "node-c", "agent-three", prompt="rejected path", deps=["s1"])
        return self.create_wf(spec([s1, s2, s3], **spec_kw))

    def test_decision_approve_runs_only_s2_and_skips_s3(self):
        wf = self.branch_wf()
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        # 分支目标初始未选中、visits=0、新字段齐全
        for sid in ("s2", "s3"):
            v = self.step_view(run_id, sid)
            self.assertEqual(v["decision"], None)
            self.assertEqual(v["skip_reason"], None)
            self.assertEqual(v["visits"], 0)
            self.assertFalse(v["selected"])
        self.advance()
        s1 = self.step_view(run_id, "s1")
        task = self.store.get_task(s1["task_id"])
        # _fleet_decision 写入 task input，不进入 prompt 渲染（prompt 无注入残留）
        self.assertEqual(task["input"]["_fleet_decision"],
                         {"key": "route", "allowed": ["approve", "reject"]})
        self.drive_done(s1["task_id"], "node-a", "cred://node-a/results/r1",
                        summary="ok", decision="approve")
        self.advance()
        s2 = self.step_view(run_id, "s2")
        self.assertEqual(s2["state"], "running")
        self.assertTrue(s2["selected"])
        s1v = self.step_view(run_id, "s1")
        self.assertEqual(s1v["decision"], "approve")
        s3 = self.step_view(run_id, "s3")
        self.assertEqual(s3["state"], "skipped")
        self.assertEqual(s3["skip_reason"], "branch_not_taken")
        self.drive_done(s2["task_id"], "node-b", "cred://node-b/results/r2")
        self.advance()
        final = self.run_view(run_id)
        # branch_not_taken skipped 不导致 run 失败
        self.assertEqual(final["state"], "succeeded", final)
        rows = self.audit_rows()
        dec_rows = [p for t, p in rows if t == "workflow_step.decision"]
        self.assertEqual(len(dec_rows), 1)
        self.assertEqual(dec_rows[0]["run_id"], run_id)
        self.assertEqual(dec_rows[0]["step_id"], "s1")
        self.assertEqual(dec_rows[0]["decision"], "approve")
        self.assertEqual(dec_rows[0]["goto"], "s2")

    def test_summary_fallback_and_default_end(self):
        # 无 decision 上报时走 summary_contains 兜底；再无匹配走 default_goto=__end__
        s1 = step("s1", "node-a", "agent-one",
                  decision={"allowed": ["approve"]},
                  branches=[{"when": {"summary_contains": "通过"}, "goto": "s2"}],
                  default_goto="__end__")
        s2 = step("s2", "node-b", "agent-two", prompt="pass", deps=["s1"])
        wf = self.create_wf(spec([s1, s2]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        s1v = self.step_view(run_id, "s1")
        self.drive_done(s1v["task_id"], "node-a", "cred://node-a/results/r1",
                        summary="审核通过了")
        self.advance()
        self.assertEqual(self.step_view(run_id, "s2")["state"], "running")
        self.assertIsNone(self.step_view(run_id, "s1")["decision"])
        self.drive_done(self.step_view(run_id, "s2")["task_id"], "node-b", "cred://node-b/results/r2")
        self.advance()
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")

    def test_default_goto_end_skips_rest_and_succeeds(self):
        s1 = step("s1", "node-a", "agent-one",
                  decision={"allowed": ["approve"]},
                  branches=[{"when": {"decision": "approve"}, "goto": "s2"}],
                  default_goto="__end__")
        s2 = step("s2", "node-b", "agent-two", prompt="x", deps=["s1"])
        wf = self.create_wf(spec([s1, s2]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        s1v = self.step_view(run_id, "s1")
        self.drive_done(s1v["task_id"], "node-a", "cred://node-a/results/r1", summary="nope")
        self.advance()
        s2v = self.step_view(run_id, "s2")
        self.assertEqual(s2v["state"], "skipped")
        self.assertEqual(s2v["skip_reason"], "branch_not_taken")
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")

    def test_branch_fail_fails_run(self):
        s1 = step("s1", "node-a", "agent-one",
                  decision={"allowed": ["approve", "reject"]},
                  branches=[{"when": {"decision": "reject"}, "goto": "__fail__"}],
                  default_goto="__end__")
        wf = self.create_wf(spec([s1]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        s1v = self.step_view(run_id, "s1")
        self.drive_done(s1v["task_id"], "node-a", "cred://node-a/results/r1",
                        summary="bad", decision="reject")
        self.advance()
        final = self.run_view(run_id)
        self.assertEqual(final["state"], "failed")
        self.assertEqual(final["error"]["code"], "branch_fail")

    def test_back_edge_loop_limit_exceeded(self):
        # s2 成功后回边到 s1；决定永远 approve -> 第 2 次回边超 max_iterations=1
        s1 = step("s1", "node-a", "agent-one",
                  decision={"allowed": ["approve"]},
                  branches=[{"when": {"decision": "approve"}, "goto": "s2"}],
                  default_goto="__end__")
        s2 = step("s2", "node-b", "agent-two", prompt="loop", deps=["s1"],
                  decision={"allowed": ["again"]},
                  branches=[{"when": {"decision": "again"}, "goto": "s1"}],
                  default_goto="__end__")
        wf = self.create_wf(spec([s1, s2], max_iterations=1))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        s1v = self.step_view(run_id, "s1")
        self.drive_done(s1v["task_id"], "node-a", "cred://node-a/results/r1",
                        summary="ok", decision="approve")
        self.advance()
        s2v = self.step_view(run_id, "s2")
        self.assertEqual(s2v["state"], "running")
        self.drive_done(s2v["task_id"], "node-b", "cred://node-b/results/r2",
                        summary="loop", decision="again")
        self.advance()
        # 第一次回边：iterations=1，s1 重新 pending 并重跑
        self.assertEqual(self.run_view(run_id)["iterations"], 1)
        s1v = self.step_view(run_id, "s1")
        self.assertEqual(s1v["state"], "running")
        self.assertEqual(s1v["attempt"], 2)
        self.assertEqual(s1v["visits"], 1)
        self.drive_done(s1v["task_id"], "node-a", "cred://node-a/results/r3",
                        summary="ok", decision="approve")
        self.advance()
        s2v = self.step_view(run_id, "s2")
        self.assertEqual(s2v["state"], "running")
        self.drive_done(s2v["task_id"], "node-b", "cred://node-b/results/r4",
                        summary="loop", decision="again")
        self.advance()
        final = self.run_view(run_id)
        self.assertEqual(final["state"], "failed")
        self.assertEqual(final["error"]["code"], "loop_limit_exceeded")

    def test_non_branch_skip_still_fails_run(self):
        # 前驱失败产生的 skipped（非分支）仍让 run 失败：旧语义回归
        wf = self.create_wf(spec([
            step("s1", "node-a", "agent-one"),
            step("s2", "node-b", "agent-two", prompt="n", deps=["s1"]),
        ]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        s1v = self.step_view(run_id, "s1")
        self.drive_failed(s1v["task_id"], "node-a")
        self.advance()
        final = self.run_view(run_id)
        self.assertEqual(final["state"], "failed")
        self.assertEqual(final["error"], {"code": "workflow_run_failed"})

    def test_spec_validation_rejects_bad_branch_fields(self):
        bads = [
            step("s1", "node-a", "agent-one",
                 decision={"allowed": []}),
            step("s1", "node-a", "agent-one",
                 decision={"allowed": ["Approve"]}),
            step("s1", "node-a", "agent-one",
                 decision={"allowed": ["a"] * 9}),
            step("s1", "node-a", "agent-one",
                 branches=[{"when": {"decision": "x"}, "goto": "s1"}]),
            step("s1", "node-a", "agent-one",
                 decision={"allowed": ["a"]},
                 branches=[{"when": {"decision": "b"}, "goto": "s1"}]),
            step("s1", "node-a", "agent-one",
                 branches=[{"when": {"summary_contains": "x", "summary_prefix": "y"}, "goto": "__end__"}]),
            step("s1", "node-a", "agent-one",
                 branches=[{"when": {"expr": "x"}, "goto": "__end__"}]),
            step("s1", "node-a", "agent-one",
                 branches=[{"when": {"summary_contains": ""}, "goto": "__end__"}]),
            step("s1", "node-a", "agent-one",
                 branches=[{"when": {"summary_contains": "x"}, "goto": "ghost"}]),
            step("s1", "node-a", "agent-one", default_goto="ghost"),
        ]
        for bad in bads:
            st, resp = self.call("POST", "/v1/workflows", spec([bad]), control=self.control)
            self.assertEqual(st, 400, (bad, resp))
            self.assertEqual(resp["code"], "invalid_request")
        # 工作流级 max_iterations 越界
        for mi in (0, 11, True, "3"):
            st, resp = self.call("POST", "/v1/workflows",
                                 spec([step("s1", "node-a", "agent-one")], max_iterations=mi),
                                 control=self.control)
            self.assertEqual(st, 400, (mi, resp))

    def test_no_deps_forward_branch_gate_and_single_run(self):
        # Bug 1/2 回归（真实浏览器 wf-819356f7…）：全步无 depends_on，
        # s1 decision approve/reject，branches approve→s2、reject→s3，
        # default_goto=s2。来源未成功前 s2/s3 不得抢跑；选中 s2 后 s3
        # branch_not_taken，s2 只跑一次不被重置。
        s1 = step("s1", "node-a", "agent-one",
                  decision={"key": "route", "allowed": ["approve", "reject"]},
                  branches=[{"when": {"decision": "approve"}, "goto": "s2"},
                            {"when": {"decision": "reject"}, "goto": "s3"}],
                  default_goto="s2")
        s2 = step("s2", "node-b", "agent-two", prompt="approved path")
        s3 = step("s3", "node-c", "agent-three", prompt="rejected path")
        wf = self.create_wf(spec([s1, s2, s3]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        # 抢跑门控：仅 s1 启动，s2/s3 仍 pending 无 task
        self.assertEqual(self.step_view(run_id, "s1")["state"], "running")
        for sid in ("s2", "s3"):
            v = self.step_view(run_id, sid)
            self.assertEqual(v["state"], "pending", v)
            self.assertIsNone(v["task_id"], v)
        s1v = self.step_view(run_id, "s1")
        self.drive_done(s1v["task_id"], "node-a", "cred://node-a/results/r1",
                        summary="ok", decision="approve")
        self.advance()
        s2v = self.step_view(run_id, "s2")
        self.assertEqual(s2v["state"], "running")
        self.assertTrue(s2v["selected"])
        s3v = self.step_view(run_id, "s3")
        self.assertEqual(s3v["state"], "skipped")
        self.assertEqual(s3v["skip_reason"], "branch_not_taken")
        self.drive_done(s2v["task_id"], "node-b", "cred://node-b/results/r2")
        self.advance()
        # Bug 2：前向目标不被重置重跑，s2 attempt 仍 1、iterations 仍 0
        s2v = self.step_view(run_id, "s2")
        self.assertEqual(s2v["state"], "succeeded")
        self.assertEqual(s2v["attempt"], 1)
        self.assertEqual(self.run_view(run_id)["iterations"], 0)
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")
        # 审计：s2 的 task_created 仅一条
        created = [p for t, p in self.audit_rows()
                   if t == "workflow_step.task_created" and p.get("step_id") == "s2"]
        self.assertEqual(len(created), 1, created)

    def test_no_deps_forward_branch_reject_selects_s3(self):
        s1 = step("s1", "node-a", "agent-one",
                  decision={"allowed": ["approve", "reject"]},
                  branches=[{"when": {"decision": "approve"}, "goto": "s2"},
                            {"when": {"decision": "reject"}, "goto": "s3"}],
                  default_goto="s2")
        s2 = step("s2", "node-b", "agent-two", prompt="a")
        s3 = step("s3", "node-c", "agent-three", prompt="b")
        wf = self.create_wf(spec([s1, s2, s3]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        self.assertEqual(self.step_view(run_id, "s2")["state"], "pending")
        self.assertEqual(self.step_view(run_id, "s3")["state"], "pending")
        s1v = self.step_view(run_id, "s1")
        self.drive_done(s1v["task_id"], "node-a", "cred://node-a/results/r1",
                        summary="no", decision="reject")
        self.advance()
        self.assertEqual(self.step_view(run_id, "s3")["state"], "running")
        s2v = self.step_view(run_id, "s2")
        self.assertEqual(s2v["state"], "skipped")
        self.assertEqual(s2v["skip_reason"], "branch_not_taken")
        self.drive_done(self.step_view(run_id, "s3")["task_id"], "node-c",
                        "cred://node-c/results/r3")
        self.advance()
        self.assertEqual(self.run_view(run_id)["state"], "succeeded")

    def test_no_deps_back_edge_target_is_entry_ready(self):
        # 回边目标（来源位置 <= 目标位置）保持入口就绪：无依赖的 s1 是
        # s2 的回边目标，首次仍以入口启动（既有回边断言见
        # test_back_edge_loop_limit_exceeded）。
        s1 = step("s1", "node-a", "agent-one",
                  decision={"allowed": ["approve"]},
                  branches=[{"when": {"decision": "approve"}, "goto": "s2"}],
                  default_goto="__end__")
        s2 = step("s2", "node-b", "agent-two", prompt="loop",
                  decision={"allowed": ["again"]},
                  branches=[{"when": {"decision": "again"}, "goto": "s1"}],
                  default_goto="__end__")
        wf = self.create_wf(spec([s1, s2], max_iterations=1))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        # s1 回边目标首次入口就绪；s2 是 s1 的前向分支目标，未选中不抢跑
        self.assertEqual(self.step_view(run_id, "s1")["state"], "running")
        self.assertEqual(self.step_view(run_id, "s2")["state"], "pending")
        s1v = self.step_view(run_id, "s1")
        self.drive_done(s1v["task_id"], "node-a", "cred://node-a/results/r1",
                        summary="ok", decision="approve")
        self.advance()
        s2v = self.step_view(run_id, "s2")
        self.assertEqual(s2v["state"], "running")
        self.drive_done(s2v["task_id"], "node-b", "cred://node-b/results/r2",
                        summary="loop", decision="again")
        self.advance()
        # 回边仍重置：iterations=1，s1 重跑 attempt=2
        self.assertEqual(self.run_view(run_id)["iterations"], 1)
        s1v = self.step_view(run_id, "s1")
        self.assertEqual(s1v["state"], "running")
        self.assertEqual(s1v["attempt"], 2)

    def test_decision_priority_over_summary(self):
        # decision 规则优先于 summary 规则（即使 summary 规则排在前面）
        s1 = step("s1", "node-a", "agent-one",
                  decision={"allowed": ["approve", "reject"]},
                  branches=[{"when": {"summary_contains": "通过"}, "goto": "s3"},
                            {"when": {"decision": "reject"}, "goto": "s2"}],
                  default_goto="__end__")
        s2 = step("s2", "node-b", "agent-two", prompt="rej", deps=["s1"])
        s3 = step("s3", "node-c", "agent-three", prompt="app", deps=["s1"])
        wf = self.create_wf(spec([s1, s2, s3]))
        run = self.create_run(wf["workflow_id"])
        run_id = run["run_id"]
        self.advance()
        s1v = self.step_view(run_id, "s1")
        self.drive_done(s1v["task_id"], "node-a", "cred://node-a/results/r1",
                        summary="已通过但要驳回", decision="reject")
        self.advance()
        self.assertEqual(self.step_view(run_id, "s2")["state"], "running")
        self.assertEqual(self.step_view(run_id, "s3")["skip_reason"], "branch_not_taken")
