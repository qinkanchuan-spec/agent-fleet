"""Bulk onboarding delivery tooling (ops surface).

Primary supported channel: **Tailscale file sharing (Taildrop)**.  For each
issued item we render a small Windows script (``.cmd`` / ``.ps1``)
containing the one-time join command, write it to a *local temporary file
with mode 0600*, deliver it with the real fixed argv
``tailscale file cp --verbose --update-interval 0 --name <name> <tmp> <target>``
(verified against the installed CLI), and **delete the temporary file
afterwards in all paths**.

Hard rules (docs/specs/bulk-onboarding.md §2/§5.2):

* The one-time command / join URL is a secret: it is never written into the
  project repository, the control-plane DB, audit payloads or logs.  The
  only on-disk artifact is the ephemeral 0600 temp file, removed right
  after delivery (shred-style overwrite is intentionally not claimed —
  deletion only).
* The file-name delivered through Taildrop embeds a per-delivery unique
  nonce (enrollment id + timestamp + random token) plus the format
  extension, e.g. ``oe-<id>-<ts>-<nonce>.ps1``.  Taildrop has no atomic
  overwrite guarantee for receivers: without this, retrying the same
  enrollment would re-send the SAME filename and the receiver could
  execute a stale, already-delivered script holding an old join URL.
  The join URL itself is never altered — only the delivery filename.
  The name is derived only from the enrollment id (sanitized), a
  timestamp and a random token — never from user text — so ``--name``
  cannot inject path components.
* When ``tailscale`` is absent or delivery fails, the item is reported
  ``failed`` with a sanitized code; we never claim delivery success.

This module is deliberately dependency-free (stdlib only) and is usable
both as a library (``deliver_batch``) and as a CLI reading a JSON batch
response on stdin::

    python3 -m agent_fleet.ops deliver --format ps1 < batch.json

The CLI prints only sanitized per-item results (ids, statuses, codes) —
never the command text.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

__all__ = [
    "sanitize_target",
    "render_script",
    "write_private_temp",
    "deliver_item",
    "deliver_batch",
    "TailscaleDropError",
    "TAILSCALE_BIN_ENV",
]

TAILSCALE_BIN_ENV = "AGENT_FLEET_TAILSCALE_BIN"

# Tailscale device names / user@host forms. Kept intentionally narrow: no
# whitespace or shell metacharacters ever reach argv. `tailscale file cp`
# REQUIRES the target to end with a colon (device/IP/user@host + ':'), so
# exactly one optional TRAILING colon is allowed; a colon anywhere else
# (middle, leading, doubled) is rejected.
_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}:?$")
# Windows file-name safe stem derived from enrollment id (hex only input).
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")


class TailscaleDropError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def sanitize_target(target: str) -> str:
    if not isinstance(target, str):
        raise TailscaleDropError("drop_invalid_target", "drop target must be a string")
    t = target.strip()
    if not t or len(t) > 128 or not _TARGET_RE.match(t):
        raise TailscaleDropError("drop_invalid_target",
                                 "drop target must be a Tailscale device name, IP, "
                                 "or user@host, optionally ending with a single ':'")
    return t


def _safe_stem(enrollment_id: str, display_name: str = "") -> str:
    base = _SAFE_STEM_RE.sub("-", str(enrollment_id or "item")).strip("._-") or "item"
    return base[:80]


def render_script(command: str, *, fmt: str = "ps1", display_name: str = "") -> str:
    """Render the one-time join command into a SELF-DELETING Windows script.

    The delivered file contains a one-time join URL, so it must not linger
    on the receiving node: both the success and failure paths delete the
    script itself before exiting (``del \"%~f0\"`` for .cmd;
    ``Remove-Item -LiteralPath $PSCommandPath -Force`` for .ps1, with the
    note that it must be run via ``powershell -ExecutionPolicy Bypass -File``
    or equivalent on the receiver).  The one-time command is never echoed.
    Echo/status lines are secret-free; exit codes stay explicit.
    """
    if fmt not in ("cmd", "ps1"):
        raise ValueError("script format must be 'cmd' or 'ps1'")
    if not command or not isinstance(command, str):
        raise ValueError("command is required")
    header = f"rem Agent Fleet one-time node onboarding ({display_name})" if display_name else "rem Agent Fleet one-time node onboarding"
    if fmt == "cmd":
        lines = [
            "@echo off",
            header,
            "rem Self-deleting: this file contains a one-time join URL.",
            "echo Agent Fleet: running one-time onboarding command...",
            command,
            'if errorlevel 1 (echo Agent Fleet onboarding FAILED & del "%~f0" & exit /b 1)',
            "echo Agent Fleet onboarding command completed.",
            'del "%~f0"',
        ]
        return "\r\n".join(lines) + "\r\n"
    lines = [
        "# Agent Fleet one-time node onboarding" + (f" ({display_name})" if display_name else ""),
        "# Self-deleting: this file contains a one-time join URL.",
        "# Run as: powershell -ExecutionPolicy Bypass -File \"$PSCommandPath\"",
        "# (or inline: powershell -ExecutionPolicy Bypass -Command \"& { & $PSCommandPath }\")",
        "Write-Host 'Agent Fleet: running one-time onboarding command...'",
        command,
        "if ($LASTEXITCODE -ne 0) { Write-Host 'Agent Fleet onboarding FAILED'; Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue; exit 1 }",
        "Write-Host 'Agent Fleet onboarding command completed.'",
        "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue",
    ]
    return "\n".join(lines) + "\n"


def write_private_temp(content: str, *, suffix: str, dirpath: str | None = None) -> Path:
    """Write ``content`` to a fresh 0600 temp file; returns its Path.

    Uses ``os.open`` with ``O_CREAT|O_EXCL`` and mode 0o600 so the secret
    file is never group/world-readable, then re-asserts the mode.
    """
    fd, name = tempfile.mkstemp(prefix="af-onboard-", suffix=suffix, dir=dirpath)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(name)
        except OSError:
            pass
        raise
    p = Path(name)
    try:
        p.chmod(0o600)
    except OSError:
        pass
    return p


def _resolve_tailscale_bin(explicit: str | None) -> str:
    raw = explicit or os.environ.get(TAILSCALE_BIN_ENV) or ""
    if raw:
        p = Path(raw)
        if not p.is_absolute() or not p.is_file() or not os.access(p, os.X_OK):
            raise TailscaleDropError("drop_binary_missing",
                                     "configured tailscale binary is not an executable absolute path")
        return str(p)
    # PATH lookup is acceptable for the ops tool's own delivery binary
    # (it is the operator's tailnet client, not an injected surface); the
    # argv itself stays fixed and shell=False.
    import shutil
    found = shutil.which("tailscale")
    if not found:
        raise TailscaleDropError("drop_binary_missing",
                                 "tailscale binary not found; set AGENT_FLEET_TAILSCALE_BIN")
    return found


def _delivery_filename(enrollment_id: str, suffix: str, *, nonce: str | None = None,
                       epoch: float | None = None) -> str:
    """Unique per-delivery Taildrop filename: ``<stem>-<ts_ms>-<nonce><suffix>``.

    ``nonce`` defaults to a fresh ``secrets.token_hex(6)`` (12 hex chars);
    ``epoch`` defaults to now.  Tests may pin both for determinism.  The
    result never contains path separators or shell metacharacters (stem is
    sanitized, the rest is digits/hex/a single dot suffix).
    """
    stem = _safe_stem(enrollment_id)
    ts_ms = str(int((time.time() if epoch is None else epoch) * 1000))
    tok = nonce if nonce is not None else secrets.token_hex(6)
    tok = re.sub(r"[^A-Za-z0-9]", "", str(tok))[:32] or secrets.token_hex(6)
    return f"{stem}-{ts_ms}-{tok}{suffix}"


def deliver_item(command: str, target: str, *, enrollment_id: str = "",
                 display_name: str = "", fmt: str = "ps1",
                 tailscale_bin: str | None = None, timeout_seconds: float = 120.0,
                 tmp_dir: str | None = None, filename_nonce: str | None = None) -> dict:
    """Deliver one one-time script; temp file is deleted in ALL paths.

    Returns a sanitized result dict (no command text).  Raises
    TailscaleDropError with a sanitized code on failure.
    """
    if fmt not in ("cmd", "ps1"):
        raise ValueError("script format must be 'cmd' or 'ps1'")
    dest = sanitize_target(target)
    binary = _resolve_tailscale_bin(tailscale_bin)
    content = render_script(command, fmt=fmt, display_name=display_name)
    suffix = ".ps1" if fmt == "ps1" else ".cmd"
    tmp = write_private_temp(content, suffix=suffix, dirpath=tmp_dir)
    # Fix the mode check before any use (tests assert 0600 mid-flight).
    try:
        mode = tmp.stat().st_mode & 0o777
        if mode != 0o600:
            raise TailscaleDropError("drop_temp_permissions",
                                     "temporary script file is not mode 0600; refusing to deliver")
        # Real Taildrop argv (verified: `tailscale file cp --help`).
        # NOTE: there is no `tailscale drop` subcommand and no
        # --wait/--conflict flags on file cp; do not reintroduce them.
        fname = _delivery_filename(enrollment_id, suffix, nonce=filename_nonce)
        argv = [binary, "file", "cp", "--verbose", "--update-interval", "0",
                "--name", fname, str(tmp), dest]
        try:
            proc = subprocess.run(argv, shell=False, capture_output=True,
                                  timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            raise TailscaleDropError("drop_timeout",
                                     "tailscale file cp exceeded the delivery timeout", retryable=True)
        except OSError:
            raise TailscaleDropError("drop_spawn_failed",
                                     "could not start tailscale file cp", retryable=True)
        if proc.returncode != 0:
            # Never echo tailscale stderr (may contain paths); code only.
            raise TailscaleDropError("drop_failed",
                                     "tailscale file cp reported a failure", retryable=True)
        return {"enrollment_id": enrollment_id, "display_name": display_name,
                "target": dest, "status": "delivered", "format": fmt}
    finally:
        # Deletion happens in ALL paths (success, failure, exception).
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def deliver_batch(items, *, fmt: str = "ps1", tailscale_bin: str | None = None,
                  timeout_seconds: float = 120.0, tmp_dir: str | None = None) -> dict:
    """Deliver a list of ``{enrollment_id, display_name, target, command}``.

    Items whose command is missing (e.g. already-issued items from a later
    GET) fail individually with ``drop_no_command`` — batch semantics are
    per-item, one failure never aborts the rest.
    """
    results = []
    for item in items or []:
        eid = str(item.get("enrollment_id", ""))
        name = str(item.get("display_name", ""))
        target = item.get("target")
        command = item.get("command")
        if not command:
            results.append({"enrollment_id": eid, "display_name": name,
                            "status": "failed", "code": "drop_no_command",
                            "message": "no one-time command available for this item"})
            continue
        if not target:
            results.append({"enrollment_id": eid, "display_name": name,
                            "status": "failed", "code": "drop_invalid_target",
                            "message": "no drop target was provided for this item"})
            continue
        try:
            r = deliver_item(command, target, enrollment_id=eid,
                             display_name=name, fmt=fmt,
                             tailscale_bin=tailscale_bin,
                             timeout_seconds=timeout_seconds, tmp_dir=tmp_dir)
            results.append(r)
        except TailscaleDropError as e:
            results.append({"enrollment_id": eid, "display_name": name,
                            "status": "failed", "code": e.code, "message": e.message})
    delivered = sum(1 for r in results if r["status"] == "delivered")
    return {"total": len(results), "delivered": delivered,
            "failed": len(results) - delivered, "items": results}


def _load_batch_items(payload) -> list:
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        return payload["items"]
    if isinstance(payload, list):
        return payload
    raise SystemExit("input must be a batch response object with an 'items' array (or a bare array)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="agent_fleet.ops",
                                 description="Deliver one-time onboarding scripts via Tailscale Drop")
    ap.add_argument("command", choices=["deliver"])
    ap.add_argument("--format", choices=["cmd", "ps1"], default="ps1")
    ap.add_argument("--tailscale-bin", default=None)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--input", default="-", help="batch JSON file (default: stdin)")
    args = ap.parse_args(argv)
    raw = sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
    try:
        payload = json.loads(raw)
    except ValueError:
        print("error: input is not valid JSON", file=sys.stderr)
        return 2
    items = _load_batch_items(payload)
    result = deliver_batch(items, fmt=args.format, tailscale_bin=args.tailscale_bin,
                           timeout_seconds=args.timeout)
    # Sanitized output only: ids/statuses/codes, never command text.
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
