"""Credential store shared by every pi-workflow script.

Items live under one neutral namespace, not under the name of any repo, so renaming or
replacing a repo never forces a credential migration again. Reads fall back to the legacy
namespaces only on "not found"; writes go to the primary namespace only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

NAMESPACE = "common.agents"
LEGACY_NAMESPACES = ("agent-skills-setup",)
_TIMEOUT_S = 15


class CredError(Exception):
    """A backend failed in a way that is not "item not found" (locked, denied, broken)."""


def service(slug: str, namespace: str = NAMESPACE) -> str:
    return f"{namespace}:{slug}"


def _agent_dir() -> Path:
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")


def _run(cmd: list[str], stdin: Optional[str] = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CredError(f"{cmd[0]}: {exc}") from exc


class Keychain:
    name = "keychain"

    @staticmethod
    def available() -> bool:
        return shutil.which("security") is not None

    def read(self, svc: str, account: str) -> Optional[str]:
        r = _run(["security", "find-generic-password", "-s", svc, "-a", account, "-w"])
        if r.returncode == 44:
            return None
        if r.returncode != 0:
            raise CredError(f"security exited {r.returncode} reading {svc}")
        return r.stdout.rstrip("\n")

    def write(self, svc: str, account: str, secret: str) -> None:
        quoted = secret.replace("\\", "\\\\").replace('"', '\\"')
        line = f'add-generic-password -U -s "{svc}" -a "{account}" -w "{quoted}"\n'
        if _run(["security", "-i"], stdin=line).returncode != 0:
            raise CredError(f"security could not store {svc}")

    def delete(self, svc: str, account: str) -> bool:
        return _run(["security", "delete-generic-password", "-s", svc, "-a", account]).returncode == 0

    def entries(self) -> list[tuple[str, str]]:
        r = _run(["security", "dump-keychain"])
        out = []
        for block in r.stdout.split("keychain:"):
            svce = re.search(r'"svce"<blob>="([^"]+)"', block)
            acct = re.search(r'"acct"<blob>="([^"]*)"', block)
            if svce:
                out.append((svce.group(1), acct.group(1) if acct else ""))
        return out


class SecretTool:
    name = "secret-tool"

    @staticmethod
    def available() -> bool:
        return shutil.which("secret-tool") is not None

    def read(self, svc: str, account: str) -> Optional[str]:
        r = _run(["secret-tool", "lookup", "service", svc, "username", account])
        if r.returncode == 0 and r.stdout:
            return r.stdout.rstrip("\n")
        if r.returncode in (0, 1) and not r.stderr.strip():
            return None
        raise CredError(f"secret-tool exited {r.returncode} reading {svc}")

    def write(self, svc: str, account: str, secret: str) -> None:
        r = _run(["secret-tool", "store", f"--label={svc}", "service", svc, "username", account], stdin=secret)
        if r.returncode != 0:
            raise CredError(f"secret-tool could not store {svc}")

    def delete(self, svc: str, account: str) -> bool:
        return _run(["secret-tool", "clear", "service", svc, "username", account]).returncode == 0

    def entries(self) -> list[tuple[str, str]]:
        return []


class FileStore:
    name = "file"

    @staticmethod
    def available() -> bool:
        return True

    @staticmethod
    def path() -> Path:
        return _agent_dir() / "credentials.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self.path().read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise CredError(f"{self.path()}: {exc}") from exc
        if not isinstance(data, dict):
            raise CredError(f"{self.path()} is not a JSON object")
        return data

    def _save(self, data: dict) -> None:
        p = self.path()
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".credentials.", suffix=".tmp", dir=p.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def read(self, svc: str, account: str) -> Optional[str]:
        val = self._load().get(f"{svc}:{account}")
        return val if isinstance(val, str) and val else None

    def write(self, svc: str, account: str, secret: str) -> None:
        data = self._load()
        data[f"{svc}:{account}"] = secret
        self._save(data)

    def delete(self, svc: str, account: str) -> bool:
        data = self._load()
        if data.pop(f"{svc}:{account}", None) is None:
            return False
        self._save(data)
        return True

    def entries(self) -> list[tuple[str, str]]:
        out = []
        for key in self._load():
            svc, _, account = key.rpartition(":")
            out.append((svc, account))
        return out


_ALL = {"keychain": Keychain, "secret-tool": SecretTool, "file": FileStore}


def backends() -> list:
    """Backends to try, in order. AGENT_CRED_BACKENDS (comma list) overrides detection."""
    forced = os.environ.get("AGENT_CRED_BACKENDS")
    names = [n.strip() for n in forced.split(",") if n.strip()] if forced else list(_ALL)
    return [_ALL[n]() for n in names if n in _ALL and _ALL[n].available()]


def get(slug: str, account: str) -> Optional[str]:
    for ns in (NAMESPACE, *LEGACY_NAMESPACES):
        for backend in backends():
            val = backend.read(service(slug, ns), account)
            if val:
                return val
    return None


def put(slug: str, account: str, secret: str) -> str:
    """Store under the primary namespace in the first available backend; returns its name."""
    backend = backends()[0]
    backend.write(service(slug), account, secret)
    return backend.name


def delete(slug: str, account: str) -> bool:
    """Remove the item from every namespace and backend, so a legacy copy cannot resurface."""
    removed = False
    for ns in (NAMESPACE, *LEGACY_NAMESPACES):
        for backend in backends():
            removed = backend.delete(service(slug, ns), account) or removed
    return removed


def entries() -> list[tuple[str, str]]:
    """(service, account) pairs for every namespace. Secrets are never read."""
    prefixes = tuple(f"{ns}:" for ns in (NAMESPACE, *LEGACY_NAMESPACES))
    out = []
    for backend in backends():
        out += [(s, a) for s, a in backend.entries() if s.startswith(prefixes)]
    return sorted(set(out))


def migrate(apply: bool, include_keychain: bool) -> dict:
    """Copy legacy items to the primary namespace. Never overwrites a primary item or deletes a legacy one."""
    report = {"copied": [], "pending": [], "skipped": [], "errors": []}
    for backend in backends():
        if backend.name == "keychain" and not include_keychain:
            report["pending"] += [f"{s} [{a}]" for s, a in backend.entries() if _legacy_slug(s)]
            continue
        for svc, account in backend.entries():
            slug = _legacy_slug(svc)
            if slug is None:
                continue
            label = f"{svc} [{account}]"
            try:
                if backend.read(service(slug), account):
                    report["skipped"].append(label)
                    continue
                if not apply:
                    report["pending"].append(label)
                    continue
                secret = backend.read(svc, account)
                if not secret:
                    report["errors"].append(f"{label}: empty")
                    continue
                backend.write(service(slug), account, secret)
                report["copied"].append(label)
            except CredError as exc:
                report["errors"].append(f"{label}: {exc}")
    return report


def _legacy_slug(svc: str) -> Optional[str]:
    for ns in LEGACY_NAMESPACES:
        if svc.startswith(f"{ns}:"):
            return svc[len(ns) + 1:]
    return None
