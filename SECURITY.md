# Security policy

## Reporting

If you find a credential leak or a security issue in this repository, please report it privately to the maintainers at `qinkanchuan@gmail.com`. Do not open a public issue containing credential material or exploit details.

## Design boundaries

- Credentials are supplied at runtime from environment variables or server-side files. They are not committed to the repository and are not returned to browser clients.
- The public website map uses a server-side read-only bridge. It accepts only GET/HEAD requests, calls only read-only control-plane endpoints, and returns a narrowed field set.
- Node credentials are scoped to a node identity; control-plane credentials are scoped to roles.
- Task delivery is at-least-once with leases, fencing and idempotency keys. It is not exactly-once.
- Dedicated agent tasks are bound to their original node and agent. Generic task takeover requires explicit conditions and approval.

## Before publishing a deployment

1. Run `python3 tests/scan_secrets.py`.
2. Run `python3 tests/validate_contracts.py`.
3. Review any new configuration or log output for credential material.
4. Keep production deployment scripts and internal operations notes outside this public repository.

## Audit

The latest sensitive-data audit of this repository is recorded in
[docs/security/sensitive-data-audit-2026-12-27.md](docs/security/sensitive-data-audit-2026-12-27.md).
