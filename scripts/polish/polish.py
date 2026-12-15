#!/usr/bin/env python3
from __future__ import annotations

"""polish-input runtime: invoked as a UserPromptSubmit hook by Claude Code or Antigravity CLI.

Two stdin modes are supported:

1. Hook-protocol mode (current Claude Code / Antigravity CLI): stdin is a JSON object with
   `hook_event_name == "UserPromptSubmit"` and a `prompt` field. We emit a
   JSON response on stdout containing `systemMessage` (user-visible) and,
   when POLISH_REPLACE=1, `hookSpecificOutput.additionalContext` so the
   model also sees the polished version.

2. Legacy raw-text mode (used by tests and direct piping): stdin is the
   prompt as plain text. We write the original (or polished, if
   POLISH_REPLACE=1) to stdout and emit `[polish] ...` on stderr.

Always exits 0. Failures fall through silently so the user's prompt is never blocked.
"""
import datetime
import difflib
import json
import os
import re
import sys
from pathlib import Path


def _repo_id(start: str) -> str:
    """Repo id from the nearest .skills-repo-id at or above `start`.

    Mirrors _skills_repo_id in lib/lib.sh. Two repos installed on one machine
    must not share runtime state; absent a marker, keep the historical name.
    """
    d = Path(start).resolve()
    for cand in (d, *d.parents):
        marker = cand / ".skills-repo-id"
        if marker.is_file():
            return marker.read_text().split("\n")[0].strip() or "agent-skills-setup"
    return "agent-skills-setup"


import site

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _runtime_dirs() -> list[Path]:
    primary = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")
    legacy = Path.home() / f".{_repo_id(__file__)}"
    return [primary] if primary == legacy else [primary, legacy]


def _add_runtime_site_packages() -> None:
    """Add isolated runtime venv site-packages to sys.path so installed SDKs are importable."""
    for rt_dir in _runtime_dirs():
        for venv_name in ("venv", ".venv"):
            vdir = rt_dir / venv_name
            if vdir.is_dir():
                sps = list(vdir.glob("lib/python*/site-packages")) + list(vdir.glob("Lib/site-packages"))
                for sp in sps:
                    if sp.is_dir():
                        site.addsitedir(str(sp))


def _reexec_in_runtime_venv() -> None:
    """Hand off to the runtime venv's own interpreter.

    The SDKs there hold compiled wheels (anthropic -> jiter). After a Homebrew bump of
    `python3` the hook's interpreter no longer matches them and the import fails, which
    reads as "no-change". POLISH_REEXEC stops a second hand-off.
    """
    if os.environ.get("POLISH_REEXEC"):
        return
    cur_prefix = Path(sys.prefix).resolve()
    for rt_dir in _runtime_dirs():
        for venv_name in ("venv", ".venv"):
            vdir = rt_dir / venv_name
            py = vdir / "bin" / "python"
            if py.exists():
                if cur_prefix == vdir.resolve():
                    return
                os.environ["POLISH_REEXEC"] = "1"
                try:
                    os.execv(str(py), [str(py), *sys.argv])
                except OSError:
                    return


if __name__ == "__main__":
    _reexec_in_runtime_venv()
_add_runtime_site_packages()

MAX_LEN = 4000

DEFAULT_STATE_DIR = str(_runtime_dirs()[0] / "state" / "polish-input")
LEGACY_STATE_DIR = "~/.claude/skills/polish-input"
_MIGRATED = False


# ---------------------------------------------------------------------------
# Agent detection + provider wiring
# ---------------------------------------------------------------------------


def detect_agent() -> str:
    """Identify the calling agent from sys.argv[0] (the literal hook command path)."""
    path = sys.argv[0]
    for segment, name in [("/.claude/", "claude"), ("/.gemini/", "gemini"), ("/.codex/", "codex")]:
        if segment in path:
            return name
    return "unknown"


def build_providers(agent: str) -> list:
    """Return an ordered list of AuthProviders for the given agent."""
    from polish_engine import (
        ClaudeSessionProvider,
        AnthropicKeyProvider,
        AnthropicKeychainProvider,
        GeminiKeyProvider,
        GeminiKeychainProvider,
    )

    if agent == "claude":
        return [
            ClaudeSessionProvider(),
            AnthropicKeyProvider(),
            AnthropicKeychainProvider(),
            GeminiKeyProvider(),
            GeminiKeychainProvider(),
        ]
    if agent == "gemini":
        return [
            GeminiKeyProvider(),
            GeminiKeychainProvider(),
            AnthropicKeyProvider(),
            AnthropicKeychainProvider(),
            ClaudeSessionProvider(),
        ]
    return [
        ClaudeSessionProvider(),
        AnthropicKeyProvider(),
        AnthropicKeychainProvider(),
        GeminiKeyProvider(),
        GeminiKeychainProvider(),
    ]


# ---------------------------------------------------------------------------
# State / logging
# ---------------------------------------------------------------------------


def _migrate_legacy_state(new_dir: Path) -> None:
    global _MIGRATED
    if _MIGRATED:
        return
    _MIGRATED = True
    override = os.environ.get("POLISH_OLD_STATE_DIR")
    candidates = (
        [Path(os.path.expanduser(override))]
        if override
        else [
            Path.home() / f".{_repo_id(__file__)}" / "state" / "polish-input",
            Path(os.path.expanduser(LEGACY_STATE_DIR)),
        ]
    )
    for legacy in candidates:
        if legacy.resolve() == new_dir.resolve() or not legacy.is_dir():
            continue
        for name in ("debug.log",):
            src = legacy / name
            if not src.is_file():
                continue
            dst = new_dir / name
            try:
                if name == "debug.log" and dst.exists():
                    dst.write_text(dst.read_text() + src.read_text())
                else:
                    src.replace(dst)
                try:
                    src.unlink()
                except FileNotFoundError:
                    pass
            except OSError:
                pass


def _state_dir() -> Path:
    raw = os.environ.get("POLISH_STATE_DIR") or DEFAULT_STATE_DIR
    path = Path(os.path.expanduser(raw))
    path.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_state(path)
    return path


def _debug_log(event: str, detail: str = "") -> None:
    # Rejections always log: a quiet hook must still leave a trace of a model
    # that replied instead of rewriting.
    if os.environ.get("POLISH_DEBUG") != "1" and event != "rejected":
        return
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"[{ts}] {event}: {detail}\n" if detail else f"[{ts}] {event}\n"
    try:
        with (_state_dir() / "debug.log").open("a") as f:
            f.write(line)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Skip rules
# ---------------------------------------------------------------------------


def _skip_reason(text: str) -> str | None:
    if os.environ.get("POLISH_DISABLE") == "1":
        return "POLISH_DISABLE=1"
    if not text:
        return "empty input"
    if text.startswith("/"):
        return "slash command"
    if "\n" in text:
        return "multi-line"
    if len(text) > MAX_LEN:
        return f"over MAX_LEN ({len(text)} > {MAX_LEN})"
    return None


def should_skip(text: str) -> bool:
    return _skip_reason(text) is not None


# ---------------------------------------------------------------------------
# Display formatters
# ---------------------------------------------------------------------------


def _format_line(corrected: str, _original: str) -> str:
    return f"[polish] {corrected}\n"


def _format_diff(corrected: str, original: str) -> str:
    orig_words = original.split()
    new_words = corrected.split()
    matcher = difflib.SequenceMatcher(a=orig_words, b=new_words)
    parts = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            parts.extend(orig_words[i1:i2])
        elif tag == "delete":
            parts.extend(f"-{w}" for w in orig_words[i1:i2])
        elif tag == "insert":
            parts.extend(f"+{w}" for w in new_words[j1:j2])
        elif tag == "replace":
            parts.extend(f"-{w}" for w in orig_words[i1:i2])
            parts.extend(f"+{w}" for w in new_words[j1:j2])
    return f"[polish] {' '.join(parts)}\n"


def _format_box(corrected: str, _original: str) -> str:
    line = f"  {corrected}  "
    border = "─" * len(line)
    return f"┌{border}┐\n│{line}│\n└{border}┘\n"


_FORMATTERS = {
    "line": _format_line,
    "diff": _format_diff,
    "box": _format_box,
}


def _emit_polish_line(corrected: str, original: str) -> None:
    style = os.environ.get("POLISH_DISPLAY", "line")
    formatter = _FORMATTERS.get(style, _format_line)
    sys.stderr.write(formatter(corrected, original))
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# Hook payload detection
# ---------------------------------------------------------------------------


def _parse_hook_payload(raw: str) -> tuple[str, dict] | None:
    stripped = raw.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None

    hook_event = payload.get("hook_event_name") or payload.get("hookEventName")
    if hook_event:
        if hook_event == "UserPromptSubmit" and isinstance(payload.get("prompt"), str):
            return ("user_prompt_submit", payload)
        return None

    if "invocationNum" in payload or "transcriptPath" in payload:
        return ("agy_pre_invocation", payload)

    if isinstance(payload.get("prompt"), str) and "toolCall" not in payload:
        return ("user_prompt_submit", payload)

    return None


# ---------------------------------------------------------------------------
# Core logic (providers injected by main)
# ---------------------------------------------------------------------------


def _polish_text(text: str, providers: list) -> tuple[str | None, str]:
    skip = _skip_reason(text)
    if skip is not None:
        return None, f"skip:{skip}"

    _state_dir()

    if os.environ.get("POLISH_TEST_NO_ENGINE") == "1":
        return None, "test-no-engine"

    fake = os.environ.get("POLISH_TEST_FAKE_RESPONSE")
    if fake is not None:
        if fake == "RAISE":
            from polish_engine import write_engine_error_hint_once

            write_engine_error_hint_once("simulated engine failure")
            return None, "correct-failed"
        try:
            mapping = json.loads(fake)
        except Exception:
            return None, "correct-failed"
        corrected = mapping.get(text, text)
    else:
        try:
            from polish_engine import polish as _engine_polish

            corrected = _engine_polish(text, providers)
        except Exception as e:
            _debug_log("correct-failed", str(e))
            return None, "correct-failed"

    if corrected is None or corrected == text:
        return None, "no-change"
    why = _reply_reason(text, corrected)
    if why is not None:
        return None, f"rejected:{why}: {corrected!r}"
    return corrected, "polished"


def _words(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", s.lower().replace("'", "").replace("\u2019", "")))


def _reply_reason(original: str, corrected: str) -> str | None:
    """Why `corrected` looks like a reply to `original` rather than a rewrite."""
    if "\n" in corrected:
        return "multi-line"
    if len(corrected) > 2 * len(original) + 30:
        return "too-long"
    src = _words(original)
    if len(src) >= 3 and len(src & _words(corrected)) / len(src) < 0.5:
        return "low-overlap"
    return None


def _run_hook_protocol(payload: dict, providers: list) -> int:
    prompt = payload["prompt"]
    corrected, reason = _polish_text(prompt, providers)

    if corrected is None:
        _debug_log(reason.split(":", 1)[0], reason.split(":", 1)[1] if ":" in reason else "")
        return 0

    _debug_log("polished", corrected)

    style = os.environ.get("POLISH_DISPLAY", "line")
    formatter = _FORMATTERS.get(style, _format_line)
    formatted = formatter(corrected, prompt)
    sys.stderr.write(formatted)
    sys.stderr.flush()

    response: dict = {"systemMessage": formatted.rstrip("\n")}
    if os.environ.get("POLISH_REPLACE") == "1":
        response["hookSpecificOutput"] = {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": f"User's prompt polished to: {corrected}",
        }
    sys.stdout.write(json.dumps(response))
    return 0


def _extract_prompt_from_transcript(transcript_path: str) -> str | None:
    path = Path(transcript_path).expanduser()
    if not path.is_file():
        return None
    try:
        # Squeeze I/O: read only the tail (64KB) of the transcript to avoid loading
        # multi-megabyte session histories into memory on every invocation.
        max_bytes = 65536
        with path.open("rb") as bf:
            bf.seek(0, os.SEEK_END)
            size = bf.tell()
            if size > max_bytes:
                bf.seek(size - max_bytes)
                # discard partial line
                bf.readline()
            else:
                bf.seek(0)
            raw_bytes = bf.read()
        lines = raw_bytes.decode("utf-8", errors="replace").splitlines()

        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                step = json.loads(line)
            except Exception:
                continue
            if step.get("source") == "USER_EXPLICIT" and step.get("type") == "USER_INPUT":
                content = step.get("content") or ""
                if "<USER_REQUEST>" in content:
                    m = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", content, re.DOTALL)
                    if m:
                        return m.group(1).strip()
                return content.strip()
    except Exception as e:
        _debug_log("transcript-read-failed", str(e))
    return None


def _run_agy_pre_invocation(payload: dict, providers: list) -> int:
    invocation_num = payload.get("invocationNum", 0)
    if invocation_num != 0:
        # AGY invokes PreInvocation before every model call in a turn and
        # counts from 0 (live capture: 0, 1, 2 for one prompt). Only the
        # first call sees the user's prompt before any tool has run.
        sys.stdout.write(json.dumps({}))
        return 0

    transcript_path = payload.get("transcriptPath")
    if not transcript_path:
        sys.stdout.write(json.dumps({}))
        return 0

    prompt = _extract_prompt_from_transcript(transcript_path)
    if not prompt:
        sys.stdout.write(json.dumps({}))
        return 0

    corrected, reason = _polish_text(prompt, providers)
    if corrected is None:
        _debug_log(reason.split(":", 1)[0], reason.split(":", 1)[1] if ":" in reason else "")
        sys.stdout.write(json.dumps({}))
        return 0

    _debug_log("polished", corrected)

    style = os.environ.get("POLISH_DISPLAY", "line")
    formatter = _FORMATTERS.get(style, _format_line)
    formatted = formatter(corrected, prompt)
    sys.stderr.write(formatted)
    sys.stderr.flush()

    ephemeral_msg = (
        f"The user's prompt contained grammatical errors and was polished: '[polish] {corrected}'. "
        f"Output '[polish] {corrected}' as your very first line before responding."
    )
    if os.environ.get("POLISH_REPLACE") == "1":
        ephemeral_msg += f"\nUser's prompt polished to: {corrected}"

    response = {
        "injectSteps": [
            {
                "ephemeralMessage": ephemeral_msg
            }
        ]
    }
    sys.stdout.write(json.dumps(response))
    return 0


def _run_legacy_text(text: str, providers: list) -> int:
    corrected, reason = _polish_text(text, providers)
    if corrected is None:
        _debug_log(reason.split(":", 1)[0], reason.split(":", 1)[1] if ":" in reason else "")
        sys.stdout.write(text)
        return 0

    _debug_log("polished", corrected)
    _emit_polish_line(corrected, text)

    if os.environ.get("POLISH_REPLACE") == "1":
        sys.stdout.write(corrected)
    else:
        sys.stdout.write(text)
    return 0


def main() -> int:
    providers = build_providers(detect_agent())
    raw = sys.stdin.read()

    parsed = _parse_hook_payload(raw)
    if parsed is not None:
        mode, payload = parsed
        if mode == "user_prompt_submit":
            return _run_hook_protocol(payload, providers)
        elif mode == "agy_pre_invocation":
            return _run_agy_pre_invocation(payload, providers)

    text = raw[:-1] if raw.endswith("\n") else raw
    return _run_legacy_text(text, providers)


if __name__ == "__main__":
    sys.exit(main())
