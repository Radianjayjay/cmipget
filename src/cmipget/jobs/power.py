from __future__ import annotations

import os
import subprocess
import sys
from contextlib import contextmanager, suppress


@contextmanager
def awake(enabled: bool):
    proc, reset, state = None, None, "disabled"
    if enabled and os.environ.get("CMIPGET_KEEP_AWAKE") != "0":
        state = "unavailable"
        with suppress(OSError, AttributeError):
            if sys.platform == "win32":
                import ctypes
                if (req := ctypes.windll.kernel32.SetThreadExecutionState)(0x80000001):
                    state, reset = "active", req
            else:
                cmd = (["caffeinate", "-i", "cat"] if sys.platform == "darwin" else
                       ["systemd-inhibit", "--what=sleep", "--why=cmipget transfer", "cat"])
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                state = "active"
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=0.08)
                    state = "unavailable"
    try:
        yield state
    finally:
        if reset:
            reset(0x80000000)
        if proc and proc.stdin:
            proc.stdin.close()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
