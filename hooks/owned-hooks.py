#!/usr/bin/env python3
"""Print the hook scripts a repo's own agent config runs on one event.

Usage: owned-hooks.py <EventKey> <config.json>...
Only commands under the event's key count, so a deny rule or a hook on another
event does not claim ownership. Unreadable or invalid files are skipped.
"""

import json
import re
import sys

SCRIPT_RE = re.compile(r"""(?:^|[\s/"'])([A-Za-z0-9_.-]+\.sh)(?=$|[\s"';&|)])""")


def commands_under(node, out):
    if isinstance(node, dict):
        if isinstance(node.get("command"), str):
            out.append(node["command"])
        for v in node.values():
            commands_under(v, out)
    elif isinstance(node, list):
        for v in node:
            commands_under(v, out)


def find_event(node, event, out):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == event:
                commands_under(v, out)
            else:
                find_event(v, event, out)
    elif isinstance(node, list):
        for v in node:
            find_event(v, event, out)


def main(argv):
    if not argv:
        return 0
    event, files = argv[0], argv[1:]
    cmds = []
    for f in files:
        try:
            with open(f, encoding="utf-8") as fh:
                find_event(json.load(fh), event, cmds)
        except (OSError, ValueError):
            continue
    names = sorted({m.group(1) for c in cmds for m in SCRIPT_RE.finditer(c)})
    print("\n".join(names))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
