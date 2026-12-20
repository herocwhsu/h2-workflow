#!/usr/bin/env python3
"""deadline.py <seconds> <command...>: run the command in its own process group and kill the group
when the time is up. Exit code of the command, or 1 after a timeout with a message on stderr.

A Stop hook that outlives its registered timeout is dropped without a word and the checks queued
behind it never run, so global-hook.sh gives each check a deadline inside the budget instead."""
import os
import signal
import subprocess
import sys


def main() -> int:
    try:
        seconds = max(1, int(sys.argv[1]))
        cmd = sys.argv[2:]
    except (IndexError, ValueError):
        print("usage: deadline.py <seconds> <command...>", file=sys.stderr)
        return 2
    if not cmd:
        return 2
    proc = subprocess.Popen(cmd, start_new_session=True)
    got: list = []

    def on_signal(signum, _frame):
        got.append(signum)
        raise KeyboardInterrupt

    # The agent killing the hook at its own timeout must not leave the check running on its own.
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, on_signal)
    try:
        code = proc.wait(timeout=seconds)
        return 128 - code if code < 0 else code & 255  # killed by signal N: 128+N, as a shell reports it
    except subprocess.TimeoutExpired:
        pass
    except KeyboardInterrupt:
        stop_group(proc)
        return 128 + (got[0] if got else signal.SIGINT)
    try:
        stop_group(proc)
    except KeyboardInterrupt:  # a signal landed before stop_group could ignore them
        stop_group(proc)
    print(f"{os.path.basename(cmd[-1])}: no result after {seconds}s, so this check did NOT run to the end", file=sys.stderr)
    return 1


def stop_group(proc: subprocess.Popen) -> None:
    """TERM the group, then KILL whatever ignored it (also grandchildren once the leader is gone)."""
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, signal.SIG_IGN)  # a second signal must not cut this short
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=2)
    except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


if __name__ == "__main__":
    sys.exit(main())
