"""Pluggable executor interface + clearly-labelled demo/no-op executor.

The demo executor is deterministic and side-effect free: it does not run
shell commands, call external services, or touch any real OpenClaw Gateway.
A real Gateway executor requires a separate security PoC (per SPEC §9) and
is intentionally NOT implemented here.
"""
from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable


@dataclass
class ExecutionOutcome:
    ok: bool
    result_ref: str = ""
    checkpoints: tuple = ()          # tuple of (sequence:int, summary:str)
    error: dict | None = None        # {"code","message","retryable"} when not ok
    stopped: bool = False            # honour a cancellation request
    decision: str | None = None      # ADR-0010：受控决策值（已校验在 allowed 内）


class Executor(ABC):
    """Local execution plugin. Implementations run on the node, locally."""

    name = "base"

    @abstractmethod
    def execute(self, task: dict, is_cancelled: Callable[[], bool]) -> ExecutionOutcome:
        """Run one claimed task. Must check is_cancelled() between steps."""
        raise NotImplementedError


class DemoNoopExecutor(Executor):
    """DEMO ONLY: deterministic pseudo-execution with no real side effects."""

    name = "demo-executor-noop"

    def execute(self, task: dict, is_cancelled: Callable[[], bool]) -> ExecutionOutcome:
        task_id = str(task.get("task_id", ""))
        digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]
        summary = json.dumps(task.get("input") or {}, sort_keys=True)[:200]
        checkpoints = ((1, f"demo checkpoint: input={summary}"),)
        for _seq, _s in checkpoints:
            if is_cancelled():
                return ExecutionOutcome(ok=False, checkpoints=((1, "demo: cancelled before execution"),), stopped=True)
        if is_cancelled():
            return ExecutionOutcome(ok=False, stopped=True)
        return ExecutionOutcome(
            ok=True,
            result_ref=f"result://demo/{task_id}/{digest}",
            checkpoints=checkpoints,
        )
