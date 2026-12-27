"""ADR-0006 node agent status heartbeat tests.

All control-plane and CLI interactions here are local and fake: an
in-process control-plane server plus temporary fake ``openclaw`` scripts.
No real node, Gateway, database, or credential is touched.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_fleet.app import create_server  # noqa: E402
from agent_fleet.store import card_hash  # noqa: E402
from agent_fleet_adapter.adapter import NodeAdapter  # noqa: E402
from agent_fleet_adapter.client import AuthError, Client, ControlPlaneError, TransientError  # noqa: E402
from agent_fleet_adapter.config import AdapterConfig, normalize_status_agent_map  # noqa: E402
from agent_fleet_adapter.executor import DemoNoopExecutor, ExecutionOutcome, Executor  # noqa: E402
from agent_fleet_adapter.status_reporter import (  # noqa: E402
    LocalListError,
    StatusReporter,
    build_local_list_argv,
    compute_targets,
    list_local_agents,
    make_local_session_activity_loader,
    parse_local_agent_ids,
    scan_local_active_sessions,
    write_token_file_atomically,
)
from agent_fleet_adapter._win_hidden import hidden_console_popen_kwargs  # noqa: E402


def make_card(agent_id, node_id="node-a", status="offline"):
    card = {
        "agent_id": agent_id, "node_id": node_id, "mode": "dedicated",
        "capabilities": ["research"], "memory_scope": "node-local",
        "status": status, "version": "card-v1",
        "updated_at": "2026-01-01T00:00:00Z", "display_name": "Agent " + agent_id,
    }
    card["card_hash"] = card_hash(card)
    return card


def task_req(idem, agent_id="nodeb-main", node_id="node-a"):
    return {
        "idempotency_key": idem, "mode": "dedicated",
        "target": {"node_id": node_id, "agent_id": agent_id,
                   "required_capabilities": ["research"]},
        "input": {"prompt": "hello"}, "acceptance": ["returns summary"],
        "budget": {"time_limit_seconds": 120, "token_limit": 1000},
        "permission_scope": ["tasks.create", "tasks.read"],
    }


class StatusCase(unittest.TestCase):
    def setUp(self):
        # Isolate every spawned --once/periodic subprocess from host
        # env leakage and pin local-session scans to an empty temp root
        # (production wiring scans ~/.openclaw/agents by default; tests
        # must never light cards from the developer machine's sessions).
        self._env_backup = dict(os.environ)
        os.environ["AGENT_FLEET_STATUS_SESSIONS_ROOT"] = ""
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["AGENT_FLEET_STATUS_SESSIONS_ROOT"] = str(Path(self.tmp.name) / "no-sessions")
        self.empty_sessions_root = os.environ["AGENT_FLEET_STATUS_SESSIONS_ROOT"]
        self.server = create_server(host="127.0.0.1", port=0, db_path=":memory:",
                                    lease_seconds=300)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.control = self.server.dev_tokens["control"]
        self.node_tok = self.server.register_dev_node("node-a")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env_backup)
        self.server.shutdown()
        self.server.server_close()
        try:
            self.server.store_obj.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def call(self, method, path, body=None, token=None):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw or "{}")
            except Exception:
                return e.code, {"raw": raw}

    def register_card(self, agent_id, status="offline"):
        st, body = self.call("POST", "/v1/agents", make_card(agent_id, status=status),
                             token=self.control)
        self.assertEqual(st, 201, body)

    def card(self, agent_id):
        st, body = self.call("GET", f"/v1/agents/{agent_id}", token=self.control)
        self.assertEqual(st, 200, body)
        return body

    def audit_types(self):
        with self.server.store_obj.lock:
            rows = self.server.store_obj.conn.execute(
                "SELECT type FROM audit ORDER BY seq").fetchall()
        return [r["type"] for r in rows]

    def write_fake_cli(self, body=None, name="openclaw"):
        if body is None:
            body = (
                "import json\n"
                "print(json.dumps([{'id': 'main'}, {'id': 'coder'}]))\n"
            )
        path = Path(self.tmp.name) / name
        path.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return str(path)

    def make_cfg(self, fake_bin=None, status_enabled=True, agent_map=None, node_token=None):
        return AdapterConfig.from_env({
            "control_url": self.base,
            "node_token": node_token or self.node_tok,
            "node_id": "node-a",
            "capabilities": ("research",),
            "db_path": str(Path(self.tmp.name) / "adapter.db"),
            "poll_interval_seconds": 0.05,
            "request_timeout_seconds": 5.0,
            "max_tasks_per_claim": 5,
            "backoff_base_seconds": 0.05,
            "backoff_max_seconds": 0.5,
            "status_enabled": status_enabled,
            "status_agent_map": agent_map if agent_map is not None else {"main": "nodeb-main"},
            "status_interval_seconds": 0.05,
            "status_openclaw_bin": fake_bin or "",
        })

    def wait_until(self, fn, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = fn()
            if value:
                return value
            time.sleep(0.05)
        return None


class TestMappingAndLocalList(StatusCase):
    def test_compute_targets_only_mapped_and_present(self):
        agent_map = (("main", "nodeb-main"), ("ghost", "nodeb-coder"))
        targets, missing = compute_targets(agent_map, {"main", "coder"}, set())
        # Idle mapped+present is standby (online); only an active card
        # is busy.  Missing mapped card is offline.
        self.assertEqual(targets, {"nodeb-main": "online", "nodeb-coder": "offline"})
        self.assertEqual(missing, ["nodeb-coder"])
        targets, _ = compute_targets(agent_map, {"main"}, {"nodeb-main"})
        self.assertEqual(targets, {"nodeb-main": "busy", "nodeb-coder": "offline"})
        # Unmapped actives are ignored entirely.
        targets, missing = compute_targets(agent_map, {"main"}, {"nodeb-unmapped"})
        self.assertEqual(targets, {"nodeb-main": "online", "nodeb-coder": "offline"})
        self.assertNotIn("nodeb-unmapped", targets)

    def test_mapping_validation(self):
        self.assertEqual(normalize_status_agent_map('{"main":"nodeb-main"}'),
                         (("main", "nodeb-main"),))
        for bad in ('not-json', '[]', '{}', '{"main":"bad id"}',
                    '{"main":"nodeb-main","coder":"nodeb-main"}',
                    '{"main/evil":"nodeb-main"}'):
            with self.assertRaises(RuntimeError):
                normalize_status_agent_map(bad)
        with self.assertRaises(RuntimeError):
            AdapterConfig.from_env({
                "node_token": "x" * 20, "node_id": "node-a",
                "status_enabled": True, "status_agent_map": {},
            })

    def test_parse_local_agent_ids_rejects_malformed(self):
        self.assertEqual(parse_local_agent_ids([{"id": "main"}, {"id": "coder"}]),
                         frozenset({"main", "coder"}))
        self.assertEqual(parse_local_agent_ids({"agents": [{"agentId": "main"}]}),
                         frozenset({"main"}))
        for bad in (None, {}, [{"name": "display only"}], [{"id": ""}], ["main"]):
            with self.assertRaises(LocalListError):
                parse_local_agent_ids(bad)

    def test_fixed_argv_shell_false_and_env_stripped(self):
        argv_log = Path(self.tmp.name) / "argv.json"
        env_log = Path(self.tmp.name) / "env.json"
        fake = self.write_fake_cli(
            "import json, os, sys\n"
            "open(os.environ['FAKE_ARGV_LOG'], 'w').write(json.dumps(sys.argv))\n"
            "open(os.environ['FAKE_ENV_LOG'], 'w').write(json.dumps(dict(os.environ)))\n"
            "print(json.dumps([{'id': 'main'}]))\n"
        )
        old = dict(os.environ)
        try:
            os.environ["FAKE_ARGV_LOG"] = str(argv_log)
            os.environ["FAKE_ENV_LOG"] = str(env_log)
            os.environ["AGENT_FLEET_NODE_TOKEN"] = secrets.token_urlsafe(20)
            ids = list_local_agents(fake, timeout_seconds=5)
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(ids, frozenset({"main"}))
        self.assertEqual(json.loads(argv_log.read_text()), [fake, "agents", "list", "--json"])
        child_env = json.loads(env_log.read_text())
        self.assertFalse(any(k.startswith("AGENT_FLEET_") for k in child_env))
        self.assertEqual(build_local_list_argv(fake), [fake, "agents", "list", "--json"])

    def test_status_probe_uses_shared_openclaw_prefix(self):
        """Workstation-C: broken openclaw.cmd -> probe must run [node.exe, openclaw.mjs]."""
        prefix = (r"C:\openclaw-2\npm-global\node_modules\openclaw\openclaw.mjs",)
        fake = self.write_fake_cli(
            "import json, sys\n"
            "open(sys.argv[0] + '.argv', 'w').write(json.dumps(sys.argv))\n"
            "print(json.dumps([{'id': 'main'}]))\n"
        )
        self.assertEqual(
            build_local_list_argv(fake, prefix),
            [fake, prefix[0], "agents", "list", "--json"])
        ids = list_local_agents(fake, prefix=prefix, timeout_seconds=5)
        self.assertEqual(ids, frozenset({"main"}))
        logged = json.loads(Path(fake + ".argv").read_text())
        self.assertEqual(logged, [fake, prefix[0], "agents", "list", "--json"])

    def test_config_reads_status_probe_prefix_fail_closed(self):
        raw = json.dumps([r"C:\openclaw-2\npm-global\node_modules\openclaw\openclaw.mjs"])
        with mock.patch.dict(os.environ, {"AGENT_FLEET_OPENCLAW_PREFIX_JSON": raw}):
            cfg = AdapterConfig.from_env({"node_token": "x" * 20, "node_id": "node-a"})
        self.assertEqual(cfg.status_openclaw_prefix, tuple(json.loads(raw)))
        with mock.patch.dict(os.environ, {"AGENT_FLEET_OPENCLAW_PREFIX_JSON": ""}):
            cfg = AdapterConfig.from_env({"node_token": "x" * 20, "node_id": "node-a"})
        self.assertEqual(cfg.status_openclaw_prefix, ())
        for bad in ("not-json", "[1]", json.dumps(["a\nb"])):
            with mock.patch.dict(os.environ, {"AGENT_FLEET_OPENCLAW_PREFIX_JSON": bad}):
                with self.assertRaises(RuntimeError):
                    AdapterConfig.from_env({"node_token": "x" * 20, "node_id": "node-a"})

    def test_local_list_failures_are_sanitized_codes(self):
        marker = "RAW-CLI-MARKER-SHOULD-NOT-APPEAR"
        bad_json = self.write_fake_cli(
            f"print({marker!r})\n", name="bad-json")
        with self.assertRaises(LocalListError) as cm:
            list_local_agents(bad_json, timeout_seconds=5)
        self.assertEqual(cm.exception.code, "local_list_invalid_json")
        self.assertNotIn(marker, str(cm.exception))

        nonzero = self.write_fake_cli(
            f"import sys\nprint({marker!r})\nsys.exit(3)\n", name="nonzero")
        with self.assertRaises(LocalListError) as cm:
            list_local_agents(nonzero, timeout_seconds=5)
        self.assertEqual(cm.exception.code, "local_list_exit_nonzero")
        self.assertNotIn(marker, str(cm.exception))

        slow = self.write_fake_cli(
            "import time\ntime.sleep(2)\nprint('[]')\n", name="slow")
        with self.assertRaises(LocalListError) as cm:
            list_local_agents(slow, timeout_seconds=0.2)
        self.assertEqual(cm.exception.code, "local_list_timeout")

        big = self.write_fake_cli(
            "print('[' + ' ' * 5000 + ']')\n", name="big")
        with self.assertRaises(LocalListError) as cm:
            list_local_agents(big, timeout_seconds=5, max_output_bytes=100)
        self.assertEqual(cm.exception.code, "local_list_output_too_large")


class TestReporterBehaviour(StatusCase):
    def test_reports_only_mapped_present_cards(self):
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        reporter = StatusReporter(
            Client(self.base, self.node_tok, 5.0), "node-a",
            {"main": "nodeb-main", "ghost": "nodeb-coder"},
            lister=lambda: {"main", "coder"})
        summary = reporter.sync_once()
        self.assertEqual(summary["reported"], [
            {"agent_id": "nodeb-coder", "status": "offline"},
            {"agent_id": "nodeb-main", "status": "online"},
        ])
        self.assertEqual(summary["missing"], ["nodeb-coder"])
        # Idle mapped agent is standby (online), not offline.
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        self.assertEqual(self.card("nodeb-coder")["status"], "offline")
        # Unmapped local "coder" is never auto-registered.
        st, listing = self.call("GET", "/v1/agents?limit=200", token=self.control)
        self.assertEqual(st, 200)
        self.assertEqual({a["agent_id"] for a in listing["items"]},
                         {"nodeb-main", "nodeb-coder"})

    def test_missing_local_mapped_cards_calibrate_online_and_busy_to_offline(self):
        # Idle present card -> online (standby); missing mapped cards
        # that were online/busy in the control plane -> offline.
        self.register_card("nodeb-coder", status="online")
        self.register_card("nodeb-other", status="busy")
        self.register_card("nodeb-main", status="offline")
        reporter = StatusReporter(
            Client(self.base, self.node_tok, 5.0), "node-a",
            {"main": "nodeb-main", "ghost": "nodeb-coder", "ghost2": "nodeb-other"},
            lister=lambda: {"main"})
        summary = reporter.sync_once()
        self.assertEqual(summary["missing"], ["nodeb-coder", "nodeb-other"])
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        self.assertEqual(self.card("nodeb-coder")["status"], "offline")
        self.assertEqual(self.card("nodeb-other")["status"], "offline")

    def test_local_list_failure_never_changes_any_card_status(self):
        self.register_card("nodeb-main", status="online")
        self.register_card("nodeb-coder", status="busy")
        marker = "RAW-CLI-MARKER-SHOULD-NOT-APPEAR"
        bad = self.write_fake_cli(f"print({marker!r})\n", name="bad-list")
        reporter = StatusReporter(
            Client(self.base, self.node_tok, 5.0), "node-a",
            {"main": "nodeb-main", "ghost": "nodeb-coder"},
            openclaw_bin=bad, interval_seconds=0.05)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            summary = reporter.sync_once()
        self.assertEqual(summary["reported"], [])
        # A failed local list must not batch-change any status.
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        self.assertEqual(self.card("nodeb-coder")["status"], "busy")
        logs = buf.getvalue()
        self.assertIn("local_list_failed", logs)
        self.assertIn("code=local_list_invalid_json", logs)
        self.assertNotIn(marker, logs)
        self.assertNotIn(self.node_tok, logs)

    def test_transient_failure_logged_and_retried_next_cycle(self):
        self.register_card("nodeb-main")

        class FlakyClient:
            def __init__(self, base, node_tok):
                self.calls = []
                self.fail = True
                self.real = Client(base, node_tok, 5.0)

            def patch_agent_status(self, agent_id, status, observed_at):
                self.calls.append((agent_id, status))
                if self.fail:
                    self.fail = False
                    raise TransientError(503, "unavailable", "backend down")
                return self.real.patch_agent_status(agent_id, status, observed_at)

        client = FlakyClient(self.base, self.node_tok)
        reporter = StatusReporter(client, "node-a", {"main": "nodeb-main"},
                                  lister=lambda: {"main"}, interval_seconds=0.05)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            first = reporter.sync_once()
            second = reporter.sync_once()
        self.assertEqual(len(first["failed"]), 1)
        self.assertEqual(second["reported"],
                         [{"agent_id": "nodeb-main", "status": "online"}])
        self.assertEqual(client.calls, [("nodeb-main", "online"), ("nodeb-main", "online")])
        logs = buf.getvalue()
        self.assertIn("heartbeat_transient", logs)
        self.assertIn("code=unavailable", logs)
        self.assertNotIn("backend down", logs)
        # Idle agent is standby online (the retry PATCHes online, not offline).
        self.assertEqual(self.card("nodeb-main")["status"], "online")

    def test_transient_retry_in_periodic_loop_active_busy(self):
        # Active busy is re-reported each cycle (advancing observed_at),
        # so a transient failure is retried until it lands as busy.
        self.register_card("nodeb-main")

        class RetryClient:
            def __init__(self, base, node_tok):
                self.calls = []
                self.real = Client(base, node_tok, 5.0)

            def patch_agent_status(self, agent_id, status, observed_at):
                self.calls.append((agent_id, status))
                if len(self.calls) == 1:
                    raise TransientError(0, "network_error", "down")
                return self.real.patch_agent_status(agent_id, status, observed_at)

        client = RetryClient(self.base, self.node_tok)
        reporter = StatusReporter(client, "node-a", {"main": "nodeb-main"},
                                  lister=lambda: {"main"}, interval_seconds=0.01)
        reporter.set_active_cards({"nodeb-main"})
        thread = threading.Thread(target=reporter.run_forever, daemon=True)
        thread.start()
        ok = self.wait_until(lambda: self.card("nodeb-main")["status"] == "busy", timeout=5)
        reporter.stop()
        thread.join(timeout=5)
        self.assertTrue(ok)
        self.assertEqual(client.calls[0], ("nodeb-main", "busy"))
        self.assertEqual(client.calls[1], ("nodeb-main", "busy"))
        self.assertEqual(self.card("nodeb-main")["status"], "offline")

    def test_auth_failure_backs_off_and_only_stop_exits(self):
        self.register_card("nodeb-main")

        class AuthClient:
            def __init__(self):
                self.calls = []

            def patch_agent_status(self, agent_id, status, observed_at):
                self.calls.append((agent_id, status))
                raise AuthError(401, "invalid_node_token", "credential rejected")

        client = AuthClient()
        reporter = StatusReporter(client, "node-a", {"main": "nodeb-main"},
                                  lister=lambda: {"main"}, interval_seconds=0.01,
                                  auth_backoff_base_seconds=0.05,
                                  auth_backoff_max_seconds=0.1)
        buf = io.StringIO()
        thread = threading.Thread(target=reporter.run_forever, daemon=True)
        with contextlib.redirect_stderr(buf):
            thread.start()
            self.assertTrue(self.wait_until(lambda: reporter.auth_failed, timeout=5))
            self.assertTrue(thread.is_alive())  # backoff retry, not permanent exit
            reporter.stop()
            thread.join(timeout=5)
        logs = buf.getvalue()
        self.assertFalse(thread.is_alive())
        self.assertTrue(reporter.auth_failed)
        self.assertEqual(reporter.auth_error, (401, "invalid_node_token"))
        self.assertGreaterEqual(len(client.calls), 1)
        self.assertIn("AUTH_FAILED", logs)
        self.assertIn("status=401", logs)
        self.assertIn("code=invalid_node_token", logs)
        self.assertNotIn("credential rejected", logs)
        self.assertEqual(self.card("nodeb-main")["status"], "offline")

    def test_real_401_auth_error_surfaces(self):
        self.register_card("nodeb-main")
        bad_tok = secrets.token_urlsafe(20)
        reporter = StatusReporter(Client(self.base, bad_tok, 5.0), "node-a",
                                  {"main": "nodeb-main"}, lister=lambda: {"main"})
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with self.assertRaises(AuthError):
                reporter.sync_once()
        self.assertTrue(reporter.auth_failed)
        self.assertIn("AUTH_FAILED", buf.getvalue())
        self.assertNotIn(bad_tok, buf.getvalue())

    def test_offline_on_normal_stop(self):
        self.register_card("nodeb-main")
        reporter = StatusReporter(
            Client(self.base, self.node_tok, 5.0), "node-a",
            {"main": "nodeb-main"}, lister=lambda: {"main"}, interval_seconds=0.01)
        self.assertEqual(reporter.sync_once()["reported"][0]["status"], "online")
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        thread = threading.Thread(target=reporter.run_forever,
                                  kwargs={"initial_sync": False}, daemon=True)
        thread.start()
        time.sleep(0.03)
        reporter.stop()
        thread.join(timeout=5)
        self.assertTrue(reporter.offline_sent)
        self.assertEqual(self.card("nodeb-main")["status"], "offline")

    def test_offline_best_effort_is_not_repeated_once_sent(self):
        class CountingClient:
            def __init__(self):
                self.calls = []

            def patch_agent_status(self, agent_id, status, observed_at):
                self.calls.append((agent_id, status))

        client = CountingClient()
        reporter = StatusReporter(client, "node-a", {"main": "nodeb-main"},
                                  lister=lambda: {"main"})
        reporter.sync_once()  # initial: idle -> online (standby) once
        reporter.report_offline_best_effort()  # stop: offline (all mapped)
        reporter.report_offline_best_effort()  # second call: no-op once sent
        offline_calls = [c for c in client.calls if c[1] == "offline"]
        # 1 stop-time offline; never repeated after that.
        self.assertEqual(len(offline_calls), 1)
        self.assertEqual(client.calls, [("nodeb-main", "online"), ("nodeb-main", "offline")])


class TestAdapterIntegration(StatusCase):
    def test_initial_sync_reports_active_busy_and_idle_online(self):
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        reporter = StatusReporter(
            Client(self.base, self.node_tok, 5.0), "node-a",
            {"main": "nodeb-main", "coder": "nodeb-coder"},
            lister=lambda: {"main", "coder"})
        reporter.set_active_cards({"nodeb-main"})
        summary = reporter.sync_once()
        self.assertEqual(summary["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "busy"},
        ])
        self.assertEqual(self.card("nodeb-main")["status"], "busy")
        self.assertEqual(self.card("nodeb-coder")["status"], "online")

    def test_idle_online_and_active_busy_repeat_each_cycle(self):
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")

        class CountingClient:
            def __init__(self, base, node_tok):
                self.calls = []
                self.real = Client(base, node_tok, 5.0)

            def patch_agent_status(self, agent_id, status, observed_at):
                self.calls.append((agent_id, status))
                return self.real.patch_agent_status(agent_id, status, observed_at)

        client = CountingClient(self.base, self.node_tok)
        reporter = StatusReporter(
            client, "node-a", {"main": "nodeb-main", "coder": "nodeb-coder"},
            lister=lambda: {"main", "coder"}, interval_seconds=0.01)
        reporter.set_active_cards({"nodeb-main"})
        first = reporter.sync_once()
        self.assertEqual(len(first["reported"]), 2)  # initial full report
        second = reporter.sync_once()
        # Idle nodeb-coder (online/standby) repeats every cycle like busy:
        # that keeps status_observed_at fresh so the node is never
        # misjudged adapter_stale while idle.  The store de-duplicates
        # the agent.status audit (change-only), so this is not log spam.
        self.assertEqual(second["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "busy"},
        ])
        third = reporter.sync_once()
        self.assertEqual(third["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "busy"},
        ])
        coder_calls = [c for c in client.calls if c[0] == "nodeb-coder"]
        main_calls = [c for c in client.calls if c[0] == "nodeb-main"]
        self.assertEqual(coder_calls, [("nodeb-coder", "online")] * 3)
        self.assertEqual(len(main_calls), 3)  # busy repeats every cycle

    def test_task_started_finished_transitions_report_immediately(self):
        self.register_card("nodeb-main")
        reporter = StatusReporter(
            Client(self.base, self.node_tok, 5.0), "node-a",
            {"main": "nodeb-main"}, lister=lambda: {"main"}, interval_seconds=60)
        summary = reporter.sync_once()
        self.assertEqual(summary["reported"],
                         [{"agent_id": "nodeb-main", "status": "online"}])
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        started = reporter.task_started("nodeb-main")
        self.assertEqual(started["reported"],
                         [{"agent_id": "nodeb-main", "status": "busy"}])
        self.assertEqual(self.card("nodeb-main")["status"], "busy")
        finished = reporter.task_finished("nodeb-main")
        self.assertEqual(finished["reported"],
                         [{"agent_id": "nodeb-main", "status": "online"}])
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        # Standby online repeats every cycle (freshness), like busy.
        again = reporter.sync_once()
        self.assertEqual(again["reported"],
                         [{"agent_id": "nodeb-main", "status": "online"}])

    def test_failed_busy_to_online_transition_retried_next_cycle(self):
        # A failed task_finished PATCH must not mark last-reported
        # online; the next cycle retries the transition.
        self.register_card("nodeb-main")

        class FlakyFinishClient:
            def __init__(self, base, node_tok):
                self.calls = []
                self.fail_offline = False
                self.real = Client(base, node_tok, 5.0)

            def patch_agent_status(self, agent_id, status, observed_at):
                self.calls.append((agent_id, status))
                if self.fail_offline and status == "online":
                    self.fail_offline = False
                    raise TransientError(503, "unavailable", "down")
                return self.real.patch_agent_status(agent_id, status, observed_at)

        client = FlakyFinishClient(self.base, self.node_tok)
        reporter = StatusReporter(client, "node-a", {"main": "nodeb-main"},
                                  lister=lambda: {"main"}, interval_seconds=0.01)
        reporter.task_started("nodeb-main")
        self.assertEqual(self.card("nodeb-main")["status"], "busy")
        client.fail_offline = True
        finished = reporter.task_finished("nodeb-main")
        self.assertEqual(finished["reported"], [])
        self.assertEqual(len(finished["failed"]), 1)
        self.assertEqual(self.card("nodeb-main")["status"], "busy")  # not yet online
        retry = reporter.sync_once()
        self.assertEqual(retry["reported"],
                         [{"agent_id": "nodeb-main", "status": "online"}])
        self.assertEqual(self.card("nodeb-main")["status"], "online")

    def test_idle_online_repeat_keeps_observed_at_fresh_without_audit_spam(self):
        # Standby (online) re-reports every cycle like busy, advancing
        # status_observed_at (adapter_last_seen freshness), while the
        # store writes an agent.status audit only on a real change.
        self.register_card("nodeb-main")  # registration status: offline
        reporter = StatusReporter(
            Client(self.base, self.node_tok, 5.0), "node-a",
            {"main": "nodeb-main"}, lister=lambda: {"main"})
        def observed():
            with self.server.store_obj.lock:
                row = self.server.store_obj.conn.execute(
                    "SELECT status_observed_at FROM agents WHERE agent_id=?",
                    ("nodeb-main",)).fetchone()
            return row["status_observed_at"]
        def status_audits():
            return [t for t in self.audit_types() if t == "agent.status"]
        first = reporter.sync_once()
        self.assertEqual(first["reported"],
                         [{"agent_id": "nodeb-main", "status": "online"}])
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        seen1 = observed()
        self.assertTrue(seen1)
        self.assertEqual(len(status_audits()), 1)  # offline -> online: audited
        time.sleep(0.02)
        second = reporter.sync_once()
        self.assertEqual(second["reported"],
                         [{"agent_id": "nodeb-main", "status": "online"}])
        seen2 = observed()
        self.assertTrue(seen2)
        self.assertGreater(seen2, seen1)  # freshness advanced on repeat
        self.assertEqual(len(status_audits()), 1)  # repeat: no new audit
        reporter.sync_once()
        self.assertEqual(len(status_audits()), 1)

    def test_store_audits_agent_status_only_on_change(self):
        # Direct store-level contract: every update refreshes status +
        # status_observed_at, but agent.status audit fires only when
        # the status value actually changes.
        self.register_card("nodeb-main", status="online")
        store = self.server.store_obj
        def audits():
            with store.lock:
                rows = store.conn.execute(
                    "SELECT COUNT(*) c FROM audit WHERE type='agent.status'").fetchone()
            return rows["c"]
        def obs():
            with store.lock:
                return store.conn.execute(
                    "SELECT status_observed_at FROM agents WHERE agent_id='nodeb-main'"
                ).fetchone()["status_observed_at"]
        base_audits = audits()
        store.update_agent_status("nodeb-main", "online",
                                  "2026-01-01T00:00:01Z", "node-a")
        self.assertEqual(audits(), base_audits)  # no change -> no audit
        self.assertEqual(obs(), "2026-01-01T00:00:01Z")  # freshness still updated
        store.update_agent_status("nodeb-main", "online",
                                  "2026-01-01T00:00:02Z", "node-a")
        self.assertEqual(audits(), base_audits)
        self.assertEqual(obs(), "2026-01-01T00:00:02Z")
        store.update_agent_status("nodeb-main", "busy",
                                  "2026-01-01T00:00:03Z", "node-a")
        self.assertEqual(audits(), base_audits + 1)  # change -> audited
        store.update_agent_status("nodeb-main", "busy",
                                  "2026-01-01T00:00:04Z", "node-a")
        self.assertEqual(audits(), base_audits + 1)
        store.update_agent_status("nodeb-main", "offline",
                                  "2026-01-01T00:00:05Z", "node-a")
        self.assertEqual(audits(), base_audits + 2)

    def test_busy_cleared_by_set_active_cards_recalibrates_to_online(self):
        # Restart calibration: a fresh reporter has empty memory, so an
        # empty active set reports online (standby) even if control
        # plane has busy; online then repeats each cycle for freshness.
        self.register_card("nodeb-main", status="busy")
        reporter = StatusReporter(
            Client(self.base, self.node_tok, 5.0), "node-a",
            {"main": "nodeb-main"}, lister=lambda: {"main"})
        summary = reporter.sync_once()
        self.assertEqual(summary["reported"],
                         [{"agent_id": "nodeb-main", "status": "online"}])
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        self.assertEqual(reporter.sync_once()["reported"],
                         [{"agent_id": "nodeb-main", "status": "online"}])

    def test_busy_offline_transition(self):
        self.register_card("nodeb-main")
        fake = self.write_fake_cli()
        task = self.call("POST", "/v1/tasks", task_req("idem-status-busy1"),
                         token=self.control)[1]
        started = threading.Event()
        release = threading.Event()

        class BlockingExecutor(Executor):
            name = "status-blocking"

            def execute(self, task, is_cancelled):
                started.set()
                while not release.wait(timeout=0.1):
                    if is_cancelled():
                        return ExecutionOutcome(ok=False, stopped=True)
                return ExecutionOutcome(ok=True, result_ref="result://demo/status")

        adapter = NodeAdapter(self.make_cfg(fake_bin=fake), executor=BlockingExecutor())
        thread = threading.Thread(target=adapter.run_forever, daemon=True)
        try:
            thread.start()
            self.assertTrue(started.wait(timeout=10), "executor never started")
            busy = self.wait_until(lambda: self.card("nodeb-main")["status"] == "busy")
            self.assertTrue(busy, "card never became busy")
            release.set()
            done = self.wait_until(lambda: self.call(
                "GET", f"/v1/tasks/{task['task_id']}", token=self.control)[1]["state"] == "done")
            self.assertTrue(done, "task never completed")
            online = self.wait_until(lambda: self.card("nodeb-main")["status"] == "online")
            self.assertTrue(online, "card never returned to online (standby) after task")
        finally:
            release.set()
            adapter.stop()
            thread.join(timeout=5)
            adapter.close()

    def test_restart_with_empty_active_set_recalibrates_busy_to_online(self):
        self.register_card("nodeb-main", status="busy")
        fake = self.write_fake_cli()
        adapter = NodeAdapter(self.make_cfg(fake_bin=fake))
        try:
            adapter.step_once()
            self.assertEqual(self.card("nodeb-main")["status"], "online")
        finally:
            adapter.close()

    def test_step_driven_stop_sends_best_effort_offline(self):
        self.register_card("nodeb-main")
        fake = self.write_fake_cli()
        adapter = NodeAdapter(self.make_cfg(fake_bin=fake))
        adapter.step_once()
        # Idle mapped agent calibrates to online (standby) on first sync.
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        adapter.stop()
        adapter.close()
        self.assertEqual(self.card("nodeb-main")["status"], "offline")

    def test_disabled_status_keeps_old_adapter_behaviour(self):
        self.register_card("nodeb-main")
        task = self.call("POST", "/v1/tasks", task_req("idem-status-off01"),
                         token=self.control)[1]
        adapter = NodeAdapter(self.make_cfg(status_enabled=False))
        try:
            self.assertIsNone(adapter.status_reporter)
            adapter.step_once()
            done = self.wait_until(lambda: self.call(
                "GET", f"/v1/tasks/{task['task_id']}", token=self.control)[1]["state"] == "done")
            self.assertTrue(done)
            self.assertEqual(self.card("nodeb-main")["status"], "offline")
        finally:
            adapter.close()


class TestTokenSelfRefresh(StatusCase):
    """Credential self-refresh: token file, atomic write, periodic loop."""

    def issue_persisted(self, ttl=3600):
        # create_node_credential requires the node to be registered (an
        # AgentCard on node-a must exist); several callers register one
        # anyway, so make this helper self-sufficient and idempotent.
        try:
            st, body = self.call("GET", "/v1/agents/nodeb-main", token=self.control)
            if st != 200:
                self.register_card("nodeb-main")
        except Exception:
            self.register_card("nodeb-main")
        st, b = self.call("POST", "/v1/nodes/node-a/credentials",
                          {"ttl_seconds": ttl}, token=self.control)
        self.assertEqual(st, 201, b)
        return b

    def token_file(self, content=None, name="node.token"):
        p = Path(self.tmp.name) / name
        if content is not None:
            p.write_text(content, encoding="utf-8")
        return p

    # -- Client -------------------------------------------------------------
    def test_client_set_token_and_refresh(self):
        issued = self.issue_persisted()
        client = Client(self.base, issued["token"], 5.0)
        before = client._token
        resp = client.refresh_credential(600)
        self.assertEqual(resp["node_id"], "node-a")
        self.assertNotEqual(resp["token"], before)
        client.set_token(resp["token"])
        self.assertEqual(client._token, resp["token"])
        # New token works for node calls.
        st, _ = self.call("PATCH", "/v1/agents/nodeb-main/status",
                          {"status": "online", "observed_at": "2027-01-01T00:00:00Z"},
                          token=resp["token"]) if False else (None, None)
        # (card not registered here; claim is the node-auth probe)
        st, b = self.call("POST", "/v1/node/tasks/claim",
                          {"node_id": "node-a", "capabilities": [], "max_tasks": 1},
                          token=client._token)
        self.assertEqual(st, 200, b)
        # Invalid arguments fail locally without leaking anything.
        for bad in (0, 59, 604801, "900", True):
            with self.assertRaises(ValueError):
                client.refresh_credential(bad)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            client.set_token("")

    # -- Config / token file ------------------------------------------------
    def test_config_reads_token_file_when_env_empty(self):
        issued = self.issue_persisted()
        tf = self.token_file(issued["token"] + "\n")
        saved = {k: os.environ.get(k) for k in
                 ("AGENT_FLEET_NODE_TOKEN", "AGENT_FLEET_NODE_TOKEN_FILE",
                  "AGENT_FLEET_STATUS_TOKEN_REFRESH_SECONDS", "AGENT_FLEET_NODE_ID")}
        try:
            os.environ.pop("AGENT_FLEET_NODE_TOKEN", None)
            os.environ.pop("AGENT_FLEET_STATUS_TOKEN_REFRESH_SECONDS", None)
            os.environ["AGENT_FLEET_NODE_TOKEN_FILE"] = str(tf)
            os.environ["AGENT_FLEET_NODE_ID"] = "node-a"
            cfg = AdapterConfig.from_env({"db_path": ":memory:"})
            self.assertEqual(cfg.node_token, issued["token"])
            self.assertEqual(cfg.node_token_file, str(tf))
            self.assertEqual(cfg.status_token_refresh_seconds, 1800.0)
            self.assertNotIn(issued["token"], repr(cfg))
            # Env token wins over file when both are set.
            os.environ["AGENT_FLEET_NODE_TOKEN"] = "env-token-value"
            cfg2 = AdapterConfig.from_env({"db_path": ":memory:"})
            self.assertEqual(cfg2.node_token, "env-token-value")
            # Refresh interval must be > 0 (and a valid float).
            os.environ["AGENT_FLEET_STATUS_TOKEN_REFRESH_SECONDS"] = "0"
            with self.assertRaises(RuntimeError) as cm:
                AdapterConfig.from_env({"db_path": ":memory:"})
            self.assertIn("AGENT_FLEET_STATUS_TOKEN_REFRESH_SECONDS", str(cm.exception))
            os.environ["AGENT_FLEET_STATUS_TOKEN_REFRESH_SECONDS"] = "not-a-number"
            with self.assertRaises(RuntimeError):
                AdapterConfig.from_env({"db_path": ":memory:"})
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_config_token_file_missing_or_empty_errors_sanitized(self):
        missing = Path(self.tmp.name) / "does-not-exist.token"
        with self.assertRaises(RuntimeError) as cm:
            AdapterConfig.from_env({
                "db_path": ":memory:", "node_id": "node-a", "node_token": "",
                "node_token_file": str(missing),
            })
        self.assertIn("AGENT_FLEET_NODE_TOKEN", str(cm.exception))
        empty = self.token_file("  \n", name="empty.token")
        with self.assertRaises(RuntimeError) as cm:
            AdapterConfig.from_env({
                "db_path": ":memory:", "node_id": "node-a", "node_token": "",
                "node_token_file": str(empty),
            })
        self.assertIn("AGENT_FLEET_NODE_TOKEN_FILE", str(cm.exception))

    def test_atomic_token_file_write_and_mode(self):
        tf = self.token_file("old-token\n")
        write_token_file_atomically(str(tf), "new-token-value")
        self.assertEqual(tf.read_text(encoding="utf-8"), "new-token-value\n")
        self.assertFalse((Path(self.tmp.name) / "node.token.tmp-" + str(os.getpid())).exists()
                         if False else any(p.name.startswith("node.token.tmp-") for p in Path(self.tmp.name).iterdir()))
        if os.name != "nt":
            self.assertEqual(tf.stat().st_mode & 0o777, 0o600)
        # Overwrite an existing file atomically (rename over).
        write_token_file_atomically(str(tf), "second-token")
        self.assertEqual(tf.read_text(encoding="utf-8"), "second-token\n")

    # -- Reporter refresh behaviour ------------------------------------------
    def test_periodic_refresh_on_start_uses_new_token(self):
        self.register_card("nodeb-main")
        issued = self.issue_persisted()
        tf = self.token_file(issued["token"] + "\n")
        client = Client(self.base, issued["token"], 5.0)
        reporter = StatusReporter(
            client, "node-a", {"main": "nodeb-main"}, lister=lambda: {"main"},
            interval_seconds=0.05, token_file=str(tf), token_refresh_seconds=0.05)
        # Active busy is the only lit state; use it to prove the refreshed
        # token actually drives heartbeat PATCHes.
        reporter.set_active_cards({"nodeb-main"})
        buf = io.StringIO()
        thread = threading.Thread(target=reporter.run_forever, daemon=True)
        with contextlib.redirect_stderr(buf):
            thread.start()
            ok = self.wait_until(lambda: self.card("nodeb-main")["status"] == "busy", timeout=5)
            reporter.stop()
            thread.join(timeout=10)
        self.assertTrue(ok)
        # Token file now holds a NEW token == the client's current token,
        # and that token is a valid persisted credential for node-a.
        on_disk = tf.read_text(encoding="utf-8").strip()
        self.assertTrue(on_disk)
        self.assertNotEqual(on_disk, issued["token"])
        self.assertEqual(client._token, on_disk)
        st, b = self.call("POST", "/v1/node/tasks/claim",
                          {"node_id": "node-a", "capabilities": [], "max_tasks": 1}, token=on_disk)
        self.assertEqual(st, 200, b)
        logs = buf.getvalue()
        self.assertNotIn(issued["token"], logs)
        self.assertNotIn(on_disk, logs)
        # At least one refresh audit event, without secrets.
        with self.server.store_obj.lock:
            rows = self.server.store_obj.conn.execute(
                "SELECT type,payload FROM audit WHERE type='node_credential.refreshed'").fetchall()
        self.assertGreaterEqual(len(rows), 1)
        payload = " ".join(r["payload"] or "" for r in rows)
        self.assertNotIn(on_disk, payload)
        self.assertNotIn(issued["token"], payload)

    def test_once_never_refreshes(self):
        self.register_card("nodeb-main")
        issued = self.issue_persisted()
        tf = self.token_file(issued["token"] + "\n")
        client = Client(self.base, issued["token"], 5.0)
        reporter = StatusReporter(
            client, "node-a", {"main": "nodeb-main"}, lister=lambda: {"main"},
            token_file=str(tf), token_refresh_seconds=0.01)
        summary = reporter.sync_once()
        # --once with no active task: idle mapped agent reports online (standby).
        self.assertEqual(summary["reported"], [{"agent_id": "nodeb-main", "status": "online"}])
        self.assertEqual(tf.read_text(encoding="utf-8"), issued["token"] + "\n")
        self.assertEqual(client._token, issued["token"])
        with self.server.store_obj.lock:
            n = self.server.store_obj.conn.execute(
                "SELECT COUNT(*) c FROM audit WHERE type='node_credential.refreshed'").fetchone()["c"]
        self.assertEqual(n, 0)

    def test_refresh_transient_failure_keeps_old_token_and_continues(self):
        self.register_card("nodeb-main")
        issued = self.issue_persisted()
        tf = self.token_file(issued["token"] + "\n")

        class FlakyRefreshClient:
            def __init__(self, real):
                self.real = real
                self.refresh_calls = 0
                self.token = None

            def refresh_credential(self, ttl_seconds=3600):
                self.refresh_calls += 1
                if self.refresh_calls == 1:
                    raise TransientError(503, "unavailable", "backend down with secret marker")
                return self.real.refresh_credential(ttl_seconds)

            def set_token(self, token):
                self.token = token
                return self.real.set_token(token)

            def patch_agent_status(self, *a):
                return self.real.patch_agent_status(*a)

        fake = FlakyRefreshClient(Client(self.base, issued["token"], 5.0))
        reporter = StatusReporter(
            fake, "node-a", {"main": "nodeb-main"}, lister=lambda: {"main"},
            interval_seconds=0.05, token_file=str(tf), token_refresh_seconds=0.05)
        reporter.set_active_cards({"nodeb-main"})
        buf = io.StringIO()
        thread = threading.Thread(target=reporter.run_forever, daemon=True)
        with contextlib.redirect_stderr(buf):
            thread.start()
            ok = self.wait_until(lambda: self.card("nodeb-main")["status"] == "busy", timeout=5)
            # Later cycles refresh successfully and rotate the file.
            ok2 = self.wait_until(
                lambda: tf.read_text(encoding="utf-8").strip() != issued["token"], timeout=5)
            reporter.stop()
            thread.join(timeout=10)
        self.assertTrue(ok)
        self.assertTrue(ok2)
        self.assertFalse(reporter.auth_failed)
        logs = buf.getvalue()
        self.assertIn("token_refresh_transient", logs)
        self.assertIn("code=unavailable", logs)
        self.assertNotIn("backend down", logs)
        self.assertNotIn(issued["token"], logs)
        self.assertNotIn(tf.read_text(encoding="utf-8").strip(), logs)

    def test_refresh_auth_failure_backs_off_then_stop_exits(self):
        self.register_card("nodeb-main")
        issued = self.issue_persisted()
        tf = self.token_file(issued["token"] + "\n")

        class AuthRefreshClient:
            def __init__(self):
                self.refresh_calls = 0
                self.patch_calls = []

            def refresh_credential(self, ttl_seconds=604800):
                self.refresh_calls += 1
                raise AuthError(401, "unauthorized", "credential rejected with marker")

            def set_token(self, token):
                raise AssertionError("set_token must not be called")

            def patch_agent_status(self, agent_id, status, observed_at):
                self.patch_calls.append((agent_id, status))

        fake = AuthRefreshClient()
        reporter = StatusReporter(
            fake, "node-a", {"main": "nodeb-main"}, lister=lambda: {"main"},
            interval_seconds=0.05, token_file=str(tf), token_refresh_seconds=0.05,
            auth_backoff_base_seconds=0.05, auth_backoff_max_seconds=0.1)
        buf = io.StringIO()
        thread = threading.Thread(target=reporter.run_forever, daemon=True)
        with contextlib.redirect_stderr(buf):
            thread.start()
            self.assertTrue(self.wait_until(lambda: reporter.auth_failed, timeout=5))
            self.assertTrue(thread.is_alive())  # retrying with backoff, not exited
            reporter.stop()
            thread.join(timeout=5)
        logs = buf.getvalue()
        self.assertFalse(thread.is_alive())
        self.assertTrue(reporter.auth_failed)
        self.assertEqual(reporter.auth_error, (401, "unauthorized"))
        self.assertGreaterEqual(fake.refresh_calls, 1)
        self.assertEqual(fake.patch_calls, [])  # stopped before any heartbeat/offline
        self.assertEqual(tf.read_text(encoding="utf-8"), issued["token"] + "\n")
        self.assertIn("AUTH_FAILED", logs)
        self.assertIn("code=unauthorized", logs)
        self.assertNotIn("credential rejected", logs)
        self.assertNotIn(issued["token"], logs)

    def test_main_periodic_auth_failure_stays_alive_until_killed(self):
        # Drive main() (no --once) with a revoked persisted credential and a
        # token file: refresh gets 401 -> the process must NOT exit on its
        # own (it backs off and retries); we terminate it and check the
        # redacted AUTH_FAILED line instead of an exit code.
        self.register_card("nodeb-main")
        fake_bin = self.write_fake_cli()
        issued = self.issue_persisted()
        tf = self.token_file(issued["token"] + "\n")
        st, _ = self.call("POST", f"/v1/node/credentials/{issued['credential_id']}/revoke",
                          {}, token=self.control)
        self.assertEqual(st, 200)
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": str(ROOT / "src"),
            "AGENT_FLEET_CONTROL_URL": self.base,
            "AGENT_FLEET_NODE_ID": "node-a",
            "AGENT_FLEET_ADAPTER_DB": str(Path(self.tmp.name) / "cli-refresh.db"),
            "AGENT_FLEET_STATUS_ENABLED": "1",
            "AGENT_FLEET_STATUS_AGENT_MAP": json.dumps({"main": "nodeb-main"}),
            "AGENT_FLEET_STATUS_INTERVAL_SECONDS": "30",
            "AGENT_FLEET_STATUS_TOKEN_REFRESH_SECONDS": "1800",
            "AGENT_FLEET_STATUS_OPENCLAW_BIN": fake_bin,
            "AGENT_FLEET_NODE_TOKEN_FILE": str(tf),
        })
        env.pop("AGENT_FLEET_NODE_TOKEN", None)
        proc = subprocess.Popen(
            [sys.executable, "-m", "agent_fleet_adapter.status_reporter"],
            cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        try:
            # Still alive after the first 401 (backoff, not exit).
            time.sleep(2)
            self.assertIsNone(proc.poll())
        finally:
            proc.terminate()
            try:
                stdout, stderr = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate(timeout=10)
        self.assertIn("AUTH_FAILED", stderr)
        self.assertNotIn(issued["token"], stdout + stderr)

    def test_adapter_passes_token_file_settings(self):
        self.register_card("nodeb-main")
        fake = self.write_fake_cli()
        issued = self.issue_persisted()
        tf = self.token_file(issued["token"] + "\n")
        cfg = AdapterConfig.from_env({
            "control_url": self.base, "node_token": "", "node_id": "node-a",
            "capabilities": ("research",), "db_path": str(Path(self.tmp.name) / "adapter-refresh.db"),
            "poll_interval_seconds": 0.05, "request_timeout_seconds": 5.0,
            "max_tasks_per_claim": 1, "backoff_base_seconds": 0.05, "backoff_max_seconds": 0.5,
            "status_enabled": True, "status_agent_map": {"main": "nodeb-main"},
            "status_interval_seconds": 0.05, "status_openclaw_bin": fake,
            "node_token_file": str(tf), "status_token_refresh_seconds": 0.05,
        })
        adapter = NodeAdapter(cfg)
        try:
            self.assertIsNotNone(adapter.status_reporter)
            self.assertEqual(adapter.status_reporter.token_file, str(tf))
            self.assertEqual(adapter.status_reporter.token_refresh_seconds, 0.05)
            # run_forever refreshes before its initial sync; the token file
            # must rotate to a fresh, working token.
            thread = threading.Thread(target=adapter.run_forever, daemon=True)
            thread.start()
            ok = self.wait_until(
                lambda: tf.read_text(encoding="utf-8").strip() not in ("", issued["token"]), timeout=5)
            adapter.stop()
            thread.join(timeout=10)
            adapter.close()
        finally:
            try:
                adapter.close()
            except Exception:
                pass
        self.assertTrue(ok)
        self.assertEqual(self.card("nodeb-main")["status"], "offline")


class TestLedgerActiveLighting(StatusCase):
    """Ledger-backed lighting: the standalone reporter (no NodeAdapter)
    lights cards from GET /v1/node/tasks/active, and an unreadable ledger
    skips the sync instead of greying a busy agent (ADR-0006).  All local:
    in-process control plane + fake local agent listers, no real nodes."""

    SECRET_INPUT = "LEDGER-INPUT-MARKER-SHOULD-NOT-LEAK"

    def claim(self, idem, token=None, node_id="node-a", agent_id="nodeb-main"):
        req = task_req(idem, agent_id=agent_id, node_id=node_id)
        req["input"] = {"prompt": self.SECRET_INPUT}
        st, task = self.call("POST", "/v1/tasks", req, token=self.control)
        self.assertEqual(st, 202, task)
        tok = token or self.node_tok
        st, claimed = self.call(
            "POST", "/v1/node/tasks/claim",
            {"node_id": node_id, "capabilities": ["research"], "max_tasks": 5},
            token=tok)
        self.assertEqual(st, 200, claimed)
        return task, claimed["tasks"]

    def running_task(self, idem):
        task, claimed = self.claim(idem)
        mine = [t for t in claimed if t["task_id"] == task["task_id"]]
        self.assertEqual(len(mine), 1, claimed)
        fence = mine[0]["lease"]["fencing_token"]
        st, body = self.call("POST", f"/v1/tasks/{task['task_id']}/running",
                             {"fencing_token": fence}, token=self.node_tok)
        self.assertEqual(st, 200, body)
        return task, fence

    def make_ledger_reporter(self, client=None, loader=None, agent_map=None):
        client = client or Client(self.base, self.node_tok, 5.0)
        return StatusReporter(
            client, "node-a",
            agent_map or {"main": "nodeb-main", "coder": "nodeb-coder"},
            lister=lambda: {"main", "coder"}, interval_seconds=0.05,
            active_task_loader=loader if loader is not None else client.get_active_tasks)

    # -- Control-plane endpoint ---------------------------------------------
    def test_active_endpoint_requires_node_bearer_and_scopes_to_owner(self):
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        _task, _fence = self.running_task("idem-ledger-auth01")
        other_tok = self.server.register_dev_node("node-b")
        # No token -> 401; control token -> 401 on the node route.
        st, _ = self.call("GET", "/v1/node/tasks/active")
        self.assertEqual(st, 401)
        st, _ = self.call("GET", "/v1/node/tasks/active", token=self.control)
        self.assertEqual(st, 401)
        # Another node's bearer sees none of node-a's tasks (no leak).
        st, body = self.call("GET", "/v1/node/tasks/active", token=other_tok)
        self.assertEqual(st, 200, body)
        self.assertEqual(body["tasks"], [])

    def test_active_endpoint_assignments_and_no_input_leak(self):
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        task, fence = self.running_task("idem-ledger-leak01")
        st, body = self.call("GET", "/v1/node/tasks/active", token=self.node_tok)
        self.assertEqual(st, 200, body)
        self.assertEqual(len(body["tasks"]), 1)
        entry = body["tasks"][0]
        self.assertEqual(entry["task_id"], task["task_id"])
        self.assertEqual(entry["state"], "running")
        self.assertEqual(entry["agent_id"], "nodeb-main")
        self.assertEqual(entry["fencing_token"], fence)
        self.assertNotIn("input", entry)
        raw = json.dumps(body)
        self.assertNotIn(self.SECRET_INPUT, raw)
        self.assertNotIn("prompt", raw)
        # Store-level read is equally minimal.
        store_tasks = self.server.store_obj.list_node_active_tasks("node-a")
        self.assertEqual(store_tasks, [entry])
        self.assertEqual(self.server.store_obj.list_node_active_tasks("node-b"), [])

    def test_active_endpoint_state_filter_and_generic_agent_none(self):
        self.register_card("nodeb-main")
        # pending (never claimed) -> excluded.
        st, pending = self.call("POST", "/v1/tasks",
                                task_req("idem-ledger-pend01"), token=self.control)
        self.assertEqual(st, 202, pending)
        # generic running task with no target agent -> agent_id None.
        gen = {
            "idempotency_key": "idem-ledger-gen01", "mode": "generic",
            "target": {"required_capabilities": ["research"]},
            "input": {"prompt": self.SECRET_INPUT},
            "acceptance": ["returns summary"],
            "budget": {"time_limit_seconds": 120},
            "permission_scope": ["tasks.create", "tasks.read"],
        }
        st, gtask = self.call("POST", "/v1/tasks", gen, token=self.control)
        self.assertEqual(st, 202, gtask)
        # Both still pending -> active endpoint is empty.
        st, body = self.call("GET", "/v1/node/tasks/active", token=self.node_tok)
        self.assertEqual(st, 200)
        self.assertEqual(body["tasks"], [])
        st, claimed = self.call(
            "POST", "/v1/node/tasks/claim",
            {"node_id": "node-a", "capabilities": ["research"], "max_tasks": 5},
            token=self.node_tok)
        self.assertEqual(st, 200, claimed)
        mine = [t for t in claimed["tasks"] if t["task_id"] == gtask["task_id"]]
        self.assertEqual(len(mine), 1, claimed)
        # The dedicated pending task was claimed too (same capabilities):
        # both are active now; the generic one has agent_id None.
        st, body = self.call("GET", "/v1/node/tasks/active", token=self.node_tok)
        self.assertEqual(st, 200, body)
        by_id = {t["task_id"]: t for t in body["tasks"]}
        self.assertEqual(set(by_id), {gtask["task_id"], pending["task_id"]})
        self.assertIsNone(by_id[gtask["task_id"]]["agent_id"])
        self.assertEqual(by_id[gtask["task_id"]]["state"], "leased")
        self.assertEqual(by_id[pending["task_id"]]["agent_id"], "nodeb-main")
        self.assertNotIn(self.SECRET_INPUT, json.dumps(body))
        # Completing the task removes it from the active set.
        fence = mine[0]["lease"]["fencing_token"]
        st, _ = self.call("POST", f"/v1/tasks/{gtask['task_id']}/running",
                          {"fencing_token": fence}, token=self.node_tok)
        self.assertEqual(st, 200)
        st, _ = self.call("POST", f"/v1/tasks/{gtask['task_id']}/result",
                          {"fencing_token": fence, "result_ref": "result://demo/gen"},
                          token=self.node_tok)
        self.assertEqual(st, 200)
        st, body = self.call("GET", "/v1/node/tasks/active", token=self.node_tok)
        self.assertEqual(st, 200)
        remaining = {t["task_id"] for t in body["tasks"]}
        self.assertNotIn(gtask["task_id"], remaining)  # done -> excluded
        self.assertEqual(remaining, {pending["task_id"]})

    # -- Client --------------------------------------------------------------
    def test_client_get_active_tasks_and_error_taxonomy(self):
        self.register_card("nodeb-main")
        _task, _fence = self.running_task("idem-ledger-client1")
        client = Client(self.base, self.node_tok, 5.0)
        tasks = client.get_active_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["agent_id"], "nodeb-main")
        self.assertNotIn("input", tasks[0])
        self.assertNotIn(self.SECRET_INPUT, json.dumps(tasks))
        # Auth taxonomy: bad token -> AuthError.
        bad = Client(self.base, secrets.token_urlsafe(20), 5.0)
        with self.assertRaises(AuthError):
            bad.get_active_tasks()
        # Transient taxonomy: unreachable base -> TransientError(0).
        dead = Client("http://127.0.0.1:1", self.node_tok, 0.5)
        with self.assertRaises(TransientError) as cm:
            dead.get_active_tasks()
        self.assertEqual(cm.exception.status, 0)

    def test_client_get_active_tasks_rejects_malformed_envelope(self):
        # A broken envelope must fail closed (ControlPlaneError), never be
        # read as "no active tasks".
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"unexpected": []}).encode()

        client = Client(self.base, self.node_tok, 5.0)
        orig = client._call
        client._call = lambda *a, **k: {"unexpected": []}  # type: ignore[method-assign]
        try:
            with self.assertRaises(ControlPlaneError) as cm:
                client.get_active_tasks()
            self.assertEqual(cm.exception.code, "invalid_active_tasks_response")
            client._call = lambda *a, **k: ["not-a-dict"]  # type: ignore[method-assign]
            with self.assertRaises(ControlPlaneError):
                client.get_active_tasks()
        finally:
            client._call = orig  # type: ignore[method-assign]

    # -- Reporter with ledger loader -----------------------------------------
    def test_reporter_lights_from_ledger_then_standby_after_task_ends(self):
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        task, fence = self.running_task("idem-ledger-light1")
        reporter = self.make_ledger_reporter()
        # Standalone reporter: in-memory active set is empty, yet the
        # ledger task lights nodeb-main busy; idle coder stays online (standby).
        self.assertEqual(reporter.active_cards(), set())
        summary = reporter.sync_once()
        self.assertEqual(summary["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "busy"},
        ])
        self.assertEqual(summary["failed"], [])
        self.assertEqual(self.card("nodeb-main")["status"], "busy")
        self.assertEqual(self.card("nodeb-coder")["status"], "online")
        # Task ends in the ledger -> next sync returns nodeb-main to
        # standby (busy->online); coder's online repeats for freshness.
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                          {"fencing_token": fence, "result_ref": "result://demo/ledger"},
                          token=self.node_tok)
        self.assertEqual(st, 200)
        summary2 = reporter.sync_once()
        self.assertEqual(summary2["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "online"},
        ])
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        self.assertEqual(reporter.sync_once()["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "online"},
        ])

    def test_reporter_ledger_union_ignores_unmapped_and_agentless(self):
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        _task, _fence = self.running_task("idem-ledger-union1")  # nodeb-main
        loader = lambda: [  # noqa: E731 - fake ledger payload
            {"task_id": "t1", "state": "running", "agent_id": "nodeb-main",
             "fencing_token": 9},
            {"task_id": "t2", "state": "leased", "agent_id": "nodeb-unmapped",
             "fencing_token": 10},
            {"task_id": "t3", "state": "cancelling", "agent_id": None,
             "fencing_token": 11},
        ]
        reporter = self.make_ledger_reporter(loader=loader)
        summary = reporter.sync_once()
        # nodeb-main busy via the loader entry; nodeb-coder idle online;
        # unmapped/agentless entries light nothing.
        self.assertEqual(summary["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "busy"},
        ])
        self.assertEqual(self.card("nodeb-main")["status"], "busy")

    def test_reporter_loader_failure_never_greys_busy(self):
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        task, fence = self.running_task("idem-ledger-fail01")
        state = {"mode": "ok"}

        def loader():
            if state["mode"] == "ok":
                client = Client(self.base, self.node_tok, 5.0)
                return client.get_active_tasks()
            if state["mode"] == "transient":
                raise TransientError(503, "unavailable", "backend down marker")
            return {"not": "a list"}

        reporter = self.make_ledger_reporter(loader=loader)
        first = reporter.sync_once()
        self.assertEqual(first["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "busy"},
        ])
        self.assertEqual(self.card("nodeb-main")["status"], "busy")
        # Ledger unreadable: sync skipped, busy preserved, no PATCH at all.
        state["mode"] = "transient"
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            skipped = reporter.sync_once()
        self.assertEqual(skipped["reported"], [])
        self.assertEqual(skipped["failed"], [{"code": "active_loaders_unavailable"}])
        self.assertEqual(self.card("nodeb-main")["status"], "busy")
        logs = buf.getvalue()
        self.assertIn("active_tasks_transient", logs)
        self.assertIn("code=unavailable", logs)
        self.assertNotIn("backend down", logs)
        self.assertNotIn(self.node_tok, logs)
        # Malformed (non-list) loader result: same fail-closed skip.
        state["mode"] = "malformed"
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            skipped2 = reporter.sync_once()
        self.assertEqual(skipped2["reported"], [])
        self.assertEqual(skipped2["failed"], [{"code": "active_loaders_unavailable"}])
        self.assertEqual(self.card("nodeb-main")["status"], "busy")
        self.assertIn("invalid_active_tasks_response", buf.getvalue())
        # Ledger readable again and task done -> standby transition lands.
        st, _ = self.call("POST", f"/v1/tasks/{task['task_id']}/result",
                          {"fencing_token": fence, "result_ref": "result://demo/fail"},
                          token=self.node_tok)
        self.assertEqual(st, 200)
        state["mode"] = "ok"
        recovered = reporter.sync_once()
        self.assertEqual(recovered["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "online"},
        ])
        self.assertEqual(self.card("nodeb-main")["status"], "online")

    def test_reporter_malformed_loader_entries_never_grey(self):
        self.register_card("nodeb-main")
        reporter = self.make_ledger_reporter(
            loader=lambda: [{"task_id": "t", "state": "running",
                             "agent_id": 42, "fencing_token": 1}])
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            summary = reporter.sync_once()
        self.assertEqual(summary["reported"], [])
        self.assertEqual(summary["failed"], [{"code": "active_loaders_unavailable"}])
        self.assertIn("invalid_active_tasks_response", buf.getvalue())
        # Card untouched by the malformed sync (still registration default).
        self.assertEqual(self.card("nodeb-main")["status"], "offline")
        # Non-dict entries fail closed the same way.
        reporter2 = self.make_ledger_reporter(loader=lambda: ["nodeb-main"])
        summary2 = reporter2.sync_once()
        self.assertEqual(summary2["failed"], [{"code": "active_loaders_unavailable"}])

    def test_reporter_loader_auth_error_stops(self):
        self.register_card("nodeb-main")

        def loader():
            raise AuthError(403, "forbidden", "credential rejected marker")

        reporter = self.make_ledger_reporter(loader=loader)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with self.assertRaises(AuthError):
                reporter.sync_once()
        self.assertTrue(reporter.auth_failed)
        self.assertEqual(reporter.auth_error, (403, "forbidden"))
        logs = buf.getvalue()
        self.assertIn("AUTH_FAILED", logs)
        self.assertIn("code=forbidden", logs)
        self.assertNotIn("credential rejected", logs)
        self.assertNotIn(self.node_tok, logs)

    def test_adapter_wires_ledger_loader_by_default(self):
        # NodeAdapter-constructed reporter must carry the ledger loader;
        # a step_once on a claimed running task lights the card busy.
        self.register_card("nodeb-main")
        fake = self.write_fake_cli()
        _task, _fence = self.running_task("idem-ledger-adapt1")
        adapter = NodeAdapter(self.make_cfg(fake_bin=fake))
        try:
            self.assertIsNotNone(adapter.status_reporter)
            self.assertIsNotNone(adapter.status_reporter._active_task_loader)
            summary = adapter.status_reporter.sync_once()
            self.assertEqual(summary["failed"], [])
            self.assertEqual(self.card("nodeb-main")["status"], "busy")
        finally:
            adapter.close()

    def test_once_with_ledger_task_lights_busy_and_keeps_tokenfile_untouched(self):
        # The standalone --once path lights from the ledger (this is the
        # resident status_reporter entry point) and still never refreshes.
        self.register_card("nodeb-main")
        _task, _fence = self.running_task("idem-ledger-once1")
        fake_bin = self.write_fake_cli()
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": str(ROOT / "src"),
            "AGENT_FLEET_CONTROL_URL": self.base,
            "AGENT_FLEET_NODE_TOKEN": self.node_tok,
            "AGENT_FLEET_NODE_ID": "node-a",
            "AGENT_FLEET_ADAPTER_DB": str(Path(self.tmp.name) / "ledger-once.db"),
            "AGENT_FLEET_STATUS_ENABLED": "1",
            "AGENT_FLEET_STATUS_AGENT_MAP": json.dumps({"main": "nodeb-main"}),
            "AGENT_FLEET_STATUS_INTERVAL_SECONDS": "30",
            "AGENT_FLEET_STATUS_OPENCLAW_BIN": fake_bin,
        })
        result = subprocess.run(
            [sys.executable, "-m", "agent_fleet_adapter.status_reporter", "--once"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.card("nodeb-main")["status"], "busy")
        self.assertNotIn(self.node_tok, result.stdout + result.stderr)
        self.assertNotIn(self.SECRET_INPUT, result.stdout + result.stderr)


class TestLocalSessionLighting(StatusCase):
    """Local-session lighting (owner clarification; truthfulness
    correction 2026-12-23): a node working independently lights its
    mapped card from read-only metadata in <agent>/agent/
    openclaw-agent.sqlite, but ONLY while demonstrably active --
    explicit working status within the running window (default 120m),
    or None/empty status within the short unknown window (default 2m,
    on updated_at/last_activity_at only).  Terminal statuses and
    cron/internal-session-effects sessions NEVER light, and
    last_interaction_at alone never lights.  Union with the
    ledger/in-memory sets; loader failure skips the sync, never greys.
    All local: temp session roots + temp sqlite files, no real nodes,
    no chat/transcript content ever written or read."""

    MARKER = "LOCAL-SESSION-MARKER-SHOULD-NEVER-BE-READ"

    def _sessions_root(self):
        root = Path(self.tmp.name) / "sessions"
        root.mkdir(exist_ok=True)
        return root

    def _write_session_db(self, root, agent_id, rows, corrupt=False):
        agent_dir = Path(root) / agent_id / "agent"
        agent_dir.mkdir(parents=True, exist_ok=True)
        db_path = agent_dir / "openclaw-agent.sqlite"
        if corrupt:
            db_path.write_bytes(b"not-a-sqlite-database" + self.MARKER.encode())
            return db_path
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "CREATE TABLE session_nodes ("
                "session_key TEXT, status TEXT, updated_at INTEGER, "
                "last_interaction_at INTEGER, last_activity_at INTEGER, "
                "archived_at INTEGER, "
                "entry_json TEXT, transcript TEXT, input TEXT)")
            for i, row in enumerate(rows):
                conn.execute(
                    "INSERT INTO session_nodes VALUES (?,?,?,?,?,?,?,?,?)",
                    (row.get("session_key", "agent:%s:main" % agent_id),
                     row.get("status"), row.get("updated_at"),
                     row.get("last_interaction_at"),
                     row.get("last_activity_at"), row.get("archived_at"),
                     row.get("entry_json", self.MARKER),
                     row.get("transcript", self.MARKER),
                     row.get("input", self.MARKER)))
            conn.commit()
        finally:
            conn.close()
        return db_path

    def _scan(self, root, **kw):
        return scan_local_active_sessions(root, kw.pop("running", 120.0),
                                          kw.pop("unknown", 2.0), **kw)

    def _ms(self, minutes_ago):
        return int((time.time() - minutes_ago * 60) * 1000)

    # -- scanner: layer 1 (running window) ---------------------------------
    def test_status_none_recent_is_active(self):
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": None, "updated_at": self._ms(1),
             "last_interaction_at": self._ms(1)}])
        self.assertEqual(self._scan(root), frozenset({"main"}))

    def test_status_none_stale_is_inactive(self):
        # Old status-less cron sessions (updated days ago) stay grey.
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": None, "updated_at": self._ms(3 * 24 * 60),
             "last_interaction_at": self._ms(3 * 24 * 60)}])
        self.assertEqual(self._scan(root), frozenset())

    def test_status_none_beyond_unknown_window_is_inactive(self):
        # 30m ago: inside the OLD 120m running window, but a None status
        # is only weak evidence -- past the 2m unknown window it must
        # not light (the audit's false-positive shape).
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": None, "updated_at": self._ms(30),
             "last_interaction_at": self._ms(30)}])
        self.assertEqual(self._scan(root), frozenset())
        # The unknown window is configurable: widening lights it again.
        self.assertEqual(self._scan(root, unknown=60.0), frozenset({"main"}))

    def test_running_status_recent_is_active(self):
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": "running", "updated_at": self._ms(30),
             "last_interaction_at": self._ms(30)}])
        self.assertEqual(self._scan(root), frozenset({"main"}))

    def test_working_status_beyond_running_window_is_inactive(self):
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": "busy", "updated_at": self._ms(200)}])
        self.assertEqual(self._scan(root), frozenset())

    def test_empty_string_status_recent_is_active(self):
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": "", "updated_at": self._ms(1)}])
        self.assertEqual(self._scan(root), frozenset({"main"}))

    def test_last_interaction_alone_never_lights(self):
        # The audit's cron shape: updated_at 9h old while
        # last_interaction_at just refreshed.  last_interaction_at is
        # not an activity timestamp for lighting purposes, whatever
        # the status.
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": None, "updated_at": self._ms(9 * 60),
             "last_interaction_at": self._ms(1), "last_activity_at": None}])
        self.assertEqual(self._scan(root), frozenset())
        # Same via a working status: freshness still judged on
        # updated_at/last_activity_at only.
        root2 = Path(self.tmp.name) / "sessions2"
        self._write_session_db(root2, "main", [
            {"status": "running", "updated_at": self._ms(24 * 60),
             "last_interaction_at": self._ms(1), "last_activity_at": None}])
        self.assertEqual(self._scan(root2), frozenset())
        # ...but a fresh last_activity_at does count.
        root3 = Path(self.tmp.name) / "sessions3"
        self._write_session_db(root3, "main", [
            {"status": None, "updated_at": self._ms(24 * 60),
             "last_interaction_at": None, "last_activity_at": self._ms(1)}])
        self.assertEqual(self._scan(root3), frozenset({"main"}))

    # -- scanner: terminal statuses light only within the recent grace ---
    def test_terminal_status_recent_lights_within_grace(self):
        # Regression (zxerp_v2): short dashboard tasks finish in seconds
        # (running -> done between two 30s heartbeat scans), so a just-
        # finished terminal row MUST light within the recent grace.
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": "done", "updated_at": self._ms(1),
             "last_interaction_at": self._ms(1)}])
        self.assertEqual(self._scan(root), frozenset({"main"}))
        # Freshness is judged on updated_at/last_activity_at (max), as
        # for every other status.
        root2 = Path(self.tmp.name) / "term-recent2"
        self._write_session_db(root2, "main", [
            {"status": "done", "updated_at": self._ms(30),
             "last_activity_at": self._ms(1)}])
        self.assertEqual(self._scan(root2), frozenset({"main"}))

    def test_terminal_statuses_light_within_grace(self):
        for status in ("done", "failed", "killed", "timeout", "cancelled",
                       "error", "completed", "stopped", "aborted"):
            with self.subTest(status=status):
                root = Path(self.tmp.name) / ("sess-%s" % status)
                self._write_session_db(root, "main", [
                    {"status": status, "updated_at": self._ms(1),
                     "last_activity_at": self._ms(0)}])
                self.assertEqual(self._scan(root), frozenset({"main"}))

    def test_terminal_status_beyond_grace_is_inactive(self):
        # 30m ago: past the default 10m recent grace -> grey again.
        for status in ("done", "failed", "killed", "timeout"):
            with self.subTest(status=status):
                root = Path(self.tmp.name) / ("old-%s" % status)
                self._write_session_db(root, "main", [
                    {"status": status, "updated_at": self._ms(30),
                     "last_interaction_at": self._ms(30)}])
                self.assertEqual(self._scan(root), frozenset())
        # The grace is configurable: widening it lights the same row,
        # narrowing it greys a 5m-old done row.
        root = Path(self.tmp.name) / "term-grace-cfg"
        self._write_session_db(root, "main", [
            {"status": "done", "updated_at": self._ms(30)}])
        self.assertEqual(self._scan(root, recent_minutes=60.0),
                         frozenset({"main"}))
        root2 = Path(self.tmp.name) / "term-grace-cfg2"
        self._write_session_db(root2, "main", [
            {"status": "done", "updated_at": self._ms(5)}])
        self.assertEqual(self._scan(root2), frozenset({"main"}))
        self.assertEqual(self._scan(root2, recent_minutes=2.0), frozenset())
        # last_interaction_at alone still never lights a terminal row:
        # freshness uses updated_at/last_activity_at only.
        root3 = Path(self.tmp.name) / "term-grace-li"
        self._write_session_db(root3, "main", [
            {"status": "done", "updated_at": self._ms(60),
             "last_interaction_at": self._ms(0), "last_activity_at": None}])
        self.assertEqual(self._scan(root3), frozenset())

    def test_unknown_status_never_lights(self):
        # A non-empty status that is neither working nor terminal is
        # not evidence of execution either.
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": "queued", "updated_at": self._ms(0)}])
        self.assertEqual(self._scan(root), frozenset())

    # -- scanner: cron / internal sessions never light --------------------
    def test_cron_and_internal_sessions_never_light(self):
        # Cron bookkeeping firing right now is not "the agent is busy",
        # whatever the status/timestamps say.
        for key, status in (
                ("agent:main:cron:08dbb84d-e9a8-4109-b405-d766e0e9100d", None),
                ("agent:main:cron:08dbb84d-e9a8-4109-b405-d766e0e9100d", "running"),
                ("agent:main:cron:08dbb84d-e9a8-4109-b405-d766e0e9100d", "done"),
                ("agent:main:internal-session-effects:abc", None),
                ("agent:main:internal-session-effects:abc", "running"),
                ("agent:main:internal-session-effects:abc", "done")):
            with self.subTest(key=key, status=status):
                root = Path(self.tmp.name) / ("cron-%d" % (abs(hash((key, status))) % 10**8))
                self._write_session_db(root, "main", [
                    {"session_key": key, "status": status,
                     "updated_at": self._ms(0),
                     "last_interaction_at": self._ms(0),
                     "last_activity_at": self._ms(0)}])
                self.assertEqual(self._scan(root), frozenset())
        # A regular session on the same agent still lights.
        root = Path(self.tmp.name) / "cron-mixed"
        self._write_session_db(root, "main", [
            {"session_key": "agent:main:cron:xyz", "status": None,
             "updated_at": self._ms(0)},
            {"session_key": "agent:main:main", "status": None,
             "updated_at": self._ms(1)}])
        self.assertEqual(self._scan(root), frozenset({"main"}))

    def test_terminal_status_within_grace_but_stale_running_none_is_inactive(self):
        # Mixed agent: a recent done row lights it within the grace...
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": "done", "updated_at": self._ms(1)},
            {"status": None, "updated_at": self._ms(3 * 24 * 60)}])
        self.assertEqual(self._scan(root), frozenset({"main"}))
        # ...and once the done row also ages past the grace, grey.
        root2 = Path(self.tmp.name) / "term-mixed-old"
        self._write_session_db(root2, "main", [
            {"status": "done", "updated_at": self._ms(3 * 24 * 60)},
            {"status": None, "updated_at": self._ms(3 * 24 * 60)}])
        self.assertEqual(self._scan(root2), frozenset())

    # -- scanner: archived / missing / corrupt ------------------------------
    def test_archived_session_never_active(self):
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": "running", "updated_at": self._ms(1),
             "archived_at": self._ms(1)},
            # Even a within-grace terminal row must not light archived.
            {"status": "done", "updated_at": self._ms(1),
             "archived_at": self._ms(1)},
            {"status": None, "updated_at": self._ms(1),
             "archived_at": self._ms(2)}])
        self.assertEqual(self._scan(root), frozenset())

    def test_missing_root_and_missing_db_are_skipped(self):
        missing = Path(self.tmp.name) / "does-not-exist"
        self.assertEqual(self._scan(missing), frozenset())
        root = self._sessions_root()
        (root / "main").mkdir(exist_ok=True)  # no agent/ subdir at all
        (root / "coder" / "agent").mkdir(parents=True, exist_ok=True)
        self.assertEqual(self._scan(root), frozenset())

    def test_corrupt_sqlite_skips_agent_without_crashing(self):
        root = self._sessions_root()
        self._write_session_db(root, "main", [], corrupt=True)
        self._write_session_db(root, "coder", [
            {"status": None, "updated_at": self._ms(1)}])
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            result = self._scan(root)
        # Corrupt DB: agent skipped (sanitized code only), others survive.
        self.assertEqual(result, frozenset({"coder"}))
        logs = buf.getvalue()
        self.assertIn("local_session_db_unreadable", logs)
        self.assertNotIn(self.MARKER, logs)

    def test_missing_session_nodes_table_skips_agent(self):
        root = self._sessions_root()
        agent_dir = root / "main" / "agent"
        agent_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(agent_dir / "openclaw-agent.sqlite"))
        conn.execute("CREATE TABLE other (x TEXT)")
        conn.commit()
        conn.close()
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            result = self._scan(root)
        self.assertEqual(result, frozenset())
        self.assertIn("local_session_db_unreadable", buf.getvalue())

    def test_timestamp_formats_epoch_ms_seconds_and_iso(self):
        root = self._sessions_root()
        now = time.time()
        self._write_session_db(root, "main", [
            {"status": None, "updated_at": int(now * 1000)}])  # epoch ms
        self.assertEqual(self._scan(root), frozenset({"main"}))
        root2 = Path(self.tmp.name) / "sess-sec"
        self._write_session_db(root2, "main", [
            {"status": None, "updated_at": int(now)}])  # epoch seconds
        self.assertEqual(self._scan(root2), frozenset({"main"}))
        root3 = Path(self.tmp.name) / "sess-iso"
        iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
        self._write_session_db(root3, "main", [
            {"status": None, "updated_at": iso}])  # ISO-8601 text
        self.assertEqual(self._scan(root3), frozenset({"main"}))

    def test_scan_never_echoes_stored_content(self):
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": None, "updated_at": self._ms(1),
             "entry_json": self.MARKER, "transcript": self.MARKER,
             "input": self.MARKER}])
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            result = self._scan(root)
        self.assertEqual(result, frozenset({"main"}))
        self.assertNotIn(self.MARKER, buf.getvalue())

    def test_scan_windows_must_be_positive(self):
        root = self._sessions_root()
        with self.assertRaises(ValueError):
            scan_local_active_sessions(root, 0)
        with self.assertRaises(ValueError):
            scan_local_active_sessions(root, 120, 0)
        with self.assertRaises(ValueError):
            scan_local_active_sessions(root, 120, 2.0, recent_minutes=0)
        with self.assertRaises(ValueError):
            make_local_session_activity_loader(root, 120, -1)
        with self.assertRaises(ValueError):
            make_local_session_activity_loader(root, 120, 2.0, recent_minutes=0)

    # -- config ---------------------------------------------------------------
    def test_config_session_windows_and_root(self):
        cfg = AdapterConfig.from_env({
            "control_url": self.base, "node_token": self.node_tok,
            "node_id": "node-a", "capabilities": ("research",),
            "db_path": str(Path(self.tmp.name) / "cfg.db"),
            "status_enabled": True,
            "status_agent_map": {"main": "nodeb-main"},
            "status_sessions_root": str(self._sessions_root()),
            "status_session_running_minutes": 45,
            "status_session_unknown_minutes": 5,
            "status_session_recent_minutes": 7,
        })
        self.assertEqual(cfg.status_session_running_minutes, 45.0)
        self.assertEqual(cfg.status_session_unknown_minutes, 5.0)
        self.assertEqual(cfg.status_session_recent_minutes, 7.0)
        self.assertEqual(cfg.status_sessions_root, str(self._sessions_root()))
        # Legacy alias overrides the running window.
        cfg2 = AdapterConfig.from_env({
            "control_url": self.base, "node_token": self.node_tok,
            "node_id": "node-a", "capabilities": ("research",),
            "db_path": str(Path(self.tmp.name) / "cfg2.db"),
            "status_enabled": True,
            "status_agent_map": {"main": "nodeb-main"},
            "status_session_active_minutes": 30,
        })
        self.assertEqual(cfg2.status_session_running_minutes, 30.0)
        # Defaults.
        cfg3 = AdapterConfig.from_env({
            "control_url": self.base, "node_token": self.node_tok,
            "node_id": "node-a", "capabilities": ("research",),
            "db_path": str(Path(self.tmp.name) / "cfg3.db"),
            "status_enabled": True,
            "status_agent_map": {"main": "nodeb-main"},
        })
        self.assertEqual(cfg3.status_session_running_minutes, 120.0)
        self.assertEqual(cfg3.status_session_unknown_minutes, 2.0)
        self.assertEqual(cfg3.status_local_list_timeout_seconds, 60.0)
        self.assertEqual(cfg3.status_local_list_cache_seconds, 300.0)
        # Non-positive windows are rejected; env vars are honored.
        for override in ({"status_session_running_minutes": 0},
                         {"status_session_unknown_minutes": 0},
                         {"status_session_recent_minutes": -1},
                         {"status_local_list_timeout_seconds": 0},
                         {"status_local_list_cache_seconds": -1}):
            kw = {
                "control_url": self.base, "node_token": self.node_tok,
                "node_id": "node-a", "capabilities": ("research",),
                "db_path": str(Path(self.tmp.name) / "cfg4.db"),
                "status_enabled": True,
                "status_agent_map": {"main": "nodeb-main"},
            }
            kw.update(override)
            with self.assertRaises(RuntimeError):
                AdapterConfig.from_env(kw)
        env = dict(os.environ)
        env.update({
            "AGENT_FLEET_NODE_TOKEN": self.node_tok,
            "AGENT_FLEET_NODE_ID": "node-a",
            "AGENT_FLEET_STATUS_SESSION_RUNNING_MINUTES": "90",
            "AGENT_FLEET_STATUS_SESSION_UNKNOWN_MINUTES": "3",
            "AGENT_FLEET_STATUS_SESSION_RECENT_MINUTES": "7",
            "AGENT_FLEET_STATUS_LOCAL_LIST_TIMEOUT_SECONDS": "45",
            "AGENT_FLEET_STATUS_LOCAL_LIST_CACHE_SECONDS": "240",
            "AGENT_FLEET_STATUS_SESSIONS_ROOT": str(self._sessions_root()),
        })
        old = dict(os.environ)
        os.environ.clear()
        os.environ.update(env)
        try:
            cfg4 = AdapterConfig.from_env()
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(cfg4.status_session_running_minutes, 90.0)
        self.assertEqual(cfg4.status_session_unknown_minutes, 3.0)
        self.assertEqual(cfg4.status_session_recent_minutes, 7.0)
        self.assertEqual(cfg4.status_local_list_timeout_seconds, 45.0)
        self.assertEqual(cfg4.status_local_list_cache_seconds, 240.0)
        self.assertEqual(cfg4.status_sessions_root, str(self._sessions_root()))
        # Repr never carries the token (new fields included).
        self.assertNotIn(self.node_tok, repr(cfg))

    # -- reporter union / greying / failure ----------------------------------
    def make_session_reporter(self, loader, agent_map=None, **kw):
        client = kw.pop("client", None) or Client(self.base, self.node_tok, 5.0)
        return StatusReporter(
            client, "node-a",
            agent_map or {"main": "nodeb-main", "coder": "nodeb-coder"},
            lister=lambda: {"main", "coder"}, interval_seconds=0.05,
            session_activity_loader=loader, **kw)

    def test_reporter_lights_from_local_session_then_standby_when_silent(self):
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        state = {"local": {"main"}}
        reporter = self.make_session_reporter(lambda: set(state["local"]))
        # No ledger, no in-memory task -- the local session alone lights.
        summary = reporter.sync_once()
        self.assertEqual(summary["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "busy"},
        ])
        self.assertEqual(self.card("nodeb-main")["status"], "busy")
        self.assertEqual(self.card("nodeb-coder")["status"], "online")
        # Session goes silent -> busy->online (standby) transition lands.
        state["local"] = set()
        summary2 = reporter.sync_once()
        self.assertEqual(summary2["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "online"},
        ])
        self.assertEqual(self.card("nodeb-main")["status"], "online")

    def test_reporter_union_memory_ledger_and_local_sessions(self):
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        # Memory lights nodeb-coder; local session lights nodeb-main;
        # ledger entry for an unmapped agent lights nothing.
        reporter = self.make_session_reporter(
            lambda: {"main", "unmapped-ghost"},
            active_task_loader=lambda: [
                {"task_id": "t9", "state": "running",
                 "agent_id": "nodeb-ghost", "fencing_token": 1}])
        reporter.set_active_cards({"nodeb-coder"})
        summary = reporter.sync_once()
        self.assertEqual(summary["reported"], [
            {"agent_id": "nodeb-coder", "status": "busy"},
            {"agent_id": "nodeb-main", "status": "busy"},
        ])

    def test_reporter_session_loader_maps_only_this_nodes_agents(self):
        # A locally active but UNMAPPED agent lights nothing; only the
        # explicit local->card mapping decides what can light.
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        reporter = self.make_session_reporter(lambda: {"ghost-agent"})
        summary = reporter.sync_once()
        self.assertEqual(summary["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "online"},
        ])

    def test_reporter_session_loader_failure_never_greys_busy(self):
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        state = {"mode": "ok", "local": {"main"}}

        def loader():
            if state["mode"] == "ok":
                return set(state["local"])
            if state["mode"] == "transient":
                raise TransientError(503, "unavailable", "db down marker")
            if state["mode"] == "boom":
                raise RuntimeError("sqlite exploded marker")
            return "not-a-set-of-ids"  # malformed: a bare string

        reporter = self.make_session_reporter(loader)
        first = reporter.sync_once()
        self.assertEqual(first["failed"], [])
        self.assertEqual(self.card("nodeb-main")["status"], "busy")
        for mode, log_code in (("transient", "local_sessions_transient"),
                               ("boom", "local_sessions_error"),
                               ("malformed", "invalid_local_sessions_response")):
            with self.subTest(mode=mode):
                state["mode"] = mode
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    skipped = reporter.sync_once()
                self.assertEqual(skipped["reported"], [])
                self.assertEqual(skipped["failed"],
                                 [{"code": "active_loaders_unavailable"}])
                # Busy preserved: never greyed on unreadable local data.
                self.assertEqual(self.card("nodeb-main")["status"], "busy")
                logs = buf.getvalue()
                self.assertIn(log_code, logs)
                self.assertNotIn("marker", logs)
                self.assertNotIn(self.node_tok, logs)
        # Loader healthy again and session silent -> standby lands.
        state["mode"] = "ok"
        state["local"] = set()
        recovered = reporter.sync_once()
        self.assertEqual(recovered["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "online"},
        ])
        self.assertEqual(self.card("nodeb-main")["status"], "online")

    def test_reporter_session_loader_auth_error_stops(self):
        self.register_card("nodeb-main")

        def loader():
            raise AuthError(403, "forbidden", "credential rejected marker")

        reporter = self.make_session_reporter(loader)
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            with self.assertRaises(AuthError):
                reporter.sync_once()
        self.assertTrue(reporter.auth_failed)
        self.assertEqual(reporter.auth_error, (403, "forbidden"))
        self.assertNotIn("credential rejected", buf.getvalue())

    def test_reporter_with_sqlite_loader_end_to_end(self):
        # Full path: temp sqlite sessions -> scanner loader -> reporter.
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": None, "updated_at": self._ms(1)}])
        loader = make_local_session_activity_loader(root)
        reporter = self.make_session_reporter(loader)
        summary = reporter.sync_once()
        self.assertEqual(summary["failed"], [])
        self.assertEqual(self.card("nodeb-main")["status"], "busy")
        # Age the session past both windows -> next sync to standby.
        # (Rebuild the DB cleanly so only the stale row remains.)
        db_path = root / "main" / "agent" / "openclaw-agent.sqlite"
        db_path.unlink()
        self._write_session_db(root, "main", [
            {"status": None, "updated_at": self._ms(3 * 24 * 60)}])
        summary2 = reporter.sync_once()
        self.assertEqual(summary2["reported"], [
            {"agent_id": "nodeb-coder", "status": "online"},
            {"agent_id": "nodeb-main", "status": "online"},
        ])
        self.assertEqual(self.card("nodeb-main")["status"], "online")

    def test_adapter_wires_session_loader_by_default(self):
        self.register_card("nodeb-main")
        fake = self.write_fake_cli()
        root = self._sessions_root()
        self._write_session_db(root, "main", [
            {"status": None, "updated_at": self._ms(1)}])
        cfg = self.make_cfg(fake_bin=fake)
        object.__setattr__(cfg, "status_sessions_root", str(root))
        adapter = NodeAdapter(cfg)
        try:
            self.assertIsNotNone(adapter.status_reporter)
            loader = adapter.status_reporter._session_activity_loader
            self.assertIsNotNone(loader)
            self.assertEqual(set(loader()), {"main"})
            summary = adapter.status_reporter.sync_once()
            self.assertEqual(summary["failed"], [])
            self.assertEqual(self.card("nodeb-main")["status"], "busy")
        finally:
            adapter.close()


class TestOnceCli(StatusCase):
    def run_once(self, extra_env=None, token=None):
        fake = self.write_fake_cli()
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": str(ROOT / "src"),
            "AGENT_FLEET_CONTROL_URL": self.base,
            "AGENT_FLEET_NODE_TOKEN": token or self.node_tok,
            "AGENT_FLEET_NODE_ID": "node-a",
            "AGENT_FLEET_ADAPTER_DB": str(Path(self.tmp.name) / "cli.db"),
            "AGENT_FLEET_STATUS_ENABLED": "1",
            "AGENT_FLEET_STATUS_AGENT_MAP": json.dumps({"main": "nodeb-main"}),
            "AGENT_FLEET_STATUS_INTERVAL_SECONDS": "30",
            "AGENT_FLEET_STATUS_OPENCLAW_BIN": fake,
        })
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-m", "agent_fleet_adapter.status_reporter", "--once"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30)

    def test_once_reports_online_standby_and_writes_audit(self):
        self.register_card("nodeb-main")
        result = self.run_once()
        self.assertEqual(result.returncode, 0, result.stderr)
        card = self.card("nodeb-main")
        # No active task in --once: idle mapped agent is online (standby).
        self.assertEqual(card["status"], "online")
        self.assertIn("agent.status", self.audit_types())
        self.assertNotIn(self.node_tok, result.stdout + result.stderr)
        with self.server.store_obj.lock:
            row = self.server.store_obj.conn.execute(
                "SELECT status_observed_at FROM agents WHERE agent_id=?",
                ("nodeb-main",)).fetchone()
        self.assertTrue(row["status_observed_at"])

    def test_once_auth_failure_exits_nonzero_without_echoing_token(self):
        self.register_card("nodeb-main")
        bad_tok = secrets.token_urlsafe(20)
        result = self.run_once(token=bad_tok)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("AUTH_FAILED", result.stderr)
        self.assertNotIn(bad_tok, result.stdout + result.stderr)
        self.assertEqual(self.card("nodeb-main")["status"], "offline")

    def test_once_requires_explicit_enable(self):
        self.register_card("nodeb-main")
        result = self.run_once(extra_env={"AGENT_FLEET_STATUS_ENABLED": "0"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("not enabled", result.stderr)


class _FakeStartupInfo:
    """Stand-in for subprocess.STARTUPINFO on POSIX test hosts."""

    def __init__(self):
        self.dwFlags = 0
        self.wShowWindow = 1


class TestWindowsHiddenConsole(StatusCase):
    """Windows ``openclaw.cmd`` (agents list) must not flash a console.

    The Windows branch is simulated with platform_name='nt' plus a
    fake STARTUPINFO and a capturing mock Popen -- no real window.
    POSIX must pass no startupinfo/creationflags (unchanged behaviour).
    """

    def test_helper_posix_returns_empty(self):
        self.assertEqual(hidden_console_popen_kwargs("posix"), {})
        if os.name != "nt":
            self.assertEqual(hidden_console_popen_kwargs(), {})

    def test_helper_windows_kwargs(self):
        with mock.patch.object(subprocess, "STARTUPINFO",
                               _FakeStartupInfo, create=True):
            kw = hidden_console_popen_kwargs("nt")
        si = kw["startupinfo"]
        self.assertIsInstance(si, _FakeStartupInfo)
        self.assertTrue(si.dwFlags & 0x00000001)  # STARTF_USESHOWWINDOW
        self.assertEqual(si.wShowWindow, 0)  # SW_HIDE
        self.assertEqual(kw["creationflags"], 0x08000000)  # CREATE_NO_WINDOW

    def test_list_local_agents_windows_popen_kwargs(self):
        import agent_fleet_adapter.status_reporter as sr
        fake = self.write_fake_cli()
        seen = {}
        real_popen = subprocess.Popen

        def capturing_popen(argv, **kw):
            seen.update(kw)
            seen["argv"] = argv
            # POSIX Python rejects Windows-only kwargs when spawning for
            # real; capture them above, then drop before the real call.
            kw.pop("startupinfo", None)
            kw.pop("creationflags", None)
            return real_popen(argv, **kw)

        real_helper = hidden_console_popen_kwargs
        with mock.patch.object(subprocess, "STARTUPINFO",
                               _FakeStartupInfo, create=True), \
                mock.patch.object(sr, "hidden_console_popen_kwargs",
                                  lambda *a, **k: real_helper("nt")), \
                mock.patch.object(sr.subprocess, "Popen", capturing_popen):
            ids = list_local_agents(fake, timeout_seconds=5)
        self.assertEqual(ids, frozenset({"main", "coder"}))
        self.assertEqual(seen.get("shell"), False)
        si = seen.get("startupinfo")
        self.assertIsInstance(si, _FakeStartupInfo)
        self.assertTrue(si.dwFlags & 0x00000001)
        self.assertEqual(si.wShowWindow, 0)
        self.assertTrue(seen.get("creationflags", 0) & 0x08000000)

    def test_list_local_agents_posix_popen_kwargs_unchanged(self):
        import agent_fleet_adapter.status_reporter as sr
        fake = self.write_fake_cli()
        seen = {}
        real_popen = subprocess.Popen

        def capturing_popen(argv, **kw):
            seen.update(kw)
            return real_popen(argv, **kw)

        with mock.patch.object(sr.subprocess, "Popen", capturing_popen):
            ids = list_local_agents(fake, timeout_seconds=5)
        self.assertEqual(ids, frozenset({"main", "coder"}))
        self.assertNotIn("startupinfo", seen)
        self.assertNotIn("creationflags", seen)


class TestLocalListCache(StatusCase):
    """Bounded local-list cache: the real ``agents list`` CLI takes
    ~33s while the heartbeat period is 30s, so a successful list is
    cached (default 5m); refresh failure serves the cache only within
    a 3x-TTL stale bound (sanitized log), and cold/expired cache
    fails closed.  The CLI is never run every cycle."""

    def make_cached_reporter(self, lister, cache_seconds=300.0):
        return StatusReporter(
            Client(self.base, self.node_tok, 5.0), "node-a",
            {"main": "nodeb-main"}, lister=lister,
            local_list_cache_seconds=cache_seconds)

    def test_cache_ttl_avoids_rerunning_slow_cli(self):
        self.register_card("nodeb-main")
        calls = {"n": 0}

        def lister():
            calls["n"] += 1
            return {"main"}

        reporter = self.make_cached_reporter(lister)
        reporter.sync_once()
        reporter.sync_once()
        reporter.sync_once()
        self.assertEqual(calls["n"], 1)  # cached, not 33s-per-cycle
        # Expire the cache (age it past TTL) -> next sync re-runs once.
        ts, ids = reporter._local_list_cache
        reporter._local_list_cache = (ts - 301.0, ids)
        reporter.sync_once()
        self.assertEqual(calls["n"], 2)

    def test_cache_disabled_runs_lister_every_time(self):
        self.register_card("nodeb-main")
        calls = {"n": 0}

        def lister():
            calls["n"] += 1
            return {"main"}

        reporter = self.make_cached_reporter(lister, cache_seconds=0.0)
        reporter.sync_once()
        reporter.sync_once()
        self.assertEqual(calls["n"], 2)

    def test_stale_cache_served_on_failure_within_bound(self):
        self.register_card("nodeb-main")
        state = {"fail": False, "ids": {"main"}}

        def lister():
            if state["fail"]:
                raise LocalListError("local_list_timeout")
            return set(state["ids"])

        reporter = self.make_cached_reporter(lister)
        first = reporter.sync_once()
        self.assertEqual(first["failed"], [])
        # Age cache beyond TTL but inside the 3x stale bound, then fail:
        # the cached list (still containing main) is served, sanitized.
        ts, ids = reporter._local_list_cache
        reporter._local_list_cache = (ts - 400.0, ids)
        state["fail"] = True
        state["ids"] = set()  # would grey main if the fresh list were used
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            summary = reporter.sync_once()
        self.assertEqual(summary["failed"], [])
        self.assertEqual(summary["missing"], [])
        logs = buf.getvalue()
        self.assertIn("local_list_stale_cache", logs)
        self.assertIn("code=local_list_timeout", logs)
        self.assertNotIn(self.node_tok, logs)

    def test_expired_cache_fails_closed(self):
        self.register_card("nodeb-main", status="online")
        state = {"fail": False}

        def lister():
            if state["fail"]:
                raise LocalListError("local_list_timeout")
            return {"main"}

        reporter = self.make_cached_reporter(lister)
        # First sync reports the idle card online (standby); remember it,
        # then verify a later fail-closed cycle changes nothing.
        reporter.sync_once()
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        # Age beyond the 3x stale bound (900s at the 300s default):
        # failure must fail closed, never serve the ancient cache.
        ts, ids = reporter._local_list_cache
        reporter._local_list_cache = (ts - 901.0, ids)
        state["fail"] = True
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            summary = reporter.sync_once()
        self.assertEqual(summary["reported"], [])
        self.assertEqual(summary["failed"], [{"code": "local_list_failed"}])
        # Fail-closed means no status change at all (stays online/standby).
        self.assertEqual(self.card("nodeb-main")["status"], "online")
        self.assertNotIn("local_list_stale_cache", buf.getvalue())

    def test_cold_start_without_cache_fails_closed(self):
        self.register_card("nodeb-main", status="online")

        def lister():
            raise LocalListError("local_list_timeout")

        reporter = self.make_cached_reporter(lister)
        summary = reporter.sync_once()
        self.assertEqual(summary["reported"], [])
        self.assertEqual(summary["failed"], [{"code": "local_list_failed"}])
        self.assertEqual(self.card("nodeb-main")["status"], "online")

    def test_ledger_still_lights_when_local_session_dark(self):
        # Excluding cron sessions must not affect the ledger union:
        # a ledger-active task still lights its card even when the
        # local session scan finds nothing (terminal rows in grace
        # would also light via sessions, never instead of the ledger).
        self.register_card("nodeb-main")
        self.register_card("nodeb-coder")
        reporter = StatusReporter(
            Client(self.base, self.node_tok, 5.0), "node-a",
            {"main": "nodeb-main", "coder": "nodeb-coder"},
            lister=lambda: {"main", "coder"},
            session_activity_loader=lambda: set(),
            active_task_loader=lambda: [
                {"task_id": "t1", "state": "running",
                 "agent_id": "nodeb-main", "fencing_token": 1}])
        summary = reporter.sync_once()
        self.assertEqual(summary["failed"], [])
        self.assertEqual(self.card("nodeb-main")["status"], "busy")




class TestAuthBackoffRecovery(TestTokenSelfRefresh):
    """401/403 in the periodic loop: backoff + token-file recovery (no exit)."""

    def test_sync_auth_error_then_token_file_update_recovers(self):
        self.register_card("nodeb-main")

        class FlakyAuthClient:
            def __init__(self):
                self.token = "expired-token-marker"
                self.patch_calls = []

            def set_token(self, token):
                self.token = token

            def patch_agent_status(self, agent_id, status, observed_at):
                self.patch_calls.append((agent_id, status))
                if self.token == "expired-token-marker":
                    raise AuthError(401, "invalid_node_token", "credential rejected marker")
                return {}

        tf = self.token_file("expired-token-marker\n")
        fake = FlakyAuthClient()
        reporter = StatusReporter(
            fake, "node-a", {"main": "nodeb-main"}, lister=lambda: {"main"},
            interval_seconds=0.02, token_file=str(tf),
            auth_backoff_base_seconds=0.05, auth_backoff_max_seconds=0.1)
        buf = io.StringIO()
        thread = threading.Thread(target=reporter.run_forever, daemon=True)
        with contextlib.redirect_stderr(buf):
            thread.start()
            self.assertTrue(self.wait_until(lambda: reporter.auth_failed, timeout=5))
            # Operator renews the token file out-of-band; next retry adopts it.
            tf.write_text("renewed-token-marker\n", encoding="utf-8")
            ok = self.wait_until(lambda: not reporter.auth_failed and len(fake.patch_calls) > 1, timeout=5)
            reporter.stop()
            thread.join(timeout=10)
        self.assertTrue(ok)
        self.assertFalse(thread.is_alive())
        self.assertEqual(fake.token, "renewed-token-marker")
        logs = buf.getvalue()
        self.assertIn("AUTH_FAILED", logs)
        self.assertIn("auth_recovered", logs)
        self.assertNotIn("expired-token-marker", logs)
        self.assertNotIn("renewed-token-marker", logs)
        self.assertNotIn("credential rejected", logs)

    def test_refresh_auth_error_retries_and_recovers_via_file(self):
        self.register_card("nodeb-main")
        tf = self.token_file("stale-token-marker\n")

        class RefreshFake:
            def __init__(self):
                # Start with an already-rejected credential (the token
                # file holds the same rejected value) so refresh 401s
                # and auth_failed arms until the operator renews the
                # file with an accepted token.
                self.token = "stale-token-marker"
                self.accepted = set()
                self.refresh_calls = 0

            def set_token(self, token):
                self.token = token

            def refresh_credential(self, ttl_seconds=604800):
                self.refresh_calls += 1
                self.last_ttl = ttl_seconds
                if self.token not in self.accepted:
                    raise AuthError(401, "unauthorized", "credential rejected marker")
                # A real refresh mints a credential the server then
                # accepts; model that so later PATCHes/refreshes with
                # the fresh token succeed instead of 401-ing forever.
                self.accepted.add("fresh-refreshed-token")
                return {"token": "fresh-refreshed-token", "expires_at": "2099-01-01T00:00:00Z"}

            def patch_agent_status(self, agent_id, status, observed_at):
                if self.token not in self.accepted:
                    raise AuthError(401, "unauthorized", "credential rejected marker")
                return {}

        fake = RefreshFake()
        reporter = StatusReporter(
            fake, "node-a", {"main": "nodeb-main"}, lister=lambda: {"main"},
            interval_seconds=0.02, token_file=str(tf), token_refresh_seconds=0.05,
            auth_backoff_base_seconds=0.05, auth_backoff_max_seconds=0.1)
        buf = io.StringIO()
        thread = threading.Thread(target=reporter.run_forever, daemon=True)
        with contextlib.redirect_stderr(buf):
            thread.start()
            self.assertTrue(self.wait_until(lambda: reporter.auth_failed, timeout=5))
            fake.accepted.add("renewed-node-token")
            tf.write_text("renewed-node-token\n", encoding="utf-8")
            ok = self.wait_until(lambda: not reporter.auth_failed, timeout=5)
            reporter.stop()
            thread.join(timeout=10)
        self.assertTrue(ok)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(fake.refresh_calls, 2)
        self.assertEqual(fake.last_ttl, 604800)
        logs = buf.getvalue()
        self.assertIn("AUTH_FAILED", logs)
        self.assertIn("auth_recovered", logs)
        self.assertNotIn("stale-token-marker", logs)
        self.assertNotIn("renewed-node-token", logs)
        self.assertNotIn("fresh-refreshed-token", logs)

if __name__ == "__main__":
    unittest.main()
