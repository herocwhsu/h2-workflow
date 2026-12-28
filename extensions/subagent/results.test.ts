import assert from "node:assert/strict";
import { test } from "node:test";
import type { Message } from "@earendil-works/pi-ai";
import {
	aggregateUsage,
	classifyExit,
	createUnstartedResult,
	getFailureEvidence,
	getFailureSummary,
	getFinalOutput,
	getResultOutput,
	madeToolCalls,
	type SingleResult,
	substitutePrevious,
	truncateParallelOutput,
} from "./results.ts";

const assistant = (content: unknown[]): Message => ({ role: "assistant", content }) as unknown as Message;

const result = (over: Partial<SingleResult> = {}): SingleResult => ({
	...createUnstartedResult("worker", "do it", undefined, "failed"),
	status: "completed",
	...over,
});

test("the final output is the last assistant text", () => {
	const messages = [
		assistant([{ type: "text", text: "first" }]),
		{ role: "toolResult", content: [] } as unknown as Message,
		assistant([{ type: "toolCall", name: "bash", arguments: {} }, { type: "text", text: "last" }]),
	];
	assert.equal(getFinalOutput(messages), "last");
	assert.equal(getFinalOutput([]), "");
	assert.equal(madeToolCalls(result({ messages })), true);
	assert.equal(madeToolCalls(result({ messages: [assistant([{ type: "text", text: "x" }])] })), false);
});

test("a failed result reports each distinct piece of evidence once", () => {
	const r = result({ status: "failed", errorMessage: "boom", stderr: "boom\n", terminationSignal: "SIGTERM" });
	assert.equal(getFailureEvidence(r), "Error: boom\n\nSignal: SIGTERM");
	assert.equal(getResultOutput(r), getFailureEvidence(r));
	assert.equal(getFailureSummary(r), "boom");
	assert.equal(getFailureSummary(result({ status: "failed", terminationSignal: "SIGKILL" })), "Terminated by signal SIGKILL");
	assert.equal(getResultOutput(result()), "(no output)");
});

test("classifyExit: abort wins, then spawn error, signal, exit code, stop reason", () => {
	const ok = { code: 0, signal: null };
	assert.deepEqual(classifyExit({}, { code: 1, signal: null }, true), { status: "aborted", errorMessage: "Subagent was aborted" });
	assert.deepEqual(classifyExit({}, { code: null, signal: null, spawnError: new Error("ENOENT") }, false), {
		status: "failed",
		errorMessage: "Failed to spawn subagent: ENOENT",
	});
	assert.equal(classifyExit({}, { code: null, signal: "SIGKILL" }, false).errorMessage, "Subagent terminated by signal SIGKILL");
	assert.deepEqual(classifyExit({ errorMessage: "429 quota" }, { code: 1, signal: null }, false), {
		status: "failed",
		errorMessage: "429 quota",
	});
	assert.equal(classifyExit({ stopReason: "error" }, ok, false).status, "failed");
	assert.equal(classifyExit({ stopReason: "aborted" }, ok, false).status, "aborted");
	assert.equal(classifyExit({ stopReason: "stop" }, ok, false).status, "completed");
});

test("parallel output is capped by bytes without splitting a character", () => {
	assert.equal(truncateParallelOutput("short"), "short");
	const out = truncateParallelOutput("é".repeat(40 * 1024));
	assert.match(out, /\[Output truncated: \d+ bytes omitted/);
	assert.ok(!out.includes("\uFFFD"));
	assert.ok(Buffer.byteLength(out.split("\n\n[Output")[0], "utf8") <= 50 * 1024);
});

test("usage is summed across results, except the context size", () => {
	const usage = { input: 1, output: 2, cacheRead: 3, cacheWrite: 4, cost: 0.5, contextTokens: 9, turns: 1 };
	const total = aggregateUsage([result({ usage }), result({ usage })]);
	assert.deepEqual(total, { input: 2, output: 4, cacheRead: 6, cacheWrite: 8, cost: 1, contextTokens: 0, turns: 2 });
});

test("getFinalOutput joins non-empty text blocks and skips whitespace-only assistant messages", () => {
	const messages = [
		assistant([{ type: "text", text: "earlier" }]),
		assistant([{ type: "text", text: "   " }, { type: "thinking", thinking: "hmm" }]),
		assistant([{ type: "text", text: "" }, { type: "toolCall", name: "read", arguments: {} }]),
	];
	assert.equal(getFinalOutput(messages), "earlier");

	const multi = [
		assistant([
			{ type: "text", text: "   " },
			{ type: "text", text: "part one" },
			{ type: "toolCall", name: "bash", arguments: {} },
			{ type: "text", text: "part two" },
		]),
	];
	assert.equal(getFinalOutput(multi), "part one\npart two");
});

test("classifyExit treats zero-exit with empty final output as failed with diagnostic details", () => {
	const ok = { code: 0, signal: null };
	const messages = [assistant([{ type: "thinking", thinking: "pondering" }, { type: "text", text: "  " }])];
	const res = classifyExit(
		{ stopReason: "stop", messages, usage: { turns: 2, output: 42 } },
		ok,
		false,
		getFinalOutput(messages),
	);
	assert.equal(res.status, "failed");
	assert.match(res.errorMessage ?? "", /empty final output/i);
	assert.match(res.errorMessage ?? "", /stopReason=stop/);
	assert.match(res.errorMessage ?? "", /turns=2/);
	assert.match(res.errorMessage ?? "", /outputTokens=42/);
	assert.match(res.errorMessage ?? "", /thinking=yes/);
	assert.match(res.errorMessage ?? "", /toolCalls=no/);

	const withOutput = classifyExit(
		{ stopReason: "stop", messages: [assistant([{ type: "text", text: "ok" }])], usage: { turns: 1, output: 5 } },
		ok,
		false,
		"ok",
	);
	assert.equal(withOutput.status, "completed");
});

test("substitutePrevious preserves JS replacement special sequences literally", () => {
	const raw = "cost=$$ match=$& before=$` after=$' group=$1";
	assert.equal(
		substitutePrevious("Review: {previous} | again: {previous}", raw),
		`Review: ${raw} | again: ${raw}`,
	);
});
