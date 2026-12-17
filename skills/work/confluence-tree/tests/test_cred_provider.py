#!/usr/bin/env python3
"""Unit tests for cred_provider — Confluence credential provider hierarchy."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

LIB = Path(__file__).resolve().parents[1] / "lib"
sys.path.insert(0, str(LIB))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("CONFLUENCE_PASS", raising=False)


# ---------------------------------------------------------------------------
# ConfluenceEnvProvider
# ---------------------------------------------------------------------------


def test_env_provider_reads_env_var(monkeypatch):
    monkeypatch.setenv("CONFLUENCE_PASS", "secret123")
    import cred_provider

    assert cred_provider.ConfluenceEnvProvider().credential() == "secret123"


def test_env_provider_returns_none_when_unset():
    import cred_provider

    assert cred_provider.ConfluenceEnvProvider().credential() is None


def test_env_provider_returns_none_for_empty_string(monkeypatch):
    monkeypatch.setenv("CONFLUENCE_PASS", "")
    import cred_provider

    assert cred_provider.ConfluenceEnvProvider().credential() is None


# ---------------------------------------------------------------------------
# ConfluenceConfigKeychainProvider — shared credential store (file backend here)
# ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_CRED_BACKENDS", "file")
    return tmp_path / "credentials.json"


def test_keychain_provider_reads_the_primary_namespace(store):
    import cred_provider

    store.write_text(json.dumps({"common.agents:confluence-https---example-com:testuser": "kc-pass"}))
    p = cred_provider.ConfluenceConfigKeychainProvider("https://example.com", "testuser")
    assert p.credential() == "kc-pass"


def test_keychain_provider_still_reads_the_legacy_namespace(store):
    import cred_provider

    store.write_text(json.dumps({"agent-skills-setup:confluence-https---example-com:testuser": "old-pass"}))
    p = cred_provider.ConfluenceConfigKeychainProvider("https://example.com", "testuser")
    assert p.credential() == "old-pass"


def test_keychain_provider_returns_none_when_file_missing(store):
    import cred_provider

    p = cred_provider.ConfluenceConfigKeychainProvider("https://example.com", "user")
    assert p.credential() is None


def test_keychain_provider_returns_none_when_key_missing(store):
    import cred_provider

    store.write_text(json.dumps({"unrelated:user": "other"}))
    p = cred_provider.ConfluenceConfigKeychainProvider("https://example.com", "user")
    assert p.credential() is None


def test_keychain_provider_returns_none_when_the_store_is_unreadable(store):
    import cred_provider

    store.write_text("{not json")
    p = cred_provider.ConfluenceConfigKeychainProvider("https://example.com", "user")
    assert p.credential() is None


# ---------------------------------------------------------------------------
# resolve_credential cascade
# ---------------------------------------------------------------------------


def test_resolve_credential_uses_env_first(monkeypatch, store):
    monkeypatch.setenv("CONFLUENCE_PASS", "env-pass")
    import cred_provider

    assert cred_provider.resolve_credential("https://example.com", "user") == "env-pass"


def test_resolve_credential_falls_through_to_the_store(monkeypatch, store):
    import cred_provider

    monkeypatch.delenv("CONFLUENCE_PASS", raising=False)
    store.write_text(json.dumps({"common.agents:confluence-https---example-com:user": "kc-pass"}))
    assert cred_provider.resolve_credential("https://example.com", "user") == "kc-pass"


def test_resolve_credential_returns_none_when_all_fail(monkeypatch, store):
    import cred_provider

    monkeypatch.delenv("CONFLUENCE_PASS", raising=False)
    assert cred_provider.resolve_credential("https://example.com", "user") is None



def test_slugify_url():
    import cred_provider

    # BSD sed's `s/-\+/-/g` doesn't collapse (no GNU-style \+ support), so
    # bash-stored keychain keys keep triple dashes for "://". Must match.
    assert cred_provider._slugify_url("https://example.com") == "https---example-com"


def test_service_slug():
    import cred_provider

    slug = cred_provider._service_slug("confluence", "https://example.com")
    assert slug == "confluence-https---example-com"


def test_bare_host_gets_https_prefix():
    import cred_provider

    p = cred_provider.ConfluenceConfigKeychainProvider("example.com", "user")
    assert "https---example-com" in p._slug
