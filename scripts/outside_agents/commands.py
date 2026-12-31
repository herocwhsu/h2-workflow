from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import NoReturn

import agentfs
import host_local
import limits as qlimits
import quota
from outside_agent_sandbox import _repo_chain, sandbox_available, sandbox_wrap

from . import runner as agent_runner
from . import scopes as agent_scopes
from . import state, telemetry
from .argv import AGY_REVIEW_ALLOW, AGY_REVIEW_RETIRED, _AGY_REVIEW_OLD_REGEX, exec_flag_error
from .catalog import (
    AGENT_ALIASES,
    DEFAULT_ORDER,
    EFFORTS,
    FAMILY_ALIASES,
    FAMILY_CHOICES,
    FROM_FAMILIES,
    KINDS,
    MIN_TIMEOUT,
    MODEL_RE,
    MULTI_FAMILY_AGENTS,
    NEEDS,
    RUNNERS,
    TIERS,
    ModelsError,
    capabilities,
    load_models,
    model_family,
    model_for,
    pi_model,
    resolve_agent,
    resolve_timeout,
)
from .classify import TOOL_DENIAL_RE, apply_rubric, error_reason
from .common import UTC, _now, _say
from .state import AUTH_DEMOTE, ConfError, order_candidates

def cmd_run(a: argparse.Namespace) -> int:
    prompt_file = getattr(a, "prompt_file", None)
    if prompt_file is not None and a.prompt is not None:
        _say("pass either a positional prompt or --prompt-file, not both")
        return 2
    if prompt_file is not None:
        if not prompt_file.strip():
            _say("--prompt-file path cannot be empty")
            return 2
        try:
            raw_prompt = Path(prompt_file).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as e:
            _say(f"--prompt-file {prompt_file}: {e}")
            return 2
        if not raw_prompt.strip():
            _say(f"--prompt-file {prompt_file}: file is empty")
            return 2
    elif a.prompt is not None:
        raw_prompt = a.prompt
    else:
        _say("a prompt or --prompt-file is required")
        return 2
    if "\0" in raw_prompt:
        _say("prompt contains a NUL byte, which cannot be passed as a command-line argument")
        return 2
    size = len(raw_prompt.encode("utf-8", "surrogateescape"))
    if size > MAX_PROMPT_BYTES:
        _say(
            f"prompt is too large ({size} bytes; limit {MAX_PROMPT_BYTES}): every agent receives it as one "
            "command-line argument. Put the file paths in the prompt and let the agent read them, or send a summary"
        )
        return 2
    if getattr(a, "rubric", False) and a.purpose != "review":
        _say("--rubric is only supported when --purpose is review")
        return 2
    if a.cwd and not os.path.isdir(a.cwd):
        _say(f"--cwd {a.cwd} is not a directory")
        return 2
    if a.effort and not a.model:
        _say("--effort needs --model")
        return 2
    bad = exec_flag_error(a)
    if bad:
        _say(bad)
        return 2
    needs = list(dict.fromkeys(getattr(a, "needs", None) or []))
    if needs and a.purpose != "review":
        _say("--needs applies to --purpose review only")
        return 2
    tier = getattr(a, "tier", None)
    if tier and a.model:
        _say("--tier cannot be used with --model")
        return 2
    pi_target = resolve_agent(getattr(a, 'agent', '') or '') == 'direct:pi' or getattr(a, 'runner', None) == 'pi'
    pi_valid = (a.model is not None and re.fullmatch(r'[a-z0-9][a-z0-9-]*/[A-Za-z0-9._:/][A-Za-z0-9._:/-]{0,127}', a.model)
                and '..' not in a.model.split('/'))
    if a.model is not None and not (pi_valid if pi_target else MODEL_RE.fullmatch(a.model)):
        _say(f"--model {a.model!r}: use a name from `agy models` (a-z, 0-9, '.', '-')")
        return 2
    a.timeout = resolve_timeout(a.timeout, a.purpose)
    try:
        conf = state.read_conf()
    except ConfError as e:
        _say(str(e))
        return 2
    if getattr(a, "agent", None):
        target = resolve_agent(a.agent)
        if target not in KINDS:
            _say(f"--agent {a.agent} is unknown; known: {' '.join(KINDS.keys())}")
            return 2
        if target not in conf and KINDS[target].runner != "kiro-acp":
            _say(f"--agent {target} is not enabled in {state.conf_path()}")
            return 2
        conf = [target]
    runner = getattr(a, "runner", None)
    family_raw = getattr(a, "family", None)
    family = FAMILY_ALIASES[family_raw] if family_raw else None
    if runner:
        if runner == "kiro-acp" and not getattr(a, "agent", None):
            pool = [k for k in KINDS if KINDS[k].runner == "kiro-acp"]
        else:
            pool = [c for c in conf if KINDS[c].runner == runner]
        if not pool:
            if getattr(a, "agent", None):
                _say(f"--agent {conf[0]} does not match --runner {runner}")
            else:
                _say(f"--runner {runner} has no enabled candidates in {state.conf_path()}")
            return 2
        conf = pool
    model = a.model
    pi_resolved, pi_source = (model, '--model') if model else pi_model()
    if model and not getattr(a, "agent", None) and not runner:
        # Backward compatibility: bare --model without --runner/--agent targets agy.
        if "agy:gemini" not in conf:
            _say(f"--model needs agy:gemini in {state.conf_path()} (or pass --runner)")
            return 2
        conf = ["agy:gemini"]
    def _resolved_family(c: str) -> str:
        if c == "direct:pi":
            return model_family(pi_resolved or "")
        if c in MULTI_FAMILY_AGENTS:
            if model:
                return model_family(model)
            try:
                configured = model_for(c, a.purpose, tier)
            except ModelsError:
                configured = None
            return model_family(configured) if configured else KINDS[c].family
        return KINDS[c].family

    if family:
        if model and model_family(model) != family:
            _say(f"--model {model!r} does not match --family {family_raw}")
            return 2

        def _matches_family(c: str) -> bool:
            if model:
                return c in MULTI_FAMILY_AGENTS or KINDS[c].family == family
            return _resolved_family(c) == family

        pool = [c for c in conf if _matches_family(c)]
        if not pool:
            _say(f"--family {family_raw} has no matching candidates")
            return 2
        conf = pool
    conf, scope_err = agent_scopes.enforce_run_scope(
        a.cwd,
        conf,
        a.purpose,
        a.allow_edits,
        getattr(a, "allow_exec", False),
    )
    if scope_err:
        _say(scope_err)
        return 2
    if not model:
        try:
            load_models()
        except ModelsError as e:
            _say(str(e))
            return 2
    conf, capability_skipped = state.filter_allowed(conf)
    if needs:
        have = [c for c in conf if set(needs) <= set(capabilities(c, getattr(a, "allow_exec", False)))]
        if not have:
            _say(
                f"no authorized candidate provides {','.join(needs)} "
                f"(candidates: {' '.join(conf) or 'none'}); put the diff or file contents in the prompt "
                "or choose an agent that has it (see `status --json` capabilities)"
            )
            return 2
        capability_skipped += [(c, f"lacks {','.join(needs)}") for c in conf if c not in have]
        conf = have
    loaded = state.load_state()
    now = _now()
    catalog = qlimits.load_catalog()
    groups = quota.cached_groups()
    quotas = {}
    def group_for(name: str) -> str:
        source = state.limit_source(name, pi_resolved)
        return qlimits.quota_group(source, catalog, qlimits._source_auth(source, None))
    for name in conf:
        entry = groups.get(group_for(name))
        if isinstance(entry, dict) and type(entry.get('band')) is int and entry['band'] in (0, 1, 2) and type(entry.get('bucket')) is int and 0 <= entry['bucket'] <= 9:
            quotas[name] = (entry['band'], entry['bucket'])
    fam_overrides: dict[str, str] = {}
    for c in conf:
        if c in MULTI_FAMILY_AGENTS:
            fam_overrides[c] = _resolved_family(c)
    order, skipped = order_candidates(conf, loaded, now, a.purpose, a.from_, blocked=state._blocked(conf, pi_resolved), quota=quotas, families=fam_overrides)
    notes = [f"{n}({why})" for n, why in capability_skipped + skipped]
    if not order:
        reset = state._earliest_reset(conf, pi_resolved) or "n/a"
        _say(f"no candidate available; skipped={','.join(notes)}; earliest reset {reset}")
        return 2
    prompt = apply_rubric(raw_prompt) if getattr(a, "rubric", False) else raw_prompt
    env = dict(os.environ)
    limited: set[str] = set()
    for name in order:
        resolved_model = pi_resolved if name == 'direct:pi' else model or model_for(name, a.purpose, tier)
        if f"group:{group_for(name)}" in limited:
            notes.append(f"{name}(rate_limit, shared quota)")
            telemetry._log_attempt(
                name,
                a.purpose,
                a.from_,
                "skipped",
                0,
                "shared quota rate limited",
                cwd=a.cwd,
                model=resolved_model,
            )
            continue
        if resolved_model is None and name == 'direct:pi':
            notes.append(f'{name}(precheck: no default model (set one with /model or pass --model))')
            continue
        if resolved_model is None:
            no_model = f"no model in table for {tier or a.purpose}"
            notes.append(f"{name}({no_model})")
            telemetry._log_attempt(name, a.purpose, a.from_, "skipped", 0, no_model, cwd=a.cwd)
            continue
        check_kwargs = {'model': resolved_model} if name == 'direct:pi' else {}
        why = agent_runner.precheck(name, env, purpose=a.purpose, allow_edits=a.allow_edits, allow_exec=getattr(a, "allow_exec", False), cwd=a.cwd, **check_kwargs)
        if why:
            notes.append(f"{name}(precheck: {why})")
            telemetry._log_attempt(name, a.purpose, a.from_, "skipped", 0, why, cwd=a.cwd, model=resolved_model)
            continue
        if name == 'direct:pi':
            entry = groups.get(group_for(name), {})
            if isinstance(entry, dict) and type(entry.get('band')) is int and entry['band'] >= 1:
                ratio = entry.get('usedRatio')
                percent = str(round(ratio * 100)) if type(ratio) in (int, float) else '?'
                at = quota.parse_time(entry.get('at'))
                clock = at.strftime('%H:%M') if at else '?'
                _say(f"warning: {group_for(name)} at {percent}% ({entry.get('source', '?')}, {clock}) — direct:pi default model is in a demoted group")
        started = time.monotonic()
        try:
            cls, out = agent_runner.run_one(
                name, prompt, a.purpose, a.allow_edits, a.timeout, a.cwd, resolved_model if name == 'direct:pi' else model, a.effort,
                getattr(a, "allow_exec", False), tier,
            )
        except BaseException:
            telemetry._log_attempt(
                name,
                a.purpose,
                a.from_,
                "interrupted",
                int((time.monotonic() - started) * 1000),
                cwd=a.cwd,
                model=resolved_model,
            )
            raise
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if KINDS[name].runner == "kiro-cli":
            telemetry._spawn_kiro_langfuse_sync()
        result = {
            "ok": "ok",
            "transient": "timeout",
            "error": "empty" if not out.strip() else "error",
        }.get(cls, cls)
        telemetry._log_attempt(
            name,
            a.purpose,
            a.from_,
            result,
            elapsed_ms,
            error_reason(out) if result == "error" else None,
            cwd=a.cwd,
            model=resolved_model,
            **({'model_source': pi_source} if name == 'direct:pi' else {}),
        )
        if cls == "ok":
            print(out)
            ts = _now().astimezone(UTC).isoformat()

            def _record_success(fresh: dict) -> None:
                fresh["auth"].pop(name, None)
                fresh["last_used"][name] = ts

            state.update_state(_record_success)
            # Owner decision 2026-10-20: a fresh context makes a reviewer independent,
            # whatever its model family. Keep independent=True and disclose family/same_family separately.
            run_fam = model_family(resolved_model) if resolved_model else "unknown"
            resolved_fam = (
                run_fam
                if run_fam != "unknown"
                else ("unknown" if name in MULTI_FAMILY_AGENTS else KINDS[name].family)
            )
            if a.from_ == "unknown" or resolved_fam == "unknown":
                same_family = "unknown"
            else:
                same_family = "true" if resolved_fam == a.from_ else "false"
            used_parts = [f"used={name}"]
            if name == "direct:pi":
                used_parts.append(f"tier={tier or '-'}")
            elif tier:
                used_parts.append(f"tier={tier}")
            if resolved_model:
                used_parts.append(f"model={resolved_model}")
            used_parts.append(f"family={resolved_fam}")
            used_parts.append(f"same_family={same_family}")
            if name == "direct:pi" and pi_source:
                used_parts.append(f"source={pi_source}")
            used_parts.append(f"skipped={','.join(notes) or '-'}")
            used = " ".join(used_parts)
            telemetry._log_outside_run(
                name=name,
                family=resolved_fam,
                purpose=a.purpose,
                caller_family=a.from_,
                exit_code=0,
                independent=True,
                same_family=same_family,
                cwd=a.cwd,
                model=resolved_model,
                **({'model_source': pi_source} if name == 'direct:pi' else {}),
            )
            _say(used)
            return 0
        notes.append(
            f"{name}(timeout after {a.timeout}s)" if cls == "transient" else f"{name}({cls})"
        )
        if cls == "rate_limit":
            limit = state._record_limit(name, out, pi_resolved)
            limited.add(limit["key"])
            notes[-1] = f"{name}(rate_limit until {datetime.fromisoformat(limit['until']).astimezone():%Y-%m-%d %H:%M})"
        elif cls == "auth":
            state.record_auth(name, _now() + AUTH_DEMOTE)
        elif cls == "too_large":
            _say(f"{name}: {out.strip()}; trying next candidate")
            continue
        elif cls == "error":
            if TOOL_DENIAL_RE.search(out):
                _say(f"{name} tool permission denied, trying next candidate:\n{out.strip()}")
                continue
            if not out.strip():
                _say(f"{name} returned no output, stopping")
            else:
                _say(f"{name} failed with an unclassified error, stopping:\n{out}")
            return 2
    earliest = state._earliest_reset(conf, pi_resolved)
    tail = f"; earliest reset {earliest}" if earliest else ""
    _say(f"no candidate succeeded; tried={','.join(notes)}{tail}")
    return 2


def _probe_cwd() -> str:
    d = state.runtime_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return tempfile.gettempdir()
    return str(d)


def _probe(name: str, cwd: str) -> tuple[str, str]:
    why = agent_runner.precheck(name, dict(os.environ))
    if why:
        return name, why
    try:
        if (pi_model()[0] if name == 'direct:pi' else model_for(name, "review")) is None:
            return name, "no model in table"
    except ModelsError as e:
        return name, str(e).splitlines()[0][:200]
    cls, out = agent_runner.run_one(name, "Reply with exactly: OK", "review", False, 60, cwd)
    return name, ("ok" if cls == "ok" else (out.splitlines() or [cls])[-1][:60])


def cmd_init(a: argparse.Namespace) -> int:
    from concurrent.futures import ThreadPoolExecutor

    if getattr(a, "migrate", False):
        if "outsideAgents" in host_local.load():
            _say("host-local.json outsideAgents already exists; unchanged", sys.stdout)
            return 0
        try:
            listed = state.read_legacy_conf()
            host_local.save(lambda d: d.update({"schemaVersion": 2, "outsideAgents": listed}))
        except (ConfError, OSError, ValueError) as e:
            _say(f"WARNING: {e}", sys.stdout)
            return 0
        _say("migrated outside-agents.conf to host-local.json", sys.stdout)
        return 0

    # A repo's agent Stop hooks (e.g. a harness gate) would run after every probe answer.
    cwd = _probe_cwd()
    candidates, _ = state.filter_allowed(DEFAULT_ORDER)
    try:
        with ThreadPoolExecutor(max_workers=len(DEFAULT_ORDER)) as ex:
            results = dict(ex.map(lambda n: _probe(n, cwd), candidates))
    except Exception as e:  # install must not fail on detection
        _say(f"WARNING: detection failed: {e}", sys.stdout)
        results = {}
    live = [n for n in DEFAULT_ORDER if results.get(n) == "ok"]
    failed = [(n, results.get(n, "not probed")) for n in DEFAULT_ORDER if n not in live]
    if "outsideAgents" in host_local.load() and not a.force:
        try:
            listed = state.read_conf()
        except ConfError as e:
            _say(f"WARNING: {e}", sys.stdout)
            return 0
        add = [n for n in live if n not in listed]
        gone = [n for n in listed if n not in live]
        if add or gone:
            _say(
                f"detected but not listed: {' '.join(add) or '-'}; "
                f"listed but not found: {' '.join(gone) or '-'}",
                sys.stdout,
            )
        else:
            _say("conf matches detection", sys.stdout)
        return 0
    detected = {}
    for name in ("pi", "claude", "codex", "agy", "kiro-cli"):
        if not host_local.allowed_harness(name):
            continue
        binary = shutil.which(name)
        version = None
        if binary:
            try:
                result = subprocess.run([binary, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3)
                if result.returncode == 0:
                    version = result.stdout.strip() or None
            except (OSError, subprocess.SubprocessError):
                pass
        detected[name] = {"path": binary, "version": version}
    try:
        host_local.save(lambda d: d.update({"schemaVersion": 2, "outsideAgents": live, "detected": {"checkedAt": _now().isoformat(), "harnesses": detected}}))
    except (OSError, ValueError) as e:
        _say(f"WARNING: could not write {host_local.path()}: {e}", sys.stdout)
        return 0
    _say(f"wrote {host_local.path()}: {' '.join(live) or '(none)'}", sys.stdout)
    return 0


_KIRO_MODEL_LINE = re.compile(r"^(?:\* | {2})?([A-Za-z0-9][\w.:-]*)\s+\d+(?:\.\d+)?x credits")


def parse_kiro_models(text: str) -> set[str]:
    return {m.group(1) for m in map(_KIRO_MODEL_LINE.match, text.splitlines()) if m}


def kiro_table_problems(table: dict[str, dict[str, str]], listed: set[str]) -> list[str]:
    return [
        f"{agent}.{tier} = {model} is not listed by kiro-cli"
        for agent in ("kiro-cli:claude", "kiro-cli:gpt", "kiro-gw:claude", "kiro-gw:gpt")
        for tier, model in table.get(agent, {}).items()
        if model not in listed
    ]


def _kiro_models_status(table: dict[str, dict[str, str]]) -> list[str]:
    if not shutil.which("kiro-cli"):
        return ["models: SKIP (kiro-cli not on PATH)"]
    try:
        r = subprocess.run(
            ["kiro-cli", "chat", "--list-models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return ["models: SKIP (kiro-cli list failed)"]
    listed = parse_kiro_models(r.stdout) if r.returncode == 0 else set()
    if not listed:
        return ["models: SKIP (kiro-cli list failed)"]
    return [f"models: {p}" for p in kiro_table_problems(table, listed)] or ["models: ok"]


def _status_json(cwd: str | None = None) -> int:
    if cwd is not None and not os.path.isdir(cwd):
        _say(f"--cwd {cwd} is not a directory")
        return 2
    try:
        listed, skipped = state.filter_allowed(state.read_conf())
        out: dict = {"agents": listed, "skipped": dict(skipped)}
    except ConfError as e:
        listed, out = [], {"agents": [], "error": str(e)}
    out["source"] = state.source()
    ev = agent_scopes.evaluate_scope(cwd) if cwd is not None else None
    if ev is not None:
        listed = [n for n in listed if n in ev.agents]
        out["agents"] = listed
        out["skipped"] = {n: why for n, why in out.get("skipped", {}).items() if n in ev.agents}
    fam = {"openai": "gpt"}
    pi_family = model_family(pi_model()[0] or '')
    families = [pi_family if n == 'direct:pi' else KINDS[n].family for n in listed]
    out["families"] = sorted({fam.get(f, f) for f in families})
    out["runners"] = sorted({KINDS[n].runner for n in listed})
    out["limited"] = state._blocked(listed)
    out["capabilities"] = {n: list(capabilities(n)) for n in listed}
    if ev is not None:
        out["scope"] = {
            "configured": ev.configured,
            "matched": ev.matched,
            "agents": list(ev.agents),
            "allow": list(ev.allow),
            "error": ev.error,
        }
    print(json.dumps(out))
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    cwd = getattr(a, "cwd", None) if a is not None else None
    if getattr(a, "json", False) if a is not None else False:
        return _status_json(cwd=cwd)
    if cwd is not None and not os.path.isdir(cwd):
        _say(f"--cwd {cwd} is not a directory")
        return 2
    now = _now()
    listed: list[str] | None = None
    try:
        listed, skipped = state.filter_allowed(state.read_conf())
        print("conf: " + " ".join(listed))
        for name, reason in skipped:
            print(f"{name}: skipped ({reason})")
    except ConfError as e:
        print(f"conf: {e}")
    print(f"source: {state.source()}")
    if cwd is not None:
        ev = agent_scopes.evaluate_scope(cwd)
        if ev.error is not None:
            kind = "unconfigured" if not ev.configured else "error"
            print(f"scope: {kind} ({ev.error})")
        elif ev.matched:
            print(f"scope: matched (agents={' '.join(ev.agents)}; allow={' '.join(ev.allow)})")
        else:
            print("scope: unmatched")
    if state.source() == "outside-agents.conf (legacy)":
        print("run: outside-agent.sh init --migrate")
    st = state.load_state()
    for n, until in state._blocked(listed or []).items():
        print(f"{n}: rate_limit until {datetime.fromisoformat(until).astimezone():%Y-%m-%d %H:%M}")
    for n, v in st["auth"].items():
        u = state._active(v, now)
        if u:
            print(f"{n}: auth failure, demoted until {u:%Y-%m-%d %H:%M}")
    if listed is not None and not any(KINDS[n].runner.startswith("kiro") for n in listed):
        return 0
    try:
        lines = _kiro_models_status(load_models())
    except ModelsError as e:
        lines = [f"models: {str(e).splitlines()[0]}"]
    print("\n".join(lines))
    return 0


def cmd_reset(a: argparse.Namespace) -> int:
    target = resolve_agent(a.target) if a.target else None
    catalog = qlimits.load_catalog()
    quota_groups = set((catalog.get("quotaGroups") or {}).keys()) | set(state._OLD_GROUPS)
    if target and target not in KINDS and target not in quota_groups:
        _say(f"unknown target '{a.target}'; known: {' '.join(KINDS)} or a quota group ({' '.join(sorted(quota_groups))})")
        return 2
    # Migrate any legacy groups in outside-agents.json into limits.json before clearing.
    state.load_state()
    path = qlimits.default_path()
    groups = catalog.get("quotaGroups") or {}
    if target in KINDS:
        state.update_state(lambda st: st["auth"].pop(target, None))
        source = state.limit_source(target)
        qlimits.clear(path, [source, f"group:{qlimits.quota_group(source, catalog, qlimits._source_auth(source, None))}"])
    elif target:
        group = state._OLD_GROUPS.get(target, target)
        members = (groups.get(group) or {}).get("outside") or []
        qlimits.clear(path, [f"group:{group}"] + [f"agent:{n}" for n in members])
    else:
        # Outside agents only: Pi-only groups and model limits belong to subagents.
        state.update_state(lambda st: st.__setitem__("auth", {}))
        keys = [state.limit_source(n) for n in KINDS] + [f"group:{g}" for g, spec in groups.items() if spec.get("outside")]
        pi_source = state.limit_source('direct:pi')
        keys.append(f"group:{qlimits.quota_group(pi_source, catalog, qlimits._source_auth(pi_source, None))}")
        qlimits.clear(path, keys)
    return 0


def cmd_allow_agy(a: argparse.Namespace) -> int:
    f = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    if not f.parent.is_dir():
        _say("agy settings dir not found, skipped", sys.stdout)
        return 0
    try:
        d = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        allow = d.setdefault("permissions", {}).setdefault("allow", [])
        if not isinstance(allow, list):
            raise TypeError("permissions.allow is not a list")
    except (OSError, ValueError, TypeError, AttributeError) as e:
        _say(f"{f} left unchanged, cannot read it: {e}")
        return 2
    removed = [
        r
        for r in allow
        if isinstance(r, str)
        and r not in AGY_REVIEW_ALLOW
        and (r in AGY_REVIEW_RETIRED or r.startswith(_AGY_REVIEW_OLD_REGEX))
    ]
    added = [r for r in AGY_REVIEW_ALLOW if r not in allow]
    if added or removed:
        allow[:] = [r for r in allow if r not in removed] + added
        agentfs.atomic_write_text(f, json.dumps(d, indent=2) + "\n")
    _say(
        f"agy review allowlist: {len(added)} rule(s) added, {len(removed)} rule(s) removed",
        sys.stdout,
    )
    return 0


def cmd_sandbox_profile(a: argparse.Namespace) -> int:
    """Print the sandbox-exec profile for the git repos containing --cwd (used by the Pi subagent extension)."""
    if not sandbox_available():
        _say("sandbox-exec is not available on this host")
        return 3
    chain = _repo_chain(a.cwd)
    if not chain:
        _say(f"{a.cwd or os.getcwd()} is not inside a git repository")
        return 3
    try:
        argv = sandbox_wrap(["true"], Path(chain[0]), chain)
    except ValueError as e:
        _say(str(e))
        return 3
    if getattr(a, "print_root", False):
        sys.stdout.write("\n".join(os.path.realpath(r) for r in chain))
    else:
        sys.stdout.write(argv[2])
    return 0


# Linux caps one argument at 131072 bytes (MAX_ARG_STRLEN) and every runner passes the prompt
# as one; the margin covers the review note and an agent's own flags (agy's settings JSON is ~4 KB).
MAX_PROMPT_BYTES = 120_000


def _positive_int(s: str) -> int:
    try:
        n = int(s)
    except ValueError:
        n = 0
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be an integer >= 1, got {s!r}")
    return n


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        _say(message)
        sys.exit(2)


def main(argv: list[str]) -> int:
    p = _Parser(prog="outside-agent.sh")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=_Parser)
    r = sub.add_parser("run")
    r.add_argument("--purpose", choices=("delegate", "review", "investigate"), required=True)
    r.add_argument("--from", dest="from_", choices=FROM_FAMILIES, required=True)
    r.add_argument(
        "--timeout",
        type=_positive_int,
        default=None,
        help=f"seconds per agent (default and minimum {MIN_TIMEOUT})",
    )
    r.add_argument("--cwd")
    r.add_argument("--allow-edits", action="store_true")
    r.add_argument(
        "--needs",
        action="append",
        choices=NEEDS,
        help="review only: keep only authorized agents that provide this capability; never widens permissions",
    )
    r.add_argument(
        "--allow-exec",
        action="store_true",
        help="review only: let the reviewer run commands; the repo is write-protected by an OS sandbox (macOS)",
    )
    r.add_argument(
        "--runner",
        choices=RUNNERS,
        help="filter by runner/transport (kiro-cli, kiro-gw, kiro-acp, agy, direct)",
    )
    r.add_argument(
        "--family",
        choices=FAMILY_CHOICES,
        help="filter by model family (claude, gpt/openai, gemini)",
    )
    r.add_argument(
        "--agent",
        choices=tuple(KINDS.keys()) + tuple(AGENT_ALIASES.keys()),
        help="run a specific agent (e.g. kiro-cli:claude, kiro-gw:gpt, or legacy alias)",
    )
    r.add_argument(
        "--tier",
        choices=TIERS,
        help="model tier override (better | normal); defaults by purpose (review/investigate=better, delegate=normal)",
    )
    r.add_argument("--model", help="explicit model ID (defaults to agy:gemini if --runner omitted)")
    r.add_argument("--effort", choices=EFFORTS, help="effort level; needs --model")
    r.add_argument(
        "--rubric",
        action="store_true",
        help="Append multidimensional evaluator rubric to review prompt",
    )
    r.add_argument(
        "--prompt-file",
        help="read prompt text from a UTF-8 file (resolved from process cwd) instead of a positional prompt",
    )
    r.add_argument("prompt", nargs="?")
    i = sub.add_parser("init")
    i.add_argument("--force", action="store_true")
    i.add_argument("--migrate", action="store_true")
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true", help="print enabled agents, families and runners as JSON (no probes)")
    st.add_argument("--cwd", help="evaluate outsideAgentScopes for this directory")
    s = sub.add_parser("reset")
    s.add_argument("target", nargs="?")
    sub.add_parser("allow-agy")
    sp = sub.add_parser("sandbox-profile")
    sp.add_argument("--cwd")
    sp.add_argument("--print-root", action="store_true", help="print the repo root that would be protected")
    a = p.parse_args(argv)
    return {
        "run": cmd_run,
        "init": cmd_init,
        "status": cmd_status,
        "reset": cmd_reset,
        "allow-agy": cmd_allow_agy,
        "sandbox-profile": cmd_sandbox_profile,
    }[a.cmd](a)
