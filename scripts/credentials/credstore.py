"""Credential store shared by every h2-workflow script.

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
_MAX_INLINE_LINE = 3500
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _q(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


class CredError(Exception):
    """A backend failed in a way that is not "item not found" (locked, denied, broken)."""


def service(slug: str, namespace: str = NAMESPACE) -> str:
    return f"{namespace}:{slug}"


def _agent_dir() -> Path:
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")


def _run(cmd: list[str], stdin: Optional[str] = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise CredError(f"{cmd[0]} timed out after {_TIMEOUT_S}s") from None
    except OSError as exc:
        raise CredError(f"{cmd[0]}: {exc.strerror or exc.__class__.__name__}") from None


def _parse_password_line(stderr: str) -> str:
    for line in stderr.splitlines():
        if line.startswith("password: "):
            body = line[len("password: "):]
            if body.startswith("0x"):
                hexpart = body[2:].split(None, 1)[0]
                try:
                    return bytes.fromhex(hexpart).decode("utf-8")
                except (ValueError, UnicodeDecodeError) as exc:
                    raise CredError("security returned a password that is not valid UTF-8") from exc
            if body.startswith('"') and body.endswith('"') and len(body) >= 2:
                return body[1:-1]
            if body == "<NULL>":
                return ""
    raise CredError("security printed no password line")


class Keychain:
    name = "keychain"

    @staticmethod
    def available() -> bool:
        return shutil.which("security") is not None

    def read(self, svc: str, account: str) -> Optional[str]:
        # -g, not -w: -w prints any value holding a newline or non-ASCII byte as bare hex.
        r = _run(["security", "find-generic-password", "-s", svc, "-a", account, "-g"])
        if r.returncode == 44:
            return None
        if r.returncode != 0:
            raise CredError(f"security exited {r.returncode} reading {svc}")
        return _parse_password_line(r.stderr)

    def write(self, svc: str, account: str, secret: str) -> None:
        for what, value in (("service", svc), ("account", account)):
            if _CONTROL.search(value):
                raise CredError(f"control character in keychain {what} name")
        if "\0" in secret:
            raise CredError("keychain secrets cannot contain NUL bytes")
        line = None
        if all(0x20 <= ord(c) < 0x7F for c in secret):
            # A command read from stdin keeps the secret off the process list.
            line = f'add-generic-password -U -s "{_q(svc)}" -a "{_q(account)}" -w "{_q(secret)}"\n'
            if len(line.encode()) > _MAX_INLINE_LINE:
                line = None
        if line is not None:
            r = _run(["security", "-i"], stdin=line)
        else:
            # Newlines, non-ASCII and long lines would be mangled or split into commands by `security -i`.
            r = _run(["security", "add-generic-password", "-U", "-s", svc, "-a", account, "-w", secret])
        if r.returncode != 0:
            raise CredError(f"security could not store {svc}")

    def delete(self, svc: str, account: str) -> bool:
        rc = _run(["security", "delete-generic-password", "-s", svc, "-a", account]).returncode
        if rc == 0:
            return True
        if rc == 44:
            return False
        raise CredError(f"security exited {rc} deleting {svc}")

    def entries(self) -> list[tuple[str, str]]:
        r = _run(["security", "dump-keychain"])
        if r.returncode != 0:
            raise CredError(f"security dump-keychain exited {r.returncode}")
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
        r = _run(["secret-tool", "clear", "service", svc, "username", account])
        if r.returncode == 0:
            return True
        if r.returncode == 1 and not r.stderr.strip():
            return False
        raise CredError(f"secret-tool exited {r.returncode} deleting {svc}")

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
    found = [_ALL[n]() for n in names if n in _ALL and _ALL[n].available()]
    if forced and not found:
        raise CredError(f"AGENT_CRED_BACKENDS={forced!r} selects no available backend")
    return found


def _namespaces() -> tuple[str, ...]:
    return (NAMESPACE, *LEGACY_NAMESPACES)


def get(slug: str, account: str) -> Optional[str]:
    """Primary namespace in every backend, then legacy.

    A backend that fails (locked, no session bus, denied) is not "not found": its primary value is
    unknown, so a legacy value found elsewhere could be stale, and it is not returned. Raises instead.
    """
    errors: list[CredError] = []
    failed: set[str] = set()
    for ns in _namespaces():
        if ns != NAMESPACE and errors:
            break
        for backend in backends():
            if backend.name in failed:
                continue
            try:
                val = backend.read(service(slug, ns), account)
            except CredError as exc:
                errors.append(exc)
                failed.add(backend.name)
                continue
            if val:
                return val
    if errors:
        raise errors[0]
    return None


def put(slug: str, account: str, secret: str) -> str:
    """Store under the primary namespace in the first available backend; returns its name."""
    backend = backends()[0]
    backend.write(service(slug), account, secret)
    return backend.name


def delete(slug: str, account: str) -> bool:
    """Remove the item from every namespace and backend, so a legacy copy cannot resurface.
    Every backend is attempted; a failure is raised afterwards rather than reported as success."""
    removed = False
    errors: list[CredError] = []
    for ns in _namespaces():
        for backend in backends():
            try:
                removed = backend.delete(service(slug, ns), account) or removed
            except CredError as exc:
                errors.append(exc)
    if errors:
        raise errors[0]
    return removed


def entries() -> list[tuple[str, str]]:
    """(service, account) pairs for every namespace. Secrets are never read."""
    prefixes = tuple(f"{ns}:" for ns in _namespaces())
    out = []
    for backend in backends():
        out += [(s, a) for s, a in backend.entries() if s.startswith(prefixes)]
    return sorted(set(out))


def _legacy_slug(svc: str) -> Optional[str]:
    for ns in LEGACY_NAMESPACES:
        if svc.startswith(f"{ns}:"):
            return svc[len(ns) + 1:]
    return None


def _primary_exists(slug: str, account: str) -> bool:
    for backend in backends():
        if backend.read(service(slug), account):
            return True
    return False


def _first_legacy(slug: str, account: str, include_keychain: bool):
    """The legacy value get() would return, with the backend that holds it."""
    for ns in LEGACY_NAMESPACES:
        for backend in backends():
            if backend.name == "keychain" and not include_keychain:
                continue
            val = backend.read(service(slug, ns), account)
            if val:
                return backend, val
    return None


def migrate(apply: bool, include_keychain: bool, extra: tuple = ()) -> dict:
    """Copy legacy items to the primary namespace, one copy per item, into the backend that holds the
    value get() would return. Never overwrites a primary item or deletes a legacy one. `extra` names
    (slug, account) pairs for backends that cannot be enumerated (libsecret)."""
    report = {"copied": [], "pending": [], "skipped": [], "errors": []}
    pairs = set(extra)
    keychain_pairs = set()
    try:
        for backend in backends():
            for svc, account in backend.entries():
                slug = _legacy_slug(svc)
                if slug is not None:
                    pairs.add((slug, account))
                    if backend.name == "keychain":
                        keychain_pairs.add((slug, account))
    except CredError as exc:
        report["errors"].append(str(exc))
        return report

    for slug, account in sorted(pairs):
        label = f"{service(slug, LEGACY_NAMESPACES[0])} [{account}]"
        try:
            if _primary_exists(slug, account):
                report["skipped"].append(label)
                continue
            if (slug, account) in keychain_pairs and not include_keychain:
                report["pending"].append(label)
                continue
            found = _first_legacy(slug, account, include_keychain)
            if found is None:
                continue
            if not apply:
                report["pending"].append(label)
                continue
            backend, secret = found
            backend.write(service(slug), account, secret)
            report["copied"].append(label)
        except CredError as exc:
            report["errors"].append(f"{label}: {exc}")
    return report
