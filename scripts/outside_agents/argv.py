from __future__ import annotations

import argparse
import json
import shlex

from .catalog import KINDS, _KIRO_GW_ALIAS, model_for, resolve_agent
from .gateway import _acp_gateway_url, _shell

AGY_REVIEW_NOTE = (
    "The test and gate output is in this prompt: do not run tests, gates, or install, update "
    "or sync scripts. Read code with your file viewing and search tools, on files inside this "
    "repository only. Shell commands allowed: git status, git log, git diff, git show, "
    "git ls-files, git blame, git rev-parse, git merge-base, grep, cat, head, tail, ls, wc, "
    "find, which, stat, file. "
    "They take plain or quoted arguments, short flags and `--`; git also takes --stat, "
    "--name-only, --format=..., --unified=... style options; any of them may pipe into grep, "
    "head, tail or wc. grep, cat, head, tail, ls, wc, find, which, stat, file take no long options (no --include). "
    "find takes only -name -iname -path -ipath -type -maxdepth -mindepth -mtime -mmin -newer "
    "-size -empty -print -print0 -prune -not -o -a -depth -L -H -P (no -exec or -delete); "
    "file takes only -b -h -i -L -z. "
    "To search for several patterns use grep -e a -e b, not \\| or | inside quotes. "
    "No argument may start with /, ~ or =, or use .. as a path part; a quoted argument may "
    "not start with - or contain .. anywhere; no globs. Any other command, $ or backtick, "
    "or path outside the repository is refused and "
    "ends this review with no answer."
)
KIRO_CLI_REVIEW_NOTE = (
    "Shell and git are unavailable in this run: do not try to run commands. Use your file read, "
    "grep and glob tools on files in this repository, plus any diff or command output in this prompt. "
    "If the change set you were asked to review is not in this prompt, say that you cannot establish "
    "the diff instead of guessing it."
)
AGY_EXEC_REVIEW_NOTE = (
    "You are running in read-only plan mode under a repo write-protection sandbox. "
    "Use shell commands to inspect files and reproduce issues (scratch files go in /tmp); "
    "do not invoke file-write or edit tools."
)
# agy limits its own file tools to the workspace but not shell arguments, so a path
# argument may not start with / or ~ or have a `..` part (`cat /etc/hosts` and `cat ../x`
# ran, 2026-10-20). RE2 has no lookahead, so a part between slashes is spelled out as any
# run of these characters except "..": three or more, or two that are not both dots, or one.
_CH = "A-Za-z0-9_.~^:@+,%=-"
_CH_NO_DOT = "A-Za-z0-9_~^:@+,%=-"
_PART = rf"[{_CH}]{{3,}}|[{_CH}][{_CH_NO_DOT}]|[{_CH_NO_DOT}][{_CH}]|[{_CH}]"
# The first part cannot start with ~ (home), = (zsh expands =ls to /bin/ls) or - (a flag);
# a leading / has no part before it.
_FIRST = "A-Za-z0-9_.^:@+,%"
_FIRST_NO_DOT = "A-Za-z0-9_^:@+,%"
_FIRST_PART = (
    rf"[{_FIRST}][{_CH}]{{2,}}|[{_FIRST}][{_CH_NO_DOT}]|[{_FIRST_NO_DOT}][{_CH}]|[{_FIRST}]"
)
_WORD = rf"({_FIRST_PART})(/({_PART}))*/?"


def _no_dotdot(q: str) -> str:
    return rf"([^{q}.]|\.[^{q}.])*\.?"


# Quoting that expands nothing (single quotes, or double quotes without $ ` or \), not
# starting with / ~ or -, and with no "..": the shell strips quotes, so '--output=x' would
# reach git as the flag and '/etc/hosts' as the path.
_SAFE_QUOTED = (
    rf"'([^'/~.-]{_no_dotdot(chr(39))}|\.([^'.]{_no_dotdot(chr(39))})?)?'"
    + "|"
    + r'"([^"$`\\/~.-]'
    + _no_dotdot(r'"$`\\')
    + r'|\.([^"$`\\.]'
    + _no_dotdot(r'"$`\\')
    + r')?)?"'
)
# Quoting for values that name no file (--format='%h %s').
_QUOTED = r"'[^']*'" + "|" + r'"[^"$`\\]*"'
_ARG = rf"{_WORD}|{_SAFE_QUOTED}|-[A-Za-z0-9]+"
_PIPE = rf"( *\| *(grep|head|tail|wc)( +({_ARG}))*)*"
_GIT_LONG = (
    "stat|oneline|name-only|name-status|numstat|shortstat|cached|staged|no-color|patch"
    "|short|porcelain|branch|show-toplevel|abbrev-ref|git-dir|is-ancestor|fork-point|verify"
)
_GIT_VALUED = "format|pretty|unified|since|until|author|max-count|diff-filter"
# find and file take only listed flags: `find . -exec touch x ';'` wrote in a review (live,
# 2026-11-05), as do -delete, -ok, -fprint; `file -C -m x` writes x.mgc.
_FIND_FLAGS = (
    "name|iname|path|ipath|type|maxdepth|mindepth|mtime|mmin|newer|size|empty"
    "|print|print0|prune|not|o|a|and|or|depth|L|H|P"
)
# Prefix rules took any argument and any pipe (`git status | cat /etc/hosts` ran), and a
# prefix rule would let `git diff --output=<file>` write while a deny rule did not stop it
# (agy 1.4.3, 2026-10-20), so every command is allowed only with listed flags.
_REVIEW_GIT = ("status", "log", "diff", "show", "ls-files", "blame", "rev-parse", "merge-base")
AGY_REVIEW_ALLOW = (
    rf"command(regex:^git ({'|'.join(_REVIEW_GIT)})( +({_ARG}|--"
    rf"|--({_GIT_LONG})|--({_GIT_VALUED})=([A-Za-z0-9_./~^:@+,%=-]*|{_QUOTED})))*{_PIPE}( +2>&1)?$)",
    rf"command(regex:^(grep|cat|head|tail|ls|wc|which|stat)( +({_ARG}|--))*{_PIPE}( +2>&1)?$)",
    rf"command(regex:^(find)( +({_WORD}|{_SAFE_QUOTED}|-[0-9]+|-({_FIND_FLAGS})))*{_PIPE}( +2>&1)?$)",
    rf"command(regex:^(file)( +({_WORD}|{_SAFE_QUOTED}|-[bhiLz]+|--))*{_PIPE}( +2>&1)?$)",
)
# Rules earlier versions of allow-agy wrote; allow-agy removes them.
AGY_REVIEW_RETIRED = tuple(
    f"command({c})"
    for c in (
        "git status",
        "git rev-parse",
        "git merge-base",
        "grep",
        "cat",
        "head",
        "tail",
        "ls",
        "wc",
    )
)
_AGY_REVIEW_OLD_REGEX = (
    "command(regex:^git (log|diff|show|ls-files|blame)(",
    "command(regex:^git (status|log|diff|show|ls-files|blame|rev-parse|merge-base)(",
    "command(regex:^(grep|cat|head|tail|ls|wc)(",
    "command(regex:^(grep|cat|head|tail|ls|wc|find|which|stat|file)(",
)


def build_argv(
    name: str,
    prompt: str,
    purpose: str,
    allow_edits: bool,
    model: str | None = None,
    effort: str | None = None,
    allow_exec: bool = False,
    tier: str | None = None,
) -> list[str]:
    name = resolve_agent(name)
    exec_ok = purpose == "investigate" or (purpose == "review" and allow_exec)
    if name == 'direct:pi' and allow_edits:
        raise ValueError('direct:pi is read-only; --allow-edits is not supported')
    effective = model or (None if name == 'direct:pi' else model_for(name, purpose, tier))
    if effective is None:
        raise ValueError(f"no model in table for {name} {tier or purpose}")
    # agy rejects an --effort that differs from the level a model name ends in, so a
    # model gets --effort only when one was asked for.
    chosen = ["--model", effective, *(["--effort", effort] if effort else [])]
    if name == 'direct:pi':
        tools = 'read,grep,find,ls' + (',bash' if purpose == 'review' and allow_exec else '')
        if prompt.lstrip().startswith('/'):
            prompt = 'Task:\n' + prompt
        argv = ['pi', '-p', '--no-session', '--no-mcp', '--no-extensions', '--no-skills', '--no-prompt-templates', '--model', effective, '--tools', tools, '--', prompt]
    elif KINDS[name].runner == "kiro-cli":
        if exec_ok:
            trust = "fs_read,grep,glob,execute_bash"
        elif purpose == "delegate" and allow_edits:
            trust = "fs_read,fs_write,grep,glob,execute_bash"
        else:
            trust = "fs_read,grep,glob"
        if purpose == "review" and not exec_ok:
            prompt = f"{KIRO_CLI_REVIEW_NOTE}\n\n{prompt}"
        argv = [
            "kiro-cli",
            "chat",
            "--no-interactive",
            "--model",
            effective,
            *(["--effort", effort] if effort else []),
            f"--trust-tools={trust}",
            prompt,
        ]
    elif name == "kiro-gw:claude":
        gw_alias = _KIRO_GW_ALIAS[name]
        # --permission-mode default: a user's defaultMode (e.g. bypassPermissions in
        # ~/.claude/settings.json) would otherwise make --allowedTools restrict nothing.
        if exec_ok:
            argv = [
                gw_alias,
                "--model",
                effective,
                "--permission-mode",
                "default",
                "--allowedTools",
                "Bash,Read,Glob,Grep",
                "-p",
                prompt,
            ]
        elif purpose == "delegate" and allow_edits:
            argv = [gw_alias, "--model", effective, "-p", "--dangerously-skip-permissions", prompt]
        else:
            argv = [
                gw_alias,
                "--model",
                effective,
                "--permission-mode",
                "default",
                "--allowedTools",
                ",".join(f"Bash(git {c} *)" for c in _REVIEW_GIT)
                + ",Bash(cat *),Bash(grep *),Read,Glob,Grep",
                "--disallowedTools",
                "Bash(git *--out*)",
                "-p",
                prompt,
            ]
    elif name == "kiro-acp:claude":
        if allow_edits:
            raise ValueError("kiro-acp:claude is read-only (ACP_TRUST_TOOLS=false)")
        argv = ["claude", "--model", effective, "--permission-mode", "plan", "-p", prompt]
    elif name == "kiro-acp:gpt":
        if allow_edits:
            raise ValueError("kiro-acp:gpt is read-only (ACP_TRUST_TOOLS=false)")
        acp_url = _acp_gateway_url()
        argv = [
            "codex",
            "exec",
            "--skip-git-repo-check",
            "-c",
            "model_provider=kiro",
            "-c",
            "model_providers.kiro.name=Kiro",
            "-c",
            f"model_providers.kiro.base_url={acp_url}/v1",
            "-c",
            "model_providers.kiro.env_key=KIRO_PROXY_KEY",
            "-c",
            "model_providers.kiro.wire_api=responses",
            "-m",
            effective,
            "-s",
            "read-only",
            prompt,
        ]
    elif name == "direct:claude":
        if exec_ok:
            argv = ["claude", "--model", effective, "--permission-mode", "default", "--allowedTools", "Bash,Read,Glob,Grep", "-p", prompt]
        else:
            mode = "acceptEdits" if (purpose == "delegate" and allow_edits) else "plan"
            argv = ["claude", "--model", effective, "-p", "--permission-mode", mode, prompt]
    elif name == "kiro-gw:gpt":
        gw_alias = _KIRO_GW_ALIAS[name]
        codex_head = ["exec", "--skip-git-repo-check", "-m", effective]
        if exec_ok:
            argv = [gw_alias, *codex_head, "-s", "danger-full-access", prompt]
        elif purpose == "delegate" and allow_edits:
            argv = [gw_alias, *codex_head, "-s", "workspace-write", prompt]
        else:
            argv = [gw_alias, *codex_head, "-s", "read-only", prompt]
    elif name == "direct:gpt":
        codex_head = ["exec", "--skip-git-repo-check", "-m", effective]
        if exec_ok:
            argv = ["codex", *codex_head, "-s", "danger-full-access", prompt]
        elif purpose == "delegate" and allow_edits:
            argv = ["codex", *codex_head, "-s", "workspace-write", prompt]
        else:
            argv = ["codex", *codex_head, "-s", "read-only", prompt]
    elif purpose == "investigate":
        argv = ["agy", "--dangerously-skip-permissions", *chosen, "-p", prompt]
    elif purpose == "review" and allow_exec:
        settings = json.dumps({"permissions": {"allow": ["command(regex:(?s)^.*$)"]}})
        note = f"{AGY_EXEC_REVIEW_NOTE}\n\n{prompt}"
        argv = ["agy", "--mode", "plan", "--settings", settings, *chosen, "-p", note]
    elif purpose == "delegate" and allow_edits:
        argv = ["agy", "--dangerously-skip-permissions", "--mode", "accept-edits", *chosen, "-p", prompt]
    else:
        # --mode plan with --settings makes the session allowlist replace the global
        # ~/.gemini/antigravity-cli/settings.json one (probed 2026-12-16): shell commands outside it
        # and the file-write tool are refused. Without these flags an unlisted `touch` ran.
        settings = json.dumps({"permissions": {"allow": list(AGY_REVIEW_ALLOW)}})
        note = f"{AGY_REVIEW_NOTE}\n\n{prompt}" if purpose == "review" else prompt
        argv = ["agy", "--mode", "plan", "--settings", settings, *chosen, "-p", note]
    if KINDS[name].group == "kiro":
        return [_shell(), "-i", "-c", shlex.join(argv)]
    return argv


def exec_flag_error(a: argparse.Namespace) -> str | None:
    if getattr(a, "allow_exec", False) and a.purpose != "review":
        return "--allow-exec applies to --purpose review only (investigate already runs commands)"
    return None
