"""Langfuse config loading, OTLP v4 conversion, and HTTP batch transport."""

from __future__ import annotations

import base64
import http.client
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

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


def _build_otlp_spans(
    events: list[dict[str, Any]],
    trace_meta_override: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[list[str]]]:
    trace_meta: dict[str, dict[str, Any]] = {}
    trace_ev_ts: dict[str, list[str]] = {}
    trace_ev_ids: dict[str, list[str]] = {}

    for ev in events:
        if ev.get("type") == "trace-create":
            b = ev.get("body") or {}
            tid = str(b.get("id") or "")
            if tid:
                trace_meta[tid] = {**trace_meta.get(tid, {}), **b}
                if ev.get("timestamp"):
                    trace_ev_ts.setdefault(tid, []).append(str(ev["timestamp"]))
                if ev.get("id"):
                    trace_ev_ids.setdefault(tid, []).append(str(ev["id"]))

    merged_spans: dict[tuple[str, str], dict[str, Any]] = {}
    gen_items: list[dict[str, Any]] = []
    for ev in events:
        etype = ev.get("type")
        if etype not in ("generation-create", "span-create", "span-update"):
            continue
        b = ev.get("body") or {}
        raw_tid = str(b.get("traceId") or "")
        if not raw_tid:
            continue
        raw_sid = str(b.get("id") or ev.get("id") or "")
        if not raw_sid:
            continue
        ev_ts = ev.get("timestamp")
        ev_id = str(ev["id"]) if ev.get("id") else None
        if etype == "generation-create":
            gen_items.append({
                "raw_tid": raw_tid,
                "raw_sid": raw_sid,
                "etype": etype,
                "is_gen": True,
                "body": dict(b),
                "start_raw": b.get("startTime") or ev_ts,
                "end_raw": b.get("endTime") or b.get("startTime") or ev_ts,
                "ev_ids": [ev_id] if ev_id else [],
            })
            continue
        key = (raw_tid, raw_sid)
        prev = merged_spans.get(key)
        if prev is None:
            merged_spans[key] = {
                "raw_tid": raw_tid,
                "raw_sid": raw_sid,
                "etype": "span-create",
                "is_gen": False,
                "body": dict(b),
                "start_raw": b.get("startTime") or ev_ts,
                "end_raw": b.get("endTime") or b.get("startTime") or ev_ts,
                "ev_ids": [ev_id] if ev_id else [],
                "seen_create": etype == "span-create",
            }
        else:
            prev_body = prev["body"]
            if etype == "span-update":
                new_body = {**b, **prev_body}
                for field in ("name", "startTime", "parentObservationId", "input", "model"):
                    if prev_body.get(field) is not None:
                        new_body[field] = prev_body[field]
                for field in ("endTime", "output", "level", "statusMessage"):
                    if b.get(field) is not None:
                        new_body[field] = b[field]
                if isinstance(prev_body.get("metadata"), dict) and isinstance(b.get("metadata"), dict):
                    new_body["metadata"] = {**prev_body["metadata"], **b["metadata"]}
                prev["body"] = new_body
                if b.get("endTime") is not None:
                    prev["end_raw"] = b["endTime"]
                elif ev_ts and prev_body.get("endTime") is None:
                    prev["end_raw"] = ev_ts
            else:
                # Out-of-order span-create arriving after span-update: keep update end/output/level/status,
                # adopt create's immutable fields and start timestamp.
                new_body = {**prev_body, **b}
                for field in ("endTime", "output", "level", "statusMessage"):
                    if prev_body.get(field) is not None:
                        new_body[field] = prev_body[field]
                if isinstance(prev_body.get("metadata"), dict) and isinstance(b.get("metadata"), dict):
                    new_body["metadata"] = {**b["metadata"], **prev_body["metadata"]}
                prev["body"] = new_body
                if b.get("startTime") is not None or not prev.get("seen_create"):
                    prev["start_raw"] = b.get("startTime") or ev_ts
                prev["seen_create"] = True
            if ev_id:
                prev["ev_ids"].append(ev_id)

    all_child_items = [*gen_items, *merged_spans.values()]

    child_spans: list[tuple[str, dict[str, Any], list[str], int, int]] = []
    trace_starts: dict[str, list[int]] = {}
    trace_ends: dict[str, list[int]] = {}

    for raw_tid, b in trace_meta.items():
        starts: list[int] = []
        ends: list[int] = []
        if b.get("timestamp"):
            starts.append(int(_iso_to_unix_nano(b["timestamp"])))
        for outer_ts in trace_ev_ts.get(raw_tid, ()):
            starts.append(int(_iso_to_unix_nano(outer_ts)))
        if not starts:
            starts.append(int(_iso_to_unix_nano(None)))
        ends.extend(starts)
        if b.get("endTime"):
            ends.append(int(_iso_to_unix_nano(b["endTime"])))
        trace_starts[raw_tid] = starts
        trace_ends[raw_tid] = ends

    for item in all_child_items:
        raw_tid = item["raw_tid"]
        raw_sid = item["raw_sid"]
        b = item["body"]
        trace_id = _to_hex_id(raw_tid, 32)
        span_id = _to_hex_id(raw_sid, 16)
        parent_raw = b.get("parentObservationId")
        parent_span_id = _to_hex_id(parent_raw, 16) if parent_raw else _to_hex_id(raw_tid, 16)
        is_gen = item["is_gen"]
        tmeta = trace_meta.get(raw_tid) or (trace_meta_override or {}).get(raw_tid)

        attrs: list[dict[str, Any]] = []
        for k, v in (
            ("langfuse.observation.type", "generation" if is_gen else "span"),
            ("langfuse.observation.model.name", b.get("model")),
            ("langfuse.observation.level", b.get("level")),
            ("langfuse.observation.status_message", b.get("statusMessage")),
            ("langfuse.observation.input", b.get("input")),
            ("langfuse.observation.output", b.get("output")),
        ):
            a = _otlp_attr(k, v)
            if a:
                attrs.append(a)
        if isinstance(tmeta, dict):
            for k, v in (
                ("langfuse.trace.name", tmeta.get("name")),
                ("langfuse.session.id", tmeta.get("sessionId")),
                ("langfuse.trace.tags", tmeta.get("tags") if tmeta.get("tags") else None),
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
        start_ns = int(_iso_to_unix_nano(item["start_raw"]))
        end_ns = int(_iso_to_unix_nano(item["end_raw"] or item["start_raw"]))
        if end_ns < start_ns:
            end_ns = start_ns
        if raw_tid in trace_starts:
            trace_starts[raw_tid].append(start_ns)
            trace_ends[raw_tid].append(end_ns)
        span_obj: dict[str, Any] = {
            "traceId": trace_id,
            "spanId": span_id,
            "name": str(b.get("name") or item["etype"]),
            "kind": 1,
            "startTimeUnixNano": str(start_ns),
            "endTimeUnixNano": str(end_ns),
            "attributes": attrs,
        }
        if parent_span_id and parent_span_id != span_id:
            span_obj["parentSpanId"] = parent_span_id
        if str(b.get("level") or "").upper() == "ERROR":
            status_obj: dict[str, Any] = {"code": 2}
            if b.get("statusMessage"):
                status_obj["message"] = str(b["statusMessage"])
            span_obj["status"] = status_obj
        child_spans.append((raw_tid, span_obj, item["ev_ids"], start_ns, end_ns))

    spans: list[dict[str, Any]] = []
    span_ev_ids: list[list[str]] = []

    for raw_tid, b in trace_meta.items():
        trace_id = _to_hex_id(raw_tid, 32)
        root_span_id = _to_hex_id(raw_tid, 16)
        attrs = []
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
        min_start = min(trace_starts[raw_tid])
        max_end = max(trace_ends[raw_tid])
        if max_end < min_start:
            max_end = min_start
        spans.append({
            "traceId": trace_id,
            "spanId": root_span_id,
            "name": str(b.get("name") or "cli:trace"),
            "kind": 1,
            "startTimeUnixNano": str(min_start),
            "endTimeUnixNano": str(max_end),
            "attributes": attrs,
        })
        span_ev_ids.append(trace_ev_ids.get(raw_tid, []))

    for _raw_tid, span_obj, ev_ids, _s, _e in child_spans:
        spans.append(span_obj)
        span_ev_ids.append(ev_ids)

    return spans, span_ev_ids


def _wrap_otlp_spans(spans: list[dict[str, Any]], service_name: str = "h2-workflow-cli") -> dict[str, Any]:
    return {
        "resourceSpans": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service_name}}]},
            "scopeSpans": [{"scope": {"name": "h2-workflow/sync-cli-sessions"}, "spans": spans}],
        }]
    }


def events_to_otlp_payload(
    events: list[dict[str, Any]],
    service_name: str = "h2-workflow-cli",
    trace_meta_override: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    spans, _ = _build_otlp_spans(events, trace_meta_override=trace_meta_override)
    if not spans:
        return None
    return _wrap_otlp_spans(spans, service_name=service_name)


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
                if errs is not None:
                    if isinstance(errs, list):
                        if errs:
                            n_err = min(len(errs), batch_len)
                            return batch_len - n_err, n_err
                    elif errs:
                        return 0, batch_len
            elif kind == "otlp":
                partial = data.get("partialSuccess")
                if partial is not None and not isinstance(partial, dict):
                    return 0, batch_len
                if isinstance(partial, dict) and "rejectedSpans" in partial and partial["rejectedSpans"] is not None:
                    raw_rejected = partial["rejectedSpans"]
                    if isinstance(raw_rejected, bool):
                        return 0, batch_len
                    if isinstance(raw_rejected, int):
                        rejected = raw_rejected
                    elif isinstance(raw_rejected, float):
                        if not math.isfinite(raw_rejected) or raw_rejected != int(raw_rejected):
                            return 0, batch_len
                        rejected = int(raw_rejected)
                    elif isinstance(raw_rejected, str) and re.fullmatch(r"\d+", raw_rejected.strip()):
                        rejected = int(raw_rejected.strip())
                    else:
                        return 0, batch_len
                    if rejected < 0:
                        return 0, batch_len
                    if rejected > 0:
                        n_err = min(rejected, batch_len)
                        return batch_len - n_err, n_err
            return batch_len, 0
    except (OSError, http.client.HTTPException, ValueError, OverflowError):
        return 0, batch_len


def post_events(
    events: list[dict],
    cfg: dict[str, str],
    opener: Any = None,
    trace_meta_override: dict[str, dict[str, Any]] | None = None,
    on_batch_sent: Callable[[list[str]], None] | None = None,
) -> tuple[int, int]:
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
        spans, span_ev_ids = _build_otlp_spans(non_scores, trace_meta_override=trace_meta_override)
        for i in range(0, len(spans), BATCH_SIZE):
            span_batch = spans[i : i + BATCH_SIZE]
            ev_id_groups = span_ev_ids[i : i + BATCH_SIZE]
            payload = _wrap_otlp_spans(span_batch)
            s, f = _post_json_batch(
                f"{cfg['host']}/api/public/otel/v1/traces", payload, otel_headers, len(span_batch), "otlp", opener=opener
            )
            sent += s
            failed += f
            if f > 0:
                failed += (len(spans) - (i + len(span_batch))) + len(scores)
                return sent, failed
            if on_batch_sent is not None:
                flat_ids = [eid for group in ev_id_groups for eid in group if eid]
                if flat_ids:
                    on_batch_sent(flat_ids)

        for i in range(0, len(scores), BATCH_SIZE):
            batch = scores[i : i + BATCH_SIZE]
            s, f = _post_json_batch(
                f"{cfg['host']}/api/public/ingestion", {"batch": batch}, headers, len(batch), "ingestion", opener=opener
            )
            sent += s
            failed += f
            if f > 0:
                failed += len(scores) - (i + len(batch))
                return sent, failed
            if on_batch_sent is not None:
                ids = [str(e["id"]) for e in batch if e.get("id")]
                if ids:
                    on_batch_sent(ids)
        return sent, failed

    for i in range(0, len(events), BATCH_SIZE):
        batch = events[i : i + BATCH_SIZE]
        s, f = _post_json_batch(
            f"{cfg['host']}/api/public/ingestion", {"batch": batch}, headers, len(batch), "ingestion", opener=opener
        )
        sent += s
        failed += f
        if f > 0:
            failed += len(events) - (i + len(batch))
            return sent, failed
        if on_batch_sent is not None:
            ids = [str(e["id"]) for e in batch if e.get("id")]
            if ids:
                on_batch_sent(ids)
    return sent, failed


