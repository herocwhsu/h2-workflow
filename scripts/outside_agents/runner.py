from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
import host_local
from pathlib import Path
from typing import Any

from outside_agent_sandbox import (
    _repo_chain,
    _repo_root,
    _status_snapshot,
    sandbox_available,
    sandbox_wrap,
)

from .argv import build_argv
from .catalog import KINDS, _DIRECT_BIN, _KIRO_GW_ALIAS, resolve_agent, pi_model
from .classify import _classify_output
from .gateway import (
    STRIP_ENV,
    _acp_gateway_up,
    _acp_gateway_url,
    _agy_trusted,
    _gateway_up,
    _read_kiro_proxy_key,
    _shell,
)

def precheck(
    name: str,
    env: dict[str, str],
    purpose: str = "review",
    allow_edits: bool = False,
    allow_exec: bool = False,
    cwd: str | None = None,
    model: str | None = None,
) -> str | None:
    name = resolve_agent(name)
    from .state import filter_allowed
    _, skipped = filter_allowed([name])
    if skipped:
        return skipped[0][1]
    if name == 'direct:pi':
        if allow_edits:
            return 'direct:pi is read-only; --allow-edits is not supported'
        if not (model or pi_model()[0]):
            return 'no default model (set one with /model or pass --model)'
    if (
        name == "agy:gemini"
        and purpose in ("review", "delegate")
        and not allow_edits
        and not (purpose == "review" and allow_exec)
        and not _agy_trusted(cwd)
    ):
        # agy applies its session allowlist and plan mode only in workspaces it trusts (probed 2026-12-16).
        return "agy only enforces its read-only allowlist in trustedWorkspaces; add this directory to settings.json or use another runner"
    if purpose == "investigate" and KINDS[name].group == "kiro-acp":
        return "kiro-acp cannot run commands (ACP_TRUST_TOOLS=false); codex read-only cannot nest in the sandbox either"
    if allow_exec and purpose == "review" and KINDS[name].group == "kiro-acp":
        return "kiro-acp cannot run commands (ACP_TRUST_TOOLS=false is global)"
    if allow_exec and purpose == "review" and not sandbox_available():
        return "--allow-exec needs sandbox-exec (macOS); not available on this host"
    if KINDS[name].group == "kiro-cli":
        if not shutil.which("kiro-cli", path=env.get("PATH")):
            return "kiro-cli not on PATH"
        return None
    if KINDS[name].group == "kiro-acp":
        if allow_edits:
            return "kiro-acp is read-only (ACP_TRUST_TOOLS=false)"
        if not _acp_gateway_up():
            return f"kiro-acp not answering on {_acp_gateway_url()}"
        cli_bin = "claude" if KINDS[name].family == "claude" else "codex"
        if not shutil.which(cli_bin, path=env.get("PATH")):
            return f"{cli_bin} not on PATH"
        if not _read_kiro_proxy_key(env):
            return "kiro proxy key not found"
        return None
    if KINDS[name].group == "kiro":
        if host_local.kiro_mode() != "local":
            return "kiroGateway.mode is not local"
        # The HTTP probe takes milliseconds; check it before paying for an interactive shell.
        if not _gateway_up():
            return "kiro-gateway not answering"
        gw_alias = _KIRO_GW_ALIAS[name]
        # stdin closed: an interactive zsh with no ~/.zshrc otherwise opens zsh-newuser-install.
        # Own session: zsh -i opens /dev/tty and calls tcsetpgrp(), which steals the foreground
        # pgrp from a parent TUI (e.g. agy) running Stop hooks and triggers SIGTTIN on its next read.
        try:
            rc = subprocess.run(
                [_shell(), "-i", "-c", f"alias {gw_alias}"],
                capture_output=True,
                env=env,
                timeout=10,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            ).returncode
        except subprocess.TimeoutExpired:
            return "alias check timed out"
        except OSError:
            return f"{_shell()} not available"
        return None if rc == 0 else f"alias {gw_alias} not defined"
    cli_bin = _DIRECT_BIN.get(name, name)
    if not shutil.which(cli_bin, path=env.get("PATH")):
        return f"{cli_bin} not on PATH"
    if (
        name == "direct:claude"
        and not env.get("OUTSIDE_AGENT_SKIP_KEYCHAIN")
        and shutil.which("security", path=env.get("PATH"))
    ):
        try:
            r = subprocess.run(
                ["security", "find-generic-password", "-s", "Claude Code-credentials"],
                capture_output=True,
                timeout=10,
                stdin=subprocess.DEVNULL,
            )
        except (subprocess.TimeoutExpired, OSError):
            return "keychain check failed"
        return None if r.returncode == 0 else "no Claude Code login"
    if name == "direct:gpt" and not (Path(env.get("HOME", "")) / ".codex" / "auth.json").exists():
        return "no ~/.codex/auth.json"
    return None


# Linux rejects any single argument above 131072 bytes (MAX_ARG_STRLEN) with E2BIG.
MAX_ARG_BYTES = 131_072


def run_one(
    name: str,
    prompt: str,
    purpose: str,
    allow_edits: bool,
    timeout: int,
    cwd: str | None,
    model: str | None = None,
    effort: str | None = None,
    allow_exec: bool = False,
    tier: str | None = None,
) -> tuple[str, str]:
    env = dict(os.environ)
    env["OUTSIDE_AGENT_PURPOSE"] = purpose
    env["POLISH_DISABLE"] = "1"
    if name == 'direct:pi':
        env['PI_LANGFUSE_AGENT_NAME'] = 'outside:direct:pi'
        model = model or pi_model()[0]
    if KINDS[name].group == "kiro-acp":
        acp_url = _acp_gateway_url()
        key = _read_kiro_proxy_key(env)
        env["ANTHROPIC_BASE_URL"] = acp_url
        env["ANTHROPIC_API_KEY"] = key
        env["KIRO_PROXY_KEY"] = key
    if KINDS[name].group not in ("kiro", "kiro-acp"):
        for k in STRIP_ENV:
            env.pop(k, None)
    argv = build_argv(name, prompt, purpose, allow_edits, model, effort, allow_exec, tier)
    exec_run = (purpose == "investigate" and name != 'direct:pi') or (purpose == "review" and allow_exec)
    chain = _repo_chain(cwd) if exec_run else []
    repo = chain[0] if chain else _repo_root(cwd)
    before = None
    if exec_run:
        if not sandbox_available():
            if purpose == "review":
                return "error", "--allow-exec needs sandbox-exec (macOS); not available on this host"
            print("[outside-agent] warning: no OS sandbox on this host; investigate runs unrestricted", file=sys.stderr)
        else:
            if repo is None:
                return "error", f"{cwd or os.getcwd()} is not inside a git repository; refusing to run commands unprotected"
            try:
                argv = sandbox_wrap(argv, Path(repo), chain)
            except ValueError as e:
                return "error", str(e)
            before = _status_snapshot(repo)
            if before is None:
                return "error", f"cannot read git status for {repo}; refusing to run commands without a baseline"
    biggest = max(len(a.encode("utf-8", "surrogateescape")) for a in argv)
    if biggest >= MAX_ARG_BYTES:
        return "too_large", (
            f"prompt is too large for {name}: its command line has a {biggest}-byte argument "
            f"(limit {MAX_ARG_BYTES}; quotes in the prompt grow when the shell wrapper escapes them). "
            "Name file paths in the prompt and let the agent read them, or send a summary"
        )
    # Own session so a timeout can kill grandchildren that would otherwise hold the pipes open.
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            env=env,
            cwd=cwd,
            start_new_session=True,
        )
    except OSError as e:
        return "error", f"failed to start {name}: {e}"

    def kill_group() -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        # macOS returns EPERM, not ESRCH, when the group holds only unreaped zombies.
        except (ProcessLookupError, PermissionError):
            pass

    def on_signal(signum: int, frame: object) -> None:
        kill_group()
        sys.exit(128 + signum)

    # signal.signal raises off the main thread; init probes run in a thread pool.
    prev: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            prev[sig] = signal.signal(sig, on_signal)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group()
        proc.communicate()
        if before is not None and _status_snapshot(repo) != before:
            return "error", f"workspace {repo} changed during {purpose} (timed out after {timeout}s)"
        return "transient", f"timed out after {timeout}s"
    except BaseException:
        if proc.poll() is None:
            kill_group()
        raise
    finally:
        for signum, h in prev.items():
            signal.signal(signum, h)
    if before is not None:
        after = _status_snapshot(repo)
        if after is None:
            return "error", f"cannot re-read git status for {repo}; discarding the result"
        if after != before:
            return "error", f"workspace {repo} changed during {purpose}; discarding the result"
    return _classify_output(
        proc.returncode, stdout, stderr, inspect_rc0_stderr=(KINDS[name].runner == "agy")
    )
