"""Stage-1 independent node adapter (standard library only).

Talks to the Agent Fleet control plane over HTTP with a node Bearer token
(read from the environment, never logged/persisted), persists an inbox/outbox
in local SQLite, and runs a pluggable executor. The default executor is a
clearly-labelled demo/no-op executor; no real OpenClaw Gateway is called.
"""

__all__ = ["adapter", "client", "config", "executor", "store"]
__version__ = "0.1.0-phase1"
