# Agent Fleet

Multi-node logical agent orchestration: a control plane for discovery, scheduling, task ledgers and audit; independent OpenClaw Gateway nodes that keep their own agents, memory, tools and credentials; and a web console for a 3D view of the fleet.

Built and maintained by Zhuhai Zhizao IoT Technology Co., Ltd. (Zhuhai, China).

## Live read-only demo

Try the 3D agent map on our website:

- **Chinese:** https://ai.zephastra.com/tools/agent-fleet/
- **English:** https://ai.zephastra.com/en/tools/agent-fleet/

The public demo is deliberately read-only: it shows node and logical-agent state from the control plane, and does not expose registration, bulk onboarding, task dispatch, workflow editing or audit queries. The control plane itself stays private.

## Architecture

| Layer | Responsibility | Not responsible for |
|---|---|---|
| Control plane | AgentCard registry, discovery, scheduling, task ledger, leases and fencing, audit | Long-term node memory, plaintext credentials, directly rewriting node sessions |
| Website | Map, search, task status, alerts, controlled operations | A second registry, executing node tasks directly |
| Node-local runtime | Independent Gateway, dedicated agents, local tools, checkpoints, outbox | Sharing memory or credentials across nodes |

Current scale is measured in **logical registrations**: dozens of agents today, with a design target of about 300. It is not a count of resident processes or concurrent workers. Workers are started on demand; steady-state concurrency is set by capacity testing.

## Repository layout

- `src/agent_fleet/` — control-plane HTTP API, store, task state machine, workflow engine, guard and credential handling.
- `src/agent_fleet_adapter/` — node adapter: claims tasks, runs them through a local Gateway, reports checkpoints and results, and polls messages.
- `web/` — browser console (canvas 3D map + controlled operation tabs).
- `docs/specs/`, `docs/decisions/` — architecture, contracts and ADRs.
- `docs/api/openapi.yaml` — control-plane HTTP API contract.
- `docs/schemas/` — AgentCard and Task JSON Schemas.
- `tests/` — unit and integration tests using only the Python standard library.
- `tools/spec_acceptance_gate.py`, `templates/` — lightweight spec/evidence acceptance gate inherited from the team's project starter.

This public cut excludes private deployment scripts, internal operations notes, session archives and production evidence. The code in `src/` is the same control-plane and adapter implementation that runs the public demo.

## Quick start (local, loopback only)

```bash
export PYTHONPATH=src
python3 -m agent_fleet.app
# http://127.0.0.1:8765/
```

With no credentials configured, the server binds to loopback and creates an in-memory development credential for local exploration. Do not use that mode for production. Production credentials are supplied only through environment variables at runtime; they are never written into this repository.

## Tests

```bash
export PYTHONPATH=src
python3 -W error::ResourceWarning -m unittest discover -s tests -v
python3 tests/validate_contracts.py
python3 tests/scan_secrets.py
```

The test suite uses fake Gateways and fake node credentials. It does not require access to any real node.

## Security model

- Control-plane and node credentials are read from environment variables or server-side files at runtime; they are not committed, logged or exposed to the browser.
- The public website map uses a separate read-only server-side bridge. It calls only the control plane's read-only map/agent endpoints, returns a narrowed field set, and rejects write methods.
- Dedicated agent tasks never silently migrate across nodes. Generic tasks may be taken over only when idempotency and fencing conditions are met.
- AgentCard `credential_ref` is a reference only; credential material is never stored in the registry, API responses or Git.
- The project is honest about its guarantees: it provides at-least-once delivery with leases, fencing and idempotency keys, not exactly-once execution.

## License

MIT. See [LICENSE](LICENSE).
