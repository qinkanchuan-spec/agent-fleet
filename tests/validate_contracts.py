#!/usr/bin/env python3
"""Validate project contract structure using only the Python standard library."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parents[1]


def fail(message: str) -> None:
    print(f"FAIL: {message}", file=sys.stderr)
    raise SystemExit(1)


def load_json(relative: str) -> dict:
    path = ROOT / relative
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"cannot load {relative}: {exc}")


def main() -> None:
    required = [
        "AGENTS.md",
        "README.md",
        "docs/specs/SPEC.md",
        "docs/specs/acceptance-tests.md",
        "docs/specs/spec-review-2026-12-20.md",
        "docs/specs/phase1-contract-proposal.md",
        "docs/specs/phase1-runtime-events-proposal.md",
        "docs/specs/node-cancellation-channel-proposal.md",
        "docs/specs/node-boundary-inventory.md",
        "docs/decisions/0002-phase1-contract.md",
        "docs/decisions/0003-runtime-events.md",
        "docs/decisions/0004-node-cancellation-channel.md",
        "docs/api/openapi.yaml",
        "docs/schemas/agentcard.schema.json",
        "docs/schemas/task.schema.json",
        "docs/architecture/agent-fleet-architecture.html",
    ]
    missing = [item for item in required if not (ROOT / item).is_file()]
    if missing:
        fail("missing files: " + ", ".join(missing))

    agentcard = load_json("docs/schemas/agentcard.schema.json")
    task = load_json("docs/schemas/task.schema.json")
    if agentcard.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
        fail("AgentCard must use JSON Schema 2020-12")
    if task.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
        fail("Task must use JSON Schema 2020-12")
    if "credential_ref" not in agentcard.get("properties", {}):
        fail("AgentCard credential_ref is missing")
    task_text = json.dumps(task)
    if "fencing_token" not in task_text:
        fail("Task fencing token contract is missing")
    required_task_fields = {
        "task_id", "idempotency_key", "mode", "target", "input",
        "acceptance", "budget", "permission_scope",
        "permission_catalog_version", "state", "sequence",
        "created_at", "updated_at",
    }
    missing_task_fields = required_task_fields - set(task.get("required", []))
    if missing_task_fields:
        fail("Task required fields missing: " + ", ".join(sorted(missing_task_fields)))
    task_states = set(task.get("properties", {}).get("state", {}).get("enum", []))
    expected_states = {
        "pending", "leased", "running", "checkpointed", "done", "failed",
        "retrying", "dead", "cancelling", "cancelled",
    }
    if task_states != expected_states:
        fail("Task state enum does not match SPEC state machine")
    budget = task.get("properties", {}).get("budget", {})
    if "time_limit_seconds" not in budget.get("required", []):
        fail("Task budget must require time_limit_seconds")
    if '"result_ref"' not in task_text or '"const": "done"' not in task_text:
        fail("Done tasks must require result_ref")
    target = task.get("properties", {}).get("target", {})
    if "node_id" in target.get("required", []):
        fail("Generic tasks must not require target.node_id")
    if '"required": ["node_id", "agent_id"]' not in task_text:
        fail("Dedicated tasks must require both target.node_id and target.agent_id")
    if '"permission_catalog_version"' not in task_text:
        fail("Task must record permission_catalog_version")
    lease = task.get("properties", {}).get("lease", {})
    if "node_id" not in lease.get("required", []):
        fail("Task lease must record the assigned node_id")

    spec = (ROOT / "docs/specs/SPEC.md").read_text(encoding="utf-8")
    for marker in [
        "0.4.0-draft", "exactly-once", "at-least-once", "cancelling",
        "RFC 8785", "embro", "3D", "科技感", "Glassmorphism", "动感",
        "permission_catalog_version", "dedicated_cross_node_forbidden",
        "ADR-0002", "ADR-0003", "ADR-0004", "/v1/tasks/{task_id}/running",
        "/v1/tasks/{task_id}/failed",
    ]:
        if marker not in spec:
            fail(f"SPEC marker missing: {marker}")

    openapi = (ROOT / "docs/api/openapi.yaml").read_text(encoding="utf-8")
    for marker in [
        "openapi: 3.1.0", "/v1/tasks:", "/v1/map/summary:",
        "/v1/audit/events:", "NodeBearer:", "permission_scope",
        "draining", "Idempotent replay", "/v1/node/tasks/claim",
        "/v1/tasks/{task_id}/result", "/v1/tasks/{task_id}/cancellation-ack",
        "/v1/tasks/{task_id}/takeover-requests/{request_id}/decision",
        "/v1/agents/{agent_id}/status", "/v1/permissions", "If-Match",
        "CheckpointReceipt", "version_conflict", "stale_checkpoint_sequence",
        "New AgentCard created", "Idempotent replay of the existing takeover request",
        "/v1/node/tasks/{task_id}", "NodeFencingToken",
        "/v1/workflows", "/v1/workflows/{workflow_id}",
        "/v1/workflows/{workflow_id}/runs", "/v1/workflow-runs",
        "/v1/workflow-runs/{run_id}", "listWorkflowRuns",
        "WorkflowRunSummary", "WorkflowRunListResponse",
        "/v1/workflow-runs/{run_id}/messages", "/v1/node/messages",
        "/v1/node/messages/{message_id}/ack",
        "/v1/workflow-runs/{run_id}/changes/{proposal_id}/approve",
        "createAgentMessage", "claimNodeMessages", "ackAgentMessage",
        "AgentMessage", "WorkflowDynamic", "request_reassign",
        "/v1/workflow-runs/{run_id}/resume", "/v1/guard/events",
        "/v1/guard/quarantine", "/v1/agents/{agent_id}/release",
        "/v1/nodes/{node_id}/release", "resumeWorkflowRun", "listGuardEvents",
        "listGuardQuarantine", "GuardEvent", "GuardQuarantineItem",
        "GuardReleaseResponse", "acceptance_contains", "requires_evidence",
        "paused",
    ]:
        if marker not in openapi:
            fail(f"OpenAPI marker missing: {marker}")

    proposal = (ROOT / "docs/specs/phase1-contract-proposal.md").read_text(encoding="utf-8")
    for marker in [
        "APPROVED / MERGED", "D-01", "D-08", "行为矩阵",
        "/v1/node/tasks/claim", "/result", "/cancellation-ack",
        "/decision", "If-Match", "permission_catalog_version",
    ]:
        if marker not in proposal:
            fail(f"Phase 1 proposal marker missing: {marker}")

    acceptance = (ROOT / "docs/specs/acceptance-tests.md").read_text(encoding="utf-8")
    for marker in [
        "AT-001", "AT-106", "AT-107", "AT-108", "AT-109", "AT-110",
        "AT-111", "AT-112", "AT-113", "AT-114", "AT-208", "AT-307", "node-boundary-inventory.md",
    ]:
        if marker not in acceptance:
            fail(f"Acceptance marker missing: {marker}")

    runtime_proposal = (ROOT / "docs/specs/phase1-runtime-events-proposal.md").read_text(encoding="utf-8")
    for marker in ["APPROVED / MERGED", "D-09", "D-10", "failure_conflict"]:
        if marker not in runtime_proposal:
            fail(f"Runtime events proposal marker missing: {marker}")

    cancellation_proposal = (ROOT / "docs/specs/node-cancellation-channel-proposal.md").read_text(encoding="utf-8")
    for marker in ["APPROVED / MERGED", "NodeBearer", "stale_fencing_token", "404"]:
        if marker not in cancellation_proposal:
            fail(f"Node cancellation proposal marker missing: {marker}")

    architecture = (ROOT / "docs/architecture/agent-fleet-architecture.html").read_text(encoding="utf-8")
    for stale_marker in ['"gateway":', '"allowed":']:
        if stale_marker in architecture:
            fail(f"Architecture example contains stale AgentCard field: {stale_marker}")

    secret_pattern = re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk|ghp|gho|glpat|xoxb)-[A-Za-z0-9_-]{16,}"
    )
    for path in ROOT.rglob("*"):
        if not path.is_file() or ".git" in path.parts:
            continue
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".pyc"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if secret_pattern.search(text):
            fail(f"secret-like pattern found in {path.relative_to(ROOT)}")

    print("PASS: project files, JSON Schema structure, OpenAPI markers, and secret scan")


if __name__ == "__main__":
    main()
