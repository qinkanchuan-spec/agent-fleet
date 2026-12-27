# AGENTS.md — Agent Fleet project rules

## Goal

Build a layered multi-node agent network: a control plane owns the authoritative registry, scheduling and task ledger; each node keeps its own Gateway, agents, memory, tools and credentials; the website provides a map and controlled operations.

## Current scope

The project implements a control plane, node adapters, a web console, task/workflow/messaging contracts, a guard/circuit breaker and credential lifecycle handling. The public website demo is read-only.

## Hard rules

- Logical registration scale is not resident process or concurrency count. Do not describe the system as 1,000 concurrent agents.
- Do not break a node's local Gateway, agents, channels, workspace or existing capabilities.
- Do not describe OpenClaw as natively providing distributed task takeover, generic foreground checkpointing or exactly-once execution; those are provided by the external task layer.
- The website must call the control plane API and must not create a second AgentCard registry.
- Credentials, passwords, private keys and node credential plaintext must never enter code, docs, logs, frontend assets, the registry or Git.
- Dedicated tasks must not silently migrate across nodes. Generic tasks may be taken over only when idempotency and fencing conditions are met.
- Unreviewed plugins and marketplace skills must not enter the core task path.
- Check current state, back up and merge carefully before changing an existing Gateway, scheduler, nginx, systemd or shell configuration.
- External pushes, deployment and public actions require explicit authorization.

## Delivery discipline

- Spec review before implementation; every change must be reversible.
- Test and drill evidence must be sanitized before archiving.
- Untested capabilities are marked as pending verification, not guaranteed.

## Documentation

- `docs/specs/SPEC.md` — architecture, data model, state machine, security and non-functional requirements.
- `docs/api/openapi.yaml` — control-plane HTTP API contract.
- `docs/schemas/` — AgentCard and Task JSON Schemas.
- `docs/decisions/` — architecture decision records.
- `docs/architecture/agent-fleet-architecture.html` — illustrated architecture.
- `tests/` — contract, unit and integration tests.
