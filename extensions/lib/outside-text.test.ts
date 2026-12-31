import assert from "node:assert/strict";
import { test } from "node:test";
import { describeOutsideAgents, parseUsedLine, usedHeader } from "./outside-text.ts";

test("parseUsedLine reads the agent, tier, model, family, same_family and skipped fields", () => {
	const stderr = "noise\nused=agy:gemini tier=better model=gemini-4-neon-medium skipped=direct:claude(precheck: x)\n";
	assert.deepEqual(parseUsedLine(stderr), {
		agent: "agy:gemini",
		tier: "better",
		model: "gemini-4-neon-medium",
		skipped: "direct:claude(precheck: x)",
	});
	assert.deepEqual(parseUsedLine("used=direct:claude skipped=-"), {
		agent: "direct:claude",
		tier: undefined,
		model: undefined,
	});
	assert.equal(parseUsedLine("nothing here"), undefined);

	const modern =
		"[outside-agent] used=direct:pi tier=- model=anthropic/claude-opus-5-5 family=claude same_family=true source=settings.json defaultModel (mtime 2026-01-01 10:00) skipped=direct:gpt(rate_limit until 2026-12-31 02:00),agy:gemini(precheck: missing)\n";
	assert.deepEqual(parseUsedLine(modern), {
		agent: "direct:pi",
		tier: "-",
		model: "anthropic/claude-opus-5-5",
		family: "claude",
		sameFamily: "true",
		source: "settings.json defaultModel (mtime 2026-01-01 10:00)",
		skipped: "direct:gpt(rate_limit until 2026-12-31 02:00),agy:gemini(precheck: missing)",
	});
});

test("direct pi header preserves the full model source and surfaces same-family and skipped notes", () => {
	const used = parseUsedLine(
		"used=direct:pi tier=- model=anthropic/claude-opus-5-5 source=settings.json defaultModel (mtime 2026-01-01 10:00) skipped=-",
	);
	assert.ok(used);
	assert.equal(
		usedHeader(used),
		"[outside_agent used direct:pi (anthropic/claude-opus-5-5, source: settings.json defaultModel (mtime 2026-01-01 10:00))]",
	);

	const degraded = parseUsedLine(
		"[outside-agent] used=direct:pi tier=- model=anthropic/claude-opus-5-5 family=claude same_family=true source=settings.json defaultModel (mtime 2026-01-01 10:00) skipped=direct:gpt(rate_limit until 12:00)",
	);
	assert.ok(degraded);
	const hdr = usedHeader(degraded);
	assert.match(hdr, /WARNING: same model family as caller/);
	assert.match(hdr, /skipped: direct:gpt\(rate_limit until 12:00\)/);
	assert.match(hdr, /source: settings\.json defaultModel/);

	const unverified = parseUsedLine(
		"[outside-agent] used=agy:gemini model=custom-alias family=unknown same_family=unknown skipped=-",
	);
	assert.ok(unverified);
	assert.match(usedHeader(unverified), /WARNING: model family diversity unverified/);

	const clean = parseUsedLine(
		"[outside-agent] used=agy:gemini tier=better model=gemini-4-neon-medium family=gemini same_family=false skipped=-",
	);
	assert.ok(clean);
	assert.doesNotMatch(usedHeader(clean), /WARNING|skipped:/);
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

test("describeOutsideAgents says which enabled agents lack git in plain review", () => {
	const text = describeOutsideAgents({
		agents: ["kiro-cli:claude", "kiro-gw:claude"],
		capabilities: { "kiro-cli:claude": ["read", "grep"], "kiro-gw:claude": ["read", "grep", "git_read"] },
	});
	assert.match(text, /without git in plain review: kiro-cli:claude/);
	assert.match(text, /needs/);
	assert.match(text, /scope/i);
});

test("describeOutsideAgents stays silent about git when every agent has it or capabilities are unknown", () => {
	assert.doesNotMatch(
		describeOutsideAgents({ agents: ["kiro-gw:claude"], capabilities: { "kiro-gw:claude": ["read", "grep", "git_read"] } }),
		/without git/,
	);
	assert.doesNotMatch(describeOutsideAgents({ agents: ["kiro-cli:claude"] }), /without git/);
});

test("describeOutsideAgents uses resolved status families for direct pi", () => {
	assert.match(describeOutsideAgents({ agents: ["direct:pi"], families: ["claude"] }), /families: claude/);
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
