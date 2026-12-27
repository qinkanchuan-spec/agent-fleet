# Sensitive-data audit — 2026-12-27

Scope: the public `agent-fleet` repository at the time of this audit (all text files in
`src/`, `web/`, `docs/`, `tests/`, `tools/`, `templates/`, root files, and the reachable
Git history of the public branch).

Goal: confirm that the open-source cut contains no credentials, tokens, private keys,
node credentials, internal addresses, or personal paths.

## Method

1. Repository scanners, run as documented in the README:
   - `tests/scan_secrets.py` — high-confidence secret patterns across the worktree and
     every reachable commit.
   - `tests/validate_contracts.py` — project files, JSON Schema structure, OpenAPI markers
     and a second secret-pattern pass.
2. An extended pattern pass over every text file (images, video and bytecode excluded):
   cloud/API key prefixes, private-key PEM blocks, URLs with embedded userinfo,
   authorization header values, secret-like assignments, long hex and base64 runs,
   RFC 6598 / RFC 1918 address ranges, internal domain names, server-side paths,
   e-mail addresses, mainland mobile numbers, and internal machine nicknames.
3. Manual review of every hit, plus a repository-wide search for internal hostnames,
   internal Git remotes, personal Windows paths and operator names.

## Result

**No credentials, tokens, private keys, node credentials, internal addresses or personal
paths remain in the public repository.**

Every hit from the extended pass was reviewed and classified as one of:

| Hit | Classification |
|---|---|
| `zephastra.com` links in `README.md` | Intentional: public read-only demo URLs. |
| `qinkanchuan@gmail.com` in `SECURITY.md` | Intentional: public security contact. |
| `100.64.0.x` addresses in docs, tests and the console placeholder | RFC 6598 documentation examples, not real hosts. No real overlay-network address appears. |
| `planted-credential-value-12345` in one test | Synthetic fixture used to prove a redaction path; not a credential. |
| Long hex runs in `docs/governance/` and tests | SHA-256 checksums of starter files and a 32-hex test fixture. |
| Substrings such as `skip_…` / `ghost_…` matched by the audit's own key-prefix regex | False positives; no key material. |

## Redactions applied in this audit

The public cut had carried some internal context from the original private repository.
It was removed in the same change that added this report:

- Internal machine and operator names in `docs/architecture/`, `docs/specs/`,
  `docs/decisions/`, comments in `src/` and names in `tests/` were replaced with
  neutral labels (`Node-C`, `Node-C1`, `Node-C2`, `Node-D`, `NodeD-Linux`,
  `Workstation-C`, `noded-main`).
- Internal Git remote URLs and a stale "current blocker" note in the architecture
  document were removed.
- A personal Windows profile path in `docs/governance/starter-inheritance.md` was
  replaced with a neutral description.
- A partially quoted registry identifier in a source comment was reduced to `<id>`.

No functional behaviour changed: only comments, documentation and test labels.

## What is deliberately not in this repository

- Control-plane and node credentials, runtime environment files, deployment scripts,
  server inventories, session archives and production evidence.
- Real node names, agent names, overlay-network addresses and host identifiers.
- Screenshots or video containing real fleet data. `docs/media/` was rendered from the
  public read-only page with a synthetic demo fleet (fictional nodes and agents), so the
  images contain no real names, identifiers or credentials.

## Re-running the audit

```bash
python3 tests/scan_secrets.py
python3 tests/validate_contracts.py
```

Both must print `PASS`. Run them before every push that adds files, and re-check any
new screenshot, recording or log excerpt by eye before committing it.
