"""Windows hidden-console flags for CLI subprocesses (bounded helper).

On Windows the OpenClaw executable is usually ``openclaw.cmd``, a batch
shim.  Launching it via ``subprocess.Popen(shell=False)`` without a
hidden startup info makes Windows flash a black console window for the
child even when the parent itself runs hidden (``pythonw`` / ``wscript
//B``) -- the owner-reported flashing cmd windows on the Chuan/Tang
nodes.  ``CREATE_NO_WINDOW`` plus ``STARTUPINFO`` with
``STARTF_USESHOWWINDOW | SW_HIDE`` suppresses that console entirely.

This helper returns ``{}`` on POSIX (and on Windows when the platform
constants are unavailable, which cannot happen on a real Windows
interpreter) so behaviour elsewhere is byte-for-byte unchanged: no
``shell=True``, no argv/env changes, no permission changes.  It is
deliberately tiny and shared by the status-reporter's local-list CLI
and the Gateway executor CLI -- the two ``Popen`` sites that launch
``openclaw.cmd`` on a schedule.  The adapter-bootstrap detached launch
already carries ``DETACHED_PROCESS`` and needs no change.
"""
from __future__ import annotations

import os
import subprocess

# Win32 constants (values fixed by the platform SDK; spelled out so the
# helper also works when tests simulate the Windows branch on POSIX).
_SW_HIDE = 0
_STARTF_USESHOWWINDOW = 0x00000001
_CREATE_NO_WINDOW = 0x08000000


def hidden_console_popen_kwargs(platform_name: str | None = None) -> dict:
    """Return Popen kwargs that hide the child's console on Windows.

    ``platform_name`` defaults to ``os.name`` (tests pass ``"nt"``
    explicitly to exercise the Windows branch on a POSIX host with a
    mocked ``subprocess.STARTUPINFO``).  On ``"nt"`` the result is
    ``{"startupinfo": <STARTUPINFO with dwFlags|STARTF_USESHOWWINDOW,\n    wShowWindow=SW_HIDE>, "creationflags": CREATE_NO_WINDOW}``;
    anywhere else it is ``{}``.  ``creationflags`` is OR-ed with any
    caller-supplied flags by the caller, never replaced here.
    """
    name = os.name if platform_name is None else platform_name
    if name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= _STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = _SW_HIDE
    return {"startupinfo": startupinfo,
            "creationflags": _CREATE_NO_WINDOW}


__all__ = ["hidden_console_popen_kwargs"]
