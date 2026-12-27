"""Logout cleanup regression tests (E2E findings).

After logout the map/stats went empty but drawerBody, taskDetail, audit
results, bulk status/results and one-time commands kept showing the
previous session's real data (visible again after tab switches), and bulk
query surfaced a stray 404 toast from a stale batch id. Also covers the
drawer close-button coverage regression.

Static-contract style (same as other UI tests): pins the cleanup wiring in
web/app.js and the drawer layering guards in web/styles.css.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
CSS = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")


def fn_body(name):
    """Return the brace-balanced body text of `function name(...)`."""
    i = APP_JS.index("function " + name + "(")
    j = APP_JS.index("{", i)
    depth = 0
    for k in range(j, len(APP_JS)):
        if APP_JS[k] == "{":
            depth += 1
        elif APP_JS[k] == "}":
            depth -= 1
            if depth == 0:
                return APP_JS[j:k]
    raise AssertionError("unbalanced: " + name)


class TestLogoutCleanup(unittest.TestCase):
    def test_clear_all_real_data_clears_every_surface(self):
        body = fn_body("clearAllRealData")
        # drawer closed AND emptied
        self.assertIn("closeDrawer(true)", body)
        # task / audit / bulk result surfaces reset to placeholders
        for marker in ('"taskDetail"', '"auditList"', '"bulkStatusList"',
                       '"taskResult"', '"registerResult"', '"bulkResult"',
                       '"bulkRevokeResult"'):
            self.assertIn(marker, body, marker)
        # sensitive pointers + inputs cleared
        for marker in ('"taskIdInput"', '"auditTaskIdInput"', '"bulkBatchIdInput"',
                       'removeItem("af-last-task-id")', 'bulkBatchId = ""'):
            self.assertIn(marker, body, marker)
        # one-time join commands purged via the bulk module
        self.assertIn('bulkClearSecrets(reason)', body)
        # back to overview so nothing stale is visible on any tab
        self.assertIn('switchToTab("overview")', body)

    def test_close_drawer_can_empty_body(self):
        body = fn_body("closeDrawer")
        self.assertIn("clearBody", body)
        self.assertIn('db.innerHTML = ""', body)
        self.assertIn('remove("open")', body)

    def test_logout_invokes_cleanup_before_reload(self):
        i = APP_JS.index('logoutBtn.addEventListener')
        window = APP_JS[i:i + 900]
        self.assertIn('clearAllRealData("logout")', window)
        # cleanup runs before the session re-check/reload kicks off
        self.assertLess(window.index('clearAllRealData("logout")'),
                        window.index("refreshSessionThenLoad()"))

    def test_load_failure_never_shows_stale_data(self):
        body = fn_body("_applyLoadError")
        # definitive failure wipes detail surfaces first, then empty state
        self.assertIn('clearAllRealData("load-error")', body)
        self.assertLess(body.index('clearAllRealData("load-error")'),
                        body.index('applyData([], "empty")'))
        self.assertIn('applyData([], "error-live")', body)

    def test_token_clear_is_auth_loss_cleanup(self):
        i = APP_JS.index('$("tokenClearBtn").addEventListener')
        window = APP_JS[i:i + 700]
        self.assertIn('clearAllRealData("token-cleared")', window)

    def test_bulk_query_no_stale_404_after_logout(self):
        i = APP_JS.index('var q = $("bulkQueryBtn")')
        window = APP_JS[i:i + 1100]
        # empty batch id (cleared at logout) short-circuits BEFORE any request
        self.assertIn('if (!bid){ toast("请先填写 batch_id（登出后历史批次已清空）"); return; }', window)
        self.assertLess(window.index("if (!bid)"), window.index("apiCall("))
        # a 401 during query is an auth loss -> full cleanup, no error toast
        self.assertIn('err.status === 401', window)
        self.assertIn('clearAllRealData("bulk-unauthorized")', window)

    def test_sidebar_hint_updated_before_empty_return(self):
        # Final-verify bug: empty filtered list early-returned before the
        # hint update, leaving stale "共 N 个节点" after logout. The hint
        # must be refreshed BEFORE the !nodes.length return, and the
        # empty source must render the login prompt (not a stale count).
        body = fn_body("renderSidebar")
        hint_at = body.index("sidebarHintText()")
        return_at = body.index("if (!nodes.length)")
        self.assertLess(hint_at, return_at)
        self.assertIn("sidebarHint", body[:return_at])  # assignment precedes return
        hint_fn = fn_body("sidebarHintText")
        self.assertIn('"empty" ? "未登录：登录后加载真实节点"', hint_fn)
        self.assertIn('"error-live" ? "同步失败：空状态"', hint_fn)
        # live-with-nodes still shows the real count; never via stale text
        self.assertIn('"共 " + state.nodes.length', hint_fn)

    def test_tab_switch_centralized(self):
        body = fn_body("switchToTab")
        self.assertIn("bulkClearSecrets", body)          # leaving bulk drops commands
        self.assertIn('data-tab', body)
        self.assertIn('loadPermissions()', body)          # tasks tab still refreshes perms


class TestDrawerCloseNotCovered(unittest.TestCase):
    def test_close_button_above_glass_pseudo_layers(self):
        # pseudo layers sit at z 0 with pointer-events disabled
        self.assertIn(".glass::before,.glass::after,.node-card::before,.agent-row::before{pointer-events:none!important}", CSS)
        # close button + drawer body + inner controls explicitly above them
        self.assertIn("#drawerClose{z-index:3;pointer-events:auto}", CSS)
        self.assertIn("#drawerBody{position:relative;z-index:2;pointer-events:auto}", CSS)
        self.assertIn("#drawerBody input,#drawerBody select,#drawerBody button{pointer-events:auto}", CSS)
        self.assertIn(".glass button,.glass input,.glass select,.glass textarea,.glass a{pointer-events:auto}", CSS)
        # sized hit area on the close button itself
        m = re.search(r"\.drawer-close\{([^}]*)\}", CSS)
        self.assertIsNotNone(m)
        self.assertIn("z-index:3", m.group(1))
        self.assertIn("min-width:36px", m.group(1))
        self.assertIn("min-height:36px", m.group(1))

    def test_close_handler_and_button_present(self):
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="drawerClose" class="drawer-close"', html)
        self.assertIn('$("drawerClose").addEventListener("click", closeDrawer)', APP_JS)


if __name__ == "__main__":
    unittest.main()
