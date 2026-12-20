"""Repo-relative path globs for the hooks, gitignore-style and in the subset where semgrep's
--include/--exclude agree: `*`, `?`, `**` as a whole segment, a trailing `/`."""
import sys

MAX_PATTERNS = 50
MAX_PATTERN_LEN = 200


def validate(pats: list, key: str) -> list:
    """Raises ValueError on anything outside the subset, rather than matching a different set elsewhere."""
    if not isinstance(pats, list) or not all(isinstance(v, str) and v.strip() for v in pats):
        raise ValueError(f"{key} must be a list of non-empty strings")
    pats = [v.strip() for v in pats]
    if len(pats) > MAX_PATTERNS:
        raise ValueError(f"{key} has more than {MAX_PATTERNS} patterns")
    for pat in pats:
        body = pat.rstrip("/")
        segments = body.split("/")
        if (
            len(pat) > MAX_PATTERN_LEN
            or not body
            or pat.startswith(("/", "-", "!", "#", "./"))
            or any(ord(c) < 0x20 or ord(c) == 0x7F or c in "[]{}\\" for c in pat)
            or ".." in segments
            or "" in segments
            or any("**" in seg and seg != "**" for seg in segments)
        ):
            raise ValueError(f"invalid {key} pattern {pat!r} (want a repo-relative glob: *, ?, ** as a whole segment)")
    return pats


def segment_match(pat: str, name: str) -> bool:
    """`*` and `?` within one path segment; greedy with one backtrack point, so no blowup."""
    p = n = 0
    star, mark = -1, 0
    while n < len(name):
        if p < len(pat) and pat[p] in ("?", name[n]):
            p, n = p + 1, n + 1
        elif p < len(pat) and pat[p] == "*":
            star, mark, p = p, n, p + 1
        elif star >= 0:
            mark += 1
            p, n = star + 1, mark
        else:
            return False
    while p < len(pat) and pat[p] == "*":
        p += 1
    return p == len(pat)


def segments_match(pats: list, parts: list) -> bool:
    """`**` spans zero or more segments (one or more when last); a table, not backtracking."""
    np_, ns = len(pats), len(parts)
    ok = [[False] * (ns + 1) for _ in range(np_ + 1)]
    ok[np_][ns] = True
    for i in range(np_ - 1, -1, -1):
        for j in range(ns, -1, -1):
            if pats[i] == "**":
                ok[i][j] = (j < ns and (ok[i][j + 1] or ok[i + 1][j + 1])) if i == np_ - 1 else (
                    ok[i + 1][j] or (j < ns and ok[i][j + 1]))
            else:
                ok[i][j] = j < ns and ok[i + 1][j + 1] and segment_match(pats[i], parts[j])
    return ok[0][0]


def compile_pattern(pat: str) -> tuple[list, bool, bool]:
    """(segments, anchored, directory-only). gitignore-style: no `/` inside matches at any depth."""
    body = pat.rstrip("/")
    segs: list = []
    for seg in body.split("/"):
        if not (seg == "**" and segs and segs[-1] == "**"):
            segs.append(seg)
    dir_only = pat.endswith("/")
    if dir_only and len(segs) > 1 and segs[-1] == "**":
        segs.pop()  # `src/**/` names src and every directory below it, as `src/` does
    return segs, "/" in body, dir_only


def matches(rel: str, compiled: list[tuple[list, bool, bool]]) -> bool:
    """A pattern matching a parent directory covers everything below it; `x/` matches directories only."""
    parts = rel.split("/")
    for segs, anchored, dir_only in compiled:
        depth = len(parts) - 1 if dir_only else len(parts)
        if anchored:
            if any(segments_match(segs, parts[:k]) for k in range(1, depth + 1)):
                return True
        elif any(segment_match(segs[0], part) for part in parts[:depth]):
            return True
    return False
