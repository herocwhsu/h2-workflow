import assert from "node:assert/strict";
import { test } from "node:test";
import { describeOutsideAgents, parseUsedLine, usedHeader } from "./outside-text.ts";

test("parseUsedLine reads the agent, tier and model the script used", () => {
	const stderr = "noise\nused=agy:gemini tier=better model=gemini-4-neon-medium skipped=direct:claude(precheck: x)\n";
	assert.deepEqual(parseUsedLine(stderr), { agent: "agy:gemini", tier: "better", model: "gemini-4-neon-medium" });
	assert.deepEqual(parseUsedLine("used=direct:claude skipped=-"), { agent: "direct:claude", tier: undefined, model: undefined });
	assert.equal(parseUsedLine("nothing here"), undefined);
});

test("usedHeader shows what actually ran", () => {
	assert.equal(
		usedHeader({ agent: "agy:gemini", tier: "better", model: "gemini-4-neon-medium" }),
		"[outside_agent used agy:gemini (gemini-4-neon-medium, better)]",
	);
	assert.equal(usedHeader({ agent: "direct:claude" }), "[outside_agent used direct:claude]");
});

test("describeOutsideAgents lists only what this host can run", () => {
	const text = describeOutsideAgents({ agents: ["agy:gemini", "direct:claude"] });
	assert.match(text, /agy:gemini/);
	assert.match(text, /direct:claude/);
	assert.match(text, /families: claude, gemini/);
	assert.doesNotMatch(text, /codex|kiro|gpt/);
});

test("describeOutsideAgents without host info says so instead of listing everything", () => {
	const text = describeOutsideAgents(undefined);
	assert.match(text, /outside-agent\.sh status/);
	assert.doesNotMatch(text, /codex|kiro/);
});

test("parseUsedLine reads the line as outside_agent.py prints it", () => {
	const stderr = "[outside-agent] trying agy:gemini\n[outside-agent] used=agy:gemini tier=better model=gemini-4-neon-medium skipped=-\n";
	assert.deepEqual(parseUsedLine(stderr), { agent: "agy:gemini", tier: "better", model: "gemini-4-neon-medium" });
});
