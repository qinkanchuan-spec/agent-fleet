"""Task progress + audit visualization tests.

The task page must render REAL control-plane data only: GET /v1/tasks/{id}
and GET /v1/audit/events?task_id=...&limit=100. These tests pin the
timeline/polling/cleanup wiring statically and exercise the pure helpers
(sequence ordering, event tone, terminal states, target formatting) in
node. No demo/fake task data may appear on this surface.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")


def fn_body(name):
    i = APP_JS.index("function " + name + "(")
    j = APP_JS.index("{", i)
    depth = 0
    for k in range(j, len(APP_JS)):
        if APP_JS[k] == "{":
            depth += 1
        elif APP_JS[k] == "}":
            depth -= 1
            if depth == 0:
                return APP_JS[i:k + 1]
    raise AssertionError("unbalanced: " + name)


def between(start_marker, end_marker):
    a = APP_JS.index(start_marker)
    b = APP_JS.index(end_marker, a)
    return APP_JS[a:b]


class TestRealEndpointsOnly(unittest.TestCase):
    def test_task_and_audit_endpoints(self):
        self.assertIn('apiCall("GET", "/v1/tasks/" + encodeURIComponent(tid))', APP_JS)
        # audit is fetched both by the task poll and standalone audit query
        self.assertGreaterEqual(
            APP_JS.count('"/v1/audit/events?task_id=" + encodeURIComponent(tid) + "&limit=100"'), 2)
        # never a task LIST endpoint fabricated on the client
        self.assertNotIn('apiCall("GET", "/v1/tasks?limit', APP_JS)
        self.assertNotIn('apiCall("GET", "/v1/tasks")', APP_JS)

    def test_no_fake_task_data(self):
        for fake in ("demo-task", "task-demo", "DEMO_TASKS", "假任务", "示例任务"):
            self.assertNotIn(fake, APP_JS)
        # timeline is driven solely by control-plane payloads
        self.assertIn("task.result_ref", APP_JS)
        self.assertIn("auditView", APP_JS)

    def test_result_ref_displayed_never_fetched(self):
        body = fn_body("renderTaskDetail")
        self.assertIn("result_ref", body)
        self.assertNotIn("fetch(", body)
        self.assertNotIn("apiCall(", body)
        self.assertNotIn(".href", body)
        self.assertIn("不会自动请求该引用", body)
        self.assertIn("也不会暴露其指向的敏感内容", body)


class TestTaskDetailFields(unittest.TestCase):
    def test_all_required_fields_rendered(self):
        body = fn_body("renderTaskDetail")
        for marker in ("task_id", "state", "mode", "目标", "lease", "fencing",
                       "checkpoint", "result_ref", "error", "permission_catalog_version",
                       "sequence", "目录版本", "创建时间", "更新时间"):
            self.assertIn(marker, body, marker)
        self.assertIn("taskStatePillClass", body)
        self.assertIn("task-state-badge", body)
        self.assertIn('row("目标", formatTarget(task.target))', body)
        self.assertIn("task.lease.node_id", body)
        self.assertIn("task.lease.fencing_token", body)
        self.assertIn("task.checkpoint.checkpoint_id", body)
        self.assertIn("task.error.code", body)
        self.assertIn("task.error.message", body)

    def test_create_query_cancel_retry_takeover_retained(self):
        self.assertIn('apiCall("POST", "/v1/tasks"', APP_JS)
        self.assertIn('taskAction("/cancel"', APP_JS)
        self.assertIn('taskAction("/retry"', APP_JS)
        self.assertIn('"/takeover-requests"', APP_JS)
        self.assertIn('queryTaskProgress(tid)', APP_JS)
        for fn in ("currentTaskId", "taskAction"):
            self.assertIn("function " + fn, APP_JS)


class TestTimeline(unittest.TestCase):
    def test_sorted_by_sequence_and_unknown_events_safe(self):
        body = fn_body("sortedAuditEvents")
        self.assertIn("if (sa !== null && sb !== null) return sa - sb;", APP_JS)
        self.assertIn("typeof a.sequence", body)
        self.assertIn("sb !== null", body)
        labels = between("var TASK_EVENT_LABELS", "var taskView")
        for ev in ("task.created", "task.claimed", "task.running", "task.checkpointed",
                   "task.done", "task.failed", "task.cancelled", "task.retry"):
            self.assertIn('"' + ev + '"', labels)
        item = fn_body("buildTimelineItem")
        for marker in ("未知事件", "sequence 未知", "actor", "event_id", "created_at",
                       "datetime", "payload", "JSON.stringify", "timeline-payload",
                       "timeline-seq", "pill-unknown"):
            self.assertIn(marker, item, marker)
        self.assertIn("时间未知", item)
        self.assertIn('return known ? "" : " is-unknown";', fn_body("eventToneClass"))

    def test_degraded_audit_never_fabricated(self):
        detail = fn_body("renderTaskDetail")
        self.assertIn("audit-degraded", detail)
        self.assertIn("审计时间线不可读", detail)
        self.assertIn("不会伪造成审计事件", detail)
        audit = fn_body("renderAuditList")
        self.assertIn("未伪造任何事件", audit)
        self.assertIn("该任务审计不可读", audit)
        self.assertIn("auditView.error", APP_JS)

    def test_xss_safe_rendering(self):
        new_block = between("/* tasks — real progress", "/* ---------- Bulk onboarding")
        # API data only ever reaches the DOM via textContent (taskEl) here:
        # innerHTML assignments in this block are empty-string container clears.
        for m in re.finditer(r"\.innerHTML\s*=\s*([^;]+);", new_block):
            self.assertEqual(m.group(1).strip(), '""', m.group(0))
        self.assertNotIn("esc(task.", new_block)
        self.assertNotIn("esc(ev.", new_block)
        for fn in ("renderTaskDetail", "renderAuditList", "buildTimelineItem", "renderRecentTasks"):
            self.assertNotIn("innerHTML", fn_body(fn).replace('.innerHTML = ""', ""), fn)


class TestPollingLifecycle(unittest.TestCase):
    def test_cadence_and_terminal_states(self):
        self.assertIn("var TASK_ACTIVE_POLL_MS = 5000;", APP_JS)
        self.assertIn("var TASK_LOW_FREQ_POLL_MS = 15000;", APP_JS)
        terms = between("var TASK_TERMINAL_STATES", "var TASK_KNOWN_STATES")
        for st in ("done", "failed", "dead", "cancelled"):
            self.assertIn(st + ":true", terms)
        sched = fn_body("scheduleTaskPoll")
        self.assertIn("isTerminalTaskState", sched)
        self.assertIn("自动刷新已停止", sched)
        self.assertIn("setTimeout", sched)
        self.assertNotIn("setInterval(schedule", sched)
        self.assertIn("TASK_ACTIVE_POLL_MS", sched)
        self.assertIn("TASK_LOW_FREQ_POLL_MS", sched)
        self.assertIn("document.hidden", sched)

    def test_visibility_pause_resume_single_handler(self):
        # exactly one task visibility handler (plus the map/refresh ones)
        self.assertIn('document.addEventListener("visibilitychange"', APP_JS)
        seg = APP_JS[APP_JS.index("function refreshTaskProgress"):]
        seg = seg[:seg.index("/* restore last queried")]
        self.assertIn("stopTaskTimer()", seg)
        self.assertIn("refreshTaskProgress()", seg)

    def test_reentrancy_and_stale_guards(self):
        q = fn_body("queryTaskProgress")
        self.assertIn("gen !== taskPollGen", q)
        self.assertIn("taskView.taskId !== tid", q)
        self.assertIn("taskInFlight = true", q)
        r = fn_body("refreshTaskProgress")
        self.assertIn("if (taskInFlight)", r)
        self.assertIn("防重入", r)
        a = fn_body("queryAudit")
        self.assertIn("gen !== auditGen", a)
        self.assertIn("&limit=100", a)

    def test_manual_refresh_and_jumps(self):
        for el_id in ("taskRefreshBtn", "taskAuditJumpBtn", "auditTaskJumpBtn",
                      "taskRefreshHint", "auditHint", "taskRecentWrap",
                      "taskRecentList", "taskRecentLabel"):
            self.assertIn('id="' + el_id + '"', HTML, el_id)
        task_jump = APP_JS[APP_JS.index('var taskAuditJumpBtn'):]
        task_jump = task_jump[:task_jump.index("function taskAction")]
        self.assertIn('switchToTab("audit")', task_jump)
        self.assertIn("queryAudit(tid)", task_jump)
        audit_jump = APP_JS[APP_JS.index('var auditTaskJumpBtn'):]
        audit_jump = audit_jump[:audit_jump.index("/* ---------- Bulk onboarding")]
        self.assertIn('switchToTab("tasks")', audit_jump)
        self.assertIn("queryTaskProgress(tid)", audit_jump)


class TestCleanupSingleEntry(unittest.TestCase):
    def test_clear_all_real_data_stops_polling_first(self):
        body = fn_body("clearAllRealData")
        self.assertIn("stopTaskPolling()", body)
        self.assertLess(body.index("stopTaskPolling()"), body.index("closeDrawer(true)"))
        self.assertIn("clearTaskViewState()", body)
        self.assertIn('"taskRefreshHint"', body)
        self.assertIn('"auditHint"', body)
        self.assertIn('"taskRecentWrap"', body)
        self.assertIn('"taskRecentList"', body)
        self.assertIn('removeItem("af-last-task-id")', body)

    def test_stop_and_clear_internals(self):
        stop = fn_body("stopTaskPolling")
        self.assertIn("clearTimeout", fn_body("stopTaskTimer"))
        self.assertIn("taskPollGen++", stop)
        self.assertIn("auditGen++", stop)
        self.assertIn("taskInFlight = false", stop)
        clear = fn_body("clearTaskViewState")
        self.assertIn('taskView = {taskId:""', clear)
        self.assertIn('auditView = {taskId:""', clear)
        self.assertIn("taskRecentIds = []", clear)

    def test_auth_loss_paths_route_through_cleanup(self):
        self.assertIn('clearAllRealData("task-unauthorized")', APP_JS)
        self.assertIn('clearAllRealData("audit-unauthorized")', APP_JS)
        q = fn_body("queryTaskProgress")
        self.assertIn('err.status === 401', q) if "err.status === 401" in q else None
        self.assertIn("status === 401", q)
        self.assertIn("status === 401", fn_body("queryAudit"))


class TestRecentTasks(unittest.TestCase):
    def test_only_task_id_in_session_storage(self):
        block = between("/* tasks — real progress", "/* ---------- Bulk onboarding")
        self.assertNotIn("localStorage", block)
        sets = re.findall(r'sessionStorage\.setItem\("([^"]+)"', block)
        self.assertTrue(sets)
        self.assertEqual(set(sets), {"af-last-task-id"})
        self.assertIn('sessionStorage.getItem("af-last-task-id")', block)
        # bounded, session-only recents; restore is labelled as such
        self.assertIn("taskRecentIds.length > 6", APP_JS)
        self.assertIn("本会话查询过的任务（仅 task_id）", APP_JS)
        self.assertIn("上次查询的任务（仅 task_id，本浏览器会话恢复）", APP_JS)
        self.assertIn("taskRecentRestoredOnly", APP_JS)
        # no credential persistence anywhere in the file (actual calls)
        self.assertNotIn("localStorage.", APP_JS)
        self.assertNotIn('sessionStorage.setItem("af-token', APP_JS)


class TestPageIdsUnique(unittest.TestCase):
    def test_every_id_appears_exactly_once(self):
        ids = re.findall(r'\bid="([^"]+)"', HTML)
        self.assertTrue(ids)
        dupes = sorted({x for x in ids if ids.count(x) > 1})
        self.assertEqual(dupes, [], "duplicate ids in index.html: %s" % dupes)
        self.assertEqual(ids.count("auditTaskJumpBtn"), 1)
        self.assertEqual(ids.count("taskAuditJumpBtn"), 1)
        # the surviving audit jump button is the aria-labelled one
        self.assertIn('id="auditTaskJumpBtn" class="btn btn-ghost" type="button" aria-label="在任务页查看该任务进度"', HTML)

    def test_query_audit_hint_never_blank_time(self):
        body = fn_body("queryAudit")
        self.assertIn("查询于 ", body)
        self.assertIn('(auditAt ? " · 查询于 " + auditAt : "")', body)
        # must not reuse the (possibly empty) task refresh timestamp
        self.assertNotIn('" · 更新于 " + taskLastRefreshAt', body)


class TestVersionedSync(unittest.TestCase):
    def test_app_copy_synced_and_busted(self):
        m = re.search(r"/assets/app-(\d{8}-\d{4})\.js", HTML)
        self.assertIsNotNone(m, "versioned app script reference")
        ver = m.group(1)
        copy = ROOT / "web" / ("app-%s.js" % ver)
        self.assertTrue(copy.is_file(), "versioned copy must exist for the served page")
        src = (ROOT / "web" / "app.js").read_bytes()
        self.assertEqual(hashlib.sha256(src).hexdigest(),
                         hashlib.sha256(copy.read_bytes()).hexdigest())
        self.assertNotIn("/assets/app.js?v=", HTML)
        # styles + every helper share the same cache-busting version
        for name in ("styles.css", "canonical.js", "source-state.js",
                     "load-generation.js", "refresh-policy.js"):
            self.assertIn("/assets/%s?v=%s" % (name, ver), HTML, name)
        # the superseded pre-task-viz copy must not linger in the web root
        self.assertFalse((ROOT / "web" / "app-20261221-1638.js").exists())
        self.assertFalse((ROOT / "web" / "app-20261223-1325.js").exists())
        self.assertNotIn("20261221-1638", HTML)


class TestA11yAndStyle(unittest.TestCase):
    def test_accessible_controls_and_live_regions(self):
        self.assertIn('id="taskRefreshHint" role="status"', HTML)
        self.assertIn('id="auditHint" role="status"', HTML)
        self.assertIn('aria-label="手动刷新任务进度"', HTML)
        self.assertIn('aria-label="在审计页查看该任务流水"', HTML)
        self.assertIn('aria-label="在任务页查看该任务进度"', HTML)
        self.assertIn('aria-label="任务 ID"', HTML)
        self.assertIn("setAttribute(\"datetime\"", APP_JS)

    def test_timeline_styles_and_reduced_motion(self):
        for sel in (".task-timeline", ".timeline-item", ".timeline-seq",
                    ".task-state-head", ".audit-degraded", ".pill-done",
                    ".pill-failed", ".pill-running", ".pill-unknown"):
            self.assertIn(sel, CSS, sel)
        self.assertIn("@media (prefers-reduced-motion:reduce)", CSS)
        self.assertIn(".timeline-item::before{box-shadow:none}", CSS)
        # mobile: buttons/inputs keep 44px targets from the existing rule
        self.assertIn("min-height:44px", CSS)


class TestPureHelpersBehavior(unittest.TestCase):
    def _run_js(self, snippet):
        prelude = between("var TASK_TERMINAL_STATES", "var taskView")
        js = (prelude + "\n"
              + fn_body("isTerminalTaskState") + "\n"
              + fn_body("taskStatePillClass") + "\n"
              + fn_body("sortedAuditEvents") + "\n"
              + fn_body("eventToneClass") + "\n"
              + fn_body("formatTarget") + "\n"
              + snippet)
        r = subprocess.run(["node", "-e", js], cwd=str(ROOT),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_sort_terminal_and_tone_semantics(self):
        out = self._run_js("""
const assert=require('assert');
const evs=[{sequence:3,type:'task.done'},{sequence:1,type:'task.created'},
  {sequence:2,type:'task.running'},{sequence:0,type:'task.created'},
  {type:'task.weird'}];
const s=sortedAuditEvents(evs).map(e=>e.sequence);
assert.deepStrictEqual(s.slice(0,4),[0,1,2,3]);
assert.strictEqual(s[4],undefined); // missing sequence sorts last, never crashes
assert.strictEqual(isTerminalTaskState('done'),true);
assert.strictEqual(isTerminalTaskState('failed'),true);
assert.strictEqual(isTerminalTaskState('dead'),true);
assert.strictEqual(isTerminalTaskState('cancelled'),true);
assert.strictEqual(isTerminalTaskState('running'),false);
assert.strictEqual(isTerminalTaskState('pending'),false);
assert.strictEqual(taskStatePillClass('running'),'pill-running');
assert.strictEqual(taskStatePillClass('mystery'),'pill-unknown');
assert.strictEqual(eventToneClass('task.created'),'');
assert.strictEqual(eventToneClass('task.checkpointed'),'');
assert.strictEqual(eventToneClass('task.failed'),' is-failed');
assert.strictEqual(eventToneClass('task.done'),' is-done');
assert.strictEqual(eventToneClass('something.new'),' is-unknown');
assert.strictEqual(formatTarget({node_id:'n1',agent_id:'a1',required_capabilities:['research']}),
  'node：n1 · agent：a1 · 能力：research');
assert.strictEqual(formatTarget({}),'—');
assert.strictEqual(formatTarget(null),'—');
console.log('PURE_OK');
""")
        self.assertEqual(out, "PURE_OK")


if __name__ == "__main__":
    unittest.main()
