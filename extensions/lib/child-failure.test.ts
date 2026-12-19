import assert from "node:assert/strict";
import { test } from "node:test";
import { modelUnavailable, overloaded } from "./child-failure.ts";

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
	assert.equal(overloaded({ failed: true, madeToolCalls: false, evidence: "at x.ts:529:1" }), false);
});
