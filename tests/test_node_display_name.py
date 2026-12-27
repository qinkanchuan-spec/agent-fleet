"""Node display name + full node detail / map satellite tests.

Backend: AgentCard.node_display_name accepted (schema+store), validated
(non-empty string, <=64), derived into /v1/map/summary nodes[].node_display_name.
Frontend: sidebar/map titles prefer the machine name (never the long
node_id as heading), drawer lists ALL agents of a node with search+status
filter+pagination, map satellites carry agent display names, hover shows a
tooltip, selected node's satellites highlight while others fade.
"""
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
from agent_fleet.store import card_hash  # noqa: E402

APP_JS = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
SCHEMA = json.loads((ROOT / "docs" / "schemas" / "agentcard.schema.json").read_text())
OPENAPI = (ROOT / "docs" / "api" / "openapi.yaml").read_text()


def make_card(agent_id, node_id="node-long-identifier-42", machine=None, status="online"):
    card = {
        "agent_id": agent_id, "node_id": node_id, "mode": "dedicated",
        "capabilities": ["research"], "memory_scope": "node-local",
        "status": status, "version": "card-v1",
        "updated_at": "2026-01-01T00:00:00Z", "display_name": "Agent " + agent_id,
    }
    if machine:
        card["node_display_name"] = machine
    card["card_hash"] = card_hash(card)
    return card


class NodeNameCase(unittest.TestCase):
    def setUp(self):
        self.server = create_server(host="127.0.0.1", port=0, db_path=":memory:")
        self.port = self.server.server_address[1]
        self.ctrl = self.server.dev_tokens["control"]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown(); self.server.server_close()
        try: self.server.store_obj.close()
        except Exception: pass

    def call(self, method, path, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Authorization", "Bearer " + self.ctrl)
        if body is not None: req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")


class TestNodeDisplayNameBackend(NodeNameCase):
    def test_schema_declares_optional_field(self):
        props = SCHEMA["properties"]
        self.assertIn("node_display_name", props)
        self.assertEqual(props["node_display_name"]["maxLength"], 64)
        self.assertNotIn("node_display_name", SCHEMA["required"])  # optional

    def test_register_and_map_summary_derives_machine_name(self):
        st, c1 = self.call("POST", "/v1/agents", make_card("agent-a-01", machine="node-a"))
        self.assertEqual(st, 201, c1)
        self.assertEqual(c1["node_display_name"], "node-a")
        # second card on same node without the field: summary still derives node-a
        st, c2 = self.call("POST", "/v1/agents", make_card("agent-a-02", status="busy"))
        self.assertEqual(st, 201, c2)
        st, summary = self.call("GET", "/v1/map/summary")
        self.assertEqual(st, 200)
        node = summary["nodes"][0]
        self.assertEqual(node["node_id"], "node-long-identifier-42")
        self.assertEqual(node["node_display_name"], "node-a")
        self.assertEqual(node["registered_total"], 2)

    def test_map_summary_null_when_undeclared(self):
        st, _ = self.call("POST", "/v1/agents", make_card("agent-b-01"))
        self.assertEqual(st, 201)
        _, summary = self.call("GET", "/v1/map/summary")
        self.assertIsNone(summary["nodes"][0]["node_display_name"])

    def test_invalid_node_display_name_rejected(self):
        for bad in ("", "   ", "x" * 65, 123, None):
            card = make_card("agent-c-01")
            card["node_display_name"] = bad
            card["card_hash"] = card_hash(card)
            st, body = self.call("POST", "/v1/agents", card)
            self.assertEqual(st, 400, (bad, body))

    def test_openapi_documents_field(self):
        self.assertIn("node_display_name:", OPENAPI)
        self.assertIn("Human-friendly machine label", OPENAPI)


class TestNodeDetailFrontendContract(unittest.TestCase):
    def test_sidebar_title_prefers_machine_name(self):
        self.assertIn("n.node_display_name && a.node_display_name", APP_JS)  # summarize derive
        self.assertIn("function nodeTitle(n)", APP_JS)
        self.assertIn("esc(title)", APP_JS)  # sidebar heading uses title
        # no truncated preview list / long-id heading remains
        self.assertNotIn("slice(0,3)", APP_JS)
        self.assertNotIn('"<h4>" + esc(n.node_id)', APP_JS)

    def test_drawer_lists_all_agents_with_search_and_pagination(self):
        for marker in ("drawerAgentList", "drawerSearch", "drawerStatus",
                       "drawerPrevBtn", "drawerNextBtn", "drawerFilteredAgents",
                       "DRAWER_PAGE = 20", "renderDrawerAgents"):
            self.assertIn(marker, APP_JS, marker)
        # stats block: machine name, node_id secondary, totals by status
        for marker in ("机器名", "node_id</dt>", "智能体总数", "待命 / 工作中", "执行离线 / 排空"):
            self.assertIn(marker, APP_JS, marker)
        # every agent row shows title, agent_id, status, mode, capabilities
        # (rows now render via textContent DOM nodes, incl. "查看详情" hint)
        for marker in ("agentTitle(a)", "智能体详情：", "a.capabilities", "查看详情 → 当前工作 / 对话任务"):
            self.assertIn(marker, APP_JS, marker)

    def test_map_satellites_are_agents_with_highlight_and_tooltip(self):
        for marker in ("agentTitle:agentTitle(ag)", "mapTip", "showMapTip",
                       "hitAt(", "dimmed"):
            self.assertIn(marker, APP_JS, marker)
        # main labels use machine title, never raw node id tiling
        self.assertIn("ctx.fillText(s.title || s.node", APP_JS)
        # satellite hover shows display name; node hover shows machine name+count
        self.assertIn('esc(h.title)', APP_JS)
        self.assertIn("点击查看详情", APP_JS)
        # tooltip element exists in DOM
        self.assertIn('id="mapTip"', INDEX_HTML)

    def test_register_form_accepts_machine_name(self):
        self.assertIn('name="node_display_name"', INDEX_HTML)
        self.assertIn("card.node_display_name", APP_JS)

    def test_sidebar_card_shows_no_long_node_id(self):
        # Owner directive: sidebar default cards show machine name + status +
        # agent count ONLY. The long node_id must not appear as a sub-line
        # (or heading) on cards; it lives solely in the detail drawer.
        self.assertNotIn("node-subid", APP_JS)
        css = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")
        self.assertNotIn("node-subid", css)
        # card body is exactly: title pill + agent count line (no sub variable)
        self.assertNotIn("var sub =", APP_JS)
        self.assertIn('"<p>智能体 " + n.registered_total', APP_JS)
        # ...while the drawer still surfaces the full node_id as detail text
        self.assertIn('"<dt>node_id</dt><dd>" + esc(n.node_id) + "</dd>"', APP_JS)
        self.assertIn('class=\'drawer-subid\'', APP_JS) or self.assertIn("drawer-subid", APP_JS)

    def test_drawer_clicks_not_intercepted_by_glass_layers(self):
        # E2E regression: drawer close visible but covered by glass pseudo
        # layers (position:fixed .drawer beat .glass position, auto z-index
        # button lost to ::before/::after). Rules must hold in CSS:
        css = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")
        # decorative layers are never hit targets (even if later rules reset)
        self.assertIn(".glass::before,.glass::after,.node-card::before,.agent-row::before{pointer-events:none!important}", css)
        # drawer interactive content stacks strictly above pseudo layers (z 0)
        self.assertIn("#drawerClose{z-index:3;pointer-events:auto}", css)
        self.assertIn("#drawerBody{position:relative;z-index:2;pointer-events:auto}", css)
        self.assertIn("#drawerBody input,#drawerBody select,#drawerBody button{pointer-events:auto}", css)
        # generic glass-panel interactives are clickable
        self.assertIn(".glass button,.glass input,.glass select,.glass textarea,.glass a{pointer-events:auto}", css)
        # close button has an explicit, sized hit area
        m = __import__("re").search(r"\.drawer-close\{([^}]*)\}", css)
        self.assertIsNotNone(m)
        self.assertIn("z-index:3", m.group(1))
        self.assertIn("min-width:36px", m.group(1))
        self.assertIn("min-height:36px", m.group(1))

    def test_sidebar_search_matches_machine_name(self):
        self.assertIn('n.node_display_name||""', APP_JS)

    def test_no_real_node_ids_hardcoded_in_frontend(self):
        # frontend must consume control-plane data only; demo opt-in ids aside,
        # the machine-one/machine-two names arrive via AgentCard fields, not literals.
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        for literal in ("machine-one", "machine-two"):
            self.assertNotIn(literal, js)


if __name__ == "__main__":
    unittest.main()
