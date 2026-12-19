"""Langfuse config loading, OTLP v4 conversion, and HTTP batch transport."""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

import agentfs

from .common import BATCH_SIZE, HTTP_TIMEOUT_S, _parse_iso

def load_langfuse_config() -> dict[str, str]:
    env_file = agentfs.agent_dir() / "langfuse.env"
    file_vars: dict[str, str] = {}
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            file_vars[k.strip()] = v.strip().strip("\"'")

    host = (
        os.getenv("LANGFUSE_HOST")
        or os.getenv("LANGFUSE_BASE_URL")
        or file_vars.get("LANGFUSE_HOST")
        or file_vars.get("LANGFUSE_BASE_URL")
        or "http://localhost:3000"
    ).strip().rstrip("/")
    pk = (os.getenv("LANGFUSE_PUBLIC_KEY") or file_vars.get("LANGFUSE_PUBLIC_KEY") or "").strip()
    sk = (os.getenv("LANGFUSE_SECRET_KEY") or file_vars.get("LANGFUSE_SECRET_KEY") or "").strip()
    cf_id = (os.getenv("CF_ACCESS_CLIENT_ID") or file_vars.get("CF_ACCESS_CLIENT_ID") or "").strip()
    cf_secret = (os.getenv("CF_ACCESS_CLIENT_SECRET") or file_vars.get("CF_ACCESS_CLIENT_SECRET") or "").strip()
    raw_mode = (os.getenv("LANGFUSE_API_MODE") or file_vars.get("LANGFUSE_API_MODE") or "ingestion").strip().lower()
    api_mode = "otel" if raw_mode in ("otel", "v4") else "ingestion"
    capture = (os.getenv("LANGFUSE_CAPTURE") or file_vars.get("LANGFUSE_CAPTURE") or "sanitized").strip().lower()
    if capture not in ("metadata", "sanitized", "full"):
        capture = "sanitized"
    return {
        "host": host,
        "public_key": pk,
        "secret_key": sk,
        "cf_client_id": cf_id,
        "cf_client_secret": cf_secret,
        "api_mode": api_mode,
        "capture": capture,
    }


def _to_hex_id(raw: Any, length: int) -> str:
    clean = re.sub(r"[^0-9a-f]", "", str(raw or "").lower())
    if len(clean) >= length:
        return clean[:length]
    return (clean + uuid.uuid4().hex)[:length]


def _iso_to_unix_nano(raw: Any) -> str:
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return str(int(dt.timestamp() * 1_000_000_000))
        except ValueError:
            pass
    return str(int(time.time() * 1_000_000_000))


def _otlp_attr(key: str, value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, list):
        return {"key": key, "value": {"arrayValue": {"values": [{"stringValue": str(v)} for v in value]}}}
    s = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return {"key": key, "value": {"stringValue": s}}


def events_to_otlp_payload(events: list[dict[str, Any]], service_name: str = "h2-workflow-cli") -> dict[str, Any] | None:
    trace_meta: dict[str, dict[str, Any]] = {}
    for ev in events:
        if ev.get("type") == "trace-create":
            b = ev.get("body") or {}
            tid = str(b.get("id") or "")
            if tid:
                trace_meta[tid] = {**trace_meta.get(tid, {}), **b}

    spans: list[dict[str, Any]] = []
    for raw_tid, b in trace_meta.items():
        trace_id = _to_hex_id(raw_tid, 32)
        root_span_id = _to_hex_id(raw_tid, 16)
        attrs: list[dict[str, Any]] = []
        for k, v in (
            ("langfuse.observation.type", "span"),
            ("langfuse.trace.name", b.get("name")),
            ("langfuse.session.id", b.get("sessionId")),
            ("langfuse.trace.tags", b.get("tags") if b.get("tags") else None),
            ("langfuse.trace.input", b.get("input")),
            ("langfuse.trace.output", b.get("output")),
        ):
            a = _otlp_attr(k, v)
            if a:
                attrs.append(a)
        for mk, mv in (b.get("metadata") or {}).items():
            a = _otlp_attr(f"langfuse.trace.metadata.{mk}", mv)
            if a:
                attrs.append(a)
        ts_ns = _iso_to_unix_nano(b.get("timestamp"))
        spans.append({
            "traceId": trace_id,
            "spanId": root_span_id,
            "name": str(b.get("name") or "cli:trace"),
            "kind": 1,
            "startTimeUnixNano": ts_ns,
            "endTimeUnixNano": ts_ns,
            "attributes": attrs,
        })

    for ev in events:
        etype = ev.get("type")
        if etype not in ("generation-create", "span-create", "span-update"):
            continue
        b = ev.get("body") or {}
        raw_tid = str(b.get("traceId") or "")
        if not raw_tid:
            continue
        trace_id = _to_hex_id(raw_tid, 32)
        span_id = _to_hex_id(b.get("id") or ev.get("id"), 16)
        parent_raw = b.get("parentObservationId")
        parent_span_id = _to_hex_id(parent_raw, 16) if parent_raw else (_to_hex_id(raw_tid, 16) if raw_tid in trace_meta else None)
        is_gen = etype == "generation-create"
        attrs = []
        for k, v in (
            ("langfuse.observation.type", "generation" if is_gen else "span"),
            ("langfuse.observation.model.name", b.get("model")),
            ("langfuse.observation.level", b.get("level")),
            ("langfuse.observation.input", b.get("input")),
            ("langfuse.observation.output", b.get("output")),
        ):
            a = _otlp_attr(k, v)
            if a:
                attrs.append(a)
        usage_details = b.get("usageDetails")
        usage = b.get("usage")
        if isinstance(usage_details, dict) and usage_details:
            a = _otlp_attr("langfuse.observation.usage_details", json.dumps(usage_details))
            if a:
                attrs.append(a)
        elif isinstance(usage, dict):
            u_clean = {k: usage[k] for k in ("input", "output") if isinstance(usage.get(k), int)}
            if u_clean:
                a = _otlp_attr("langfuse.observation.usage_details", json.dumps(u_clean))
                if a:
                    attrs.append(a)
        if isinstance(usage, dict) and isinstance(usage.get("totalCost"), (int, float)):
            a = _otlp_attr("langfuse.observation.cost_details", json.dumps({"total": usage["totalCost"]}))
            if a:
                attrs.append(a)
        for mk, mv in (b.get("metadata") or {}).items():
            a = _otlp_attr(f"langfuse.observation.metadata.{mk}", mv)
            if a:
                attrs.append(a)
        start_ns = _iso_to_unix_nano(b.get("startTime") or ev.get("timestamp"))
        end_ns = _iso_to_unix_nano(b.get("endTime") or b.get("startTime") or ev.get("timestamp"))
        span_obj: dict[str, Any] = {
            "traceId": trace_id,
            "spanId": span_id,
            "name": str(b.get("name") or etype),
            "kind": 1,
            "startTimeUnixNano": start_ns,
            "endTimeUnixNano": end_ns,
            "attributes": attrs,
        }
        if parent_span_id and parent_span_id != span_id:
            span_obj["parentSpanId"] = parent_span_id
        spans.append(span_obj)

    if not spans:
        return None
    return {
        "resourceSpans": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service_name}}]},
            "scopeSpans": [{"scope": {"name": "h2-workflow/sync-cli-sessions"}, "spans": spans}],
        }]
    }


def build_http_headers(cfg: dict[str, str]) -> dict[str, str]:
    auth = base64.b64encode(f"{cfg['public_key']}:{cfg['secret_key']}".encode("utf-8")).decode("ascii")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Basic {auth}",
        "User-Agent": "h2-workflow/1.0",
    }
    if cfg.get("cf_client_id") and cfg.get("cf_client_secret"):
        headers["CF-Access-Client-Id"] = cfg["cf_client_id"]
        headers["CF-Access-Client-Secret"] = cfg["cf_client_secret"]
    return headers


def chunked(items: list[Any], size: int) -> Iterable[list[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _post_json_batch(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    batch_len: int,
    kind: str,
    opener: Any = None,
) -> tuple[int, int]:
    """POST one batch; rejects redirects and counts HTTP 207 / OTLP partialSuccess rejections as failures."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with (opener or _NO_REDIRECT_OPENER).open(req, timeout=HTTP_TIMEOUT_S) as resp:
            if resp.status >= 300:
                return 0, batch_len
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return batch_len, 0
            try:
                data = json.loads(raw)
            except ValueError:
                # HTML login/error page masquerading as 200
                return 0, batch_len
            if not isinstance(data, dict):
                return 0, batch_len
            if kind == "ingestion":
                errs = data.get("errors")
                if isinstance(errs, list) and errs:
                    n_err = min(len(errs), batch_len)
                    return batch_len - n_err, n_err
            elif kind == "otlp":
                partial = data.get("partialSuccess")
                if isinstance(partial, dict):
                    rejected = partial.get("rejectedSpans")
                    if isinstance(rejected, int) and rejected > 0:
                        n_err = min(rejected, batch_len)
                        return batch_len - n_err, n_err
            return batch_len, 0
    except (OSError, http.client.HTTPException, ValueError):
        return 0, batch_len


def post_events(events: list[dict], cfg: dict[str, str], opener: Any = None) -> tuple[int, int]:
    if not events:
        return 0, 0
    headers = build_http_headers(cfg)
    sent = 0
    failed = 0
    if cfg.get("api_mode") == "otel":
        non_scores = [e for e in events if e.get("type") != "score-create"]
        scores = []
        for e in events:
            if e.get("type") == "score-create":
                b = dict(e.get("body") or {})
                if b.get("traceId"):
                    b["traceId"] = _to_hex_id(b["traceId"], 32)
                scores.append({**e, "body": b})

        otel_headers = {**headers, "x-langfuse-ingestion-version": "4"}
        for batch in chunked(non_scores, BATCH_SIZE):
            payload = events_to_otlp_payload(batch)
            if not payload:
                continue
            s, f = _post_json_batch(
                f"{cfg['host']}/api/public/otel/v1/traces", payload, otel_headers, len(batch), "otlp", opener=opener
            )
            sent += s
            failed += f

        for batch in chunked(scores, BATCH_SIZE):
            s, f = _post_json_batch(
                f"{cfg['host']}/api/public/ingestion", {"batch": batch}, headers, len(batch), "ingestion", opener=opener
            )
            sent += s
            failed += f
        return sent, failed

    for batch in chunked(events, BATCH_SIZE):
        s, f = _post_json_batch(
            f"{cfg['host']}/api/public/ingestion", {"batch": batch}, headers, len(batch), "ingestion", opener=opener
        )
        sent += s
        failed += f
    return sent, failed


