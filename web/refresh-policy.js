"use strict";
/* Pure, testable helpers for the 15s silent live refresh in the console.
   The auto-refresh must be TRULY silent: while live data is on screen a
   refresh tick keeps the current data/source (no flash of "syncing");
   only loads started with nothing usable on screen show the loading
   state. Failure handling is unchanged: decideSource/_applyLoadError
   still wipe to empty/error-live on a failed (latest-generation) load.
   Login/logout/generation semantics live in app.js + load-generation.js;
   this module only decides WHEN a tick may run and WHETHER it is silent. */
(function (root) {
  var REFRESH_MS = 15000;
  function shouldRun(opts) {
    opts = opts || {};
    if (opts.hidden) return false;
    if (opts.source === "demo") return false;         /* demo never polls the probe/API */
    if (!opts.authed && opts.source !== "loading") return false;
    if (opts.inFlight) return false;                  /* no overlapping ticks */
    return true;
  }
  function isSilent(opts) {
    opts = opts || {};
    /* Silent whenever usable data is already on screen: live source with
       any agents OR a live-but-empty registry (registered_total 0 still
       has a meaningful "connected · empty registry" source to keep). */
    return opts.source === "live";
  }
  function shouldShowLoading(opts) { return !isSilent(opts); }
  var api = {REFRESH_MS: REFRESH_MS, shouldRun: shouldRun,
             isSilent: isSilent, shouldShowLoading: shouldShowLoading};
  root.AgentFleetRefresh = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
