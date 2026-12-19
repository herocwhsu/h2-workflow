import assert from "node:assert/strict";
import { test } from "node:test";
import { tierCandidates } from "./tier-allocation.ts";

const usable = [
	"anthropic/claude-opus-5-5",
	"antigravity/claude-opus-5-5",
	"antigravity/gemini-4-neon",
	"antigravity/gemini-4-hydrogen",
	"local/llama",
];

test("tier ids in order, each offered by usable providers in preference order", () => {
	const got = tierCandidates(["claude-opus-5.5", "claude-opus-5-5", "gpt-5.6-terra", "gemini-4-neon"], ["kiro-claude", "anthropic", "antigravity"], usable);
	assert.deepEqual(got, ["anthropic/claude-opus-5-5", "antigravity/claude-opus-5-5", "antigravity/gemini-4-neon"]);
});

test("providers missing from the preference list come last", () => {
	const got = tierCandidates(["claude-opus-5-5"], ["antigravity"], usable);
	assert.deepEqual(got, ["antigravity/claude-opus-5-5", "anthropic/claude-opus-5-5"]);
});

test("no usable tier model gives no candidates", () => {
	assert.deepEqual(tierCandidates(["gpt-5.6-terra"], [], usable), []);
});
