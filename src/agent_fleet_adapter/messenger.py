"""ADR-0011 节点侧消息投递：轮询本节点消息 → gateway CLI 投递 → ack。

安全约束与 gateway_executor 一致：固定 argv、绝对路径、超时、隐藏
控制台、AGENT_FLEET_* 环境清除、输出有界。正文不写日志。
缺省关闭（AGENT_FLEET_MESSAGES_ENABLED=0），开启才轮询，兼容旧节点。
失败不阻塞任务循环：AuthError 向上传播（与 adapter 主循环一致），
其余异常在本模块内记录并 ack failed。其中 Transient 走 delivered
续租等待重投（不立即 failed）。
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import uuid
from typing import Callable

from .client import AuthError, Client, TransientError
from .gateway_executor import _extract_final_text, _INVALID, build_session_key, OpenClawGatewayExecutor as _GW
from ._win_hidden import hidden_console_popen_kwargs

MAX_PER_ROUND = 2
_REPLY_MAX_BYTES = 2048


def _log(msg: str):
    try:
        import sys
        sys.stderr.write(msg + "\n"); sys.stderr.flush()
    except Exception:
        pass


class Messenger:
    def __init__(self, client: Client, cfg, executor=None, store=None,
                 deliver_fn: Callable[[dict], tuple[bool, str | None, str | None]] | None = None,
                 local_agent_resolver: Callable[[str], str | None] | None = None):
        self.client = client
        self.cfg = cfg
        self.store = store
        self.executor = executor
        self.deliver_fn = deliver_fn
        self.local_agent_resolver = local_agent_resolver

    # -- gateway 投递（复用 executor 约束；无 executor 时走 deliver_fn/假 CLI 注入）
    def _deliver_via_gateway(self, msg: dict) -> tuple[bool, str | None, str | None]:
        """返回 (ok, reply_text, error_code)。ok=False 时 error_code 为机器码。"""
        body = msg.get("body") or ""
        if not body.strip():
            return (False, None, "empty_body")
        to_agent = msg.get("to_agent_id") or ""
        ex = self.executor
        if ex is None:
            return (False, None, "gateway_unavailable")
        # 解析本地 agent：优先注入解析器，其次 executor 自身映射
        local_id = None
        if self.local_agent_resolver is not None:
            local_id = self.local_agent_resolver(to_agent)
        if local_id is None:
            resolver = getattr(ex, "_resolve_local_agent_id", None)
            if callable(resolver) and to_agent:
                try:
                    local_id = resolver(to_agent)
                except Exception:
                    local_id = None
        if not local_id:
            return (False, None, "agent_unmapped")
        # 校验目标智能体在本节点：已注册智能体须属于本节点（消息 to_agent
        # 由控制面按步骤 target 填入；此处再查本地映射存在性）。
        mid = msg.get("message_id") or ""
        session_key = build_session_key(local_id, f"fleet-msg-{mid}" if not mid.startswith("fleet-msg-") else mid)
        # build_session_key 生成 agent:<local>:fleet-<task>；任务要求
        # session key 形如 agent:<local>:fleet-msg-<message_id>，
        # 故 task_id 传 "msg-<message_id>" 时 fleet-msg-<id> 即 fleet-msg-<id>。
        argv = ex._argv(local_id, session_key)
        child_env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_FLEET_")}
        payload = body.encode("utf-8")
        try:
            proc = subprocess.Popen(argv, shell=False, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env=child_env, close_fds=True, **hidden_console_popen_kwargs())
        except OSError:
            return (False, None, "gateway_spawn_failed")
        out_box: dict = {}
        err_box: dict = {}
        writer = threading.Thread(target=_GW._write_stdin, args=(proc.stdin, payload), daemon=True)
        readers = [
            threading.Thread(target=_GW._drain, args=(proc.stdout, ex.max_stdout_bytes, out_box, "stdout"), daemon=True),
            threading.Thread(target=_GW._drain, args=(proc.stderr, ex.max_stderr_bytes, err_box, "stderr"), daemon=True),
        ]
        for t in readers:
            t.start()
        writer.start()
        deadline = time.monotonic() + float(getattr(ex, "timeout_seconds", 120))
        try:
            while proc.poll() is None:
                if out_box.get("stdout_overflow") or err_box.get("stderr_overflow"):
                    _GW._terminate(proc, ex.cancel_grace_seconds)
                    return (False, None, "gateway_output_too_large")
                if time.monotonic() >= deadline:
                    _GW._terminate(proc, ex.cancel_grace_seconds)
                    return (False, None, "gateway_timeout")
                time.sleep(float(getattr(ex, "poll_interval_seconds", 0.2)))
            try:
                proc.wait(timeout=max(1.0, ex.cancel_grace_seconds))
            except subprocess.TimeoutExpired:
                _GW._terminate(proc, ex.cancel_grace_seconds)
        finally:
            for t in readers:
                t.join(timeout=5)
            writer.join(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
            try:
                if proc.poll() is None:
                    proc.kill(); proc.wait(timeout=5)
            except Exception:
                pass
        if proc.returncode != 0:
            return (False, None, "gateway_exit_nonzero")
        raw = out_box.get("stdout", b"") or b""
        try:
            text = raw.decode("utf-8")
            data = json.loads(text) if text.strip() else None
        except Exception:
            return (False, None, "gateway_invalid_json")
        final_text = _extract_final_text(data)
        if final_text is _INVALID:
            return (False, None, "gateway_invalid_result")
        if final_text is None:
            return (False, None, "gateway_rejected")
        return (True, final_text, None)

    def poll_once(self, limit: int = MAX_PER_ROUND) -> dict:
        """一轮：拉取本节点消息（最多 limit 条），逐条投递并 ack。
        返回统计。AuthError 向上抛；其余 client 错误本轮跳过不阻塞。"""
        summary = {"polled": 0, "delivered": 0, "acked": 0, "failed": 0, "skipped": 0, "replies": 0}
        try:
            items = self.client.claim_messages(self.cfg.node_id, limit=limit)
        except AuthError:
            raise
        except TransientError as e:
            _log(f"messenger node={self.cfg.node_id} claim_transient code={e.code}")
            return summary
        except Exception as e:
            _log(f"messenger node={self.cfg.node_id} claim_error type={type(e).__name__}")
            return summary
        summary["polled"] = len(items)
        for msg in items[:limit]:
            mid = msg.get("message_id") or ""
            # 本地去重（持久化）
            if self.store is not None and mid and self.store.has_seen_message(mid):
                summary["skipped"] += 1
                try:
                    self.client.ack_message(mid, "acked")
                except Exception:
                    pass
                continue
            try:
                if self.deliver_fn is not None:
                    ok, reply_text, err_code = self.deliver_fn(msg)
                else:
                    ok, reply_text, err_code = self._deliver_via_gateway(msg)
            except AuthError:
                raise
            except Exception as e:
                _log(f"messenger node={self.cfg.node_id} deliver_internal type={type(e).__name__} msg={mid}")
                ok, reply_text, err_code = False, None, "deliver_internal"
            if self.store is not None and mid:
                self.store.mark_message_seen(mid, "acked" if ok else "failed")
            if ok:
                summary["delivered"] += 1
                # chat 且 reply_expected → 回发 reply（上限内截断）
                if msg.get("kind") == "chat" and msg.get("reply_expected") and reply_text:
                    try:
                        txt = reply_text.encode("utf-8")[:_REPLY_MAX_BYTES].decode("utf-8", "ignore")
                        self.client.create_message(msg.get("run_id"), {
                            "message_id": "msg-" + uuid.uuid4().hex,
                            "from_step_id": msg.get("to_step_id"),
                            "to_step_id": msg.get("from_step_id"),
                            "kind": "reply", "body": txt,
                            "correlation_id": mid,
                        })
                        summary["replies"] += 1
                    except AuthError:
                        raise
                    except Exception as e:
                        _log(f"messenger node={self.cfg.node_id} reply_failed type={type(e).__name__} msg={mid}")
                try:
                    self.client.ack_message(mid, "acked")
                    summary["acked"] += 1
                except AuthError:
                    raise
                except Exception:
                    pass
            else:
                summary["failed"] += 1
                code = err_code or "delivery_failed"
                # 可重试类错误 ack delivered 续租等待重投；不可重试 ack failed
                retryable = code in ("gateway_timeout", "gateway_spawn_failed", "gateway_exit_nonzero")
                try:
                    if retryable:
                        self.client.ack_message(mid, "delivered", error=code)
                    else:
                        self.client.ack_message(mid, "failed", error=code)
                except AuthError:
                    raise
                except Exception:
                    pass
        return summary


def build_messenger(cfg, client: Client, executor=None, store=None,
                    deliver_fn=None, local_agent_resolver=None) -> Messenger | None:
    """开关关闭返回 None（旧节点行为不变）。"""
    if not getattr(cfg, "messages_enabled", False):
        return None
    return Messenger(client, cfg, executor=executor, store=store,
                     deliver_fn=deliver_fn, local_agent_resolver=local_agent_resolver)
