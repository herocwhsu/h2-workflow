import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import langfuseExtension from "./langfuse-trace.ts";
import { appendSpool, type IngestionEvent, spoolDirForHost } from "./lib/langfuse.ts";

type Handler = (...args: unknown[]) => unknown;

interface StubPi {
	api: ExtensionAPI;
	emit: (event: string, payload: unknown, ctx?: unknown) => Promise<void>;
	runCommand: (name: string, args: string, ctx?: unknown) => Promise<void>;
}

function createStubPi(): StubPi {
	const handlers = new Map<string, Handler[]>();
	const eventBus = new Map<string, Handler[]>();
	const commands = new Map<string, Handler>();
	const api = {
		on(event: string, fn: Handler) {
			const list = handlers.get(event) ?? [];
			list.push(fn);
			handlers.set(event, list);
		},
		registerCommand(name: string, def: { handler: Handler }) {
			commands.set(name, def.handler);
		},
		events: {
			on(event: string, fn: Handler) {
				const list = eventBus.get(event) ?? [];
				list.push(fn);
				eventBus.set(event, list);
			},
			emit(event: string, data: unknown) {
				for (const fn of eventBus.get(event) ?? []) fn(data);
			},
		},
	} as unknown as ExtensionAPI;

	return {
		api,
		async emit(event: string, payload: unknown, ctx?: unknown) {
			for (const fn of handlers.get(event) ?? []) {
				await fn(payload, ctx);
			}
		},
		async runCommand(name: string, args: string, ctx?: unknown) {
			const fn = commands.get(name);
			if (fn) await fn(args, ctx);
		},
	};
}

function makeCtx(cwd: string, sessionId: string) {
	return {
		cwd,
		model: { provider: "antigravity", id: "gemini-4-neon" },
		sessionManager: { getSessionId: () => sessionId },
		ui: { notify: () => {} },
	};
}

async function withEnvAndFetch<T>(
	agentDir: string,
	envOverrides: Record<string, string | undefined>,
	fetchImpl: typeof globalThis.fetch,
	fn: () => Promise<T>,
): Promise<T> {
	const keys = new Set([
		"PI_CODING_AGENT_DIR",
		"LANGFUSE_DISABLE",
		"LANGFUSE_HOST",
		"LANGFUSE_PUBLIC_KEY",
		"LANGFUSE_SECRET_KEY",
		"LANGFUSE_API_MODE",
		"LANGFUSE_CAPTURE",
		"PI_LANGFUSE_TRACE_ID",
		"PI_LANGFUSE_PARENT_SPAN_ID",
		"PI_LANGFUSE_TRACE_NAME",
		"PI_LANGFUSE_SESSION_ID",
		"PI_LANGFUSE_TRACE_TAGS",
		"PI_LANGFUSE_AGENT_NAME",
		...Object.keys(envOverrides),
	]);
	const saved = new Map<string, string | undefined>();
	for (const k of keys) saved.set(k, process.env[k]);
	const prevFetch = globalThis.fetch;

	for (const k of keys) delete process.env[k];
	process.env.PI_CODING_AGENT_DIR = agentDir;
	for (const [k, v] of Object.entries(envOverrides)) {
		if (v === undefined) delete process.env[k];
		else process.env[k] = v;
	}
	globalThis.fetch = fetchImpl;

	try {
		return await fn();
	} finally {
		globalThis.fetch = prevFetch;
		for (const [k, v] of saved.entries()) {
			if (v === undefined) delete process.env[k];
			else process.env[k] = v;
		}
	}
}

function writeLangfuseEnv(agentDir: string, mode: "otel" | "ingestion" = "otel", host = "http://lf.test:3000"): void {
	fs.writeFileSync(
		path.join(agentDir, "langfuse.env"),
		[
			`LANGFUSE_HOST=${host}`,
			"LANGFUSE_PUBLIC_KEY=pk-lf-test1234",
			"LANGFUSE_SECRET_KEY=sk-lf-test5678",
			`LANGFUSE_API_MODE=${mode}`,
			"LANGFUSE_CAPTURE=sanitized",
		].join("\n") + "\n",
	);
}

test("langfuse-trace extension wires top-level OTLP run, bridge hops as spans, and restores env", async () => {
	const agentDir = fs.mkdtempSync(path.join(os.tmpdir(), "lf-ext-top-"));
	writeLangfuseEnv(agentDir, "otel");

	const calls: Array<{ url: string; body: Record<string, unknown> }> = [];
	const stubFetch: typeof globalThis.fetch = (async (input, init) => {
		calls.push({
			url: String(input),
			body: JSON.parse(String(init?.body ?? "{}")),
		});
		return new Response("{}", { status: 200 });
	}) as typeof globalThis.fetch;

	await withEnvAndFetch(agentDir, {}, stubFetch, async () => {
		const stub = createStubPi();
		langfuseExtension(stub.api);
		const ctx = makeCtx("/work/demo-repo", "sess-top-1");

		await stub.emit("input", { source: "user", text: "check status" }, ctx);
		await stub.emit("agent_start", {}, ctx);
		assert.ok(process.env.PI_LANGFUSE_TRACE_ID, "should propagate trace ID during run");
		assert.equal(process.env.PI_LANGFUSE_SESSION_ID, "sess-top-1");

		// Antigravity zero-usage bridge hop -> span, not generation
		await stub.emit("turn_start", {}, ctx);
		await stub.emit(
			"message_end",
			{
				message: {
					role: "assistant",
					provider: "antigravity",
					model: "gemini-4-neon",
					stopReason: "toolUse",
					content: [{ type: "toolCall", id: "pi-bridge-1", name: "bash", arguments: { command: "ls" } }],
					usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0, cost: { total: 0 } },
				},
			},
			ctx,
		);

		await stub.emit("tool_execution_start", { toolCallId: "pi-bridge-1", toolName: "bash", args: { command: "ls" } }, ctx);
		await stub.emit("tool_execution_end", { toolCallId: "pi-bridge-1", toolName: "bash", isError: false, result: "ok" }, ctx);

		// Real LLM generation
		await stub.emit("turn_start", {}, ctx);
		await stub.emit(
			"message_end",
			{
				message: {
					role: "assistant",
					provider: "antigravity",
					model: "gemini-4-neon",
					stopReason: "stop",
					content: [{ type: "text", text: "All clear." }],
					usage: { input: 120, output: 30, cacheRead: 60, cacheWrite: 0, totalTokens: 210, cost: { total: 0.001 } },
				},
			},
			ctx,
		);

		await stub.emit("agent_settled", { aborted: false }, ctx);
		assert.equal(process.env.PI_LANGFUSE_TRACE_ID, undefined, "should restore env after settle");
	});

	const otlpCall = calls.find((c) => c.url.endsWith("/api/public/otel/v1/traces"));
	const scoreCall = calls.find((c) => c.url.endsWith("/api/public/ingestion"));
	assert.ok(otlpCall, "expected OTLP trace POST");
	assert.ok(scoreCall, "expected score ingestion POST");

	const spans = (otlpCall.body.resourceSpans as Array<{ scopeSpans: Array<{ spans: Array<Record<string, unknown>> }> }>)[0]
		.scopeSpans[0].spans;
	const obsTypes = spans.map((sp) => {
		const attrs = sp.attributes as Array<{ key: string; value: { stringValue?: string } }>;
		return { name: sp.name, type: attrs.find((a) => a.key === "langfuse.observation.type")?.value.stringValue };
	});
	assert.equal(obsTypes.filter((s) => s.type === "generation").length, 1, "bridge hop must not be logged as generation");
	assert.ok(obsTypes.some((s) => String(s.name).includes("agy-hop-1") && s.type === "span"));
	assert.ok(obsTypes.some((s) => s.name === "tool:bash" && s.type === "span"));

	const scoreBatch = scoreCall.body.batch as Array<{ body: { name: string; value: number } }>;
	const turnsScore = scoreBatch.find((s) => s.body.name === "turns_per_trace");
	assert.equal(turnsScore?.body.value, 1);
});

test("langfuse-trace preserves child subagent traceContext when spooled and replayed later", async () => {
	const agentDir = fs.mkdtempSync(path.join(os.tmpdir(), "lf-ext-child-"));
	const host = "http://lf.test:3000";
	writeLangfuseEnv(agentDir, "otel", host);

	const parentTraceId = "11111111-2222-3333-4444-555555555555";
	const parentSpanId = "abcdef0123456789";

	// First run: child subagent fails transiently (503) -> spooled to disk
	await withEnvAndFetch(
		agentDir,
		{
			PI_LANGFUSE_TRACE_ID: parentTraceId,
			PI_LANGFUSE_PARENT_SPAN_ID: parentSpanId,
			PI_LANGFUSE_TRACE_NAME: "parent:skill",
			PI_LANGFUSE_SESSION_ID: "parent-sess-42",
			PI_LANGFUSE_TRACE_TAGS: JSON.stringify(["harness:pi", "project:parent"]),
			PI_LANGFUSE_AGENT_NAME: "reviewer-spec",
		},
		(async () => new Response("unavailable", { status: 503 })) as typeof globalThis.fetch,
		async () => {
			const stub = createStubPi();
			langfuseExtension(stub.api);
			const ctx = makeCtx("/work/demo-repo", "child-sess-99");
			await stub.emit("input", { source: "user", text: "review diff" }, ctx);
			await stub.emit("agent_start", {}, ctx);
			await stub.emit("agent_settled", { aborted: false }, ctx);
			// Inherited parent env vars must be restored intact
			assert.equal(process.env.PI_LANGFUSE_TRACE_ID, parentTraceId);
			assert.equal(process.env.PI_LANGFUSE_PARENT_SPAN_ID, parentSpanId);
		},
	);

	const files = fs.readdirSync(spoolDirForHost(agentDir, host));
	assert.ok(files.length > 0, "expected a spooled batch");
	assert.ok(files.every((file) => !file.endsWith(".json")), "legacy drain must ignore context-bearing batches");

	// Second run: completely separate top-level session drains the spool
	const replayed: Array<Record<string, unknown>> = [];
	await withEnvAndFetch(
		agentDir,
		{},
		(async (input, init) => {
			if (String(input).endsWith("/api/public/otel/v1/traces")) {
				replayed.push(JSON.parse(String(init?.body ?? "{}")));
			}
			return new Response("{}", { status: 200 });
		}) as typeof globalThis.fetch,
		async () => {
			const stub = createStubPi();
			langfuseExtension(stub.api);
			await stub.emit("session_shutdown", {}, makeCtx("/work/other-repo", "unrelated-sess"));
		},
	);

	assert.equal(replayed.length, 1, "expected spooled child span to replay");
	const spans = (replayed[0].resourceSpans as Array<{ scopeSpans: Array<{ spans: Array<Record<string, unknown>> }> }>)[0]
		.scopeSpans[0].spans;
	assert.equal(spans.length, 1);
	const attrs = spans[0].attributes as Array<{ key: string; value: Record<string, unknown> }>;
	const attrVal = (k: string) => attrs.find((a) => a.key === k)?.value;
	assert.deepEqual(attrVal("langfuse.trace.name"), { stringValue: "parent:skill" });
	assert.deepEqual(attrVal("langfuse.session.id"), { stringValue: "parent-sess-42" });
	assert.deepEqual(attrVal("langfuse.trace.tags"), {
		arrayValue: { values: [{ stringValue: "harness:pi" }, { stringValue: "project:parent" }] },
	});
});

test("drainSpool drops permanently rejected batches (HTTP 400 and OTLP partialSuccess) without blocking newer spools", async () => {
	const agentDir = fs.mkdtempSync(path.join(os.tmpdir(), "lf-ext-hol-"));
	const host = "http://lf.test:3000";
	writeLangfuseEnv(agentDir, "otel", host);
	const dir = spoolDirForHost(agentDir, host);
	fs.mkdirSync(dir, { recursive: true });

	const mkTraceEvent = (id: string, name: string): IngestionEvent => ({
		id,
		type: "trace-create",
		timestamp: "2026-12-25T00:00:00Z",
		body: { id, timestamp: "2026-12-25T00:00:00Z", name },
	});

	// 0001 returns HTTP 400, 0002 returns OTLP partialSuccess (rejectedSpans: 1), 0003 succeeds
	fs.writeFileSync(path.join(dir, "0001-http400.json"), JSON.stringify([mkTraceEvent("11111111-1111-1111-1111-111111111111", "bad-400")]));
	fs.writeFileSync(path.join(dir, "0002-partial.json"), JSON.stringify([mkTraceEvent("22222222-2222-2222-2222-222222222222", "bad-partial")]));
	fs.writeFileSync(path.join(dir, "0003-valid.json"), JSON.stringify([mkTraceEvent("33333333-3333-3333-3333-333333333333", "good-valid")]));

	const seenNames: string[] = [];
	await withEnvAndFetch(
		agentDir,
		{},
		(async (_input, init) => {
			const payload = JSON.parse(String(init?.body ?? "{}"));
			const spanName = String(payload.resourceSpans[0].scopeSpans[0].spans[0].name);
			seenNames.push(spanName);
			if (spanName === "bad-400") return new Response("bad request", { status: 400 });
			if (spanName === "bad-partial") {
				return new Response(JSON.stringify({ partialSuccess: { rejectedSpans: 1, errorMessage: "invalid span" } }), { status: 200 });
			}
			return new Response("{}", { status: 200 });
		}) as typeof globalThis.fetch,
		async () => {
			const stub = createStubPi();
			langfuseExtension(stub.api);
			await stub.emit("session_shutdown", {}, makeCtx("/work/demo", "s1"));
		},
	);

	assert.deepEqual(seenNames, ["bad-400", "bad-partial", "good-valid"]);
	assert.deepEqual(fs.readdirSync(dir), [], "all three spool files should be cleared after permanent rejections and valid drain");
});

test("ingestion partial errors re-spool only retryable failed event IDs and drop permanent 4xx IDs", async () => {
	const agentDir = fs.mkdtempSync(path.join(os.tmpdir(), "lf-ext-ing-"));
	const host = "http://lf.test:3000";
	writeLangfuseEnv(agentDir, "ingestion", host);

	const evOk: IngestionEvent = { id: "ev-ok", type: "trace-create", timestamp: "2026-12-25T00:00:00Z", body: { id: "t1" } };
	const evRetry: IngestionEvent = { id: "ev-retry", type: "score-create", timestamp: "2026-12-25T00:00:01Z", body: { id: "s1", traceId: "t1", name: "a", value: 1 } };
	const evPerm: IngestionEvent = { id: "ev-perm", type: "score-create", timestamp: "2026-12-25T00:00:02Z", body: { id: "s2", traceId: "t1", name: "b", value: 2 } };
	appendSpool(agentDir, host, [evOk, evRetry, evPerm]);

	await withEnvAndFetch(
		agentDir,
		{},
		(async () =>
			new Response(
				JSON.stringify({
					successes: [{ id: "ev-ok", status: 201 }],
					errors: [
						{ id: "ev-retry", status: 500, message: "transient" },
						{ id: "ev-perm", status: 400, message: "bad schema" },
					],
				}),
				{ status: 207 },
			)) as typeof globalThis.fetch,
		async () => {
			const stub = createStubPi();
			langfuseExtension(stub.api);
			await stub.emit("session_shutdown", {}, makeCtx("/work/demo", "s1"));
		},
	);

	const dir = spoolDirForHost(agentDir, host);
	const files = fs.readdirSync(dir).filter((f) => f.endsWith(".json"));
	assert.equal(files.length, 1);
	const remaining = JSON.parse(fs.readFileSync(path.join(dir, files[0]), "utf-8"));
	const remainingEvents: IngestionEvent[] = Array.isArray(remaining) ? remaining : remaining.events;
	assert.deepEqual(
		remainingEvents.map((e) => e.id),
		["ev-retry"],
		"only the retryable 500 event ID should remain spooled",
	);
});

test("drainSpool unlinks spool files with malformed event elements instead of throwing and blocking", async () => {
	const agentDir = fs.mkdtempSync(path.join(os.tmpdir(), "lf-ext-corrupt-"));
	const host = "http://lf.test:3000";
	writeLangfuseEnv(agentDir, "otel", host);
	const dir = spoolDirForHost(agentDir, host);
	fs.mkdirSync(dir, { recursive: true });

	fs.writeFileSync(path.join(dir, "0001-null-arr.json"), JSON.stringify([null]));
	fs.writeFileSync(path.join(dir, "0002-null-env.json"), JSON.stringify({ events: [null] }));
	fs.writeFileSync(
		path.join(dir, "0003-good.json"),
		JSON.stringify([
			{
				id: "44444444-4444-4444-4444-444444444444",
				type: "trace-create",
				timestamp: "2026-12-25T00:00:00Z",
				body: { id: "44444444-4444-4444-4444-444444444444", timestamp: "2026-12-25T00:00:00Z", name: "good-after-corrupt" },
			},
		]),
	);

	const seen: string[] = [];
	await withEnvAndFetch(
		agentDir,
		{},
		(async (_input, init) => {
			const payload = JSON.parse(String(init?.body ?? "{}"));
			seen.push(String(payload.resourceSpans[0].scopeSpans[0].spans[0].name));
			return new Response("{}", { status: 200 });
		}) as typeof globalThis.fetch,
		async () => {
			const stub = createStubPi();
			langfuseExtension(stub.api);
			await stub.emit("session_shutdown", {}, makeCtx("/work/demo", "s1"));
		},
	);

	assert.deepEqual(seen, ["good-after-corrupt"]);
	assert.deepEqual(fs.readdirSync(dir), []);
});

test("OTLP full rejection of merged spans records zero sent instead of mixing event and span counts", async () => {
	const agentDir = fs.mkdtempSync(path.join(os.tmpdir(), "lf-ext-cnt-"));
	const host = "http://lf.test:3000";
	writeLangfuseEnv(agentDir, "otel", host);
	const tid = "55555555-5555-5555-5555-555555555555";
	const sid = "66666666-6666-6666-6666-666666666666";
	// 3 events merge into 2 OTLP spans (root + merged span-create/span-update)
	appendSpool(agentDir, host, [
		{ id: "e1", type: "trace-create", timestamp: "2026-12-25T00:00:00Z", body: { id: tid, timestamp: "2026-12-25T00:00:00Z", name: "t" } },
		{ id: "e2", type: "span-create", timestamp: "2026-12-25T00:00:01Z", body: { id: sid, traceId: tid, name: "s", startTime: "2026-12-25T00:00:01Z" } },
		{ id: "e3", type: "span-update", timestamp: "2026-12-25T00:00:02Z", body: { id: sid, traceId: tid, endTime: "2026-12-25T00:00:02Z", output: "done" } },
	]);

	const notices: string[] = [];
	await withEnvAndFetch(
		agentDir,
		{},
		(async () => new Response(JSON.stringify({ partialSuccess: { rejectedSpans: 2 } }), { status: 200 })) as typeof globalThis.fetch,
		async () => {
			const stub = createStubPi();
			langfuseExtension(stub.api);
			const ctx = {
				...makeCtx("/work/demo", "s1"),
				ui: { notify: (msg: string) => notices.push(msg) },
			};
			await stub.emit("session_shutdown", {}, ctx);
			await stub.runCommand("langfuse", "status", ctx);
		},
	);

	assert.ok(notices.length > 0, "expected /langfuse status output");
	assert.match(notices[0], /\bsent:\s*0\b/, `all 2 merged spans were rejected so sent must be 0, got: ${notices[0]}`);
	assert.match(notices[0], /\bfailed:\s*3\b/, `all 3 events in the rejected batch should count as failed, got: ${notices[0]}`);
});

test("concurrent spool drains claim files atomically and recover stale .sending orphans", async () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "lf-spool-claim-"));
	try {
		const host = "http://127.0.0.1:3000";
		const envPath = path.join(dir, "langfuse.env");
		fs.writeFileSync(
			envPath,
			`LANGFUSE_HOST=${host}\nLANGFUSE_PUBLIC_KEY=pk-lf-test\nLANGFUSE_SECRET_KEY=sk-lf-test\n`,
			"utf8",
		);
		const spoolDir = spoolDirForHost(dir, host);
		fs.mkdirSync(spoolDir, { recursive: true });
		const sp1 = path.join(spoolDir, "2026-12-28T00-00-00.000Z-1-aaaa1111.json");
		const orphanV2 = path.join(spoolDir, "2026-12-28T00-00-01.000Z-2-bbbb2222.json.v2.sending.1700000000000.99999.deadbeef");
		fs.writeFileSync(
			sp1,
			JSON.stringify({ events: [{ id: "e1", type: "trace-create", timestamp: "2026-12-28T00:00:00Z", body: { id: "t1" } }] }),
			"utf8",
		);
		// Make sp1 appear backlogged (>10 min old) so a live claim must NOT be treated as stale by a concurrent drainer.
		const backloggedTime = new Date(Date.now() - 10 * 60 * 1000);
		fs.utimesSync(sp1, backloggedTime, backloggedTime);
		fs.writeFileSync(
			orphanV2,
			JSON.stringify({ events: [{ id: "e2", type: "trace-create", timestamp: "2026-12-28T00:00:01Z", body: { id: "t2" } }] }),
			"utf8",
		);
		fs.utimesSync(orphanV2, backloggedTime, backloggedTime);

		const sentIds: string[] = [];
		const savedAgent = process.env.PI_CODING_AGENT_DIR;
		const savedFetch = globalThis.fetch;
		process.env.PI_CODING_AGENT_DIR = dir;
		globalThis.fetch = (async (_url: unknown, init?: RequestInit) => {
			await new Promise((r) => setTimeout(r, 40));
			const parsed = JSON.parse(String(init?.body ?? "{}")) as { batch?: Array<{ id?: string }> };
			for (const b of parsed.batch ?? []) if (b.id) sentIds.push(b.id);
			return new Response(JSON.stringify({ successes: parsed.batch ?? [], errors: [] }), { status: 200 });
		}) as typeof globalThis.fetch;
		try {
			const s1 = createStubPi();
			const s2 = createStubPi();
			langfuseExtension(s1.api);
			langfuseExtension(s2.api);
			const ctx = makeCtx("/work/demo", "s-race");
			await Promise.all([
				s1.emit("session_shutdown", {}, ctx),
				s2.emit("session_shutdown", {}, ctx),
			]);
		} finally {
			globalThis.fetch = savedFetch;
			if (savedAgent === undefined) delete process.env.PI_CODING_AGENT_DIR;
			else process.env.PI_CODING_AGENT_DIR = savedAgent;
		}
		assert.deepEqual(sentIds.sort(), ["e1", "e2"], `each spool file must be sent exactly once (got ${JSON.stringify(sentIds)})`);
		assert.deepEqual(fs.readdirSync(spoolDir), []);
	} finally {
		fs.rmSync(dir, { recursive: true, force: true });
	}
});
