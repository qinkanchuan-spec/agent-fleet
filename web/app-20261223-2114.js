"use strict";
/* Agent Fleet console: overview map + admin tabs (register/tasks/audit). Data source:
   ONLY the same-origin control-plane API (/v1/agents) with a valid session
   cookie (or loopback dev-injected token). Owner directive: NO default demo
   fallback. Unauthenticated visitors see the login overlay + an empty state;
   API failures show an error/empty state. Fictional demo agents render ONLY
   on the explicit opt-in ?demo=1, always under a prominent Demo badge.
   Tokens live only in this closure's memory: never localStorage/sessionStorage/console/URL.
   In demo/empty/error states all write controls are disabled and never call write APIs. */
(function () {
  var reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  /* userToken: only the loopback dev-injected / manually pasted fallback,
     kept solely in this closure's memory. The primary domain flow logs in
     via POST /v1/session/login and thereafter relies on the server-issued
     HttpOnly SameSite=Strict session cookie (8h); this script never reads
     or stores the control token / session id in JS persistence. */
  var userToken = ""; /* pasted control-plane token, memory only (fallback) */
  var injected = (window.__AF_DEV_TOKEN__ || "").trim();
  var cookieAuthed = false; /* true once GET /v1/session confirms cookie login */
  var cookieRoles = [];
  function currentToken(){ return userToken || injected; }
  function hasAuth(){ return !!currentToken() || cookieAuthed; }
  /* Demo is NEVER the default: only the explicit opt-in flag ?demo=1 enables
     fictional agents, and authed-ok live data always wins over demo. */
  var demoOptIn = false;
  try { demoOptIn = new URLSearchParams(window.location.search).get("demo") === "1"; } catch(e) { demoOptIn = false; }
  var state = {
    source: "loading", /* live | empty | error-live | demo(opt-in only) */
    summary: null, agents: [], nodes: [],
    selected: null, filter: "", statusFilter: "",
    autoRotate: !reduced
  };

  var DEMO_AGENTS = [
    {agent_id:"demo-research-01", node_id:"demo-node-shanghai", mode:"dedicated", status:"online", capabilities:["research","summarize"], display_name:"研究助手 · 上海"},
    {agent_id:"demo-code-01", node_id:"demo-node-shanghai", mode:"dedicated", status:"busy", capabilities:["code","review"], display_name:"代码助手 · 上海"},
    {agent_id:"demo-data-01", node_id:"demo-node-chengdu", mode:"generic", status:"online", capabilities:["data","etl"], display_name:"数据助手 · 成都"},
    {agent_id:"demo-ops-01", node_id:"demo-node-chengdu", mode:"generic", status:"draining", capabilities:["ops","monitor"], display_name:"运维助手 · 成都"},
    {agent_id:"demo-search-01", node_id:"demo-node-beijing", mode:"dedicated", status:"offline", capabilities:["search"], display_name:"检索助手 · 北京"},
    {agent_id:"demo-search-02", node_id:"demo-node-beijing", mode:"generic", status:"online", capabilities:["search","summarize"], display_name:"检索助手 B · 北京"}
  ];


  function $(id){ return document.getElementById(id); }
  function esc(s){ return String(s == null ? "" : s).replace(/[&<>"']/g, function(c){ return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]; }); }
  function toast(msg){ var t=$("toast"); t.textContent=msg; t.classList.add("show"); setTimeout(function(){ t.classList.remove("show"); }, 3200); }

  function apiHeaders(){
    var h = {Accept:"application/json"};
    var tk = currentToken();
    if (tk) h.Authorization = "Bearer " + tk;
    return h;
  }
  function decideSource(opts){ return window.AgentFleetSource.decideSource(opts); }
  function fetchJSON(url){
    return fetch(url, {headers: apiHeaders(), credentials:"same-origin"}).then(function(r){
      if (!r.ok){ var e = new Error("HTTP " + r.status); e.status = r.status; throw e; }
      return r.json();
    });
  }
  function apiCall(method, url, body, extraHeaders){
    var opts = {method: method, credentials:"same-origin", headers: apiHeaders()};
    if (extraHeaders) for (var k in extraHeaders) opts.headers[k] = extraHeaders[k];
    if (body !== undefined){ opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    return fetch(url, opts).then(function(r){
      return r.text().then(function(txt){
        var data = null; try { data = txt ? JSON.parse(txt) : null; } catch(e) { data = {raw: txt}; }
        if (!r.ok){ var err = new Error("HTTP " + r.status + ((data && data.code) ? " " + data.code : "") + ((data && data.message) ? ": " + data.message : "")); err.status = r.status; err.data = data; throw err; }
        return data;
      });
    });
  }

  /* Effective availability (server-calibrated): the card's logical status
     adjusted by the live Gateway node connection. Demo cards carry no
     probe fields, so availability falls back to their logical status. */
  function effectiveStatus(a){ return (a && a.availability) || (a && a.status) || "offline"; }
  /* Status -> Chinese label (shared by node pills and agent pills; the
     pill-* CSS class always keeps the raw status value).  online means
     standby (adapter alive, agent idle and free to take work). */
  var STATUS_LABELS = {online:"待命", busy:"工作中", offline:"离线", draining:"排空", unknown:"未知"};
  function statusLabel(st){ return STATUS_LABELS[st] || st; }
  function agentStatusText(a){
    var eff = effectiveStatus(a);
    var own = statusLabel(a && a.status ? a.status : eff);
    return eff !== (a && a.status) ? (own + " → " + statusLabel(eff)) : own;
  }
  /* Connection label = OpenClaw node-host EXECUTION connection (the
     Gateway node channel this control plane dispatches through), NOT the
     computer's power state. A person sitting at the machine can still see
     "执行通道未连接" while their node-host process/Gateway link is down. */
  var EXEC_DISCONNECTED_LABEL = "执行通道未连接";
  function connectionLabel(n){
    if (state.source === "demo") return "演示（未校准）";
    var c = n && n.connection;
    if (c === "connected") return "执行通道已连接";
    if (c === "disconnected") return EXEC_DISCONNECTED_LABEL;
    return "未知";
  }
  function summarize(agents){
    var counts = {online:0,busy:0,offline:0,draining:0,unknown:0}, byNode = {};
    agents.forEach(function(a){
      var eff = effectiveStatus(a);
      counts[eff] = (counts[eff]||0) + 1;
      var n = byNode[a.node_id] || (byNode[a.node_id] = {node_id:a.node_id, node_display_name: a.node_display_name || null, registered_total:0, online:0,busy:0,offline:0,draining:0,unknown:0, connection:"unknown", observed_at:null, agents:[]});
      if (!n.node_display_name && a.node_display_name) n.node_display_name = a.node_display_name;
      if (a.node_connection && n.connection === "unknown"){ n.connection = a.node_connection; n.observed_at = a.node_observed_at || null; }
      n.registered_total++; n[eff]=(n[eff]||0)+1; n.agents.push(a);
    });
    return {registered_total:agents.length, online:counts.online, busy:counts.busy, offline:counts.offline, draining:counts.draining, unknown:counts.unknown,
            nodes:Object.keys(byNode).sort().map(function(k){return byNode[k];})};
  }
  /* Node title: prefer the human machine name (node_display_name from AgentCard);
     fall back to node_id ONLY when no card declares one. node_id remains
     secondary/detail text and is never used as the primary heading. */
  function nodeTitle(n){ return (n && n.node_display_name) ? n.node_display_name : (n ? n.node_id : ""); }
  function agentTitle(a){ return (a && a.display_name) ? a.display_name : (a ? a.agent_id : ""); }

  function setSource(src){
    state.source = src;
    var dot=$("connDot"), txt=$("connText"), badge=$("sourceBadge"), mb=$("mapBadge"), ts=$("taskSource");
    if (src === "live"){
      var emptyLive = !(state.agents && state.agents.length);
      dot.className="dot dot-ok"; txt.textContent = emptyLive ? "控制面已连接 · 注册表为空" : "已连接控制面";
      badge.className="badge badge-live"; badge.textContent = emptyLive ? "已连接 · 空注册表" : "真实数据 · Live";
      mb.innerHTML = emptyLive ? '<span class="badge badge-live">真实空注册表 · 尚未注册智能体</span>' : '<span class="badge badge-live">真实注册表数据</span>';
      ts.className="badge badge-live"; ts.textContent="实时状态"; ts.title="链路为可视化示意，状态取自真实节点状态";
    } else if (src === "error-live"){
      dot.className="dot dot-wait"; txt.textContent="控制面已鉴权但同步失败";
      badge.className="badge badge-wait"; badge.textContent="同步失败";
      mb.innerHTML='<span class="badge badge-wait">同步失败（未使用演示数据）</span>';
      ts.className="badge badge-wait"; ts.textContent="同步失败";
    } else if (src === "empty"){
      dot.className="dot dot-wait"; txt.textContent="未登录 · 请先登录控制面";
      badge.className="badge badge-wait"; badge.textContent="未登录 · 空状态";
      mb.innerHTML='<span class="badge badge-wait">未登录 · 登录后加载真实注册表</span>';
      ts.className="badge badge-wait"; ts.textContent="未登录";
    } else if (src === "demo"){ /* reached ONLY via explicit ?demo=1 opt-in */
      dot.className="dot dot-demo"; txt.textContent="演示模式（?demo=1 显式开启）· 非真实数据";
      badge.className="badge badge-demo"; badge.textContent="演示数据 / Demo（非真实）";
      mb.innerHTML='<span class="badge badge-demo">演示数据 / Demo · 非真实</span>';
      ts.className="badge badge-demo"; ts.textContent="演示链路（非真实）";
    } else {
      dot.className="dot dot-wait"; txt.textContent="同步中…";
      badge.className="badge badge-wait"; badge.textContent="同步中";
    }
  }

  function renderStats(){
    var s = state.summary || {registered_total:0,online:0,busy:0,offline:0,draining:0,nodes:[]};
    $("statTotal").textContent = s.registered_total;
    $("statOnline").textContent = s.online;
    $("statBusy").textContent = s.busy;
    $("statOff").textContent = s.offline + s.draining;
    $("statOffSub").textContent = "执行离线 " + s.offline + " · 排空 " + s.draining + " · 未知 " + (s.unknown||0);
    $("statNodes").textContent = (s.nodes||[]).length;
    var tot = Math.max(1, s.registered_total || 0);
    var mo = $("meterOnline"), mb = $("meterBusy"), moff = $("meterOff");
    if (mo) mo.style.width = s.registered_total ? ((s.online/tot)*100).toFixed(1) + "%" : "0%";
    if (mb) mb.style.width = s.registered_total ? ((s.busy/tot)*100).toFixed(1) + "%" : "0%";
    if (moff) moff.style.width = s.registered_total ? (((s.offline+s.draining)/tot)*100).toFixed(1) + "%" : "0%";
  }

  function nodeStatus(n){
    /* Live connection wins: a disconnected node is offline and an unknown
       node is unknown (warning), never green online — even when its cards
       still claim online/busy. */
    if (n.connection === "disconnected") return "offline";
    if (state.source !== "demo" && n.connection === "unknown" && !(n.online||n.busy||n.offline||n.draining)) return "unknown";
    if (state.source !== "demo" && n.connection && n.connection !== "connected") return n.connection === "disconnected" ? "offline" : "unknown";
    if (n.busy>0) return "busy";
    if (n.online>0) return "online";
    if (n.draining>0) return "draining";
    return "offline";
  }
  function nodeStatusLabel(n){
    var st = nodeStatus(n);
    if (state.source === "demo") return st;
    /* Disconnected node-host channel: say "执行通道未连接", never bare
       "离线" (that reads as the computer being powered off). A node that
       is merely logically offline while connected keeps "offline". */
    if (n.connection === "disconnected") return EXEC_DISCONNECTED_LABEL;
    return statusLabel(st);
  }
  function adapterText(n){
    /* Adapter heartbeat visibility (from /v1/map/summary nodes only):
       absent fields (demo/legacy payloads) render nothing. */
    if (state.source === "demo") return "";
    if (!n || (n.adapter_last_seen == null && n.adapter_stale == null)) return "";
    var t = n.adapter_last_seen ? String(n.adapter_last_seen).replace("T", " ").replace(/Z$/, "") : "";
    if (n.adapter_stale) return "适配器离线/凭证可能过期" + (t ? " · 上次心跳 " + t : "");
    return t ? ("适配器心跳 " + t) : "";
  }
  function adapterAlertHtml(n){
    var txt = adapterText(n);
    if (!txt) return "";
    var bad = !!(n.adapter_stale);
    return '<p class="adapter-hint' + (bad ? ' adapter-stale' : '') + '">' + esc(txt) + "</p>";
  }
  function calibText(n){
    if (state.source === "demo") return "";
    var t = n.observed_at ? (" · 校准 " + String(n.observed_at).replace("T", " ").replace(/Z$/, "")) : "";
    var hint = n.connection === "disconnected" ? "（执行连接，非开关机）" : "";
    var at = adapterText(n);
    return connectionLabel(n) + hint + t + (at ? " · " + at : "");
  }

  function sidebarHintText(){
    return state.source==="demo" ? "演示节点（?demo=1 非真实注册表）"
      : state.source==="empty" ? "未登录：登录后加载真实节点"
      : state.source==="error-live" ? "同步失败：空状态"
      : (state.nodes.length ? ("共 " + state.nodes.length + " 个节点") : "暂无节点");
  }
  function renderSidebar(){
    var list = $("nodeList"); list.innerHTML = "";
    var q = state.filter.toLowerCase(), sf = state.statusFilter;
    var nodes = state.nodes.filter(function(n){
      if (sf && nodeStatus(n)!==sf && !n.agents.some(function(a){return effectiveStatus(a)===sf;})) return false;
      if (!q) return true;
      if (n.node_id.toLowerCase().indexOf(q)>=0) return true;
      if ((n.node_display_name||"").toLowerCase().indexOf(q)>=0) return true;
      return n.agents.some(function(a){ return (a.agent_id+" "+(a.display_name||"")+" "+(a.capabilities||[]).join(" ")).toLowerCase().indexOf(q)>=0; });
    });
    /* Update the hint BEFORE the empty early-return: after logout the
       filtered list is empty, and a stale "共 N 个节点" must never survive. */
    var hintEl = $("sidebarHint"); if (hintEl) hintEl.textContent = sidebarHintText();
    if (!nodes.length){ list.innerHTML = '<div class="empty">' + (state.source==="empty" ? "未登录：完成右上角登录后加载真实节点" : state.source==="error-live" ? "控制面同步失败：修复后刷新" : state.source==="demo" ? "演示模式无匹配节点" : "暂无匹配节点") + '</div>'; return; }
    nodes.forEach(function(n){
      var st = nodeStatus(n);
      var card = document.createElement("button"); card.type="button"; card.className="node-card" + (state.selected===n.node_id ? " selected" : "") + (st==="offline" ? " is-offline" : "") + (st==="unknown" ? " is-unknown" : "");
      var title = nodeTitle(n);
      /* Default card: machine name + status + agent count ONLY. The long
         node_id never appears on sidebar cards (owner directive); it lives
         solely in the detail drawer. Click opens the full drawer. */
      var nTot = Math.max(1, n.registered_total || 0);
      var bar = '<div class="node-bar" aria-hidden="true">' +
        (n.online ? '<span style="width:' + ((n.online/nTot)*100).toFixed(1) + '%;background:var(--online)"></span>' : '') +
        (n.busy ? '<span style="width:' + ((n.busy/nTot)*100).toFixed(1) + '%;background:var(--busy)"></span>' : '') +
        ((n.offline+n.draining) ? '<span style="width:' + (((n.offline+n.draining)/nTot)*100).toFixed(1) + '%;background:rgba(100,116,139,.5)"></span>' : '') +
        (n.unknown ? '<span style="width:' + ((n.unknown/nTot)*100).toFixed(1) + '%;background:var(--amber)"></span>' : '') +
        '</div>';
      card.innerHTML = "<h4>" + esc(title) + ' <span class="pill pill-' + st + '">' + esc(nodeStatusLabel(n)) + "</span></h4>" +
        "<p>智能体 " + n.registered_total + " 个 · " + esc(calibText(n) || "点击查看全部") + "</p>" + adapterAlertHtml(n) + bar;
      card.addEventListener("click", function(){ openNode(n.node_id); });
      list.appendChild(card);
    });
    var hintEl2 = $("sidebarHint"); if (hintEl2) hintEl2.textContent = sidebarHintText();
  }

  var FLOW = [
    ["pending","待领取","控制面账本"], ["leased","已租约","节点 claim + fencing"],
    ["running","执行中","节点开始执行"], ["checkpointed","检查点","进度回传"],
    ["done","已完成","结果回传闭环"], ["failed→retrying","失败重试","结构化错误回传"]
  ];
  function renderFlow(){
    var host = $("taskFlow"); host.innerHTML = "";
    FLOW.forEach(function(f,i){
      var cls = "flow-step" + (f[0]==="done" ? " is-done" : (f[0].indexOf("failed")>=0 ? " is-branch" : ""));
      var d=document.createElement("div"); d.className=cls;
      var delay = (i * 0.45).toFixed(2) + "s";
      d.innerHTML = "<span class='flow-pulse' style='animation-delay:" + delay + "' aria-hidden='true'></span>" +
        "<div class='flow-step-top'><b>" + esc(f[0]) + "</b></div>" +
        "<span class='flow-zh'>" + esc(f[1]) + "</span>" +
        "<span class='flow-sub'>" + esc(f[2]) + "</span>";
      host.appendChild(d);
    });
  }

  /* Node detail drawer: machine name heading, full status stats, and ALL
     of the node's AgentCards (display_name/agent_id, status, capabilities,
     mode) — paged (20/page) and searchable/sortable for nodes holding
     dozens of agents. Never truncates to a preview count. */
  var lastTaskId = ""; /* forward decl; task section re-reads sessionStorage */
  var bulkBatchId = ""; /* forward decl; bulk section owns the value */
  var DRAWER_PAGE = 20;
  var drawerState = {nodeId: null, query: "", status: "", page: 0};
  /* Agent detail (inside the drawer): "当前工作" active-task summaries +
     task-style dispatch form. Polling is generation-guarded: opening a
     different agent, closing the drawer, or clearing auth all bump the
     generation and cancel the timer, so a stale in-flight response can
     never render into a newer agent's view. */
  var AGENT_ACTIVE_POLL_MS = 5000;
  var agentDetail = {agentId: "", agent: null, nodeId: "", tasks: [], error: "", gen: 0, chatGen: 0, inFlight: false, timer: null, chatTimer: null, hasLoaded: false, chatTid: "", chatPoll: null};
  function stopAgentPolling(){
    if (agentDetail.timer !== null){ clearTimeout(agentDetail.timer); agentDetail.timer = null; }
    if (agentDetail.chatTimer !== null){ clearTimeout(agentDetail.chatTimer); agentDetail.chatTimer = null; }
    agentDetail.gen++; /* invalidate any in-flight active-tasks fetch */
    agentDetail.chatGen++; /* invalidate any in-flight created-task poll */
    agentDetail.inFlight = false;
    agentDetail.chatTid = ""; /* leaving/switch/logout: embedded progress no longer applies */
    agentDetail.chatPoll = null;
  }
  /* Visibility pause: clear timers WITHOUT bumping generations, so returning
     to the tab can resume the same embedded task-progress poll instead of
     leaving a stale "running" card on screen (tab switch must not kill it). */
  function pauseAgentPolling(){
    if (agentDetail.timer !== null){ clearTimeout(agentDetail.timer); agentDetail.timer = null; }
    if (agentDetail.chatTimer !== null){ clearTimeout(agentDetail.chatTimer); agentDetail.chatTimer = null; }
  }
  function clearAgentDetailView(){
    stopAgentPolling();
    agentDetail.agentId = ""; agentDetail.agent = null; agentDetail.nodeId = "";
    agentDetail.tasks = []; agentDetail.error = ""; agentDetail.hasLoaded = false;
  }
  document.addEventListener("visibilitychange", function(){
    if (document.hidden){ pauseAgentPolling(); return; }
    if (!(agentDetail.agentId && hasAuth() && $("drawer") && $("drawer").classList.contains("open"))) return;
    fetchAgentActiveTasks();
    if (agentDetail.chatTid && typeof agentDetail.chatPoll === "function") agentDetail.chatPoll();
  });
  window.__afStopAgentPolling = stopAgentPolling;
  window.__afClearAgentDetailView = clearAgentDetailView;
  function agentActiveSummary(t){
    if (!t || typeof t !== "object") return "暂无进行中的控制面任务";
    var parts = [String(t.state || "—")];
    if (typeof t.sequence === "number") parts.push("sequence " + t.sequence);
    if (t.input_preview) parts.push(String(t.input_preview));
    if (t.checkpoint && t.checkpoint.summary) parts.push("检查点：" + String(t.checkpoint.summary));
    if (t.updated_at) parts.push("更新于 " + String(t.updated_at));
    return parts.join(" · ");
  }
  function renderAgentActiveTasks(tasks, errMsg){
    var host = $("agentActiveList"); if (!host) return;
    host.innerHTML = "";
    if (errMsg){
      host.appendChild(taskEl("div", "audit-degraded", "当前工作不可读：" + errMsg + "。未显示任何任务数据（不会伪造进度）；普通本地聊天正文不在控制面账本内，仅显示 agent 的 busy 状态。"));
      return;
    }
    if (!tasks || !tasks.length){
      host.appendChild(taskEl("p", "hint", "暂无进行中的控制面任务（该智能体当前没有 leased/running/checkpointed/cancelling 任务）。普通本地聊天正文不在控制面账本内，仅能看到其 busy 状态。"));
      return;
    }
    tasks.forEach(function(t){
      var card = document.createElement("div"); card.className = "agent-task-card";
      var head = document.createElement("div"); head.className = "agent-task-head";
      var badge = document.createElement("span");
      badge.className = "badge task-state-badge " + taskStatePillClass(t.state);
      badge.textContent = String(t.state || "未知") + (typeof t.sequence === "number" ? " · sequence " + t.sequence : "");
      head.appendChild(badge);
      var jumpBtn = document.createElement("button"); jumpBtn.type = "button";
      jumpBtn.className = "btn btn-ghost btn-compact"; jumpBtn.textContent = "查看任务进度 →";
      jumpBtn.setAttribute("aria-label", "在任务管理查看任务进度");
      jumpBtn.addEventListener("click", function(){
        if (!t.task_id) return;
        $("taskIdInput").value = String(t.task_id); $("auditTaskIdInput").value = String(t.task_id);
        switchToTab("tasks"); queryTaskProgress(String(t.task_id));
      });
      head.appendChild(jumpBtn);
      card.appendChild(head);
      function kvRow(k, v){
        var dt = document.createElement("dt"); dt.textContent = k;
        var dd = document.createElement("dd"); dd.textContent = v;
        return [dt, dd];
      }
      var kv = document.createElement("dl"); kv.className = "kv";
      var rows = [];
      rows.push(["task_id", t.task_id || "—"]);
      rows.push(["状态", String(t.state || "—") + (typeof t.sequence === "number" ? " · sequence " + t.sequence : "")]);
      if (t.lease) rows.push(["lease.fencing_token", String(t.lease.fencing_token != null ? t.lease.fencing_token : "—")]);
      if (t.input_preview) rows.push(["输入预览", String(t.input_preview)]);
      if (t.checkpoint){
        var cp = "检查点 " + String(t.checkpoint.checkpoint_id || "—") + " · sequence " + String(t.checkpoint.sequence != null ? t.checkpoint.sequence : "—");
        if (t.checkpoint.created_at) cp += " · " + String(t.checkpoint.created_at);
        if (t.checkpoint.summary) cp += " · " + String(t.checkpoint.summary);
        rows.push(["checkpoint", cp]);
      }
      if (t.created_at) rows.push(["创建时间", String(t.created_at)]);
      if (t.updated_at) rows.push(["更新时间", String(t.updated_at)]);
      rows.forEach(function(r){ var pair = kvRow(r[0], r[1]); kv.appendChild(pair[0]); kv.appendChild(pair[1]); });
      card.appendChild(kv);
      host.appendChild(card);
    });
  }
  function scheduleAgentPoll(gen){
    if (agentDetail.timer !== null){ clearTimeout(agentDetail.timer); agentDetail.timer = null; }
    if (gen !== agentDetail.gen || !agentDetail.agentId || document.hidden || !hasAuth()) return;
    agentDetail.timer = setTimeout(function(){
      agentDetail.timer = null;
      fetchAgentActiveTasks();
    }, AGENT_ACTIVE_POLL_MS);
  }
  function fetchAgentActiveTasks(){
    var agentId = agentDetail.agentId;
    if (!agentId || agentDetail.inFlight || !hasAuth()) return Promise.resolve();
    agentDetail.inFlight = true;
    var gen = agentDetail.gen;
    return apiCall("GET", "/v1/agents/" + encodeURIComponent(agentId) + "/active-tasks").then(function(r){
      if (gen !== agentDetail.gen || agentDetail.agentId !== agentId) return; /* stale: newer agent/logout wins */
      agentDetail.inFlight = false;
      agentDetail.tasks = (r && Array.isArray(r.tasks)) ? r.tasks : [];
      agentDetail.error = ""; agentDetail.hasLoaded = true;
      renderAgentActiveTasks(agentDetail.tasks, "");
      scheduleAgentPoll(gen);
    }).catch(function(err){
      if (gen !== agentDetail.gen || agentDetail.agentId !== agentId) return;
      agentDetail.inFlight = false;
      if (err && err.status === 401){ clearAllRealData("agent-active-unauthorized"); return; }
      agentDetail.error = errText(err); agentDetail.hasLoaded = true;
      renderAgentActiveTasks(agentDetail.tasks, agentDetail.error);
      scheduleAgentPoll(gen);
    });
  }
  function openAgentDetail(agentId, nodeId){
    var a = null;
    state.agents.forEach(function(x){ if (x.agent_id === agentId) a = x; });
    if (!a) return;
    stopAgentPolling();
    var gen = agentDetail.gen;
    agentDetail.agentId = agentId; agentDetail.agent = a; agentDetail.nodeId = nodeId || a.node_id || "";
    agentDetail.tasks = []; agentDetail.error = ""; agentDetail.hasLoaded = false;
    var eff = effectiveStatus(a);
    var body = $("drawerBody");
    body.innerHTML = "";
    var backBtn = document.createElement("button"); backBtn.type = "button";
    backBtn.className = "btn btn-ghost btn-compact"; backBtn.textContent = "← 返回节点";
    backBtn.setAttribute("aria-label", "返回节点详情");
    backBtn.addEventListener("click", function(){ openNode(agentDetail.nodeId); });
    body.appendChild(backBtn);
    var h = document.createElement("h3");
    h.textContent = agentTitle(a) + " ";
    var pill = document.createElement("span");
    pill.className = "pill pill-" + eff;
    pill.textContent = agentStatusText(a);
    h.appendChild(pill);
    body.appendChild(h);
    var subidLine = document.createElement("p"); subidLine.className = "drawer-subid";
    subidLine.textContent = a.agent_id + " · 节点 " + (agentDetail.nodeId || a.node_id || "");
    body.appendChild(subidLine);
    var dl = document.createElement("dl"); dl.className = "kv";
    function kvRow2(k, v){
      var dt = document.createElement("dt"); dt.textContent = k;
      var dd = document.createElement("dd"); dd.textContent = v;
      dl.appendChild(dt); dl.appendChild(dd);
    }
    kvRow2("agent_id", a.agent_id);
    kvRow2("display_name", a.display_name || "—");
    kvRow2("node_id", a.node_id || "—");
    kvRow2("mode", a.mode || "—");
    kvRow2("能力", (a.capabilities || []).join(", ") || "—");
    kvRow2("状态", String(a.status || "—") + (eff !== a.status ? " → " + eff : ""));
    kvRow2("memory_scope", a.memory_scope || "—");
    body.appendChild(dl);
    var activeH = document.createElement("h4"); activeH.style.margin = "16px 0 8px";
    activeH.textContent = "当前工作";
    body.appendChild(activeH);
    var activeNote = document.createElement("p"); activeNote.className = "hint";
    activeNote.textContent = "仅显示控制面账本中的进行中任务（状态 / 输入预览 / 检查点摘要）。普通本地聊天正文不在账本内，不会读取或展示，仅以 busy 状态提示。";
    body.appendChild(activeNote);
    var activeList = document.createElement("div"); activeList.id = "agentActiveList"; activeList.className = "agent-active-list";
    activeList.appendChild(taskEl("p", "hint", state.source === "demo" ? "演示模式：不查询真实控制面任务。" : "正在查询该智能体的进行中任务…"));
    body.appendChild(activeList);
    var chatH = document.createElement("h4"); chatH.style.margin = "16px 0 8px";
    chatH.textContent = "派发对话任务（任务式对话）";
    body.appendChild(chatH);
    var chatNote = document.createElement("p"); chatNote.className = "hint";
    chatNote.textContent = "这是任务式对话，不是流式聊天：提交后创建一条 dedicated 控制面任务，节点领取并执行完成后以结果回传闭环；回复以任务进度与 result_ref 引用呈现（本页不会自动抓取引用内容）。普通本地聊天正文不在此读取。";
    body.appendChild(chatNote);
    var form = document.createElement("form"); form.id = "agentChatForm"; form.className = "agent-chat-form";
    var ta = document.createElement("textarea"); ta.id = "agentChatInput"; ta.rows = 3; ta.required = true;
    ta.placeholder = "输入要发送给该智能体的任务内容（prompt）…";
    ta.setAttribute("aria-label", "对话任务内容");
    form.appendChild(ta);
    var actions = document.createElement("div"); actions.className = "form-actions";
    var sendBtn = document.createElement("button"); sendBtn.type = "submit";
    sendBtn.className = "btn btn-primary write-btn"; sendBtn.textContent = "派发对话任务";
    actions.appendChild(sendBtn);
    var resultEl = document.createElement("span"); resultEl.id = "agentChatResult"; resultEl.className = "result-text"; resultEl.setAttribute("role", "status");
    actions.appendChild(resultEl);
    form.appendChild(actions);
    body.appendChild(form);
    var progressHost = document.createElement("div"); progressHost.id = "agentChatProgress"; progressHost.className = "agent-chat-progress";
    body.appendChild(progressHost);
    form.addEventListener("submit", function(e){
      e.preventDefault();
      if (!hasAuth() || state.source !== "live"){ resultEl.textContent = "未登录/演示模式：禁止调用真实写接口"; toast("未登录/演示模式：禁止调用真实写接口"); return; }
      var promptText = ta.value.trim();
      if (!promptText){ resultEl.textContent = "请先输入任务内容"; return; }
      sendBtn.disabled = true;
      var reqBody = {
        idempotency_key: "chat-" + agentId + "-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10),
        mode: "dedicated",
        target: { node_id: a.node_id, agent_id: a.agent_id },
        input: { prompt: promptText },
        acceptance: ["返回明确回复"],
        budget: { time_limit_seconds: 120 },
        permission_scope: ["tasks.create", "tasks.read"]
      };
      apiCall("POST", "/v1/tasks", reqBody).then(function(task){
        var tid = task && task.task_id ? String(task.task_id) : "";
        resultEl.textContent = tid ? ("任务已创建：" + tid + "（" + (task.state || "—") + "）") : "任务已创建";
        if (tid){
          try { sessionStorage.setItem("af-last-task-id", tid); } catch(_e) {}
          lastTaskId = tid;
          $("taskIdInput").value = tid; $("auditTaskIdInput").value = tid;
          if (typeof rememberTaskId === "function") rememberTaskId(tid, false);
          progressHost.innerHTML = "";
          var note = document.createElement("p"); note.className = "hint";
          note.textContent = "任务进度已嵌入下方并同步到任务管理页（可点「查看任务进度」跳转）；新任务在被领取前不在“当前工作”列表（仅 leased/running/checkpointed/cancelling）。";
          progressHost.appendChild(note);
          var jump = document.createElement("button"); jump.type = "button";
          jump.className = "btn btn-ghost btn-compact"; jump.textContent = "查看任务进度 →";
          jump.setAttribute("aria-label", "在任务管理查看新任务进度");
          jump.addEventListener("click", function(){
            switchToTab("tasks"); queryTaskProgress(tid);
          });
          progressHost.appendChild(jump);
          /* Honest embedded progress: poll the single-task endpoint until
             terminal, reusing the same task detail rendering vocabulary. */
          var pollGen = ++agentDetail.chatGen;
          var pollTid = tid;
          function pollCreated(){
            if (pollGen !== agentDetail.chatGen || agentDetail.agentId !== agentId) return;
            apiCall("GET", "/v1/tasks/" + encodeURIComponent(pollTid)).then(function(t){
              if (pollGen !== agentDetail.chatGen || agentDetail.agentId !== agentId) return;
              progressHost.innerHTML = "";
              var mini = document.createElement("div"); mini.className = "agent-task-card";
              var mh = document.createElement("div"); mh.className = "agent-task-head";
              var mbadge = document.createElement("span");
              mbadge.className = "badge task-state-badge " + taskStatePillClass(t.state);
              mbadge.textContent = String(t.state || "未知") + (typeof t.sequence === "number" ? " · sequence " + t.sequence : "");
              mh.appendChild(mbadge); mini.appendChild(mh);
              var mnote = document.createElement("p"); mnote.className = "hint";
              mnote.textContent = agentActiveSummary(t);
              mini.appendChild(mnote);
              if (t.result_ref){
                var rnote = document.createElement("p"); rnote.className = "task-result-note";
                rnote.textContent = "result_ref：" + String(t.result_ref) + "（仅作引用展示，本页不会自动请求该引用或其内容）";
                mini.appendChild(rnote);
              }
              progressHost.appendChild(mini);
              if (!isTerminalTaskState(t.state)) scheduleCreatedPoll();
            }).catch(function(err){
              if (pollGen !== agentDetail.chatGen || agentDetail.agentId !== agentId) return;
              progressHost.innerHTML = "";
              progressHost.appendChild(taskEl("div", "audit-degraded", "任务进度不可读：" + errText(err) + "。已创建的 task_id 仍保留在上方结果中，未伪造任何进度。"));
              scheduleCreatedPoll();
            });
          }
          function scheduleCreatedPoll(){
            if (pollGen !== agentDetail.chatGen || document.hidden) return;
            if (agentDetail.chatTimer !== null){ clearTimeout(agentDetail.chatTimer); agentDetail.chatTimer = null; }
            agentDetail.chatTimer = setTimeout(function(){
              agentDetail.chatTimer = null; pollCreated();
            }, AGENT_ACTIVE_POLL_MS);
          }
          agentDetail.chatTid = tid;
          agentDetail.chatPoll = pollCreated;
          pollCreated();
        }
        toast("对话任务已派发" + (tid ? "：" + tid : ""));
      }).catch(function(err){
        resultEl.textContent = "失败：" + errText(err);
        toast("派发失败：" + errText(err));
      }).finally(function(){ sendBtn.disabled = false; });
    });
    $("drawer").classList.add("open"); $("drawer").setAttribute("aria-hidden", "false");
    if (state.source !== "demo" && hasAuth()) fetchAgentActiveTasks();
    else scheduleAgentPoll(agentDetail.gen);
    if (reduced) draw(performance.now());
  }

  function drawerFilteredAgents(n){
    var q = drawerState.query.trim().toLowerCase();
    var list = n.agents.slice().sort(function(a,b){ return agentTitle(a).localeCompare(agentTitle(b)) || a.agent_id.localeCompare(b.agent_id); });
    return list.filter(function(a){
      if (drawerState.status && effectiveStatus(a) !== drawerState.status && a.status !== drawerState.status) return false;
      if (!q) return true;
      return (a.agent_id+" "+(a.display_name||"")+" "+(a.capabilities||[]).join(" ")+" "+(a.mode||"")).toLowerCase().indexOf(q) >= 0;
    });
  }
  function renderDrawerAgents(){
    var n = null;
    state.nodes.forEach(function(x){ if (x.node_id===drawerState.nodeId) n=x; });
    var host = $("drawerAgentList"); if (!n || !host) return;
    var filtered = drawerFilteredAgents(n);
    var pages = Math.max(1, Math.ceil(filtered.length / DRAWER_PAGE));
    if (drawerState.page >= pages) drawerState.page = pages - 1;
    if (drawerState.page < 0) drawerState.page = 0;
    var start = drawerState.page * DRAWER_PAGE;
    host.innerHTML = "";
    if (!filtered.length){ host.innerHTML = "<div class='empty'>该节点暂无匹配智能体</div>"; }
    filtered.slice(start, start + DRAWER_PAGE).forEach(function(a){
      var eff = effectiveStatus(a);
      var row = document.createElement("button"); row.type = "button"; row.className = "agent-row agent-row-button";
      row.setAttribute("aria-label", "查看智能体详情：" + agentTitle(a));
      var head = document.createElement("div"); head.className = "agent-row-head";
      var titleEl = document.createElement("b"); titleEl.textContent = agentTitle(a);
      head.appendChild(titleEl);
      var pill = document.createElement("span"); pill.className = "pill pill-" + eff;
      pill.textContent = agentStatusText(a);
      head.appendChild(pill);
      row.appendChild(head);
      var idLine = document.createElement("p"); idLine.className = "agent-id"; idLine.textContent = a.agent_id;
      row.appendChild(idLine);
      var metaLine = document.createElement("p");
      metaLine.textContent = (a.mode || "") + " · " + (a.capabilities || []).join(", ");
      row.appendChild(metaLine);
      var viewLine = document.createElement("p"); viewLine.className = "agent-view-hint";
      viewLine.textContent = "查看详情 → 当前工作 / 对话任务";
      row.appendChild(viewLine);
      row.addEventListener("click", function(){ openAgentDetail(a.agent_id, n.node_id); });
      host.appendChild(row);
    });
    var info = $("drawerPageInfo");
    if (info) info.textContent = "共 " + filtered.length + " 个" + (filtered.length!==n.agents.length ? "（节点共 " + n.agents.length + " 个）" : "") +
      " · 第 " + (drawerState.page+1) + "/" + pages + " 页";
    var prev = $("drawerPrevBtn"), next = $("drawerNextBtn");
    if (prev) prev.disabled = drawerState.page <= 0;
    if (next) next.disabled = drawerState.page >= pages - 1;
  }
  function openNode(nodeId){
    var n = null;
    state.nodes.forEach(function(x){ if (x.node_id===nodeId) n=x; });
    if (!n) return;
    /* Opening/returning to a node view supersedes any agent-detail poll. */
    clearAgentDetailView();
    state.selected = nodeId;
    drawerState = {nodeId: nodeId, query: "", status: "", page: 0};
    var title = nodeTitle(n);
    var st = nodeStatus(n);
    $("drawerBody").innerHTML =
      "<h3>" + esc(title) + ' <span class="pill pill-' + st + '">' + esc(nodeStatusLabel(n)) + "</span></h3>" +
      "<p class='drawer-subid'>" + esc(n.node_id) + "</p>" +
      '<p style="color:var(--muted);font-size:12.5px">' + (state.source==="demo" ? "演示数据 / Demo（非真实注册表）" : "真实节点 · 独立 Gateway") + "</p>" +
      "<dl class='kv'>" +
      "<dt>机器名</dt><dd>" + esc(n.node_display_name || "—（未设置 node_display_name）") + "</dd>" +
      "<dt>node_id</dt><dd>" + esc(n.node_id) + "</dd>" +
      "<dt>状态</dt><dd>" + esc(st) + "</dd>" +
      "<dt>智能体总数</dt><dd>" + n.registered_total + "</dd>" +
      "<dt>待命 / 工作中</dt><dd>" + n.online + " / " + n.busy + "</dd>" +
      "<dt>执行离线 / 排空</dt><dd>" + n.offline + " / " + n.draining + "</dd>" +
      (n.adapter_last_seen != null || n.adapter_stale != null ? "<dt>适配器心跳</dt><dd>" + esc(n.adapter_last_seen || "暂无") + (n.adapter_stale ? " · <span class='adapter-stale'>适配器离线/凭证可能过期</span>" : "") + "</dd>" : "") +
      (state.source==="demo" ? "" : "<dt>执行连接</dt><dd>" + esc(connectionLabel(n)) + "（OpenClaw node-host 执行连接，非电脑开关机状态）</dd><dt>最后校准</dt><dd>" + esc(n.observed_at || "暂无（校准未成功）") + "</dd>") + "</dl>" +
      "<h4 style='margin:16px 0 8px'>全部智能体（" + n.agents.length + "）</h4>" +
      "<div class='drawer-tools'>" +
      "<input id='drawerSearch' type='search' placeholder='搜索名称 / agent_id / 能力…' aria-label='搜索节点智能体'>" +
      "<select id='drawerStatus' aria-label='智能体状态筛选'><option value=''>全部状态</option><option>online</option><option>busy</option><option>offline</option><option>draining</option></select>" +
      "</div>" +
      "<div id='drawerAgentList' class='drawer-agent-list'></div>" +
      "<div class='drawer-pager'><button id='drawerPrevBtn' class='btn btn-ghost' type='button'>上一页</button>" +
      "<span id='drawerPageInfo' class='hint'></span>" +
      "<button id='drawerNextBtn' class='btn btn-ghost' type='button'>下一页</button></div>";
    $("drawerSearch").addEventListener("input", function(e){ drawerState.query = e.target.value; drawerState.page = 0; renderDrawerAgents(); });
    $("drawerStatus").addEventListener("change", function(e){ drawerState.status = e.target.value; drawerState.page = 0; renderDrawerAgents(); });
    $("drawerPrevBtn").addEventListener("click", function(){ drawerState.page -= 1; renderDrawerAgents(); });
    $("drawerNextBtn").addEventListener("click", function(){ drawerState.page += 1; renderDrawerAgents(); });
    renderDrawerAgents();
    $("drawer").classList.add("open"); $("drawer").setAttribute("aria-hidden","false");
    /* Drawer open: map animation pauses (static frame retained). */
    renderSidebar(); /* reflect selected highlight on the sidebar card */
    if (reduced) draw(performance.now());
  }
  function closeDrawer(clearBody){
    /* Closing the drawer (incl. logout's closeDrawer(true)) must stop the
       agent-detail poll and drop its data, so no task text survives hidden. */
    clearAgentDetailView();
    $("drawer").classList.remove("open"); $("drawer").setAttribute("aria-hidden","true");
    state.selected=null; drawerState.nodeId = null; drawerState.query = ""; drawerState.status = ""; drawerState.page = 0;
    /* Logout/error paths pass clearBody: the drawer DOM must not retain a
       previous session's node/agent data even while visually hidden. */
    if (clearBody){ var db = $("drawerBody"); if (db) db.innerHTML = ""; }
    hideMapTip(); renderSidebar();
    /* Drawer closed: resume the (throttled) map loop if visible. */
    if (reduced) draw(performance.now()); else resumeMapLoop();
  }
  /* ---- Logout / auth-loss cleanup (single entry point) ----
     Clears EVERY real-data surface: drawer (closed + emptied), map/sidebar
     data (via the caller's empty applyData), task detail + form results,
     audit results, bulk status + one-time commands, register/task result
     texts and the last-task pointer, then returns to the overview tab.
     Called on logout and whenever a load definitively fails as
     unauthenticated, so stale authorized data is never shown post-logout
     on any tab. Defined here (before bulk section) and exposed for the
     bulk module's deferred cleanup. */
  function clearAllRealData(reason){
    /* Task progress polling stops FIRST here (the single cleanup entry used
       by logout / token-clear / load-error / bulk 401): timer cancelled,
       generation invalidated so any in-flight task+audit response is
       dropped, and in-memory task/audit/recent state emptied below. */
    if (typeof stopTaskPolling === "function") stopTaskPolling();
    if (typeof stopWorkflowPolling === "function") stopWorkflowPolling();
    if (typeof clearWorkflowView === "function") clearWorkflowView();
    if (typeof clearAgentDetailView === "function") clearAgentDetailView();
    closeDrawer(true);
    var setText = function(id, v){ var el = $(id); if (el) el.textContent = v; };
    var setHtml = function(id, v){ var el = $(id); if (el) el.innerHTML = v; };
    setHtml("taskDetail", "<p class='hint'>尚未查询任务。登录后查询结果将显示在此处。</p>");
    setHtml("auditList", "<p class='hint'>输入 task_id 后查询；未登录时不显示任何历史结果。</p>");
    setHtml("bulkStatusList", "<p class='hint'>签发后此处显示逐节点状态与失败原因（脱敏，不含命令）。已登录状态下无历史批次。</p>");
    setText("taskResult", ""); setText("registerResult", ""); setText("bulkResult", "");
    setText("bulkRevokeResult", "");
    var taskHintEl = $("taskRefreshHint"); if (taskHintEl) taskHintEl.textContent = "查询后显示真实状态与按 sequence 排序的审计时间线；活跃任务约每 5 秒自动刷新，终态自动停止，页面隐藏时暂停。";
    var auditHintEl = $("auditHint"); if (auditHintEl) auditHintEl.textContent = "审计不可读时将明确提示并保留失败原因，不会伪造成时间线。事件按 sequence 升序展示。";
    var recentWrap = $("taskRecentWrap"); if (recentWrap) recentWrap.classList.add("hidden");
    var recentList = $("taskRecentList"); if (recentList) recentList.innerHTML = "";
    if (typeof clearTaskViewState === "function") clearTaskViewState();
    ["taskIdInput", "auditTaskIdInput", "takeoverNodeInput", "takeoverReasonInput", "bulkBatchIdInput"].forEach(function(id){
      var el = $(id); if (el) el.value = "";
    });
    try { sessionStorage.removeItem("af-last-task-id"); } catch(e) {}
    lastTaskId = "";
    if (typeof bulkClearSecrets === "function") bulkClearSecrets(reason);
    bulkBatchId = "";
    switchToTab("overview");
  }
  window.__afClearAllRealData = clearAllRealData;

  /* ---------- 3D map (Canvas, software projection — Abyssal Aurora Orbital Map) ---------- */
  var canvas = $("mapCanvas"), ctx = canvas.getContext("2d");
  var view = {rx:-0.38, ry:0.46, scale:1, tx:0, ty:0};
  var spheres = []; /* {x,y,z,r,node,status,...} nodes + agent satellites */
  var particles = [];
  var COLORS = {online:"#2dd4bf", busy:"#f59e0b", offline:"#64748b", draining:"#c8a96e", unknown:"#f59e0b"};
  var GLOWS = {
    online:"rgba(45,212,191,", busy:"rgba(245,158,11,",
    offline:"rgba(100,116,139,", draining:"rgba(200,169,110,", unknown:"rgba(245,158,11,"
  };

  function hashSeed(s){ var h=2166136261; for(var i=0;i<s.length;i++){ h^=s.charCodeAt(i); h=Math.imul(h,16777619);} return (h>>>0)/4294967295; }
  function updateZoomReadout(){
    var z = $("mapZoomReadout");
    if (z) z.textContent = view.scale.toFixed(2) + "×";
  }
  function rebuildScene(){
    spheres = []; particles = [];
    var nodes = state.nodes;
    var count = Math.max(1, nodes.length);
    var orbitBase = Math.min(248, 152 + count * 20);
    nodes.forEach(function(n,i){
      var a = (i/count)*Math.PI*2 + 0.55 + (hashSeed(n.node_id)-0.5)*0.28;
      var rxOrbit = orbitBase * (count === 4 ? 1.06 : 1.0);
      var rzOrbit = orbitBase * 0.88;
      var nx = Math.cos(a)*rxOrbit, nz = Math.sin(a)*rzOrbit;
      var ny = (i % 2 === 0 ? -1 : 1) * (24 + hashSeed(n.node_id+"y")*36);
      var title = nodeTitle(n);
      var nodeR = 22 + Math.min(18, Math.sqrt(n.registered_total) * 3.6);
      spheres.push({
        x:nx, y:ny, z:nz, r:nodeR,
        node:n.node_id, title:title, count:n.registered_total,
        status:nodeStatus(n), main:true,
        orbitTilt:(hashSeed(n.node_id+"t")-0.5)*0.55, _phaseSeed:hashSeed(n.node_id)
      });
      var agCount = n.agents.length;
      n.agents.forEach(function(ag,j){
        /* Distribute agents evenly on tilted local orbital rings so large nodes
           (19–23 agents) read as luminous planetary rings instead of overlapping blobs. */
        var ring = agCount > 12 ? (j % 2) : 0;
        var inRingCount = agCount > 12 ? Math.ceil(agCount / (ring === 0 ? 2 : 2)) : agCount;
        var idxInRing = agCount > 12 ? Math.floor(j / 2) : j;
        var aa = (idxInRing / Math.max(1, inRingCount)) * Math.PI * 2 + ring * 0.42 + hashSeed(ag.agent_id) * 0.12;
        var rr = nodeR + (ring === 0 ? 24 : 42) + hashSeed(ag.agent_id) * 4;
        var tilt = (ring === 0 ? 0.34 : -0.26);
        var sx = nx + Math.cos(aa) * rr;
        var sz = nz + Math.sin(aa) * rr;
        var sy = ny + Math.sin(aa) * rr * tilt + (hashSeed(ag.agent_id+"z")-0.5)*10;
        spheres.push({
          x:sx, y:sy, z:sz,
          r:4.5 + hashSeed(ag.agent_id)*2.6,
          node:n.node_id, agent:ag.agent_id, agentTitle:agentTitle(ag),
          status:effectiveStatus(ag)||"offline", main:false,
          px:nx, py:ny, pz:nz
        });
      });
    });
    /* Starfield density scaled to viewport: 72 desktop, fewer on mobile. */
    var particleCount = (window.innerWidth && window.innerWidth <= 640) ? 44 : 72;
    for (var p=0;p<particleCount;p++){
      var pr = 180 + Math.random()*360;
      var pa = Math.random()*Math.PI*2;
      var depth = Math.random();
      particles.push({
        x:Math.cos(pa)*pr, y:(Math.random()-0.5)*360, z:Math.sin(pa)*pr,
        s:0.6 + depth*1.6, a:0.2 + depth*0.55,
        amber: Math.random() > 0.90, phase: Math.random()*Math.PI*2
      });
    }
  }
  /* Per-frame projection context: trig + scale computed ONCE per draw and
     shared by every project() call (rings, particles, sort, hits). */
  var projCtx = null;
  function project(p, W, H){
    var c = projCtx;
    if (!c || c.W !== W || c.H !== H){
      c = projCtx = {
        W:W, H:H,
        cx:Math.cos(view.rx), sx:Math.sin(view.rx), cy:Math.cos(view.ry), sy:Math.sin(view.ry),
        x0:W/2 + view.tx, y0:H/2 + view.ty,
        scale:Math.min(W*0.92, H*1.18)/560 * view.scale
      };
    }
    var x1 = p.x*c.cy - p.z*c.sy, z1 = p.x*c.sy + p.z*c.cy;
    var y1 = p.y*c.cx - z1*c.sx, z2 = p.y*c.sx + z1*c.cx;
    var persp = 760/(760+z2+220);
    var s = c.scale*persp;
    return {x: c.x0 + x1*s, y: c.y0 + y1*s, z:z2, s:s};
  }
  /* Wheel zoom bounds: min keeps the whole constellation framed; max 6x lets
     nodes/satellites be inspected closely without unbounded scaling that
     would break projection/hit radii. Named constants so tests pin them. */
  var MAP_MIN_SCALE = 0.55;
  var MAP_MAX_SCALE = 6;
  var lastHits = [];

  function drawRing3D(cx, cy, cz, radius, tiltX, tiltZ, segs, W, H, stroke, lineW, dash){
    ctx.save();
    ctx.strokeStyle = stroke;
    ctx.lineWidth = lineW || 1;
    if (dash) ctx.setLineDash(dash);
    ctx.beginPath();
    var cosX=Math.cos(tiltX), sinX=Math.sin(tiltX), cosZ=Math.cos(tiltZ), sinZ=Math.sin(tiltZ);
    for (var i=0; i<=segs; i++){
      var th = (i/segs)*Math.PI*2;
      var lx = Math.cos(th)*radius, ly = 0, lz = Math.sin(th)*radius;
      var y1 = ly*cosX - lz*sinX, z1 = ly*sinX + lz*cosX;
      var x2 = lx*cosZ - y1*sinZ, y2 = lx*sinZ + y1*cosZ;
      var pt = project({x:cx+x2, y:cy+y2, z:cz+z1}, W, H);
      if (i===0) ctx.moveTo(pt.x, pt.y); else ctx.lineTo(pt.x, pt.y);
    }
    ctx.stroke();
    ctx.restore();
  }

  function drawLabelPlate(s, x, y, borderCol, textCol, alpha){
    var text = s.title || s.node;
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.font = "600 11.5px " + '"Inter","PingFang SC","Microsoft YaHei",system-ui,sans-serif';
    var padX = 9, h = 21, tw = ctx.measureText(text).width;
    var w = tw + padX*2;
    var rx = Math.round(x - w/2), ry = Math.round(y - h/2);
    var rad = 10.5;
    ctx.beginPath();
    ctx.moveTo(rx+rad, ry); ctx.lineTo(rx+w-rad, ry);
    ctx.quadraticCurveTo(rx+w, ry, rx+w, ry+rad);
    ctx.lineTo(rx+w, ry+h-rad);
    ctx.quadraticCurveTo(rx+w, ry+h, rx+w-rad, ry+h);
    ctx.lineTo(rx+rad, ry+h);
    ctx.quadraticCurveTo(rx, ry+h, rx, ry+h-rad);
    ctx.lineTo(rx, ry+rad);
    ctx.quadraticCurveTo(rx, ry, rx+rad, ry);
    ctx.closePath();
    ctx.fillStyle = "rgba(4,14,24,0.80)";
    ctx.fill();
    ctx.strokeStyle = borderCol;
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.fillStyle = textCol;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(s.title || s.node, x, y + 0.5);
    ctx.restore();
  }

  /* ---- Map render loop performance guards ----
     DPR capped (<=1.5 desktop / <=1.25 small screens), ~30fps throttle in
     the animated loop, and full pause when the tab is hidden, the canvas
     is off-screen (IntersectionObserver), or the inspector drawer is open
     (static frame retained; interactions still redraw once). */
  var DPR_CAP = (window.innerWidth && window.innerWidth <= 640) ? 1.25 : 1.5;
  var FRAME_MS = 1000/30;
  var mapVisible = true;
  var lastDrawAt = 0;
  var lastInteractAt = 0; /* wheel/drag/buttons bump this */
  var IDLE_FRAME_MS = 1000/12;
  function mapDpr(){ return Math.min(window.devicePixelRatio || 1, DPR_CAP); }
  function mapAnimPaused(){
    if (document.hidden) return true;
    if (!mapVisible) return true;
    var dr = $("drawer");
    return !!(dr && dr.classList.contains("open"));
  }
  function scheduleDrawGate(ts){
    if (mapAnimPaused()) return;
    /* Idle scene (auto-rotate only): ~12fps is visually smooth for a slow
       0.0018 rad/frame drift and cuts canvas CPU ~60%. Any wheel/drag/
       button interaction returns to the 30fps gate immediately. */
    var idle = performance.now() - lastInteractAt > 700 && !dragging;
    var floor = idle ? IDLE_FRAME_MS : FRAME_MS;
    if (ts - lastDrawAt < floor){ requestAnimationFrame(scheduleDrawGate); return; }
    draw(ts);
  }
  function resumeMapLoop(){ if (!reduced && !mapAnimPaused()) requestAnimationFrame(scheduleDrawGate); }
  document.addEventListener("visibilitychange", function(){ if (!document.hidden) resumeMapLoop(); });
  if (typeof IntersectionObserver !== "undefined"){
    new IntersectionObserver(function(entries){
      mapVisible = !!entries.length && entries[0].isIntersecting;
      if (mapVisible) resumeMapLoop();
    }, {threshold: 0.05}).observe(canvas);
  }

  function draw(now){
    lastDrawAt = now;
    projCtx = null; /* view may have changed since last frame: recompute trig once */
    var dpr = mapDpr();
    var W = canvas.clientWidth, H = canvas.clientHeight;
    if (!W || !H){ if (!reduced) requestAnimationFrame(scheduleDrawGate); return; }
    if (canvas.width !== Math.round(W*dpr) || canvas.height !== Math.round(H*dpr)){
      canvas.width=Math.round(W*dpr); canvas.height=Math.round(H*dpr);
    }
    ctx.setTransform(dpr,0,0,dpr,0,0);
    ctx.clearRect(0,0,W,H);

    /* Deep abyssal nebula radial glow centered behind the constellation */
    var hub = project({x:0,y:0,z:0},W,H);
    var neb = ctx.createRadialGradient(hub.x, hub.y, 12, hub.x, hub.y, Math.max(W,H)*0.56);
    neb.addColorStop(0, "rgba(20,184,166,0.16)");
    neb.addColorStop(0.32, "rgba(14,116,144,0.09)");
    neb.addColorStop(0.7, "rgba(3,12,24,0.02)");
    neb.addColorStop(1, "rgba(2,7,15,0)");
    ctx.fillStyle = neb; ctx.fillRect(0,0,W,H);

    /* Subtle polar radar rings + fading ground horizon plane */
    var floorY = 128;
    drawRing3D(0, floorY, 0, 140, 0, 0, 40, W, H, "rgba(45,212,191,0.09)", 1);
    drawRing3D(0, floorY, 0, 240, 0, 0, 48, W, H, "rgba(94,234,212,0.07)", 1, [4,8]);
    drawRing3D(0, floorY, 0, 340, 0, 0, 56, W, H, "rgba(94,234,212,0.045)", 1);

    ctx.strokeStyle = "rgba(45,212,191,0.055)"; ctx.lineWidth = 1;
    ctx.beginPath();
    for (var gx=-320; gx<=320; gx+=160){
      var ga=project({x:gx,y:floorY,z:-320},W,H), gb=project({x:gx,y:floorY,z:320},W,H);
      ctx.moveTo(ga.x,ga.y); ctx.lineTo(gb.x,gb.y);
    }
    for (var gz=-320; gz<=320; gz+=160){
      var gc=project({x:-320,y:floorY,z:gz},W,H), gd=project({x:320,y:floorY,z:gz},W,H);
      ctx.moveTo(gc.x,gc.y); ctx.lineTo(gd.x,gd.y);
    }
    ctx.stroke();

    /* Starfield dust with soft twinkling */
    particles.forEach(function(p){
      var q = project(p,W,H);
      var tw = reduced ? 1 : (0.72 + 0.28*Math.sin(now/1400 + p.phase));
      ctx.fillStyle = p.amber
        ? "rgba(251,191,36," + (p.a*tw*0.85).toFixed(3) + ")"
        : "rgba(186,248,244," + (p.a*tw).toFixed(3) + ")";
      ctx.beginPath(); ctx.arc(q.x,q.y,Math.max(0.6,p.s*Math.min(1.4,q.s*0.9)),0,Math.PI*2); ctx.fill();
    });

    /* Subtle equatorial orbital tracks connecting main node plane */
    var mains = spheres.filter(function(s){return s.main;});
    if (mains.length){
      var maxOrbit = Math.min(248, 152 + mains.length * 20);
      drawRing3D(0, 0, 0, maxOrbit, 0.08, -0.05, 56, W, H, "rgba(94,234,212,0.10)", 1, [3,7]);
    }

    /* Curved orbital conduits hub -> main nodes with travelling aurora pulses */
    mains.forEach(function(m,i){
      var b = project(m,W,H);
      var dimmed = !!state.selected && m.node !== state.selected;
      var midX = (hub.x + b.x)/2;
      var midY = (hub.y + b.y)/2 - 28 * Math.min(1.4, hub.s);
      ctx.save();
      var lg = ctx.createLinearGradient(hub.x, hub.y, b.x, b.y);
      var glowBase = GLOWS[m.status] || GLOWS.offline;
      lg.addColorStop(0, dimmed ? "rgba(45,212,191,0.06)" : "rgba(45,212,191,0.42)");
      lg.addColorStop(1, dimmed ? glowBase+"0.06)" : glowBase+"0.46)");
      ctx.strokeStyle = lg;
      ctx.lineWidth = state.selected === m.node ? 2.1 : 1.25;
      ctx.beginPath(); ctx.moveTo(hub.x, hub.y); ctx.quadraticCurveTo(midX, midY, b.x, b.y); ctx.stroke();
      if (!reduced && !dimmed){
        var t = ((now/2800) + i*0.27) % 1;
        for (var k=0; k<4; k++){
          var tk = t - k*0.025; if (tk < 0) continue;
          var inv = 1-tk;
          var px = inv*inv*hub.x + 2*inv*tk*midX + tk*tk*b.x;
          var py = inv*inv*hub.y + 2*inv*tk*midY + tk*tk*b.y;
          ctx.fillStyle = k===0 ? "#e6faf8" : (m.status==="busy" ? "rgba(251,191,36,"+(0.6-k*0.14)+")" : "rgba(94,234,212,"+(0.62-k*0.14)+")");
          ctx.beginPath(); ctx.arc(px, py, k===0 ? 2.6 : Math.max(0.8, 2.2-k*0.45), 0, Math.PI*2); ctx.fill();
        }
      }
      ctx.restore();
    });

    /* Delicate planetary orbital rings around each main node */
    mains.forEach(function(m){
      var dimmed = !!state.selected && m.node !== state.selected;
      drawRing3D(m.x, m.y, m.z, m.r + 24, 0.34, m.orbitTilt||0, 32, W, H,
        dimmed ? "rgba(94,234,212,0.05)" : (state.selected===m.node ? "rgba(124,245,229,0.34)" : "rgba(94,234,212,0.16)"),
        state.selected===m.node ? 1.2 : 0.85);
      if ((m.count||0) > 12){
        drawRing3D(m.x, m.y, m.z, m.r + 42, -0.26, -(m.orbitTilt||0)*0.6, 36, W, H,
          dimmed ? "rgba(94,234,212,0.04)" : "rgba(103,232,249,0.12)", 0.75, [2,5]);
      }
    });

    /* Cache main-node projections once for tethers + labels below. */
    var mainProj = {};
    mains.forEach(function(m){ var q = project(m,W,H); m._px=q.x; m._py=q.y; m._pz=q.z; m._ps=q.s; mainProj[m.node]=q; });
    /* Tether lines node -> satellites (parent = cached main projection) */
    spheres.forEach(function(s){
      if (s.main) return;
      var a2 = mainProj[s.node]; if (!a2) return;
      var b2=project(s,W,H);
      var dimmed = !!state.selected && s.node !== state.selected;
      var active = !!state.selected && s.node === state.selected;
      ctx.strokeStyle = dimmed ? "rgba(148,197,255,0.025)" : (active ? "rgba(94,234,212,0.42)" : "rgba(124,245,229,0.10)");
      ctx.lineWidth = active ? 1 : 0.7;
      ctx.beginPath(); ctx.moveTo(a2.x,a2.y); ctx.lineTo(b2.x,b2.y); ctx.stroke();
    });

    /* Quantum Control Hub core */
    var hubSpin = reduced ? 0 : now / 5200;
    var hr = Math.max(18, 28 * hub.s);
    var hubGlow = ctx.createRadialGradient(hub.x, hub.y, hr*0.15, hub.x, hub.y, hr*2.7);
    hubGlow.addColorStop(0, "rgba(45,212,191,0.34)");
    hubGlow.addColorStop(0.45, "rgba(13,148,136,0.12)");
    hubGlow.addColorStop(1, "rgba(4,12,24,0)");
    ctx.fillStyle = hubGlow; ctx.beginPath(); ctx.arc(hub.x, hub.y, hr*2.7, 0, Math.PI*2); ctx.fill();
    drawRing3D(0, 0, 0, 46, 0.45, hubSpin*0.4, 32, W, H, "rgba(94,234,212,0.30)", 1);
    drawRing3D(0, 0, 0, 56, -0.62, -hubSpin*0.28, 32, W, H, "rgba(251,191,36,0.16)", 0.85, [4,8]);
    var hCore = ctx.createRadialGradient(hub.x - hr*0.32, hub.y - hr*0.36, hr*0.08, hub.x, hub.y, hr);
    hCore.addColorStop(0, "#ecfefb");
    hCore.addColorStop(0.28, "#2dd4bf");
    hCore.addColorStop(0.72, "#0b3f4a");
    hCore.addColorStop(1, "rgba(2,10,20,0.92)");
    ctx.fillStyle = hCore; ctx.beginPath(); ctx.arc(hub.x, hub.y, hr*0.68, 0, Math.PI*2); ctx.fill();
    ctx.strokeStyle = "rgba(153,246,228,0.65)"; ctx.lineWidth = 1.2;
    ctx.beginPath(); ctx.arc(hub.x, hub.y, hr*0.68, 0, Math.PI*2); ctx.stroke();

    /* Spheres sorted back-to-front using CACHED projections (no re-project
       per comparator call). Sphere objects carry _px/_py/_pz/_ps for this
       frame; hit data below reuses them. */
    spheres.forEach(function(s){ var q = project(s,W,H); s._px=q.x; s._py=q.y; s._pz=q.z; s._ps=q.s; });
    var sorted = spheres.slice().sort(function(a,b){return a._pz-b._pz;});
    lastHits = [];
    var labelsToDraw = [];

    sorted.forEach(function(s){
      var q = {x:s._px, y:s._py, z:s._pz, s:s._ps}, r = Math.max(s.main ? 10 : 2.5, s.r * q.s);
      var col = COLORS[s.status] || COLORS.offline;
      var glowBase = GLOWS[s.status] || GLOWS.offline;
      var dimmed = !!state.selected && s.node !== state.selected;
      ctx.save();
      if (dimmed) ctx.globalAlpha = 0.22;

      /* Outer volumetric halo */
      if (s.main || (state.selected && s.node === state.selected)){
        var haloR = s.main ? r * 2.55 : r * 2.4;
        var hg = ctx.createRadialGradient(q.x, q.y, r*0.4, q.x, q.y, haloR);
        hg.addColorStop(0, glowBase + (s.main ? "0.34)" : "0.28)"));
        hg.addColorStop(0.5, glowBase + "0.09)");
        hg.addColorStop(1, glowBase + "0)");
        ctx.fillStyle = hg; ctx.beginPath(); ctx.arc(q.x, q.y, haloR, 0, Math.PI*2); ctx.fill();
      }

      /* Body: radial glass gradient for main nodes; satellites use a flat
         fill + specular dot (their size makes gradients invisible) — this
         removes ~40 gradient allocations per frame. */
      if (s.main){
        var g = ctx.createRadialGradient(q.x - r*0.36, q.y - r*0.38, r*0.06, q.x, q.y, r);
        g.addColorStop(0, "#f5fffe");
        g.addColorStop(0.24, col);
        g.addColorStop(0.68, "rgba(6,28,38,0.88)");
        g.addColorStop(1, "rgba(1,6,14,0.96)");
        ctx.fillStyle = g;
      } else {
        ctx.fillStyle = col;
      }
      ctx.beginPath(); ctx.arc(q.x, q.y, r, 0, Math.PI*2); ctx.fill();

      /* Glass Fresnel rim + crisp crescent specular highlight on main nodes */
      if (s.main){
        var rim = ctx.createRadialGradient(q.x, q.y, r*0.62, q.x, q.y, r);
        rim.addColorStop(0, "rgba(255,255,255,0)");
        rim.addColorStop(1, glowBase + "0.52)");
        ctx.fillStyle = rim; ctx.beginPath(); ctx.arc(q.x, q.y, r, 0, Math.PI*2); ctx.fill();

        ctx.strokeStyle = "rgba(235,254,252,0.58)";
        ctx.lineWidth = Math.max(1.2, r * 0.08);
        ctx.beginPath(); ctx.arc(q.x, q.y, r*0.74, -Math.PI*0.86, -Math.PI*0.26); ctx.stroke();
      }

      var isSelSat = !s.main && state.selected && s.node === state.selected;
      ctx.strokeStyle = (state.selected===s.node && s.main) ? "#ecfefb" : (isSelSat ? "#ecfefb" : col);
      ctx.lineWidth = (s.main && state.selected===s.node) || isSelSat ? 1.8 : (s.main ? 1.3 : 0.85);
      ctx.beginPath(); ctx.arc(q.x, q.y, r, 0, Math.PI*2); ctx.stroke();
      if (!s.main){
        ctx.fillStyle = "rgba(245,255,254,0.85)";
        ctx.beginPath(); ctx.arc(q.x - r*0.32, q.y - r*0.34, Math.max(0.8, r*0.22), 0, Math.PI*2); ctx.fill();
      }

      /* Pulse ring for busy (amber) or subtle breathing for online main node */
      if (!reduced && !dimmed && s.main){
        if (s.status === "busy"){
          var pr = r + 5 + 4 * Math.sin(now/280);
          ctx.strokeStyle = "rgba(245,158,11,0.56)"; ctx.lineWidth = 1.4;
          ctx.beginPath(); ctx.arc(q.x, q.y, pr, 0, Math.PI*2); ctx.stroke();
        } else if (s.status === "online"){
          var phase = (now/2400 + (s._phaseSeed||0)) % 1;
          ctx.strokeStyle = "rgba(45,212,191," + ((1-phase)*0.34).toFixed(3) + ")";
          ctx.lineWidth = 1.1;
          ctx.beginPath(); ctx.arc(q.x, q.y, r + 4 + phase*18, 0, Math.PI*2); ctx.stroke();
        }
      }

      /* Selection reticle bracket */
      if (s.main && state.selected === s.node){
        var br = r + 9, bl = 7;
        ctx.strokeStyle = "#7cf5e5"; ctx.lineWidth = 1.5;
        [[-1,-1],[1,-1],[1,1],[-1,1]].forEach(function(c){
          var cx = q.x + c[0]*br, cy = q.y + c[1]*br;
          ctx.beginPath();
          ctx.moveTo(cx - c[0]*bl, cy); ctx.lineTo(cx, cy); ctx.lineTo(cx, cy - c[1]*bl);
          ctx.stroke();
        });
      }
      ctx.restore();

      if (s.main){
        labelsToDraw.push({
          item: s,
          x: q.x, y: q.y - r - 18,
          border: dimmed ? "rgba(148,163,184,0.18)" : (state.selected===s.node ? "rgba(124,245,229,0.72)" : glowBase+"0.46)"),
          color: dimmed ? "rgba(180,200,215,0.5)" : "#eefaf9",
          alpha: dimmed ? 0.55 : 1,
          node: s.node
        });
        lastHits.push({x:q.x,y:q.y,r:Math.max(r,16),node:s.node,main:true,title:s.title||""});
      } else {
        lastHits.push({x:q.x,y:q.y,r:Math.max(r,9),node:s.node,main:false,agent:s.agent,title:s.agentTitle||s.agent,status:s.status});
      }
    });

    /* Hub label pushed safely into collision avoidance list */
    var hubLbl = {
      item:{title:"CONTROL", node:"CONTROL"}, x:hub.x, y:hub.y + hr*0.68 + 16,
      border:"rgba(94,234,212,0.34)", color:"#7cf5e5", alpha:0.9, isHub:true
    };
    /* Vertical anti-collision pass so node labels & CONTROL never stack */
    var allLabels = labelsToDraw.concat([hubLbl]).sort(function(a,b){return a.y-b.y;});
    for (var li=0; li<allLabels.length; li++){
      for (var lj=0; lj<li; lj++){
        var la = allLabels[li], lb = allLabels[lj];
        if (Math.abs(la.x - lb.x) < 76 && Math.abs(la.y - lb.y) < 24){
          la.y = lb.y + 24;
        }
      }
    }
    /* Keep labels inside canvas bounds */
    allLabels.forEach(function(l){
      var lx = Math.max(46, Math.min(W-46, l.x));
      var ly = Math.max(44, Math.min(H-52, l.y));
      drawLabelPlate(l.item, lx, ly, l.border, l.color, l.alpha);
    });

    if (state.autoRotate && !reduced && !dragging) view.ry += 0.0018;
    /* Throttled continuation (~30fps) instead of raw rAF; paused entirely
       when hidden / off-screen / drawer open (see scheduleDrawGate). */
    if (!reduced){
      if (mapAnimPaused()) return;
      requestAnimationFrame(scheduleDrawGate);
    }
  }
  var dragging=false, lastX=0, lastY=0, moved=0;
  /* Map tooltip: hover satellite -> agent display_name; hover/selected node
     -> machine name (+ agent count). Clicking a satellite opens its node's
     drawer (the node's satellites stay highlighted while selected). */
  function showMapTip(html, x, y){ var t=$("mapTip"); if(!t) return; t.innerHTML=html; t.classList.remove("hidden"); t.style.left=x+"px"; t.style.top=y+"px"; }
  function hideMapTip(){ var t=$("mapTip"); if (t) t.classList.add("hidden"); }
  function hitAt(clientX, clientY){
    var rect=canvas.getBoundingClientRect(), x=clientX-rect.left, y=clientY-rect.top;
    for (var i=lastHits.length-1;i>=0;i--){
      var h=lastHits[i], dx=x-h.x, dy=y-h.y;
      if (dx*dx+dy*dy <= h.r*h.r) return {hit:h, x:x, y:y};
    }
    return null;
  }
  function nodeById(nodeId){ var found=null; state.nodes.forEach(function(x){ if (x.node_id===nodeId) found=x; }); return found; }
  canvas.addEventListener("pointermove", function(e){
    if (dragging) return;
    var f = hitAt(e.clientX, e.clientY);
    if (!f){ if (!state.selected) hideMapTip(); canvas.style.cursor="grab"; return; }
    canvas.style.cursor="pointer";
    var h = f.hit;
    if (h.main){
      var n = nodeById(h.node);
      showMapTip("<b>" + esc(h.title||h.node) + "</b><br>智能体 " + (n ? n.registered_total : "?") + " 个 · 点击查看详情", f.x, f.y);
    } else {
      showMapTip("<b>" + esc(h.title) + "</b><br><span class='map-tip-sub'>" + esc(h.agent) + " · " + esc(h.status||"") + "</span>", f.x, f.y);
    }
  });
  canvas.addEventListener("pointerleave", function(){ if (!state.selected) hideMapTip(); });
  canvas.addEventListener("pointerdown", function(e){ dragging=true; moved=0; lastX=e.clientX; lastY=e.clientY; canvas.setPointerCapture(e.pointerId); hideMapTip(); lastInteractAt = performance.now(); });
  canvas.addEventListener("pointermove", function(e){
    if (!dragging) return;
    var dx=e.clientX-lastX, dy=e.clientY-lastY; moved+=Math.abs(dx)+Math.abs(dy);
    view.ry += dx*0.008; view.rx = Math.max(-1.2, Math.min(1.2, view.rx + dy*0.005));
    lastX=e.clientX; lastY=e.clientY;
    if (reduced) draw(performance.now());
  });
  canvas.addEventListener("pointerup", function(e){
    var wasDrag = moved>6; dragging=false;
    if (!wasDrag){
      var f = hitAt(e.clientX, e.clientY);
      if (f){
        /* Node balls open the owning node's drawer; agent satellites open
           that agent's detail directly (the owner node stays selected and
           highlighted behind it). The tooltip remains set below. */
        if (f.hit.main){
          openNode(f.hit.node);
        } else {
          state.selected = f.hit.node;
          openAgentDetail(f.hit.agent, f.hit.node);
        }
        var n = nodeById(f.hit.node);
        showMapTip(f.hit.main
          ? "<b>" + esc(f.hit.title||f.hit.node) + "</b><br>智能体 " + (n ? n.registered_total : "?") + " 个 · 点击查看详情"
          : "<b>" + esc(f.hit.title) + "</b><br><span class='map-tip-sub'>" + esc(f.hit.agent) + " · " + esc(f.hit.status||"") + " · 点击查看详情</span>", f.x, f.y);
        return;
      }
    }
  });
  canvas.addEventListener("wheel", function(e){
    e.preventDefault(); lastInteractAt = performance.now();
    view.scale = Math.max(MAP_MIN_SCALE, Math.min(MAP_MAX_SCALE, view.scale * (e.deltaY<0?1.09:0.92)));
    updateZoomReadout();
    if (reduced) draw(performance.now());
  }, {passive:false});

  function applyData(agents, source){
    state.agents = agents;
    state.summary = summarize(agents);
    state.nodes = state.summary.nodes;
    setSource(source); renderStats(); renderSidebar(); rebuildScene(); refreshAuthUI();
    wfTabLoadPending = false;
    /* Workflow library auto-refresh: data may land after the user already
       opened the 工作流 tab (the switch-time render saw an empty registry),
       so re-render the agent tree whenever fresh data arrives while visible. */
    if (typeof renderWorkflowAgentList === "function" && $("tab-workflows") && !$("tab-workflows").classList.contains("hidden")) renderWorkflowAgentList();
    if (reduced) draw(performance.now());
  }

  /* Load generation guard: every load() claims a new generation; only the
     latest may apply data/source/auth UI. A slow earlier load (initial
     unauthenticated fetch) resolving after login can therefore never
     overwrite the newer live state with demo/error-live. */
  var loadGen = window.AgentFleetLoadGen.createTracker();
  function load(opts){
    var gen = loadGen.next();
    /* Silent refresh (auto ticks): with live data already on screen, keep
       the current source/data instead of flashing the "同步中" loading
       state every 15s. Failures still go through _applyLoadError (wipe
       to empty/error-live) in the catch path below. Manual/initial loads
       (no opts) and loads with nothing usable on screen still show
       loading. Generation guard is identical for both modes. */
    var silent = window.AgentFleetRefresh.shouldShowLoading({source: state.source}) === false;
    if (opts && opts.silent) silent = true;
    if (!silent) setSource("loading");
    return _loadAgents(gen, false);
  }
  function _loadAgents(gen, retried){
    return fetchJSON("/v1/agents?limit=200").then(function(r){
      if (!loadGen.isLatest(gen)){ /* superseded by a newer load: drop stale result */ return; }
      var items = (r && r.items) || [];
      state._lastOutcome = "ok";
      var d = decideSource({authed: hasAuth(), outcome: "ok", count: items.length, demo: demoOptIn});
      /* Owner directive: unauthenticated + no explicit ?demo=1 => EMPTY state
         only (login overlay). Demo agents never render by default; even with
         ?demo=1, authed-ok live data wins (decideSource handles that). */
      if (d.source === "live"){ applyData(items, "live"); return; }
      if (d.source === "demo"){ applyData(DEMO_AGENTS.slice(), "demo"); return; }
      applyData([], "empty");
    }).catch(function(err){
      if (!loadGen.isLatest(gen)){ return; } /* stale failure must not clobber newer state */
      /* Post-login first 401 race (cookie commit vs first fetch): confirm the
         session once and retry exactly once, staying within this generation. */
      if (window.AgentFleetLoadGen.shouldRetry401({status: err && err.status, authed: hasAuth(), retried: retried})){
        return refreshSession().then(function(ok){
          if (!loadGen.isLatest(gen)){ return; }
          if (ok) return _loadAgents(gen, true);
          return _applyLoadError();
        });
      }
      return _applyLoadError();
    });
  }
  function _applyLoadError(){
    /* Failure NEVER shows stale authorized data and NEVER falls back to
       demo by default. Unauthenticated (incl. post-logout 401 after the
       bounded retry): wipe every real-data surface FIRST, then apply the
       empty state. Authed API failure keeps the empty error state (state
       arrays are replaced by applyData([])) and also drops stale detail
       surfaces that referenced the previous dataset. */
    var d = decideSource({authed: hasAuth(), outcome: "error", count: 0, demo: demoOptIn});
    state._lastOutcome = "error";
    if (d.source === "demo"){ applyData(DEMO_AGENTS.slice(), "demo"); return; }
    clearAllRealData("load-error");
    if (d.source === "error-live"){
      applyData([], "error-live");
      toast("控制面同步失败：请检查登录/网络后刷新（保持空状态，未加载任何演示数据）");
      return;
    }
    applyData([], "empty");
  }


  /* ---------- Admin: auth gating, tabs, register / tasks / audit ---------- */
  var writeBtns = [];
  function collectWriteBtns(){
    writeBtns = Array.prototype.slice.call(document.querySelectorAll(".write-btn"));
  }
  function refreshAuthUI(){
    var authed = hasAuth(), live = state.source === "live";
    var badge = $("authBadge");
    if (!badge) return;
    if (authed){ badge.className="badge badge-live"; badge.textContent = cookieAuthed && !currentToken() ? "已登录（会话）" : (userToken ? "已鉴权（手动令牌）" : "已鉴权（本地临时）"); }
    else { badge.className="badge badge-wait"; badge.textContent="未鉴权"; }
    var loginBtn = $("tokenBtn"), logoutBtn = $("logoutBtn");
    if (loginBtn) loginBtn.classList.toggle("hidden", authed);
    if (logoutBtn) logoutBtn.classList.toggle("hidden", !authed);
    /* Demo-only controls (e.g. 演示派单) are hidden by default and become
       visible ONLY in the explicit ?demo=1 demo state — never in the
       official unauthenticated/empty, error, or live views. */
    document.querySelectorAll(".demo-only").forEach(function(el){
      el.classList.toggle("hidden", !(demoOptIn && state.source === "demo"));
    });
    var decision = decideSource({authed: authed, outcome: state._lastOutcome || "ok", count: (state.agents||[]).length, demo: demoOptIn});
    var canWrite = decision.canWrite && state.source !== "demo" && state.source !== "empty" && state.source !== "error-live";
    /* Bulk onboarding lives in memory only; never persist secrets. */
    if (!canWrite && typeof bulkClearSecrets === "function") bulkClearSecrets("auth-lost");
    writeBtns.forEach(function(b){
      b.disabled = !canWrite;
      b.title = canWrite ? "" : (state.source === "error-live" ? "控制面同步失败，写操作暂禁用" : state.source === "empty" ? "未登录：请先在右上角登录" : (live ? "需要控制面令牌：点击右上角「登录」" : "演示模式（?demo=1）下禁用真实写操作"));
    });
    ["authHintRegister","authHintTask","authHintBulk","wfAuthHint"].forEach(function(id){
      var el = $(id); if (!el) return;
      var isRegister = id === "authHintRegister";
      el.textContent = canWrite ? (isRegister && !(state.agents && state.agents.length) ? "控制面已连接，注册表为空：请注册第一个智能体完成入网。" : "已鉴权：可执行真实写操作（请确认权限范围）。")
        : (state.source === "error-live" ? "已鉴权但控制面同步失败：写操作暂禁用，请修复令牌/网络后刷新（当前未加载演示数据）。"
        : (authed ? (state.source === "demo" ? "演示模式（?demo=1 显式开启）：写操作已禁用（不调用真实写接口）。" : "演示数据模式：写操作已禁用（不调用真实写接口）。")
                  : "未登录：表单只读，当前为空状态（无节点数据）。请点击右上角「登录」输入控制面令牌（令牌不会被浏览器持久化）。"));
    });
  }
  function splitList(v){
    return String(v||"").split(/[,\n]/).map(function(x){return x.trim();}).filter(Boolean);
  }
  function nowIso(){ return new Date().toISOString().replace(/\.000Z$/, "Z"); }

  /* tabs */
  function switchToTab(name){
    document.querySelectorAll(".tab").forEach(function(b){
      var on = b.getAttribute("data-tab") === name;
      b.classList.toggle("active", on); b.setAttribute("aria-selected", on ? "true" : "false");
    });
    ["overview","register","bulk","tasks","workflows","audit"].forEach(function(n){
      var sec = $("tab-" + n); if (sec) sec.classList.toggle("hidden", n !== name);
    });
    if (name !== "bulk" && typeof bulkClearSecrets === "function") bulkClearSecrets("tab-switch");
    if (name === "tasks") loadPermissions();
    if (name !== "workflows" && typeof stopWorkflowPolling === "function") stopWorkflowPolling();
    if (name === "workflows"){
      if (typeof renderWorkflowAgentList === "function") renderWorkflowAgentList();
      if (typeof renderWorkflowLib === "function") renderWorkflowLib();
      if (wfState.selectedStepId) renderWorkflowProps();
      /* First visit before the initial /v1/agents load landed: kick one
         de-duplicated load so the tree fills in without a manual refresh. */
      if (typeof wfEnsureAgentsLoaded === "function") wfEnsureAgentsLoaded();
      /* Workflow library + this workflow's run history come from the
         backend on every entry (refresh-safe, no session memory). */
      if (typeof loadWorkflowLibrary === "function") loadWorkflowLibrary();
      if (typeof loadWorkflowRunHistory === "function" && (wfState.workflowId || wfState.openedWorkflowId)) loadWorkflowRunHistory(wfState.workflowId || wfState.openedWorkflowId);
      if (wfState.currentRunId && !wfIsTerminalRun(wfState.currentRun && wfState.currentRun.state)) pollWorkflowRun(true);
      if (wfState.currentRunId && typeof loadWorkflowRunMessages === "function"){ loadWorkflowRunMessages(wfState.currentRunId); loadWorkflowGuardEvents(wfState.currentRunId); loadWorkflowQuarantine(); }
    }
    if (reduced) draw(performance.now());
  }
  document.querySelectorAll(".tab").forEach(function(btn){
    btn.addEventListener("click", function(){ switchToTab(btn.getAttribute("data-tab")); });
  });

  /* ---- cookie session login (primary flow for real domains) ---- */
  function refreshSession(){
    return fetch("/v1/session", {credentials: "same-origin", headers: {Accept: "application/json"}})
      .then(function(r){ return r.ok ? r.json() : null; })
      .then(function(s){
        cookieAuthed = !!(s && s.authenticated);
        cookieRoles = (s && s.roles) || [];
        /* A server-side cookie login counts as authenticated even without a
           Bearer token in JS memory; loopback dev-injection still works. */
        return cookieAuthed;
      })
      .catch(function(){ cookieAuthed = false; return false; });
  }
  function refreshSessionThenLoad(){
    return refreshSession().then(function(){ return load(); });
  }
  function showLoginOverlay(){
    var ov = $("loginOverlay"); if (!ov) return;
    ov.classList.remove("hidden");
    var i = $("loginTokenInput"); if (i) i.focus();
  }
  function hideLoginOverlay(){ var ov = $("loginOverlay"); if (ov) ov.classList.add("hidden"); }
  function maybeShowLogin(){
    /* Unauthenticated visitors (e.g. the public domain, where no dev token
       is injected) see the login overlay over the EMPTY state. Explicit
       ?demo=1 opt-in never pops the login overlay (demo is showcase-only). */
    if (!hasAuth() && !injected && !demoOptIn) showLoginOverlay();
  }
  var loginForm = $("loginForm");
  if (loginForm) loginForm.addEventListener("submit", function(e){
    e.preventDefault();
    var errEl = $("loginError");
    var tok = $("loginTokenInput").value.trim();
    $("loginTokenInput").value = "";
    if (!tok){ errEl.hidden = false; errEl.textContent = "请输入控制面访问令牌。"; return; }
    var btn = $("loginSubmitBtn"); if (btn) btn.disabled = true;
    fetch("/v1/session/login", {method: "POST", credentials: "same-origin",
      headers: {Accept: "application/json", Authorization: "Bearer " + tok}})
      .then(function(r){
        return r.text().then(function(txt){
          var data = null; try { data = txt ? JSON.parse(txt) : null; } catch(_e) { data = null; }
          if (!r.ok) throw new Error("login-failed");
          return data;
        });
      })
      .then(function(s){
        cookieAuthed = !!(s && s.authenticated);
        cookieRoles = (s && s.roles) || [];
        hideLoginOverlay();
        toast("登录成功，正在加载真实数据…");
        refreshAuthUI(); loadPermissions();
        /* Confirm the cookie session server-side, then load: a stale
           in-flight initial load is generation-guarded and cannot
           overwrite this newer live load with demo/error-live. */
        refreshSessionThenLoad();
      })
      .catch(function(){
        errEl.hidden = false;
        errEl.textContent = "登录失败：令牌无效或已过期，请检查后重试。";
      })
      .finally(function(){ if (btn) btn.disabled = false; });
  });
  var logoutBtn = $("logoutBtn");
  if (logoutBtn) logoutBtn.addEventListener("click", function(){
    var finish = function(){
      /* Wipe EVERY authorized-data surface before reload: drawer closed +
         emptied, task/audit/bulk results and one-time commands cleared,
         back to overview — the following empty load cannot resurrect
         stale data on any tab. */
      cookieAuthed = false; cookieRoles = []; userToken = "";
      clearAllRealData("logout");
      refreshAuthUI();
      refreshSessionThenLoad().then(maybeShowLogin);
    };
    fetch("/v1/session/logout", {method: "POST", credentials: "same-origin", headers: {Accept: "application/json"}})
      .then(finish, finish);
  });

  /* token modal (fallback: memory-only Bearer for loopback/local dev) */
  function openTokenModal(){ $("tokenModal").classList.remove("hidden"); var i=$("tokenInput"); if(i) i.focus(); }
  function closeTokenModal(){ $("tokenModal").classList.add("hidden"); var i=$("tokenInput"); if(i) i.value=""; }
  $("tokenBtn").addEventListener("click", openTokenModal);
  $("tokenCloseBtn").addEventListener("click", closeTokenModal);
  $("tokenModal").addEventListener("click", function(e){ if (e.target === $("tokenModal")) closeTokenModal(); });
  $("tokenApplyBtn").addEventListener("click", function(){
    userToken = $("tokenInput").value.trim();
    $("tokenStatus").textContent = userToken ? "令牌已应用（仅本页内存）。正在重新同步…" : "已清空手动令牌，尝试使用注入的本地临时令牌（如有）。";
    refreshAuthUI(); refreshSessionThenLoad(); loadPermissions();
  });
  $("tokenClearBtn").addEventListener("click", function(){
    userToken = ""; $("tokenInput").value = "";
    $("tokenStatus").textContent = "手动令牌已清除。";
    /* Losing the manual token is an auth loss too: no stale authorized
       results may remain visible behind the empty state. */
    clearAllRealData("token-cleared");
    refreshAuthUI(); refreshSessionThenLoad();
  });

  /* AgentCard register / update */
  $("registerForm").addEventListener("submit", function(e){
    e.preventDefault();
    if (!hasAuth() || state.source !== "live"){ toast("未登录/演示模式：禁止调用真实写接口"); return; }
    var f = e.target;
    var caps = splitList(f.capabilities.value);
    var card = {
      agent_id: f.agent_id.value.trim(), node_id: f.node_id.value.trim(),
      mode: f.mode.value, capabilities: caps, memory_scope: "node-local",
      status: f.status.value, version: "card-v1", updated_at: nowIso()
    };
    if (f.display_name.value.trim()) card.display_name = f.display_name.value.trim();
    if (f.node_display_name && f.node_display_name.value.trim()) card.node_display_name = f.node_display_name.value.trim().slice(0, 64);
    var skills = splitList(f.skills.value); if (skills.length) card.skills = skills;
    var cred = f.credential_ref.value.trim(); if (cred) card.credential_ref = cred;
    var mp = {};
    if (f.token_budget.value !== "") mp.token_budget = Number(f.token_budget.value);
    var models = splitList(f.allowed_models.value); if (models.length) mp.allowed_models = models;
    if (Object.keys(mp).length) card.model_policy = mp;
    card.card_hash = window.AgentFleetCanonical.cardHash(card);
    var headers = {};
    var ifMatch = f.if_match.value.trim(); if (ifMatch) headers["If-Match"] = ifMatch;
    apiCall("POST", "/v1/agents", card, headers).then(function(created){
      $("registerResult").textContent = "注册成功：" + created.agent_id + " · " + created.version;
      toast("AgentCard 已注册入网：" + created.agent_id);
      load();
    }).catch(function(err){ $("registerResult").textContent = "失败：" + err.message; toast("注册失败：" + err.message); });
  });

  /* permissions */
  var permsLoaded = false;
  function loadPermissions(){
    if (permsLoaded || !hasAuth()) return;
    fetchJSON("/v1/permissions").then(function(cat){
      permsLoaded = true;
      var host = $("permList"); host.innerHTML = "";
      (cat.items||[]).forEach(function(it){
        var lab = document.createElement("label"); lab.className = "perm-item";
        var cb = document.createElement("input"); cb.type = "checkbox"; cb.value = it.key;
        cb.checked = (it.key === "tasks.create" || it.key === "tasks.read");
        lab.appendChild(cb); lab.appendChild(document.createTextNode(" " + it.key));
        lab.title = it.description + "（" + (it.allowed_roles||[]).join(", ") + "）";
        host.appendChild(lab);
      });
      var ver = document.createElement("p"); ver.className = "hint"; ver.textContent = "目录版本 " + cat.catalog_version;
      host.appendChild(ver);
    }).catch(function(){ $("permList").textContent = "权限目录加载失败（检查令牌权限）。"; });
  }

  /* tasks — real progress timeline + audit (control plane only, no second registry, no demo data).
     Polls GET /v1/tasks/{id} + GET /v1/audit/events?task_id=...&limit=100.
     Active tasks refresh about every 5s (setTimeout chain, deduplicated);
     terminal tasks stop auto-refresh (manual refresh remains); page-hidden
     pauses and visible resumes. Generation + task-id guards: a stale
     response can never overwrite a newer task. Audit failures degrade to
     the real task KV plus an explicit notice — never a fabricated timeline. */
  var TASK_ACTIVE_POLL_MS = 5000;
  var TASK_LOW_FREQ_POLL_MS = 15000;
  var TASK_TERMINAL_STATES = {done:true, failed:true, dead:true, cancelled:true};
  var TASK_KNOWN_STATES = {pending:true, leased:true, running:true, checkpointed:true, done:true, failed:true, retrying:true, dead:true, cancelling:true, cancelled:true};
  var TASK_EVENT_LABELS = {
    "task.created":"已创建", "created":"已创建",
    "task.claimed":"已领取", "claimed":"已领取",
    "task.running":"执行中", "running":"执行中",
    "task.checkpointed":"检查点", "checkpointed":"检查点", "checkpoint":"检查点",
    "task.done":"已完成", "done":"已完成", "task.completed":"已完成", "completed":"已完成",
    "task.failed":"失败", "failed":"失败",
    "task.cancelled":"已取消", "cancelled":"已取消",
    "task.retry":"重试", "retry":"重试", "task.retrying":"重试中", "retrying":"重试中",
    "task.leased":"已租约", "leased":"已租约",
    "task.pending":"待领取", "pending":"待领取",
    "task.dead":"已终止", "dead":"已终止",
    "task.cancelling":"取消中", "cancelling":"取消中"
  };
  var taskView = {taskId:"", task:null, events:[], auditOk:false, auditError:""};
  var auditView = {taskId:"", events:[], error:""};
  var taskRecentIds = []; /* task_ids queried in THIS browser session only (memory) */
  var taskRecentRestoredOnly = false;
  var taskPollTimer = null;
  var taskPollGen = 0;
  var taskInFlight = false;
  var taskInFlightPromise = null;
  var taskLastRefreshAt = "";
  var auditGen = 0;

  function taskEl(tag, cls, text){
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = String(text);
    return n;
  }
  function errText(e){ return (e && e.message) ? String(e.message) : String(e || "未知错误"); }
  function isTerminalTaskState(s){ return !!TASK_TERMINAL_STATES[s]; }
  function taskStatePillClass(s){ return TASK_KNOWN_STATES[s] ? "pill-" + s : "pill-unknown"; }
  function setTaskHint(msg){ var elx = $("taskRefreshHint"); if (elx) elx.textContent = msg; }
  function setAuditHint(msg){ var elx = $("auditHint"); if (elx) elx.textContent = msg; }

  function sortedAuditEvents(items){
    var list = (items || []).slice();
    list.sort(function(a, b){
      var sa = (a && typeof a.sequence === "number") ? a.sequence : null;
      var sb = (b && typeof b.sequence === "number") ? b.sequence : null;
      if (sa !== null && sb !== null) return sa - sb;
      if (sa !== null) return -1;
      if (sb !== null) return 1;
      return 0;
    });
    return list;
  }
  function eventToneClass(type){
    var t = String(type || "").toLowerCase();
    if (t.indexOf("fail") >= 0 || t.indexOf("dead") >= 0 || t.indexOf("error") >= 0) return " is-failed";
    if (t.indexOf("done") >= 0 || t.indexOf("completed") >= 0) return " is-done";
    var known = !!TASK_EVENT_LABELS[type];
    return known ? "" : " is-unknown";
  }
  function buildTimelineItem(ev){
    var item = document.createElement("div");
    var type = (ev && ev.type != null && String(ev.type) !== "") ? String(ev.type) : "未知事件";
    item.className = "timeline-item" + eventToneClass(type);
    var head = taskEl("div", "timeline-head");
    head.appendChild(taskEl("b", "", TASK_EVENT_LABELS[type] || type));
    var seqText = (ev && typeof ev.sequence === "number") ? ("#" + ev.sequence) : "sequence 未知";
    head.appendChild(taskEl("span", "timeline-seq", seqText));
    head.appendChild(taskEl("span", "pill " + (TASK_EVENT_LABELS[type] ? "pill-running" : "pill-unknown"), type));
    var when = taskEl("time", "timeline-when", (ev && ev.created_at) ? String(ev.created_at) : "时间未知");
    if (ev && ev.created_at) when.setAttribute("datetime", String(ev.created_at));
    head.appendChild(when);
    item.appendChild(head);
    var metaParts = [];
    if (ev && ev.actor) metaParts.push("actor：" + String(ev.actor));
    if (ev && ev.event_id) metaParts.push("event_id：" + String(ev.event_id));
    if (metaParts.length) item.appendChild(taskEl("p", "timeline-meta", metaParts.join(" · ")));
    var payload = ev ? ev.payload : null;
    var hasPayload = payload != null && (typeof payload !== "object" || Object.keys(payload).length > 0);
    if (hasPayload){
      var txt;
      try { txt = (typeof payload === "string") ? payload : JSON.stringify(payload, null, 1); }
      catch(e) { txt = String(payload); }
      item.appendChild(taskEl("pre", "timeline-payload", txt));
    }
    return item;
  }
  function appendTimeline(host, events){
    var wrap = taskEl("div", "task-timeline");
    (events || []).forEach(function(ev){ wrap.appendChild(buildTimelineItem(ev)); });
    host.appendChild(wrap);
  }
  function formatTarget(target){
    if (!target || typeof target !== "object") return "—";
    var parts = [];
    if (target.node_id) parts.push("node：" + String(target.node_id));
    if (target.agent_id) parts.push("agent：" + String(target.agent_id));
    if (target.required_capabilities && target.required_capabilities.length) parts.push("能力：" + target.required_capabilities.join(", "));
    return parts.length ? parts.join(" · ") : "—";
  }
  function renderTaskFailure(tid, msg, auditErr){
    var d = $("taskDetail"); if (!d) return;
    d.innerHTML = "";
    d.appendChild(taskEl("div", "audit-degraded", "任务查询失败：" + msg + "。未显示任何任务或时间线数据（不会用演示或历史数据填充）。"));
    if (auditErr) d.appendChild(taskEl("div", "audit-degraded", "审计同样不可读：" + auditErr + "。审计页将显示同样的失败原因，未伪造任何事件。"));
  }
  function renderTaskDetail(task, events, auditOk, auditErr, refreshErr){
    var d = $("taskDetail"); if (!d || !task) return;
    d.innerHTML = "";
    var wrap = taskEl("div", "task-progress");
    var st = task.state ? String(task.state) : "未知";
    var head = taskEl("div", "task-state-head");
    var badge = taskEl("span", "badge task-state-badge " + taskStatePillClass(task.state));
    badge.textContent = st + (typeof task.sequence === "number" ? " · sequence " + task.sequence : "");
    head.appendChild(badge);
    head.appendChild(taskEl("span", "task-meta-inline", (task.mode ? String(task.mode) : "未知模式") + (task.task_id ? " · " + String(task.task_id) : "")));
    wrap.appendChild(head);
    if (refreshErr) wrap.appendChild(taskEl("div", "audit-degraded", "刷新失败：" + refreshErr + "。已保留上次成功获取的真实任务数据（更新于 " + (taskLastRefreshAt || "—") + "），请稍后手动刷新。"));
    var kv = document.createElement("dl"); kv.className = "kv";
    function row(k, v){ var dt = taskEl("dt", "", k); var dd = taskEl("dd", "", v); kv.appendChild(dt); kv.appendChild(dd); }
    row("task_id", task.task_id || "—");
    row("state", st + (typeof task.sequence === "number" ? " · sequence " + task.sequence : ""));
    row("mode", task.mode || "—");
    row("目标", formatTarget(task.target));
    if (task.lease){
      var leaseLine = String(task.lease.node_id || "—") + " · fencing " + String(task.lease.fencing_token != null ? task.lease.fencing_token : "—");
      if (task.lease.agent_id) leaseLine += " · agent " + String(task.lease.agent_id);
      if (task.lease.expires_at) leaseLine += " · 到期 " + String(task.lease.expires_at);
      row("lease", leaseLine);
    }
    if (task.checkpoint){
      var cpLine = String(task.checkpoint.checkpoint_id || "—") + " · sequence " + String(task.checkpoint.sequence != null ? task.checkpoint.sequence : "—");
      if (task.checkpoint.created_at) cpLine += " · " + String(task.checkpoint.created_at);
      if (task.checkpoint.summary) cpLine += " · " + String(task.checkpoint.summary);
      row("checkpoint", cpLine);
    }
    if (task.result_ref) row("result_ref", String(task.result_ref));
    if (task.error) row("error", String(task.error.code || "") + ": " + String(task.error.message || "") + (task.error.retryable ? "（可重试）" : ""));
    if (task.permission_catalog_version) row("目录版本", String(task.permission_catalog_version));
    if (task.created_at) row("创建时间", String(task.created_at));
    if (task.updated_at) row("更新时间", String(task.updated_at));
    wrap.appendChild(kv);
    if (task.result_ref) wrap.appendChild(taskEl("p", "task-result-note", "result_ref 仅作引用展示：本页不会自动请求该引用或其内容，也不会暴露其指向的敏感内容。"));
    var tlHead = taskEl("div", "task-state-head");
    tlHead.appendChild(taskEl("b", "", "实施时间线（审计事件 · 按 sequence 升序）"));
    tlHead.appendChild(taskEl("span", "task-meta-inline", "共 " + (events ? events.length : 0) + " 个事件"));
    wrap.appendChild(tlHead);
    if (auditOk){
      if (events && events.length) appendTimeline(wrap, events);
      else wrap.appendChild(taskEl("p", "hint", "控制面暂无该任务的审计事件；上方为真实任务 KV，未伪造时间线。"));
    } else {
      wrap.appendChild(taskEl("div", "audit-degraded", "审计时间线不可读：" + (auditErr || "未知错误") + "。上方任务 KV 为控制面真实数据；审计页将显示同样的失败原因，不会伪造成审计事件。"));
    }
    d.appendChild(wrap);
  }
  function renderAuditList(tid, events, errMsg){
    var host = $("auditList"); if (!host) return;
    host.innerHTML = "";
    var head = taskEl("div", "task-state-head");
    head.appendChild(taskEl("b", "", "审计流水 · " + String(tid || "")));
    head.appendChild(taskEl("span", "timeline-seq", errMsg ? "不可读" : ("共 " + (events ? events.length : 0) + " 个事件 · sequence 升序")));
    host.appendChild(head);
    if (errMsg){
      host.appendChild(taskEl("div", "audit-degraded", "该任务审计不可读：" + errMsg + "。未伪造任何事件；任务页将继续显示真实任务 KV。如无 auditor 权限，请联系控制面管理员。"));
      return;
    }
    if (!events || !events.length){
      host.appendChild(taskEl("p", "hint", "该任务暂无审计事件（控制面返回空列表）。"));
      return;
    }
    appendTimeline(host, events);
  }

  /* --- polling lifecycle: single cleanup entry clearAllRealData calls stopTaskPolling --- */
  function stopTaskTimer(){
    if (taskPollTimer !== null){ clearTimeout(taskPollTimer); taskPollTimer = null; }
  }
  function stopTaskPolling(){
    stopTaskTimer();
    taskPollGen++; auditGen++;
    taskInFlight = false; taskInFlightPromise = null;
  }
  function clearTaskViewState(){
    taskView = {taskId:"", task:null, events:[], auditOk:false, auditError:""};
    auditView = {taskId:"", events:[], error:""};
    taskRecentIds = []; taskRecentRestoredOnly = false; taskLastRefreshAt = "";
  }
  function scheduleTaskPoll(){
    stopTaskTimer();
    if (!taskView.taskId || document.hidden || !hasAuth()) return;
    var st = taskView.task ? taskView.task.state : null;
    if (isTerminalTaskState(st)){
      setTaskHint("任务已终态（" + st + "）：自动刷新已停止" + (taskLastRefreshAt ? " · 更新于 " + taskLastRefreshAt : "") + "。状态如有变化请点「刷新进度」手动确认。");
      return;
    }
    /* Active (or not-yet-loaded / failed) task: 5s while a task is loaded,
       15s low-frequency retry when nothing is loaded yet. setTimeout chain
       (not setInterval) so ticks can never pile up behind a slow fetch. */
    var delay = taskView.task ? TASK_ACTIVE_POLL_MS : TASK_LOW_FREQ_POLL_MS;
    taskPollTimer = setTimeout(function(){
      taskPollTimer = null;
      refreshTaskProgress();
    }, delay);
  }
  function rememberTaskId(tid, fromRestore){
    tid = String(tid || "");
    if (!tid) return;
    if (fromRestore) taskRecentRestoredOnly = true; else taskRecentRestoredOnly = false;
    taskRecentIds = taskRecentIds.filter(function(x){ return x !== tid; });
    taskRecentIds.unshift(tid);
    if (taskRecentIds.length > 6) taskRecentIds.length = 6;
    renderRecentTasks();
  }
  function renderRecentTasks(){
    var wrapEl = $("taskRecentWrap"), list = $("taskRecentList"), label = $("taskRecentLabel");
    if (!wrapEl || !list) return;
    list.innerHTML = "";
    if (!taskRecentIds.length){ wrapEl.classList.add("hidden"); return; }
    if (label) label.textContent = taskRecentRestoredOnly ? "上次查询的任务（仅 task_id，本浏览器会话恢复）" : "本会话查询过的任务（仅 task_id）";
    wrapEl.classList.remove("hidden");
    taskRecentIds.forEach(function(tid){
      var chip = taskEl("button", "btn btn-ghost btn-compact task-recent-chip", tid);
      chip.type = "button";
      chip.setAttribute("aria-label", "查询任务 " + tid);
      chip.addEventListener("click", function(){
        $("taskIdInput").value = tid;
        queryTaskProgress(tid);
      });
      list.appendChild(chip);
    });
  }
  function fetchTaskAndAudit(tid){
    var taskP = apiCall("GET", "/v1/tasks/" + encodeURIComponent(tid)).then(
      function(v){ return {ok:true, value:v}; }, function(e){ return {ok:false, error:e}; });
    var auditP = apiCall("GET", "/v1/audit/events?task_id=" + encodeURIComponent(tid) + "&limit=100").then(
      function(v){ return {ok:true, value:v}; }, function(e){ return {ok:false, error:e}; });
    return Promise.all([taskP, auditP]);
  }
  function applyTaskProgress(tid, res){
    auditGen++; /* a completed task-poll supersedes any standalone audit fetch */
    try { taskLastRefreshAt = new Date().toLocaleTimeString("zh-CN", {hour12:false}); } catch(e) { taskLastRefreshAt = ""; }
    var taskRes = res[0], auditRes = res[1];
    if (auditRes.ok){
      var evs = sortedAuditEvents(auditRes.value && auditRes.value.items);
      taskView.events = evs; taskView.auditOk = true; taskView.auditError = "";
      auditView = {taskId:tid, events:evs, error:""};
    } else {
      taskView.auditOk = false; taskView.auditError = errText(auditRes.error);
      auditView = {taskId:tid, events:[], error:taskView.auditError};
    }
    if (taskRes.ok){
      var task = taskRes.value || {};
      taskView.taskId = String(task.task_id || tid);
      taskView.task = task;
      $("taskIdInput").value = taskView.taskId;
      $("auditTaskIdInput").value = taskView.taskId;
      try { sessionStorage.setItem("af-last-task-id", taskView.taskId); } catch(e) {}
      lastTaskId = taskView.taskId;
      rememberTaskId(taskView.taskId, false);
      renderTaskDetail(task, taskView.events, taskView.auditOk, taskView.auditError, "");
      renderAuditList(tid, auditView.events, auditView.error);
      if (isTerminalTaskState(task.state)){
        setTaskHint("任务终态 " + task.state + " · 更新于 " + taskLastRefreshAt + "（自动刷新已停止，可手动刷新）");
      } else {
        setTaskHint("活跃任务自动刷新中（约 5 秒）· 更新于 " + taskLastRefreshAt + (taskView.auditOk ? "" : " · 审计不可读，仅显示任务 KV"));
      }
    } else {
      var msg = errText(taskRes.error);
      if (taskView.task && taskView.taskId === tid){
        renderTaskDetail(taskView.task, taskView.events, taskView.auditOk, taskView.auditError, msg);
        setTaskHint("刷新失败：" + msg + " · 已保留上次真实数据（更新于 " + taskLastRefreshAt + "）");
      } else {
        renderTaskFailure(tid, msg, taskView.auditOk ? "" : taskView.auditError);
        setTaskHint("任务查询失败：" + msg + "（无真实数据可显示，未使用演示数据）");
      }
      renderAuditList(tid, auditView.events, auditView.error);
    }
    scheduleTaskPoll();
  }
  function queryTaskProgress(tid){
    tid = String(tid || "").trim();
    if (!tid){ toast("请先输入 task_id"); return Promise.resolve(); }
    taskPollGen++;
    var gen = taskPollGen;
    stopTaskTimer();
    if (taskView.taskId !== tid){
      taskView.task = null; taskView.events = []; taskView.auditOk = false; taskView.auditError = "";
    }
    taskView.taskId = tid;
    taskInFlight = true;
    setTaskHint("正在从上海云控制面查询任务 " + tid + "（任务状态 + 审计事件）…");
    var p = fetchTaskAndAudit(tid).then(function(res){
      if (gen !== taskPollGen || taskView.taskId !== tid) return; /* stale: newer query/logout wins */
      var r0 = res[0], r1 = res[1];
      if ((!r0.ok && r0.error && r0.error.status === 401) || (!r1.ok && r1.error && r1.error.status === 401)){
        clearAllRealData("task-unauthorized");
        toast("登录已失效：任务与审计数据已清除，请重新登录。");
        return;
      }
      applyTaskProgress(tid, res);
    }, function(err){
      if (gen !== taskPollGen || taskView.taskId !== tid) return;
      applyTaskProgress(tid, [{ok:false, error:err}, {ok:false, error:err}]);
    });
    taskInFlightPromise = p;
    return p.then(function(){
      if (gen === taskPollGen){ taskInFlight = false; taskInFlightPromise = null; }
    }, function(){
      if (gen === taskPollGen){ taskInFlight = false; taskInFlightPromise = null; }
    });
  }
  function refreshTaskProgress(){
    var tid = taskView.taskId || currentTaskId();
    if (!tid){ toast("请先查询任务"); return Promise.resolve(); }
    if (taskInFlight) return taskInFlightPromise || Promise.resolve(); /* 防重入 */
    return queryTaskProgress(tid);
  }
  document.addEventListener("visibilitychange", function(){
    if (document.hidden){ stopTaskTimer(); return; }
    if (!taskView.taskId || !hasAuth()) return;
    if (taskView.task && isTerminalTaskState(taskView.task.state)) return;
    refreshTaskProgress();
  });

  /* restore last queried task_id (sessionStorage holds ONLY the task_id) */
  try { lastTaskId = sessionStorage.getItem("af-last-task-id") || ""; } catch(e) { lastTaskId = ""; }
  if (lastTaskId){
    $("taskIdInput").value = lastTaskId;
    rememberTaskId(lastTaskId, true);
  }
  $("taskForm").addEventListener("submit", function(e){
    e.preventDefault();
    if (!hasAuth() || state.source !== "live"){ toast("未登录/演示模式：禁止调用真实写接口"); return; }
    var f = e.target;
    var inputObj;
    try { inputObj = JSON.parse(f.input_json.value); } catch(err){ $("taskResult").textContent = "input 不是合法 JSON"; return; }
    var target = { required_capabilities: splitList(f.required_capabilities.value) };
    if (target.required_capabilities.length === 0) delete target.required_capabilities;
    if (f.target_node_id.value.trim()) target.node_id = f.target_node_id.value.trim();
    if (f.target_agent_id.value.trim()) target.agent_id = f.target_agent_id.value.trim();
    var perms = Array.prototype.slice.call(document.querySelectorAll("#permList input[type=checkbox]:checked")).map(function(cb){ return cb.value; });
    var budget = { time_limit_seconds: Number(f.time_limit_seconds.value) };
    if (f.token_limit.value !== "") budget.token_limit = Number(f.token_limit.value);
    var reqBody = {
      idempotency_key: f.idempotency_key.value.trim(), mode: f.mode.value, target: target,
      input: inputObj, acceptance: splitList(f.acceptance.value), budget: budget, permission_scope: perms
    };
    apiCall("POST", "/v1/tasks", reqBody).then(function(task){
      $("taskResult").textContent = "任务已创建：" + task.task_id + "（" + task.state + "）";
      try { sessionStorage.setItem("af-last-task-id", task.task_id); } catch(e) {}
      lastTaskId = task.task_id;
      $("taskIdInput").value = task.task_id; $("auditTaskIdInput").value = task.task_id;
      queryTaskProgress(task.task_id);
      toast("任务已创建：" + task.task_id);
    }).catch(function(err){ $("taskResult").textContent = "失败：" + err.message; });
  });
  function currentTaskId(){ return $("taskIdInput").value.trim(); }
  $("taskQueryBtn").addEventListener("click", function(){
    var tid = currentTaskId(); if (!tid){ toast("请先输入 task_id"); return; }
    $("auditTaskIdInput").value = tid;
    queryTaskProgress(tid);
  });
  $("taskIdInput").addEventListener("keydown", function(e){
    if (e.key === "Enter"){ e.preventDefault(); $("taskQueryBtn").click(); }
  });
  var taskRefreshBtn = $("taskRefreshBtn");
  if (taskRefreshBtn) taskRefreshBtn.addEventListener("click", function(){ refreshTaskProgress(); });
  var taskAuditJumpBtn = $("taskAuditJumpBtn");
  if (taskAuditJumpBtn) taskAuditJumpBtn.addEventListener("click", function(){
    var tid = currentTaskId() || taskView.taskId;
    if (!tid){ toast("请先查询或输入 task_id"); return; }
    $("auditTaskIdInput").value = tid;
    switchToTab("audit");
    queryAudit(tid);
  });
  function taskAction(path, okMsg){
    if (!hasAuth() || state.source !== "live"){ toast("未登录/演示模式：禁止调用真实写接口"); return; }
    var tid = currentTaskId(); if (!tid){ toast("请先输入 task_id"); return; }
    apiCall("POST", "/v1/tasks/" + encodeURIComponent(tid) + path, {}).then(function(task){
      if (task && taskView.taskId === tid){
        taskView.task = task;
        renderTaskDetail(task, taskView.events, taskView.auditOk, taskView.auditError, "");
      }
      queryTaskProgress(tid);
      toast(okMsg + "：" + (task && task.state ? task.state : tid));
    }).catch(function(err){ toast("操作失败：" + err.message); });
  }
  $("taskCancelBtn").addEventListener("click", function(){ taskAction("/cancel", "取消已受理"); });
  $("taskRetryBtn").addEventListener("click", function(){ taskAction("/retry", "重试已受理"); });
  $("taskTakeoverBtn").addEventListener("click", function(){
    if (!hasAuth() || state.source !== "live"){ toast("未登录/演示模式：禁止调用真实写接口"); return; }
    var tid = currentTaskId(); if (!tid){ toast("请先输入 task_id"); return; }
    var nodeId = $("takeoverNodeInput").value.trim(); if (!nodeId){ toast("请填写接管目标 node_id"); return; }
    var body = {
      idempotency_key: "tko-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10),
      reason: $("takeoverReasonInput").value.trim() || "控制台申请接管",
      target_node_id: nodeId
    };
    apiCall("POST", "/v1/tasks/" + encodeURIComponent(tid) + "/takeover-requests", body).then(function(r){
      toast("接管申请已提交：" + (r.request_id || "") + "（待 takeover-approver 审批）");
    }).catch(function(err){ toast("接管申请失败：" + err.message); });
  });

  /* audit — standalone query for the same real endpoint; degraded honestly on failure */
  function queryAudit(tid){
    tid = String(tid || "").trim();
    if (!tid){ toast("请先输入 task_id"); return Promise.resolve(); }
    auditGen++;
    var gen = auditGen;
    setAuditHint("正在从控制面查询任务 " + tid + " 的审计事件…");
    return apiCall("GET", "/v1/audit/events?task_id=" + encodeURIComponent(tid) + "&limit=100").then(function(r){
      if (gen !== auditGen) return; /* superseded by a task poll / newer audit query / logout */
      var evs = sortedAuditEvents(r && r.items);
      auditView = {taskId:tid, events:evs, error:""};
      renderAuditList(tid, evs, "");
      var auditAt = "";
      try { auditAt = new Date().toLocaleTimeString("zh-CN", {hour12:false}); } catch(e) { auditAt = ""; }
      setAuditHint("已加载 " + evs.length + " 个审计事件（按 sequence 升序）" + (auditAt ? " · 查询于 " + auditAt : "") + "。任务页可查看同一流水与任务状态。");
    }).catch(function(err){
      if (gen !== auditGen) return;
      if (err && err.status === 401){
        clearAllRealData("audit-unauthorized");
        toast("登录已失效：任务与审计数据已清除，请重新登录。");
        return;
      }
      var msg = errText(err);
      auditView = {taskId:tid, events:[], error:msg};
      renderAuditList(tid, [], msg);
      setAuditHint("审计不可读：" + msg + "（未伪造时间线；任务页仍可查看任务 KV）");
      toast("审计查询失败：" + msg);
    });
  }
  $("auditQueryBtn").addEventListener("click", function(){
    var tid = $("auditTaskIdInput").value.trim(); if (!tid){ toast("请先输入 task_id"); return; }
    queryAudit(tid);
  });
  $("auditTaskIdInput").addEventListener("keydown", function(e){
    if (e.key === "Enter"){ e.preventDefault(); $("auditQueryBtn").click(); }
  });
  var auditTaskJumpBtn = $("auditTaskJumpBtn");
  if (auditTaskJumpBtn) auditTaskJumpBtn.addEventListener("click", function(){
    var tid = $("auditTaskIdInput").value.trim() || auditView.taskId;
    if (!tid){ toast("请先输入或查询 task_id"); return; }
    $("taskIdInput").value = tid;
    switchToTab("tasks");
    queryTaskProgress(tid);
  });


  /* ---------- Workflow canvas: drag agents, wire DAG, save/run via control-plane API only ----------
     Layout (x/y) and run bookkeeping live only in this closure's memory: no
     token, workflow body or run input is written to storage, URL or logs.
     Steps are ordinary control-plane tasks; this page never calls a node. */
  var WF_RUN_TERMINAL = {succeeded:true, failed:true, cancelled:true};
  var WF_DYNAMIC_ACTIONS = ["update_input", "set_next", "add_step", "cancel_step", "cancel_run", "request_reassign"];
  var WF_DYNAMIC_DEFAULT = {enabled:false, allowed_actions:[], max_changes:5};
  function wfDynamicDefaults(){ return {enabled:false, allowed_actions:[], max_changes:5}; }
  function wfNormalizeDynamic(raw){
    var d = (raw && typeof raw === "object") ? raw : {};
    var allowed = [];
    (d.allowed_actions || []).forEach(function(a){ if (WF_DYNAMIC_ACTIONS.indexOf(a) >= 0 && allowed.indexOf(a) < 0) allowed.push(a); });
    var mc = Number(d.max_changes);
    return {enabled: !!d.enabled, allowed_actions: allowed, max_changes: (Number.isInteger(mc) && mc >= 1 && mc <= 10) ? mc : 5};
  }
  function wfDynamicCheckedActions(){
    var picked = [];
    WF_DYNAMIC_ACTIONS.forEach(function(a){
      var el = document.querySelector('.wf-dynamic-action[value="' + a + '"]');
      if (el && el.checked) picked.push(a);
    });
    return picked;
  }
  function wfCollectDynamic(){
    var enabledEl = $("wfDynamicEnabledInput");
    var mcEl = $("wfDynamicMaxChangesInput");
    var mc = mcEl ? Number(mcEl.value) : 5;
    return {enabled: !!(enabledEl && enabledEl.checked), allowed_actions: wfDynamicCheckedActions(), max_changes: (Number.isInteger(mc) && mc >= 1 && mc <= 10) ? mc : 5};
  }
  function wfApplyDynamicToForm(dynamic){
    var d = wfNormalizeDynamic(dynamic);
    var enabledEl = $("wfDynamicEnabledInput");
    if (enabledEl) enabledEl.checked = d.enabled;
    document.querySelectorAll(".wf-dynamic-action").forEach(function(el){ el.checked = d.allowed_actions.indexOf(el.value) >= 0; });
    var mcEl = $("wfDynamicMaxChangesInput");
    if (mcEl) mcEl.value = String(d.max_changes);
    wfUpdateDynamicHint();
    return d;
  }
  function wfUpdateDynamicHint(){
    var hint = $("wfDynamicHint");
    if (!hint) return;
    var d = wfCollectDynamic();
    var err = "";
    if (d.enabled && !d.allowed_actions.length) err = "启用 dynamic 时至少勾选一个 allowed_actions（后端要求非空）。";
    else if (!Number.isInteger(Number((($("wfDynamicMaxChangesInput") || {}).value))) || Number((($("wfDynamicMaxChangesInput") || {}).value)) < 1 || Number((($("wfDynamicMaxChangesInput") || {}).value)) > 10) err = "max_changes 须为 1..10。";
    hint.textContent = err || "缺省关闭：enabled=false、allowed_actions=[]、max_changes=5（旧工作流行为不变）。";
    hint.className = "hint" + (err ? " invalid" : "");
  }
  var wfState = {steps:[], selectedStepId:"", workflowId:"", runIds:[], currentRunId:"", currentRun:null, collapsedNodes:{}, searchCollapsed:{}, openedWorkflowId:"", libItems:[], libLoaded:false, libCollapsed:false, libSelectedId:"", runHistory:[], runHistoryWorkflowId:"", runMessages:[], runMessagesRunId:"", runMessagesLoaded:false, guardEvents:[], guardEventsRunId:"", quarantineItems:[], quarantineLoaded:false};
  var wfPollTimer = null, wfPollGen = 0, wfPollInFlight = false;
  var wfDrag = null; /* {type:"new"|"move"|"link", ...} */
  var wfTabLoadPending = false; /* de-duplicates auto loads from tab switch / refresh */
  var WF_AGENT_DRAG_THRESHOLD = 4; /* px of pointer travel before a library drag starts */
  var wfAgentPointer = null; /* pending/active pointer drag from the agent tree */
  var wfAgentGhost = null;
  var wfSuppressAgentClickAt = 0;
  var wfLastQuickAddAt = 0;
  var wfClickTimer = null;
  var wfLibLoading = false, wfLibLoadSeq = 0, wfRunHistoryLoading = false, wfRunHistorySeq = 0;
  function wfStepById(sid){ for (var i=0;i<wfState.steps.length;i++){ if (wfState.steps[i].step_id === sid) return wfState.steps[i]; } return null; }
  function wfNextStepId(){
    var n = 1;
    while (true){
      var cand = "s" + n;
      if (!wfStepById(cand)) return cand;
      n++;
    }
  }
  function wfCanvasPos(evt){
    var c = $("wfCanvas"); if (!c) return {x:0, y:0};
    var r = c.getBoundingClientRect();
    return {x: Math.max(0, evt.clientX - r.left), y: Math.max(0, evt.clientY - r.top)};
  }
  function wfPortCenter(step, side){
    var w = 212;
    return {x: side === "out" ? step.x + w : step.x, y: step.y + 42};
  }
  function wfEdgePath(a, b){
    var dx = Math.max(42, Math.abs(b.x - a.x) * 0.45);
    return "M " + a.x + " " + a.y + " C " + (a.x + dx) + " " + a.y + ", " + (b.x - dx) + " " + b.y + ", " + b.x + " " + b.y;
  }
  function wfWouldCycle(fromId, toId){
    /* Adding from -> to cycles iff `to` can already reach `from`. Branch
       gotos are excluded here: ADR-0010 back edges are legal and are
       bounded by run-level max_iterations, unlike depends_on. */
    var seen = {}, stack = [toId];
    while (stack.length){
      var cur = stack.pop();
      if (cur === fromId) return true;
      if (seen[cur]) continue;
      seen[cur] = true;
      wfState.steps.forEach(function(s){
        if (s.depends_on.indexOf(cur) >= 0) stack.push(s.step_id);
      });
    }
    return false;
  }
  function wfSnap8(v){ return Math.round(v / 8) * 8; } /* 8px grid snap for canvas drops + moves */
  function canvasStepAtPoint(e){
    /* Resolve the canvas node under a point, if any (used for link targets). */
    var el = e.target && e.target.closest ? e.target.closest(".wf-node") : null;
    return el && el.dataset ? el.dataset.stepId : "";
  }
  function wfEdgeInvalidReason(fromId, toId){
    if (!fromId || !toId) return "";
    if (fromId === toId) return "不能自连：步骤不能依赖自身";
    var target = wfStepById(toId); if (!target) return "目标步骤不存在";
    if (target.depends_on.indexOf(fromId) >= 0) return "依赖连线已存在";
    if (wfWouldCycle(fromId, toId)) return "会形成依赖环";
    return "";
  }
  function wfUpdateEdgeHint(e){
    var hint = $("wfCanvasHint");
    if (!wfDrag || wfDrag.type !== "link"){ if (hint) hint.textContent = ""; return ""; }
    var toId = canvasStepAtPoint(e) || "";
    var reason = toId ? wfEdgeInvalidReason(wfDrag.fromId, toId) : "";
    if (hint){ hint.textContent = reason ? ("无效连线：" + reason + "，松开将放弃（Esc 取消）") : (toId ? "松开以建立依赖连线" : "拖到目标节点左侧圆点建立依赖"); hint.className = "hint wf-canvas-hint" + (reason ? " invalid" : ""); }
    return reason;
  }
  function tryAddWorkflowEdge(fromId, toId){
    if (!fromId || !toId || fromId === toId){ toast("不能自连：步骤不能依赖自身"); return false; }
    var target = wfStepById(toId);
    if (!target){ toast("目标步骤不存在"); return false; }
    if (target.depends_on.indexOf(fromId) >= 0){ toast("依赖连线已存在"); return false; }
    if (wfWouldCycle(fromId, toId)){ toast("连线被阻止：会形成依赖环（后端也会拒绝）"); return false; }
    target.depends_on.push(fromId);
    renderWorkflowCanvas();
    return true;
  }
  function removeWorkflowEdge(fromId, toId){
    var target = wfStepById(toId); if (!target) return;
    target.depends_on = target.depends_on.filter(function(d){ return d !== fromId; });
    renderWorkflowCanvas();
    toast("依赖连线已删除");
  }
  var WF_BRANCH_SENTINELS = {"__end__":true, "__fail__":true};
  var WF_BRANCH_WHEN_KEYS = ["decision", "summary_contains", "summary_prefix", "summary_equals"];
  var WF_DECISION_VALUE_RE = /^[a-z][a-z0-9_]{0,31}$/;
  function wfIsBranchSentinel(v){ return !!WF_BRANCH_SENTINELS[v]; }
  function wfBranchWhenInfo(branch){
    var when = (branch && branch.when) || {};
    var keys = Object.keys(when);
    var key = keys.length === 1 ? keys[0] : "";
    return {key:key, value:key ? when[key] : ""};
  }
  function wfBranchConditionLabel(branch){
    var info = wfBranchWhenInfo(branch);
    if (info.key === "decision") return String(info.value) + " \u2192";
    if (info.key === "summary_contains") return "summary~\u201c" + info.value + "\u201d \u2192";
    if (info.key === "summary_prefix") return "summary^\u201c" + info.value + "\u201d \u2192";
    if (info.key === "summary_equals") return "summary=\u201c" + info.value + "\u201d \u2192";
    return "condition \u2192";
  }
  function wfBranchEdgeLabel(step, branch){
    return wfBranchConditionLabel(branch) + " " + (branch && branch.goto);
  }
  function wfDefaultEdgeLabel(step){ return "\u9ed8\u8ba4 \u2192 " + wfDefaultGotoOf(step); }
  function wfDecisionAllowedOf(step){ return (step && step.decision && step.decision.allowed) || []; }
  function wfHasDecision(step){ return !!(step && step.decision && (step.decision.allowed || []).length); }
  function wfBranchesOf(step){ return (step && step.branches) || []; }
  function wfDefaultGotoOf(step){ return (step && step.default_goto) || "__end__"; }
  function wfGotoOptions(selected){
    var opts = [{value:"__end__", label:"__end__\uff08\u7ed3\u675f\uff09"}, {value:"__fail__", label:"__fail__\uff08\u5931\u8d25\uff09"}];
    wfState.steps.forEach(function(s){ opts.push({value:s.step_id, label:s.step_id}); });
    if (selected && selected !== "__end__" && selected !== "__fail__" && !wfStepById(selected)) opts.push({value:selected, label:selected});
    return opts;
  }
  function wfRunStepById(stepId){
    var run = wfState.currentRun;
    if (!run || !run.steps) return null;
    for (var i=0;i<run.steps.length;i++){ if (run.steps[i].step_id === stepId) return run.steps[i]; }
    return null;
  }
  function wfRunStateOfStep(step){ var rs = wfRunStepById(step.step_id); return rs && rs.state ? rs.state : ""; }
  function wfSkipReasonLabel(reason){
    if (reason === "branch_not_taken") return "\u5206\u652f\u672a\u9009\u4e2d";
    if (reason) return "\u8df3\u8fc7\uff1a" + reason;
    return "";
  }
  function wfSyncEdgesSvg(){
    var svg = $("wfEdges"); if (!svg) return;
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    wfState.steps.forEach(function(step){
      step.depends_on.forEach(function(depId){
        var from = wfStepById(depId); if (!from) return;
        var a = wfPortCenter(from, "out"), b = wfPortCenter(step, "in");
        var path = document.createElementNS("http://www.w3.org/2000/svg", "path");
        path.setAttribute("d", wfEdgePath(a, b));
        path.setAttribute("class", "wf-edge-path");
        svg.appendChild(path);
        var hit = document.createElementNS("http://www.w3.org/2000/svg", "path");
        hit.setAttribute("d", wfEdgePath(a, b));
        hit.setAttribute("fill", "none");
        hit.setAttribute("stroke", "transparent");
        hit.setAttribute("stroke-width", "14");
        hit.setAttribute("class", "wf-edge-hit");
        hit.setAttribute("tabindex", "0");
        hit.setAttribute("role", "button");
        hit.setAttribute("aria-label", "删除依赖连线 " + depId + " 到 " + step.step_id);
        hit.addEventListener("click", function(){ removeWorkflowEdge(depId, step.step_id); });
        hit.addEventListener("mouseenter", function(){ path.classList.add("hover"); wfShowEdgeDeleteHint(path); });
        hit.addEventListener("mouseleave", function(){ path.classList.remove("hover"); wfHideEdgeDeleteHint(path); });
        hit.addEventListener("keydown", function(e){ if (e.key === "Enter" || e.key === " "){ e.preventDefault(); removeWorkflowEdge(depId, step.step_id); } });
        svg.appendChild(hit);
        var arrow = document.createElementNS("http://www.w3.org/2000/svg", "polygon");
        arrow.setAttribute("points", b.x + "," + b.y + " " + (b.x - 10) + "," + (b.y - 5) + " " + (b.x - 10) + "," + (b.y + 5));
        arrow.setAttribute("class", "wf-edge-arrow");
        svg.appendChild(arrow);
      });
    });
    wfState.steps.forEach(function(step){
      var outs = [];
      wfBranchesOf(step).forEach(function(br){ if (br && br.goto) outs.push({goto:br.goto, label:wfBranchEdgeLabel(step, br), branch:br}); });
      if (step.default_goto || wfBranchesOf(step).length) outs.push({goto:wfDefaultGotoOf(step), label:wfDefaultEdgeLabel(step), branch:null});
      outs.forEach(function(out){
        var a = wfPortCenter(step, "out");
        var target = wfStepById(out.goto);
        var isSentinel = wfIsBranchSentinel(out.goto);
        var b = target ? wfPortCenter(target, "in") : {x:a.x + 92, y:a.y + 56};
        var rs = wfRunStepById(out.goto);
        var hitState = target && rs && (rs.state === "succeeded" || rs.state === "running") ? " branch-hit" : (target && rs && rs.state === "skipped" ? " branch-miss" : "");
        var path = document.createElementNS("http://www.w3.org/2000/svg", "path");
        path.setAttribute("d", wfEdgePath(a, b));
        path.setAttribute("class", "wf-edge-path branch" + (isSentinel ? " branch-sentinel" : "") + hitState);
        path.setAttribute("data-branch-goto", out.goto);
        svg.appendChild(path);
        if (!isSentinel){
          var arrow = document.createElementNS("http://www.w3.org/2000/svg", "polygon");
          arrow.setAttribute("points", b.x + "," + b.y + " " + (b.x - 10) + "," + (b.y - 5) + " " + (b.x - 10) + "," + (b.y + 5));
          arrow.setAttribute("class", "wf-edge-arrow branch");
          svg.appendChild(arrow);
        }
        var mid = wfEdgeMidpoint(a, b);
        var label = document.createElementNS("http://www.w3.org/2000/svg", "text");
        label.setAttribute("x", String(mid.x));
        label.setAttribute("y", String(mid.y - 6));
        label.setAttribute("class", isSentinel ? "wf-sentinel-label" : "wf-edge-label");
        label.setAttribute("text-anchor", "middle");
        label.textContent = out.label;
        svg.appendChild(label);
        if (isSentinel){
          var dot = document.createElementNS("http://www.w3.org/2000/svg", "circle");
          dot.setAttribute("cx", String(b.x));
          dot.setAttribute("cy", String(b.y));
          dot.setAttribute("r", "4");
          dot.setAttribute("class", "wf-edge-arrow branch");
          svg.appendChild(dot);
        }
      });
    });
  }
  function wfEdgeMidpoint(a, b){ return {x:(a.x+b.x)/2, y:(a.y+b.y)/2}; }
  function wfShowEdgeDeleteHint(pathEl){
    var hint = $("wfCanvasHint"); if (!hint) return;
    hint.textContent = "点击连线删除该依赖（Enter/Space 亦可）";
    hint.className = "hint wf-canvas-hint wf-edge-hint";
    if (pathEl) pathEl.setAttribute("data-delete-hint", "点击连线删除");
  }
  function wfHideEdgeDeleteHint(pathEl){
    var hint = $("wfCanvasHint");
    if (hint){ hint.textContent = ""; hint.className = "hint wf-canvas-hint"; }
    if (pathEl) pathEl.removeAttribute("data-delete-hint");
  }
  function wfTempEdge(fromStep, x, y, invalid){
    var svg = $("wfEdges"); if (!svg) return;
    var old = svg.querySelector(".wf-edge-path.temp"); if (old) old.remove();
    var a = wfPortCenter(fromStep, "out");
    var path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", wfEdgePath(a, {x:x, y:y}));
    path.setAttribute("class", "wf-edge-path temp" + (invalid ? " invalid" : ""));
    svg.appendChild(path);
  }
  function renderWorkflowCanvas(){
    var canvas = $("wfCanvas"); if (!canvas) return;
    Array.prototype.slice.call(canvas.querySelectorAll(".wf-node")).forEach(function(n){ n.remove(); });
    wfState.steps.forEach(function(step){
      var node = document.createElement("div");
      node.className = "wf-node" + (step.step_id === wfState.selectedStepId ? " selected" : "");
      var runState = wfRunStateOfStep(step);
      if (runState) node.dataset.runState = runState;
      node.style.left = step.x + "px"; node.style.top = step.y + "px";
      node.dataset.stepId = step.step_id;
      node.innerHTML = "";
      var pin = document.createElement("span"); pin.className = "wf-port wf-port-in"; pin.dataset.port = "in"; pin.dataset.stepId = step.step_id; node.appendChild(pin);
      var pout = document.createElement("span"); pout.className = "wf-port wf-port-out"; pout.dataset.port = "out"; pout.dataset.stepId = step.step_id; node.appendChild(pout);
      var title = document.createElement("div"); title.className = "wf-node-title"; title.textContent = step.name || step.step_id; node.appendChild(title);
      var wfSub = document.createElement("div"); wfSub.className = "wf-node-sub"; wfSub.textContent = (step.display_name || step.target.agent_id) + " · " + step.target.node_id; node.appendChild(wfSub);
      var meta = document.createElement("div"); meta.className = "wf-node-sub"; meta.textContent = step.step_id + " · " + step.mode; node.appendChild(meta);
      var statePill = document.createElement("span"); statePill.className = "wf-node-state"; statePill.textContent = "deps: " + (step.depends_on.length ? step.depends_on.join(", ") : "\u65e0"); node.appendChild(statePill);
      if (wfHasDecision(step)){
        var decBadge = document.createElement("span"); decBadge.className = "wf-decision-badge";
        decBadge.textContent = "decision: " + wfDecisionAllowedOf(step).join("|");
        node.appendChild(decBadge);
      }
      var runStep = wfRunStepById(step.step_id);
      if (runStep){
        var bs = document.createElement("span"); bs.className = "wf-branch-state-badge wf-node-state";
        var runText = runStep.state || "pending";
        if (runStep.decision) runText += " \u00b7 decision: " + runStep.decision;
        else if (runStep.skip_reason) runText += (runStep.skip_reason === "branch_not_taken" ? " \u00b7 \u5206\u652f\u672a\u9009\u4e2d" : " \u00b7 " + wfSkipReasonLabel(runStep.skip_reason));
        bs.textContent = runText;
        node.appendChild(bs);
      }
      var gotoTags = [];
      wfBranchesOf(step).forEach(function(br){ if (br && wfIsBranchSentinel(br.goto)) gotoTags.push(wfBranchEdgeLabel(step, br)); });
      if ((step.branches && step.branches.length) || step.default_goto){ if (wfIsBranchSentinel(wfDefaultGotoOf(step))) gotoTags.push(wfDefaultEdgeLabel(step)); }
      gotoTags.forEach(function(tagText){
        var tag = document.createElement("span"); tag.className = "wf-sentinel-tag"; tag.textContent = tagText; node.appendChild(tag);
      });
      node.addEventListener("pointerdown", function(e){ wfNodePointerDown(e, step, node); });
      node.addEventListener("click", function(){ selectWorkflowStep(step.step_id); });
      canvas.appendChild(node);
    });
    var empty = $("wfEmptyHint"); if (empty) empty.style.display = wfState.steps.length ? "none" : "block";
    wfSyncEdgesSvg();
    wfFitCanvasHeight();
  }
  function wfFitCanvasHeight(){
    /* Grow/shrink the canvas to the lowest node so dragging several agents
       downward never clips them under the 420px min-height.  Nodes are
       absolutely positioned, so the canvas has to be sized from measured
       node boxes; 420px stays the floor and the grid column follows. */
    var canvas = $("wfCanvas"); if (!canvas) return;
    var base = 420, pad = 56, bottom = 0;
    Array.prototype.slice.call(canvas.querySelectorAll(".wf-node")).forEach(function(n){
      var b = (n.offsetTop || 0) + (n.offsetHeight || 0);
      if (b > bottom) bottom = b;
    });
    var need = Math.max(base, Math.ceil((bottom + pad) / 8) * 8);
    canvas.style.height = need + "px";
  }
  function wfNodePointerDown(e, step, nodeEl){
    if (e.button !== undefined && e.button !== 0) return;
    selectWorkflowStep(step.step_id);
    var port = e.target && e.target.dataset ? e.target.dataset.port : "";
    var pos = wfCanvasPos(e);
    if (port === "out"){
      wfDrag = {type:"link", fromId:step.step_id};
      e.preventDefault();
    } else if (port === "in"){
      return;
    } else {
      wfDrag = {type:"move", stepId:step.step_id, dx:pos.x - step.x, dy:pos.y - step.y};
      e.preventDefault();
    }
    try { nodeEl.setPointerCapture(e.pointerId); } catch(err) {}
  }
  function wfClearTempEdge(){
    var svg = $("wfEdges"); if (!svg) return;
    var old = svg.querySelector(".wf-edge-path.temp"); if (old) old.remove();
  }
  function wfCancelActiveDrag(){
    wfDrag = null; wfAgentPointer = null;
    wfRemoveAgentGhost(); wfClearTempEdge();
    var canvas = $("wfCanvas"); if (canvas) canvas.classList.remove("drag-over");
    var hint = $("wfCanvasHint"); if (hint){ hint.textContent = ""; hint.className = "hint wf-canvas-hint"; }
    renderWorkflowCanvas();
  }
  function wfCanvasPointerMove(e){
    if (!wfDrag) return;
    var pos = wfCanvasPos(e);
    if (wfDrag.type === "move"){
      var step = wfStepById(wfDrag.stepId); if (!step) return;
      step.x = Math.max(0, wfSnap8(pos.x - wfDrag.dx));
      step.y = Math.max(0, wfSnap8(pos.y - wfDrag.dy));
      renderWorkflowCanvas();
    } else if (wfDrag.type === "link"){
      var from = wfStepById(wfDrag.fromId); if (!from) return;
      var reason = wfUpdateEdgeHint(e);
      wfTempEdge(from, pos.x, pos.y, !!reason);
    }
  }
  function wfCanvasPointerUp(e){
    if (!wfDrag) return;
    var drag = wfDrag; wfDrag = null;
    var hint = $("wfCanvasHint"); if (hint){ hint.textContent = ""; hint.className = "hint wf-canvas-hint"; }
    if (drag.type !== "link") return;
    var t = e.target;
    var targetEl = t && t.closest ? t.closest(".wf-port-in") : null;
    var targetId = (targetEl && targetEl.dataset && targetEl.dataset.stepId) || canvasStepAtPoint(e) || "";
    if (targetId){
      var reason = wfEdgeInvalidReason(drag.fromId, targetId);
      if (reason){ toast("无效连线：" + reason); }
      else tryAddWorkflowEdge(drag.fromId, targetId);
    }
    wfClearTempEdge();
    renderWorkflowCanvas();
  }
  function addWorkflowStep(agent, x, y){
    var sid = wfNextStepId();
    var step = {
      step_id: sid, name: (agent.display_name || agent.agent_id || sid),
      mode: "dedicated",
      target: {node_id: agent.node_id, agent_id: agent.agent_id},
      display_name: agent.display_name || agent.agent_id || "",
      input: {prompt: "请处理：{{run.input.text}}"},
      acceptance: ["returns summary"],
      budget: {time_limit_seconds: 120},
      permission_scope: ["tasks.create", "tasks.read"],
      depends_on: [], join: "all", on_failure: "fail", max_retries: 0, retry_backoff_seconds: 0,
      x: Math.max(0, x || 24), y: Math.max(0, y || 24)
    };
    /* Dedicated routing is already pinned by target.node_id + target.agent_id;
       do NOT copy the agent card's display capabilities into
       target.required_capabilities here. That made claim_tasks skip the task
       forever when the node's reported AGENT_FLEET_CAPABILITIES differed
       (card tag e.g. "orchestration" vs node caps e.g. ["research"]).
       Capabilities on the card are display/search labels only. Existing
       saved specs that already carry required_capabilities are preserved
       verbatim on open/collect (see below); only new steps omit it. */
    wfState.steps.push(step);
    wfState.selectedStepId = sid;
    markWorkflowUnsaved();
    renderWorkflowCanvas(); renderWorkflowProps();
    return step;
  }
  function wfAgentByKey(key){
    var all = (state && state.agents) || [];
    for (var i=0;i<all.length;i++){ if (all[i].node_id + "\u0000" + all[i].agent_id === key) return all[i]; }
    return null;
  }
  function wfAgentStateKey(a){ return (a.node_id || "") + "\u0000" + (a.agent_id || ""); }
  function wfAgentStatus(a){ return effectiveStatus(a); }
  function wfAgentStatusLabel(a){ return agentStatusText(a); }
  function wfAgentStatusClass(a){ return "wf-agent-status-" + wfAgentStatus(a); }
  function wfAgentMatchesQuery(a, q){
    if (!q) return true;
    var hay = [a.agent_id, a.node_id, a.display_name, a.node_display_name, (a.capabilities || []).join(" "), a.mode, wfAgentStatus(a)].join(" ").toLowerCase();
    return hay.indexOf(q) >= 0;
  }
  function wfNodeSummary(nodeId, agentsInNode){
    var first = agentsInNode[0] || {};
    var online = 0, busy = 0;
    agentsInNode.forEach(function(a){ var st = wfAgentStatus(a); if (st === "online") online++; if (st === "busy") busy++; });
    var label = online ? "在线" : (busy ? "工作中" : "离线");
    var cls = online ? "wf-node-status-online" : (busy ? "wf-node-status-busy" : "wf-node-status-offline");
    return {name:first.node_display_name || nodeId, statusLabel:label, statusClass:cls, count:agentsInNode.length};
  }
  function wfTreeIsCollapsed(nodeId, q){
    if (q) return false; /* search auto-expands matching groups */
    if (Object.prototype.hasOwnProperty.call(wfState.collapsedNodes, nodeId)) return wfState.collapsedNodes[nodeId];
    return false; /* default expanded */
  }
  function wfToggleTreeNode(nodeId){
    var q = ((($("wfAgentSearch") || {}).value || "").trim().toLowerCase());
    if (q){
      var cur = !wfState.searchCollapsed[nodeId];
      wfState.searchCollapsed[nodeId] = cur;
      return;
    }
    wfState.collapsedNodes[nodeId] = !wfState.collapsedNodes[nodeId];
  }
  function wfSetAllTreeCollapsed(collapsed){
    (wfState.allNodeIds || []).forEach(function(nodeId){ wfState.collapsedNodes[nodeId] = collapsed; });
    renderWorkflowAgentList();
  }
  function wfQuickAddAgent(a){
    /* Click / ＋添加 / dblclick quick-add near the visible canvas center with cascade. */
    var canvas = $("wfCanvas");
    var cw = (canvas && canvas.clientWidth) || 640, ch = (canvas && canvas.clientHeight) || 420;
    var viewY = ch / 2;
    if (canvas && canvas.getBoundingClientRect && window.innerHeight){
      var r = canvas.getBoundingClientRect();
      var center = window.innerHeight / 2 - r.top;
      if (isFinite(center)) viewY = Math.max(0, Math.min(ch, center));
    }
    var offset = (wfState.steps.length % 5) * 26;
    var cx = Math.max(0, Math.round(cw / 2 - 106));
    var cy = Math.max(0, Math.round(viewY - 40));
    addWorkflowStep(a, cx + (wfState.steps.length % 3) * 36 + offset, cy + (wfState.steps.length % 4) * 30 + offset);
  }
  function wfShowAgentGhost(agent, clientX, clientY){
    wfRemoveAgentGhost();
    var ghost = document.createElement("div");
    ghost.className = "wf-drag-ghost"; ghost.setAttribute("aria-hidden", "true");
    var title = document.createElement("strong"); title.textContent = agent.display_name || agent.agent_id || "智能体";
    var ghostSub = document.createElement("small"); ghostSub.textContent = (agent.node_display_name || agent.node_id || "") + " · " + (agent.agent_id || "");
    ghost.appendChild(title); ghost.appendChild(ghostSub);
    document.body.appendChild(ghost);
    wfAgentGhost = ghost;
    wfMoveAgentGhost(clientX, clientY);
    return ghost;
  }
  function wfMoveAgentGhost(clientX, clientY){
    if (!wfAgentGhost) return;
    wfAgentGhost.style.left = (clientX + 14) + "px";
    wfAgentGhost.style.top = (clientY + 14) + "px";
  }
  function wfRemoveAgentGhost(){
    if (wfAgentGhost && wfAgentGhost.parentNode) wfAgentGhost.parentNode.removeChild(wfAgentGhost);
    wfAgentGhost = null;
  }
  function wfAgentPointerDown(e, agent, itemEl){
    if (e.button !== undefined && e.button !== 0) return;
    if (e.target && e.target.closest && e.target.closest(".wf-agent-add")) return; /* ＋添加 handles its own click */
    wfAgentPointer = {agent:agent, item:itemEl, startX:e.clientX, startY:e.clientY, active:false, pointerId:e.pointerId};
    try { itemEl.setPointerCapture(e.pointerId); } catch(err) {}
  }
  function wfAgentPointerMove(e){
    if (!wfAgentPointer) return;
    var drag = wfAgentPointer;
    if (!drag.active){
      var dx = e.clientX - drag.startX, dy = e.clientY - drag.startY;
      if (Math.sqrt(dx*dx + dy*dy) <= WF_AGENT_DRAG_THRESHOLD) return;
      drag.active = true;
      var a = drag.agent;
      wfDrag = {type:"new", nodeId:a.node_id, agentId:a.agent_id, startX:drag.startX, startY:drag.startY, pointerId:drag.pointerId};
      wfShowAgentGhost(a, e.clientX, e.clientY);
      if (drag.item) drag.item.classList.add("dragging");
      var canvas = $("wfCanvas"); if (canvas) canvas.classList.add("drag-over");
    }
    wfMoveAgentGhost(e.clientX, e.clientY);
    var canvas2 = $("wfCanvas");
    if (canvas2){
      var r = canvas2.getBoundingClientRect();
      var inside = e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
      canvas2.classList.toggle("drag-over", !!inside);
    }
  }
  function wfAgentPointerUp(e){
    if (!wfAgentPointer) return;
    var drag = wfAgentPointer;
    wfAgentPointer = null;
    if (drag.item) drag.item.classList.remove("dragging");
    if (!drag.active) return; /* plain click / quick-add path */
    wfSuppressAgentClickAt = Date.now();
    wfRemoveAgentGhost();
    var canvas = $("wfCanvas");
    if (canvas){
      var pos = wfCanvasPos(e);
      var r = canvas.getBoundingClientRect();
      var inside = e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
      canvas.classList.remove("drag-over");
      wfDrag = null;
      if (inside) addWorkflowStep(drag.agent, wfSnap8(pos.x - 40), wfSnap8(pos.y - 20));
      else toast("已取消拖拽：未放到画布内");
    }
  }
  function wfEnsureAgentsLoaded(force){
    /* Tab opened before first /v1/agents landed: fetch once (de-duplicated).
       force=true is the explicit 刷新 button (still de-duplicated). */
    if (wfTabLoadPending && !force) return null;
    if (!force && hasAuth() && (state.agents || []).length) return null;
    if (!force && !hasAuth()) return null;
    wfTabLoadPending = true;
    var canvasHint = $("wfAgentList");
    if (canvasHint && !(state.agents || []).length) canvasHint.innerHTML = "";
    return load().then(function(){ wfTabLoadPending = false; }).catch(function(){ wfTabLoadPending = false; });
  }
  function renderWorkflowAgentList(){
    var host = $("wfAgentList"); if (!host) return;
    var q = ((($("wfAgentSearch") || {}).value || "").trim().toLowerCase());
    var all = ((state && state.agents) || []).filter(function(a){ return a && a.agent_id && a.node_id; });
    var searching = !!q;
    var agents = all.filter(function(a){ return wfAgentMatchesQuery(a, q); });
    var matchCount = agents.length;
    host.innerHTML = "";
    /* search meta line (match count) */
    var meta = document.createElement("p"); meta.className = "hint wf-agent-meta";
    meta.textContent = searching ? ("搜索“" + q + "”：匹配 " + matchCount + " 个智能体") : (all.length ? ("共 " + all.length + " 个智能体") : "智能体库");
    host.appendChild(meta);
    if (!all.length){
      var emptyMsg = !hasAuth() ? "未登录：登录后加载真实注册表智能体。" : (state.source === "loading" ? "加载中：正在从控制面同步智能体注册表…" : "注册表中没有匹配的智能体；请先在「注册入网」登记 AgentCard。");
      host.appendChild(taskEl("p", "hint wf-agent-empty", emptyMsg));
      wfState.allNodeIds = [];
      return;
    }
    if (!agents.length){
      host.appendChild(taskEl("p", "hint wf-agent-empty", "没有匹配“" + q + "”的智能体（已搜索节点名/智能体名/agent_id/能力）。请清空搜索。"));
      wfState.allNodeIds = [];
      return;
    }
    var byNode = {};
    agents.forEach(function(a){ (byNode[a.node_id] = byNode[a.node_id] || []).push(a); });
    /* node status/counts from the full (unfiltered) registry for the header */
    var fullByNode = {};
    all.forEach(function(a){ (fullByNode[a.node_id] = fullByNode[a.node_id] || []).push(a); });
    wfState.allNodeIds = Object.keys(fullByNode).sort();
    Object.keys(byNode).sort().forEach(function(nodeId, groupIndex){
      var nodeAgents = byNode[nodeId];
      var summary = wfNodeSummary(nodeId, fullByNode[nodeId] || nodeAgents);
      var collapsed;
      if (searching) collapsed = !!wfState.searchCollapsed[nodeId];
      else if (Object.prototype.hasOwnProperty.call(wfState.collapsedNodes, nodeId)) collapsed = !!wfState.collapsedNodes[nodeId];
      else collapsed = groupIndex > 0 ? false : false; /* default: all expanded (at least the first) */
      /* search auto-expands matching groups: a matching group is never forced collapsed by stale manual state */
      if (searching && !wfState.searchCollapsed[nodeId]) collapsed = false;
      var group = document.createElement("div"); group.className = "wf-agent-group" + (collapsed ? " collapsed" : "");
      var head = document.createElement("button");
      head.type = "button"; head.className = "wf-agent-group-head";
      head.setAttribute("aria-expanded", collapsed ? "false" : "true");
      head.dataset.nodeId = nodeId;
      var arrow = document.createElement("span"); arrow.className = "wf-tree-arrow" + (collapsed ? " closed" : ""); arrow.textContent = collapsed ? "▸" : "▾";
      var dot = document.createElement("span"); dot.className = "wf-node-dot " + summary.statusClass;
      var nameEl = document.createElement("span"); nameEl.className = "wf-node-name"; nameEl.textContent = summary.name;
      var statusEl = document.createElement("span"); statusEl.className = "wf-node-status-text"; statusEl.textContent = summary.statusLabel;
      var countEl = document.createElement("span"); countEl.className = "wf-node-count"; countEl.textContent = String(nodeAgents.length) + " 个";
      head.appendChild(arrow); head.appendChild(dot); head.appendChild(nameEl); head.appendChild(statusEl); head.appendChild(countEl);
      head.addEventListener("click", function(){
        if (searching) wfState.searchCollapsed[nodeId] = !wfState.searchCollapsed[nodeId];
        else wfState.collapsedNodes[nodeId] = !wfState.collapsedNodes[nodeId];
        renderWorkflowAgentList();
      });
      group.appendChild(head);
      if (!collapsed){
        var body = document.createElement("div"); body.className = "wf-agent-group-body";
        nodeAgents.forEach(function(a){
          var item = document.createElement("div");
          item.className = "wf-agent-item"; item.setAttribute("role", "button"); item.setAttribute("tabindex", "0");
          item.dataset.nodeId = a.node_id; item.dataset.agentId = a.agent_id;
          item.title = (a.display_name || a.agent_id) + "（" + a.agent_id + "）· " + wfAgentStatusLabel(a);
          var dot2 = document.createElement("span"); dot2.className = "wf-agent-dot " + wfAgentStatusClass(a); dot2.title = wfAgentStatusLabel(a);
          var texts = document.createElement("span"); texts.className = "wf-agent-texts";
          var name = document.createElement("strong"); name.textContent = a.display_name || a.agent_id;
          var idEl = document.createElement("small"); idEl.className = "wf-agent-id"; idEl.textContent = a.agent_id;
          texts.appendChild(name); texts.appendChild(idEl);
          var chips = document.createElement("span"); chips.className = "wf-agent-chips";
          (a.capabilities || []).slice(0, 3).forEach(function(cap){
            var chip = document.createElement("span"); chip.className = "wf-agent-chip"; chip.textContent = cap; chips.appendChild(chip);
          });
          var handle = document.createElement("span"); handle.className = "wf-agent-handle"; handle.textContent = "⠿"; handle.setAttribute("aria-hidden", "true"); handle.title = "拖拽到画布";
          var addBtn = document.createElement("button"); addBtn.type = "button"; addBtn.className = "wf-agent-add"; addBtn.textContent = "＋ 添加";
          addBtn.addEventListener("click", function(ev){ ev.stopPropagation(); wfQuickAddAgent(a); });
          item.appendChild(dot2); item.appendChild(texts); item.appendChild(chips); item.appendChild(handle); item.appendChild(addBtn);
          item.addEventListener("pointerdown", function(e){ wfAgentPointerDown(e, a, item); });
          item.addEventListener("pointermove", wfAgentPointerMove);
          item.addEventListener("pointerup", wfAgentPointerUp);
          item.addEventListener("pointercancel", function(){ wfAgentPointer = null; wfRemoveAgentGhost(); item.classList.remove("dragging"); });
          item.addEventListener("click", function(){
            if (Date.now() - wfSuppressAgentClickAt < 300) return;
            if (wfClickTimer) clearTimeout(wfClickTimer);
            wfClickTimer = setTimeout(function(){ wfClickTimer = null; wfQuickAddAgent(a); }, 220);
          });
          item.addEventListener("dblclick", function(){
            if (wfClickTimer){ clearTimeout(wfClickTimer); wfClickTimer = null; }
            wfQuickAddAgent(a);
          });
          item.addEventListener("keydown", function(e){ if (e.key === "Enter" || e.key === " "){ e.preventDefault(); wfQuickAddAgent(a); } });
          body.appendChild(item);
        });
        group.appendChild(body);
      }
      host.appendChild(group);
    });
  }
  function wfParseAllowed(raw){
    return String(raw || "").split(/[\s,]+/).map(function(x){ return x.trim(); }).filter(Boolean);
  }
  function wfValidateDecisionValues(allowed){
    if (!allowed.length) return "decision.allowed 不能为空：填 1..8 个或清空 decision";
    if (allowed.length > 8) return "decision.allowed 最多 8 个（当前 " + allowed.length + "）";
    var seen = {};
    for (var i=0;i<allowed.length;i++){
      if (!WF_DECISION_VALUE_RE.test(allowed[i])) return "decision 值不合法 " + JSON.stringify(allowed[i]) + "：须匹配 ^[a-z][a-z0-9_]{0,31}$";
      if (seen[allowed[i]]) return "decision 值重复：" + allowed[i];
      seen[allowed[i]] = true;
    }
    return "";
  }
  function wfValidateStepDecision(s, ids){
    var allowed = wfDecisionAllowedOf(s);
    var hasKey = !!(s.decision && typeof s.decision.key === "string" && s.decision.key);
    if (hasKey && s.decision.key.length > 32) return "步骤 " + s.step_id + " decision.key 长度须为 1..32";
    if (hasKey && !allowed.length) return "步骤 " + s.step_id + " 填写了 decision.key 却没有 decision.allowed";
    if (allowed.length){
      var e = wfValidateDecisionValues(allowed);
      if (e) return "步骤 " + s.step_id + " " + e;
    }
    var branches = wfBranchesOf(s);
    for (var i=0;i<branches.length;i++){
      var br = branches[i];
      var info = wfBranchWhenInfo(br);
      if (WF_BRANCH_WHEN_KEYS.indexOf(info.key) < 0) return "步骤 " + s.step_id + " 分支条件不合法：" + (info.key || "空");
      if (info.key === "decision"){
        if (!allowed.length) return "步骤 " + s.step_id + " decision 分支需要先填写 decision.allowed";
        if (allowed.indexOf(info.value) < 0) return "步骤 " + s.step_id + " 分支 decision 值 " + info.value + " 不在 allowed 内";
      } else if (typeof info.value !== "string" || info.value.length < 1 || info.value.length > 128) {
        return "步骤 " + s.step_id + " 分支 " + info.key + " 值长度须为 1..128";
      }
      if (!br.goto || (!wfIsBranchSentinel(br.goto) && !(ids && ids[br.goto]))) return "步骤 " + s.step_id + " 分支 goto 不合法：" + br.goto;
    }
    var dg = wfDefaultGotoOf(s);
    if (!wfIsBranchSentinel(dg) && ids && !ids[dg]) return "步骤 " + s.step_id + " default_goto 不合法：" + dg;
    return "";
  }
  function validateWorkflowBeforeSave(){
    var name = ((($("wfNameInput") || {}).value || "").trim());
    if (!name) return "请填写工作流名称";
    if (!wfState.steps.length) return "至少需要 1 个步骤：从左侧拖入智能体";
    var runLimit = Number((($("wfTimeLimitInput") || {}).value));
    if (!Number.isInteger(runLimit) || runLimit < 1 || runLimit > 86400) return "run time_limit_seconds 须为 1..86400（默认 600）";
    var maxIter = Number((($("wfMaxIterationsInput") || {}).value));
    if (!Number.isInteger(maxIter) || maxIter < 1 || maxIter > 10) return "max_iterations 须为 1..10（默认 3）";
    var dynEnabledEl = $("wfDynamicEnabledInput");
    if (dynEnabledEl && dynEnabledEl.checked){
      var dynChecked = (typeof document !== "undefined" && document.querySelectorAll) ? document.querySelectorAll(".wf-dynamic-action:checked").length : 0;
      if (!dynChecked) return "dynamic.enabled=true 时 allowed_actions 不能为空（请至少勾选一个允许动作）";
    }
    var dynMcEl = $("wfDynamicMaxChangesInput");
    if (dynMcEl){
      var dynMc = Number(dynMcEl.value);
      if (!Number.isInteger(dynMc) || dynMc < 1 || dynMc > 10) return "dynamic.max_changes 须为 1..10（默认 5）";
    }
    var ids = {};
    for (var i=0;i<wfState.steps.length;i++){
      var s0 = wfState.steps[i];
      if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(s0.step_id)) return "步骤 step_id 不合法：" + s0.step_id;
      if (ids[s0.step_id]) return "step_id 重复：" + s0.step_id;
      ids[s0.step_id] = true;
    }
    for (var i=0;i<wfState.steps.length;i++){
      var s = wfState.steps[i];
      if (!s.name || !String(s.name).trim()) return "步骤 " + s.step_id + " 名称不能为空";
      if (s.max_retries < 0 || s.max_retries > 3) return "步骤 " + s.step_id + " max_retries 须为 0..3";
      var decErr = wfValidateStepDecision(s, ids);
      if (decErr) return decErr;
      if (!s.budget || !(s.budget.time_limit_seconds >= 1) || s.budget.time_limit_seconds > runLimit) return "步骤 " + s.step_id + " 时限须在 1..run 时限内";
    }
    return "";
  }
  function collectWorkflowSpec(){
    var runLimit = Number((($("wfTimeLimitInput") || {}).value)) || 600;
    var maxIter = Number((($("wfMaxIterationsInput") || {}).value));
    if (!Number.isInteger(maxIter) || maxIter < 1 || maxIter > 10) maxIter = 3;
    function wfFoldDecision(out, s){
      var allowed = wfDecisionAllowedOf(s);
      var key = s.decision && s.decision.key ? String(s.decision.key) : "";
      if (allowed.length){
        if (key) out.decision = {key:key, allowed:allowed.slice()};
        else out.decision = {allowed:allowed.slice()};
      }
      if (wfBranchesOf(s).length) out.branches = wfBranchesOf(s).map(function(br){ var info = wfBranchWhenInfo(br); var when = {}; when[info.key] = info.value; return {when:when, goto:br.goto}; });
      if (s.default_goto) out.default_goto = s.default_goto;
      return out;
    }
    return {
      name: (($("wfNameInput") || {}).value || "").trim(),
      time_limit_seconds: runLimit,
      max_iterations: maxIter,
      dynamic: wfCollectDynamic(),
      steps: wfState.steps.map(function(s){
        var target = {node_id:s.target.node_id, agent_id:s.target.agent_id};
        if (s.target.required_capabilities && s.target.required_capabilities.length) target.required_capabilities = s.target.required_capabilities.slice();
        var base = {
          step_id:s.step_id, name:s.name, mode:s.mode || "dedicated", target:target,
          input:s.input, acceptance:s.acceptance.slice(),
          budget:{time_limit_seconds:Number(s.budget.time_limit_seconds)},
          permission_scope:s.permission_scope.slice(), depends_on:s.depends_on.slice(),
          join:s.join || "all", on_failure:s.on_failure || "fail",
          max_retries:Number(s.max_retries) || 0, retry_backoff_seconds:Number(s.retry_backoff_seconds) || 0
        };
        return wfFoldDecision(base, s);
      })
    };
  }
  function markWorkflowUnsaved(){
    /* Canvas edits never mutate the saved workflow (the backend has no
       update endpoint): the draft is unsaved until the next save mints a
       brand-new workflow_id. The opened badge stays as provenance. */
    wfState.workflowId = "";
    var badge = $("wfSavedBadge");
    if (badge){ badge.className = "badge badge-wait"; badge.textContent = "未保存 / 已修改"; }
  }
  function wfShortId(id){ return id && id.length > 14 ? id.slice(0, 14) + "…" : (id || ""); }
  function wfOpenedBadgeText(){ return wfState.openedWorkflowId ? ("已打开 " + wfShortId(wfState.openedWorkflowId)) : ""; }
  function wfRenderOpenedBadge(){
    var badge = $("wfOpenedBadge"); if (!badge) return;
    var text = wfOpenedBadgeText();
    badge.hidden = !text;
    badge.textContent = text;
    badge.className = "badge " + (wfState.workflowId ? "badge-live" : "badge-wait");
  }
  function wfStepStateCounts(steps){
    var counts = {};
    (steps || []).forEach(function(s){ counts[s.state || "pending"] = (counts[s.state || "pending"] || 0) + 1; });
    return Object.keys(counts).sort().map(function(k){ return k + " " + counts[k]; }).join(" · ");
  }
  function wfHistoryRunLabel(item, isCurrent){
    var at = item.created_at ? String(item.created_at).replace("T", " ").replace(/Z$/, "") : "—";
    var label = wfShortId(item.run_id) + " · " + (item.state || "pending") + " · " + at;
    var summary = wfStepStateCounts(item.steps);
    if (summary) label += " · " + summary;
    if (isCurrent) label += " · 当前";
    return label;
  }
  function wfLayoutStepsFromSpec(specSteps){
    /* Topological layering for reopened specs: layer = longest depends_on
       chain ending at the step; nodes stack vertically inside a layer
       (x = 24 + layer*252, y = 24 + indexInLayer*132) so nothing overlaps
       and every edge flows left -> right. */
    var byId = {}, layerOf = {};
    (specSteps || []).forEach(function(s){ byId[s.step_id] = s; });
    function layerFor(sid, seen){
      if (layerOf[sid] != null) return layerOf[sid];
      if (seen[sid]) return 0; /* defensive: saved specs are acyclic */
      seen[sid] = true;
      var deps = (byId[sid] && byId[sid].depends_on) || [];
      var level = 0;
      deps.forEach(function(d){ if (byId[d]) level = Math.max(level, layerFor(d, seen) + 1); });
      layerOf[sid] = level;
      return level;
    }
    var layers = {};
    (specSteps || []).forEach(function(s){
      var level = layerFor(s.step_id, {});
      (layers[level] = layers[level] || []).push(s);
    });
    var laid = [];
    Object.keys(layers).sort(function(a, b){ return Number(a) - Number(b); }).forEach(function(level){
      layers[level].forEach(function(s, idx){
        laid.push({spec:s, x:24 + Number(level) * 252, y:24 + idx * 132});
      });
    });
    return laid;
  }
  function openWorkflowOnCanvas(workflow){
    /* Load a saved workflow's spec back onto the canvas: steps become
       nodes (topologically layered, non-overlapping), depends_on become
       edges, and the property panel keeps editing the in-memory draft.
       Editing never mutates the saved workflow — the next save creates a
       new workflow (see markWorkflowUnsaved). */
    var spec = (workflow && workflow.spec) || {};
    var wid = (workflow && workflow.workflow_id) || "";
    stopWorkflowPolling();
    var laid = wfLayoutStepsFromSpec(spec.steps || []);
    wfState.steps = laid.map(function(entry){
      var s = entry.spec;
      var target = {node_id:(s.target || {}).node_id || "", agent_id:(s.target || {}).agent_id || ""};
      if (s.target && s.target.required_capabilities && s.target.required_capabilities.length) target.required_capabilities = s.target.required_capabilities.slice();
      var agent = wfAgentByKey(target.node_id + "\u0000" + target.agent_id);
      return {
        step_id:s.step_id, name:s.name || s.step_id, mode:s.mode || "dedicated",
        target:target,
        display_name:(agent && agent.display_name) || target.agent_id || "",
        input:s.input || {prompt:""},
        acceptance:(s.acceptance && s.acceptance.length) ? s.acceptance.slice() : ["returns summary"],
        budget:{time_limit_seconds:(s.budget && s.budget.time_limit_seconds) || 120},
        permission_scope:(s.permission_scope && s.permission_scope.length) ? s.permission_scope.slice() : ["tasks.create", "tasks.read"],
        depends_on:(s.depends_on || []).filter(function(d){ return !!wfStepByIdPending(d, (spec.steps || [])); }),
        decision:(s.decision && s.decision.allowed) ? (s.decision.key ? {key:s.decision.key, allowed:s.decision.allowed.slice()} : {allowed:s.decision.allowed.slice()}) : null,
        branches:(s.branches || []).map(function(br){ var info = wfBranchWhenInfo(br); var when = {}; if (info.key) when[info.key] = info.value; return {when:when, goto:br.goto}; }),
        default_goto:s.default_goto || "__end__",
        join:s.join || "all", on_failure:s.on_failure || "fail",
        max_retries:(s.max_retries != null ? s.max_retries : 0),
        retry_backoff_seconds:(s.retry_backoff_seconds != null ? s.retry_backoff_seconds : 0),
        x:entry.x, y:entry.y
      };
    });
    wfState.workflowId = wid;
    wfState.openedWorkflowId = wid;
    wfState.libSelectedId = wid;
    wfState.selectedStepId = wfState.steps.length ? wfState.steps[0].step_id : "";
    wfState.currentRunId = ""; wfState.currentRun = null;
    wfState.runIds = []; wfState.runHistory = []; wfState.runHistoryWorkflowId = "";
    wfState.runMessages = []; wfState.runMessagesRunId = ""; wfState.runMessagesLoaded = false;
    wfState.guardEvents = []; wfState.guardEventsRunId = "";
    if ($("wfNameInput")) $("wfNameInput").value = spec.name || (workflow && workflow.name) || "";
    if ($("wfTimeLimitInput")) $("wfTimeLimitInput").value = String(spec.time_limit_seconds || 600);
    if ($("wfMaxIterationsInput")) $("wfMaxIterationsInput").value = String(spec.max_iterations || 3);
    wfApplyDynamicToForm(spec.dynamic);
    var badge = $("wfSavedBadge");
    if (badge){ badge.className = "badge badge-live"; badge.textContent = "已保存 · " + wid; }
    wfRenderOpenedBadge();
    renderWorkflowCanvas(); renderWorkflowProps(); renderWorkflowRuns(); renderWorkflowLib();
    setWorkflowResult(wid ? ("已打开工作流 " + wfShortId(wid) + " 到画布（" + wfState.steps.length + " 个步骤）；修改画布后请保存，保存将创建新工作流。") : "工作流已打开到画布。");
    if (wid) loadWorkflowRunHistory(wid);
    return wid;
  }
  function wfStepByIdPending(sid, specSteps){
    for (var i=0;i<specSteps.length;i++){ if (specSteps[i].step_id === sid) return specSteps[i]; }
    return null;
  }
  function renderWorkflowLib(){
    var host = $("wfLibList"); if (!host) return;
    var toggle = $("wfLibToggleBtn");
    if (toggle){ toggle.textContent = wfState.libCollapsed ? "展开" : "收起"; toggle.setAttribute("aria-expanded", wfState.libCollapsed ? "false" : "true"); }
    host.innerHTML = "";
    if (wfState.libCollapsed) return;
    var items = wfState.libItems || [];
    if (!items.length){
      var emptyMsg = !hasAuth() ? "未登录：登录后加载已保存的工作流。" : (wfLibLoading ? "加载中：正在从控制面同步已保存工作流…" : (wfState.libLoaded ? "工作流库暂无已保存工作流：编排步骤后点「保存工作流」，保存成功后此处可重新打开。" : "尚未加载工作流库：进入工作流页或点「↻ 刷新工作流库」。"));
      host.appendChild(taskEl("p", "hint wf-lib-empty", emptyMsg));
      return;
    }
    items.forEach(function(wf){
      var row = document.createElement("div");
      row.className = "wf-lib-item" + (wf.workflow_id === wfState.openedWorkflowId || wf.workflow_id === wfState.libSelectedId ? " opened" : "");
      var texts = document.createElement("span"); texts.className = "wf-lib-texts";
      var name = document.createElement("strong"); name.textContent = wf.name || "未命名工作流";
      var meta = document.createElement("span"); meta.className = "wf-lib-meta";
      meta.textContent = wfShortId(wf.workflow_id) + " · " + (wf.created_at ? String(wf.created_at).replace("T", " ").replace(/Z$/, "") : "创建时间未知") + " · " + ((wf.spec && wf.spec.steps && wf.spec.steps.length) || 0) + " 步骤";
      texts.appendChild(name); texts.appendChild(meta);
      var openBtn = document.createElement("button");
      openBtn.type = "button"; openBtn.className = "wf-lib-open"; openBtn.textContent = "打开";
      openBtn.setAttribute("aria-label", "打开工作流 " + (wf.name || wf.workflow_id));
      openBtn.addEventListener("click", function(){ openWorkflowOnCanvas(wf); });
      row.appendChild(texts); row.appendChild(openBtn);
      host.appendChild(row);
    });
  }
  function loadWorkflowLibrary(){
    /* Saved workflows come from the control plane (GET /v1/workflows),
       never from session memory: after a page refresh the library is
       reloaded from the backend. */
    if (!hasAuth() || state.source !== "live"){ wfState.libItems = []; wfState.libLoaded = false; renderWorkflowLib(); return Promise.resolve(null); }
    if (wfLibLoading) return Promise.resolve(null);
    wfLibLoading = true;
    var seq = ++wfLibLoadSeq;
    renderWorkflowLib();
    return apiCall("GET", "/v1/workflows").then(function(resp){
      if (seq !== wfLibLoadSeq) return resp;
      wfState.libItems = (resp && resp.items) || [];
      wfState.libLoaded = true;
      renderWorkflowLib();
      return resp;
    }).catch(function(err){
      if (seq !== wfLibLoadSeq) return null;
      wfState.libLoaded = false;
      renderWorkflowLib();
      setWorkflowResult("工作流库加载失败：" + errText(err) + "（请登录后重试）");
      return null;
    }).finally(function(){ if (seq === wfLibLoadSeq) wfLibLoading = false; });
  }
  function loadWorkflowRunHistory(workflowId){
    /* Per-workflow run history from the backend (GET /v1/workflow-runs):
       survives page refresh and never depends on session memory. The
       returned summaries carry no prompt bodies. */
    var wid = workflowId || wfState.workflowId || wfState.openedWorkflowId || "";
    if (!wid){ wfState.runHistory = []; wfState.runHistoryWorkflowId = ""; renderWorkflowRuns(); return Promise.resolve(null); }
    if (!hasAuth() || state.source !== "live"){ return Promise.resolve(null); }
    if (wfRunHistoryLoading) return Promise.resolve(null);
    wfRunHistoryLoading = true;
    var seq = ++wfRunHistorySeq;
    return apiCall("GET", "/v1/workflow-runs?workflow_id=" + encodeURIComponent(wid) + "&limit=50").then(function(resp){
      if (seq !== wfRunHistorySeq) return resp;
      wfState.runHistory = (resp && resp.items) || [];
      wfState.runHistoryWorkflowId = wid;
      wfState.runIds = wfState.runHistory.map(function(r){ return r.run_id; }).filter(Boolean);
      if (!wfState.currentRunId && wfState.runIds.length){
        wfState.currentRunId = wfState.runIds[0];
        wfState.currentRun = wfState.runHistory[0];
      }
      renderWorkflowRuns();
      return resp;
    }).catch(function(err){
      if (seq !== wfRunHistorySeq) return null;
      wfState.runHistory = [];
      renderWorkflowRuns();
      return null;
    }).finally(function(){ if (seq === wfRunHistorySeq) wfRunHistoryLoading = false; });
  }
  var WF_MSG_KINDS = {chat:true, proposal:true, reply:true};
  var WF_MSG_STATES = {queued:true, delivered:true, acked:true, failed:true, expired:true};
  var wfMsgLoadSeq = 0, wfMsgInFlight = false;
  var wfGuardLoadSeq = 0, wfGuardInFlight = false;
  var wfQuarLoadSeq = 0, wfQuarInFlight = false;
  function wfMsgActionOf(item){
    var p = (item && item.payload) || {};
    return p.action || "";
  }
  function wfMsgRouteText(item){
    var from = ((item.from_step_id || "?") + " · " + (item.from_agent_id || "?"));
    var to = ((item.to_step_id || "?") + " · " + (item.to_agent_id || "?"));
    return from + " \u2192 " + to;
  }
  function wfIsActiveRunState(stateName){ return stateName === "running" || stateName === "pending" || stateName === "paused"; }
  function loadWorkflowRunMessages(runId){
    var rid = runId || wfState.currentRunId || "";
    var host = $("wfRunMessages");
    if (!rid){ wfState.runMessages = []; wfState.runMessagesRunId = ""; wfState.runMessagesLoaded = false; renderWorkflowRunMessages(); return Promise.resolve(null); }
    if (!hasAuth() || state.source !== "live"){ return Promise.resolve(null); }
    if (wfMsgInFlight) return Promise.resolve(null);
    wfMsgInFlight = true;
    var seq = ++wfMsgLoadSeq;
    return apiCall("GET", "/v1/workflow-runs/" + encodeURIComponent(rid) + "/messages").then(function(resp){
      if (seq !== wfMsgLoadSeq || wfState.currentRunId !== rid) return resp;
      wfState.runMessages = (resp && resp.items) || [];
      wfState.runMessagesRunId = rid;
      wfState.runMessagesLoaded = true;
      renderWorkflowRunMessages();
      return resp;
    }).catch(function(err){
      if (seq !== wfMsgLoadSeq) return null;
      wfState.runMessages = [];
      wfState.runMessagesLoaded = true;
      renderWorkflowRunMessages();
      if (host) host.appendChild(taskEl("p", "audit-degraded wf-msg-load-error", "智能体消息加载失败：" + errText(err)));
      return null;
    }).finally(function(){ if (seq === wfMsgLoadSeq) wfMsgInFlight = false; });
  }
  function decideWorkflowProposal(runId, proposalId, approve){
    var rid = runId || wfState.currentRunId || "";
    if (!rid || !proposalId){ toast("缺少 run_id / proposal_id，无法审批"); return Promise.resolve(null); }
    var path = "/v1/workflow-runs/" + encodeURIComponent(rid) + "/changes/" + encodeURIComponent(proposalId) + (approve ? "/approve" : "/reject");
    return apiCall("POST", path, {}).then(function(resp){
      toast(approve ? "已批准重派变更" : "已拒绝变更");
      renderWorkflowRuns();
      loadWorkflowRunMessages(rid);
      loadWorkflowGuardEvents(rid);
      pollWorkflowRun(true);
      return resp;
    }).catch(function(err){ toast((approve ? "批准失败：" : "拒绝失败：") + errText(err)); return null; });
  }
  function renderWorkflowRunMessages(){
    var host = $("wfRunMessages");
    if (!host) return;
    host.innerHTML = "";
    var rid = wfState.currentRunId || wfState.runMessagesRunId || "";
    if (!rid){
      host.appendChild(taskEl("p", "hint wf-msg-empty", "尚未选择运行：运行后此处显示智能体消息（每条含 from / to、kind、state）。"));
      return;
    }
    if (wfState.runMessagesRunId !== rid){
      host.appendChild(taskEl("p", "hint wf-msg-empty", "智能体消息加载中…（切换 run 后从后端重新加载）"));
      return;
    }
    var items = wfState.runMessages || [];
    if (!items.length){
      host.appendChild(taskEl("p", "hint wf-msg-empty", "暂无智能体消息：该 run 尚未产生步骤间消息（刷新页面后仍从后端加载）。"));
      return;
    }
    items.forEach(function(item){
      var row = document.createElement("div");
      row.className = "wf-msg-row";
      row.dataset.msgState = item.state || "queued";
      var head = document.createElement("div"); head.className = "wf-msg-head";
      var route = taskEl("span", "wf-msg-route", wfMsgRouteText(item));
      head.appendChild(route);
      var kind = taskEl("span", "wf-msg-kind", item.kind || "chat");
      head.appendChild(kind);
      var st = taskEl("span", "wf-msg-state", item.state || "queued");
      st.dataset.msgState = item.state || "queued";
      head.appendChild(st);
      row.appendChild(head);
      if (item.body){
        var body = taskEl("div", "wf-msg-body", String(item.body));
        body.textContent = String(item.body);
        row.appendChild(body);
      }
      var metaText = "attempts: " + (item.attempts != null ? item.attempts : 0) + " · 创建 " + (item.created_at || "—");
      if (item.to_node_id || item.from_node_id) metaText += " · node " + (item.from_node_id || "?") + " \u2192 " + (item.to_node_id || (item.payload && item.payload.to_node_id) || "?");
      row.appendChild(taskEl("div", "wf-msg-meta", metaText));
      if (item.error){
        var errVal = typeof item.error === "string" ? item.error : ((item.error.message || item.error.code) || JSON.stringify(item.error));
        row.appendChild(taskEl("div", "wf-msg-error", "error：" + errVal));
      }
      var isProposal = item.kind === "proposal" || !!item.proposal_id;
      if (isProposal){
        var action = wfMsgActionOf(item);
        var pstate = item.proposal_state != null ? item.proposal_state : "—";
        var ptext = "proposal：action=" + (action || "request_reassign") + " · proposal_state=" + pstate;
        if (item.proposal_reason) ptext += " · reason=" + item.proposal_reason;
        if (item.reassign_target) ptext += " · reassign_target=" + item.reassign_target;
        if (item.proposal_id) ptext += " · proposal_id=" + item.proposal_id;
        row.appendChild(taskEl("div", "wf-msg-proposal", ptext));
        if (item.proposal_state === "pending_approval" && item.proposal_id){
          var acts = document.createElement("div"); acts.className = "wf-msg-actions";
          var approveBtn = document.createElement("button");
          approveBtn.type = "button"; approveBtn.className = "btn btn-primary btn-compact wf-msg-approve";
          approveBtn.textContent = "批准重派";
          approveBtn.setAttribute("aria-label", "批准重派变更 " + item.proposal_id);
          approveBtn.addEventListener("click", function(){ decideWorkflowProposal(rid, item.proposal_id, true); });
          var rejectBtn = document.createElement("button");
          rejectBtn.type = "button"; rejectBtn.className = "btn btn-ghost btn-compact wf-msg-reject";
          rejectBtn.textContent = "拒绝";
          rejectBtn.setAttribute("aria-label", "拒绝变更 " + item.proposal_id);
          rejectBtn.addEventListener("click", function(){ decideWorkflowProposal(rid, item.proposal_id, false); });
          acts.appendChild(approveBtn); acts.appendChild(rejectBtn);
          row.appendChild(acts);
        }
      }
      host.appendChild(row);
    });
  }
  function loadWorkflowGuardEvents(runId){
    var rid = runId || wfState.currentRunId || "";
    if (!rid){ wfState.guardEvents = []; wfState.guardEventsRunId = ""; renderWorkflowGuard(); return Promise.resolve(null); }
    if (!hasAuth() || state.source !== "live"){ return Promise.resolve(null); }
    if (wfGuardInFlight) return Promise.resolve(null);
    wfGuardInFlight = true;
    var seq = ++wfGuardLoadSeq;
    return apiCall("GET", "/v1/guard/events?run_id=" + encodeURIComponent(rid) + "&limit=50").then(function(resp){
      if (seq !== wfGuardLoadSeq || wfState.currentRunId !== rid) return resp;
      wfState.guardEvents = (resp && resp.items) || [];
      wfState.guardEventsRunId = rid;
      renderWorkflowGuard();
      return resp;
    }).catch(function(err){
      if (seq !== wfGuardLoadSeq) return null;
      wfState.guardEvents = [];
      wfState.guardEventsRunId = rid;
      renderWorkflowGuard();
      return null;
    }).finally(function(){ if (seq === wfGuardLoadSeq) wfGuardInFlight = false; });
  }
  function loadWorkflowQuarantine(){
    if (!hasAuth() || state.source !== "live"){ wfState.quarantineItems = []; wfState.quarantineLoaded = false; renderWorkflowQuarantine(); return Promise.resolve(null); }
    if (wfQuarInFlight) return Promise.resolve(null);
    wfQuarInFlight = true;
    var seq = ++wfQuarLoadSeq;
    return apiCall("GET", "/v1/guard/quarantine").then(function(resp){
      if (seq !== wfQuarLoadSeq) return resp;
      wfState.quarantineItems = (resp && resp.items) || [];
      wfState.quarantineLoaded = true;
      renderWorkflowQuarantine();
      return resp;
    }).catch(function(err){
      if (seq !== wfQuarLoadSeq) return null;
      wfState.quarantineLoaded = true;
      renderWorkflowQuarantine();
      return null;
    }).finally(function(){ if (seq === wfQuarLoadSeq) wfQuarInFlight = false; });
  }
  function resumePausedWorkflowRun(){
    var rid = wfState.currentRunId || "";
    if (!rid){ toast("没有可恢复的运行"); return Promise.resolve(null); }
    return apiCall("POST", "/v1/workflow-runs/" + encodeURIComponent(rid) + "/resume", {}).then(function(run){
      wfState.currentRun = run;
      toast("运行已恢复：" + (run.state || "running"));
      renderWorkflowRuns();
      loadWorkflowRunMessages(rid);
      loadWorkflowGuardEvents(rid);
      pollWorkflowRun(true);
      return run;
    }).catch(function(err){ toast("恢复运行失败：" + errText(err)); return null; });
  }
  function releaseGuardQuarantine(kind, targetId){
    if (!targetId){ toast("缺少隔离目标，无法解除"); return Promise.resolve(null); }
    var base = kind === "node" ? "/v1/nodes/" : "/v1/agents/";
    return apiCall("POST", base + encodeURIComponent(targetId) + "/release", {}).then(function(resp){
      toast("已解除隔离：" + (resp && resp.target_id ? resp.target_id : targetId));
      loadWorkflowQuarantine();
      loadWorkflowGuardEvents();
      return resp;
    }).catch(function(err){ toast("解除隔离失败：" + errText(err)); return null; });
  }
  function renderWorkflowGuard(){
    var banner = $("wfPausedBanner");
    var run = wfState.currentRun;
    if (banner){
      var paused = !!run && run.state === "paused";
      banner.hidden = !paused;
      if (paused){
        var txt = $("wfPausedText");
        if (txt) txt.textContent = "该 run 已暂停（paused）：守门已熔断冻结，恢复运行前请先处理隔离与失败原因。" + (run.guard_events ? "（guard_events=" + run.guard_events + "）" : "");
      }
    }
    var host = $("wfGuardEvents");
    if (!host) return;
    host.innerHTML = "";
    var rid = wfState.currentRunId || wfState.guardEventsRunId || "";
    if (!rid){
      host.appendChild(taskEl("p", "hint wf-guard-empty", "尚未选择运行：运行后此处显示守门事件（级别 / 规则 / 动作 / 时间）。"));
      return;
    }
    var items = wfState.guardEvents || [];
    if (!items.length){
      host.appendChild(taskEl("p", "hint wf-guard-empty", "暂无守门事件：该 run 未触发守门规则。"));
      return;
    }
    items.forEach(function(ev){
      var row = document.createElement("div"); row.className = "wf-guard-row";
      var lvl = taskEl("span", "wf-guard-level", ev.level || "L?");
      lvl.textContent = ev.level || "L?";
      lvl.dataset.guardLevel = ev.level || "";
      row.appendChild(lvl);
      row.appendChild(taskEl("span", "wf-guard-rule", ev.rule || "—"));
      row.appendChild(taskEl("span", "wf-guard-action", ev.action || "—"));
      var detail = "";
      if (ev.detail && typeof ev.detail === "object"){ try { detail = JSON.stringify(ev.detail); } catch(e){ detail = ""; } }
      else if (ev.detail) detail = String(ev.detail);
      if (detail) row.appendChild(taskEl("span", "wf-guard-detail", detail));
      if (ev.step_id || ev.agent_id || ev.node_id || ev.message_id){
        row.appendChild(taskEl("span", "wf-guard-target", [ev.step_id, ev.agent_id, ev.node_id, ev.message_id].filter(Boolean).join(" · ")));
      }
      row.appendChild(taskEl("span", "wf-guard-time", ev.created_at || "—"));
      host.appendChild(row);
    });
  }
  function renderWorkflowQuarantine(){
    var host = $("wfGuardQuarantine");
    if (!host) return;
    host.innerHTML = "";
    if (!hasAuth() || state.source !== "live"){
      host.appendChild(taskEl("p", "hint wf-quar-empty", "未登录：登录后加载隔离名单（GET /v1/guard/quarantine）。"));
      return;
    }
    var active = (wfState.quarantineItems || []).filter(function(q){ return q && q.active; });
    if (!active.length){
      host.appendChild(taskEl("p", "hint wf-quar-empty", wfState.quarantineLoaded ? "当前无隔离项：守门未隔离任何节点或智能体。" : "隔离名单加载中…"));
      return;
    }
    active.forEach(function(q){
      var row = document.createElement("div"); row.className = "wf-quar-row";
      row.appendChild(taskEl("span", "wf-quar-kind", q.kind || "?"));
      row.appendChild(taskEl("strong", "wf-quar-target", q.target_id || "?"));
      row.appendChild(taskEl("span", "wf-quar-reason", q.reason || "—"));
      row.appendChild(taskEl("span", "wf-quar-time", q.created_at || "—"));
      var rel = document.createElement("button");
      rel.type = "button"; rel.className = "btn btn-ghost btn-compact wf-quar-release";
      rel.textContent = "解除";
      rel.setAttribute("aria-label", "解除隔离 " + (q.target_id || ""));
      rel.addEventListener("click", function(){ releaseGuardQuarantine(q.kind, q.target_id); });
      row.appendChild(rel);
      host.appendChild(row);
    });
  }
  function renderWorkflowDetailExtras(){
    renderWorkflowRunMessages();
    renderWorkflowGuard();
    renderWorkflowQuarantine();
  }
  function setWorkflowResult(msg){ var el = $("wfResult"); if (el) el.textContent = msg || ""; }
  function saveWorkflow(){
    if (!hasAuth() || state.source !== "live"){ toast("未登录/演示模式：禁止调用真实写接口"); return Promise.resolve(null); }
    var errMsg = validateWorkflowBeforeSave();
    if (errMsg){ setWorkflowResult(errMsg); toast(errMsg); return Promise.resolve(null); }
    setWorkflowResult("正在保存工作流到上海云控制面…");
    return apiCall("POST", "/v1/workflows", collectWorkflowSpec()).then(function(wf){
      wfState.workflowId = wf.workflow_id || "";
      wfState.openedWorkflowId = wfState.workflowId;
      wfState.libSelectedId = wfState.workflowId;
      var badge = $("wfSavedBadge");
      if (badge){ badge.className = "badge badge-live"; badge.textContent = "已保存 · " + wfState.workflowId; }
      wfRenderOpenedBadge();
      setWorkflowResult("工作流已保存：" + wfState.workflowId + "（version " + (wf.version || "?") + "）");
      toast("工作流已保存");
      /* Saved workflows land in the library immediately and become the
         opened/selected one; its (empty) run history loads from the
         backend so the panel below reflects only this workflow. */
      wfState.runHistory = []; wfState.runHistoryWorkflowId = "";
      wfState.runIds = []; wfState.currentRunId = ""; wfState.currentRun = null;
      wfState.runMessages = []; wfState.runMessagesRunId = ""; wfState.runMessagesLoaded = false;
      wfState.guardEvents = []; wfState.guardEventsRunId = "";
      renderWorkflowRuns();
      loadWorkflowLibrary().then(function(){ loadWorkflowRunHistory(wfState.workflowId); });
      return wf;
    }).catch(function(err){
      setWorkflowResult("保存失败：" + errText(err) + "（环、模板或预算越界由后端返回 400）");
      toast("保存失败：" + errText(err));
      return null;
    });
  }
  function wfIdempotencyKey(prefix){
    return prefix + "-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 12);
  }
  function parseWorkflowRunInput(){
    var raw = ((($("wfRunInput") || {}).value || "{}").trim()) || "{}";
    var parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("运行输入必须是 JSON 对象");
    return parsed;
  }
  function runWorkflow(){
    if (!hasAuth() || state.source !== "live"){ toast("未登录/演示模式：禁止调用真实写接口"); return Promise.resolve(null); }
    var input;
    try { input = parseWorkflowRunInput(); }
    catch(e){ setWorkflowResult("运行输入解析失败：" + e.message); toast("运行输入解析失败"); return Promise.resolve(null); }
    var start = function(wfId){
      setWorkflowResult("正在创建 workflow run…");
      return apiCall("POST", "/v1/workflows/" + encodeURIComponent(wfId) + "/runs", {idempotency_key:wfIdempotencyKey("wfrun"), input:input}).then(function(run){
        wfState.currentRunId = run.run_id || "";
        wfState.currentRun = run;
        wfState.runMessages = []; wfState.runMessagesRunId = ""; wfState.runMessagesLoaded = false;
        wfState.guardEvents = []; wfState.guardEventsRunId = "";
        if (run.run_id && wfState.runIds.indexOf(run.run_id) < 0) wfState.runIds.unshift(run.run_id);
        /* Keep history scoped to the workflow being run; the new run's
           summary is prepended locally, then refreshed from the backend. */
        if (wfState.runHistoryWorkflowId && wfState.runHistoryWorkflowId !== wfId){
          wfState.runHistory = []; wfState.runHistoryWorkflowId = ""; wfState.runIds = [];
          if (run.run_id) wfState.runIds.push(run.run_id);
        }
        wfState.openedWorkflowId = wfState.openedWorkflowId || wfId;
        wfState.workflowId = wfId;
        wfRenderOpenedBadge();
        renderWorkflowRuns();
        setWorkflowResult("运行已创建：" + run.run_id + "（" + (run.state || "pending") + "）");
        loadWorkflowRunMessages(run.run_id); loadWorkflowGuardEvents(run.run_id); loadWorkflowQuarantine();
        pollWorkflowRun(true);
        loadWorkflowRunHistory(wfId);
        return run;
      }).catch(function(err){ setWorkflowResult("运行创建失败：" + errText(err)); toast("运行创建失败：" + errText(err)); return null; });
    };
    if (wfState.workflowId) return start(wfState.workflowId);
    return saveWorkflow().then(function(wf){ return wf ? start(wf.workflow_id) : null; });
  }
  function cancelCurrentWorkflowRun(){
    var runId = wfState.currentRunId;
    if (!runId){ toast("没有当前运行可取消"); return; }
    apiCall("POST", "/v1/workflow-runs/" + encodeURIComponent(runId) + "/cancel", {}).then(function(run){
      wfState.currentRun = run;
      renderWorkflowRuns();
      toast("取消已受理：" + (run.state || "cancelling"));
      pollWorkflowRun(true);
    }).catch(function(err){ toast("取消运行失败：" + errText(err)); });
  }
  function stopWorkflowPolling(){
    if (wfPollTimer !== null){ clearTimeout(wfPollTimer); wfPollTimer = null; }
    wfPollGen++;
    wfPollInFlight = false;
  }
  function wfIsTerminalRun(stateName){ return !!WF_RUN_TERMINAL[stateName]; }
  function scheduleWorkflowPoll(gen){
    if (wfPollTimer !== null){ clearTimeout(wfPollTimer); wfPollTimer = null; }
    if (document.hidden || !hasAuth() || !$("tab-workflows") || $("tab-workflows").classList.contains("hidden")) return;
    if (!wfState.currentRunId || wfIsTerminalRun(wfState.currentRun && wfState.currentRun.state)) return;
    wfPollTimer = setTimeout(function(){ pollWorkflowRun(false, gen); }, 3000);
  }
  function pollWorkflowRun(immediate, gen){
    var runId = wfState.currentRunId;
    if (!runId || document.hidden || !hasAuth()) return Promise.resolve(null);
    if (gen === undefined) gen = wfPollGen;
    if (wfPollInFlight) return Promise.resolve(null);
    var doFetch = function(){
      wfPollInFlight = true;
      return apiCall("GET", "/v1/workflow-runs/" + encodeURIComponent(runId)).then(function(run){
        wfPollInFlight = false;
        if (gen !== wfPollGen || wfState.currentRunId !== runId) return run;
        wfState.currentRun = run;
        renderWorkflowRuns();
        if (wfIsActiveRunState(run.state)){ loadWorkflowRunMessages(runId); loadWorkflowGuardEvents(runId); loadWorkflowQuarantine(); }
        if (!wfIsTerminalRun(run.state)) scheduleWorkflowPoll(gen);
        else { var hint = $("wfRunHint"); if (hint) hint.textContent = "运行已终态（" + run.state + "）：自动轮询已停止，可点「取消当前运行」外操作或重新运行。"; loadWorkflowRunMessages(runId); loadWorkflowGuardEvents(runId); }
        return run;
      }).catch(function(err){
        wfPollInFlight = false;
        if (gen === wfPollGen && wfState.currentRunId === runId) scheduleWorkflowPoll(gen);
        return null;
      });
    };
    if (immediate) return doFetch();
    return doFetch();
  }
  document.addEventListener("visibilitychange", function(){
    if (document.hidden){ stopWorkflowTimerOnly(); return; }
    if ($("tab-workflows") && !$("tab-workflows").classList.contains("hidden")){
      pollWorkflowRun(true);
      if ((wfState.workflowId || wfState.openedWorkflowId) && !wfRunHistoryLoading) loadWorkflowRunHistory(wfState.workflowId || wfState.openedWorkflowId);
    }
  });
  function stopWorkflowTimerOnly(){
    if (wfPollTimer !== null){ clearTimeout(wfPollTimer); wfPollTimer = null; }
  }
  function wfRunStatePill(stateName){
    var map = {pending:"badge-wait", running:"badge-wait", cancelling:"badge-wait", succeeded:"badge-live", failed:"badge-secret", cancelled:"badge-wait"};
    return map[stateName] || "badge-wait";
  }
  function openWorkflowTask(taskId){
    /* Reuse the existing task view: populate both inputs, switch tab, query. */
    if (!taskId) return;
    $("taskIdInput").value = taskId;
    $("auditTaskIdInput").value = taskId;
    switchToTab("tasks");
    queryTaskProgress(taskId);
  }
  function openWorkflowTaskAudit(taskId){
    if (!taskId) return;
    $("taskIdInput").value = taskId;
    $("auditTaskIdInput").value = taskId;
    switchToTab("audit");
    queryAudit(taskId);
  }
  function renderWorkflowRuns(){
    var list = $("wfRunList"), detail = $("wfRunDetail");
    if (list){
      list.innerHTML = "";
      var history = wfState.runHistoryWorkflowId ? (wfState.runHistory || []) : [];
      var scopedId = wfState.runHistoryWorkflowId || wfState.workflowId || wfState.openedWorkflowId || "";
      if (history.length){
        var meta = document.createElement("p"); meta.className = "hint wf-run-empty";
        meta.textContent = "该工作流历次运行（" + wfShortId(scopedId) + "，共 " + history.length + " 条，最新在前；点击查看时间线）：";
        list.appendChild(meta);
        history.forEach(function(item){
          var chip = document.createElement("button");
          chip.type = "button";
          chip.className = "wf-run-chip wf-run-history-chip" + (item.run_id === wfState.currentRunId ? " active" : "");
          chip.textContent = wfHistoryRunLabel(item, item.run_id === wfState.currentRunId && wfState.currentRun && wfState.currentRun.run_id === item.run_id);
          chip.title = item.run_id;
          chip.addEventListener("click", function(){
            wfState.currentRunId = item.run_id;
            wfState.currentRun = item;
            wfState.runMessages = []; wfState.runMessagesRunId = ""; wfState.runMessagesLoaded = false;
            wfState.guardEvents = []; wfState.guardEventsRunId = "";
            stopWorkflowPolling();
            renderWorkflowRuns();
            loadWorkflowRunMessages(item.run_id);
            loadWorkflowGuardEvents(item.run_id);
            loadWorkflowQuarantine();
            pollWorkflowRun(true);
          });
          list.appendChild(chip);
        });
      } else if (scopedId){
        list.appendChild(taskEl("p", "hint wf-run-empty", "该工作流暂无运行记录：点「运行」创建第一条 run 后，此处将显示历次运行（刷新页面后仍可回看）。"));
      } else if (!wfState.runIds.length){
        list.appendChild(taskEl("p", "hint wf-run-empty", "保存、打开工作流或运行后，此处显示该工作流的历次运行（来自后端记录）。"));
      }
      /* Session chips remain as a fallback for a just-created run the
         history fetch has not confirmed yet (successor to the old
         session-only list). */
      var shown = {};
      history.forEach(function(item){ shown[item.run_id] = true; });
      wfState.runIds.forEach(function(runId){
        if (shown[runId]) return;
        var chip = document.createElement("button");
        chip.type = "button";
        chip.className = "wf-run-chip" + (runId === wfState.currentRunId ? " active" : "");
        var label = runId;
        if (runId === wfState.currentRunId && wfState.currentRun) label += " · " + (wfState.currentRun.state || "");
        chip.textContent = label;
        chip.addEventListener("click", function(){
          wfState.currentRunId = runId;
          stopWorkflowPolling();
          pollWorkflowRun(true);
        });
        list.appendChild(chip);
      });
    }
    var cancelBtn = $("wfCancelRunBtn");
    if (cancelBtn) cancelBtn.disabled = !wfState.currentRunId || wfIsTerminalRun(wfState.currentRun && wfState.currentRun.state);
    renderWorkflowGuard();
    if (!detail) { renderWorkflowRunMessages(); return; }
    detail.innerHTML = "";
    var run = wfState.currentRun;
    if (!run){
      detail.appendChild(taskEl("p", "hint", "运行后此处显示 run 状态与每个 step 的状态时间线（含 task_id / result_ref）。"));
      renderWorkflowRunMessages();
      return;
    }
    var head = document.createElement("div"); head.className = "wf-run-head";
    var badge = document.createElement("span"); badge.className = "badge " + wfRunStatePill(run.state); badge.textContent = run.state || "未知"; head.appendChild(badge);
    head.appendChild(taskEl("span", "task-meta-inline", run.run_id + " · workflow " + run.workflow_id + " · v" + (run.workflow_version || "?")));
    if (run.iterations > 0){
      var iterBadge = document.createElement("span"); iterBadge.className = "badge badge-wait wf-run-iterations";
      iterBadge.textContent = "iterations: " + run.iterations; head.appendChild(iterBadge);
    }
    if (run.guard_events) {
      var guardBadge = document.createElement("span"); guardBadge.className = "badge badge-wait wf-run-guard-count";
      guardBadge.textContent = "guard_events: " + run.guard_events; head.appendChild(guardBadge);
    }
    if (run.messages) {
      var msgCountBadge = document.createElement("span"); msgCountBadge.className = "badge badge-wait wf-run-msg-count";
      msgCountBadge.textContent = "messages: " + run.messages; head.appendChild(msgCountBadge);
    }
    detail.appendChild(head);
    if (run.error) detail.appendChild(taskEl("div", "audit-degraded", "run error：" + (run.error.code || "") + " " + (run.error.message || "")));
    (run.steps || []).forEach(function(s){
      var row = document.createElement("div"); row.className = "wf-step-row";
      var dot = document.createElement("span"); dot.className = "wf-step-dot"; dot.dataset.state = s.state || "pending"; row.appendChild(dot);
      var main = document.createElement("div");
      var title = document.createElement("div"); title.className = "wf-step-main";
      title.textContent = s.step_id + " · attempt " + (s.attempt != null ? s.attempt : 0) + " · " + (s.state || "pending");
      main.appendChild(title);
      var meta = document.createElement("div"); meta.className = "wf-step-meta";
      meta.textContent = "更新 " + (s.updated_at || "—");
      main.appendChild(meta);
      if (s.task_id){
        meta.appendChild(document.createTextNode(" · task "));
        var taskBtn = document.createElement("button"); taskBtn.type = "button"; taskBtn.className = "wf-task-link"; taskBtn.textContent = s.task_id;
        taskBtn.addEventListener("click", function(){ openWorkflowTask(s.task_id); });
        meta.appendChild(taskBtn);
        meta.appendChild(document.createTextNode(" · "));
        var auditBtn = document.createElement("button"); auditBtn.type = "button"; auditBtn.className = "wf-task-link"; auditBtn.textContent = "审计";
        auditBtn.addEventListener("click", function(){ openWorkflowTaskAudit(s.task_id); });
        meta.appendChild(auditBtn);
      }
      if (s.result_ref){
        var rr = document.createElement("div"); rr.className = "wf-step-meta"; rr.textContent = "result_ref：" + s.result_ref; main.appendChild(rr);
      }
      if (s.summary){
        var sm = document.createElement("div"); sm.className = "wf-step-meta"; sm.textContent = "summary：" + s.summary; main.appendChild(sm);
      }
      if (s.decision){
        var dc = document.createElement("div"); dc.className = "wf-step-decision"; dc.textContent = "decision：" + s.decision; main.appendChild(dc);
      }
      if (s.skip_reason){
        var sk = document.createElement("div"); sk.className = "wf-step-skip";
        sk.textContent = s.skip_reason === "branch_not_taken" ? "跳过原因：分支未选中（branch_not_taken）" : ("跳过原因：" + wfSkipReasonLabel(s.skip_reason) + "（" + s.skip_reason + "）");
        main.appendChild(sk);
      }
      if (s.visits > 0){
        var vs = document.createElement("div"); vs.className = "wf-step-meta"; vs.textContent = "visits：" + s.visits; main.appendChild(vs);
      }
      row.appendChild(main);
      detail.appendChild(row);
    });
  }
  function selectWorkflowStep(stepId){
    wfState.selectedStepId = stepId || "";
    renderWorkflowCanvas();
    renderWorkflowProps();
  }
  function renderWorkflowProps(){
    var form = $("wfPropsForm"), empty = $("wfPropsEmpty");
    var step = wfStepById(wfState.selectedStepId);
    if (!form) return;
    form.hidden = !step;
    if (empty) empty.textContent = step ? step.step_id : "未选中步骤";
    if (!step) return;
    $("wfStepIdInput").value = step.step_id;
    $("wfStepNameInput").value = step.name || "";
    $("wfStepTargetInput").value = (step.display_name || step.target.agent_id) + " · " + step.target.node_id + " / " + step.target.agent_id;
    $("wfStepModeInput").value = step.mode || "dedicated";
    $("wfStepPromptInput").value = (step.input && step.input.prompt) || "";
    $("wfStepAcceptanceInput").value = (step.acceptance || []).join("\n");
    $("wfStepTimeLimitInput").value = step.budget ? step.budget.time_limit_seconds : 120;
    $("wfStepJoinInput").value = step.join || "all";
    $("wfStepOnFailureInput").value = step.on_failure || "fail";
    $("wfStepRetriesInput").value = step.max_retries != null ? step.max_retries : 0;
    var keyEl = $("wfStepDecisionKeyInput"); if (keyEl) keyEl.value = (step.decision && step.decision.key) || "";
    var allowedEl = $("wfStepDecisionAllowedInput"); if (allowedEl) allowedEl.value = wfDecisionAllowedOf(step).join(", ");
    var dgEl = $("wfStepDefaultGotoInput");
    if (dgEl){
      dgEl.innerHTML = "";
      wfGotoOptions(wfDefaultGotoOf(step)).forEach(function(o){
        var opt = document.createElement("option"); opt.value = o.value; opt.textContent = o.label; dgEl.appendChild(opt);
      });
      dgEl.value = wfDefaultGotoOf(step);
    }
    renderWorkflowBranches();
    wfUpdateDecisionHint();
  }
  function wfUpdateDecisionHint(){
    var hint = $("wfStepDecisionHint");
    var step = wfStepById(wfState.selectedStepId);
    if (!hint || !step) return;
    var allowed = wfParseAllowed((($("wfStepDecisionAllowedInput") || {}).value || ""));
    var err = allowed.length ? wfValidateDecisionValues(allowed) : "";
    hint.textContent = err ? ("decision.allowed 不合法：" + err) : "decision.allowed：1..8 个，每个须匹配 ^[a-z][a-z0-9_]{0,31}$，逗号/空格分隔。条件 decision 只能选 allowed 内值。";
    hint.className = "hint" + (err ? " invalid" : "");
  }
  function renderWorkflowBranches(){
    var host = $("wfBranchesList"); if (!host) return;
    host.innerHTML = "";
    var step = wfStepById(wfState.selectedStepId);
    if (!step) return;
    var allowed = wfParseAllowed((($("wfStepDecisionAllowedInput") || {}).value || ""));
    if (!allowed.length) allowed = wfDecisionAllowedOf(step);
    wfBranchesOf(step).forEach(function(br, idx){
      var info = wfBranchWhenInfo(br);
      var row = document.createElement("div"); row.className = "wf-branch-row"; row.dataset.branchIndex = String(idx);
      var l1 = document.createElement("label"); l1.textContent = "条件";
      var sel = document.createElement("select"); sel.className = "wf-branch-when-key"; sel.setAttribute("aria-label", "分支条件");
      WF_BRANCH_WHEN_KEYS.forEach(function(k){
        var o = document.createElement("option"); o.value = k; o.textContent = k; sel.appendChild(o);
      });
      sel.value = WF_BRANCH_WHEN_KEYS.indexOf(info.key) >= 0 ? info.key : "decision";
      l1.appendChild(sel); row.appendChild(l1);
      var l2 = document.createElement("label"); l2.textContent = "值";
      if (sel.value === "decision" && allowed.length){
        var vsel = document.createElement("select"); vsel.className = "wf-branch-when-value"; vsel.setAttribute("aria-label", "分支条件值");
        allowed.forEach(function(v){ var o = document.createElement("option"); o.value = v; o.textContent = v; vsel.appendChild(o); });
        if (allowed.indexOf(info.value) >= 0) vsel.value = info.value;
        l2.appendChild(vsel);
      } else {
        var vin = document.createElement("input"); vin.type = "text"; vin.className = "wf-branch-when-value"; vin.maxLength = 128;
        vin.placeholder = "例如 通过"; vin.value = info.value || ""; vin.setAttribute("aria-label", "分支条件值");
        l2.appendChild(vin);
      }
      row.appendChild(l2);
      var l3 = document.createElement("label"); l3.textContent = "goto";
      var gsel = document.createElement("select"); gsel.className = "wf-branch-goto"; gsel.setAttribute("aria-label", "goto 目标");
      wfGotoOptions(br.goto).forEach(function(o){ var oo = document.createElement("option"); oo.value = o.value; oo.textContent = o.label; gsel.appendChild(oo); });
      gsel.value = br.goto || "__end__";
      l3.appendChild(gsel); row.appendChild(l3);
      var del = document.createElement("button"); del.type = "button"; del.className = "btn btn-ghost btn-compact wf-branch-del"; del.textContent = "删除";
      del.addEventListener("click", function(){ removeWorkflowBranch(idx); });
      row.appendChild(del);
      host.appendChild(row);
    });
    if (!wfBranchesOf(step).length){
      host.appendChild(taskEl("p", "hint wf-branches-empty", "暂无分支：填写 allowed 后点「添加分支」，未命中时走 default_goto。"));
    }
  }
  function wfCollectBranchesFromRow(row){
    var keySel = row.querySelector(".wf-branch-when-key");
    var valEl = row.querySelector(".wf-branch-when-value");
    var gotoSel = row.querySelector(".wf-branch-goto");
    var key = keySel ? keySel.value : "decision";
    var value = valEl ? valEl.value : "";
    var when = {}; when[key] = value;
    return {when:when, goto:gotoSel ? gotoSel.value : "__end__"};
  }
  function wfCollectBranches(){
    var host = $("wfBranchesList"); if (!host) return [];
    var rows = host.querySelectorAll(".wf-branch-row");
    var out = [];
    for (var i=0;i<rows.length;i++) out.push(wfCollectBranchesFromRow(rows[i]));
    return out;
  }
  function addWorkflowBranch(){
    var step = wfStepById(wfState.selectedStepId); if (!step) return;
    if (!step.branches) step.branches = [];
    var allowed = wfParseAllowed((($("wfStepDecisionAllowedInput") || {}).value || ""));
    if (!allowed.length) allowed = wfDecisionAllowedOf(step);
    var firstVal = allowed.length ? allowed[0] : "";
    step.branches.push({when:{decision:firstVal}, goto:"__end__"});
    markWorkflowUnsaved();
    renderWorkflowBranches(); renderWorkflowCanvas();
  }
  function removeWorkflowBranch(idx){
    var step = wfStepById(wfState.selectedStepId); if (!step) return;
    step.branches = (step.branches || []).filter(function(b, i){ return i !== idx; });
    markWorkflowUnsaved();
    renderWorkflowBranches(); renderWorkflowCanvas();
  }
  function wfCommitPropsFromForm(){
    var step = wfStepById(wfState.selectedStepId); if (!step) return;
    var oldId = step.step_id;
    var newId = $("wfStepIdInput").value.trim();
    if (newId && newId !== oldId){
      if (wfStepById(newId)){ $("wfPropsResult").textContent = "step_id 重复：" + newId; return; }
      step.step_id = newId;
      wfState.steps.forEach(function(s){
        s.depends_on = s.depends_on.map(function(d){ return d === oldId ? newId : d; });
        if (s.input && typeof s.input.prompt === "string") s.input.prompt = s.input.prompt.split("steps." + oldId + ".").join("steps." + newId + ".");
      });
      wfState.selectedStepId = newId;
    }
    step.name = $("wfStepNameInput").value.trim() || step.step_id;
    step.input = {prompt: $("wfStepPromptInput").value};
    step.acceptance = splitList($("wfStepAcceptanceInput").value);
    if (!step.acceptance.length) step.acceptance = ["returns summary"];
    var tl = Number($("wfStepTimeLimitInput").value);
    step.budget = {time_limit_seconds: Number.isInteger(tl) && tl >= 1 ? tl : 120};
    step.join = $("wfStepJoinInput").value || "all";
    step.on_failure = $("wfStepOnFailureInput").value || "fail";
    var retries = Number($("wfStepRetriesInput").value);
    step.max_retries = Number.isInteger(retries) ? Math.max(0, Math.min(3, retries)) : 0;
    step.mode = "dedicated";
    var decKey = ((($("wfStepDecisionKeyInput") || {}).value || "")).trim();
    var decAllowed = wfParseAllowed((($("wfStepDecisionAllowedInput") || {}).value || ""));
    var decErrMsg = decKey && decKey.length > 32 ? "decision.key 长度须为 1..32" : "";
    if (!decErrMsg && decAllowed.length) decErrMsg = wfValidateDecisionValues(decAllowed);
    if (!decErrMsg && decKey && !decAllowed.length) decErrMsg = "填写了 decision.key 却没有 decision.allowed";
    if (decErrMsg){ $("wfPropsResult").textContent = decErrMsg; return; }
    if (decAllowed.length) step.decision = decKey ? {key:decKey, allowed:decAllowed} : {allowed:decAllowed};
    else step.decision = null;
    step.branches = wfCollectBranches();
    var dgVal = ((($("wfStepDefaultGotoInput") || {}).value || "__end__"));
    step.default_goto = dgVal || "__end__";
    var idsNow = {};
    wfState.steps.forEach(function(x){ idsNow[x.step_id] = true; });
    var bErr = wfValidateStepDecision(step, idsNow);
    if (bErr){ $("wfPropsResult").textContent = bErr; return; }
    markWorkflowUnsaved();
    wfRenderOpenedBadge();
    $("wfPropsResult").textContent = "已更新内存草稿，保存后提交到控制面（保存将创建新工作流）。";
    renderWorkflowBranches();
    renderWorkflowCanvas();
  }
  function deleteSelectedWorkflowStep(){
    var step = wfStepById(wfState.selectedStepId); if (!step) return;
    wfState.steps = wfState.steps.filter(function(s){ return s.step_id !== step.step_id; });
    wfState.steps.forEach(function(s){ s.depends_on = s.depends_on.filter(function(d){ return d !== step.step_id; }); });
    wfState.selectedStepId = "";
    /* Scrub dangling template references to the deleted step. */
    wfState.steps.forEach(function(s){ if (s.input && typeof s.input.prompt === "string") s.input.prompt = s.input.prompt.replace(new RegExp("\\{\\{\\s*steps\\." + step.step_id + "\\.(result_ref|summary)\\s*\\}\\}", "g"), ""); });
    markWorkflowUnsaved();
    renderWorkflowCanvas(); renderWorkflowProps();
  }
  function newWorkflowDraft(){
    stopWorkflowPolling();
    wfState.steps = []; wfState.selectedStepId = ""; wfState.workflowId = "";
    wfState.openedWorkflowId = ""; wfState.libSelectedId = "";
    wfState.runIds = []; wfState.currentRunId = ""; wfState.currentRun = null;
    wfState.runHistory = []; wfState.runHistoryWorkflowId = "";
    wfState.runMessages = []; wfState.runMessagesRunId = ""; wfState.runMessagesLoaded = false;
    wfState.guardEvents = []; wfState.guardEventsRunId = "";
    wfRunHistorySeq++;
    if ($("wfNameInput")) $("wfNameInput").value = "";
    if ($("wfTimeLimitInput")) $("wfTimeLimitInput").value = "600";
    if ($("wfMaxIterationsInput")) $("wfMaxIterationsInput").value = "3";
    wfApplyDynamicToForm(null);
    setWorkflowResult("已新建空白画布（仅内存草稿，未保存到控制面）。");
    var badge = $("wfSavedBadge"); if (badge){ badge.className = "badge badge-wait"; badge.textContent = "未保存"; }
    wfRenderOpenedBadge();
    renderWorkflowCanvas(); renderWorkflowProps(); renderWorkflowRuns(); renderWorkflowLib();
  }
  function clearWorkflowView(){
    wfLibLoadSeq++; wfRunHistorySeq++;
    wfState.steps = []; wfState.selectedStepId = ""; wfState.workflowId = "";
    wfState.openedWorkflowId = ""; wfState.libSelectedId = "";
    wfState.libItems = []; wfState.libLoaded = false;
    wfState.runIds = []; wfState.currentRunId = ""; wfState.currentRun = null;
    wfState.runHistory = []; wfState.runHistoryWorkflowId = "";
    wfState.runMessages = []; wfState.runMessagesRunId = ""; wfState.runMessagesLoaded = false;
    wfState.guardEvents = []; wfState.guardEventsRunId = ""; wfState.quarantineItems = []; wfState.quarantineLoaded = false;
    setTextOf("wfResult", ""); setTextOf("wfPropsResult", "");
    var badge = $("wfSavedBadge"); if (badge){ badge.className = "badge badge-wait"; badge.textContent = "未保存"; }
    wfRenderOpenedBadge();
    renderWorkflowCanvas(); renderWorkflowProps(); renderWorkflowRuns(); renderWorkflowLib();
  }
  function setTextOf(id, v){ var el = $(id); if (el) el.textContent = v; }
  function initWorkflows(){
    var canvas = $("wfCanvas");
    if (!canvas) return;
    canvas.addEventListener("dragover", function(e){ e.preventDefault(); canvas.classList.add("drag-over"); });
    canvas.addEventListener("dragleave", function(){ canvas.classList.remove("drag-over"); });
    canvas.addEventListener("drop", function(e){
      e.preventDefault(); canvas.classList.remove("drag-over");
      var key = e.dataTransfer.getData("text/plain");
      var agent = key ? wfAgentByKey(key) : null;
      if (!agent && wfDrag && wfDrag.type === "new") agent = wfAgentByKey(wfDrag.nodeId + "\u0000" + wfDrag.agentId);
      wfDrag = null;
      if (!agent){ toast("未识别拖拽的智能体（请从左侧库拖入）"); return; }
      var pos = wfCanvasPos(e);
      addWorkflowStep(agent, pos.x - 40, pos.y - 20);
    });
    canvas.addEventListener("pointermove", wfCanvasPointerMove);
    canvas.addEventListener("pointerup", wfCanvasPointerUp);
    canvas.addEventListener("pointercancel", function(){ wfDrag = null; wfAgentPointer = null; wfRemoveAgentGhost(); renderWorkflowCanvas(); });
    canvas.addEventListener("keydown", function(e){ if (e.key === "Escape") wfCancelActiveDrag(); });
    document.addEventListener("keydown", function(e){
      if (e.key !== "Escape") return;
      if (wfAgentPointer || (wfDrag && (wfDrag.type === "new" || wfDrag.type === "link"))) wfCancelActiveDrag();
    });
    document.addEventListener("pointermove", function(e){ if (wfAgentPointer && wfAgentPointer.active) wfAgentPointerMove(e); });
    var search = $("wfAgentSearch");
    if (search) search.addEventListener("input", renderWorkflowAgentList);
    var expandAllBtn = $("wfExpandAllBtn"); if (expandAllBtn) expandAllBtn.addEventListener("click", function(){ wfSetAllTreeCollapsed(false); });
    var collapseAllBtn = $("wfCollapseAllBtn"); if (collapseAllBtn) collapseAllBtn.addEventListener("click", function(){ wfSetAllTreeCollapsed(true); });
    var saveBtn = $("wfSaveBtn"); if (saveBtn) saveBtn.addEventListener("click", saveWorkflow);
    var runBtn = $("wfRunBtn"); if (runBtn) runBtn.addEventListener("click", runWorkflow);
    var newBtn = $("wfNewBtn"); if (newBtn) newBtn.addEventListener("click", newWorkflowDraft);
    var refreshBtn = $("wfRefreshBtn"); if (refreshBtn) refreshBtn.addEventListener("click", function(){ wfEnsureAgentsLoaded(true); renderWorkflowCanvas(); loadWorkflowLibrary(); if (wfState.workflowId || wfState.openedWorkflowId) loadWorkflowRunHistory(wfState.workflowId || wfState.openedWorkflowId); if (wfState.currentRunId) pollWorkflowRun(true); });
    var runRefreshBtn = $("wfRunRefreshBtn"); if (runRefreshBtn) runRefreshBtn.addEventListener("click", function(){ var wid = wfState.workflowId || wfState.openedWorkflowId || wfState.runHistoryWorkflowId; if (wid) loadWorkflowRunHistory(wid); else if (wfState.currentRunId) pollWorkflowRun(true); else toast("暂无当前运行"); });
    var libRefreshBtn = $("wfLibRefreshBtn"); if (libRefreshBtn) libRefreshBtn.addEventListener("click", function(){ loadWorkflowLibrary(); });
    var libToggleBtn = $("wfLibToggleBtn"); if (libToggleBtn) libToggleBtn.addEventListener("click", function(){ wfState.libCollapsed = !wfState.libCollapsed; renderWorkflowLib(); });
    var cancelBtn = $("wfCancelRunBtn"); if (cancelBtn) cancelBtn.addEventListener("click", cancelCurrentWorkflowRun);
    var form = $("wfPropsForm");
    if (form) form.addEventListener("submit", function(e){ e.preventDefault(); wfCommitPropsFromForm(); });
    if (form) form.addEventListener("change", wfCommitPropsFromForm);
    var delBtn = $("wfStepDeleteBtn"); if (delBtn) delBtn.addEventListener("click", deleteSelectedWorkflowStep);
    var addBranchBtn = $("wfAddBranchBtn"); if (addBranchBtn) addBranchBtn.addEventListener("click", function(){ wfCommitPropsFromForm(); addWorkflowBranch(); });
    var allowedInput = $("wfStepDecisionAllowedInput"); if (allowedInput) allowedInput.addEventListener("input", function(){ wfUpdateDecisionHint(); renderWorkflowBranches(); });
    var maxIterEl = $("wfMaxIterationsInput"); if (maxIterEl) maxIterEl.addEventListener("input", function(){ markWorkflowUnsaved(); wfRenderOpenedBadge(); });
    var dynEnabledEl = $("wfDynamicEnabledInput"); if (dynEnabledEl) dynEnabledEl.addEventListener("change", function(){ markWorkflowUnsaved(); wfRenderOpenedBadge(); wfUpdateDynamicHint(); });
    document.querySelectorAll(".wf-dynamic-action").forEach(function(el){ el.addEventListener("change", function(){ markWorkflowUnsaved(); wfRenderOpenedBadge(); wfUpdateDynamicHint(); }); });
    var dynMaxEl = $("wfDynamicMaxChangesInput"); if (dynMaxEl) dynMaxEl.addEventListener("input", function(){ markWorkflowUnsaved(); wfRenderOpenedBadge(); wfUpdateDynamicHint(); });
    var resumeBtn = $("wfResumeRunBtn"); if (resumeBtn) resumeBtn.addEventListener("click", resumePausedWorkflowRun);
    var msgRefreshBtn = $("wfMsgRefreshBtn"); if (msgRefreshBtn) msgRefreshBtn.addEventListener("click", function(){ if (wfState.currentRunId){ loadWorkflowRunMessages(wfState.currentRunId); loadWorkflowGuardEvents(wfState.currentRunId); loadWorkflowQuarantine(); } else toast("暂无当前运行"); });
    var nameInput = $("wfNameInput"); if (nameInput) nameInput.addEventListener("input", function(){ markWorkflowUnsaved(); wfRenderOpenedBadge(); });
    var wfTimeLimitEl = $("wfTimeLimitInput"); if (wfTimeLimitEl) wfTimeLimitEl.addEventListener("input", function(){ markWorkflowUnsaved(); wfRenderOpenedBadge(); });
    renderWorkflowCanvas(); renderWorkflowProps(); renderWorkflowRuns(); renderWorkflowAgentList(); renderWorkflowLib();
    renderWorkflowDetailExtras();
    wfApplyDynamicToForm(null);
  }
  initWorkflows();

  /* ---------- Bulk onboarding (one-time secret in memory only) ----------
     command/join_url are NEVER written to localStorage/sessionStorage,
     console, URL or DOM attributes beyond the transient secret panel.
     The panel is cleared on demand, on tab switch away, and when auth is lost. */
  var bulkSecrets = []; /* [{enrollment_id, display_name, command}] — memory only */
  function bulkClearSecrets(reason){
    bulkSecrets = [];
    var card = $("bulkCommandsCard"), list = $("bulkCommandList");
    if (card) card.hidden = true;
    if (list) list.innerHTML = "";
    var r = $("bulkResult");
    if (r && reason === "auth-lost") r.textContent = "一次性命令已因鉴权状态变化而清除（不会被再次返回）。";
  }
  window.__afBulkClearSecrets = bulkClearSecrets;
  function bulkAddRow(values){
    var body = $("bulkTableBody"); if (!body) return;
    var tr = document.createElement("tr"); tr.className = "bulk-table-row";
    var v = values || {};
    ["display_name","node_id","target","labels"].forEach(function(field, idx){
      var td = document.createElement("td");
      if (idx === 0){ var n = document.createElement("span"); n.className = "bulk-row-idx"; td.appendChild(n); }
      var inp = document.createElement("input");
      inp.name = field; inp.value = v[field] || "";
      inp.setAttribute("aria-label", field);
      if (field === "display_name") inp.required = true;
      td.appendChild(inp); tr.appendChild(td);
    });
    var act = document.createElement("td");
    var del = document.createElement("button");
    del.type = "button"; del.className = "btn btn-ghost bulk-row-del"; del.textContent = "删除";
    del.addEventListener("click", function(){ tr.remove(); bulkRenumber(); });
    act.appendChild(del); tr.appendChild(act);
    body.appendChild(tr); bulkRenumber();
  }
  function bulkRenumber(){
    var rows = document.querySelectorAll("#bulkTableBody .bulk-table-row");
    rows.forEach(function(tr, i){ var s = tr.querySelector(".bulk-row-idx"); if (s) s.textContent = String(i + 1); });
  }
  function bulkCollectFromTable(){
    var nodes = [];
    document.querySelectorAll("#bulkTableBody .bulk-table-row").forEach(function(tr){
      var get = function(f){ var el = tr.querySelector('input[name="' + f + '"]'); return el ? el.value.trim() : ""; };
      var name = get("display_name"); if (!name) return;
      var node = { display_name: name };
      if (get("node_id")) node.node_id = get("node_id");
      if (get("target")) node.target = get("target");
      var labels = get("labels").split(",").map(function(x){ return x.trim(); }).filter(Boolean);
      if (labels.length) node.labels = labels;
      nodes.push(node);
    });
    return nodes;
  }
  function bulkCollectFromText(text){
    var nodes = [];
    String(text || "").split(/\r?\n/).forEach(function(line){
      line = line.trim(); if (!line || line.indexOf("#") === 0) return;
      var parts = line.split("|").map(function(p){ return p.trim(); });
      var node = { display_name: parts[0] || "" };
      if (!node.display_name) return;
      if (parts[1]) node.node_id = parts[1];
      if (parts[2]) node.target = parts[2];
      if (parts[3]){ var labels = parts[3].split(",").map(function(x){ return x.trim(); }).filter(Boolean); if (labels.length) node.labels = labels; }
      nodes.push(node);
    });
    return nodes;
  }
  function bulkSyncTableFromText(){
    var ta = document.querySelector('#bulkForm textarea[name="bulk_nodes"]');
    if (!ta) return;
    var nodes = bulkCollectFromText(ta.value);
    var body = $("bulkTableBody"); body.innerHTML = "";
    if (!nodes.length){ bulkAddRow({}); return; }
    nodes.forEach(function(n){ bulkAddRow(n); });
  }
  function bulkRenderSecrets(items){
    bulkSecrets = [];
    var list = $("bulkCommandList"); list.innerHTML = "";
    (items || []).forEach(function(item){
      if (!item.command) return;
      bulkSecrets.push({ enrollment_id: item.enrollment_id, display_name: item.display_name, command: item.command });
      var row = document.createElement("div"); row.className = "bulk-cmd-row";
      var h = document.createElement("h4");
      h.textContent = item.display_name + " · " + item.status;
      if (item.secret_once){ var b = document.createElement("span"); b.className = "badge badge-secret"; b.textContent = "secret_once"; h.appendChild(b); }
      var code = document.createElement("code"); code.textContent = item.command;
      var copyBtn = document.createElement("button"); copyBtn.type = "button";
      copyBtn.className = "btn btn-ghost"; copyBtn.textContent = "复制命令";
      (function(cmd, btn){
        btn.addEventListener("click", function(){
          function done(){ btn.textContent = "已复制 ✓"; setTimeout(function(){ btn.textContent = "复制命令"; }, 1800); }
          if (navigator.clipboard && navigator.clipboard.writeText){
            navigator.clipboard.writeText(cmd).then(done, function(){ toast("复制失败，请手动选中复制"); });
          } else {
            var ta = document.createElement("textarea"); ta.value = cmd; document.body.appendChild(ta);
            ta.select(); try { document.execCommand("copy"); done(); } catch(e){ toast("复制失败，请手动选中复制"); } ta.remove();
          }
        });
      })(item.command, copyBtn);
      row.appendChild(h); row.appendChild(code); row.appendChild(copyBtn);
      list.appendChild(row);
    });
    $("bulkCommandsCard").hidden = bulkSecrets.length === 0;
  }
  function bulkRenderStatus(batch){
    var host = $("bulkStatusList"); host.innerHTML = "";
    if (!batch || !batch.items){ host.innerHTML = "<p class='hint'>暂无批次数据。</p>"; return; }
    var head = document.createElement("p"); head.className = "hint";
    var c = batch.counts || {};
    head.textContent = "批次 " + batch.batch_id + " · 状态 " + batch.status + " · 共 " + (c.total || 0) +
      "（issued " + (c.issued || 0) + " · delivered " + (c.delivered || 0) + " · connected " + (c.connected || 0) +
      " · failed " + (c.failed || 0) + " · expired " + (c.expired || 0) + ")";
    host.appendChild(head);
    batch.items.forEach(function(item){
      var row = document.createElement("div"); row.className = "bulk-item-row";
      var title = document.createElement("div");
      var pill = document.createElement("span"); pill.className = "pill pill-" + item.status; pill.textContent = item.status;
      title.appendChild(document.createTextNode(item.display_name + "（" + item.enrollment_id + "） "));
      title.appendChild(pill);
      row.appendChild(title);
      var meta = document.createElement("div"); meta.className = "hint";
      meta.textContent = [item.node_id ? "node_id=" + item.node_id : "node_id 未绑定",
        item.transport || "", item.expires_at ? "过期 " + item.expires_at : "",
        item.connected_at ? "已连接 " + item.connected_at : ""].filter(Boolean).join(" · ");
      row.appendChild(meta);
      if (item.failure_code || item.failure_message){
        var f = document.createElement("div"); f.className = "fail";
        f.textContent = "失败：" + (item.failure_code || "") + (item.failure_message ? " — " + item.failure_message : "");
        row.appendChild(f);
      }
      host.appendChild(row);
    });
  }
  function bulkGuardWrite(){ return hasAuth() && state.source === "live"; }
  function initBulk(){
    var form = $("bulkForm"); if (!form) return;
    bulkAddRow({});
    var ta = form.querySelector('textarea[name="bulk_nodes"]');
    if (ta) ta.addEventListener("change", bulkSyncTableFromText);
    var addBtn = $("bulkAddRowBtn");
    if (addBtn) addBtn.addEventListener("click", function(){ bulkAddRow({}); });
    form.addEventListener("submit", function(e){
      e.preventDefault();
      if (!bulkGuardWrite()){ toast("未登录/演示模式：禁止调用真实签发接口"); return; }
      var fromText = bulkCollectFromText(ta ? ta.value : "");
      var nodes = fromText.length ? fromText : bulkCollectFromTable();
      if (!nodes.length){ $("bulkResult").textContent = "没有可提交的节点：请至少填写一行 display_name。"; return; }
      if (nodes.length > 100){ $("bulkResult").textContent = "单批最多 100 个节点，请拆分提交。"; return; }
      bulkClearSecrets("submit");
      var body = { transport: form.bulk_transport.value, nodes: nodes };
      apiCall("POST", "/v1/onboarding/batches", body).then(function(batch){
        bulkBatchId = batch.batch_id;
        var inp = $("bulkBatchIdInput"); if (inp) inp.value = batch.batch_id;
        $("bulkResult").textContent = "已签发批次 " + batch.batch_id + " · issued " + (batch.counts.issued || 0) + " · failed " + (batch.counts.failed || 0) + "（一次性命令只显示一次）。";
        bulkRenderSecrets(batch.items);
        bulkRenderStatus(batch);
        toast("批量签发完成：" + batch.batch_id);
      }).catch(function(err){ $("bulkResult").textContent = "签发失败：" + err.message; toast("批量签发失败：" + err.message); });
    });
    var q = $("bulkQueryBtn");
    if (q) q.addEventListener("click", function(){
      var bid = $("bulkBatchIdInput").value.trim();
      /* No batch id (e.g. cleared at logout): query nothing, no 404 toast. */
      if (!bid){ toast("请先填写 batch_id（登出后历史批次已清空）"); return; }
      apiCall("GET", "/v1/onboarding/batches/" + encodeURIComponent(bid)).then(function(batch){
        bulkBatchId = bid;
        bulkRenderStatus(batch); $("bulkResult").textContent = "已加载批次 " + bid + "（不含命令）。";
      }).catch(function(err){
        if (err && err.status === 401){ clearAllRealData("bulk-unauthorized"); return; }
        toast("查询失败：" + err.message);
      });
    });
    var retryBtn = $("bulkRetryBtn");
    if (retryBtn) retryBtn.addEventListener("click", function(){
      if (!bulkGuardWrite()){ toast("未登录/演示模式：禁止调用真实重试接口"); return; }
      var bid = $("bulkBatchIdInput").value.trim() || bulkBatchId; if (!bid){ toast("请先填写 batch_id"); return; }
      apiCall("POST", "/v1/onboarding/batches/" + encodeURIComponent(bid) + "/retry", {}).then(function(batch){
        bulkBatchId = batch.batch_id;
        $("bulkResult").textContent = "重试完成 " + batch.batch_id + "（仅 failed/expired 已重新签发）。";
        bulkRenderSecrets(batch.items);
        bulkRenderStatus(batch);
        toast("重试完成：" + batch.batch_id);
      }).catch(function(err){ toast("重试失败：" + err.message); });
    });
    var revokeBtn = $("bulkRevokeBtn");
    if (revokeBtn) revokeBtn.addEventListener("click", function(){
      if (!bulkGuardWrite()){ toast("未登录/演示模式：禁止调用真实接口"); return; }
      var bid = $("bulkBatchIdInput").value.trim() || bulkBatchId; if (!bid){ toast("请先填写 batch_id"); return; }
      apiCall("POST", "/v1/onboarding/batches/" + encodeURIComponent(bid) + "/revoke", {}).then(function(r){
        $("bulkRevokeResult").textContent = "撤销能力：" + r.revocation + " — " + (r.detail || "未使用入网码过期后失效");
      }).catch(function(err){ $("bulkRevokeResult").textContent = "查询失败：" + err.message; });
    });
    var copyAll = $("bulkCopyAllBtn");
    if (copyAll) copyAll.addEventListener("click", function(){
      if (!bulkSecrets.length){ toast("暂无一次性命令可复制"); return; }
      var text = bulkSecrets.map(function(s){ return "# " + s.display_name + "\n" + s.command; }).join("\n\n");
      function done(){ toast("已复制全部一次性命令"); }
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done, function(){ toast("复制失败，请逐条复制"); });
      else toast("浏览器不支持自动复制，请逐条复制");
    });
    var hide = $("bulkHideSecretsBtn");
    if (hide) hide.addEventListener("click", function(){ bulkClearSecrets("manual"); $("bulkResult").textContent = "一次性命令已从页面清除（不会再次返回）。需要时请对 failed/expired 项重试签发。"; });
  }
  initBulk();
  /* Leaving bulk clears one-time secrets (switchToTab handles this too);
     entering bulk never resurrects cleared status — logout already wiped
     bulkStatusList via clearAllRealData. */

  $("refreshBtn").addEventListener("click", load);
  $("drawerClose").addEventListener("click", closeDrawer);
  $("searchInput").addEventListener("input", function(e){ state.filter=e.target.value; renderSidebar(); });
  $("statusFilter").addEventListener("change", function(e){ state.statusFilter=e.target.value; renderSidebar(); });
  var _demoBtn = $("demoActionBtn");
  if (_demoBtn) _demoBtn.addEventListener("click", function(){ if (demoOptIn && state.source === "demo") toast("演示派单：未接真实节点执行，仅为界面示意（Demo）"); });
  $("rotateBtn").addEventListener("click", function(){
    state.autoRotate=!state.autoRotate;
    this.textContent = state.autoRotate ? "⏸ 暂停自转" : "▶ 继续自转";
    if (reduced) draw(performance.now());
  });
  $("resetViewBtn").addEventListener("click", function(){ view={rx:-0.38,ry:0.46,scale:1,tx:0,ty:0}; updateZoomReadout(); if (reduced) draw(performance.now()); });
  var zoomInBtn = $("zoomInBtn"), zoomOutBtn = $("zoomOutBtn");
  if (zoomInBtn) zoomInBtn.addEventListener("click", function(){
    view.scale = Math.max(MAP_MIN_SCALE, Math.min(MAP_MAX_SCALE, view.scale * 1.28));
    updateZoomReadout(); if (reduced) draw(performance.now());
  });
  if (zoomOutBtn) zoomOutBtn.addEventListener("click", function(){
    view.scale = Math.max(MAP_MIN_SCALE, Math.min(MAP_MAX_SCALE, view.scale * 0.78));
    updateZoomReadout(); if (reduced) draw(performance.now());
  });
  window.addEventListener("resize", function(){ if (reduced) draw(performance.now()); });
  if (reduced) $("rotateBtn").textContent = "▶ 继续自转";
  updateZoomReadout();

  /* ---- Silent live refresh (15s cadence, visibility-aware) ----
     Real data only: unauthenticated pages issue no requests (and demo
     never polls), the page-hidden state pauses the timer, becoming
     visible refreshes immediately, and an in-flight load suppresses
     overlapping ticks so requests cannot pile up into a storm. Every
     tick reuses load() and its generation guard, so a slow earlier
     response can never overwrite a newer one. */
  var REFRESH_MS = window.AgentFleetRefresh.REFRESH_MS;
  var refreshTimer = null;
  var refreshInFlight = false;
  function refreshShouldRun(){
    return window.AgentFleetRefresh.shouldRun({
      hidden: document.hidden, source: state.source,
      authed: hasAuth(), inFlight: refreshInFlight});
  }
  function silentRefreshTick(){
    if (!refreshShouldRun()) return;
    refreshInFlight = true;
    var p;
    try { p = load({silent: true}); }
    catch(e){ refreshInFlight = false; return; } /* a sync throw must never freeze auto-refresh */
    Promise.resolve(p).then(function(){ refreshInFlight = false; }, function(){ refreshInFlight = false; });
  }
  function scheduleRefresh(){
    if (refreshTimer !== null){ clearInterval(refreshTimer); refreshTimer = null; }
    refreshTimer = setInterval(silentRefreshTick, REFRESH_MS);
  }
  document.addEventListener("visibilitychange", function(){
    if (document.hidden){
      if (refreshTimer !== null){ clearInterval(refreshTimer); refreshTimer = null; }
    } else {
      scheduleRefresh();
      silentRefreshTick();
    }
  });
  scheduleRefresh();

  collectWriteBtns();
  renderFlow();
  refreshAuthUI();
  refreshSessionThenLoad().then(maybeShowLogin);
  if (!reduced) requestAnimationFrame(scheduleDrawGate);
})();
