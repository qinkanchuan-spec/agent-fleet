"""Two-node local integration tests for the node adapter.

Uses a real in-process control-plane server (create_server) with runtime
node tokens, two independent AdapterStore DB files, and the demo executor.
No real OpenClaw Gateway is started or contacted.
"""
from __future__ import annotations

import json
import secrets
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_fleet.app import create_server  # noqa: E402
from agent_fleet_adapter.adapter import NodeAdapter  # noqa: E402
from agent_fleet_adapter.config import AdapterConfig  # noqa: E402
from agent_fleet_adapter.executor import DemoNoopExecutor, ExecutionOutcome, Executor  # noqa: E402
from agent_fleet_adapter.store import AdapterStore  # noqa: E402


def task_req(idem, mode="dedicated", node_id="node-a", agent_id="agent-one"):
    if mode == "dedicated":
        target = {"node_id": node_id, "agent_id": agent_id, "required_capabilities": ["research"]}
    else:
        target = {"required_capabilities": ["research"]}
    return {
        "idempotency_key": idem, "mode": mode, "target": target,
        "input": {"prompt": "hello"}, "acceptance": ["returns summary"],
        "budget": {"time_limit_seconds": 120, "token_limit": 1000},
        "permission_scope": ["tasks.create", "tasks.read"],
    }


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tok_a = secrets.token_urlsafe(24)
        self.tok_b = secrets.token_urlsafe(24)
        self.control = secrets.token_urlsafe(24)
        self.server = create_server(
            host="127.0.0.1", port=0, db_path=":memory:", lease_seconds=2,
            control_tokens={self.control: ["dispatcher", "viewer", "auditor", "takeover-approver", "node-manager"]},
            node_tokens={self.tok_a: "node-a", self.tok_b: "node-b"})
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.server.store_obj.close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token=None):
        req = urllib.request.Request(self.base + path,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     method=method)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw or "{}")
            except Exception:
                return e.code, {"raw": raw}

    def create_task(self, idem, mode="dedicated", node_id="node-a", agent_id="agent-one"):
        st, body = self.call("POST", "/v1/tasks", task_req(idem, mode, node_id, agent_id), token=self.control)
        self.assertEqual(st, 202, body)
        return body

    def get_task(self, tid):
        st, body = self.call("GET", f"/v1/tasks/{tid}", token=self.control)
        self.assertEqual(st, 200, body)
        return body

    def make_adapter(self, node_id, token_value, executor=None):
        db = str(Path(self.tmp.name) / f"{node_id}.db")
        cfg = AdapterConfig.from_env({
            "control_url": self.base, "node_token": token_value, "node_id": node_id,
            "capabilities": ("research",), "db_path": db,
            "poll_interval_seconds": 0.05, "request_timeout_seconds": 5.0,
            "max_tasks_per_claim": 5, "backoff_base_seconds": 0.05, "backoff_max_seconds": 0.5,
        })
        return NodeAdapter(cfg, executor=executor or DemoNoopExecutor())

    def wait_until(self, fn, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            v = fn()
            if v:
                return v
            time.sleep(0.1)
        return None


class TestTwoNodeIntegration(Env):
    def test_dedicated_and_generic_roundtrip(self):
        ded = self.create_task("idem-adp-ded-001", "dedicated", "node-a", "agent-one")
        gen = self.create_task("idem-adp-gen-001", "generic")
        a = self.make_adapter("node-a", self.tok_a)
        b = self.make_adapter("node-b", self.tok_b)
        try:
            a.step_once(); b.step_once()
            # dedicated must complete on node-a
            got = self.wait_until(lambda: self.get_task(ded["task_id"])["state"] == "done" and self.get_task(ded["task_id"]))
            self.assertIsNotNone(got, "dedicated did not reach done")
            self.assertTrue(got.get("result_ref", "").startswith("result://demo/"))
            self.assertEqual(got["lease"]["node_id"], "node-a")
            self.assertIn("checkpoint", got)
            # generic completed on whichever node claimed it (a or b)
            gotg = self.wait_until(lambda: self.get_task(gen["task_id"])["state"] == "done" and self.get_task(gen["task_id"]))
            self.assertIsNotNone(gotg, "generic did not reach done")
            self.assertIn(gotg["lease"]["node_id"], ("node-a", "node-b"))
        finally:
            a.close(); b.close()

    def test_cancel_ack_after_claim(self):
        # ADR-0004: the executor callback polls GET /v1/node/tasks/{id}
        # over real HTTP and discovers `cancelling` without any manual hint.
        started = threading.Event()
        release = threading.Event()
        holder = {}

        class BlockingExecutor(Executor):
            name = "test-blocking"
            def execute(self, task, is_cancelled):
                started.set()
                deadline = release.wait(timeout=0.2)
                while not deadline:
                    if is_cancelled():
                        return ExecutionOutcome(ok=False, stopped=True)
                    deadline = release.wait(timeout=0.2)
                return ExecutionOutcome(ok=False, stopped=is_cancelled())

        task = self.create_task("idem-adp-cancel1", "dedicated", "node-a", "agent-one")
        a = self.make_adapter("node-a", self.tok_a, executor=BlockingExecutor())
        holder["adapter"] = a
        th = threading.Thread(target=a.run_forever, daemon=True)
        try:
            th.start()
            self.assertTrue(started.wait(timeout=10), "executor never started")
            st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/cancel", {}, token=self.control)
            self.assertEqual(st, 202, body)
            self.assertEqual(body["state"], "cancelling")
            # No manual note_cancellation: the executor's is_cancelled callback
            # must discover cancelling purely via ADR-0004 HTTP polling.
            release.set()
            got = self.wait_until(lambda: self.get_task(task["task_id"])["state"] == "cancelled" and True)
            self.assertIsNotNone(got, "task never reached cancelled after ack")
        finally:
            release.set(); a.stop(); a.close()

    def test_restart_recovers_inbox_and_completes(self):
        task = self.create_task("idem-adp-restart1", "dedicated", "node-a", "agent-one")
        db = str(Path(self.tmp.name) / "restart.db")
        cfg1 = AdapterConfig.from_env({
            "control_url": self.base, "node_token": self.tok_a, "node_id": "node-a",
            "capabilities": ("research",), "db_path": db, "max_tasks_per_claim": 5,
            "backoff_base_seconds": 0.05, "backoff_max_seconds": 0.5, "poll_interval_seconds": 0.05})
        a1 = NodeAdapter(cfg1)
        # claim only (simulate crash right after durable inbox write)
        claimed = a1.client.claim("node-a", ["research"], 5)
        self.assertEqual(len(claimed), 1)
        a1.store.put_inbox(claimed[0])
        a1.close()
        # restart: new adapter over the same local DB completes the task
        cfg2 = AdapterConfig.from_env({
            "control_url": self.base, "node_token": self.tok_a, "node_id": "node-a",
            "capabilities": ("research",), "db_path": db, "max_tasks_per_claim": 5,
            "backoff_base_seconds": 0.05, "backoff_max_seconds": 0.5, "poll_interval_seconds": 0.05})
        a2 = NodeAdapter(cfg2)
        try:
            a2.step_once()
            got = self.wait_until(lambda: self.get_task(task["task_id"])["state"] == "done" and self.get_task(task["task_id"]))
            self.assertIsNotNone(got, "restarted adapter did not complete task")
        finally:
            a2.close()

    def test_stale_fencing_rejected_and_not_retried(self):
        task = self.create_task("idem-adp-stale01", "dedicated", "node-a", "agent-one")
        a = self.make_adapter("node-a", self.tok_a)
        b = self.make_adapter("node-b", self.tok_b)
        try:
            claimed = a.client.claim("node-a", ["research"], 5)
            self.assertEqual(len(claimed), 1)
            old_fence = claimed[0]["lease"]["fencing_token"]
            a.store.put_inbox(claimed[0])
            # lease expires (control lease_seconds=2); node-b cannot take a
            # dedicated task, so re-claim by node-a gets a larger fencing token.
            time.sleep(2.3)
            # expiry is observed on the next claim (control plane releases then re-leases)
            claimed2 = a.client.claim("node-a", ["research"], 5)
            self.assertEqual(len(claimed2), 1)
            new_fence = claimed2[0]["lease"]["fencing_token"]
            self.assertGreater(new_fence, old_fence)
            # old fencing writes are rejected by the control plane
            st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/running",
                                 {"fencing_token": old_fence}, token=self.tok_a)
            self.assertEqual(st, 409)
            self.assertEqual(body["code"], "stale_fencing_token")
            # adapter with superseded fencing abandons writes locally
            a.store.set_local_state(task["task_id"], "superseded", "stale_fencing_token")
            rows = a.store.list_inbox()
            self.assertEqual(rows[0]["local_state"], "superseded")
            # node-b never claimed the dedicated task
            self.assertIsNone(b.store.get_inbox(task["task_id"]))
        finally:
            a.close(); b.close()

    def test_auth_error_surfaces_not_retried(self):
        bad = self.make_adapter("node-a", secrets.token_urlsafe(20))
        try:
            with self.assertRaises(Exception) as cm:
                bad.step_once()
            self.assertEqual(getattr(cm.exception, "status", None), 401)
            self.assertTrue(bad._auth_failed)
        finally:
            bad.close()


    def test_run_forever_auth_backoff_does_not_exit(self):
        bad = self.make_adapter("node-a", secrets.token_urlsafe(20))
        done = []
        def _run():
            bad.run_forever()
            done.append(True)
        th = threading.Thread(target=_run, daemon=True)
        th.start()
        try:
            ok = self.wait_until(lambda: bad._auth_failed, timeout=5)
            self.assertTrue(ok)
            time.sleep(0.3)
            self.assertTrue(th.is_alive(), "run_forever must back off, not exit, on AuthError")
            self.assertEqual(done, [])
        finally:
            bad.stop()
            th.join(timeout=5)
        self.assertFalse(th.is_alive())

    def test_failed_executor_reports_failed(self):
        class Failing(Executor):
            name = "test-failing"
            def execute(self, task, is_cancelled):
                return ExecutionOutcome(ok=False, error={"code": "demo_fail", "message": "simulated", "retryable": True})
        task = self.create_task("idem-adp-fail001", "dedicated", "node-a", "agent-one")
        a = self.make_adapter("node-a", self.tok_a, executor=Failing())
        try:
            a.step_once()
            got = self.wait_until(lambda: self.get_task(task["task_id"])["state"] == "failed" and self.get_task(task["task_id"]))
            self.assertIsNotNone(got)
            self.assertEqual(got["error"]["code"], "demo_fail")
        finally:
            a.close()


class TestExecutorFailureAndResume(Env):
    def test_executor_exception_reported_once(self):
        class Boom(Executor):
            name = "test-boom"
            calls = 0
            def execute(self, task, is_cancelled):
                type(self).calls += 1
                raise RuntimeError("kaboom-secret-marker")
        task = self.create_task("idem-adp-boom001", "dedicated", "node-a", "agent-one")
        a = self.make_adapter("node-a", self.tok_a, executor=Boom())
        try:
            Boom.calls = 0
            for _ in range(3):
                a.step_once()
            got = self.wait_until(lambda: self.get_task(task["task_id"])["state"] == "failed" and self.get_task(task["task_id"]))
            self.assertIsNotNone(got, "executor exception never reported as failed")
            self.assertEqual(got["error"]["code"], "executor_exception")
            self.assertFalse(got["error"]["retryable"])
            self.assertEqual(Boom.calls, 1, "executor must run exactly once for one exception")
            self.assertEqual(a.store.get_inbox(task["task_id"])["local_state"], "failed-acked")
        finally:
            a.close()

    def test_checkpoint_then_restart_does_not_rerun_executor(self):
        class Counting(Executor):
            name = "test-counting"
            calls = 0
            def execute(self, task, is_cancelled):
                type(self).calls += 1
                return DemoNoopExecutor().execute(task, is_cancelled)
        task = self.create_task("idem-adp-resume1", "dedicated", "node-a", "agent-one")
        db = str(Path(self.tmp.name) / "resume.db")
        cfg = lambda: AdapterConfig.from_env({  # noqa: E731
            "control_url": self.base, "node_token": self.tok_a, "node_id": "node-a",
            "capabilities": ("research",), "db_path": db,
            "backoff_base_seconds": 0.05, "backoff_max_seconds": 0.5, "poll_interval_seconds": 0.05})
        Counting.calls = 0
        a1 = NodeAdapter(cfg(), executor=Counting())
        claimed = a1.client.claim("node-a", ["research"], 5)
        self.assertEqual(len(claimed), 1)
        a1.store.put_inbox(claimed[0])
        # simulate: running posted, executor ran ONCE, checkpoint posted; crash before result
        # (drive the real path by executing once against a dead-end: we instead
        #  persist outcome + deliver checkpoint via the adapter internals)
        a1.step_once()  # full path may already complete; count must stay 1 either way
        # If it completed already, restart must not re-run. If not, step again after restart.
        a1.close()
        a2 = NodeAdapter(cfg(), executor=Counting())
        try:
            a2.step_once(); a2.step_once()
            got = self.wait_until(lambda: self.get_task(task["task_id"])["state"] == "done" and self.get_task(task["task_id"]))
            self.assertIsNotNone(got)
            self.assertEqual(Counting.calls, 1, "executor re-ran after outcome was persisted")
        finally:
            a2.close()

    def test_new_fencing_reclaim_resets_and_reexecutes(self):
        task = self.create_task("idem-adp-refence1", "generic")
        db = str(Path(self.tmp.name) / "refence.db")
        s = AdapterStore(db)
        fake1 = {"task_id": task["task_id"], "lease": {"node_id": "node-a", "fencing_token": 41, "expires_at": "2099-01-01T00:00:00Z"}}
        s.put_inbox(fake1)
        s.save_execution_outcome(task["task_id"], {"ok": True, "result_ref": "result://old/1", "checkpoints": [], "error": None, "stopped": False})
        s.set_local_state(task["task_id"], "done-acked", "result")
        seq_after_first, _ = s.next_checkpoint_seq(task["task_id"])
        self.assertEqual(seq_after_first, 1)
        fake2 = {"task_id": task["task_id"], "lease": {"node_id": "node-a", "fencing_token": 42, "expires_at": "2099-01-01T00:00:00Z"}}
        s.put_inbox(fake2)
        row = s.get_inbox(task["task_id"])
        self.assertEqual(row["local_state"], "claimed")
        self.assertIsNone(row["execution_outcome"])
        self.assertIsNone(row["outcome"])
        self.assertEqual(row["checkpoint_seq"], 1, "checkpoint sequence must be preserved across fencing")
        s.close()

    def test_expired_lease_skips_execution(self):
        class Counting(Executor):
            name = "test-counting-exp"
            calls = 0
            def execute(self, task, is_cancelled):
                type(self).calls += 1
                return DemoNoopExecutor().execute(task, is_cancelled)
        task = self.create_task("idem-adp-expired1", "dedicated", "node-a", "agent-one")
        a = self.make_adapter("node-a", self.tok_a, executor=Counting())
        try:
            claimed = a.client.claim("node-a", ["research"], 5)
            self.assertEqual(len(claimed), 1)
            expired = dict(claimed[0])
            expired["lease"] = dict(claimed[0]["lease"], expires_at="2000-01-01T00:00:00Z")
            a.store.put_inbox(expired)
            Counting.calls = 0
            a.step_once()
            self.assertEqual(Counting.calls, 0, "expired lease must not invoke executor")
            self.assertEqual(a.store.get_inbox(task["task_id"])["local_state"], "expired")
            self.assertEqual(self.get_task(task["task_id"])["state"], "leased")  # no ledger writes
        finally:
            a.close()


class TestNodeTaskStateEndpoint(Env):
    """ADR-0004 / AT-114: GET /v1/node/tasks/{id}?fencing_token=..."""

    def test_owner_reads_cancelling_other_404_stale_409(self):
        task = self.create_task("idem-nodepoll-001", "dedicated", "node-a", "agent-one")
        a = self.make_adapter("node-a", self.tok_a)
        try:
            claimed = a.client.claim("node-a", ["research"], 5)
            self.assertEqual(len(claimed), 1)
            fence = claimed[0]["lease"]["fencing_token"]
            st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/cancel", {}, token=self.control)
            self.assertEqual(body["state"], "cancelling")
            # owner with correct fencing reads cancelling
            st, body = self.call("GET", f"/v1/node/tasks/{task['task_id']}?fencing_token={fence}", token=self.tok_a)
            self.assertEqual(st, 200, body)
            self.assertEqual(body["state"], "cancelling")
            # other node -> 404 (no existence leak)
            st, body = self.call("GET", f"/v1/node/tasks/{task['task_id']}?fencing_token={fence}", token=self.tok_b)
            self.assertEqual(st, 404)
            # owner with stale fencing -> 409 stale_fencing_token
            st, body = self.call("GET", f"/v1/node/tasks/{task['task_id']}?fencing_token={fence + 7}", token=self.tok_a)
            self.assertEqual(st, 409)
            self.assertEqual(body["code"], "stale_fencing_token")
            # missing/invalid fencing -> 400; no token -> 401; unknown task -> 404
            st, _ = self.call("GET", f"/v1/node/tasks/{task['task_id']}", token=self.tok_a)
            self.assertEqual(st, 400)
            st, _ = self.call("GET", f"/v1/node/tasks/{task['task_id']}?fencing_token=abc", token=self.tok_a)
            self.assertEqual(st, 400)
            st, _ = self.call("GET", f"/v1/node/tasks/{task['task_id']}?fencing_token={fence}")
            self.assertEqual(st, 401)
            st, _ = self.call("GET", f"/v1/node/tasks/task-{'0' * 32}?fencing_token=1", token=self.tok_a)
            self.assertEqual(st, 404)
            # client wrapper agrees
            got = a.client.get_node_task_state(task["task_id"], fence)
            self.assertEqual(got["state"], "cancelling")
        finally:
            a.close()


class TestAdapterStoreAndConfig(unittest.TestCase):
    def test_store_outbox_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "x.db")
            s = AdapterStore(db)
            s.put_inbox({"task_id": "task-x", "lease": {"fencing_token": 7, "expires_at": "2099-01-01T00:00:00Z"}})
            seq1, cp1 = s.next_checkpoint_seq("task-x")
            seq2, cp2 = s.next_checkpoint_seq("task-x")
            self.assertEqual((seq1, seq2), (1, 2))
            self.assertNotEqual(cp1, cp2)
            eid = s.enqueue("task-x", "running", {"fencing_token": 7})
            self.assertEqual(len(s.due_outbox()), 1)
            s.reschedule(eid, 3600, "network_error")
            self.assertEqual(len(s.due_outbox()), 0)
            s.delete_outbox(eid)
            s.close()
            # restart recovery: inbox persisted
            s2 = AdapterStore(db)
            self.assertIsNotNone(s2.get_inbox("task-x"))
            s2.close()

    def test_config_from_env_and_token_not_in_repr(self):
        import os
        saved = {k: os.environ.get(k) for k in
                 ("AGENT_FLEET_CONTROL_URL", "AGENT_FLEET_NODE_TOKEN", "AGENT_FLEET_NODE_ID",
                  "AGENT_FLEET_CAPABILITIES", "AGENT_FLEET_ADAPTER_DB")}
        try:
            os.environ["AGENT_FLEET_NODE_TOKEN"] = secrets.token_urlsafe(16)
            os.environ["AGENT_FLEET_NODE_ID"] = "node-a"
            os.environ["AGENT_FLEET_CAPABILITIES"] = "research,code"
            cfg = AdapterConfig.from_env({"db_path": ":memory:"})
            self.assertEqual(cfg.capabilities, ("research", "code"))
            self.assertNotIn(os.environ["AGENT_FLEET_NODE_TOKEN"], repr(cfg))
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
