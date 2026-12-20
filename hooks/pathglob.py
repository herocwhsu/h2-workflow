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


def prefix_match(pats: list, parts: list, depth: int) -> bool:
    """True when the pattern matches parts[:k] whole, for some 1 <= k <= depth. `**` spans zero or more
    segments (one or more when last). One forward table for every k: linear in the path depth."""
    np_ = len(pats)
    prev = [True] + [False] * depth  # pats[:0] matches parts[:0] only
    for i in range(1, np_ + 1):
        pat = pats[i - 1]
        cur = [False] * (depth + 1)
        for j in range(depth + 1):
            if pat == "**":
                if i < np_:
                    cur[j] = prev[j] or (j > 0 and cur[j - 1])
                else:
                    cur[j] = j > 0 and (prev[j - 1] or cur[j - 1])
            else:
                cur[j] = j > 0 and prev[j - 1] and segment_match(pat, parts[j - 1])
        prev = cur
    return any(prev[1:])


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
            if prefix_match(segs, parts, depth):
                return True
        elif any(segment_match(segs[0], part) for part in parts[:depth]):
            return True
    return False
