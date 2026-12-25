import assert from "node:assert/strict";
import { test } from "node:test";
import { modelUnavailable, overloaded, transientFailure } from "./child-failure.ts";

test("model-not-found and key/auth failures before any tool call count as unavailable", () => {
	for (const evidence of [
		'Error: Model "kiro-claude/claude-opus-5.5" not found. Use --list-models to see available models.',
		'API key auth failed for provider kiro-claude: Failed to resolve API key for provider "kiro-claude"',
		"No API key found for openai-codex",
		"401 Unauthorized",
		'{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}',
	]) {
		assert.equal(modelUnavailable({ failed: true, madeToolCalls: false, evidence }), true, evidence);
	}
});

test("a child that already ran tools is never treated as unavailable", () => {
	assert.equal(modelUnavailable({ failed: true, madeToolCalls: true, evidence: "401 Unauthorized" }), false);
});

test("other failures and successes are not unavailable", () => {
	assert.equal(modelUnavailable({ failed: true, madeToolCalls: false, evidence: "Subagent exited with code 1: boom" }), false);
	assert.equal(modelUnavailable({ failed: false, madeToolCalls: false, evidence: "401" }), false);
	assert.equal(modelUnavailable({ failed: true, madeToolCalls: false, evidence: "rate limit 429" }), false);
});

test("a 401 that is not an auth error does not count", () => {
	for (const evidence of ["at run (/src/foo.ts:401:12)", "took 401 ms", "/proj-401/build failed"]) {
		assert.equal(modelUnavailable({ failed: true, madeToolCalls: false, evidence }), false, evidence);
	}
});

test("OpenAI-style key errors count as unavailable", () => {
	for (const evidence of ['{"error":{"code":"invalid_api_key"}}', "401 Incorrect API key provided: sk-..."]) {
		assert.equal(modelUnavailable({ failed: true, madeToolCalls: false, evidence }), true, evidence);
	}
});

test("overloaded is retryable elsewhere but is not a limit", () => {
	assert.equal(overloaded({ failed: true, madeToolCalls: false, evidence: '529 {"type":"error","error":{"type":"overloaded_error"}}' }), true);
	assert.equal(overloaded({ failed: true, madeToolCalls: true, evidence: "overloaded" }), false);
	assert.equal(overloaded({ failed: true, madeToolCalls: true, canRetry: true, evidence: "overloaded" }), true);
	assert.equal(overloaded({ failed: true, madeToolCalls: false, evidence: "at x.ts:529:1" }), false);
});

test("transientFailure matches 500/502/503/504, network resets, fetch failed, socket hang up, and empty final output", () => {
	for (const evidence of [
		"500 Internal Server Error",
		"HTTP 502",
		"503 Service Unavailable",
		'504 {"error":"timeout"}',
		"status 503 from upstream",
		"read ECONNRESET",
		"TypeError: fetch failed",
		"socket hang up",
		"Subagent exited 0 with empty final output (stopReason=stop, turns=1, outputTokens=0, thinking=no, toolCalls=no)",
	]) {
		assert.equal(transientFailure({ failed: true, madeToolCalls: false, evidence }), true, evidence);
	}
	for (const evidence of [
		"at x.ts:500:1",
		"took 502 ms",
		"/proj-503/build failed",
		"syntax error",
		"line 500: unexpected token",
		"AssertionError: expected 200, got 500",
		"Function returned 503 instead of 200",
		"error: 500 items exceeds limit",
	]) {
		assert.equal(transientFailure({ failed: true, madeToolCalls: false, evidence }), false, evidence);
	}
	assert.equal(transientFailure({ failed: false, madeToolCalls: false, evidence: "503 Service Unavailable" }), false);
	assert.equal(transientFailure({ failed: true, madeToolCalls: true, evidence: "503 Service Unavailable" }), false);
	assert.equal(transientFailure({ failed: true, madeToolCalls: true, canRetry: true, evidence: "503 Service Unavailable" }), true);
});
