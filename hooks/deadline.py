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
    try:
        return proc.wait(timeout=seconds) & 255
    except subprocess.TimeoutExpired:
        pass
    except KeyboardInterrupt:
        pass
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        try:
            proc.wait(timeout=5)
            break
        except subprocess.TimeoutExpired:
            continue
    print(f"{os.path.basename(cmd[-1])}: no result after {seconds}s, so this check did NOT run to the end", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
