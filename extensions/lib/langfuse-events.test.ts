import assert from "node:assert/strict";
import { test } from "node:test";
import {
	type ActiveRun,
	buildAgyHopBody,
	buildFinalizeEvents,
	buildGateScoreBody,
	buildGenerationBody,
	buildToolSpanBody,
	buildTraceTags,
} from "./langfuse-events.ts";

function makeRun(overrides: Partial<ActiveRun> = {}): ActiveRun {
	return {
		traceId: "11111111-2222-3333-4444-555555555555",
		isChildSubagent: false,
		cwd: "/work/demo",
		sessionId: "sess-1",
		traceContext: { name: "pi:demo", sessionId: "sess-1", tags: ["pi"] },
		startedAt: "2026-12-29T00:00:00.000Z",
		skillName: "pi:demo",
		taskType: "interactive",
		promptText: `secret token=${"sk-ant-" + "api03-AAAAbbbbCCCCdddd"}`,
		lastAssistantText: "done",
		lastModel: "anthropic/claude-opus-4-6",
		lastProvider: "anthropic",
		hasError: false,
		totalInput: 100,
		totalOutput: 50,
		totalCacheRead: 300,
		totalCacheWrite: 100,
		totalCost: 0.02,
		turns: 2,
		agyBridgeHops: 1,
		toolCalls: 4,
		toolErrors: 1,
		toolStarts: new Map(),
		...overrides,
	};
}

test("buildTraceTags includes project, skill, phase, work metadata, and subagent model env tags", () => {
	const savedFamily = process.env.PI_LANGFUSE_MODEL_FAMILY;
	const savedFallback = process.env.PI_LANGFUSE_MODEL_FALLBACK;
	process.env.PI_LANGFUSE_MODEL_FAMILY = "gpt";
	process.env.PI_LANGFUSE_MODEL_FALLBACK = "1";
	try {
		const tags = buildTraceTags("demo", "subagent:planner", {
			workId: "PROJ-42",
			workSource: "jira",
			phase: "plan",
		});
		assert.deepEqual(tags, [
			"pi",
			"harness:pi",
			"project:demo",
			"skill:subagent:planner",
			"phase:plan",
			"work:PROJ-42",
			"source:jira",
			"model_family:gpt",
			"model_fallback",
		]);
	} finally {
		if (savedFamily === undefined) delete process.env.PI_LANGFUSE_MODEL_FAMILY;
		else process.env.PI_LANGFUSE_MODEL_FAMILY = savedFamily;
		if (savedFallback === undefined) delete process.env.PI_LANGFUSE_MODEL_FALLBACK;
		else process.env.PI_LANGFUSE_MODEL_FALLBACK = savedFallback;
	}
});

test("buildGateScoreBody handles passed, failed, not_scanned, and redacts secrets in command/detail", () => {
	const failed = buildGateScoreBody("trace-1", {
		gate: "secret-scan",
		passed: false,
		status: "blocked",
		command: `curl -H '${"Authorization: " + "Bearer " + "secret1234567890"}'`,
		exitCode: 2,
		detail: `token=${"ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"}`,
	});
	assert.equal(failed.name, "secret-scan");
	assert.equal(failed.value, 0);
	assert.doesNotMatch(String(failed.comment), /secret1234567890|A1b2C3d4/);
	assert.match(String(failed.comment), /status=blocked \| cmd=.* \| exit=2 \|/);

	const notScanned = buildGateScoreBody("trace-1", {
		gate: "semgrep",
		passed: true,
		status: "not_scanned",
	});
	assert.equal(notScanned.name, "semgrep_not_scanned");
	assert.equal(notScanned.value, 1);
});

test("buildAgyHopBody, buildGenerationBody, and buildToolSpanBody preserve observation fields and redaction", () => {
	const run = makeRun({ parentObservationId: "parent-1" });
	const hop = buildAgyHopBody(run, {
		startTime: "2026-12-29T00:00:00.000Z",
		endTime: "2026-12-29T00:00:01.000Z",
		modelStr: "antigravity/gemini-4-neon",
		provider: "antigravity",
		stopReason: "toolUse",
		assistantText: "[tool_calls: bash]",
		capture: "sanitized",
	});
	assert.equal(hop.name, "pi:demo:agy-hop-1");
	assert.equal(hop.parentObservationId, "parent-1");
	assert.equal((hop.metadata as Record<string, unknown>).agy_bridge_hop, true);

	const gen = buildGenerationBody(run, {
		startTime: "2026-12-29T00:00:01.000Z",
		endTime: "2026-12-29T00:00:02.000Z",
		modelStr: "anthropic/claude-opus-4-6",
		provider: "anthropic",
		stopReason: "error",
		errorMessage: `401 key=${"sk-lf-" + "secret9999"}`,
		assistantText: "failed",
		usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0, costTotal: 0 },
		capture: "sanitized",
	});
	assert.equal(gen.level, "ERROR");
	assert.doesNotMatch(String(gen.statusMessage), /secret9999/);
	assert.equal(gen.usage, undefined);
	assert.equal((gen.metadata as Record<string, unknown>).usage_missing, true);

	const tool = buildToolSpanBody(run, {
		toolName: "bash",
		toolCallId: "tc-1",
		startTime: "2026-12-29T00:00:02.000Z",
		endTime: "2026-12-29T00:00:03.000Z",
		args: { apiKey: "top-secret-value" },
		result: `exit 1 token=${"xoxb-" + "1234567890-abc"}`,
		isError: true,
		durationMs: 1000,
		capture: "sanitized",
	});
	assert.equal(tool.name, "tool:bash");
	assert.equal(tool.level, "ERROR");
	assert.doesNotMatch(String(tool.input), /top-secret-value/);
	assert.doesNotMatch(String(tool.statusMessage), /1234567890/);
});

test("buildFinalizeEvents emits root trace + auto scores, suppresses cache_hit_rate for kiro without cache data, and emits span-update for child subagent", () => {
	const rootEvents = buildFinalizeEvents(makeRun(), {
		aborted: false,
		cwd: "/work/demo",
		sessionId: "sess-1",
		now: "2026-12-29T00:00:10.000Z",
		work: { phase: "adhoc" },
		capture: "sanitized",
	});
	assert.equal(rootEvents[0].type, "trace-create");
	assert.doesNotMatch(String(rootEvents[0].body.input), /AAAAbbbbCCCCdddd/);
	const scoreMap = new Map(
		rootEvents
			.filter((e) => e.type === "score-create")
			.map((e) => [String(e.body.name), e.body.value]),
	);
	assert.equal(scoreMap.get("turns_per_trace"), 2);
	assert.equal(scoreMap.get("tool_calls_per_trace"), 4);
	assert.equal(scoreMap.get("tool_success_rate"), 0.75);
	assert.equal(scoreMap.get("cache_hit_rate"), 0.6);

	const kiroEvents = buildFinalizeEvents(
		makeRun({ lastProvider: "kiro-claude", totalCacheRead: 0, totalCacheWrite: 0 }),
		{
			aborted: false,
			cwd: "/work/demo",
			sessionId: "sess-1",
			now: "2026-12-29T00:00:10.000Z",
			work: { phase: "adhoc" },
			capture: "sanitized",
		},
	);
	assert.equal(
		kiroEvents.some((e) => e.type === "score-create" && e.body.name === "cache_hit_rate"),
		false,
		"kiro provider without cache stats must omit cache_hit_rate",
	);

	const childEvents = buildFinalizeEvents(
		makeRun({
			isChildSubagent: true,
			subagentSpanId: "sub-span-1",
			incomingParentSpanId: "parent-span-1",
		}),
		{
			aborted: true,
			cwd: "/work/demo",
			sessionId: "sess-1",
			now: "2026-12-29T00:00:10.000Z",
			work: { phase: "review" },
			capture: "sanitized",
		},
	);
	assert.equal(childEvents.length, 1);
	assert.equal(childEvents[0].type, "span-update");
	assert.equal(childEvents[0].body.id, "sub-span-1");
	assert.equal(childEvents[0].body.level, "ERROR");
});
