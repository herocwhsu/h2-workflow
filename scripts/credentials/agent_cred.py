"""agent-cred: the one place credentials are looked up, stored and migrated.

  agent-cred get <slug> <account>       print the secret (exit 1 when not found)
  agent-cred put <slug> <account>       read the secret from stdin
  agent-cred delete <slug> <account>    remove it from every namespace and backend
  agent-cred list                       service names and accounts, never secrets
  agent-cred migrate [--apply] [--include-keychain] [--item SLUG:ACCOUNT]
                                        copy legacy-namespace items to the primary namespace
"""

from __future__ import annotations

import argparse
import sys
from typing import Optional

import credstore


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="agent-cred", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("get", "put", "delete"):
        s = sub.add_parser(name)
        s.add_argument("slug")
        s.add_argument("account")
    sub.add_parser("list")
    m = sub.add_parser("migrate")
    m.add_argument("--apply", action="store_true")
    m.add_argument("--include-keychain", action="store_true")
    m.add_argument("--item", action="append", default=[], metavar="SLUG:ACCOUNT",
                   help="also migrate this item (for libsecret, which cannot be listed); repeatable")
    a = p.parse_args(argv)

    try:
        if a.cmd == "get":
            val = credstore.get(a.slug, a.account)
            if val is None:
                return 1
            sys.stdout.write(val)
            return 0
        if a.cmd == "put":
            secret = sys.stdin.read().rstrip("\n")
            if not secret:
                print("agent-cred: empty secret on stdin", file=sys.stderr)
                return 2
            credstore.put(a.slug, a.account, secret)
            return 0
        if a.cmd == "delete":
            return 0 if credstore.delete(a.slug, a.account) else 1
        if a.cmd == "list":
            for svc, account in credstore.entries():
                print(f"{svc}  [{account or '<no account>'}]")
            return 0
        extra = tuple(tuple(i.split(':', 1)) for i in a.item if ':' in i)
        report = credstore.migrate(a.apply, a.include_keychain, extra)
        for key in ("copied", "pending", "skipped", "errors"):
            for item in report[key]:
                print(f"{key}: {item}")
        if not a.apply and report["pending"]:
            return 10
        return 1 if report["errors"] else 0
    except credstore.CredError as exc:
        print(f"agent-cred: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
