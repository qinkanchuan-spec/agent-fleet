"""Agent detail "当前工作" + task-style chat tests.

Backend: GET /v1/agents/{agent_id}/active-tasks returns safe, truncated
summaries (leased/running/checkpointed/cancelling only) to viewer /
dispatcher / takeover-approver / auditor control-plane roles ONLY --
node-manager and NodeBearer are rejected -- and never leaks tokens,
credentials or full input payloads. Frontend: the drawer agent detail
polls that endpoint every 5s with a generation guard (close / switch /
logout stop + clear), renders via textContent only, and dispatches a
dedicated task-style chat via POST /v1/tasks. All interactions are local
and fake (in-process server); no real node/Gateway/transcript is touched.
"""
from __future__ import annotations

import json
import re
import secrets
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_fleet.app import create_server  # noqa: E402
from agent_fleet.store import card_hash  # noqa: E402

APP_JS = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")
OPENAPI = (ROOT / "docs/api/openapi.yaml").read_text(encoding="utf-8")


def fn_body(src, name):
    i = src.index("function " + name + "(")
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError("unbalanced: " + name)


def make_card(agent_id, node_id="node-a", status="online"):
    card = {
        "agent_id": agent_id, "node_id": node_id, "mode": "dedicated",
        "capabilities": ["research"], "memory_scope": "node-local",
        "status": status, "version": "card-v1",
        "updated_at": "2026-01-01T00:00:00Z", "display_name": "Agent " + agent_id,
    }
    card["card_hash"] = card_hash(card)
    return card


def task_body(idem, agent_id="worker-one", node_id="node-a", prompt="总结本周工作", extra_input=None):
    inp = {"prompt": prompt}
    if extra_input:
        inp.update(extra_input)
    return {
        "idempotency_key": idem, "mode": "dedicated",
        "target": {"node_id": node_id, "agent_id": agent_id},
        "input": inp, "acceptance": ["返回明确回复"],
        "budget": {"time_limit_seconds": 120},
        "permission_scope": ["tasks.create", "tasks.read"],
    }


class Base(unittest.TestCase):
    def setUp(self):
        self.ctrl = secrets.token_urlsafe(24)
        self.viewer = secrets.token_urlsafe(24)
        self.node_ok = secrets.token_urlsafe(24)
        self.node_other = secrets.token_urlsafe(24)
        self.srv = create_server(
            control_tokens={self.ctrl: ["viewer", "dispatcher", "takeover-approver", "node-manager", "auditor"],
                            self.viewer: ["viewer"]},
            node_tokens={self.node_ok: "node-a", self.node_other: "node-b"})
        self.port = self.srv.server_address[1]
        self.th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.th.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def call(self, method, path, body=None, token=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw or "{}")
            except Exception:
                return e.code, {"raw": raw}

    def register(self, agent_id="worker-one", node_id="node-a"):
        st, body = self.call("POST", "/v1/agents", make_card(agent_id, node_id), token=self.ctrl)
        self.assertEqual(st, 201, body)
        return body

    def create_and_claim(self, idem, prompt="总结本周工作", extra_input=None, agent_id="worker-one", node_id="node-a"):
        st, task = self.call("POST", "/v1/tasks",
                             task_body(idem, agent_id=agent_id, node_id=node_id, prompt=prompt, extra_input=extra_input),
                             token=self.ctrl)
        self.assertIn(st, (200, 202), task)
        tok = self.node_ok if node_id == "node-a" else self.node_other
        # claim is FIFO per node: drain in order until this task is leased
        # (earlier pending tasks for the same node claim first).
        claimed = []
        for _ in range(10):
            st, claim = self.call("POST", "/v1/node/tasks/claim",
                                  {"node_id": node_id, "capabilities": ["research"]}, token=tok)
            self.assertEqual(st, 200, claim)
            claimed = [t for t in claim.get("tasks", []) if t["task_id"] == task["task_id"]]
            if claimed:
                break
        self.assertTrue(claimed, task)
        return task, claimed[0]

    def active(self, agent_id, token=None):
        return self.call("GET", f"/v1/agents/{agent_id}/active-tasks", token=token or self.ctrl)


class TestActiveTasksApi(Base):
    def test_only_lease_holding_states_and_empty_list(self):
        self.register()
        # No tasks at all -> empty list (not an error).
        st, body = self.active("worker-one")
        self.assertEqual(st, 200)
        self.assertEqual(body, {"agent_id": "worker-one", "tasks": []})

        task, leased = self.create_and_claim("idem-active-0001")
        # leased (claimed, not yet running) shows up, with fencing token.
        st, body = self.active("worker-one")
        self.assertEqual(st, 200)
        self.assertEqual(len(body["tasks"]), 1)
        s = body["tasks"][0]
        self.assertEqual(s["task_id"], task["task_id"])
        self.assertEqual(s["state"], "leased")
        self.assertEqual(s["lease"]["fencing_token"], leased["lease"]["fencing_token"])
        self.assertEqual(s["input_preview"], "总结本周工作")
        self.assertIsNone(s["checkpoint"])
        for field in ("sequence", "created_at", "updated_at"):
            self.assertIn(field, s)
        # unknown agent -> 404
        st, body = self.active("no-such-agent")
        self.assertEqual(st, 404)

    def test_states_filter_and_checkpoint_summary(self):
        self.register()
        task, leased = self.create_and_claim("idem-active-0002")
        fence = leased["lease"]["fencing_token"]
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/running",
                          {"fencing_token": fence}, token=self.node_ok)
        self.assertEqual(st, 200)
        cp_body = {"checkpoint_id": "cp-active-1", "sequence": 1,
                   "fencing_token": fence, "summary": "已收集 3 份材料，正在汇总"}
        st, cp = self.call("POST", f"/v1/tasks/{task['task_id']}/checkpoints", cp_body, token=self.node_ok)
        self.assertEqual(st, 200, cp)
        st, body = self.active("worker-one")
        self.assertEqual(len(body["tasks"]), 1)
        s = body["tasks"][0]
        self.assertEqual(s["state"], "checkpointed")
        self.assertEqual(s["checkpoint"]["summary"], "已收集 3 份材料，正在汇总")
        self.assertEqual(s["checkpoint"]["sequence"], 1)
        # completing the task removes it from the active list
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                          {"fencing_token": fence, "result_ref": "result://node-a/t1"}, token=self.node_ok)
        self.assertEqual(st, 200)
        st, body = self.active("worker-one")
        self.assertEqual(body["tasks"], [])

    def test_other_agent_tasks_excluded_and_pending_excluded(self):
        self.register("worker-one")
        self.register("worker-two")
        # pending (not claimed) -> not "正在干活": claim will take it first
        # (FIFO), so check the pending state before claiming anything.
        st, pending_task = self.call("POST", "/v1/tasks", task_body("idem-active-0003"), token=self.ctrl)
        self.assertEqual(st, 202)
        st, body = self.active("worker-one")
        self.assertEqual(body["tasks"], [])
        # claimed tasks for worker-two only appear under worker-two; the
        # node claim is FIFO so drain the earlier pending task first.
        _t1, first = self.create_and_claim("idem-active-0003b")
        self.assertEqual(first["target"]["agent_id"], "worker-one")
        task2, _ = self.create_and_claim("idem-active-0004", agent_id="worker-two")
        st, body = self.active("worker-one")
        ids_one = [t["task_id"] for t in body["tasks"]]
        self.assertIn(_t1["task_id"], ids_one)  # drain-claimed earlier pending task
        self.assertNotIn(task2["task_id"], ids_one)
        st, body = self.active("worker-two")
        self.assertEqual([t["task_id"] for t in body["tasks"]], [task2["task_id"]])

    def test_preview_truncated_and_no_payload_leak(self):
        self.register()
        big = "X" * 2000
        planted_secret = "planted-credential-value-12345"
        task, _leased = self.create_and_claim(
            "idem-active-0005", prompt=big,
            extra_input={"notes": planted_secret, "blob": "Y" * 3000, "nested": {"deep": "Z" * 500}})
        st, body = self.active("worker-one")
        self.assertEqual(st, 200)
        text = json.dumps(body, ensure_ascii=False)
        # truncated preview only: at most ~500 chars + ellipsis
        self.assertLessEqual(len(body["tasks"][0]["input_preview"]), 501)
        self.assertTrue(body["tasks"][0]["input_preview"].endswith("…"))
        # full payload pieces never leak through the summary endpoint
        self.assertNotIn(planted_secret, text)
        self.assertNotIn("Y" * 100, text)
        self.assertNotIn("nested", text)
        self.assertNotIn("blob", text)
        # summary shape is closed: no raw task fields
        for forbidden in ("input", "target", "acceptance", "permission_scope", "budget",
                          "result_ref", "credential_ref", "idempotency_key"):
            self.assertNotIn(forbidden, body["tasks"][0])

    def test_secret_key_suppresses_preview_even_when_nested(self):
        # A secret-like key anywhere in the input subtree must suppress the
        # preview (defense in depth; store-level, since create rejects them).
        from agent_fleet.store import _input_preview
        self.assertEqual(_input_preview({"prompt": "hello", "api_key": "x"}), "")
        self.assertEqual(_input_preview({"nested": {"password": "x"}, "prompt": "hello"}), "")
        self.assertEqual(_input_preview({"prompt": "hello"}), "hello")
        self.assertEqual(_input_preview({"instruction": "做三件事"}), "做三件事")
        self.assertEqual(_input_preview("not-a-dict"), "")

    def test_permissions_control_plane_only(self):
        self.register()
        self.create_and_claim("idem-active-0006")
        # viewer (separate token, viewer role only) may read
        st, body = self.active("worker-one", token=self.viewer)
        self.assertEqual(st, 200, body)
        self.assertEqual(len(body["tasks"]), 1)
        # node-manager ONLY token must NOT read this control-plane route
        st, _ = self.call("GET", "/v1/agents/worker-one/active-tasks", token=None)
        self.assertEqual(st, 401)
        self.assertEqual(self.call("GET", "/v1/agents/worker-one/active-tasks",
                                   token=self.node_ok)[0], 401)
        self.assertEqual(self.call("GET", "/v1/agents/worker-one/active-tasks",
                                   token=self.node_other)[0], 401)
        # a node-manager-only control token is 403 (role exists, not permitted)
        srv2_port = self.port
        mgr = secrets.token_urlsafe(24)
        self.srv.control_tokens[mgr] = {"node-manager"}
        try:
            st, _ = self.call("GET", "/v1/agents/worker-one/active-tasks", token=mgr)
            self.assertEqual(st, 403)
        finally:
            self.srv.control_tokens.pop(mgr, None)
        self.assertEqual(srv2_port, self.port)  # silence linter-style unused


class TestOpenApiContract(unittest.TestCase):
    def test_operation_and_schemas_documented(self):
        self.assertIn("/v1/agents/{agent_id}/active-tasks:", OPENAPI)
        self.assertIn("operationId: listAgentActiveTasks", OPENAPI)
        self.assertIn("AgentActiveTasksResponse", OPENAPI)
        self.assertIn("AgentActiveTaskSummary", OPENAPI)
        for state in ("leased", "running", "checkpointed", "cancelling"):
            self.assertIn(state, OPENAPI)
        self.assertIn("/v1/node/tasks/active", OPENAPI)  # node route remains documented separately


class TestFrontendStatic(unittest.TestCase):
    def test_drawer_entry_points(self):
        # node drawer rows are buttons that open the agent detail
        self.assertIn("openAgentDetail(a.agent_id, n.node_id)", APP_JS)
        self.assertIn("agent-row-button", APP_JS)
        # map satellites open the agent detail directly; node balls the node drawer
        self.assertIn("openAgentDetail(f.hit.agent, f.hit.node)", APP_JS)
        self.assertIn("openNode(f.hit.node)", APP_JS)
        open_node = fn_body(APP_JS, "openNode")
        self.assertIn("clearAgentDetailView()", open_node)  # returning to node stops agent poll

    def test_active_tasks_polling_and_rendering(self):
        self.assertIn("var AGENT_ACTIVE_POLL_MS = 5000;", APP_JS)
        self.assertIn('"/v1/agents/" + encodeURIComponent(agentId) + "/active-tasks"', APP_JS)
        fetch_body = fn_body(APP_JS, "fetchAgentActiveTasks")
        # generation + agent guards on both success and failure paths
        self.assertIn("agentDetail.gen", fetch_body)
        self.assertIn("agentDetail.agentId !== agentId", fetch_body)
        self.assertIn("scheduleAgentPoll(gen)", fetch_body)
        self.assertIn("clearAllRealData", fetch_body)  # 401 path wipes everything
        render = fn_body(APP_JS, "renderAgentActiveTasks")
        # clearing via innerHTML = "" is the only permitted use; all payload
        # text renders through textContent (preset values below pin this).
        self.assertEqual(render.count('innerHTML = ""'), 1)
        self.assertIn("textContent", render)
        for marker in ("输入预览", "checkpoint", "更新时间", "fencing_token" if False else "lease.fencing_token"):
            self.assertIn(marker, render, marker)
        # honest failure / empty states: no fabricated progress, busy note present
        self.assertIn("当前工作不可读", render)
        self.assertIn("不会伪造", render)
        self.assertIn("暂无进行中的控制面任务", render)
        self.assertIn("仅能看到其 busy 状态", render)
        # polling stopped on close/switch/logout through the single cleanup paths
        close_body = fn_body(APP_JS, "closeDrawer")
        self.assertIn("clearAgentDetailView()", close_body)
        clear_body = fn_body(APP_JS, "clearAllRealData")
        self.assertIn("clearAgentDetailView", clear_body)
        stop_body = fn_body(APP_JS, "stopAgentPolling")
        self.assertIn("clearTimeout(agentDetail.timer)", stop_body)
        self.assertIn("clearTimeout(agentDetail.chatTimer)", stop_body)
        self.assertIn("agentDetail.gen++", stop_body)
        self.assertIn("agentDetail.chatGen++", stop_body)
        # closing/switching also forgets the embedded task-progress target
        self.assertIn("agentDetail.chatTid = \"\"", stop_body)
        self.assertIn("agentDetail.chatPoll = null", stop_body)
        # tab switch must PAUSE (not kill) the embedded progress poll and
        # resume it on return; a stale "running" card after tab switch was
        # the "page stopped" report (2026-12-25)
        self.assertIn("function pauseAgentPolling()", APP_JS)
        pause_body = fn_body(APP_JS, "pauseAgentPolling")
        self.assertIn("clearTimeout(agentDetail.timer)", pause_body)
        self.assertIn("clearTimeout(agentDetail.chatTimer)", pause_body)
        self.assertNotIn("agentDetail.chatGen++", pause_body)
        vis = APP_JS[APP_JS.index('document.addEventListener("visibilitychange", function(){\n    if (document.hidden){ pauseAgentPolling()'):]
        vis = vis[:vis.index("});")+3]
        self.assertIn("pauseAgentPolling()", vis)
        self.assertIn("fetchAgentActiveTasks()", vis)
        self.assertIn("agentDetail.chatPoll()", vis)
        # resume target is registered when the dispatch task is created
        dispatch = fn_body(APP_JS, "openAgentDetail")
        self.assertIn("agentDetail.chatTid = tid;", dispatch)
        self.assertIn("agentDetail.chatPoll = pollCreated;", dispatch)

    def test_dispatch_form_contract(self):
        body = fn_body(APP_JS, "openAgentDetail")
        for marker in (
            "派发对话任务",
            "任务式对话",
            "不是流式聊天",
            "agentChatInput",
            "返回明确回复",
            "tasks.create",
            "tasks.read",
        ):
            self.assertIn(marker, body, marker)
        self.assertIn('input: { prompt: promptText }', body)
        self.assertIn("time_limit_seconds: 120", body)
        self.assertIn('mode: "dedicated"', body)
        # idempotency key is unique per dispatch
        self.assertIn("chat-", body)
        self.assertIn("Date.now()", body)
        # must reuse the single create endpoint and the real task progress view
        self.assertIn('apiCall("POST", "/v1/tasks", reqBody)', body)
        self.assertIn('apiCall("GET", "/v1/tasks/" + encodeURIComponent(pollTid))', body)
        self.assertIn("queryTaskProgress", body)
        self.assertIn("查看任务进度", body)
        # writes are guarded to live+authed (never demo/empty)
        self.assertIn('state.source !== "live"', body)
        # target pinned to this agent's own node+agent
        self.assertIn("node_id: a.node_id", body)
        self.assertIn("agent_id: a.agent_id", body)

    def test_no_transcript_or_streaming_claims_and_css(self):
        # no local-transcript reads and no non-task-id persistence in the
        # new detail code (the file's header comments legitimately mention
        # localStorage/sessionStorage prohibitions)
        detail = fn_body(APP_JS, "openAgentDetail") + fn_body(APP_JS, "renderAgentActiveTasks") + fn_body(APP_JS, "fetchAgentActiveTasks")
        self.assertNotIn("transcript", detail)
        self.assertNotIn("localStorage", detail)
        self.assertNotIn("sessionStorage.setItem(\"af-agent", detail)
        # honest boundary copy in the detail view
        body = fn_body(APP_JS, "openAgentDetail")
        self.assertIn("普通本地聊天正文不在", body)
        self.assertIn("仅以 busy 状态提示", body)
        # glassmorphism + mobile affordances for the new surfaces
        for marker in (".agent-active-list{", ".agent-task-card{", ".agent-chat-form textarea{",
                       ".agent-row-button"):
            self.assertIn(marker, CSS, marker)
        self.assertIn(".agent-chat-form textarea{min-height:44px}", CSS)
        # drawer controls stay above the glass pseudo layers (existing rule extended)
        self.assertIn("#drawerBody input,#drawerBody select,#drawerBody button{pointer-events:auto}", CSS)


if __name__ == "__main__":
    unittest.main()
