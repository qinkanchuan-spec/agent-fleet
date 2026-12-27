"""Bulk onboarding tests (docs/specs/bulk-onboarding.md).

Local temporary SQLite/HTTP + a fake in-memory issuer / confirmer only.
No real Gateway, no real ``openclaw`` CLI, no real ``tailscale`` binary is
invoked for issuance — CLI-path tests point the issuer at a temporary fake
executable script and assert fixed argv / shell=False behaviour.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_fleet.app import create_server  # noqa: E402
from agent_fleet.onboarding import (  # noqa: E402
    JoinCodeError, OnboardingService, SubprocessJoinCodeIssuer,
    ensure_display_name, gateway_confirms_connected, validate_batch_body,
)
from agent_fleet.ops import (  # noqa: E402
    TailscaleDropError, _delivery_filename, deliver_batch, deliver_item,
    render_script, sanitize_target, write_private_temp,
)
from agent_fleet.store import ApiError  # noqa: E402

JOIN_URL = "https://gateway.example.test/join/SECRET-JOIN-URL-DO-NOT-LOG"
COMMAND = f"openclaw connect {JOIN_URL} --service --session-host"
MAX = 100


class FakeIssuer:
    """Fails for display names containing 'build-fail' (per-item failures)."""

    def __init__(self, fail_on=()):
        self.fail_on = tuple(fail_on)
        self.minted = 0
        self._next = None

    def mint(self):
        self.minted += 1
        # The fake issuer has no per-node context; failure injection is done
        # by the service-side wrapper in tests that need it. Keep generic.
        return {"join_url": JOIN_URL, "command": COMMAND,
                "service_command": "svc", "installed_command": "inst"}

    def node_connected(self, *, node_id=None, display_name=None):
        return CONNECTED.get(display_name or node_id or "", False)


CONNECTED: dict[str, bool] = {}


def write_fake_cli(dirpath: str, body: str, name="openclaw-fake") -> str:
    path = Path(dirpath) / name
    path.write_text("#!/usr/bin/env python3\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


class OnboardingCase(unittest.TestCase):
    def setUp(self):
        CONNECTED.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "fleet.db")
        self.issuer = FakeIssuer()
        self.server = create_server(host="127.0.0.1", port=0, db_path=self.db,
                                    lease_seconds=300,
                                    onboarding_issuer=self.issuer)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.control = self.server.dev_tokens["control"]

    def tearDown(self):
        self.server.shutdown(); self.server.server_close()
        try: self.server.store_obj.close()
        except Exception: pass
        self.tmp.cleanup()

    def call(self, method, path, body=None, control=None, node=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        tok = control if control is not None else node
        if tok: req.add_header("Authorization", "Bearer " + tok)
        if data: req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try: return e.code, json.loads(raw or "{}")
            except Exception: return e.code, {"raw": raw}

    def create_two(self):
        st, b = self.call("POST", "/v1/onboarding/batches", {
            "transport": "tailscale_drop",
            "nodes": [
                {"display_name": "Node-B", "target": "100.64.0.128"},
                {"display_name": "Build-Node-03", "target": "100.64.0.130"},
            ],
        }, control=self.control)
        self.assertEqual(st, 201, b)
        return b


class TestCreateAndSecretOnce(OnboardingCase):
    def test_create_returns_secret_once_and_metadata(self):
        b = self.create_two()
        self.assertTrue(b["batch_id"].startswith("ob-"))
        self.assertEqual(b["status"], "issued")
        self.assertEqual(b["counts"]["total"], 2)
        self.assertEqual(b["counts"]["issued"], 2)
        for item in b["items"]:
            self.assertEqual(item["status"], "issued")
            # Gateway command lacks --display-name in this fake; service must
            # append the validated per-node name, never silently drop it.
            self.assertIn("--display-name", item["command"])
            self.assertIn(item["display_name"], item["command"])
            self.assertEqual(item["join_url"], JOIN_URL)
            self.assertIs(item["secret_once"], True)
            self.assertTrue(item["expires_at"])
        self.assertEqual(self.issuer.minted, 2)

    def test_get_batch_never_returns_secret(self):
        b = self.create_two()
        st, got = self.call("GET", f"/v1/onboarding/batches/{b['batch_id']}", control=self.control)
        self.assertEqual(st, 200, got)
        raw = json.dumps(got)
        self.assertNotIn(JOIN_URL, raw)
        self.assertNotIn(COMMAND, raw)
        self.assertNotIn("SECRET-JOIN-URL", raw)
        self.assertNotIn("join_url", raw)
        self.assertNotIn("command", raw)
        self.assertEqual(len(got["items"]), 2)
        self.assertEqual(got["counts"]["issued"], 2)

    def test_list_batches_redacted(self):
        self.create_two()
        st, lst = self.call("GET", "/v1/onboarding/batches?limit=10", control=self.control)
        self.assertEqual(st, 200, lst)
        raw = json.dumps(lst)
        self.assertNotIn(JOIN_URL, raw)
        self.assertNotIn(COMMAND, raw)
        self.assertEqual(len(lst["items"]), 1)

    def test_secret_not_in_db_or_audit(self):
        b = self.create_two()
        store = self.server.store_obj
        with store.lock:
            for table in ("onboarding_batches", "onboarding_items", "audit"):
                cols = [r[1] for r in store.conn.execute(f"PRAGMA table_info({table})").fetchall()]
                self.assertNotIn("join_url", cols, table)
                self.assertNotIn("command", cols, table)
                rows = store.conn.execute(f"SELECT * FROM {table}").fetchall()
                for r in rows:
                    vals = " ".join(str(r[k]) for k in r.keys() if r[k] is not None)
                    self.assertNotIn(JOIN_URL, vals, table)
                    self.assertNotIn("SECRET-JOIN-URL", vals, table)

    def test_create_requires_node_manager(self):
        viewer = self.server.register_dev_control(["viewer"])
        st, _ = self.call("POST", "/v1/onboarding/batches",
                          {"nodes": [{"display_name": "node-x"}]}, control=viewer)
        self.assertEqual(st, 403)
        # unauthenticated
        st, b = self.call("POST", "/v1/onboarding/batches", {"nodes": [{"display_name": "x"}]})
        self.assertEqual(st, 401)

    def test_validation_limits(self):
        # empty batch
        st, _ = self.call("POST", "/v1/onboarding/batches", {"nodes": []}, control=self.control)
        self.assertEqual(st, 400)
        # > MAX
        st, _ = self.call("POST", "/v1/onboarding/batches",
                          {"nodes": [{"display_name": f"node-{i}"} for i in range(MAX + 1)]},
                          control=self.control)
        self.assertEqual(st, 400)
        # bad transport
        st, _ = self.call("POST", "/v1/onboarding/batches",
                          {"transport": "telnet_rce", "nodes": [{"display_name": "a"}]},
                          control=self.control)
        self.assertEqual(st, 400)
        # unknown top-level field incl. secret-looking one
        st, _ = self.call("POST", "/v1/onboarding/batches",
                          {"nodes": [{"display_name": "a"}], "gateway_token": "x"},
                          control=self.control)
        self.assertEqual(st, 400)
        # shell injection attempts in display_name are rejected outright
        for bad in ("node; rm -rf /", "node && curl evil", "node$(id)", "node`id`", "node|sh", 'node"quote'):
            st, b = self.call("POST", "/v1/onboarding/batches",
                              {"nodes": [{"display_name": bad}]}, control=self.control)
            self.assertEqual(st, 400, (bad, b))
        # labels validation
        st, _ = self.call("POST", "/v1/onboarding/batches",
                          {"nodes": [{"display_name": "ok", "labels": ["bad label!"]}]},
                          control=self.control)
        self.assertEqual(st, 400)


class TestPartialFailureAndRetry(OnboardingCase):
    def _flaky_service_batch(self):
        """Create a batch where the 2nd item fails issuance."""
        store = self.server.store_obj
        calls = {"n": 0}

        class Flaky:
            def mint(self):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise JoinCodeError("join_code_timeout", "simulated timeout", retryable=True)
                return {"join_url": JOIN_URL, "command": COMMAND,
                        "service_command": "", "installed_command": ""}

            def node_connected(self, *, node_id=None, display_name=None):
                return False

        svc = OnboardingService(store, Flaky())
        transport, specs = validate_batch_body({
            "transport": "manual",
            "nodes": [{"display_name": "good-node"}, {"display_name": "flaky-node"}],
        })
        view, status = svc.create_batch(transport, specs, "control:test")
        return svc, view

    def test_partial_failure_returns_per_item_results(self):
        svc, view = self._flaky_service_batch()
        self.assertEqual(view["counts"]["issued"], 1)
        self.assertEqual(view["counts"]["failed"], 1)
        self.assertEqual(view["status"], "partial")
        by_name = {i["display_name"]: i for i in view["items"]}
        self.assertEqual(by_name["good-node"]["status"], "issued")
        self.assertTrue(by_name["good-node"]["command"].startswith(COMMAND))
        self.assertIn("--display-name good-node", by_name["good-node"]["command"])
        self.assertEqual(by_name["flaky-node"]["status"], "failed")
        self.assertEqual(by_name["flaky-node"]["failure_code"], "join_code_timeout")
        self.assertNotIn("command", by_name["flaky-node"])
        self.assertNotIn(JOIN_URL, json.dumps(by_name["flaky-node"]))
        # persisted metadata reflects the failure, no secret anywhere
        stored = self.server.store_obj.get_onboarding_batch(view["batch_id"])
        self.assertNotIn(JOIN_URL, json.dumps(stored))
        self.assertNotIn(COMMAND, json.dumps(stored))

    def test_retry_only_failed_and_expired(self):
        svc, view = self._flaky_service_batch()
        bid = view["batch_id"]
        # expire the issued item too, then retry: both should re-mint,
        # but a connected item must never be re-minted (covered below).
        store = self.server.store_obj
        by_name = {i["display_name"]: i for i in view["items"]}
        good_id = by_name["good-node"]["enrollment_id"]
        flaky_id = by_name["flaky-node"]["enrollment_id"]
        # mark good-node expired via status endpoint (node-manager)
        st, b = self.call("POST", f"/v1/onboarding/batches/{bid}/items/{good_id}/status",
                          {"status": "expired"}, control=self.control)
        self.assertEqual(st, 200, b)
        # retry through the flaky service (its mint now succeeds on 3rd call)
        out, _ = svc.retry_batch(bid, "control:test")
        by_name2 = {i["display_name"]: i for i in out["items"]}
        self.assertEqual(by_name2["good-node"]["status"], "issued")
        self.assertEqual(by_name2["flaky-node"]["status"], "issued")
        self.assertTrue(by_name2["good-node"]["command"].startswith(COMMAND))
        self.assertIn("--display-name good-node", by_name2["good-node"]["command"])
        # second retry: nothing failed/expired -> no new secret, no re-mint
        out2, _ = svc.retry_batch(bid, "control:test")
        for item in out2["items"]:
            self.assertNotIn("command", item)
            self.assertNotIn("join_url", item)
        self.assertEqual(out2["counts"]["issued"], 2)

    def test_retry_never_remints_connected(self):
        b = self.create_two()
        bid = b["batch_id"]
        item0 = b["items"][0]
        CONNECTED["Node-B"] = True
        # verify connected via Gateway confirmer (FakeIssuer consults CONNECTED)
        st, upd = self.call("POST", f"/v1/onboarding/batches/{bid}/items/{item0['enrollment_id']}/status",
                            {"status": "connected", "node_id": "node-ray"}, control=self.control)
        self.assertEqual(st, 200, upd)
        self.assertEqual(upd["status"], "connected")
        minted_before = self.issuer.minted
        st, retried = self.call("POST", f"/v1/onboarding/batches/{bid}/retry", {}, control=self.control)
        self.assertEqual(st, 200, retried)
        self.assertEqual(self.issuer.minted, minted_before, "connected/issued must not be re-minted")
        c0 = [i for i in retried["items"] if i["enrollment_id"] == item0["enrollment_id"]][0]
        self.assertEqual(c0["status"], "connected")
        self.assertNotIn("command", c0)

    def test_issuer_not_configured_fails_closed_per_item(self):
        store = self.server.store_obj
        svc = OnboardingService(store, None)
        transport, specs = validate_batch_body({"nodes": [{"display_name": "node-a"}]})
        view, _ = svc.create_batch(transport, specs, "control:test")
        self.assertEqual(view["counts"]["failed"], 1)
        self.assertEqual(view["items"][0]["failure_code"], "issuer_not_configured")
        self.assertNotIn("command", view["items"][0])


class TestStatusFlow(OnboardingCase):
    def test_delivered_then_connected_requires_verification(self):
        b = self.create_two()
        bid = b["batch_id"]
        item = b["items"][1]  # Build-Node-03
        eid = item["enrollment_id"]
        # delivered
        st, upd = self.call("POST", f"/v1/onboarding/batches/{bid}/items/{eid}/status",
                            {"status": "delivered"}, control=self.control)
        self.assertEqual(st, 200, upd)
        self.assertEqual(upd["status"], "delivered")
        # connected WITHOUT Gateway confirmation -> 409, state unchanged
        st, err = self.call("POST", f"/v1/onboarding/batches/{bid}/items/{eid}/status",
                            {"status": "connected"}, control=self.control)
        self.assertEqual(st, 409, err)
        self.assertEqual(err["code"], "connected_unverified")
        st, got = self.call("GET", f"/v1/onboarding/batches/{bid}", control=self.control)
        cur = [i for i in got["items"] if i["enrollment_id"] == eid][0]
        self.assertEqual(cur["status"], "delivered")
        # now Gateway confirms -> connected succeeds
        CONNECTED["Build-Node-03"] = True
        st, upd = self.call("POST", f"/v1/onboarding/batches/{bid}/items/{eid}/status",
                            {"status": "connected"}, control=self.control)
        self.assertEqual(st, 200, upd)
        self.assertEqual(upd["status"], "connected")
        self.assertTrue(upd["connected_at"])
        # idempotent replay
        st, upd2 = self.call("POST", f"/v1/onboarding/batches/{bid}/items/{eid}/status",
                             {"status": "connected"}, control=self.control)
        self.assertEqual(st, 200, upd2)
        # connected is terminal: cannot go back to failed
        st, err = self.call("POST", f"/v1/onboarding/batches/{bid}/items/{eid}/status",
                            {"status": "failed"}, control=self.control)
        self.assertEqual(st, 409)

    def test_unknown_status_and_item_rejected(self):
        b = self.create_two()
        st, _ = self.call("POST", f"/v1/onboarding/batches/{b['batch_id']}/items/{b['items'][0]['enrollment_id']}/status",
                          {"status": "banana"}, control=self.control)
        self.assertEqual(st, 400)
        st, _ = self.call("POST", f"/v1/onboarding/batches/{b['batch_id']}/items/oe-nope/status",
                          {"status": "delivered"}, control=self.control)
        self.assertEqual(st, 404)
        st, _ = self.call("POST", "/v1/onboarding/batches/ob-nope/items/oe-nope/status",
                          {"status": "delivered"}, control=self.control)
        self.assertEqual(st, 404)

    def test_status_requires_auth(self):
        b = self.create_two()
        st, _ = self.call("POST", f"/v1/onboarding/batches/{b['batch_id']}/items/{b['items'][0]['enrollment_id']}/status",
                          {"status": "delivered"})
        self.assertEqual(st, 401)

    def test_node_token_can_report_bound_item_only(self):
        node_tok = self.server.register_dev_node("node-ray")
        b = self.create_two()
        bid = b["batch_id"]
        eid = b["items"][0]["enrollment_id"]
        # item is unbound (no node_id at issuance): node-manager binds via
        # verified connected; a node token reporting delivered on an
        # unbound item is allowed only for its own... unbound -> reject 403
        # is NOT required by spec; instead accept delivered (connectivity
        # report) — but a node claiming it IS the item must bind correctly.
        # Our contract: node token may report delivered/failed; connected
        # needs Gateway verification regardless of reporter.
        st, upd = self.call("POST", f"/v1/onboarding/batches/{bid}/items/{eid}/status",
                            {"status": "delivered"}, node=node_tok)
        self.assertEqual(st, 200, upd)
        # connected by node token without verification -> 409
        st, err = self.call("POST", f"/v1/onboarding/batches/{bid}/items/{eid}/status",
                            {"status": "connected", "node_id": "node-ray"}, node=node_tok)
        self.assertEqual(st, 409, err)

    def test_revoke_is_unsupported_not_forged(self):
        b = self.create_two()
        st, rev = self.call("POST", f"/v1/onboarding/batches/{b['batch_id']}/revoke", {}, control=self.control)
        self.assertEqual(st, 200, rev)
        self.assertEqual(rev["revocation"], "unsupported")
        self.assertNotIn("revoked", rev["status"])
        # items remain issued (nothing was forged)
        st, got = self.call("GET", f"/v1/onboarding/batches/{b['batch_id']}", control=self.control)
        self.assertEqual(got["counts"]["issued"], 2)


class TestIssuerCliContract(unittest.TestCase):
    """Subprocess issuer against a *temporary fake* openclaw executable."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.capture = str(Path(self.tmp.name) / "capture.json")

    def test_fixed_argv_and_secret_passthrough(self):
        body = f"""
import json, os, sys
with open({self.capture!r}, "w", encoding="utf-8") as fh:
    json.dump({{"argv": sys.argv[1:], "env_keys": sorted(os.environ.keys())}}, fh)
print(json.dumps({{"joinUrl": {JOIN_URL!r}, "command": {COMMAND!r},
                   "serviceCommand": "svc-cmd", "installedCommand": "inst-cmd"}}))
"""
        binpath = write_fake_cli(self.tmp.name, body)
        os.environ["AGENT_FLEET_CONTROL_TOKEN"] = "must-not-leak-into-child"
        self.addCleanup(lambda: os.environ.pop("AGENT_FLEET_CONTROL_TOKEN", None))
        issuer = SubprocessJoinCodeIssuer(binpath, timeout_seconds=10)
        minted = issuer.mint()
        self.assertEqual(minted["join_url"], JOIN_URL)
        self.assertEqual(minted["command"], COMMAND)
        cap = json.loads(Path(self.capture).read_text(encoding="utf-8"))
        self.assertEqual(cap["argv"][:3], ["devices", "join-code", "--json"])
        self.assertNotIn(";", " ".join(cap["argv"]))
        self.assertFalse(any(k.startswith("AGENT_FLEET_") for k in cap["env_keys"]))

    def test_timeout_is_sanitized(self):
        body = """
import time
time.sleep(30)
"""
        binpath = write_fake_cli(self.tmp.name, body)
        issuer = SubprocessJoinCodeIssuer(binpath, timeout_seconds=1)
        with self.assertRaises(JoinCodeError) as ctx:
            issuer.mint()
        self.assertEqual(ctx.exception.code, "join_code_timeout")
        self.assertNotIn(JOIN_URL, ctx.exception.message)

    def test_nonzero_and_bad_json_do_not_leak(self):
        for body, code in (
            ('import sys; sys.stderr.write("boom ' + JOIN_URL + '\\n"); sys.exit(3)', "join_code_failed"),
            ('print("not-json ' + JOIN_URL + '")', "join_code_invalid_output"),
            ('import json; print(json.dumps({"nope": 1}))', "join_code_invalid_output"),
        ):
            binpath = write_fake_cli(self.tmp.name, body)
            issuer = SubprocessJoinCodeIssuer(binpath, timeout_seconds=10)
            with self.assertRaises(JoinCodeError) as ctx:
                issuer.mint()
            self.assertNotIn(JOIN_URL, ctx.exception.message)
            self.assertNotIn(JOIN_URL, str(ctx.exception))
            if code:
                self.assertEqual(ctx.exception.code, code)

    def test_relative_or_missing_bin_rejected(self):
        with self.assertRaises(ValueError):
            SubprocessJoinCodeIssuer("openclaw")
        with self.assertRaises(ValueError):
            SubprocessJoinCodeIssuer("/nonexistent/openclaw-xyz")
        with self.assertRaises(ValueError):
            SubprocessJoinCodeIssuer("")

    def test_nodes_status_matcher(self):
        payload = {"nodes": [
            {"nodeId": "node-ray", "displayName": "Ray", "connected": True, "approvalState": "approved"},
            {"nodeId": "node-a", "displayName": "A", "connected": True, "approvalState": "pending"},
            {"nodeId": "node-b", "displayName": "B", "connected": False, "approvalState": "approved"},
        ]}
        self.assertTrue(gateway_confirms_connected(payload, node_id="node-ray"))
        self.assertFalse(gateway_confirms_connected(payload, node_id="node-a"))
        self.assertFalse(gateway_confirms_connected(payload, node_id="node-b"))
        self.assertTrue(gateway_confirms_connected(payload, display_name="Ray"))
        self.assertFalse(gateway_confirms_connected(payload, display_name="missing"))
        self.assertFalse(gateway_confirms_connected({}, node_id="node-ray"))
        self.assertFalse(gateway_confirms_connected("junk", node_id="node-ray"))


class TestOpsDelivery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.capture = str(Path(self.tmp.name) / "drop-capture.json")

    def _fake_tailscale(self, exit_code=0):
        body = f"""
import json, os, stat, sys
argv = sys.argv[1:]
# file cp ... --name <name> <tmp> <target>: tmp is second-to-last
dropped = argv[-2] if len(argv) > 2 else ""
mode = None
content = ""
if dropped and os.path.exists(dropped):
    mode = oct(os.stat(dropped).st_mode & 0o777)
    with open(dropped, encoding="utf-8") as fh:
        content = fh.read()
with open({self.capture!r}, "w", encoding="utf-8") as fh:
    json.dump({{"argv": argv, "mode": mode, "content": content,
                "host_env": os.environ.get("AGENT_FLEET_TAILSCALE_BIN", "")}}, fh)
sys.exit({exit_code})
"""
        return write_fake_cli(self.tmp.name, body, name="tailscale-fake")

    def test_write_private_temp_is_0600(self):
        p = write_private_temp("secret-body", suffix=".ps1", dirpath=self.tmp.name)
        try:
            self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")
            self.assertEqual(p.read_text(encoding="utf-8"), "secret-body")
        finally:
            p.unlink()

    def test_render_script_wraps_command(self):
        ps1 = render_script(COMMAND, fmt="ps1", display_name="node-x")
        self.assertIn(COMMAND, ps1)
        self.assertIn("LASTEXITCODE", ps1)
        # Self-delete on BOTH paths + execution-policy note for ps1.
        self.assertIn("Remove-Item -LiteralPath $PSCommandPath -Force", ps1)
        self.assertGreaterEqual(ps1.count("Remove-Item -LiteralPath $PSCommandPath"), 2)
        self.assertIn("ExecutionPolicy Bypass", ps1)
        cmd = render_script(COMMAND, fmt="cmd")
        self.assertIn(COMMAND, cmd)
        self.assertIn("@echo off", cmd)
        # Self-delete on BOTH paths for cmd.
        self.assertIn('del "%~f0"', cmd)
        self.assertGreaterEqual(cmd.count('del "%~f0"'), 2)
        # The one-time command itself is never echoed back by the wrapper.
        for rendered in (ps1, cmd):
            self.assertNotIn(f"echo {COMMAND}", rendered)
            self.assertNotIn(f"Write-Host {COMMAND}", rendered)

    def test_deliver_success_temp_deleted_argv_fixed(self):
        fake = self._fake_tailscale(0)
        result = deliver_item(COMMAND, "demo-pc", enrollment_id="oe-1",
                              display_name="Ray", fmt="ps1",
                              tailscale_bin=fake, tmp_dir=self.tmp.name)
        self.assertEqual(result["status"], "delivered")
        cap = json.loads(Path(self.capture).read_text(encoding="utf-8"))
        # Real Taildrop argv: tailscale file cp --verbose --update-interval 0
        # --name <name> <tmp> <target>  (verified against installed CLI).
        self.assertEqual(cap["argv"][:6],
                         ["file", "cp", "--verbose", "--update-interval", "0", "--name"])
        # Filename embeds enrollment_id + per-delivery unique nonce, so a
        # retry can never collide with an earlier delivery of the old URL.
        fname = cap["argv"][6]
        self.assertTrue(fname.startswith("oe-1-"), fname)
        self.assertTrue(fname.endswith(".ps1"), fname)
        self.assertRegex(fname, r"^oe-1-\d+-[0-9a-f]{12}\.ps1$")
        dropped = cap["argv"][7]
        self.assertEqual(cap["argv"][8], "demo-pc")
        self.assertEqual(cap["mode"], "0o600")
        self.assertIn(COMMAND, cap["content"])
        self.assertFalse(Path(dropped).exists(), "temp script must be deleted after delivery")
        # no other temp files left behind
        leftovers = [p.name for p in Path(self.tmp.name).iterdir()
                     if p.name.startswith("af-onboard-")]
        self.assertEqual(leftovers, [])

    def test_retry_delivery_filenames_differ(self):
        # Regression: retrying the same enrollment must NOT reuse the same
        # Taildrop filename, or the receiver may run the stale script
        # (holding the previous one-time join URL) instead of the new one.
        fake = self._fake_tailscale(0)
        names = []
        for _ in range(3):
            deliver_item(COMMAND, "demo-pc", enrollment_id="oe-retry",
                         fmt="cmd", tailscale_bin=fake, tmp_dir=self.tmp.name)
            cap = json.loads(Path(self.capture).read_text(encoding="utf-8"))
            names.append(cap["argv"][6])
        self.assertEqual(len(set(names)), 3, names)
        for n in names:
            self.assertTrue(n.startswith("oe-retry-"), n)
            self.assertTrue(n.endswith(".cmd"), n)
        # The pure helper with pinned nonce/epoch is deterministic.
        a = _delivery_filename("oe-retry", ".cmd", nonce="abc123", epoch=1700000000.0)
        b = _delivery_filename("oe-retry", ".cmd", nonce="def456", epoch=1700000000.0)
        self.assertNotEqual(a, b)
        self.assertEqual(a, "oe-retry-1700000000000-abc123.cmd")

    def test_deliver_failure_still_deletes_and_sanitizes(self):
        fake = self._fake_tailscale(7)
        with self.assertRaises(TailscaleDropError) as ctx:
            deliver_item(COMMAND, "demo-pc", fmt="cmd", tailscale_bin=fake,
                         tmp_dir=self.tmp.name)
        self.assertEqual(ctx.exception.code, "drop_failed")
        self.assertNotIn(COMMAND, ctx.exception.message)
        leftovers = [p.name for p in Path(self.tmp.name).iterdir()
                     if p.name.startswith("af-onboard-")]
        self.assertEqual(leftovers, [])

    def test_deliver_batch_partial_and_missing_command(self):
        fake = self._fake_tailscale(0)
        out = deliver_batch([
            {"enrollment_id": "oe-1", "display_name": "a", "target": "host-a", "command": COMMAND},
            {"enrollment_id": "oe-2", "display_name": "b", "target": "host-b"},  # no command
            {"enrollment_id": "oe-3", "display_name": "c", "command": COMMAND},  # no target
        ], fmt="ps1", tailscale_bin=fake, tmp_dir=self.tmp.name)
        self.assertEqual(out["total"], 3)
        self.assertEqual(out["delivered"], 1)
        self.assertEqual(out["failed"], 2)
        codes = {i["enrollment_id"]: i.get("code") for i in out["items"]}
        self.assertEqual(codes["oe-2"], "drop_no_command")
        self.assertEqual(codes["oe-3"], "drop_invalid_target")
        raw = json.dumps(out)
        self.assertNotIn(COMMAND, raw)
        self.assertNotIn(JOIN_URL, raw)

    def test_invalid_targets_rejected(self):
        for bad in ("host; rm -rf /", "host && evil", "host name", "host$(id)", "", "a" * 200):
            with self.assertRaises(TailscaleDropError):
                sanitize_target(bad)

    def test_target_trailing_colon_allowed_only_at_end(self):
        # tailscale file cp REQUIRES a trailing colon on the target.
        self.assertEqual(sanitize_target("100.64.0.128:"), "100.64.0.128:")
        self.assertEqual(sanitize_target("demo-pc:"), "demo-pc:")
        self.assertEqual(sanitize_target("user@demo-pc:"), "user@demo-pc:")
        # No colon remains valid (normalized by caller if needed).
        self.assertEqual(sanitize_target("100.64.0.128"), "100.64.0.128")
        self.assertEqual(sanitize_target("demo-pc"), "demo-pc")

    def test_target_colon_misuse_and_injection_rejected(self):
        for bad in ("100.64.0.128:1234",      # port-like middle colon
                    "100.64.0.128::",          # doubled trailing colon
                    ":100.64.0.128",          # leading colon
                    "ho:st:",                    # middle colon even with trailing
                    "user@ho:st",
                    "host:; rm -rf /",
                    "host: && evil",
                    "host :",
                    "host:`id`",
                    "host: | sh"):
            with self.assertRaises(TailscaleDropError, msg=bad):
                sanitize_target(bad)

    def test_deliver_with_colon_target_passes_through(self):
        fake = self._fake_tailscale(0)
        result = deliver_item(COMMAND, "100.64.0.128:", enrollment_id="oe-9",
                              fmt="ps1", tailscale_bin=fake, tmp_dir=self.tmp.name)
        self.assertEqual(result["status"], "delivered")
        self.assertEqual(result["target"], "100.64.0.128:")
        cap = json.loads(Path(self.capture).read_text(encoding="utf-8"))
        self.assertEqual(cap["argv"][-1], "100.64.0.128:")

    def test_missing_binary_fails_closed_and_cleans_up(self):
        with self.assertRaises(TailscaleDropError) as ctx:
            deliver_item(COMMAND, "demo-pc", fmt="ps1",
                         tailscale_bin="/nonexistent/tailscale-xyz",
                         tmp_dir=self.tmp.name)
        self.assertEqual(ctx.exception.code, "drop_binary_missing")
        leftovers = [p.name for p in Path(self.tmp.name).iterdir()
                     if p.name.startswith("af-onboard-")]
        self.assertEqual(leftovers, [])


class TestDisplayNameInCommand(unittest.TestCase):
    def test_appended_when_gateway_omits_it(self):
        out = ensure_display_name("openclaw connect https://gw/j/code --service", "Ray PC")
        self.assertTrue(out.endswith('--display-name "Ray PC"'), out)
        out2 = ensure_display_name("openclaw connect https://gw/j/code --service", "Build-Node-03")
        self.assertTrue(out2.endswith("--display-name Build-Node-03"), out2)

    def test_not_duplicated_when_present(self):
        cmd = "openclaw connect https://gw/j/code --service --display-name Existing"
        self.assertEqual(ensure_display_name(cmd, "Ray"), cmd)

    def test_unsafe_name_left_unchanged(self):
        cmd = "openclaw connect https://gw/j/code --service"
        self.assertEqual(ensure_display_name(cmd, 'bad"name'), cmd)
        self.assertEqual(ensure_display_name(cmd, ""), cmd)


class TestValidationUnit(unittest.TestCase):
    def test_validate_batch_body_defaults_and_caps(self):
        transport, specs = validate_batch_body(
            {"nodes": [{"display_name": "node-a", "node_id": "node-a",
                        "labels": ["shanghai", "gpu"]}]})
        self.assertEqual(transport, "manual")
        self.assertEqual(specs[0]["transport"], "manual")
        self.assertEqual(specs[0]["labels"], ["shanghai", "gpu"])
        with self.assertRaises(ApiError):
            validate_batch_body({"nodes": [{"display_name": "x"}] * (MAX + 1)})
        with self.assertRaises(ApiError):
            validate_batch_body({"nodes": [{"display_name": "ok", "node_id": "bad id!"}]})
        with self.assertRaises(ApiError):
            validate_batch_body({"nodes": [{"display_name": "ok", "token": "secret"}]})


if __name__ == "__main__":
    unittest.main()
