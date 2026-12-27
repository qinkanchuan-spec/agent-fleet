"""ADR-0011 阶段1+2：消息总线与动态任务变更后端测试。"""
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
from agent_fleet.store import Store, card_hash, validate_workflow_spec  # noqa: E402


def make_card(agent_id, node_id):
    card = {"agent_id": agent_id, "node_id": node_id, "mode": "dedicated",
            "capabilities": ["research"], "memory_scope": "node-local",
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


def dyn_spec(steps, **kw):
    out = {"name": "WF", "time_limit_seconds": 600, "steps": steps,
           "dynamic": {"enabled": True,
                       "allowed_actions": ["update_input", "set_next", "add_step",
                                           "cancel_step", "cancel_run", "request_reassign"],
                       "max_changes": 5}}
    out.update(kw)
    return out


class MsgCase(unittest.TestCase):
    def setUp(self):
        self.server = create_server(host="127.0.0.1", port=0, db_path=":memory:", lease_seconds=300)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.control = self.server.dev_tokens["control"]
        self.store = self.server.store_obj
        self.nodes = {}
        for nid, aid in (("node-a", "agent-one"), ("node-b", "agent-two"), ("node-c", "agent-three")):
            st, body = self.call("POST", "/v1/agents", make_card(aid, nid), control=self.control)
            self.assertEqual(st, 201, body)
            self.nodes[nid] = self.server.register_dev_node(nid)
        self.viewer = self.server.register_dev_control(["viewer"])
        self.approver = self.server.register_dev_control(["takeover-approver"])

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.store.close()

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

    def claim_drive_running(self, node_id):
        """驱动 node 的一个任务到 running，返回 (task_id, step_id 通过 run 查找)。"""
        nv = self.nodes[node_id]
        st, body = self.call("POST", "/v1/node/tasks/claim",
                             {"node_id": node_id, "capabilities": ["research"], "max_tasks": 10}, node=nv)
        self.assertEqual(st, 200, body)
        self.assertTrue(body["tasks"])
        t = body["tasks"][0]
        fence = t["lease"]["fencing_token"]
        st, body2 = self.call("POST", f"/v1/tasks/{t['task_id']}/running", {"fencing_token": fence}, node=nv)
        self.assertEqual(st, 200, body2)
        return t["task_id"], fence

    def drive_done(self, task_id, node_id, fence):
        nv = self.nodes[node_id]
        st, body = self.call("POST", f"/v1/tasks/{task_id}/checkpoints",
                             {"checkpoint_id": "cp-1", "sequence": 1, "fencing_token": fence, "summary": "s"}, node=nv)
        self.assertEqual(st, 200, body)
        st, body = self.call("POST", f"/v1/tasks/{task_id}/result",
                             {"fencing_token": fence, "result_ref": "r://x"}, node=nv)
        self.assertEqual(st, 200, body)

    def setup_running_run(self, dynamic=True, idem="run-idem-0001"):
        """两步链 s1(node-a)->s2(node-b)；s1 running 后返回 (run_id, task1, fence1)。"""
        s1 = step("s1", "node-a", "agent-one")
        s2 = step("s2", "node-b", "agent-two", deps=["s1"])
        body = dyn_spec([s1, s2]) if dynamic else {"name": "WF", "time_limit_seconds": 600, "steps": [s1, s2]}
        wf = self.create_wf(body)
        run = self.create_run(wf["workflow_id"], idem=idem)
        run_id = run["run_id"]
        self.advance()
        task1, fence1 = self.claim_drive_running("node-a")
        self.advance()
        return run_id, task1, fence1

    def post_msg(self, run_id, payload, node="node-a"):
        return self.call("POST", f"/v1/workflow-runs/{run_id}/messages", payload, node=self.nodes[node])

    def audit_types(self):
        with self.store.lock:
            rows = self.store.conn.execute("SELECT type, payload FROM audit ORDER BY seq").fetchall()
        return [(r["type"], json.loads(r["payload"] or "{}")) for r in rows]


class TestDynamicSpecValidation(unittest.TestCase):
    def test_legacy_default_false(self):
        st = step("s1", "n1", "a-one")
        norm = validate_workflow_spec({"name": "x", "time_limit_seconds": 600, "steps": [st]})
        self.assertEqual(norm["dynamic"], {"enabled": False, "allowed_actions": [], "max_changes": 5})

    def test_invalid_dynamic_rejected(self):
        st = step("s1", "n1", "a-one")
        for bad in ({"enabled": "yes"}, {"enabled": True, "allowed_actions": ["bogus"], "max_changes": 5},
                    {"enabled": True, "allowed_actions": ["update_input"], "max_changes": 0},
                    {"enabled": True, "allowed_actions": ["update_input"], "max_changes": 11},
                    {"enabled": True, "allowed_actions": [], "max_changes": 5},
                    {"enabled": True, "allowed_actions": ["update_input"], "extra": 1}):
            with self.assertRaises(Exception):
                validate_workflow_spec({"name": "x", "time_limit_seconds": 600, "steps": [st], "dynamic": bad})


class TestMessageBasics(MsgCase):
    def test_chat_create_list_and_idempotent(self):
        run_id, task1, fence1 = self.setup_running_run()
        payload = {"message_id": "msg-fixed-0001", "from_step_id": "s1", "to_step_id": "s2",
                   "kind": "chat", "body": "hello s2 secret-body", "reply_expected": True}
        st, resp = self.post_msg(run_id, payload)
        self.assertEqual(st, 201, resp)
        self.assertEqual(resp["state"], "queued")
        self.assertEqual(resp["to_agent_id"], "agent-two")
        st2, resp2 = self.post_msg(run_id, payload)
        self.assertEqual(st2, 200, resp2)
        self.assertEqual(resp2["message_id"], "msg-fixed-0001")
        st3, lst = self.call("GET", f"/v1/workflow-runs/{run_id}/messages", control=self.viewer)
        self.assertEqual(st3, 200, lst)
        self.assertEqual(lst["count"], 1)
        self.assertEqual(lst["items"][0]["body"], "hello s2 secret-body")
        # 审计不含正文
        for typ, pl in self.audit_types():
            if typ.startswith("agent_message"):
                self.assertNotIn("secret-body", json.dumps(pl))

    def test_same_run_and_from_state_checks(self):
        run_id, task1, fence1 = self.setup_running_run()
        # to 不存在
        st, resp = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "nope", "kind": "chat", "body": "x"})
        self.assertEqual(st, 400, resp)
        # from 非 running/succeeded（s2 pending 时以 s2 发）
        st, resp = self.post_msg(run_id, {"from_step_id": "s2", "to_step_id": "s1", "kind": "chat", "body": "x"})
        self.assertEqual(st, 400, resp)
        # 越权节点：node-b 不能冒充 s1(node-a)
        st, resp = self.call("POST", f"/v1/workflow-runs/{run_id}/messages",
                             {"from_step_id": "s1", "to_step_id": "s2", "kind": "chat", "body": "x"},
                             node=self.nodes["node-b"])
        self.assertEqual(st, 403, resp)

    def test_size_limits_and_run_cap_20(self):
        run_id, task1, fence1 = self.setup_running_run()
        st, _ = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2", "kind": "chat", "body": "x" * 2049})
        self.assertEqual(st, 400)
        st, _ = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2", "kind": "chat",
                                       "body": "ok", "payload": {"k": "v" * 5000}})
        self.assertEqual(st, 400)
        for i in range(20):
            st, resp = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2", "kind": "chat", "body": f"m{i}"})
            self.assertEqual(st, 201, resp)
        st, resp = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2", "kind": "chat", "body": "overflow"})
        self.assertEqual(st, 400, resp)
        self.assertTrue(any(t == "agent_message.limit_exceeded" for t, _ in self.audit_types()))

    def test_chain_depth_6(self):
        run_id, task1, fence1 = self.setup_running_run()
        prev = None
        ids = []
        for i in range(7):
            p = {"from_step_id": "s1", "to_step_id": "s2", "kind": "chat" if i % 2 == 0 else "reply",
                 "body": f"chain{i}"}
            if prev:
                p["correlation_id"] = prev
            # from 须 running/succeeded；s1 一直 running，可用
            st, resp = self.post_msg(run_id, p)
            self.assertEqual(st, 201, resp)
            prev = resp["message_id"]; ids.append(prev)
        # 第 8 条链深度超 6 应拒（深度计算：prev 链长）
        p = {"from_step_id": "s1", "to_step_id": "s2", "kind": "reply", "body": "too-deep", "correlation_id": prev}
        st, resp = self.post_msg(run_id, p)
        self.assertEqual(st, 400, resp)

    def test_lease_redelivery_ack_and_dead_letter(self):
        run_id, task1, fence1 = self.setup_running_run()
        st, resp = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2", "kind": "chat", "body": "hi"})
        mid = resp["message_id"]
        # node-a 领不到（目标 node-b）
        st, lst = self.call("GET", "/v1/node/messages?node_id=node-a", node=self.nodes["node-a"])
        self.assertEqual(st, 200)
        self.assertEqual(lst["count"], 0)
        # node-b 领取：delivered attempts=1
        st, lst = self.call("GET", "/v1/node/messages?node_id=node-b", node=self.nodes["node-b"])
        self.assertEqual(lst["count"], 1)
        self.assertEqual(lst["items"][0]["state"], "delivered")
        self.assertEqual(lst["items"][0]["attempts"], 1)
        # 立即再领：租约未过期，不重投
        st, lst2 = self.call("GET", "/v1/node/messages?node_id=node-b", node=self.nodes["node-b"])
        self.assertEqual(lst2["count"], 0)
        # ack failed（attempts=1<3）→ queued 可重投
        st, ack = self.call("POST", f"/v1/node/messages/{mid}/ack", {"status": "failed", "error": "boom"}, node=self.nodes["node-b"])
        self.assertEqual(st, 200, ack)
        self.assertEqual(ack["state"], "queued")
        # 第二、三次领取+failed：attempts 达 3 → failed 死信
        for expected_attempts in (2, 3):
            st, lst = self.call("GET", "/v1/node/messages?node_id=node-b", node=self.nodes["node-b"])
            self.assertEqual(lst["count"], 1, lst)
            self.assertEqual(lst["items"][0]["attempts"], expected_attempts)
            st, ack = self.call("POST", f"/v1/node/messages/{mid}/ack", {"status": "failed", "error": "boom2"}, node=self.nodes["node-b"])
            self.assertEqual(st, 200, ack)
        self.assertEqual(ack["state"], "failed")
        self.assertTrue(any(t == "agent_message.failed" for t, _ in self.audit_types()))

    def test_ack_success_and_expire(self):
        run_id, task1, fence1 = self.setup_running_run()
        st, resp = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2", "kind": "chat", "body": "hi"})
        mid = resp["message_id"]
        st, lst = self.call("GET", "/v1/node/messages?node_id=node-b", node=self.nodes["node-b"])
        self.assertEqual(lst["count"], 1)
        st, ack = self.call("POST", f"/v1/node/messages/{mid}/ack", {"status": "acked"}, node=self.nodes["node-b"])
        self.assertEqual(ack["state"], "acked")
        # 过期：新消息后手动推进 expires_at 并扫描
        st, resp2 = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2", "kind": "chat", "body": "will-expire"})
        mid2 = resp2["message_id"]
        with self.store.lock:
            self.store.conn.execute("UPDATE agent_messages SET expires_at=? WHERE message_id=?",
                                    ("2000-01-01T00:00:00Z", mid2)); self.store.conn.commit()
        n = self.store.expire_messages()
        self.assertGreaterEqual(n, 1)
        st, lst = self.call("GET", f"/v1/workflow-runs/{run_id}/messages", control=self.viewer)
        states = {m["message_id"]: m["state"] for m in lst["items"]}
        self.assertEqual(states[mid2], "expired")
        self.assertTrue(any(t == "agent_message.expired" for t, _ in self.audit_types()))


class TestProposals(MsgCase):
    def proposal(self, run_id, payload):
        return self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2", "kind": "proposal",
                                      "body": "prop", "payload": payload})

    def test_update_input_applied_and_template_guard(self):
        run_id, task1, fence1 = self.setup_running_run()
        st, resp = self.proposal(run_id, {"proposal_id": "prop-u1", "action": "update_input",
                                          "target_step": "s2", "input": {"prompt": "new {{run.input.text}}"}})
        self.assertEqual(st, 201, resp)
        self.assertEqual(resp["proposal_state"], "applied")
        # 幂等重放
        st, resp2 = self.proposal(run_id, {"proposal_id": "prop-u1", "action": "update_input",
                                           "target_step": "s2", "input": {"prompt": "other"}})
        self.assertEqual(resp2["message_id"], resp["message_id"])
        # 非法模板拒绝（新 proposal）
        st, resp3 = self.proposal(run_id, {"proposal_id": "prop-u2", "action": "update_input",
                                           "target_step": "s2", "input": {"prompt": "{{evil.x}}"}})
        self.assertEqual(resp3["proposal_state"], "rejected")
        # 已启动步骤不可改：先完成 s1 使 s2 ready 后运行中再提会被拒（此处 s2 仍 pending 可改）
        # 审计 applied/updated 存在且无正文
        types = [t for t, _ in self.audit_types()]
        self.assertIn("workflow_change.applied", types)
        self.assertIn("workflow_step.updated", types)

    def test_set_next_and_cancel_step(self):
        run_id, task1, fence1 = self.setup_running_run()
        st, resp = self.proposal(run_id, {"proposal_id": "prop-n1", "action": "set_next",
                                          "target_step": "s2", "goto": "__end__"})
        self.assertEqual(resp["proposal_state"], "applied")
        st, resp = self.proposal(run_id, {"proposal_id": "prop-n2", "action": "set_next",
                                          "target_step": "s2", "goto": "nope"})
        self.assertEqual(resp["proposal_state"], "rejected")
        # cancel pending s2（在尚未启动时）— 注意 set_next 已应用；cancel s2
        # 但 s2 有下游依赖处理：直接 cancel 应生效（pending）
        st, resp = self.proposal(run_id, {"proposal_id": "prop-c1", "action": "cancel_step", "target_step": "s2"})
        self.assertEqual(resp["proposal_state"], "applied", resp)
        view = self.run_view(run_id)
        s2 = [s for s in view["steps"] if s["step_id"] == "s2"][0]
        self.assertEqual(s2["state"], "cancelled")

    def test_add_step_takes_effect(self):
        run_id, task1, fence1 = self.setup_running_run()
        new_step = step("s3", "node-c", "agent-three", deps=["s2"])
        st, resp = self.proposal(run_id, {"proposal_id": "prop-a1", "action": "add_step",
                                          "target_step": "s3", "step": new_step})
        self.assertEqual(resp["proposal_state"], "applied", resp)
        view = self.run_view(run_id)
        self.assertTrue(any(s["step_id"] == "s3" for s in view["steps"]))
        # 重复 step_id 拒绝
        st, resp = self.proposal(run_id, {"proposal_id": "prop-a2", "action": "add_step",
                                          "target_step": "s3", "step": new_step})
        self.assertEqual(resp["proposal_state"], "rejected")

    def test_reassign_pending_approval_flow(self):
        run_id, task1, fence1 = self.setup_running_run()
        st, resp = self.proposal(run_id, {"proposal_id": "prop-r1", "action": "request_reassign",
                                          "target_step": "s2", "new_node_id": "node-c",
                                          "new_agent_id": "agent-three"})
        self.assertEqual(resp["proposal_state"], "pending_approval", resp)
        # 审批前 s2 目标未变（仍 node-b）：直接查看消息
        # approve（viewer 无权）
        st, denied = self.call("POST", f"/v1/workflow-runs/{run_id}/changes/prop-r1/approve", {}, control=self.viewer)
        self.assertEqual(st, 403, denied)
        st, ok = self.call("POST", f"/v1/workflow-runs/{run_id}/changes/prop-r1/approve", {}, control=self.approver)
        self.assertEqual(st, 200, ok)
        self.assertEqual(ok["proposal_state"], "applied")
        # reject 路径
        st, resp2 = self.proposal(run_id, {"proposal_id": "prop-r2", "action": "request_reassign",
                                           "target_step": "s2", "new_node_id": "node-c",
                                           "new_agent_id": "agent-three"})
        self.assertEqual(resp2["proposal_state"], "pending_approval")
        st, rej = self.call("POST", f"/v1/workflow-runs/{run_id}/changes/prop-r2/reject", {}, control=self.approver)
        self.assertEqual(st, 200, rej)
        self.assertEqual(rej["proposal_state"], "rejected")

    def test_dynamic_disabled_and_max_changes(self):
        # 旧 spec（无 dynamic）
        s1 = step("s1", "node-a", "agent-one"); s2 = step("s2", "node-b", "agent-two", deps=["s1"])
        wf = self.create_wf({"name": "WF", "time_limit_seconds": 600, "steps": [s1, s2]})
        run = self.create_run(wf["workflow_id"]); run_id = run["run_id"]
        self.advance(); task1, fence1 = self.claim_drive_running("node-a"); self.advance()
        st, resp = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2", "kind": "proposal", "body": "p",
                                          "payload": {"proposal_id": "prop-d1", "action": "update_input",
                                                      "target_step": "s2", "input": {"prompt": "x"}}})
        self.assertEqual(resp["proposal_state"], "rejected")
        self.assertIn("dynamic_disabled", resp["proposal_reason"] or "")
        # max_changes
        run2_id, t1, f1 = self.setup_running_run(idem="run-idem-9999")
        for i in range(5):
            st, resp = self.proposal(run2_id, {"proposal_id": f"prop-m{i}", "action": "update_input",
                                               "target_step": "s2", "input": {"prompt": f"v{i}"}})
            self.assertEqual(resp["proposal_state"], "applied", resp)
        st, resp = self.proposal(run2_id, {"proposal_id": "prop-m5", "action": "update_input",
                                           "target_step": "s2", "input": {"prompt": "v5"}})
        self.assertEqual(resp["proposal_state"], "rejected")
        self.assertIn("max_changes", resp["proposal_reason"] or "")

    def test_cancel_run_proposal(self):
        run_id, task1, fence1 = self.setup_running_run()
        st, resp = self.post_msg(run_id, {"from_step_id": "s1", "to_step_id": "s2", "kind": "proposal", "body": "p",
                                          "payload": {"proposal_id": "prop-cr1", "action": "cancel_run"}})
        self.assertEqual(resp["proposal_state"], "applied", resp)
        view = self.run_view(run_id)
        self.assertIn(view["state"], ("cancelling", "cancelled"))


if __name__ == "__main__":
    unittest.main()
