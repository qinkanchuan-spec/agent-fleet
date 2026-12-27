"""Stage-C workflow canvas UI tests (static contract checks only).

Pins the control-plane-only guarantees of the drag-and-drop workflow page:
the tab/canvas/property/run-view markup exists, the script calls only the
stage-B workflow APIs through the shared apiCall() helper, cycle checks and
3s polling are present, the two shipped JS copies stay byte-identical, and
no token/localStorage persistence sneaks into the workflow code.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
JS_COPY = (ROOT / "web" / "app-20261223-2114.js").read_text(encoding="utf-8")
CSS = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")


def wf_section(js: str) -> str:
    start = js.index("Workflow canvas:")
    end = js.index("Bulk onboarding (one-time secret in memory only)")
    return js[start:end]


class TestWorkflowTabMarkup(unittest.TestCase):
    def test_tab_button_and_page(self):
        self.assertIn('data-tab="workflows"', HTML)
        self.assertIn('id="tab-workflows"', HTML)
        self.assertIn('>工作流</button>', HTML)

    def test_canvas_layout_elements(self):
        for el in (
            "wfAgentList", "wfAgentSearch", "wfCanvas", "wfEdges",
            "wfPropsForm", "wfStepIdInput", "wfStepNameInput",
            "wfStepPromptInput", "wfStepAcceptanceInput",
            "wfStepTimeLimitInput", "wfStepJoinInput", "wfStepOnFailureInput",
            "wfStepRetriesInput", "wfNameInput", "wfTimeLimitInput",
            "wfSaveBtn", "wfRunBtn", "wfNewBtn", "wfRefreshBtn",
            "wfRunInput", "wfRunList", "wfRunDetail", "wfCancelRunBtn",
        ):
            self.assertIn(f'id="{el}"', HTML, el)

    def test_property_defaults_and_template_hints(self):
        self.assertIn('value="dedicated"', HTML)
        self.assertIn('value="600"', HTML)  # run time_limit default 600
        self.assertIn('min="0" max="3"', HTML)  # max_retries 0..3
        self.assertIn("{{run.input.xxx}}", HTML)
        self.assertIn("{{steps.&lt;id&gt;.result_ref}}", HTML)
        self.assertIn("{{steps.&lt;id&gt;.summary}}", HTML)

    def test_script_reference_is_versioned_copy(self):
        self.assertIn("/assets/app-20261223-2114.js", HTML)
        self.assertNotIn("/assets/app.js?v=", HTML)

    def test_css_glass_canvas(self):
        for needle in (".wf-canvas{", ".wf-node{", ".wf-edge-path{",
                       ".wf-props-form", ".wf-step-row{", ".wf-port{",
                       "backdrop-filter:blur(18px)"):
            self.assertIn(needle, CSS, needle)


class TestWorkflowScriptContract(unittest.TestCase):
    def setUp(self):
        self.wf = wf_section(JS)

    def test_control_plane_apis_only(self):
        self.assertIn('apiCall("POST", "/v1/workflows", collectWorkflowSpec())', self.wf)
        self.assertIn('"/v1/workflows/" + encodeURIComponent(wfId) + "/runs"', self.wf)
        self.assertIn('"/v1/workflow-runs/" + encodeURIComponent(runId)', self.wf)
        self.assertIn('"/v1/workflow-runs/" + encodeURIComponent(runId) + "/cancel"', self.wf)
        # idempotency key auto-generated for runs
        self.assertIn("wfIdempotencyKey", self.wf)
        self.assertIn("idempotency_key:wfIdempotencyKey(", self.wf)
        # never address a node directly from the canvas
        self.assertNotIn("/v1/node/", self.wf)

    def test_drag_and_link_mechanics(self):
        for needle in ("dragover", "drop", "pointerdown",
                       "pointermove", "pointerup", "wf-port-out", "wf-port-in",
                       "wf-edge-path", "createElementNS"):
            self.assertIn(needle, self.wf, needle)
        # pointer drag from tree row: >4px threshold + glass ghost card
        self.assertIn("WF_AGENT_DRAG_THRESHOLD = 4", self.wf)
        self.assertIn("wfShowAgentGhost", self.wf)
        self.assertIn("wf-drag-ghost", self.wf)
        self.assertIn("Math.sqrt(dx*dx + dy*dy) <= WF_AGENT_DRAG_THRESHOLD", self.wf)
        # click-to-delete edge (incl. keyboard path)
        self.assertIn('hit.addEventListener("click"', self.wf)
        self.assertIn("removeWorkflowEdge", self.wf)

    def test_cycle_and_self_link_guards(self):
        self.assertIn("wfWouldCycle", self.wf)
        self.assertIn("fromId === toId", self.wf)
        self.assertIn("会形成依赖环", self.wf)

    def test_step_defaults_dedicated(self):
        self.assertIn('mode: "dedicated"', self.wf)
        self.assertIn('"tasks.create", "tasks.read"', self.wf)
        self.assertIn('join: "all"', self.wf)
        self.assertIn('on_failure: "fail"', self.wf)

    def test_new_steps_do_not_copy_card_capabilities(self):
        # Regression (run-4ec8044014f04b2cadfcaf3da5fb3c22, task stuck 4 min):
        # addWorkflowStep used to copy the agent card's capabilities into
        # step.target.required_capabilities. A dedicated step is already
        # pinned by target.node_id + target.agent_id; the node reports its
        # own AGENT_FLEET_CAPABILITIES (e.g. ["research"]) which may not
        # contain the card tag (e.g. "orchestration"), so claim_tasks
        # skipped the task forever. New steps must not carry the field.
        start = self.wf.index("function addWorkflowStep(agent, x, y){")
        end = self.wf.index("  function wfAgentByKey", start)
        body = self.wf[start:end]
        self.assertIn("target: {node_id: agent.node_id, agent_id: agent.agent_id}", body)
        self.assertNotIn("agent.capabilities", body)
        self.assertNotIn("step.target.required_capabilities =", body)
        # Existing saved specs keep any required_capabilities verbatim:
        # open-on-canvas copies it through, collectWorkflowSpec re-emits it.
        self.assertIn("if (s.target && s.target.required_capabilities && s.target.required_capabilities.length) target.required_capabilities = s.target.required_capabilities.slice();", self.wf)
        self.assertIn("if (s.target.required_capabilities && s.target.required_capabilities.length) target.required_capabilities = s.target.required_capabilities.slice();", self.wf)

    def test_run_polling_lifecycle(self):
        self.assertIn("}, 3000)", self.wf)  # 3s poll cadence
        self.assertIn('WF_RUN_TERMINAL = {succeeded:true, failed:true, cancelled:true}', self.wf)
        self.assertIn("stopWorkflowPolling", self.wf)
        self.assertIn("document.hidden", self.wf)
        self.assertIn('"/v1/workflow-runs/"', self.wf)

    def test_task_jump_reuses_existing_views(self):
        self.assertIn("openWorkflowTask", self.wf)
        self.assertIn('switchToTab("tasks")', self.wf)
        self.assertIn("queryTaskProgress(taskId)", self.wf)
        self.assertIn('switchToTab("audit")', self.wf)
        self.assertIn("queryAudit(taskId)", self.wf)
        for state in ("pending", "running", "succeeded", "failed", "cancelled"):
            self.assertIn(state, self.wf, state)

    def test_no_token_or_storage_persistence(self):
        self.assertNotIn("localStorage", self.wf)
        self.assertNotIn("sessionStorage", self.wf)
        self.assertNotIn("Authorization", self.wf)
        self.assertNotIn("console.log", self.wf)
        # workflow section adds no fresh storage writes anywhere in the file
        # beyond pre-existing task-id restore (not in this section).
        self.assertNotIn("af-wf", self.wf)

    def test_tab_integration_and_logout_cleanup(self):
        self.assertIn('"workflows"', JS)  # switchToTab section list
        self.assertIn('name !== "workflows"', JS)
        self.assertIn('name === "workflows"', JS)
        clear = JS[JS.index("function clearAllRealData"):JS.index("window.__afClearAllRealData")]
        self.assertIn("stopWorkflowPolling", clear)
        self.assertIn("clearWorkflowView", clear)


class TestEmptyLibraryAutoRefresh(unittest.TestCase):
    def test_applydata_rerenders_workflow_tree_when_visible(self):
        self.assertIn('if (typeof renderWorkflowAgentList === "function" && $("tab-workflows") && !$("tab-workflows").classList.contains("hidden")) renderWorkflowAgentList();', JS)
        tail = JS[JS.index("function applyData(agents, source){"):JS.index("function applyData(agents, source){") + 1200]
        self.assertIn("wfTabLoadPending = false;", tail)
        self.assertIn("renderWorkflowAgentList();", tail)

    def test_tab_switch_auto_loads_when_empty(self):
        self.assertIn("wfEnsureAgentsLoaded", JS)
        self.assertIn('if (typeof wfEnsureAgentsLoaded === "function") wfEnsureAgentsLoaded();', JS)
        self.assertIn("wfTabLoadPending", JS)
        # de-duplicated: in-flight flag gates repeat tab/refresh loads
        self.assertIn("if (wfTabLoadPending && !force) return null;", JS)
        self.assertIn("if (!force && hasAuth() && (state.agents || []).length) return null;", JS)
        self.assertIn("return load()", JS)


class TestWorkflowAgentTree(unittest.TestCase):
    def setUp(self):
        self.wf = wf_section(JS)

    def test_collapsible_tree_markup_and_buttons(self):
        self.assertIn('id="wfExpandAllBtn"', HTML)
        self.assertIn('id="wfCollapseAllBtn"', HTML)
        self.assertIn("展开全部", HTML)
        self.assertIn("折叠全部", HTML)
        self.assertIn("wf-agent-group-head", self.wf)
        self.assertIn("wf-tree-arrow", self.wf)
        self.assertIn("wf-node-dot", self.wf)
        self.assertIn("wf-node-count", self.wf)
        self.assertIn("collapsedNodes:{}", self.wf)  # in-memory only
        self.assertIn("wfSetAllTreeCollapsed", self.wf)

    def test_tree_default_expanded_and_toggle(self):
        self.assertIn("default: all expanded", self.wf)
        self.assertIn("wfState.collapsedNodes[nodeId] = !wfState.collapsedNodes[nodeId]", self.wf)
        self.assertIn('head.setAttribute("aria-expanded"', self.wf)
        self.assertIn(".wf-agent-group-head", CSS)
        self.assertIn(".wf-tree-arrow", CSS)

    def test_agent_rows_status_chips_handle_add(self):
        for needle in ("wf-agent-dot", "effectiveStatus", "wf-agent-chip", "capabilities || []).slice(0, 3)",
                       "wf-agent-handle", "＋ 添加", "wf-agent-add"):
            self.assertIn(needle, self.wf, needle)
        self.assertIn("wfQuickAddAgent", self.wf)
        self.assertIn(".wf-agent-item:hover", CSS)
        self.assertIn(".wf-agent-chip", CSS)

    def test_search_filters_autocxpands_and_counts(self):
        self.assertIn("wfAgentMatchesQuery", self.wf)
        self.assertIn("search auto-expands matching groups", self.wf)
        self.assertIn("匹配", self.wf)
        self.assertIn("matchCount", self.wf)
        # no-result branches distinguished
        self.assertIn("未登录", self.wf)
        self.assertIn("加载中", self.wf)
        self.assertIn("没有匹配", self.wf)


class TestWorkflowDragUX(unittest.TestCase):
    def setUp(self):
        self.wf = wf_section(JS)

    def test_ghost_and_cursor_drop_coordinates(self):
        self.assertIn("wfShowAgentGhost", self.wf)
        self.assertIn("wfMoveAgentGhost", self.wf)
        # drop lands at cursor-derived (snapped) coords, not a fixed 24,24
        self.assertIn("addWorkflowStep(drag.agent, wfSnap8(pos.x - 40), wfSnap8(pos.y - 20))", self.wf)
        self.assertIn("function wfSnap8", self.wf)
        self.assertIn("Math.round(v / 8) * 8", self.wf)
        self.assertIn(".wf-drag-ghost", CSS)
        self.assertIn("backdrop-filter:blur(16px)", CSS)

    def test_quick_add_click_dblclick_and_button(self):
        self.assertIn("wfQuickAddAgent", self.wf)
        self.assertIn('addBtn.addEventListener("click"', self.wf)
        self.assertIn('item.addEventListener("dblclick"', self.wf)
        self.assertIn("cw / 2", self.wf)   # canvas-center quick add

    def test_escape_cancels_drag(self):
        self.assertIn("Escape", self.wf)
        self.assertIn("wfCancelActiveDrag", self.wf)
        self.assertIn("wfRemoveAgentGhost()", self.wf)

    def test_invalid_link_red_hint_and_block(self):
        self.assertIn("wfEdgeInvalidReason", self.wf)
        self.assertIn("无效连线", self.wf)
        self.assertIn("wfUpdateEdgeHint", self.wf)
        self.assertIn('class="hint wf-canvas-hint"', HTML) if "wfCanvasHint" in HTML else None
        self.assertIn('id="wfCanvasHint"', HTML)
        self.assertIn(".wf-edge-path.temp.invalid", CSS)
        self.assertIn(".wf-canvas-hint.invalid", CSS)
        # valid-check re-run on pointerup so a bad drop never lands
        self.assertIn("var reason = wfEdgeInvalidReason(drag.fromId, targetId)", self.wf)

    def test_edge_hover_delete_hint_and_big_ports(self):
        self.assertIn("wf-edge-hint", self.wf)
        self.assertIn('path.classList.add("hover")', self.wf)
        self.assertIn(".wf-edge-path.hover", CSS)
        m = re.search(r"\.wf-port\{([^}]*)\}", CSS)
        self.assertIsNotNone(m)
        self.assertIn("width:16px", m.group(1))
        self.assertIn("height:16px", m.group(1))
        self.assertIn(".wf-port:hover", CSS)

    def test_grid_snap_moves_and_selected_highlight(self):
        self.assertIn("step.x = Math.max(0, wfSnap8(pos.x - wfDrag.dx));", self.wf)
        self.assertIn('step.step_id === wfState.selectedStepId ? " selected"', self.wf)
        self.assertIn(".wf-node.selected", CSS)


class TestWorkflowLibraryAndHistory(unittest.TestCase):
    """Saved-workflow library + per-workflow run history (stage D).

    Pins: library markup/API load, open-onto-canvas with topological
    non-overlapping layout, opened badge, backend-backed run history
    (GET /v1/workflow-runs?workflow_id=...) reloaded on save/open/tab
    entry/refresh, history chips reusing the run-detail timeline +
    3s polling, clear empty states, and logout cleanup."""

    def setUp(self):
        self.wf = wf_section(JS)

    def test_library_markup(self):
        for el in ("wfLibList", "wfLibRefreshBtn", "wfLibToggleBtn", "wfOpenedBadge"):
            self.assertIn(f'id="{el}"', HTML, el)
        self.assertIn("工作流库", HTML)
        self.assertIn("/v1/workflows", HTML)
        self.assertIn("保存总是创建新工作流", HTML)

    def test_library_loads_from_backend(self):
        self.assertIn('apiCall("GET", "/v1/workflows")', self.wf)
        self.assertIn("loadWorkflowLibrary", self.wf)
        self.assertIn("renderWorkflowLib", self.wf)
        self.assertIn("wf-lib-item", self.wf)
        self.assertIn("打开", self.wf)
        # short code + creation time shown per saved workflow
        self.assertIn("wfShortId(wf.workflow_id)", self.wf)
        self.assertIn("wf.created_at", self.wf)
        # collapsible library region
        self.assertIn("wfState.libCollapsed", self.wf)
        self.assertIn('"收起"', self.wf)

    def test_open_loads_spec_onto_canvas_with_topo_layout(self):
        self.assertIn("openWorkflowOnCanvas", self.wf)
        self.assertIn("wfLayoutStepsFromSpec", self.wf)
        # topological layering: x by layer, y stacked within a layer
        self.assertIn("24 + Number(level) * 252", self.wf)
        self.assertIn("24 + idx * 132", self.wf)
        # steps -> nodes, depends_on preserved (edges rendered by canvas)
        self.assertIn("depends_on:(s.depends_on || []).filter", self.wf)
        self.assertIn("step_id:s.step_id", self.wf)
        # reopened spec stays editable through the property panel
        self.assertIn("renderWorkflowProps()", self.wf)
        self.assertIn("wfState.workflowId = wid", self.wf)
        self.assertIn("wfState.openedWorkflowId = wid", self.wf)
        # top badge shows the opened workflow, full id in the result text
        self.assertIn('"已打开 " + wfShortId(wfState.openedWorkflowId)', self.wf)
        self.assertIn("已打开工作流 ", self.wf)
        # opening also (re)loads that workflow's run history
        self.assertIn("if (wid) loadWorkflowRunHistory(wid);", self.wf)

    def test_run_history_from_backend_and_refresh_safe(self):
        # exact list endpoint with workflow filter (never node-direct)
        self.assertIn('"/v1/workflow-runs?workflow_id=" + encodeURIComponent(wid) + "&limit=50"', self.wf)
        self.assertIn("loadWorkflowRunHistory", self.wf)
        self.assertIn("wfState.runHistory", self.wf)
        self.assertIn("wfHistoryRunLabel", self.wf)
        self.assertIn("wfStepStateCounts", self.wf)
        self.assertIn("wf-run-history-chip", self.wf)
        # reloaded on tab entry + visibility return (not session memory)
        self.assertIn('if (typeof loadWorkflowRunHistory === "function" && (wfState.workflowId || wfState.openedWorkflowId)) loadWorkflowRunHistory(wfState.workflowId || wfState.openedWorkflowId);', JS)
        self.assertIn("loadWorkflowRunHistory(wfState.workflowId || wfState.openedWorkflowId)", JS)
        # save and run creation refresh the history too
        self.assertIn("loadWorkflowRunHistory(wfState.workflowId)", self.wf)
        self.assertIn("loadWorkflowRunHistory(wfId)", self.wf)
        # no prompt/input bodies are persisted client-side either
        self.assertNotIn("localStorage", self.wf)
        self.assertNotIn("sessionStorage", self.wf)

    def test_history_click_reuses_detail_timeline_and_polling(self):
        self.assertIn("wfState.currentRun = item;", self.wf)
        self.assertIn("pollWorkflowRun(true)", self.wf)
        self.assertIn("renderWorkflowRuns()", self.wf)  # detail timeline below
        self.assertIn("}, 3000)", self.wf)  # active run keeps 3s polling

    def test_empty_states_are_clear(self):
        self.assertIn("工作流库暂无已保存工作流", self.wf)
        self.assertIn("该工作流暂无运行记录", self.wf)
        self.assertIn("历次运行", self.wf)
        self.assertIn("刷新页面后仍可回看", self.wf)

    def test_save_refreshes_library_and_selects_new_workflow(self):
        self.assertIn("wfState.libSelectedId = wfState.workflowId;", self.wf)
        self.assertIn("loadWorkflowLibrary().then(function(){ loadWorkflowRunHistory(wfState.workflowId); });", self.wf)

    def test_edited_canvas_prompts_save_as_new_workflow(self):
        # backend mints a new workflow_id per save; the UI says so wherever
        # a reopened/dirty canvas is edited, and never calls a fake update
        self.assertIn("保存将创建新工作流", self.wf)
        self.assertNotIn('apiCall("PUT", "/v1/workflows', self.wf)
        self.assertNotIn('apiCall("PATCH", "/v1/workflows', self.wf)

    def test_logout_clears_library_opened_and_history(self):
        clear = JS[JS.index("function clearWorkflowView"):JS.index("function setTextOf")]
        self.assertIn("wfState.libItems = []", clear)
        self.assertIn("openedWorkflowId", clear)
        self.assertIn("runHistory", clear)
        self.assertIn("wfRenderOpenedBadge()", clear)

    def test_css_library_and_history_chips(self):
        for needle in (".wf-lib-list{", ".wf-lib-item{", ".wf-lib-item.opened{",
                       ".wf-lib-open{", ".wf-run-history-chip"):
            self.assertIn(needle, CSS, needle)


class TestDynamicDecisionCanvas(unittest.TestCase):
    """ADR-0010 stage C: branch canvas / property panel / timeline."""

    def setUp(self):
        self.wf = wf_section(JS)

    def test_canvas_decision_badge_and_run_state_colors(self):
        self.assertIn('"decision: " + wfDecisionAllowedOf(step).join("|")', self.wf)
        self.assertIn('"wf-decision-badge"', self.wf)
        self.assertIn("wfRunStateOfStep", self.wf)
        self.assertIn("node.dataset.runState = runState", self.wf)
        for state in ("succeeded", "failed", "skipped", "running", "pending"):
            self.assertIn(f'[data-run-state="{state}"]', CSS, state)

    def test_branch_edges_dashed_with_labels_and_sentinels(self):
        self.assertIn('"wf-edge-path branch"', self.wf)
        self.assertIn("wf-edge-path branch", self.wf)
        self.assertIn(".wf-edge-path.branch{", CSS)
        self.assertIn("stroke-dasharray:7 5", CSS)
        # condition labels: decision / summary~ / default
        self.assertIn('wfBranchConditionLabel', self.wf)
        self.assertIn('info.key === "decision"', self.wf)
        self.assertIn('info.key === "summary_contains"', self.wf)
        self.assertIn('info.key === "summary_prefix"', self.wf)
        self.assertIn('info.key === "summary_equals"', self.wf)
        self.assertIn('wfDefaultEdgeLabel', self.wf)
        self.assertIn('"\\u9ed8\\u8ba4 \\u2192 "', self.wf)
        # sentinel tags rendered beside the node, depends_on edges stay solid
        self.assertIn('"wf-sentinel-tag"', self.wf)
        self.assertIn('"wf-sentinel-label"', self.wf)
        self.assertIn('path.setAttribute("class", "wf-edge-path");', self.wf)
        # branch edges never enter depends_on layering
        layout = self.wf[self.wf.index("function wfLayoutStepsFromSpec"):self.wf.index("function openWorkflowOnCanvas")]
        self.assertNotIn("branches", layout)
        self.assertIn("24 + Number(level) * 252", layout)
        self.assertIn("24 + idx * 132", layout)

    def test_property_panel_decision_and_branch_editing(self):
        for el in ("wfStepDecisionKeyInput", "wfStepDecisionAllowedInput",
                   "wfBranchesList", "wfAddBranchBtn",
                   "wfStepDefaultGotoInput", "wfMaxIterationsInput"):
            self.assertIn(f'id="{el}"', HTML, el)
        self.assertIn('min="1" max="10"', HTML)
        self.assertIn("renderWorkflowBranches", self.wf)
        self.assertIn("wf-branch-when-key", self.wf)
        self.assertIn("wf-branch-when-value", self.wf)
        self.assertIn("wf-branch-goto", self.wf)
        self.assertIn("wf-branch-del", self.wf)
        self.assertIn("addWorkflowBranch", self.wf)
        self.assertIn("removeWorkflowBranch", self.wf)
        self.assertIn("wfCollectBranches", self.wf)
        # condition dropdown carries all four when keys; goto carries sentinels
        self.assertIn('WF_BRANCH_WHEN_KEYS = ["decision", "summary_contains", "summary_prefix", "summary_equals"]', self.wf)
        self.assertIn('"__end__"', self.wf)
        self.assertIn('"__fail__"', self.wf)
        self.assertIn("wfGotoOptions", self.wf)
        self.assertIn("wfStepDefaultGotoInput", self.wf)

    def test_client_decision_validation_mirrors_backend(self):
        self.assertIn("/^[a-z][a-z0-9_]{0,31}$/", self.wf)
        self.assertIn("wfValidateDecisionValues", self.wf)
        self.assertIn("wfValidateStepDecision", self.wf)
        self.assertIn("decision.allowed", self.wf)
        self.assertIn("1..8", self.wf)
        # summary rule strings bounded 1..128, decision branch must be in allowed
        self.assertIn("info.value.length > 128", self.wf)
        self.assertIn("allowed.indexOf(info.value) < 0", self.wf)
        self.assertIn('wfCommitPropsFromForm(); addWorkflowBranch();', self.wf)
        self.assertIn("wfUpdateDecisionHint", self.wf)
        # split on comma/whitespace
        self.assertIn("split(/[\\s,]+/)", self.wf)

    def test_save_serializes_decision_branches_and_max_iterations(self):
        self.assertIn("max_iterations: maxIter", self.wf)
        self.assertIn("out.decision", self.wf)
        self.assertIn("{key:key, allowed:allowed.slice()}", self.wf)
        self.assertIn("{allowed:allowed.slice()}", self.wf)
        self.assertIn("out.branches", self.wf)
        self.assertIn("out.default_goto", self.wf)
        self.assertIn("wfFoldDecision", self.wf)
        # untouched steps emit no decision fields
        self.assertIn("if (decAllowed.length) step.decision", self.wf)
        self.assertIn("else step.decision = null;", self.wf)
        # validateBeforeSave gates max_iterations
        self.assertIn('Number((($("wfMaxIterationsInput") || {}).value))', self.wf)
        self.assertIn("maxIter < 1 || maxIter > 10", self.wf)
        self.assertIn("var decErr = wfValidateStepDecision(s, ids);", self.wf)

    def test_open_restores_branches_and_max_iterations(self):
        self.assertIn("decision:(s.decision && s.decision.allowed)", self.wf)
        self.assertIn("branches:(s.branches || []).map", self.wf)
        self.assertIn('default_goto:s.default_goto || "__end__"', self.wf)
        self.assertIn('$("wfMaxIterationsInput").value = String(spec.max_iterations || 3)', self.wf)
        self.assertIn("wfLayoutStepsFromSpec(spec.steps || [])", self.wf)

    def test_run_timeline_shows_decision_skip_and_iterations(self):
        self.assertIn('dc.textContent = "decision：" + s.decision', self.wf)
        self.assertIn('s.skip_reason === "branch_not_taken" ? "跳过原因：分支未选中（branch_not_taken）"', self.wf)
        self.assertIn("wfSkipReasonLabel", self.wf)
        self.assertIn("run.iterations > 0", self.wf)
        self.assertIn('"iterations: " + run.iterations', self.wf)
        self.assertIn("wf-run-iterations", self.wf)
        self.assertIn(".wf-step-dot[data-state=\"skipped\"]", CSS)
        self.assertIn("s.visits > 0", self.wf)
        # predecessor-failure skips keep their reason visible
        self.assertIn('("跳过原因：" + wfSkipReasonLabel(s.skip_reason)', self.wf)

    def test_css_branch_and_badge_styles(self):
        for needle in (".wf-decision-badge{", ".wf-branch-state-badge{",
                       ".wf-sentinel-tag{", ".wf-edge-label{",
                       ".wf-sentinel-label{", ".wf-branch-row{",
                       ".wf-decision-field{", ".wf-step-decision{",
                       ".wf-step-skip{"):
            self.assertIn(needle, CSS, needle)

    def test_no_new_persistence_in_branch_code(self):
        self.assertNotIn("localStorage", self.wf)
        self.assertNotIn("sessionStorage", self.wf)


class TestDynamicDecisionBehavior(unittest.TestCase):
    """Node-executed behaviour probe (skipped without node): extracts the
    real branch helpers + validators from app.js and exercises labels,
    validation and layout exclusion."""

    def _extract(self):
        start = JS.index("  var WF_BRANCH_SENTINELS")
        end = JS.index("  function wfSyncEdgesSvg()", start)
        return JS[start:end]

    def _extract_validate(self):
        s2 = JS.index("  function wfParseAllowed")
        e2 = JS.index("  function validateWorkflowBeforeSave()", s2)
        return JS[s2:e2]

    def test_branch_labels_and_validation_execute(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        probe = (
            "globalThis.wfState = {steps:[], selectedStepId:\"\"};\n"
            "function wfStepById(sid){ for (var i=0;i<wfState.steps.length;i++){ if (wfState.steps[i].step_id===sid) return wfState.steps[i]; } return null; }\n"
            + self._extract() + "\n" + self._extract_validate() + "\n"
            "var step = {step_id:\"s2\", decision:{key:\"route\", allowed:[\"approve\",\"reject\"]}, branches:[{when:{decision:\"approve\"}, goto:\"s3\"},{when:{summary_contains:\"通过\"}, goto:\"s4\"}], default_goto:\"__end__\"};\n"
            "wfState.steps = [{step_id:\"s3\"},{step_id:\"s4\"},{step_id:\"s2\"}];\n"
            "var ids={s2:1,s3:1,s4:1};\n"
            "console.log(JSON.stringify(wfValidateStepDecision(step, ids)));\n"
            "console.log(wfBranchEdgeLabel(step, step.branches[0]));\n"
            "console.log(wfBranchEdgeLabel(step, step.branches[1]));\n"
            "console.log(wfDefaultEdgeLabel(step));\n"
            "var bad = {step_id:\"s2\", decision:{allowed:[\"Approve\"]}, branches:[], default_goto:\"__end__\"};\n"
            "console.log(wfValidateStepDecision(bad, ids));\n"
            "var noDec = {step_id:\"s2\", decision:null, branches:[{when:{decision:\"approve\"}, goto:\"s3\"}], default_goto:\"x9\"};\n"
            "console.log(wfValidateStepDecision(noDec, ids));\n"
            "console.log(JSON.stringify(wfParseAllowed(\"approve, reject  retry\")));\n"
            "console.log(wfSkipReasonLabel(\"branch_not_taken\"));\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(probe)
            path = f.name
        try:
            out = subprocess.run([node, path], capture_output=True, text=True, timeout=30)
        finally:
            Path(path).unlink(missing_ok=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = out.stdout.strip().splitlines()
        self.assertEqual(lines[0], '""')
        self.assertEqual(lines[1], "approve \u2192 s3")
        self.assertIn("summary~\u201c通过\u201d \u2192 s4", lines[2])
        self.assertEqual(lines[3], "默认 \u2192 __end__")
        self.assertIn("不合法", lines[4])
        self.assertIn("decision 分支需要先填写", lines[5])
        self.assertEqual(json.loads(lines[6]), ["approve", "reject", "retry"])
        self.assertEqual(lines[7], "分支未选中")

    def test_extract_validate_window(self):
        # _extract_validate() stops before validateWorkflowBeforeSave();
        # the save-gate probe below extracts it separately.
        seg = self._extract_validate()
        self.assertIn("function wfValidateStepDecision", seg)
        self.assertNotIn("function validateWorkflowBeforeSave", seg)

    def test_save_gate_ids_built_before_branch_validation(self):
        # static order: ids-fill loop precedes the wfValidateStepDecision loop
        fn_start = JS.index("  function validateWorkflowBeforeSave()")
        fn_end = JS.index("  function collectWorkflowSpec()", fn_start)
        body = JS[fn_start:fn_end]
        ids_pos = body.index("ids[s0.step_id] = true;")
        dec_pos = body.index("var decErr = wfValidateStepDecision(s, ids);")
        self.assertLess(ids_pos, dec_pos)
        # exactly two loops over wfState.steps (ids pre-pass + validation pass)
        self.assertEqual(body.count("for (var i=0;i<wfState.steps.length;i++){"), 2)

    def test_save_gate_forward_goto_ok_missing_goto_rejected(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        start = JS.index("  function validateWorkflowBeforeSave()")
        end = JS.index("  function collectWorkflowSpec()", start)
        validate_fn = JS[start:end]
        fields = {"wfNameInput": "wf-test", "wfTimeLimitInput": "600", "wfMaxIterationsInput": "3"}
        probe = (
            "globalThis.wfState = {steps:[]};\n"
            "function $(id){ var v=" + json.dumps(fields) + "; return Object.prototype.hasOwnProperty.call(v,id) ? {value:v[id]} : null; }\n"
            + self._extract() + "\n" + self._extract_validate() + "\n" + validate_fn + "\n"
            "function mkStep(id, extra){ var s={step_id:id,name:id,max_retries:0,budget:{time_limit_seconds:60},decision:null,branches:[],default_goto:\"__end__\"}; if(extra){ Object.keys(extra).forEach(function(k){ s[k]=extra[k]; }); } return s; }\n"
            "var s1 = mkStep(\"s1\", {decision:{key:\"route\", allowed:[\"approve\",\"reject\"]}, branches:[{when:{decision:\"approve\"}, goto:\"s2\"},{when:{decision:\"reject\"}, goto:\"s3\"}], default_goto:\"s2\"});\n"
            "wfState.steps = [s1, mkStep(\"s2\"), mkStep(\"s3\")];\n"
            "console.log(JSON.stringify(validateWorkflowBeforeSave()));\n"
            "var bad = mkStep(\"s1\", {decision:{key:\"route\", allowed:[\"approve\"]}, branches:[{when:{decision:\"approve\"}, goto:\"s9\"}], default_goto:\"__end__\"});\n"
            "wfState.steps = [bad, mkStep(\"s2\")];\n"
            "console.log(validateWorkflowBeforeSave());\n"
            "var badDefault = mkStep(\"s1\", {default_goto:\"s9\"});\n"
            "wfState.steps = [badDefault, mkStep(\"s2\")];\n"
            "console.log(validateWorkflowBeforeSave());\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(probe)
            path = f.name
        try:
            out = subprocess.run([node, path], capture_output=True, text=True, timeout=30)
        finally:
            Path(path).unlink(missing_ok=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = out.stdout.strip().splitlines()
        self.assertEqual(lines[0], '""')  # forward goto s1->s2/s3 + default_goto s2 legal
        self.assertIn("分支 goto 不合法：s9", lines[1])
        self.assertIn("default_goto 不合法：s9", lines[2])

    def test_layout_ignores_branch_edges(self):
        layout = wf_section(JS)
        start = layout.index("function wfLayoutStepsFromSpec")
        end = layout.index("function openWorkflowOnCanvas", start)
        body = layout[start:end]
        self.assertNotIn("branches", body)
        self.assertIn("depends_on", body)


class TestWorkflowCopiesStayInSync(unittest.TestCase):
    def test_dual_js_copies_identical(self):
        a = (ROOT / "web" / "app.js").read_bytes()
        b = (ROOT / "web" / "app-20261223-2114.js").read_bytes()
        self.assertEqual(hashlib.sha256(a).hexdigest(), hashlib.sha256(b).hexdigest())
        self.assertEqual(a, b)


class TestDynamicSwitch(unittest.TestCase):
    """Task 1: workflow dynamic switch serialisation + backfill."""

    def setUp(self):
        self.wf = wf_section(JS)

    def test_markup_six_actions_and_defaults(self):
        for el in ("wfDynamicEnabledInput", "wfDynamicMaxChangesInput", "wfDynamicHint"):
            self.assertIn(f'id="{el}"', HTML, el)
        for action in ("update_input", "set_next", "add_step", "cancel_step", "cancel_run", "request_reassign"):
            self.assertIn(f'value="{action}"', HTML, action)
            self.assertIn(action, HTML)
        self.assertIn('min="1" max="10" step="1" value="5"', HTML)  # max_changes default 5
        self.assertIn("动态变更 dynamic", HTML)
        self.assertIn("enabled=false", HTML)
        self.assertIn("max_changes=5", HTML)

    def test_collect_and_normalize_helpers_exist(self):
        self.assertIn('WF_DYNAMIC_ACTIONS = ["update_input", "set_next", "add_step", "cancel_step", "cancel_run", "request_reassign"]', self.wf)
        self.assertIn("function wfCollectDynamic()", self.wf)
        self.assertIn("function wfNormalizeDynamic(raw)", self.wf)
        self.assertIn("function wfApplyDynamicToForm(dynamic)", self.wf)
        self.assertIn("wfDynamicCheckedActions", self.wf)
        self.assertIn("allowed_actions: wfDynamicCheckedActions()", self.wf)
        # defaults mirror the backend normaliser
        self.assertIn('{enabled:false, allowed_actions:[], max_changes:5}', self.wf)
        self.assertIn("Number.isInteger(mc) && mc >= 1 && mc <= 10", self.wf)

    def test_save_serializes_dynamic(self):
        self.assertIn("dynamic: wfCollectDynamic()", self.wf)
        # save gate rejects enabled-without-actions and out-of-range max_changes
        self.assertIn('dynamic.enabled=true 时 allowed_actions 不能为空', self.wf)
        self.assertIn('dynamic.max_changes 须为 1..10', self.wf)
        self.assertIn("wfDynamicEnabledInput", self.wf)
        self.assertIn("wfDynamicMaxChangesInput", self.wf)

    def test_open_backfills_dynamic_and_old_spec_defaults(self):
        self.assertIn("wfApplyDynamicToForm(spec.dynamic)", self.wf)
        # missing dynamic -> wfNormalizeDynamic({}) yields disabled defaults
        self.assertIn("var d = (raw && typeof raw === \"object\") ? raw : {};", self.wf)
        self.assertIn("enabled: !!d.enabled", self.wf)
        self.assertIn("'wfDynamicMaxChangesInput'", "") if False else None
        self.assertIn('wfApplyDynamicToForm(null)', self.wf)  # new draft resets to defaults

    def test_dynamic_behavior_defaults_and_filtering(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        start = JS.index("  var WF_DYNAMIC_ACTIONS")
        end = JS.index("  var wfState =", start)
        seg = JS[start:end]
        probe = (
            "globalThis.__els={}; function $(id){ return globalThis.__els[id]||null; }\n"
            "globalThis.document={ querySelector:function(){return null;}, querySelectorAll:function(){return []; } };\n"
            + seg + "\n"
            "console.log(JSON.stringify(wfNormalizeDynamic(undefined)));\n"
            "console.log(JSON.stringify(wfNormalizeDynamic({})));\n"
            "console.log(JSON.stringify(wfNormalizeDynamic({enabled:true, allowed_actions:['set_next','bogus','set_next','update_input'], max_changes:99})));\n"
            "console.log(JSON.stringify(wfNormalizeDynamic({enabled:true, allowed_actions:['cancel_run'], max_changes:3})));\n"
            "console.log(JSON.stringify(wfCollectDynamic()));\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(probe)
            path = f.name
        try:
            out = subprocess.run([node, path], capture_output=True, text=True, timeout=30)
        finally:
            Path(path).unlink(missing_ok=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = out.stdout.strip().splitlines()
        self.assertEqual(json.loads(lines[0]), {"enabled": False, "allowed_actions": [], "max_changes": 5})
        self.assertEqual(json.loads(lines[1]), {"enabled": False, "allowed_actions": [], "max_changes": 5})
        self.assertEqual(json.loads(lines[2]), {"enabled": True, "allowed_actions": ["set_next", "update_input"], "max_changes": 5})
        self.assertEqual(json.loads(lines[3]), {"enabled": True, "allowed_actions": ["cancel_run"], "max_changes": 3})
        self.assertEqual(json.loads(lines[4]), {"enabled": False, "allowed_actions": [], "max_changes": 5})

    def test_css_dynamic_field(self):
        for needle in (".wf-dynamic-field{", ".wf-dynamic-enabled", ".wf-msg-row[data-msg-state=\"queued\"]"):
            self.assertIn(needle, CSS, needle)


class TestMessagingAndGuardUI(unittest.TestCase):
    """Tasks 2-3: run messages, proposal approval, guard events, resume/release."""

    def setUp(self):
        self.wf = wf_section(JS)

    def test_markup_message_and_guard_regions(self):
        for el in ("wfRunMessages", "wfMsgRefreshBtn", "wfGuardEvents", "wfGuardQuarantine", "wfPausedBanner", "wfResumeRunBtn"):
            self.assertIn(f'id="{el}"', HTML, el)
        self.assertIn("智能体消息", HTML)
        self.assertIn("守门事件", HTML)
        self.assertIn("隔离名单", HTML)
        self.assertIn("恢复运行", HTML)
        self.assertIn("/v1/guard/events", HTML)
        self.assertIn("/v1/guard/quarantine", HTML)

    def test_message_api_load_and_poll_refresh(self):
        self.assertIn('"/v1/workflow-runs/" + encodeURIComponent(rid) + "/messages"', self.wf)
        self.assertIn("function loadWorkflowRunMessages(runId)", self.wf)
        self.assertIn("function renderWorkflowRunMessages()", self.wf)
        # active runs refresh messages on the same 3s poll tick
        self.assertIn("wfIsActiveRunState(run.state)", self.wf)
        self.assertIn("loadWorkflowRunMessages(runId); loadWorkflowGuardEvents(runId); loadWorkflowQuarantine();", self.wf)
        self.assertIn('stateName === "running" || stateName === "pending" || stateName === "paused"', self.wf)
        # run switch clears stale messages and reloads from the backend
        self.assertIn("wfState.runMessages = []; wfState.runMessagesRunId = \"\"", self.wf)
        self.assertIn("loadWorkflowRunMessages(item.run_id)", self.wf)

    def test_message_fields_and_safe_escaping(self):
        for field in ("message_id", "from_step_id", "from_agent_id", "to_step_id", "to_agent_id", "kind", "body", "state", "attempts", "error", "proposal_id", "proposal_state", "proposal_reason", "reassign_target"):
            self.assertIn(field, self.wf, field)
        # body rendered via textContent only — never innerHTML on message rows
        self.assertIn("body.textContent = String(item.body)", self.wf)
        self.assertNotIn("innerHTML = item.body", self.wf)
        self.assertNotIn(".innerHTML = \"\" + item.body", self.wf)
        self.assertIn("taskEl(\"div\", \"wf-msg-body\"", self.wf)
        self.assertIn("wfMsgRouteText(item)", self.wf)
        self.assertIn("from + \" \\u2192 \" + to", self.wf)
        # all five states styled distinctly
        for st in ("queued", "delivered", "acked", "failed", "expired"):
            self.assertIn(f'[data-msg-state="{st}"]', CSS, st)
        self.assertIn("暂无智能体消息", self.wf)
        self.assertIn("智能体消息加载失败", self.wf)

    def test_proposal_display_and_approval_actions(self):
        self.assertIn("wfMsgActionOf", self.wf)
        self.assertIn("payload", self.wf)
        self.assertIn("pending_approval", self.wf)
        self.assertIn("批准重派", self.wf)
        self.assertIn('"拒绝"', self.wf)
        self.assertIn("decideWorkflowProposal(rid, item.proposal_id, true)", self.wf)
        self.assertIn("decideWorkflowProposal(rid, item.proposal_id, false)", self.wf)
        self.assertIn('"/changes/" + encodeURIComponent(proposalId) + (approve ? "/approve" : "/reject")', self.wf)
        # success refreshes messages + run detail (poll)
        self.assertIn("loadWorkflowRunMessages(rid)", self.wf)
        self.assertIn("pollWorkflowRun(true)", self.wf)

    def test_guard_events_and_paused_resume(self):
        self.assertIn('"/v1/guard/events?run_id=" + encodeURIComponent(rid) + "&limit=50"', self.wf)
        self.assertIn("function loadWorkflowGuardEvents(runId)", self.wf)
        self.assertIn("function renderWorkflowGuard()", self.wf)
        for field in ("level", "rule", "action", "created_at"):
            self.assertIn(field, self.wf, field)
        self.assertIn('run.state === "paused"', self.wf)
        self.assertIn("banner.hidden = !paused", self.wf)
        self.assertIn("function resumePausedWorkflowRun()", self.wf)
        self.assertIn('"/v1/workflow-runs/" + encodeURIComponent(rid) + "/resume"', self.wf)
        self.assertIn("wfResumeRunBtn", HTML)
        self.assertIn("guard_events=", self.wf)
        self.assertIn('"guard_events: " + run.guard_events', self.wf)
        self.assertIn(".wf-paused-banner{", CSS)
        # Regression (real-browser): display:flex on .wf-paused-banner
        # overrode the UA [hidden]{display:none}, so the amber paused
        # banner stayed visible on non-paused runs. The banner must stay
        # hidden while the hidden attribute is set.
        self.assertIn(".wf-paused-banner[hidden]{display:none}", CSS)
        self.assertIn('data-guard-level="L1"', CSS)
        self.assertIn('data-guard-level="L2"', CSS)
        self.assertIn('data-guard-level="L3"', CSS)

    def test_quarantine_list_and_release(self):
        self.assertIn('apiCall("GET", "/v1/guard/quarantine")', self.wf)
        self.assertIn("function loadWorkflowQuarantine()", self.wf)
        self.assertIn("function renderWorkflowQuarantine()", self.wf)
        self.assertIn("q.active", self.wf)
        self.assertIn('textContent = "解除"', self.wf)
        self.assertIn("releaseGuardQuarantine(q.kind, q.target_id)", self.wf)
        self.assertIn("function releaseGuardQuarantine(kind, targetId)", self.wf)
        self.assertIn('kind === "node" ? "/v1/nodes/" : "/v1/agents/"', self.wf)
        self.assertIn('"/release"', self.wf)
        self.assertIn("当前无隔离项", self.wf)

    def test_failures_are_not_silent(self):
        self.assertIn('toast("恢复运行失败：" + errText(err))', self.wf)
        self.assertIn('toast("解除隔离失败：" + errText(err))', self.wf)
        self.assertIn('toast((approve ? "批准失败：" : "拒绝失败：") + errText(err))', self.wf)
        self.assertIn("智能体消息加载失败：", self.wf)

    def test_no_storage_in_new_code(self):
        self.assertNotIn("localStorage", self.wf)
        self.assertNotIn("sessionStorage", self.wf)
        # message body must never be written via innerHTML anywhere in wf section message rendering
        msg_fn = self.wf[self.wf.index("function renderWorkflowRunMessages") : self.wf.index("function loadWorkflowGuardEvents")]
        self.assertNotIn("innerHTML = String(item.body)", msg_fn)
        self.assertIn("textContent", msg_fn)

    def test_message_escaping_behavior_probe(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        start = JS.index("  function wfMsgActionOf")
        end = JS.index("  function loadWorkflowRunMessages", start)
        seg = JS[start:end]
        probe = (
            "globalThis.wfState={currentRunId:'run-1',runMessages:[],runMessagesRunId:'run-1',guardEvents:[],guardEventsRunId:'run-1',currentRun:{state:'running'}};\n"
            "function $(id){ return globalThis.__els[id]||null; }\n"
            "function taskEl(tag,cls,text){ var n={tagName:tag,className:cls||'',textContent:'',children:[],dataset:{},style:{}}; if(text!=null) n.textContent=String(text); n.appendChild=function(c){n.children.push(c);}; n.setAttribute=function(){}; n.addEventListener=function(){}; return n; }\n"
            "var host = taskEl('div',''); host.innerHTML=''; globalThis.__els={wfRunMessages:host};\n"
            "globalThis.document={ createElement:function(t){ return taskEl(t,''); } };\n"
            + seg + "\n"
            + "function renderWorkflowRunMessages(){};\n"  # placeholder replaced below
            "globalThis.__seg = 0;\n"
            "var item={from_step_id:'s1',from_agent_id:'a1',to_step_id:'s2',to_agent_id:'a2',kind:'chat',body:'<img src=x onerror=alert(1)>',state:'queued',attempts:2,proposal_state:null,payload:{action:'set_next'}};\n"
            "console.log(wfMsgRouteText(item));\n"
            "console.log(wfMsgActionOf(item));\n"
            "console.log(JSON.stringify(wfIsActiveRunState('paused')));\n"
            "console.log(JSON.stringify(wfIsActiveRunState('succeeded')));\n"
        )
        # strip the placeholder line (render fn is exercised statically above)
        probe = probe.replace("function renderWorkflowRunMessages(){};\n", "")
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
            f.write(probe)
            path = f.name
        try:
            out = subprocess.run([node, path], capture_output=True, text=True, timeout=30)
        finally:
            Path(path).unlink(missing_ok=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = out.stdout.strip().splitlines()
        self.assertIn("s1", lines[0])
        self.assertIn("a2", lines[0])
        self.assertIn("\u2192", lines[0])
        self.assertEqual(lines[1], "set_next")
        self.assertEqual(lines[2], "true")
        self.assertEqual(lines[3], "false")


if __name__ == "__main__":
    unittest.main()
