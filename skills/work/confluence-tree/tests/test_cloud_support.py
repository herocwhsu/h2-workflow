#!/usr/bin/env python3
"""Unit tests for Atlassian Confluence Cloud host detection, base_url, and auth_header."""

import base64
import pathlib
import sys
import unittest

LIB_DIR = pathlib.Path(__file__).resolve().parent.parent / "lib"
sys.path.insert(0, str(LIB_DIR))

import push  # noqa: E402


class TestCloudSupport(unittest.TestCase):
    def test_is_cloud_host(self):
        self.assertTrue(push.is_cloud_host("example-org.atlassian.net"))
        self.assertTrue(push.is_cloud_host("https://example-org.atlassian.net/wiki"))
        self.assertFalse(push.is_cloud_host("confluence.example.com"))
        self.assertFalse(push.is_cloud_host("http://127.0.0.1:8080"))
        self.assertFalse(push.is_cloud_host(""))

    def test_base_url_appends_wiki_for_cloud_only(self):
        self.assertEqual(push.base_url("example-org.atlassian.net"), "https://example-org.atlassian.net/wiki")
        self.assertEqual(push.base_url("https://example-org.atlassian.net/"), "https://example-org.atlassian.net/wiki")
        self.assertEqual(push.base_url("https://example-org.atlassian.net/wiki"), "https://example-org.atlassian.net/wiki")
        self.assertEqual(push.base_url("https://example-org.atlassian.net/wiki/"), "https://example-org.atlassian.net/wiki")
        self.assertEqual(push.base_url("confluence.example.com"), "https://confluence.example.com")
        self.assertEqual(push.base_url("http://127.0.0.1:9999"), "http://127.0.0.1:9999")

    def test_auth_header_uses_basic_for_cloud_api_tokens_and_bearer_for_server_pats(self):
        cloud_token = "ATATT3xFfGF0_very_long_atlassian_cloud_api_token_123456"
        hdr = push.auth_header("alice@example.com", cloud_token, "example-org.atlassian.net")
        expected = "Basic " + base64.b64encode(f"alice@example.com:{cloud_token}".encode()).decode()
        self.assertEqual(hdr, expected)

        # Same long token format on self-hosted Server/DC uses Bearer PAT
        srv_hdr = push.auth_header("alice", cloud_token, "confluence.example.com")
        self.assertEqual(srv_hdr, f"Bearer {cloud_token}")


if __name__ == "__main__":
    unittest.main()
