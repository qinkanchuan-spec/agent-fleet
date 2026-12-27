"""Browser cookie-login tests: POST /v1/session/login, GET /v1/session,
POST /v1/session/logout, cookie-or-Bearer control-plane auth, expiry,
and the liquid-glass / login-overlay static UI contract.

Local temporary SQLite/HTTP servers only. Tokens are ephemeral test
values generated at runtime; never written to disk, logs, or the repo.
"""
from __future__ import annotations

import hashlib
import json
import re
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


def make_card(agent_id="agent-real-01", node_id="node-real-a"):
    card = {
        "agent_id": agent_id, "node_id": node_id, "mode": "dedicated",
        "capabilities": ["research"], "memory_scope": "node-local",
        "status": "online", "version": "card-v1",
        "updated_at": "2026-01-01T00:00:00Z", "display_name": "Real Agent",
    }
    card["card_hash"] = card_hash(card)
    return card


class SessionCase(unittest.TestCase):
    def setUp(self):
        self.control_value = "ctl-" + secrets.token_urlsafe(18)
        self.server = create_server(
            host="127.0.0.1", port=0, db_path=":memory:",
            control_tokens={self.control_value: ["viewer", "dispatcher", "node-manager"]},
            node_tokens={})
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown(); self.server.server_close()
        try: self.server.store_obj.close()
        except Exception: pass

    def call(self, method, path, body=None, bearer=None, cookie=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if bearer: req.add_header("Authorization", "Bearer " + bearer)
        if cookie: req.add_header("Cookie", "af_session=" + cookie)
        if data: req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                raw = r.read().decode()
                return r.status, (json.loads(raw) if raw else {}), r.headers.get("Set-Cookie", "")
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try: return e.code, json.loads(raw or "{}"), (e.headers.get("Set-Cookie", "") if e.headers else "")
            except Exception: return e.code, {"raw": raw}, ""

    def login(self, token=None):
        return self.call("POST", "/v1/session/login", {}, bearer=token or self.control_value)

    @staticmethod
    def cookie_value(set_cookie):
        m = re.search(r"(?:^|;\s*)af_session=([^;]*)", set_cookie or "")
        return m.group(1) if m else ""


class TestLogin(SessionCase):
    def test_login_success_sets_hardened_cookie(self):
        st, body, sc = self.login()
        self.assertEqual(st, 200, body)
        self.assertTrue(body["authenticated"])
        self.assertEqual(sorted(body["roles"]), ["dispatcher", "node-manager", "viewer"])
        self.assertIn("expires_at", body)
        # token/session id never leak into the JSON body
        self.assertNotIn(self.control_value, json.dumps(body))
        self.assertNotIn("af_session", json.dumps(body))
        self.assertIn("af_session=", sc)
        for flag in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, sc)
        self.assertIn("Max-Age=28800", sc)  # default 8h
        sid = self.cookie_value(sc)
        self.assertTrue(len(sid) >= 32)
        # only the digest is persisted server-side
        rows = self.server.store_obj.conn.execute("SELECT session_hash FROM control_sessions").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], hashlib.sha256(sid.encode()).hexdigest())
        self.assertNotEqual(rows[0][0], sid)

    def test_login_rejects_bad_and_missing_token(self):
        for tok in ("totally-wrong-token", self.control_value + "x"):
            st, body, sc = self.login(tok)
            self.assertEqual(st, 401, (tok, body))
            self.assertEqual(body.get("code"), "unauthorized")
            self.assertFalse(self.cookie_value(sc))
        # missing Authorization header entirely
        st, body, sc = self.call("POST", "/v1/session/login", {})
        self.assertEqual(st, 401)
        self.assertFalse(self.cookie_value(sc))
        # empty bearer value
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/session/login",
                                     data=b"{}", method="POST")
        req.add_header("Authorization", "Bearer ")
        req.add_header("Content-Type", "application/json")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 401)

    def test_session_endpoint_reports_roles_and_logged_out(self):
        st, body, _ = self.call("GET", "/v1/session")
        self.assertEqual(st, 200)
        self.assertEqual(body, {"authenticated": False, "roles": []})
        _, _, sc = self.login()
        sid = self.cookie_value(sc)
        st, body, _ = self.call("GET", "/v1/session", cookie=sid)
        self.assertEqual(st, 200)
        self.assertTrue(body["authenticated"])
        self.assertEqual(sorted(body["roles"]), ["dispatcher", "node-manager", "viewer"])
        # Bearer also reports as authenticated (existing auth stays usable)
        st, body, _ = self.call("GET", "/v1/session", bearer=self.control_value)
        self.assertTrue(body["authenticated"])

    def test_cookie_authorizes_control_apis(self):
        # unauthorized without anything
        st, body, _ = self.call("GET", "/v1/agents?limit=200")
        self.assertEqual(st, 401)
        # register a real AgentCard with Bearer, then read it via cookie only
        st, card, _ = self.call("POST", "/v1/agents", make_card(), bearer=self.control_value)
        self.assertEqual(st, 201, card)
        _, _, sc = self.login()
        sid = self.cookie_value(sc)
        st, listing, _ = self.call("GET", "/v1/agents?limit=200", cookie=sid)
        self.assertEqual(st, 200, listing)
        self.assertEqual([a["agent_id"] for a in listing["items"]], ["agent-real-01"])
        st, summary, _ = self.call("GET", "/v1/map/summary", cookie=sid)
        self.assertEqual(st, 200)
        self.assertEqual(summary["registered_total"], 1)
        self.assertEqual(summary["nodes"][0]["node_id"], "node-real-a")

    def test_role_gating_still_applies_via_cookie(self):
        # viewer-only token: cookie session must not gain write roles
        viewer_tok = "viewer-" + secrets.token_urlsafe(12)
        self.server.control_tokens[viewer_tok] = {"viewer"}
        _, _, sc = self.login(viewer_tok)
        sid = self.cookie_value(sc)
        st, _, _ = self.call("POST", "/v1/agents", make_card("agent-x-01"), cookie=sid)
        self.assertEqual(st, 403)

    def test_logout_revokes_session_and_clears_cookie(self):
        _, _, sc = self.login()
        sid = self.cookie_value(sc)
        st, body, clear = self.call("POST", "/v1/session/logout", {}, cookie=sid)
        self.assertEqual(st, 200)
        self.assertFalse(body["authenticated"])
        self.assertIn("Max-Age=0", clear)
        # revoked cookie no longer authenticates anything
        st, body, _ = self.call("GET", "/v1/session", cookie=sid)
        self.assertFalse(body["authenticated"])
        st, _, _ = self.call("GET", "/v1/agents?limit=200", cookie=sid)
        self.assertEqual(st, 401)
        # logout is idempotent
        st, _, _ = self.call("POST", "/v1/session/logout", {})
        self.assertEqual(st, 200)


class TestSessionExpiry(unittest.TestCase):
    def _run(self, ttl):
        srv = create_server(host="127.0.0.1", port=0, db_path=":memory:",
                            control_tokens={"exp-" + secrets.token_urlsafe(12): ["viewer"]},
                            node_tokens={}, session_ttl_seconds=ttl)
        tok = next(iter(srv.control_tokens))
        th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
        return srv, th, tok

    def test_short_ttl_expires(self):
        srv, th, tok = self._run(ttl=1)
        port = srv.server_address[1]
        try:
            import time as _time
            req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/session/login",
                                         data=b"{}", method="POST")
            req.add_header("Authorization", "Bearer " + tok)
            req.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(req, timeout=5) as r:
                sc = r.headers.get("Set-Cookie", "")
                self.assertIn("Max-Age=1", sc)
                sid = re.search(r"af_session=([^;]*)", sc).group(1)
            _time.sleep(1.2)
            req2 = urllib.request.Request(f"http://127.0.0.1:{port}/v1/session")
            req2.add_header("Cookie", "af_session=" + sid)
            with urllib.request.urlopen(req2, timeout=5) as r:
                body = json.loads(r.read().decode())
            self.assertFalse(body["authenticated"])
            req3 = urllib.request.Request(f"http://127.0.0.1:{port}/v1/agents?limit=5")
            req3.add_header("Cookie", "af_session=" + sid)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req3, timeout=5)
            self.assertEqual(cm.exception.code, 401)
        finally:
            srv.shutdown(); srv.server_close(); srv.store_obj.close()


class TestLoginUiContract(unittest.TestCase):
    def test_login_overlay_and_logout_controls(self):
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        for marker in ("loginOverlay", "loginForm", "loginTokenInput", "loginError",
                       "logoutBtn", 'type="password"'):
            self.assertIn(marker, html, marker)
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        for marker in ("/v1/session/login", "/v1/session/logout", "/v1/session",
                       "maybeShowLogin", "refreshSessionThenLoad"):
            self.assertIn(marker, js, marker)
        # control token must never be persisted by the login flow
        self.assertNotIn("localStorage.", js)
        self.assertNotIn("localStorage[", js)
        self.assertNotIn('sessionStorage.setItem("af-token', js)
        self.assertNotIn("sessionStorage.setItem('af-token", js)
        # loopback dev auto-injection retained
        self.assertIn("__AF_DEV_TOKEN__", js)

    def test_no_token_in_static_assets(self):
        js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        for token_like in ("env-token-",):
            self.assertNotIn(token_like, js)
            self.assertNotIn(token_like, html)

    def test_liquid_glass_contract(self):
        css = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")
        for marker in ("backdrop-filter:blur(26px) saturate(175%) brightness(1.07) contrast(1.02)",
                       "-webkit-backdrop-filter:blur(26px) saturate(175%) brightness(1.07) contrast(1.02)",
                       ".glass::before", ".glass::after", "orbFloat",
                       "linear-gradient(112deg", "glassSheen", "feTurbulence",
                       "--glass-edge", "inset 0 -22px 36px", "max-width:640px"):
            self.assertIn(marker, css, marker)
        # glass must stay translucent, not become solid cards
        self.assertNotIn("background:#0d162c", css)
        m = re.search(r"\.glass\{[^}]*\}", css)
        self.assertIsNotNone(m)
        self.assertIn("rgba(", m.group(0))

    def test_openapi_session_contract(self):
        text = (ROOT / "docs" / "api" / "openapi.yaml").read_text(encoding="utf-8")
        for marker in ("/v1/session/login:", "/v1/session:", "/v1/session/logout:",
                       "loginSession", "getSession", "logoutSession",
                       "SessionCookie:", "af_session", "SameSite=Strict"):
            self.assertIn(marker, text, marker)


if __name__ == "__main__":
    unittest.main()
