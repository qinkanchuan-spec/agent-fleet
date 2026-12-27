# Agent Fleet

Multi-node logical agent orchestration: a control plane for discovery, scheduling, task ledgers and audit; independent OpenClaw Gateway nodes that keep their own agents, memory, tools and credentials; and a web console for a 3D view of the fleet.

Built and maintained by Zhuhai Zhizao IoT Technology Co., Ltd. (Zhuhai, China).

## Live read-only demo

Try the 3D agent map on our website:

- **Chinese:** https://ai.zephastra.com/tools/agent-fleet/
- **English:** https://ai.zephastra.com/en/tools/agent-fleet/

The public demo is deliberately read-only: it shows node and logical-agent state from the control plane, and does not expose registration, bulk onboarding, task dispatch, workflow editing or audit queries. The control plane itself stays private.

## Screenshots and demo video

![Agent Fleet 3D map](docs/media/3d-map.png)

15-second screen recording — rotate the map, zoom, open a node and an agent, filter by state:

![Agent Fleet 3D map demo](docs/media/agent-fleet-demo.gif)

- [Download the demo video (MP4, 15 s, 1440×900)](docs/media/agent-fleet-demo.mp4)
- [Node detail — state breakdown and the agents on that node](docs/media/node-detail.png)
- [Agent detail — status, node, mode, capabilities](docs/media/agent-detail.png)
- [State filter — only busy nodes stay lit](docs/media/busy-filter.png)

These images and the recording were rendered from the public read-only page with a
**synthetic demo fleet** (fictional nodes and agents). They contain no real node names,
identifiers or credentials. The live page shows whatever the control plane reports.

The public demo needs no token in the browser: the website's server-side read-only bridge
holds the control-plane credential, calls only read-only endpoints, and returns a narrowed
field set. See [Security model](#security-model) and the
[sensitive-data audit](docs/security/sensitive-data-audit-2026-12-27.md).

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
- The public website map uses a separate read-only server-side bridge. It calls only the control plane's read-only map/agent endpoints, returns a narrowed field set, and rejects write methods. Visitors never receive or send a token.
- A sensitive-data audit of this repository was completed on 2026-12-27: [docs/security/sensitive-data-audit-2026-12-27.md](docs/security/sensitive-data-audit-2026-12-27.md).
- Dedicated agent tasks never silently migrate across nodes. Generic tasks may be taken over only when idempotency and fencing conditions are met.
- AgentCard `credential_ref` is a reference only; credential material is never stored in the registry, API responses or Git.
- The project is honest about its guarantees: it provides at-least-once delivery with leases, fencing and idempotency keys, not exactly-once execution.

## License

MIT. See [LICENSE](LICENSE).
