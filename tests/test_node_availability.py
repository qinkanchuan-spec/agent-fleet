"""Live Gateway node-connection calibration gates (ADR-0005).

Root cause guarded: a node's Gateway was already connected=false while its
AgentCard still claimed status=online, the console had no timed refresh,
the map summed static cards, and claim never re-checked live connection.

All probes here are FAKE (injected runner/clock or a fake probe object):
unit tests never spawn the real openclaw CLI. The real-CLI NodeD check
is done separately against the configured preview service and reported.
"""
from __future__ import annotations

import io
import json
import secrets
import sys
import threading
import unittest
import urllib.request
import urllib.error
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_fleet.app import create_server  # noqa: E402
from agent_fleet.nodeprobe import GatewayNodeProbe, build_probe_from_env  # noqa: E402
from agent_fleet.store import Store, card_hash  # noqa: E402

APP_JS = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")
OPENAPI = (ROOT / "docs/api/openapi.yaml").read_text(encoding="utf-8")


def make_card(agent_id="agent-one", node_id="node-liu", status="online"):
    card = {
        "agent_id": agent_id, "node_id": node_id, "mode": "dedicated",
        "capabilities": ["research"], "memory_scope": "node-local",
        "status": status, "version": "card-v1",
        "updated_at": "2026-01-01T00:00:00Z", "display_name": "Liu Agent",
    }
    card["card_hash"] = card_hash(card)
    return card


def task_req(idem="idem-liu-00001", node_id="node-liu", agent_id="agent-one"):
    return {
        "idempotency_key": idem, "mode": "dedicated",
        "target": {"node_id": node_id, "agent_id": agent_id,
                   "required_capabilities": ["research"]},
        "input": {"prompt": "hello"}, "acceptance": ["returns summary"],
        "budget": {"time_limit_seconds": 120, "token_limit": 1000},
        "permission_scope": ["tasks.create", "tasks.read"],
    }


class FakeProbe:
    """Injectable probe double: fixed connection per node, mutable."""

    def __init__(self, connections):
        self.connections = dict(connections)  # node_id -> connection str
        self.calls = []

    def get_node_connection(self, node_id):
        self.calls.append(node_id)
        conn = self.connections.get(node_id, "unknown")
        return {"node_id": node_id, "connection": conn,
                "observed_at": "2026-12-21T11:36:12Z" if conn != "unknown" else None,
                "source": "gateway"}


class CalibratedCase(unittest.TestCase):
    connections = {}
    card_status = "online"

    def setUp(self):
        self.probe = FakeProbe(self.connections)
        self.server = create_server(host="127.0.0.1", port=0, db_path=":memory:",
                                    node_probe=self.probe)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.control = self.server.dev_tokens["control"]
        self.node_tok = self.server.register_dev_node("node-liu")
        self.other_tok = self.server.register_dev_node("node-other")
        st, body = self.call("POST", "/v1/agents", make_card(status=self.card_status),
                             control=self.control)
        self.assertEqual(st, 201, body)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server.store_obj.close()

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

    def claim(self, node="node-liu", tok=None):
        return self.call("POST", "/v1/node/tasks/claim",
                         {"node_id": node, "capabilities": ["research"], "max_tasks": 1},
                         node=tok or self.node_tok)


class TestDisconnectedCalibration(CalibratedCase):
    connections = {"node-liu": "disconnected"}

    def test_list_card_keeps_logical_status_but_availability_offline(self):
        st, listing = self.call("GET", "/v1/agents?limit=200", control=self.control)
        self.assertEqual(st, 200, listing)
        item = listing["items"][0]
        self.assertEqual(item["status"], "online")            # logical, unchanged
        self.assertEqual(item["node_connection"], "disconnected")
        self.assertEqual(item["node_observed_at"], "2026-12-21T11:36:12Z")
        self.assertEqual(item["availability"], "offline")

    def test_busy_card_also_offline_when_disconnected(self):
        # second card, busy, same node
        st, body = self.call("POST", "/v1/agents",
                             make_card("agent-two", status="busy"), control=self.control)
        self.assertEqual(st, 201, body)
        _, listing = self.call("GET", "/v1/agents?limit=200", control=self.control)
        busy = [a for a in listing["items"] if a["agent_id"] == "agent-two"][0]
        self.assertEqual(busy["status"], "busy")
        self.assertEqual(busy["availability"], "offline")

    def test_map_counts_use_availability_not_static_status(self):
        st, summary = self.call("GET", "/v1/map/summary", control=self.control)
        self.assertEqual(st, 200, summary)
        self.assertEqual(summary["registered_total"], 1)
        self.assertEqual(summary["online"], 0)
        self.assertEqual(summary["offline"], 1)
        node = summary["nodes"][0]
        self.assertEqual(node["connection"], "disconnected")
        self.assertEqual(node["observed_at"], "2026-12-21T11:36:12Z")
        self.assertEqual(node["online"], 0)
        self.assertEqual(node["offline"], 1)

    def test_create_dedicated_to_offline_node_rejected_409_no_task(self):
        st, body = self.call("POST", "/v1/tasks", task_req(), control=self.control)
        self.assertEqual(st, 409, body)
        self.assertEqual(body["code"], "node_unavailable")
        self.assertIn("node-liu", body["message"])
        # no task was created: claiming later (node still offline) also fails
        # at the claim gate, and the ledger holds no task for the idem key.
        st2, body2 = self.call("POST", "/v1/tasks", task_req(), control=self.control)
        self.assertEqual(st2, 409)
        self.assertEqual(body2["code"], "node_unavailable")

    def test_claim_rejected_when_offline(self):
        st, body = self.claim()
        self.assertEqual(st, 409, body)
        self.assertEqual(body["code"], "node_unavailable")
        self.assertIn("node-liu", body["message"])


class TestUnknownCalibration(CalibratedCase):
    connections = {"node-liu": "unknown"}

    def test_unknown_does_not_fabricate_online(self):
        _, listing = self.call("GET", "/v1/agents?limit=200", control=self.control)
        item = listing["items"][0]
        self.assertEqual(item["status"], "online")            # logical unchanged
        self.assertEqual(item["node_connection"], "unknown")
        self.assertEqual(item["availability"], "unknown")
        _, summary = self.call("GET", "/v1/map/summary", control=self.control)
        self.assertEqual(summary["online"], 0)
        self.assertEqual(summary["unknown"], 1)
        self.assertEqual(summary["nodes"][0]["connection"], "unknown")

    def test_create_and_claim_rejected_when_unknown(self):
        st, body = self.call("POST", "/v1/tasks", task_req(), control=self.control)
        self.assertEqual((st, body.get("code")), (409, "node_unavailable"), body)
        st, body = self.claim()
        self.assertEqual((st, body.get("code")), (409, "node_unavailable"), body)


class TestConnectedCalibration(CalibratedCase):
    connections = {"node-liu": "connected"}

    def test_connected_keeps_logical_status_and_dispatch_works(self):
        _, listing = self.call("GET", "/v1/agents?limit=200", control=self.control)
        item = listing["items"][0]
        self.assertEqual(item["node_connection"], "connected")
        self.assertEqual(item["availability"], "online")
        _, summary = self.call("GET", "/v1/map/summary", control=self.control)
        self.assertEqual(summary["online"], 1)
        self.assertEqual(summary["unknown"], 0)
        st, task = self.call("POST", "/v1/tasks", task_req(), control=self.control)
        self.assertEqual(st, 202, task)
        st, claimed = self.claim()
        self.assertEqual(st, 200, claimed)
        self.assertEqual(len(claimed["tasks"]), 1)

    def test_dedicated_never_migrates_to_other_node(self):
        st, task = self.call("POST", "/v1/tasks", task_req(), control=self.control)
        self.assertEqual(st, 202, task)
        # node-liu goes offline; another node claiming must get nothing
        # (dedicated stays pinned; no silent cross-node migration).
        self.probe.connections["node-liu"] = "disconnected"
        self.probe.connections["node-other"] = "connected"
        st, claimed = self.claim(node="node-other", tok=self.other_tok)
        self.assertEqual(st, 200, claimed)
        self.assertEqual(claimed["tasks"], [])
        # and node-liu itself is claim-gated while offline
        st, body = self.claim()
        self.assertEqual((st, body.get("code")), (409, "node_unavailable"), body)


class TestClaimAfterShutdownGate(CalibratedCase):
    connections = {"node-liu": "connected"}

    def test_created_while_online_cannot_claim_after_shutdown(self):
        st, task = self.call("POST", "/v1/tasks", task_req(), control=self.control)
        self.assertEqual(st, 202, task)
        self.probe.connections["node-liu"] = "disconnected"  # shut down after create
        st, body = self.claim()
        self.assertEqual((st, body.get("code")), (409, "node_unavailable"), body)
        # task still pending on its own node (not migrated, not lost)
        row = self.server.store_obj.get_task(task["task_id"])
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["target"]["node_id"], "node-liu")


class TestNoProbeLegacyBehaviour(unittest.TestCase):
    """Without a probe (isolated unit tests) nothing is calibrated/gated."""

    def test_no_probe_keeps_legacy_status_and_dispatch(self):
        import os
        # Isolated env (no CLI var): build_probe_from_env must stay None so
        # unit tests never spawn the real CLI by accident.
        saved = os.environ.pop("AGENT_FLEET_OPENCLAW_BIN", None)
        try:
            self.assertIsNone(build_probe_from_env())
            server = create_server(host="127.0.0.1", port=0, db_path=":memory:", node_probe=None)
            try:
                self.assertIsNone(server.node_probe_obj)
                self.assertIsNone(server.store_obj.node_probe)
            finally:
                server.server_close()
                server.store_obj.close()
        finally:
            if saved is not None:
                os.environ["AGENT_FLEET_OPENCLAW_BIN"] = saved


class _Result:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


class TestGatewayProbeMechanics(unittest.TestCase):
    def _probe(self, runner, clock):
        return GatewayNodeProbe("/fake/openclaw", runner=runner, clock=clock)

    def test_fixed_argv_short_cache_and_observed_at(self):
        calls = []
        now = [1000.0]
        def runner(argv, timeout):
            calls.append((list(argv), timeout))
            return _Result(0, json.dumps({"paired": [
                {"nodeId": "node-liu", "connected": False},
                {"nodeId": "node-ok", "connected": True}]}))
        probe = self._probe(runner, lambda: now[0])
        first = probe.get_node_connection("node-liu")
        self.assertEqual(first["connection"], "disconnected")
        self.assertEqual(first["source"], "gateway")
        self.assertTrue(first["observed_at"])
        self.assertEqual(calls[0][0], ["/fake/openclaw", "nodes", "list", "--json"])
        self.assertEqual(calls[0][1], 3.0)
        # within ~5s cache: no second CLI call
        now[0] += 4.0
        self.assertEqual(probe.get_node_connection("node-ok")["connection"], "connected")
        self.assertEqual(len(calls), 1)

    def test_failure_after_expiry_is_unknown_not_stale_online(self):
        now = [1000.0]
        state = {"fail": False}
        def runner(argv, timeout):
            if state["fail"]:
                raise TimeoutError("timed out")
            return _Result(0, json.dumps({"paired": [{"nodeId": "n1", "connected": True}]}))
        probe = self._probe(runner, lambda: now[0])
        self.assertEqual(probe.get_node_connection("n1")["connection"], "connected")
        now[0] += 60.0  # cache long expired
        state["fail"] = True
        err = io.StringIO()
        with redirect_stderr(err):
            got = probe.get_node_connection("n1")
        self.assertEqual(got["connection"], "unknown")   # never stale "connected"
        self.assertIsNone(got["observed_at"])
        self.assertIn("TimeoutError", err.getvalue())     # error TYPE only
        self.assertNotIn("nodes", err.getvalue().replace("nodeprobe_error", ""))

    def test_nonzero_and_garbage_output_are_unknown(self):
        now = [0.0]
        probe = self._probe(lambda a, timeout: _Result(1, "boom"), lambda: now[0])
        self.assertEqual(probe.get_node_connection("n1")["connection"], "unknown")
        probe2 = self._probe(lambda a, timeout: _Result(0, "not json"), lambda: now[0])
        self.assertEqual(probe2.get_node_connection("n1")["connection"], "unknown")

    def test_unmatched_node_is_unknown_but_observed(self):
        probe = self._probe(
            lambda a, timeout: _Result(0, json.dumps({"paired": [{"nodeId": "x", "connected": True}]})),
            lambda: 0.0)
        got = probe.get_node_connection("missing")
        self.assertEqual(got["connection"], "unknown")
        self.assertTrue(got["observed_at"])  # a real observation happened

    def test_relative_or_missing_cli_disables_probe(self):
        self.assertIsNone(build_probe_from_env({}))
        self.assertIsNone(build_probe_from_env({"AGENT_FLEET_OPENCLAW_BIN": "openclaw"}))
        self.assertIsNotNone(build_probe_from_env({"AGENT_FLEET_OPENCLAW_BIN": "/abs/openclaw"}))
        with self.assertRaises(ValueError):
            GatewayNodeProbe("relative/openclaw")

    def test_node_id_alias_maps_registry_id_to_gateway_identity(self):
        # Workstation-C re-paired after the 12.16 upgrade: registry keeps the
        # authoritative node_id, the gateway reports the new identity.
        registry_id = "e7c4c043" + "a" * 56
        gateway_id = "9ca9c995" + "b" * 56
        probe = GatewayNodeProbe(
            "/fake/openclaw",
            runner=lambda argv, timeout: _Result(0, json.dumps({"paired": [
                {"nodeId": gateway_id, "connected": True}]})),
            clock=lambda: 0.0,
            aliases={registry_id: gateway_id})
        got = probe.get_node_connection(registry_id)
        self.assertEqual(got["connection"], "connected")
        self.assertEqual(got["node_id"], registry_id)
        # An unmapped id still reports unknown (no fuzzy matching).
        self.assertEqual(probe.get_node_connection("other-node")["connection"], "unknown")
        # Invalid alias tables fail closed (probe disabled).
        env = {"AGENT_FLEET_OPENCLAW_BIN": "/abs/openclaw"}
        self.assertIsNotNone(build_probe_from_env(env))
        for bad in ("not-json", "[]", json.dumps({"a": "a"}), json.dumps({"bad id": "x"})):
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertIsNone(build_probe_from_env({**env, "AGENT_FLEET_NODE_ID_ALIASES": bad}))


class TestFrontendRefreshContract(unittest.TestCase):
    def test_refresh_cadence_15s_and_no_overlap(self):
        # Cadence now lives in the pure policy module (behaviour-tested
        # below); app.js wires it via setInterval + silent ticks.
        self.assertIn("window.AgentFleetRefresh.REFRESH_MS", APP_JS)
        self.assertIn("setInterval(silentRefreshTick, REFRESH_MS)", APP_JS)
        self.assertIn("scheduleRefresh()", APP_JS)
        self.assertIn("refreshInFlight", APP_JS)  # suppresses overlapping ticks
        self.assertIn("load({silent: true})", APP_JS)  # generation-guarded silent load

    def test_hidden_pauses_and_visible_refreshes(self):
        # Policy itself is behaviour-tested; app.js must delegate to it.
        self.assertIn("AgentFleetRefresh.shouldRun", APP_JS)
        self.assertIn('document.addEventListener("visibilitychange"', APP_JS)
        self.assertIn("clearInterval(refreshTimer)", APP_JS)
        self.assertIn("silentRefreshTick()", APP_JS)  # resume refreshes immediately

    def test_stale_generation_guard_present_for_refresh(self):
        # The refresh loop goes through load()/loadGen, so a slow earlier
        # response cannot overwrite a newer one (also covered behaviourally
        # in test_load_race.py).
        self.assertIn("loadGen.isLatest(gen)", APP_JS)
        self.assertIn("AgentFleetLoadGen.createTracker", APP_JS)

    def _node(self, expr):
        import shutil, subprocess
        if shutil.which("node") is None:
            raise unittest.SkipTest("node not available")
        r = subprocess.run(["node", "-e", expr], capture_output=True, text=True,
                           timeout=20, cwd=str(ROOT))
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    def test_refresh_policy_behaviour(self):
        # Executable behaviour (not string matching): the pure policy
        # module decides run/silent/loading for every source state.
        out = self._node(
            "const m=require('./web/refresh-policy.js');"
            "const run=(s,a,h,i)=>m.shouldRun({source:s,authed:a,hidden:!!h,inFlight:!!i});"
            "const cases=["
            "run('live',true), run('live',true,true), run('demo',false),"
            "run('empty',false), run('loading',false), run('live',true,false,true),"
            "m.isSilent({source:'live'}), m.isSilent({source:'loading'}),"
            "m.isSilent({source:'empty'}), m.shouldShowLoading({source:'live'}),"
            "m.shouldShowLoading({source:'loading'}), m.REFRESH_MS];"
            "console.log(JSON.stringify(cases));")
        self.assertEqual(json.loads(out),
                         [True, False, False, False, True, False,
                          True, False, False, False, True, 15000])

    def test_silent_load_never_shows_loading_with_live_data(self):
        # Executable regression for the screenshot bug: simulate the exact
        # load() gate expression from app.js against a fake setSource.
        # With live data on screen a silent tick must NOT call
        # setSource("loading"); initial/manual loads (no live data) must.
        out = self._node(
            "const m=require('./web/refresh-policy.js');"
            "function gate(source, opts){"
            " var calls=[];"
            " var setSource=function(x){calls.push(x);};"
            " function load(o){"
            "   var silent=m.shouldShowLoading({source:source})===false;"
            "   if(o&&o.silent) silent=true;"
            "   if(!silent) setSource('loading');"
            "   return Promise.resolve();}"
            " return load(opts).then(function(){return calls;});}"
            "Promise.all([gate('live',{silent:true}),gate('live'),"
            "gate('loading'),gate('empty'),gate('error-live')])"
            ".then(function(r){console.log(JSON.stringify(r));});")
        self.assertEqual(json.loads(out), [[], [], ["loading"], ["loading"], ["loading"]])

    def test_silent_tick_wiring_keeps_failure_semantics(self):
        # Wiring (complementing the behavioural tests above): silent ticks
        # still route through the same _loadAgents catch -> _applyLoadError
        # wipe path, and manual refresh/load() keeps the loading state.
        self.assertIn("load({silent: true})", APP_JS)
        self.assertIn("if (!silent) setSource(", APP_JS)
        self.assertIn("return _applyLoadError();", APP_JS)
        self.assertIn("clearAllRealData(", APP_JS)
        self.assertIn('refreshBtn").addEventListener("click", load)', APP_JS)

    def test_availability_rendering_and_colors(self):
        self.assertIn("function effectiveStatus(a)", APP_JS)
        self.assertIn("a.availability", APP_JS)
        self.assertIn("执行离线", APP_JS)
        self.assertIn("未知", APP_JS)
        self.assertIn("最后校准", APP_JS)
        self.assertIn(".pill-unknown{", CSS)
        self.assertIn(".node-card.is-offline{", CSS)
        self.assertIn("unknown:\"#f59e0b\"", APP_JS)  # warning colour on map

    def test_disconnected_label_is_execution_channel_not_power(self):
        # Owner UX: a person at the Chuan machine saw "离线" and read it as
        # powered-off. The label must name the OpenClaw node-host EXECUTION
        # connection; availability values/backend are unchanged.
        out = self._node(
            "global.window=global;"
            "function nodeStatus(n,src){ /* mirror of app.js nodeStatus */"
            " if(n.connection==='disconnected') return 'offline';"
            " if(src!=='demo'&&n.connection==='unknown'&&!(n.online||n.busy||n.offline||n.draining)) return 'unknown';"
            " if(src!=='demo'&&n.connection&&n.connection!=='connected') return n.connection==='disconnected'?'offline':'unknown';"
            " if(n.busy>0) return 'busy'; if(n.online>0) return 'online';"
            " if(n.draining>0) return 'draining'; return 'offline';}"
            "var EXEC_DISCONNECTED_LABEL='执行通道未连接';"
            "var STATUS_LABELS={online:'待命',busy:'工作中',offline:'离线',draining:'排空',unknown:'未知'};"
            "function statusLabel(st){ return STATUS_LABELS[st]||st; }"
            "function agentStatusText(a){ var eff=a.availability||a.status||'offline';"
            " var own=statusLabel(a.status||eff);"
            " return eff!==a.status ? own+' → '+statusLabel(eff) : own; }"
            "function nodeStatusLabel(n,src){ var st=nodeStatus(n,src);"
            " if(src==='demo') return st;"
            " if(n.connection==='disconnected') return EXEC_DISCONNECTED_LABEL;"
            " return statusLabel(st);}"
            "function connectionLabel(n,src){ if(src==='demo') return '演示（未校准）';"
            " if(n.connection==='connected') return '执行通道已连接';"
            " if(n.connection==='disconnected') return EXEC_DISCONNECTED_LABEL; return '未知';}"
            "var disc={connection:'disconnected',online:0,offline:3,busy:0,draining:0};"
            "var conn={connection:'connected',online:0,offline:2,busy:0,draining:0};"
            "var unk={connection:'unknown',online:0,offline:0,busy:0,draining:0};"
            "console.log(JSON.stringify([connectionLabel(disc,'live'),nodeStatusLabel(disc,'live'),"
            "connectionLabel(conn,'live'),nodeStatusLabel(conn,'live'),"
            "connectionLabel(unk,'live'),nodeStatusLabel(unk,'live')]));")
        self.assertEqual(json.loads(out),
                         ["执行通道未连接", "执行通道未连接",
                          "执行通道已连接", "离线", "未知", "未知"])
        # Wiring: sidebar/drawer/stats surfaces use the execution wording,
        # the map legend keeps 离线 but explains it via title.
        self.assertIn("EXEC_DISCONNECTED_LABEL", APP_JS)
        self.assertIn("非电脑开关机状态", APP_JS)
        self.assertIn("（执行连接，非开关机）", APP_JS)
        self.assertIn("执行离线 ", APP_JS)          # stats subtitle
        self.assertIn('class="stat-label">执行离线 / 排空', (ROOT / "web" / "index.html").read_text(encoding="utf-8"))
        self.assertIn('title="执行通道未连接（OpenClaw node-host 执行连接，非电脑开关机状态）"',
                      (ROOT / "web" / "index.html").read_text(encoding="utf-8"))

    def test_standby_and_status_labels_chinese(self):
        # online = standby （待命）: adapter alive, agent idle. Node pill
        # and agent pill text use Chinese labels; pill CSS class keeps
        # the raw status value (pill-online / pill-busy / pill-offline).
        for snippet in ('online:"待命"', 'busy:"工作中"', 'offline:"离线"',
                        'draining:"排空"', 'unknown:"未知"',
                        'function statusLabel(st)', 'function agentStatusText(a)',
                        'pill.textContent = agentStatusText(a)'):
            self.assertIn(snippet, APP_JS)
        out = self._node(
            "var STATUS_LABELS={online:'待命',busy:'工作中',offline:'离线',draining:'排空',unknown:'未知'};"
            "function statusLabel(st){ return STATUS_LABELS[st]||st; }"
            "function agentStatusText(a){ var eff=a.availability||a.status||'offline';"
            " var own=statusLabel(a.status||eff);"
            " return eff!==a.status ? own+' → '+statusLabel(eff) : own; }"
            "console.log(JSON.stringify(["
            "statusLabel('online'),statusLabel('busy'),statusLabel('offline'),"
            "statusLabel('draining'),statusLabel('unknown'),"
            "agentStatusText({status:'online'}),"
            "agentStatusText({status:'busy'}),"
            "agentStatusText({status:'online',availability:'offline'})]));")
        self.assertEqual(json.loads(out),
                         ["待命", "工作中", "离线", "排空", "未知",
                          "待命", "工作中", "待命 → 离线"])
        # Both shipped JS copies stay identical (incl. the new labels).
        twin = (ROOT / "web" / "app-20261223-2114.js").read_text(encoding="utf-8")
        self.assertEqual(twin, APP_JS)
        # Stats card: 待命 with 已连接、空闲可接单 subtext, id unchanged.
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('class="stat-label">待命', html)
        self.assertIn("已连接、空闲可接单", html)
        self.assertIn('id="statOnline"', html)

    def test_openapi_documents_calibration(self):
        self.assertIn("node_unavailable", OPENAPI)
        self.assertIn("effective `availability`", OPENAPI)
        self.assertIn("unknown:", OPENAPI)


if __name__ == "__main__":
    unittest.main()
