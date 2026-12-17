#!/usr/bin/env python3
"""Confluence credential provider hierarchy.

CredentialProvider subclasses resolve a Confluence password/PAT from
different sources. resolve_credential() tries each in order, returning
the first non-None result.

Mirrors the AuthProvider pattern in polish_engine.py.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path


def _load_credstore():
    """Import credstore from the pi-workflow checkout this skill lives in."""
    for parent in Path(__file__).resolve().parents:
        cand = parent / "scripts" / "credentials"
        if (cand / "credstore.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            import credstore

            return credstore
    return None


def _slugify_url(url: str) -> str:
    """Convert a URL to a keychain-safe slug. Mirrors lib/lib.sh:slugify_url.

    Do NOT collapse consecutive dashes. BSD sed (macOS, used by bash's
    slugify_url) does not support `\\+` as "one or more" the way GNU sed
    does, so `sed 's/-\\+/-/g'` is a silent no-op on macOS — bash keeps
    producing triple-dash keys (e.g. `https---host-com`). Collapsing here
    diverges from what's actually stored in the keychain and breaks lookup.
    """
    return re.sub(r"[^a-zA-Z0-9]", "-", url)


def _service_slug(prefix: str, url: str) -> str:
    """Compose a service-prefixed slug. Mirrors lib/lib.sh:service_slug."""
    return f"{prefix}-{_slugify_url(url)}"


class ConfluenceCredentialProvider:
    """Base class. Subclasses define name and credential()."""

    name: str

    def credential(self) -> str | None:
        raise NotImplementedError


class ConfluenceEnvProvider(ConfluenceCredentialProvider):
    """Read CONFLUENCE_PASS from the environment (backward-compatible).

    Stateless: ignores host and user. If multiple Confluence instances are
    configured in the same process, the env var wins regardless of which
    host resolve_credential() was called with — set CONFLUENCE_PASS
    explicitly to the correct value in that case.
    """

    name = "env"

    def credential(self) -> str | None:
        return os.environ.get("CONFLUENCE_PASS") or None


class ConfluenceConfigKeychainProvider(ConfluenceCredentialProvider):
    """Read password/PAT from the shared credential store (keychain, secret-tool or credentials.json).

    Replicates the bash workflow in the confluence SKILL.md:
        SLUG=$(service_slug confluence "https://$CONFLUENCE_HOST")
        _PASS=$(require_secret "$SLUG" "$CONFLUENCE_USER")
    """

    name = "keychain"

    def __init__(self, host: str, user: str) -> None:
        base_url = host if host.startswith(("http://", "https://")) else f"https://{host}"
        self._slug = _service_slug("confluence", base_url)
        self._user = user

    def credential(self) -> str | None:
        store = _load_credstore()
        if store is None:
            return None
        try:
            return store.get(self._slug, self._user)
        except store.CredError:
            return None


def resolve_credential(host: str, user: str) -> str | None:
    """Try providers in priority order; return first non-None credential."""
    for p in [ConfluenceEnvProvider(), ConfluenceConfigKeychainProvider(host, user)]:
        cred = p.credential()
        if cred is not None:
            return cred
    return None
