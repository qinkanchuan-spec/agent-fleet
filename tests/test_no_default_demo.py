"""Owner directive regression tests: NO default demo fallback.

The official console must never render fictional DEMO_AGENTS unless the
operator explicitly opts in with ?demo=1:
  - unauthenticated  -> empty state (+ login overlay), useDemo=false
  - API failure      -> error/empty state, never auto-switch to demo
  - authed-ok        -> live wins even when ?demo=1 is present
  - ?demo=1 opt-in   -> demo allowed, prominently badged, writes disabled
Behavioural cases run against web/source-state.js via Node; static
contracts pin the wiring in web/app.js / web/index.html.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")


def node_cases(cases):
    if shutil.which("node") is None:
        raise unittest.SkipTest("node not available")
    script = ("const s=require('./web/source-state.js');"
              "const cases=" + json.dumps(cases) + ";"
              "cases.forEach(function(c){console.log(JSON.stringify(s.decideSource(c)));});")
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                       timeout=20, cwd=str(ROOT))
    assert r.returncode == 0, r.stderr
    return [json.loads(x) for x in r.stdout.strip().splitlines() if x.strip()]


class TestNoDefaultDemoBehaviour(unittest.TestCase):
    def test_unauthenticated_is_empty_never_demo(self):
        got = node_cases([
            {"authed": False, "outcome": "ok", "count": 0},
            {"authed": False, "outcome": "ok", "count": 5},
            {"authed": False, "outcome": "error", "count": 0},
            {"authed": False, "outcome": "error"},
            {},
        ])
        for g in got:
            self.assertEqual(g, {"source": "empty", "useDemo": False,
                                 "canWrite": False, "empty": True,
                                 "reason": "unauthenticated"}, g)

    def test_authed_failure_is_error_never_demo(self):
        got = node_cases([{"authed": True, "outcome": "error", "count": 0}])
        self.assertEqual(got[0]["source"], "error-live")
        self.assertFalse(got[0]["useDemo"])
        self.assertFalse(got[0]["canWrite"])

    def test_demo_only_on_explicit_opt_in(self):
        got = node_cases([
            {"authed": False, "outcome": "ok", "count": 0, "demo": True},
            {"authed": False, "outcome": "error", "count": 0, "demo": True},
            {"authed": True, "outcome": "error", "count": 0, "demo": True},
        ])
        for g in got:
            self.assertEqual(g["source"], "demo", g)
            self.assertTrue(g["useDemo"])
            self.assertFalse(g["canWrite"])
            self.assertEqual(g["reason"], "explicit-demo-opt-in")

    def test_live_wins_over_demo_opt_in(self):
        got = node_cases([
            {"authed": True, "outcome": "ok", "count": 0, "demo": True},
            {"authed": True, "outcome": "ok", "count": 3, "demo": True},
        ])
        self.assertEqual(got[0]["source"], "live")
        self.assertFalse(got[0]["useDemo"])
        self.assertTrue(got[0]["canWrite"])
        self.assertEqual(got[1]["source"], "live")
        self.assertFalse(got[1]["useDemo"])


class TestNoDefaultDemoStaticContract(unittest.TestCase):
    def test_demo_optin_flag_parsing(self):
        # Default off; only the literal ?demo=1 enables it.
        self.assertIn('get("demo") === "1"', APP_JS)
        self.assertIn("demoOptIn = false;\n  try { demoOptIn", APP_JS)

    def test_no_default_demo_application_paths(self):
        # success path: demo only via decideSource demo branch, else empty
        self.assertIn('if (d.source === "demo"){ applyData(DEMO_AGENTS.slice(), "demo"); return; }', APP_JS)
        self.assertIn('applyData([], "empty")', APP_JS)
        # failure path: never the old auto-switch toast
        self.assertNotIn("切换到演示数据", APP_JS)
        self.assertNotIn("已切换到演示数据 / Demo", APP_JS)
        # DEMO_AGENTS may be rendered in exactly the two guarded branches
        self.assertEqual(APP_JS.count("applyData(DEMO_AGENTS.slice(), \"demo\")"), 2)

    def test_demo_badged_prominently(self):
        self.assertIn("演示数据 / Demo（非真实）", APP_JS)
        self.assertIn("演示模式（?demo=1", APP_JS)
        self.assertIn("非真实注册表", APP_JS)

    def test_login_overlay_suppressed_only_for_optin_demo(self):
        self.assertIn("!hasAuth() && !injected && !demoOptIn", APP_JS)

    def test_index_default_has_no_demo_badge(self):
        # static initial markup must not present demo as the default source
        self.assertNotIn('class="badge badge-demo">演示链路', INDEX_HTML)
        self.assertIn("未登录时仅显示空状态，不展示任何虚构节点数据", INDEX_HTML)

    def test_demo_only_controls_hidden_by_default(self):
        # The 演示派单 button lives in a .demo-only wrapper hidden in the
        # static DOM (default page: unauthenticated empty state).
        self.assertIn('class="side-foot demo-only hidden" id="demoActionWrap"', INDEX_HTML)
        self.assertIn('id="demoActionBtn"', INDEX_HTML)
        # JS reveals .demo-only elements ONLY in the explicit ?demo=1 demo
        # state (wired into refreshAuthUI, which runs on every applyData).
        self.assertIn('querySelectorAll(".demo-only")', APP_JS)
        self.assertIn('el.classList.toggle("hidden", !(demoOptIn && state.source === "demo"))', APP_JS)
        # Clicking is inert outside the opt-in demo state.
        self.assertIn('if (demoOptIn && state.source === "demo") toast("演示派单', APP_JS)


if __name__ == "__main__":
    unittest.main()
