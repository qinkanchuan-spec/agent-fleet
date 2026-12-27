"""Security-focused tests for the opt-in OpenClaw Gateway executor.

Every case drives a *temporary fake* ``openclaw`` executable script.
No real Gateway, no real CLI config and no fleet credentials are ever
contacted (the fleet env strip is itself asserted).
"""
from __future__ import annotations

import json
import os
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_fleet.app import create_server  # noqa: E402
from agent_fleet_adapter.adapter import NodeAdapter  # noqa: E402
from agent_fleet_adapter.config import AdapterConfig  # noqa: E402
from agent_fleet_adapter.executor import DemoNoopExecutor  # noqa: E402
from agent_fleet_adapter.gateway_executor import (  # noqa: E402
    OpenClawGatewayExecutor,
    build_executor_from_env,
    build_session_key,
    executor_from_env,
    parse_gateway_agent_map,
    parse_openclaw_prefix,
)

SECRET_MARKER = "SECRET-MUST-NOT-LEAK-9f3b"


def _ok_envelope(text="final answer text"):
    return {"ok": True, "status": "ok",
            "result": {"payloads": [{"text": text}],
                       "meta": {"durationMs": 3}}}


def write_fake_cli(dirpath: str, body: str, name="openclaw-fake") -> str:
    path = Path(dirpath) / name
    path.write_text("#!/usr/bin/env python3\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def emit_env_script(capture_path_env="CAPTURE_PATH"):
    """Fake CLI that records argv/stdin/env-names to a capture file."""
    return f"""
import json, os, sys
argv = sys.argv[1:]
data = sys.stdin.buffer.read()
capture = os.environ.get("{capture_path_env}", "")
if capture:
    with open(capture, "w", encoding="utf-8") as fh:
        json.dump({{"argv": argv, "stdin": data.decode("utf-8", "replace"),
                    "env_keys": sorted(os.environ.keys())}}, fh)
payload = json.loads(data.decode("utf-8"))
env = json.loads({json.dumps(_ok_envelope())!r})
print(json.dumps(env))
"""


def make_task(task_id="task-abc123", agent_id="agent-one", inp=None):
    return {
        "task_id": task_id,
        "mode": "dedicated",
        "target": {"node_id": "node-a", "agent_id": agent_id,
                   "required_capabilities": ["research"]},
        "lease": {"node_id": "node-a", "agent_id": agent_id, "fencing_token": 1},
        "input": {"prompt": "hello world", "n": 1} if inp is None else inp,
    }


NEVER = lambda: False  # noqa: E731


class FakeCliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.capture = str(Path(self.tmp.name) / "capture.json")
        saved = {k: os.environ.get(k) for k in
                 ("AGENT_FLEET_NODE_TOKEN", "AGENT_FLEET_EXECUTOR")}
        self._saved = saved
        os.environ[os.environ.get("CAPTURE_PATH", "CAPTURE_PATH")] = self.capture
        os.environ["CAPTURE_PATH"] = self.capture
        os.environ["AGENT_FLEET_NODE_TOKEN"] = SECRET_MARKER
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for k, v in self._saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        os.environ.pop("CAPTURE_PATH", None)

    def read_capture(self):
        return json.loads(Path(self.capture).read_text(encoding="utf-8"))

    def executor(self, binpath, **kw):
        kw.setdefault("timeout_seconds", 10)
        kw.setdefault("poll_interval_seconds", 0.05)
        return OpenClawGatewayExecutor(binpath, **kw)


class TestFactoryDefaultDisabled(FakeCliCase):
    def test_default_env_returns_demo(self):
        for env in ({}, {"AGENT_FLEET_EXECUTOR": ""}, {"AGENT_FLEET_EXECUTOR": "demo"},
                    {"AGENT_FLEET_EXECUTOR": "noop"}):
            ex = build_executor_from_env(env)
            self.assertIsInstance(ex, DemoNoopExecutor)
            self.assertIsInstance(executor_from_env(env), DemoNoopExecutor)

    def test_node_adapter_default_stays_demo(self):
        cfg = AdapterConfig.from_env({
            "node_token": secrets.token_urlsafe(16), "node_id": "node-a",
            "db_path": ":memory:"})
        adapter = NodeAdapter(cfg)
        try:
            self.assertIsInstance(adapter.executor, DemoNoopExecutor)
        finally:
            adapter.close()

    def test_unknown_executor_value_fails_closed(self):
        with self.assertRaises(RuntimeError):
            build_executor_from_env({"AGENT_FLEET_EXECUTOR": "something-else"})

    def test_explicit_opt_in_constructs_gateway_executor(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = build_executor_from_env({
            "AGENT_FLEET_EXECUTOR": "openclaw_gateway",
            "AGENT_FLEET_OPENCLAW_BIN": binpath,
            "AGENT_FLEET_GATEWAY_TIMEOUT_SECONDS": "30",
            "AGENT_FLEET_GATEWAY_AGENT_ID": "agent-one",
        })
        self.assertIsInstance(ex, OpenClawGatewayExecutor)
        self.assertEqual(ex.timeout_seconds, 30)

    def test_explicit_opt_in_without_bin_fails(self):
        with self.assertRaises(ValueError):
            build_executor_from_env({"AGENT_FLEET_EXECUTOR": "openclaw_gateway"})

    def test_explicit_opt_in_bad_timeout_fails(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        for bad in ("0", "-5", "abc"):
            with self.assertRaises(Exception):
                build_executor_from_env({
                    "AGENT_FLEET_EXECUTOR": "openclaw_gateway",
                    "AGENT_FLEET_OPENCLAW_BIN": binpath,
                    "AGENT_FLEET_GATEWAY_TIMEOUT_SECONDS": bad,
                })

    def test_relative_bin_rejected_no_path_search(self):
        with self.assertRaises(ValueError):
            OpenClawGatewayExecutor("openclaw")
        with self.assertRaises(ValueError):
            OpenClawGatewayExecutor("./openclaw")
        with self.assertRaises(ValueError):
            OpenClawGatewayExecutor("/nonexistent/openclaw-bin-xyz")

    def test_timeout_must_be_positive(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        for bad in (0, -1):
            with self.assertRaises(ValueError):
                OpenClawGatewayExecutor(binpath, timeout_seconds=bad)


class TestOpenClawPrefix(FakeCliCase):
    """Hub: openclaw.cmd damaged -> node.exe + openclaw.mjs prefix."""

    JY_BIN = r"C:\openclaw-2\runtime\node\node.exe"
    JY_MJS = r"C:\openclaw-2\npm-global\node_modules\openclaw\openclaw.mjs"

    def _jy_env(self, binpath, prefix_json):
        env = {
            "AGENT_FLEET_EXECUTOR": "openclaw_gateway",
            "AGENT_FLEET_OPENCLAW_BIN": binpath,
            "AGENT_FLEET_GATEWAY_TIMEOUT_SECONDS": "30",
        }
        if prefix_json is not None:
            env["AGENT_FLEET_OPENCLAW_PREFIX_JSON"] = prefix_json
        return env

    def test_no_prefix_behavior_unchanged(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = build_executor_from_env(self._jy_env(binpath, None))
        out = ex.execute(make_task(), NEVER)
        self.assertTrue(out.ok, out.error)
        argv = self.read_capture()["argv"]
        self.assertEqual(argv[0], "agent")
        # empty string / empty array also mean no prefix
        for raw in ("", "[]"):
            ex2 = build_executor_from_env(self._jy_env(binpath, raw))
            out2 = ex2.execute(make_task(), NEVER)
            self.assertTrue(out2.ok, out2.error)
            self.assertEqual(self.read_capture()["argv"][0], "agent")

    def test_jingyun_node_mjs_prefix(self):
        # Simulate node.exe receiving openclaw.mjs: the fake "bin" is a
        # script whose argv arrives as [openclaw.mjs, "agent", ...].
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        prefix = json.dumps([self.JY_MJS])
        ex = build_executor_from_env(self._jy_env(binpath, prefix))
        self.assertIsInstance(ex, OpenClawGatewayExecutor)
        out = ex.execute(make_task(), NEVER)
        self.assertTrue(out.ok, out.error)
        argv = self.read_capture()["argv"]
        # [bin] is sys.argv[0] of the child; prefix must be argv[1],
        # then the fixed allow-list starting with "agent".
        self.assertEqual(argv[0], self.JY_MJS)
        self.assertEqual(argv[1], "agent")
        joined = " ".join(argv)
        for forbidden in ("--local", "--deliver", "&&", ";"):
            self.assertNotIn(forbidden, joined)
        # prefix comes from operator env only, never from task input:
        # a task carrying a prefix-shaped field must not change argv.
        task = make_task()
        task["input"] = {"prompt": "hi", "openclaw_prefix": ["--deliver"]}
        out2 = ex.execute(task, NEVER)
        self.assertTrue(out2.ok, out2.error)
        argv2 = self.read_capture()["argv"]
        self.assertEqual(argv2[0], self.JY_MJS)
        self.assertNotIn("--deliver", argv2)

    def test_constructor_prefix_argv_order(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = OpenClawGatewayExecutor(binpath, openclaw_prefix=[self.JY_MJS])
        argv = ex._argv("agent-one", "agent:agent-one:fleet-t1")
        self.assertEqual(argv[0], binpath)
        self.assertEqual(argv[1], self.JY_MJS)
        self.assertEqual(argv[2], "agent")
        ex_plain = OpenClawGatewayExecutor(binpath)
        self.assertEqual(ex_plain._argv("agent-one", "k")[1], "agent")
        # repr/log hygiene: the executor never prints the prefix
        self.assertNotIn(self.JY_MJS, repr(ex))
        self.assertNotIn("openclaw_prefix", repr(ex))

    def test_parse_prefix_validation(self):
        self.assertEqual(parse_openclaw_prefix(None), ())
        self.assertEqual(parse_openclaw_prefix(""), ())
        self.assertEqual(parse_openclaw_prefix("[]"), ())
        self.assertEqual(parse_openclaw_prefix(json.dumps([self.JY_MJS])),
                         (self.JY_MJS,))
        self.assertEqual(parse_openclaw_prefix([self.JY_MJS]), (self.JY_MJS,))

    def test_illegal_prefix_fails_closed(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        bad_values = [
            "not-json",
            '"a-string"',
            "123",
            "{}",
            '[123]',
            '[""]',
            '["   "]',
            json.dumps(["x"] * 9),                    # too many elements
            json.dumps(["x" * 2000]),                 # element too long
            json.dumps(["a\u0000b"]),                # NUL
            json.dumps(["a\nb"]),                    # newline
            "[" + ", ".join(['"x"'] * 100) + "]",   # total too large
        ]
        for raw in bad_values:
            with self.subTest(raw=raw[:40]):
                with self.assertRaises(ValueError) as ctx:
                    parse_openclaw_prefix(raw)
                self.assertNotIn(self.JY_MJS, str(ctx.exception))
                with self.assertRaises(ValueError):
                    build_executor_from_env(self._jy_env(binpath, raw))
                with self.assertRaises(ValueError):
                    OpenClawGatewayExecutor(binpath, openclaw_prefix=raw)


class TestArgvAndStdin(FakeCliCase):
    def test_fixed_argv_allowlist_no_shell_no_deliver_no_local(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath)
        out = ex.execute(make_task(), NEVER)
        self.assertTrue(out.ok, out.error)
        cap = self.read_capture()
        argv = cap["argv"]
        self.assertEqual(argv[0], "agent")
        joined = " ".join(argv)
        for forbidden in ("--local", "--deliver", "--channel", "--reply", "--to", ";", "&&", "|"):
            self.assertNotIn(forbidden, joined)
        self.assertIn("--message-file", argv)
        self.assertEqual(argv[argv.index("--message-file") + 1], "-")
        self.assertIn("--json", argv)
        self.assertIn("--agent", argv)
        self.assertEqual(argv[argv.index("--agent") + 1], "agent-one")
        self.assertIn("--session-key", argv)
        key = argv[argv.index("--session-key") + 1]
        self.assertEqual(key, "agent:agent-one:fleet-task-abc123")
        self.assertNotIn(":main", key)
        self.assertNotIn("global", key)
        self.assertNotIn("unknown", key)
        self.assertEqual(argv[argv.index("--timeout") + 1], "10")
        # stdin carries structured JSON of task.input only, no argv copies
        stdin = json.loads(cap["stdin"])
        self.assertEqual(stdin, {"prompt": "hello world", "n": 1})

    def test_fleet_env_stripped_from_child_env(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath)
        out = ex.execute(make_task(), NEVER)
        self.assertTrue(out.ok, out.error)
        cap = self.read_capture()
        self.assertFalse(any(k.startswith("AGENT_FLEET_") for k in cap["env_keys"]))
        self.assertNotIn(SECRET_MARKER, json.dumps(cap))

    def test_result_ref_and_summary_do_not_echo_raw_output(self):
        text = f"hidden-model-content {SECRET_MARKER}"
        body = emit_env_script().replace("final answer text", text)
        binpath = write_fake_cli(self.tmp.name, body)
        ex = self.executor(binpath)
        out = ex.execute(make_task(), NEVER)
        self.assertTrue(out.ok, out.error)
        self.assertTrue(out.result_ref.startswith("result://openclaw-gateway/agent-one/task-abc123/"))
        self.assertNotIn(text, out.result_ref)
        self.assertNotIn(SECRET_MARKER, out.result_ref)
        self.assertEqual(len(out.checkpoints), 1)
        self.assertNotIn(text, out.checkpoints[0][1])
        self.assertNotIn(SECRET_MARKER, out.checkpoints[0][1])

    def test_deterministic_session_key_and_outcome(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath)
        o1 = ex.execute(make_task(), NEVER)
        o2 = ex.execute(make_task(), NEVER)
        self.assertTrue(o1.ok and o2.ok)
        self.assertEqual(o1.result_ref, o2.result_ref)
        self.assertEqual(build_session_key("agent-one", "task-x" * 40),
                         build_session_key("agent-one", "task-x" * 40))
        self.assertLessEqual(len(build_session_key("agent-one", "task-x" * 40)), 256)

    def test_invalid_task_fields_rejected_without_spawning(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath)
        cases = [
            make_task(task_id="task/bad"),
            make_task(task_id="main"),
            make_task(agent_id="BAD AGENT; rm -rf /") ,
            make_task(agent_id="../ops"),
            make_task(inp={}),
        ]
        missing_input = make_task()
        del missing_input["input"]
        cases.append(missing_input)
        for task in cases:
            out = ex.execute(task, NEVER)
            self.assertFalse(out.ok)
            self.assertFalse(out.error["retryable"], out.error)
            self.assertNotIn(SECRET_MARKER, json.dumps(out.error))
        self.assertFalse(Path(self.capture).exists(), "CLI must not be spawned for invalid tasks")

    def test_oversized_input_rejected_without_spawning(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath, max_input_bytes=64)
        out = ex.execute(make_task(inp={"blob": "x" * 500}), NEVER)
        self.assertFalse(out.ok)
        self.assertEqual(out.error["code"], "gateway_input_too_large")
        self.assertFalse(Path(self.capture).exists())

    def test_pinned_agent_mismatch_fails_closed(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath, pinned_agent_id="agent-one")
        out = ex.execute(make_task(agent_id="agent-two"), NEVER)
        self.assertFalse(out.ok)
        self.assertFalse(Path(self.capture).exists())


class TestGatewayAgentMap(FakeCliCase):
    """Explicit AgentCard -> local agent map (AGENT_FLEET_GATEWAY_AGENT_MAP_JSON).

    Card ids differ from local ids on real nodes (nodea-main -> main).
    With a map, --agent AND the session key use the LOCAL id (the CLI
    rejects a session key whose agent segment != --agent, e.g.
    ``Agent id "main" does not match session key agent "nodeb-main"``)
    while result_ref keeps the AgentCard id; unmapped cards fail closed;
    pinned/default name a card and can never bypass the map; task
    input cannot inject a mapping."""

    MAP = {"nodea-main": "main", "nodeb-main": "main",
           "nodea-coder": "coder", "agent-one": "agent-one-local"}

    def _argv_of(self, capture):
        argv = capture["argv"]
        return argv[argv.index("--agent") + 1], argv[argv.index("--session-key") + 1]

    def test_explicit_main_mapping_runs_on_local_main(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath, gateway_agent_map=dict(self.MAP))
        out = ex.execute(make_task(agent_id="nodea-main"), NEVER)
        self.assertTrue(out.ok, out)
        local_id, session_key = self._argv_of(self.read_capture())
        self.assertEqual(local_id, "main")  # --agent uses LOCAL id
        self.assertEqual(session_key, build_session_key("main", "task-abc123"))
        self.assertTrue(session_key.startswith(f"agent:{local_id}:"))
        self.assertIn("/nodea-main/", out.result_ref)  # result_ref keeps card
        self.assertNotIn("/main/", out.result_ref)

    def test_card_to_local_rename(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath, gateway_agent_map=dict(self.MAP))
        out = ex.execute(make_task(agent_id="agent-one"), NEVER)
        self.assertTrue(out.ok, out)
        local_id, session_key = self._argv_of(self.read_capture())
        self.assertEqual(local_id, "agent-one-local")
        self.assertEqual(session_key, build_session_key("agent-one-local", "task-abc123"))
        self.assertTrue(session_key.startswith(f"agent:{local_id}:"))
        self.assertIn("/agent-one/", out.result_ref)

    def test_session_key_uses_local_id_not_card_id(self):
        # Regression: AgentCard ``nodeb-main`` -> local ``main`` must not
        # produce ``agent:nodeb-main:...`` (CLI: Agent id "main" does not
        # match session key agent "nodeb-main").
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath, gateway_agent_map=dict(self.MAP))
        out = ex.execute(make_task(agent_id="nodeb-main"), NEVER)
        self.assertTrue(out.ok, out)
        local_id, session_key = self._argv_of(self.read_capture())
        self.assertEqual(local_id, "main")
        self.assertEqual(session_key, build_session_key(local_id, "task-abc123"))
        self.assertEqual(session_key.split(":")[1], local_id)
        self.assertNotIn("nodeb-main", session_key)
        self.assertIn("/nodeb-main/", out.result_ref)  # audit keeps card id

    def test_unmapped_card_fails_closed_without_spawn(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath, gateway_agent_map=dict(self.MAP))
        out = ex.execute(make_task(agent_id="nodea-ghost"), NEVER)
        self.assertFalse(out.ok)
        self.assertEqual(out.error["code"], "gateway_agent_unmapped")
        self.assertFalse(Path(self.capture).exists())

    def test_no_map_refuses_local_main(self):
        # Legacy (no map): a resolved ``main`` is refused -- the
        # explicit map is the ONLY way to authorize local main.
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath)
        out = ex.execute(make_task(agent_id="main"), NEVER)
        self.assertFalse(out.ok)
        self.assertFalse(Path(self.capture).exists())
        # ...while ordinary non-main resolution still works unchanged.
        out2 = ex.execute(make_task(agent_id="agent-one"), NEVER)
        self.assertTrue(out2.ok, out2)
        local_id, _ = self._argv_of(self.read_capture())
        self.assertEqual(local_id, "agent-one")

    def test_pinned_and_default_cannot_bypass_map(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        # pinned names a CARD; the map still decides the local id.
        ex = self.executor(binpath, pinned_agent_id="nodea-main",
                           gateway_agent_map=dict(self.MAP))
        out = ex.execute(make_task(agent_id="nodea-main"), NEVER)
        self.assertTrue(out.ok, out)
        local_id, _ = self._argv_of(self.read_capture())
        self.assertEqual(local_id, "main")
        Path(self.capture).unlink()
        # pinned card absent from the map -> fail closed, no fallback.
        ex2 = self.executor(binpath, pinned_agent_id="nodea-ghost",
                            gateway_agent_map=dict(self.MAP))
        out2 = ex2.execute(make_task(agent_id="nodea-ghost"), NEVER)
        self.assertFalse(out2.ok)
        self.assertEqual(out2.error["code"], "gateway_agent_unmapped")
        self.assertFalse(Path(self.capture).exists())
        # default_agent_id likewise only supplies a card id.
        task = make_task()
        del task["target"]["agent_id"]
        del task["lease"]["agent_id"]
        ex3 = self.executor(binpath, default_agent_id="nodea-ghost",
                            gateway_agent_map=dict(self.MAP))
        out3 = ex3.execute(task, NEVER)
        self.assertFalse(out3.ok)
        self.assertEqual(out3.error["code"], "gateway_agent_unmapped")
        self.assertFalse(Path(self.capture).exists())

    def test_task_input_cannot_inject_mapping(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath, gateway_agent_map=dict(self.MAP))
        task = make_task(agent_id="nodea-main", inp={
            "prompt": "hi", "gateway_agent_map": {"nodea-main": "root-agent"},
            "local_agent_id": "root-agent", "agent_id": "root-agent"})
        out = ex.execute(task, NEVER)
        self.assertTrue(out.ok, out)
        local_id, _ = self._argv_of(self.read_capture())
        self.assertEqual(local_id, "main")  # operator map, not task input
        # And injection cannot authorize an otherwise unmapped card.
        Path(self.capture).unlink()
        task2 = make_task(agent_id="nodea-ghost", inp={
            "prompt": "hi", "gateway_agent_map": {"nodea-ghost": "coder"}})
        out2 = ex.execute(task2, NEVER)
        self.assertFalse(out2.ok)
        self.assertFalse(Path(self.capture).exists())

    def test_parse_gateway_agent_map_validation(self):
        self.assertEqual(parse_gateway_agent_map(None), ())
        self.assertEqual(parse_gateway_agent_map(""), ())
        self.assertEqual(parse_gateway_agent_map('{"nodea-main":"main"}'),
                         (("nodea-main", "main"),))
        self.assertEqual(parse_gateway_agent_map({"b-card": "b-local", "a-card": "a-local"}),
                         (("a-card", "a-local"), ("b-card", "b-local")))
        for bad in ("not-json", "[]", "{}", '{"BAD CARD":"main"}',
                    '{"main":"main"}', '{"nodea-main":1}',
                    '{"nodea-main":""}', '{"nodea-main":"global"}',
                    '{"nodea-main":"bad id"}', '{"nodea-main":"x"}',
                    json.dumps({f"card-{i:04d}": "local" for i in range(1025)})):
            with self.subTest(bad=bad[:40]):
                with self.assertRaises(ValueError):
                    parse_gateway_agent_map(bad)
        # Invalid map at construction fails closed (never ignored).
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        with self.assertRaises(ValueError):
            self.executor(binpath, gateway_agent_map='{"main":"main"}')

    def test_env_map_wired_by_factory(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = build_executor_from_env({
            "AGENT_FLEET_EXECUTOR": "openclaw_gateway",
            "AGENT_FLEET_OPENCLAW_BIN": binpath,
            "AGENT_FLEET_GATEWAY_AGENT_MAP_JSON": json.dumps(self.MAP),
        })
        out = ex.execute(make_task(agent_id="nodeb-main"), NEVER)
        self.assertTrue(out.ok, out)
        local_id, _ = self._argv_of(self.read_capture())
        self.assertEqual(local_id, "main")
        # Invalid env map fails closed at construction.
        with self.assertRaises(ValueError):
            build_executor_from_env({
                "AGENT_FLEET_EXECUTOR": "openclaw_gateway",
                "AGENT_FLEET_OPENCLAW_BIN": binpath,
                "AGENT_FLEET_GATEWAY_AGENT_MAP_JSON": '{"main":"main"}',
            })


class TestCancellation(FakeCliCase):
    def test_pre_cancelled_returns_stopped_without_spawn(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath)
        out = ex.execute(make_task(), lambda: True)
        self.assertFalse(out.ok)
        self.assertTrue(out.stopped)
        self.assertFalse(Path(self.capture).exists())

    def test_sigterm_cancellation_confirmed_stopped(self):
        body = """
import signal, sys, time
def _term(signum, frame):
    sys.stdout.write("terminated-cleanly\\n"); sys.stdout.flush()
    sys.exit(0)
signal.signal(signal.SIGTERM, _term)
sys.stdin.buffer.read()
print("ready", flush=True)
time.sleep(60)
"""
        binpath = write_fake_cli(self.tmp.name, body)
        ex = self.executor(binpath, cancel_grace_seconds=2.0)

        calls = {"n": 0}

        def is_cancelled():
            calls["n"] += 1
            return calls["n"] >= 3

        t0 = time.time()
        out = ex.execute(make_task(), is_cancelled)
        self.assertLess(time.time() - t0, 15)
        self.assertFalse(out.ok)
        self.assertTrue(out.stopped, out.error)
        self.assertIsNone(out.error)

    def test_forced_kill_cancel_unconfirmed(self):
        body = """
import signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
sys.stdin.buffer.read()
print("ready", flush=True)
time.sleep(60)
"""
        binpath = write_fake_cli(self.tmp.name, body)
        ex = self.executor(binpath, cancel_grace_seconds=0.5)
        calls = {"n": 0}

        def cancelled_after_start():
            calls["n"] += 1
            return calls["n"] >= 3

        out = ex.execute(make_task(), cancelled_after_start)
        self.assertFalse(out.ok)
        self.assertFalse(out.stopped, "SIGKILL path must never claim a confirmed stop")
        self.assertEqual(out.error["code"], "gateway_cancel_unconfirmed")
        self.assertFalse(out.error["retryable"])
        self.assertNotIn(SECRET_MARKER, json.dumps(out.error))


class TestTimeoutAndBadOutput(FakeCliCase):
    def test_timeout_is_controlled_nonretryable(self):
        body = """
import sys, time
sys.stdin.buffer.read()
time.sleep(60)
"""
        binpath = write_fake_cli(self.tmp.name, body)
        ex = self.executor(binpath, timeout_seconds=1, cancel_grace_seconds=0.5)
        t0 = time.time()
        out = ex.execute(make_task(), NEVER)
        self.assertLess(time.time() - t0, 15)
        self.assertFalse(out.ok)
        self.assertEqual(out.error["code"], "gateway_timeout")
        self.assertFalse(out.error["retryable"])

    def test_oversized_stdout_rejected(self):
        body = """
import sys
sys.stdin.buffer.read()
sys.stdout.write("x" * 200000)
sys.stdout.flush()
"""
        binpath = write_fake_cli(self.tmp.name, body)
        ex = self.executor(binpath, max_stdout_bytes=4096, max_stderr_bytes=4096,
                           cancel_grace_seconds=0.5)
        out = ex.execute(make_task(), NEVER)
        self.assertFalse(out.ok)
        self.assertEqual(out.error["code"], "gateway_output_too_large")
        self.assertNotIn("x" * 100, json.dumps(out.error))

    def test_illegal_json_and_nonzero_exit_do_not_leak(self):
        for body, code in (
            ('import sys; sys.stdin.buffer.read(); print("not-json SECRET")', "gateway_invalid_json"),
            ('import sys; sys.stdin.buffer.read(); sys.stderr.write("boom SECRET\\n"); sys.exit(7)', None),
        ):
            body2 = body.replace("SECRET", SECRET_MARKER)
            binpath = write_fake_cli(self.tmp.name, body2)
            ex = self.executor(binpath, cancel_grace_seconds=0.5)
            out = ex.execute(make_task(), NEVER)
            self.assertFalse(out.ok)
            self.assertFalse(out.error["retryable"])
            self.assertNotIn(SECRET_MARKER, json.dumps(out.error))
            self.assertNotIn(SECRET_MARKER, json.dumps(out.checkpoints))
            if code:
                self.assertEqual(out.error["code"], code)

    def test_failure_envelope_is_failed_not_ok(self):
        body = """
import json, sys
sys.stdin.buffer.read()
print(json.dumps({"ok": False, "error": {"type": "cli_error", "message": "nope SECRET"}}))
"""
        binpath = write_fake_cli(self.tmp.name, body.replace("SECRET", SECRET_MARKER))
        ex = self.executor(binpath)
        out = ex.execute(make_task(), NEVER)
        self.assertFalse(out.ok)
        # exit code is 0 on the CLI side; envelope ok=false -> rejected
        self.assertIn(out.error["code"], ("gateway_rejected", "gateway_invalid_result"))
        self.assertFalse(out.error["retryable"])
        self.assertNotIn(SECRET_MARKER, json.dumps(out.error))


class TestAdapterIntegration(FakeCliCase):
    """One real-HTTP NodeAdapter + fake-CLI end-to-end check."""

    def test_adapter_with_gateway_executor_roundtrip(self):
        control = secrets.token_urlsafe(24)
        node_tok = secrets.token_urlsafe(24)
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        server = create_server(
            host="127.0.0.1", port=0, db_path=":memory:", lease_seconds=10,
            control_tokens={control: ["dispatcher", "viewer", "auditor",
                                       "takeover-approver", "node-manager"]},
            node_tokens={node_tok: "node-a"})
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"
        adapter = None
        try:
            req = urllib.request.Request(base + "/v1/tasks", method="POST",
                                         data=json.dumps({
                                             "idempotency_key": "idem-gw-001",
                                             "mode": "dedicated",
                                             "target": {"node_id": "node-a",
                                                        "agent_id": "agent-one",
                                                        "required_capabilities": ["research"]},
                                             "input": {"prompt": "hello"},
                                             "acceptance": ["summary"],
                                             "budget": {"time_limit_seconds": 120, "token_limit": 1000},
                                             "permission_scope": ["tasks.create", "tasks.read"],
                                         }).encode())
            req.add_header("Authorization", "Bearer " + control)
            req.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(req, timeout=5) as r:
                created = json.loads(r.read().decode())
            tid = created["task_id"]

            cfg = AdapterConfig.from_env({
                "control_url": base, "node_token": node_tok, "node_id": "node-a",
                "capabilities": ("research",),
                "db_path": str(Path(self.tmp.name) / "gw.db"),
                "poll_interval_seconds": 0.05, "request_timeout_seconds": 5.0,
                "max_tasks_per_claim": 5, "backoff_base_seconds": 0.05,
                "backoff_max_seconds": 0.5})
            adapter = NodeAdapter(cfg, executor=self.executor(binpath))
            adapter.step_once()
            deadline = time.time() + 10
            state = None
            while time.time() < deadline:
                q = urllib.request.Request(base + f"/v1/tasks/{tid}")
                q.add_header("Authorization", "Bearer " + control)
                try:
                    with urllib.request.urlopen(q, timeout=5) as r:
                        state = json.loads(r.read().decode())
                except urllib.error.HTTPError:
                    state = None
                if state and state.get("state") == "done":
                    break
                time.sleep(0.1)
            self.assertIsNotNone(state)
            self.assertEqual(state.get("state"), "done", state)
            self.assertTrue(
                (state.get("result_ref") or "").startswith("result://openclaw-gateway/"),
                state)
            self.assertNotIn(SECRET_MARKER, json.dumps(state))
        finally:
            if adapter is not None:
                adapter.close()
            server.shutdown(); server.server_close(); server.store_obj.close()


class _FakeStartupInfo:
    """Stand-in for subprocess.STARTUPINFO on POSIX test hosts."""

    def __init__(self):
        self.dwFlags = 0
        self.wShowWindow = 1  # SW_SHOWNORMAL default-ish; helper must hide it


class TestWindowsHiddenConsole(FakeCliCase):
    """Windows ``openclaw.cmd`` must not flash a console window.

    The helper is exercised with a simulated ``nt`` platform plus a
    fake STARTUPINFO (POSIX hosts have no real one), and the executor's
    Popen call is captured with a mock -- no real window is ever
    created.  POSIX must receive no startupinfo/creationflags at all.
    """

    def test_windows_popen_gets_hidden_startupinfo_and_flags(self):
        import agent_fleet_adapter.gateway_executor as gw
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath)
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

        real_helper = gw.hidden_console_popen_kwargs
        with mock.patch.object(subprocess, "STARTUPINFO",
                               _FakeStartupInfo, create=True), \
                mock.patch.object(gw, "hidden_console_popen_kwargs",
                                  lambda *a, **k: real_helper("nt")), \
                mock.patch.object(gw.subprocess, "Popen", capturing_popen):
            outcome = ex.execute(make_task(), NEVER)
        self.assertTrue(outcome.ok, outcome)
        self.assertEqual(seen.get("shell"), False)
        si = seen.get("startupinfo")
        self.assertIsInstance(si, _FakeStartupInfo)
        self.assertTrue(si.dwFlags & 0x00000001)  # STARTF_USESHOWWINDOW
        self.assertEqual(si.wShowWindow, 0)  # SW_HIDE
        self.assertTrue(seen.get("creationflags", 0) & 0x08000000)  # CREATE_NO_WINDOW

    def test_posix_popen_gets_no_windows_kwargs(self):
        import agent_fleet_adapter.gateway_executor as gw
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath)
        seen = {}
        real_popen = subprocess.Popen

        def capturing_popen(argv, **kw):
            seen.update(kw)
            return real_popen(argv, **kw)

        with mock.patch.object(gw.subprocess, "Popen", capturing_popen):
            outcome = ex.execute(make_task(), NEVER)
        self.assertTrue(outcome.ok, outcome)
        self.assertNotIn("startupinfo", seen)
        self.assertNotIn("creationflags", seen)


if __name__ == "__main__":
    unittest.main()


class TestFleetDecision(FakeCliCase):
    """ADR-0010：_fleet_decision 后缀注入与 FLEET_DECISION 解析（假 CLI）。"""

    def _script(self, final_text):
        return f"""
import json, sys
_ = sys.stdin.buffer.read()
_env = {{"ok": True, "status": "ok", "result": {{"payloads": [{{"text": {final_text!r}}}]}}}}
print(json.dumps(_env))
"""

    def test_suffix_injected_into_prompt_and_decision_parsed(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath)
        # 先用捕获脚本验证 stdin 含后缀（prompt 文本末尾追加）
        task = make_task(inp={"prompt": "review it",
                              "_fleet_decision": {"key": "route", "allowed": ["approve", "reject"]}})
        out = ex.execute(task, NEVER)
        self.assertTrue(out.ok, out.error)
        stdin = self.read_capture()["stdin"]
        self.assertIn("[fleet] 完成后最后一行输出 FLEET_DECISION: <value>，可选：approve|reject", stdin)
        self.assertIn("review it", stdin)
        # 本地 task 对象展示不变
        self.assertEqual(task["input"]["prompt"], "review it")

    def test_parse_last_valid_decision(self):
        binpath = write_fake_cli(self.tmp.name, self._script(
            "done.\nFLEET_DECISION: reject\nFLEET_DECISION: approve"))
        ex = self.executor(binpath)
        task = make_task(inp={"prompt": "review",
                              "_fleet_decision": {"allowed": ["approve", "reject"]}})
        out = ex.execute(task, NEVER)
        self.assertTrue(out.ok, out.error)
        self.assertEqual(out.decision, "approve")

    def test_invalid_decision_value_ignored(self):
        binpath = write_fake_cli(self.tmp.name, self._script("done\nFLEET_DECISION: maybe"))
        ex = self.executor(binpath)
        task = make_task(inp={"prompt": "review",
                              "_fleet_decision": {"allowed": ["approve", "reject"]}})
        out = ex.execute(task, NEVER)
        self.assertTrue(out.ok, out.error)
        self.assertIsNone(out.decision)

    def test_missing_decision_marker(self):
        binpath = write_fake_cli(self.tmp.name, self._script("just a summary"))
        ex = self.executor(binpath)
        task = make_task(inp={"prompt": "review",
                              "_fleet_decision": {"allowed": ["approve"]}})
        out = ex.execute(task, NEVER)
        self.assertTrue(out.ok, out.error)
        self.assertIsNone(out.decision)

    def test_no_fleet_field_no_suffix_no_decision(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath)
        out = ex.execute(make_task(), NEVER)
        self.assertTrue(out.ok, out.error)
        self.assertNotIn("FLEET_DECISION", self.read_capture()["stdin"])
        self.assertIsNone(out.decision)

    def test_malformed_fleet_field_ignored(self):
        binpath = write_fake_cli(self.tmp.name, emit_env_script())
        ex = self.executor(binpath)
        task = make_task(inp={"prompt": "x", "_fleet_decision": {"allowed": "approve"}})
        out = ex.execute(task, NEVER)
        self.assertTrue(out.ok, out.error)
        self.assertNotIn("[fleet]", self.read_capture()["stdin"])
        self.assertIsNone(out.decision)

    def test_long_output_still_parses_last_line_safely(self):
        long_text = ("x" * 5000) + "\nFLEET_DECISION:   approve  \n(trailing)"
        binpath = write_fake_cli(self.tmp.name, self._script(long_text))
        ex = self.executor(binpath, max_stdout_bytes=1024 * 1024)
        task = make_task(inp={"prompt": "review",
                              "_fleet_decision": {"allowed": ["approve", "reject"]}})
        out = ex.execute(task, NEVER)
        self.assertTrue(out.ok, out.error)
        self.assertEqual(out.decision, "approve")
