import assert from "node:assert/strict";
import { test } from "node:test";
import {
	antigravityOutsideAgentSection,
	antigravitySubagentSection,
	isAntigravityProvider,
} from "./antigravity-bridge.ts";

test("isAntigravityProvider matches only antigravity", () => {
	assert.equal(isAntigravityProvider("antigravity"), true);
	assert.equal(isAntigravityProvider("ANTIGRAVITY"), true);
	assert.equal(isAntigravityProvider("kiro-claude"), false);
	assert.equal(isAntigravityProvider("anthropic"), false);
	assert.equal(isAntigravityProvider(undefined), false);
});

test("antigravityOutsideAgentSection uses private mktemp dir, detached --prompt-file, and PID/exit tracking", () => {
	const text = antigravityOutsideAgentSection({
		host: { agents: ["kiro-cli:claude", "kiro-cli:gpt", "agy:gemini"] },
		scriptPath: "/path/to/h2-workflow/scripts/outside-agent.sh",
		from: "gemini",
	});
	assert.match(text, /pi__outside_agent/);
	assert.match(text, /call_mcp_tool/);
	assert.match(text, /kiro-cli:claude/);
	assert.match(text, /mktemp -d/);
	assert.match(text, /nohup sh -c /);
	assert.match(text, /\/path\/to\/h2-workflow\/scripts\/outside-agent\.sh gemini/);
	assert.match(text, /--prompt-file "\$4\/prompt\.txt"/);
	assert.match(text, /EXIT=\$\?/);
	assert.match(text, /\$dir\/pid/);
	assert.match(text, /3[- ]?min/i);
	assert.doesNotMatch(text, /\/tmp\/outside-/);
	assert.doesNotMatch(text, /"<prompt>"/);
	assert.doesNotMatch(text, /--cwd <repo>/);
});

test("antigravityOutsideAgentSection shell-quotes script paths with spaces or single quotes", () => {
	const text = antigravityOutsideAgentSection({
		host: undefined,
		scriptPath: "/opt/my dir/it's/outside-agent.sh",
		from: "claude",
	});
	assert.match(text, /outside-agent\.sh status/);
	assert.match(text, /'\/opt\/my dir\/it'\\''s\/outside-agent\.sh' claude/);
});

test("antigravitySubagentSection names lazy MCP tool, roles, and detached timeout guidance", () => {
	const text = antigravitySubagentSection(["scout", "planner", "reviewer-spec", "reviewer-edge"]);
	assert.match(text, /pi__subagent/);
	assert.match(text, /call_mcp_tool/);
	assert.match(text, /reviewer-spec/);
	assert.match(text, /reviewer-edge/);
	assert.match(text, /3[- ]?min/i);
	assert.match(text, /--prompt-file/);
});

test("antigravitySubagentSection handles empty role list without broken punctuation", () => {
	const text = antigravitySubagentSection([]);
	assert.match(text, /pi__subagent/);
	assert.doesNotMatch(text, /Roles:\s*\./);
});
