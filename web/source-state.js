"use strict";
/* Pure source-state decision for the Agent Fleet console.
   Owner directive: the official console must NEVER fall back to fictional
   demo agents by default. Unauthenticated / API-error states render an
   empty (or error) state only. Demo data is opt-in via an explicit
   ?demo=1 flag, and even then the UI must badge it prominently.

   outcome: "ok" (API responded) | "error" (API failed)
   demo:    true only when the operator explicitly requested ?demo=1
   Returns {source, useDemo, canWrite, empty, reason}:
     - "demo"       explicit ?demo=1 (and not authed-ok) -> labelled demo, writes disabled
     - "live"       authed + API ok (incl. empty registry) -> real data, writes enabled
     - "error-live" authed + API error -> keep empty, writes disabled, NEVER demo
     - "empty"      unauthed (any outcome) -> empty state + login overlay, NEVER demo */
(function (root) {
  function decideSource(opts) {
    var authed = !!(opts && opts.authed), outcome = opts && opts.outcome, count = (opts && opts.count) || 0;
    var demoOptIn = !!(opts && opts.demo);
    if (demoOptIn && !(authed && outcome === "ok"))
      return {source: "demo", useDemo: true, canWrite: false, empty: count === 0, reason: "explicit-demo-opt-in"};
    if (!authed) return {source: "empty", useDemo: false, canWrite: false, empty: true, reason: "unauthenticated"};
    if (outcome === "ok") return {source: "live", useDemo: false, canWrite: true, empty: count === 0, reason: count === 0 ? "authenticated-empty" : "authenticated-live"};
    return {source: "error-live", useDemo: false, canWrite: false, empty: true, reason: "api-error"};
  }
  var api = {decideSource: decideSource};
  root.AgentFleetSource = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
