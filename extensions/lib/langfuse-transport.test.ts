import assert from "node:assert/strict";
import { test } from "node:test";
import type { IngestionEvent, LangfuseConfig } from "./langfuse.ts";
import {
	langfuseAuthHeader,
	langfuseCfHeaders,
	pingLangfuse,
	sendLangfuseBatch,
} from "./langfuse-transport.ts";

function makeConfig(overrides: Partial<LangfuseConfig> = {}): LangfuseConfig {
	return {
		host: "http://lf.test:3000",
		publicKey: "pk-lf-test1234",
		secretKey: "sk-lf-test5678",
		apiMode: "otel",
		capture: "sanitized",
		source: "file",
		...overrides,
	};
}

test("langfuseAuthHeader and langfuseCfHeaders build expected headers", () => {
	const cfg = makeConfig({ cfClientId: "cid", cfClientSecret: "csec" });
	assert.equal(
		langfuseAuthHeader(cfg),
		`Basic ${Buffer.from("pk-lf-test1234:sk-lf-test5678").toString("base64")}`,
	);
	assert.deepEqual(langfuseCfHeaders(cfg), {
		"CF-Access-Client-Id": "cid",
		"CF-Access-Client-Secret": "csec",
	});
	assert.deepEqual(langfuseCfHeaders(makeConfig()), {});
});

test("sendLangfuseBatch (otel) sends OTLP traces and scores separately with v4 header and hex score traceId", async () => {
	const calls: Array<{ url: string; headers: Record<string, string>; body: Record<string, unknown> }> = [];
	const fetchImpl: typeof fetch = (async (input, init) => {
		calls.push({
			url: String(input),
			headers: (init?.headers ?? {}) as Record<string, string>,
			body: JSON.parse(String(init?.body ?? "{}")),
		});
		return new Response("{}", { status: 200 });
	}) as typeof fetch;

	const tid = "11111111-2222-3333-4444-555555555555";
	const batch: IngestionEvent[] = [
		{ id: "e1", type: "trace-create", timestamp: "2026-12-29T00:00:00Z", body: { id: tid, timestamp: "2026-12-29T00:00:00Z", name: "demo" } },
		{ id: "e2", type: "score-create", timestamp: "2026-12-29T00:00:01Z", body: { id: "s1", traceId: tid, name: "ok", value: 1 } },
	];

	const res = await sendLangfuseBatch(makeConfig({ apiMode: "otel", cfClientId: "id1", cfClientSecret: "sec1" }), batch, undefined, {
		fetchImpl,
	});
	assert.equal(res.sent, 2);
	assert.equal(res.dropped, 0);
	assert.deepEqual(res.retryable, []);
	assert.equal(res.error, undefined);
	assert.equal(calls.length, 2);
	assert.equal(calls[0].url, "http://lf.test:3000/api/public/otel/v1/traces");
	assert.equal(calls[0].headers["x-langfuse-ingestion-version"], "4");
	assert.equal(calls[0].headers["CF-Access-Client-Id"], "id1");
	assert.equal(calls[1].url, "http://lf.test:3000/api/public/ingestion");
	const scoreBatch = calls[1].body.batch as Array<{ body: { traceId: string } }>;
	assert.equal(scoreBatch[0].body.traceId, "11111111222233334444555555555555");
});

test("sendLangfuseBatch (otel) handles permanent HTTP 4xx drop, 5xx retryable, partialSuccess rejection, and network errors", async () => {
	const tid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
	const sid = "12345678-1234-1234-1234-1234567890ab";
	const mergedBatch: IngestionEvent[] = [
		{ id: "e1", type: "trace-create", timestamp: "2026-12-29T00:00:00Z", body: { id: tid, timestamp: "2026-12-29T00:00:00Z", name: "t" } },
		{ id: "e2", type: "span-create", timestamp: "2026-12-29T00:00:01Z", body: { id: sid, traceId: tid, name: "s", startTime: "2026-12-29T00:00:01Z" } },
		{ id: "e3", type: "span-update", timestamp: "2026-12-29T00:00:02Z", body: { id: sid, traceId: tid, endTime: "2026-12-29T00:00:02Z" } },
	];

	const perm = await sendLangfuseBatch(makeConfig(), mergedBatch, undefined, {
		fetchImpl: (async () => new Response("bad", { status: 400, statusText: "Bad Request" })) as typeof fetch,
	});
	assert.equal(perm.dropped, 3);
	assert.equal(perm.sent, 0);
	assert.deepEqual(perm.retryable, []);
	assert.match(perm.error ?? "", /OTLP HTTP 400/);

	const transient = await sendLangfuseBatch(makeConfig(), mergedBatch, undefined, {
		fetchImpl: (async () => new Response("busy", { status: 503, statusText: "Service Unavailable" })) as typeof fetch,
	});
	assert.equal(transient.dropped, 0);
	assert.equal(transient.sent, 0);
	assert.equal(transient.retryable.length, 3);
	assert.match(transient.error ?? "", /OTLP HTTP 503/);

	// 3 events merged into 2 OTLP spans; rejecting 2 drops all 3 events and reports 0 sent
	const fullReject = await sendLangfuseBatch(makeConfig(), mergedBatch, undefined, {
		fetchImpl: (async () => new Response(JSON.stringify({ partialSuccess: { rejectedSpans: 2 } }), { status: 200 })) as typeof fetch,
	});
	assert.equal(fullReject.sent, 0);
	assert.equal(fullReject.dropped, 3);
	assert.deepEqual(fullReject.retryable, []);
	assert.match(fullReject.error ?? "", /2 span\(s\) rejected/);

	// Rejecting 1 of 2 emitted spans counts 1 dropped, 1 sent, 0 retryable
	const partialReject = await sendLangfuseBatch(makeConfig(), mergedBatch, undefined, {
		fetchImpl: (async () => new Response(JSON.stringify({ partialSuccess: { rejectedSpans: 1 } }), { status: 200 })) as typeof fetch,
	});
	assert.equal(partialReject.sent, 1);
	assert.equal(partialReject.dropped, 1);
	assert.deepEqual(partialReject.retryable, []);

	const netErr = await sendLangfuseBatch(makeConfig(), mergedBatch, undefined, {
		fetchImpl: (async () => {
			throw new Error("socket hang up");
		}) as typeof fetch,
	});
	assert.equal(netErr.retryable.length, 3);
	assert.equal(netErr.dropped, 0);
	assert.equal(netErr.error, "socket hang up");
});

test("sendLangfuseBatch (ingestion) classifies 207 partial errors, permanent 4xx, and network failures", async () => {
	const cfg = makeConfig({ apiMode: "ingestion" });
	const batch: IngestionEvent[] = [
		{ id: "ok", type: "trace-create", timestamp: "2026-12-29T00:00:00Z", body: { id: "t1" } },
		{ id: "retry", type: "score-create", timestamp: "2026-12-29T00:00:01Z", body: { id: "s1", traceId: "t1", name: "a", value: 1 } },
		{ id: "perm", type: "score-create", timestamp: "2026-12-29T00:00:02Z", body: { id: "s2", traceId: "t1", name: "b", value: 2 } },
	];

	const partial = await sendLangfuseBatch(cfg, batch, undefined, {
		fetchImpl: (async () =>
			new Response(
				JSON.stringify({
					successes: [{ id: "ok", status: 201 }],
					errors: [
						{ id: "retry", status: 500 },
						{ id: "perm", status: 422 },
					],
				}),
				{ status: 207 },
			)) as typeof fetch,
	});
	assert.equal(partial.sent, 1);
	assert.equal(partial.dropped, 1);
	assert.deepEqual(partial.retryable.map((e) => e.id), ["retry"]);
	assert.match(partial.error ?? "", /HTTP 207/);

	const perm = await sendLangfuseBatch(cfg, batch, undefined, {
		fetchImpl: (async () => new Response("too large", { status: 413, statusText: "Payload Too Large" })) as typeof fetch,
	});
	assert.equal(perm.dropped, 3);
	assert.deepEqual(perm.retryable, []);
	assert.match(perm.error ?? "", /HTTP 413/);

	const netErr = await sendLangfuseBatch(cfg, batch, undefined, {
		fetchImpl: (async () => {
			throw new Error("ECONNREFUSED");
		}) as typeof fetch,
	});
	assert.equal(netErr.retryable.length, 3);
	assert.equal(netErr.sent, 0);
	assert.equal(netErr.error, "ECONNREFUSED");
});

test("pingLangfuse reports unconfigured warning, authenticated OK, auth failure, and unreachable error", async () => {
	const unconfigured = await pingLangfuse(makeConfig({ publicKey: "", secretKey: "", source: "none" }), {
		fetchImpl: (async () => new Response('{"status":"OK"}', { status: 200 })) as typeof fetch,
	});
	assert.equal(unconfigured.ok, false);
	assert.equal(unconfigured.severity, "warning");
	assert.match(unconfigured.message, /auth: not configured/);

	const ok = await pingLangfuse(makeConfig(), {
		fetchImpl: (async () => new Response("{}", { status: 200 })) as typeof fetch,
	});
	assert.equal(ok.ok, true);
	assert.equal(ok.severity, "info");
	assert.match(ok.message, /health=200 \| auth=200 \(OK\)/);

	let call = 0;
	const authFail = await pingLangfuse(makeConfig(), {
		fetchImpl: (async () =>
			call++ === 0
				? new Response("ok", { status: 200 })
				: new Response("denied", { status: 401, statusText: "Unauthorized" })) as typeof fetch,
	});
	assert.equal(authFail.ok, false);
	assert.equal(authFail.severity, "warning");
	assert.match(authFail.message, /auth=401 \(Unauthorized\)/);

	const down = await pingLangfuse(makeConfig(), {
		fetchImpl: (async () => {
			throw new Error("timed out");
		}) as typeof fetch,
	});
	assert.equal(down.ok, false);
	assert.equal(down.severity, "error");
	assert.match(down.message, /Langfuse unreachable.*timed out/);
});
