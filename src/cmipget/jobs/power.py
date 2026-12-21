"""Hold a system sleep inhibitor only while a background worker is active."""

import os
import subprocess
import sys
from contextlib import contextmanager


@contextmanager
def awake(enabled: bool):
    proc = None
    reset = None
    state = "disabled"
    if enabled and os.environ.get("CMIPGET_KEEP_AWAKE") != "0":
        state = "unavailable"
        try:
            if sys.platform == "win32":
                import ctypes

                request = ctypes.windll.kernel32.SetThreadExecutionState
                if request(0x80000001):
                    state = "active"
                    reset = request
            else:
                cmd = (
                    ["caffeinate", "-i", "cat"]
                    if sys.platform == "darwin"
                    else ["systemd-inhibit", "--what=sleep", "--why=cmipget transfer", "cat"]
                )
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                try:
                    proc.wait(timeout=0.08)
                except subprocess.TimeoutExpired:
                    state = "active"
        except (OSError, AttributeError):
            pass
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
