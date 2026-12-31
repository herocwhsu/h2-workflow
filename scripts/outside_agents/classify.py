from __future__ import annotations

import re

import limits as qlimits

from .common import _now

AUTH_RE = re.compile(r"not logged in|\b401\b|unauthorized|/login", re.I)
RATE_RE = re.compile(r"usage limit|quota|limit reached", re.I)
TOOL_DENIAL_RE = re.compile(
    r"tool required.*permission|auto-denied|cannot prompt for|requires approval|approval required|tool refused|this non-interactive run does not allow this call",
    re.I,
)
# On rc 0 a real answer can mention "quota" or "401", so only a short output that
# is itself a known status message counts; keywords elsewhere in it never do.
RC0_AUTH_RE = re.compile(r"^(not logged in(\W+please run /login)?|please run /login)\W*$", re.I)
RC0_RATE_RE = re.compile(
    r"^(you've hit your usage limit|usage limit reached|monthly quota exceeded|quota exceeded)"
    r"(\W*$|\W+(resets|try again|retry)\b)",
    re.I,
)
SHORT = 80


REASON_MAX = 200


# A status number only counts right after a status word, and only for codes a client really sees; a bare
# 3-digit number is as likely to be a port, a line number or part of a key.
_REASON_STATUS = re.compile(
    r"\b(?:http|status(?: code)?|error|code|returned|response)\b[^0-9A-Za-z]{0,12}"
    r"(400|401|403|404|408|409|413|422|429|500|502|503|504)(?![0-9A-Za-z])",
    re.I,
)
# Only failures that reach error_reason: classify() already turns quota, usage-limit and login messages
# into rate_limit or auth, and those results carry no reason.
_REASON_PHRASES = (
    (
        "tool refused",
        re.compile(
            r"auto-denied|cannot prompt for|tool required.*permission|this non-interactive run does not allow this call",
            re.I,
        ),
    ),
    ("too many requests", re.compile(r"too ?many ?requests", re.I)),
    ("rate limit", re.compile(r"rate[-_ ]?limit", re.I)),
    ("request too large", re.compile(r"request (?:is )?too large|payload too large", re.I)),
    ("context too long", re.compile(r"context[-_ ](?:length|limit|window)|maximum context", re.I)),
    ("payment required", re.compile(r"payment required|billing", re.I)),
    ("insufficient credits", re.compile(r"insufficient (?:credit|fund|balance)", re.I)),
    ("invalid api key", re.compile(r"invalid (?:api[- ]?)?(?:key|token)|incorrect api key", re.I)),
    ("forbidden", re.compile(r"\bforbidden\b", re.I)),
    ("server error", re.compile(r"internal server error|bad gateway|gateway time-?out", re.I)),
    ("overloaded", re.compile(r"\boverloaded\b|service unavailable", re.I)),
    ("connection reset", re.compile(r"connection reset|econnreset|socket hang up", re.I)),
    ("connection refused", re.compile(r"connection refused|econnrefused", re.I)),
    (
        "host not found",
        re.compile(r"\benotfound\b|name or service not known|could not resolve host", re.I),
    ),
    ("certificate", re.compile(r"certificate verify|self[- ]signed certificate|cert_", re.I)),
    ("timed out", re.compile(r"\btimed[ -]out\b|\betimedout\b|\bdeadline exceeded\b", re.I)),
)
_REASON_SCAN = 40_000


def error_reason(out: str) -> str:
    """What kind of failure an agent reported, for the attempt log. Never any of its text.

    The result is built only from a fixed vocabulary (known phrases), status numbers matched by a strict
    pattern, and the output size, so nothing the agent printed (paths, keys, headers, user text) can reach
    the log. Anything outside the vocabulary shows up as "unrecognized" plus a length. The start and the
    end of the output are scanned: a traceback or the final error line is usually at the end.
    """
    stripped = out.strip()
    if not stripped:
        return ""
    text = (
        stripped
        if len(stripped) <= 2 * _REASON_SCAN
        else stripped[:_REASON_SCAN] + "\n" + stripped[-_REASON_SCAN:]
    )
    found: list[str] = []
    codes: list[str] = []
    for m in _REASON_STATUS.finditer(text):
        if m.group(1) not in codes:
            codes.append(m.group(1))
        if len(codes) >= 3:
            break
    found.extend(f"http {c}" for c in codes)
    for label, pat in _REASON_PHRASES:
        if pat.search(text):
            found.append(label)
    if not found:
        return f"unrecognized, {len(out)} chars"
    return "; ".join(found)[:REASON_MAX]


EVALUATOR_RUBRIC = """## Evaluator Rubric (Score each dimension 1-5):
1. Rule Conformance (1-5): Adherence to Karpathy's 12 rules, repo invariants, and subagent concurrency caps (<= 3).
2. Surgical Precision (1-5): Minimal necessary diff without refactoring adjacent code.
3. Test Verifiability (1-5): Automated tests verify business intent, not just trivial mocks.
4. Evidence Grounding (1-5): Verifiable proof in state layer (feature_list.json, PROGRESS.md) citing exact file:line anchors and command outputs.

Required Evaluation Output:
- Dimension Scores (1-5 for each dimension with concise rationale)
- Identified Risks / Blind Spots / Regressions (cite specific file:line paths)
- Concrete Failure Scenarios (inputs or conditions where the solution fails; required for REJECT or CONDITIONAL)
- Final Verdict: PASS, CONDITIONAL, or REJECT"""


def apply_rubric(prompt: str) -> str:
    """Append multidimensional evaluator rubric instructions to a review prompt."""
    return f"{prompt.rstrip()}\n\n{EVALUATOR_RUBRIC}"


def classify(rc: int, output: str) -> str:
    text = output.strip()
    if rc == 0 and text:
        if len(text) <= SHORT:
            if RC0_RATE_RE.match(text):
                return "rate_limit"
            if RC0_AUTH_RE.match(text):
                return "auth"
        return "ok"
    if RATE_RE.search(text) or qlimits.parse_limit(text, _now()):
        return "rate_limit"
    if AUTH_RE.search(text):
        return "auth"
    return "error"


def _classify_output(
    rc: int, stdout: str, stderr: str, *, inspect_rc0_stderr: bool = False
) -> tuple[str, str]:
    stdout, stderr = stdout or "", stderr or ""
    if rc == 0 and stderr.strip():
        # A headless agy exits 0 and names a refused tool, or a used-up quota, on stderr.
        err = ESC_RE.sub("", stderr).strip()
        if not stdout.strip():
            return ("rate_limit" if qlimits.parse_limit(err, _now()) else "error"), err
        if inspect_rc0_stderr:
            if qlimits.parse_limit(err, _now()):
                return "rate_limit", f"{ESC_RE.sub('', stdout).strip()}\n{err}"
            if TOOL_DENIAL_RE.search(err):
                return "error", f"{ESC_RE.sub('', stdout).strip()}\n{err}"
    out = ESC_RE.sub("", stdout + (stderr if rc else "")).strip()
    return classify(rc, out), out


def classify_result(
    rc: int, stdout: str, stderr: str, *, inspect_rc0_stderr: bool = False
) -> str:
    return _classify_output(rc, stdout, stderr, inspect_rc0_stderr=inspect_rc0_stderr)[0]


ESC_RE = re.compile(r"\x1b\][^\x07]*\x07|\x1b\[[0-9;?]*[A-Za-z]")
