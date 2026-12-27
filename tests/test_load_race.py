"""Load-generation race regression tests (post-login first-load 401).

Root cause guarded here: the initial unauthenticated load resolves slowly
(401 -> demo/error-live) AFTER a successful login start a newer load, and
the stale catch overwrote the live state. The fix: every load claims a
generation id and only the latest may apply; login success goes through
refreshSessionThenLoad(); a post-login 401 gets exactly one bounded retry
after re-confirming the session.

Behavioural core is exercised against the pure web/load-generation.js via
Node (same pattern as TestSourceStateDecision); static contracts assert the
wiring in web/app.js and web/index.html.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")


def node(expr):
    if shutil.which("node") is None:
        raise unittest.SkipTest("node not available")
    r = subprocess.run(["node", "-e", expr], capture_output=True, text=True,
                       timeout=20, cwd=str(ROOT))
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


class TestLoadGenerationBehaviour(unittest.TestCase):
    def test_stale_generation_cannot_apply(self):
        # Simulate: initial load (gen A) in flight, login starts load B,
        # B finishes first (live), then A resolves late (401/demo path).
        # Only the latest generation may apply -> A must be rejected.
        out = node(
            "const m=require('./web/load-generation.js');"
            "const t=m.createTracker();"
            "const a=t.next(); const b=t.next();"
            "console.log(JSON.stringify({aLatest:t.isLatest(a),bLatest:t.isLatest(b),cur:t.currentId()}));")
        got = json.loads(out)
        self.assertEqual(got, {"aLatest": False, "bLatest": True, "cur": 2})

    def test_generation_monotonic(self):
        out = node(
            "const m=require('./web/load-generation.js');"
            "const t=m.createTracker();"
            "[t.next(),t.next(),t.next()].forEach(function(x){console.log(x)});")
        self.assertEqual(out.splitlines(), ["1", "2", "3"])

    def test_retry401_bounded_once(self):
        out = node(
            "const m=require('./web/load-generation.js');"
            "const cases=["
            "{status:401,authed:true,retried:false},"
            "{status:401,authed:true,retried:true},"
            "{status:401,authed:false,retried:false},"
            "{status:500,authed:true,retried:false},"
            "{status:200,authed:true,retried:false},"
            "{status:401,authed:true},"
            "{}];"
            "cases.forEach(function(c){console.log(m.shouldRetry401(c))});")
        self.assertEqual(out.splitlines(),
                         ["true", "false", "false", "false", "false", "true", "false"])


class TestLoadRaceStaticContract(unittest.TestCase):
    def test_load_has_generation_guard(self):
        for marker in ("AgentFleetLoadGen.createTracker", "loadGen.next()",
                       "loadGen.isLatest(gen)", "_loadAgents(gen",
                       "shouldRetry401", "refreshSession()"):
            self.assertIn(marker, APP_JS, marker)
        # stale success AND stale failure must both be dropped before apply
        self.assertIn("if (!loadGen.isLatest(gen)){ /* superseded", APP_JS)
        self.assertIn("if (!loadGen.isLatest(gen)){ return; } /* stale failure", APP_JS)

    def test_login_success_uses_refresh_session_then_load(self):
        # Locate the login success handler and require the session-refreshing
        # reload (not a bare load()) after the login toast.
        idx = APP_JS.index("登录成功，正在加载真实数据")
        window = APP_JS[idx: idx + 600]
        self.assertIn("refreshSessionThenLoad()", window)
        self.assertNotIn("refreshAuthUI(); loadPermissions(); load();", window)

    def test_retry_is_bounded_and_single(self):
        # retried=false is the legitimate first attempt inside load(); the
        # retry path passes true exactly once and never resets the flag.
        self.assertEqual(APP_JS.count("_loadAgents(gen, false)"), 1)  # in load()
        self.assertEqual(APP_JS.count("_loadAgents(gen, true)"), 1)   # single retry
        self.assertEqual(APP_JS.count("shouldRetry401({"), 1)     # single gate

    def test_generation_module_served(self):
        self.assertIn("/assets/load-generation.js", INDEX_HTML)
        self.assertLess(INDEX_HTML.index("source-state.js"),
                        INDEX_HTML.index("load-generation.js"))
        self.assertLess(INDEX_HTML.index("load-generation.js"),
                        INDEX_HTML.index("/assets/app-20261223-2114.js"))

    def test_fetchjson_preserves_status_for_retry_gate(self):
        self.assertIn('e.status = r.status', APP_JS)
        self.assertIn("err && err.status", APP_JS)


if __name__ == "__main__":
    unittest.main()
