"use strict";
/* Pure, testable helpers for load-request generation in the Agent Fleet console.
   Loads are async; a slow earlier load (e.g. the unauthenticated initial
   fetch that ends in demo/error) must never overwrite the result of a newer
   load started after login. Each load() claims a monotonically increasing
   generation id; only the latest generation may apply its result.
   Also decides the single bounded retry for a post-login HTTP 401:
   the browser may race the Set-Cookie commit, so one retry after confirming
   the session is safe, but a persistent 401 must not loop. */
(function (root) {
  function createTracker() {
    var current = 0;
    return {
      next: function () { current += 1; return current; },
      currentId: function () { return current; },
      isLatest: function (id) { return id === current; }
    };
  }
  function shouldRetry401(opts) {
    opts = opts || {};
    return opts.status === 401 && !!opts.authed && !opts.retried;
  }
  var api = {createTracker: createTracker, shouldRetry401: shouldRetry401};
  root.AgentFleetLoadGen = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
