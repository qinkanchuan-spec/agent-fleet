"""ADR-0011 适配器 Messenger 测试（假 client / 假投递，不启真 gateway）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_fleet_adapter.client import AuthError  # noqa: E402
from agent_fleet_adapter.config import AdapterConfig  # noqa: E402
from agent_fleet_adapter.messenger import Messenger, build_messenger  # noqa: E402
from agent_fleet_adapter.store import AdapterStore  # noqa: E402
import tempfile  # noqa: E402


class FakeClient:
    def __init__(self, items=None, auth_fail=False):
        self.items = items or []
        self.auth_fail = auth_fail
        self.acks = []
        self.created = []

    def claim_messages(self, node_id, limit=20):
        if self.auth_fail:
            raise AuthError(401, "unauthorized", "bad")
        return list(self.items)[:limit]

    def ack_message(self, message_id, status, error=None):
        self.acks.append((message_id, status, error))
        return {"message_id": message_id, "state": status}

    def create_message(self, run_id, payload):
        self.created.append((run_id, payload))
        return {"message_id": payload.get("message_id")}


def cfg_mod(enabled):
    return SimpleNamespace(node_id="node-a", messages_enabled=enabled)


class TestMessenger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AdapterStore(str(Path(self.tmp.name) / "adapter.db"))

    def tearDown(self):
        self.store.close(); self.tmp.cleanup()

    def msg(self, mid="msg-1", **kw):
        m = {"message_id": mid, "run_id": "run-1", "from_step_id": "s1", "to_step_id": "s2",
             "from_agent_id": "agent-one", "to_agent_id": "agent-two", "kind": "chat",
             "body": "hello", "reply_expected": False, "correlation_id": None}
        m.update(kw)
        return m

    def test_disabled_returns_none(self):
        self.assertIsNone(build_messenger(cfg_mod(False), FakeClient()))
        self.assertIsNotNone(build_messenger(cfg_mod(True), FakeClient()))

    def test_deliver_ack_and_reply(self):
        client = FakeClient([self.msg(reply_expected=True)])
        calls = []

        def deliver(m):
            calls.append(m["message_id"])
            return (True, "reply-text", None)

        msgr = Messenger(client, cfg_mod(True), store=self.store, deliver_fn=deliver)
        res = msgr.poll_once()
        self.assertEqual(res["delivered"], 1)
        self.assertEqual(res["replies"], 1)
        self.assertEqual(client.acks, [("msg-1", "acked", None)])
        self.assertEqual(client.created[0][1]["kind"], "reply")
        self.assertEqual(client.created[0][1]["correlation_id"], "msg-1")
        self.assertEqual(client.created[0][1]["from_step_id"], "s2")
        self.assertEqual(client.created[0][1]["to_step_id"], "s1")

    def test_dedup_second_poll_skips(self):
        client = FakeClient([self.msg()])
        calls = []
        msgr = Messenger(client, cfg_mod(True), store=self.store,
                         deliver_fn=lambda m: (calls.append(m["message_id"]) or (True, None, None)))
        msgr.poll_once()
        res2 = msgr.poll_once()
        self.assertEqual(len(calls), 1)
        self.assertEqual(res2["skipped"], 1)

    def test_failure_retryable_vs_terminal_and_no_block(self):
        client = FakeClient([self.msg("m-timeout"), self.msg("m-unmapped")])
        def deliver(m):
            if m["message_id"] == "m-timeout":
                return (False, None, "gateway_timeout")
            return (False, None, "agent_unmapped")
        msgr = Messenger(client, cfg_mod(True), store=self.store, deliver_fn=deliver)
        res = msgr.poll_once()
        self.assertEqual(res["failed"], 2)
        self.assertIn(("m-timeout", "delivered", "gateway_timeout"), client.acks)
        self.assertIn(("m-unmapped", "failed", "agent_unmapped"), client.acks)

    def test_auth_error_propagates(self):
        client = FakeClient(auth_fail=True)
        msgr = Messenger(client, cfg_mod(True), store=self.store, deliver_fn=lambda m: (True, None, None))
        with self.assertRaises(AuthError):
            msgr.poll_once()

    def test_max_two_per_round(self):
        items = [self.msg(f"msg-{i}") for i in range(5)]
        client = FakeClient(items)
        msgr = Messenger(client, cfg_mod(True), store=self.store, deliver_fn=lambda m: (True, None, None))
        res = msgr.poll_once()
        self.assertEqual(res["delivered"], 2)


class TestAdapterConfigMessages(unittest.TestCase):
    def test_default_disabled_and_env(self):
        import os
        old = os.environ.pop("AGENT_FLEET_MESSAGES_ENABLED", None)
        try:
            # from_env 需要 token/node 必填
            os.environ["AGENT_FLEET_NODE_TOKEN"] = "t" * 8
            os.environ["AGENT_FLEET_NODE_ID"] = "node-a"
            os.environ["AGENT_FLEET_ADAPTER_DB"] = ":memory:"
            cfg = AdapterConfig.from_env()
            self.assertFalse(cfg.messages_enabled)
            os.environ["AGENT_FLEET_MESSAGES_ENABLED"] = "1"
            cfg2 = AdapterConfig.from_env()
            self.assertTrue(cfg2.messages_enabled)
        finally:
            for k in ("AGENT_FLEET_NODE_TOKEN", "AGENT_FLEET_NODE_ID", "AGENT_FLEET_ADAPTER_DB"):
                os.environ.pop(k, None)
            os.environ.pop("AGENT_FLEET_MESSAGES_ENABLED", None)
            if old is not None:
                os.environ["AGENT_FLEET_MESSAGES_ENABLED"] = old


if __name__ == "__main__":
    unittest.main()


class TestAdapterMessengerWiring(unittest.TestCase):
    """适配器主循环必须真正调用 messenger.poll_once（ADR-0011 接线）。"""

    def _adapter(self, enabled):
        from unittest import mock
        from agent_fleet_adapter import adapter as adapter_mod
        from agent_fleet_adapter.executor import DemoNoopExecutor

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = AdapterConfig.from_env({
            "node_token": "x" * 20, "node_id": "node-a",
            "db_path": str(Path(tmp.name) / "adapter.db"),
            "control_url": "http://127.0.0.1:1",
            "messages_enabled": enabled,
        })

        class _Client:
            def claim(self, *a, **kw):
                return []
            def claim_messages(self, *a, **kw):
                return []
            def ack_message(self, *a, **kw):
                return {}
            def create_message(self, *a, **kw):
                return {}
            def get_active_tasks(self, *a, **kw):
                return []

        polled = []

        class _Msg:
            def poll_once(self):
                polled.append(True)

        with mock.patch.object(adapter_mod, "build_messenger",
                               return_value=_Msg() if enabled else None):
            a = adapter_mod.NodeAdapter(cfg, executor=DemoNoopExecutor(),
                                        client=_Client())
        self.addCleanup(a.close)
        return a, polled

    def test_step_once_polls_messages_when_enabled(self):
        a, polled = self._adapter(True)
        a.step_once()
        self.assertEqual(polled, [True])

    def test_step_once_skips_messages_when_disabled(self):
        a, polled = self._adapter(False)
        a.step_once()
        self.assertEqual(polled, [])
        self.assertIsNone(a.messenger)
