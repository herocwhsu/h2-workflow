import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import outsideAgentExtension, { familyOf } from "./outside-agent.ts";

function setupOutsideTool() {
	let execute:
		| ((
				id: string,
				params: Record<string, unknown>,
				signal: AbortSignal | undefined,
				onUpdate: unknown,
				ctx: unknown,
		  ) => Promise<{ content: Array<{ text?: string }>; details: { isError?: boolean } }>)
		| undefined;
	const api = {
		on() {},
		registerCommand() {},
		registerTool(spec: { name: string; execute: typeof execute }) {
			if (spec.name === "outside_agent") execute = spec.execute;
		},
	} as unknown as ExtensionAPI;
	outsideAgentExtension(api);
	assert.ok(execute, "outside_agent tool must register");
	return execute!;
}

test("familyOf returns unknown for unrecognized providers and models", () => {
	assert.equal(familyOf("anthropic", "claude-opus-5-5"), "claude");
	assert.equal(familyOf("openai-codex", "gpt-6.1-sol"), "openai");
	assert.equal(familyOf("antigravity", "gemini-4-neon"), "gemini");
	assert.equal(familyOf("local", "llama-3"), "unknown");
	assert.equal(familyOf(undefined, undefined), "unknown");
});

test("outside_agent fails loud on empty stdout or missing used= metadata and forwards unknown caller family", async () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "outside-ext-"));
	const script = path.join(tmp, "fake-outside.sh");
	const argvLog = path.join(tmp, "argv.log");
	fs.writeFileSync(
		script,
		`#!/bin/sh
if [ "$1" = "status" ]; then
  echo '{"agents":["direct:claude"],"families":["claude"],"runners":["direct"]}'
  exit 0
fi
printf '%s\\n' "$@" > "$FAKE_ARGV_LOG"
case "$FAKE_MODE" in
  empty_stdout)
    echo "[outside-agent] used=direct:claude model=opus family=claude same_family=false skipped=-" >&2
    exit 0
    ;;
  missing_used)
    echo "Review looks fine"
    echo "[outside-agent] some unrelated log" >&2
    exit 0
    ;;
  degraded)
    echo "Review looks fine"
    echo "[outside-agent] used=direct:claude model=opus family=claude same_family=true skipped=direct:gpt(rate_limit until 12:00)" >&2
    exit 0
    ;;
esac
`,
		{ mode: 0o755 },
	);

	const saved = { ...process.env };
	process.env.OUTSIDE_AGENT_SH = script;
	process.env.FAKE_ARGV_LOG = argvLog;
	delete process.env.H2_WORKFLOW_DISABLE_OUTSIDE;

	try {
		const execTool = setupOutsideTool();
		const unknownCtx = { cwd: tmp, model: { provider: "local", id: "llama-3" } };

		process.env.FAKE_MODE = "empty_stdout";
		const emptyRes = await execTool("t1", { purpose: "review", prompt: "check" }, undefined, undefined, unknownCtx);
		assert.equal(emptyRes.details.isError, true, "exit 0 with empty stdout must fail loud");
		assert.match(emptyRes.content[0]?.text ?? "", /empty output/i);
		const passedArgs = fs.readFileSync(argvLog, "utf8").trim().split("\n");
		const fromIdx = passedArgs.indexOf("--from");
		assert.equal(passedArgs[fromIdx + 1], "unknown", "unknown session model must pass --from unknown");

		process.env.FAKE_MODE = "missing_used";
		const noMetaRes = await execTool("t2", { purpose: "review", prompt: "check" }, undefined, undefined, unknownCtx);
		assert.equal(noMetaRes.details.isError, true, "exit 0 without used= metadata must fail loud");
		assert.match(noMetaRes.content[0]?.text ?? "", /used=/i);

		process.env.FAKE_MODE = "degraded";
		const degRes = await execTool(
			"t3",
			{ purpose: "review", prompt: "check" },
			undefined,
			undefined,
			{ cwd: tmp, model: { provider: "anthropic", id: "claude-opus-5-5" } },
		);
		assert.equal(degRes.details.isError, false);
		const text = degRes.content[0]?.text ?? "";
		assert.match(text, /WARNING: same model family as caller/);
		assert.match(text, /skipped: direct:gpt\(rate_limit until 12:00\)/);
		assert.match(text, /Review looks fine/);
	} finally {
		process.env = saved;
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("outside_agent forwards needs as --needs and describes agents without git", async () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "outside-needs-"));
	const script = path.join(tmp, "fake-outside.sh");
	const argvLog = path.join(tmp, "argv.log");
	fs.writeFileSync(
		script,
		`#!/bin/sh
if [ "$1" = "status" ]; then
  echo '{"agents":["kiro-cli:claude","kiro-gw:claude"],"families":["claude"],"runners":["kiro-cli","kiro-gw"],"capabilities":{"kiro-cli:claude":["read","grep"],"kiro-gw:claude":["read","grep","git_read"]}}'
  exit 0
fi
printf '%s\\n' "$@" > "$FAKE_ARGV_LOG"
echo ok
echo "[outside-agent] used=kiro-gw:claude model=m family=claude same_family=false skipped=-" >&2
`,
		{ mode: 0o755 },
	);
	const saved = { ...process.env };
	process.env.OUTSIDE_AGENT_SH = script;
	process.env.FAKE_ARGV_LOG = argvLog;
	delete process.env.H2_WORKFLOW_DISABLE_OUTSIDE;
	try {
		let spec: { description: string; execute: (...a: unknown[]) => Promise<{ details: { isError?: boolean } }> } | undefined;
		const api = {
			on() {},
			registerCommand() {},
			registerTool(t: typeof spec & { name: string }) {
				if (t.name === "outside_agent") spec = t;
			},
		} as unknown as ExtensionAPI;
		outsideAgentExtension(api);
		assert.match(spec?.description ?? "", /without git in plain review: kiro-cli:claude/);
		const res = await spec!.execute(
			"n1",
			{ purpose: "review", prompt: "check", needs: ["git_read"] },
			undefined,
			undefined,
			{ cwd: tmp, model: { provider: "openai-codex", id: "gpt-6.1-sol" } },
		);
		assert.equal(res.details.isError, false);
		const args = fs.readFileSync(argvLog, "utf8").trim().split("\n");
		assert.equal(args[args.indexOf("--needs") + 1], "git_read");
	} finally {
		process.env = saved;
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

function setupExtension(envOverrides: Record<string, string | undefined> = {}) {
	const saved = { ...process.env };
	for (const [k, v] of Object.entries(envOverrides)) {
		if (v === undefined) delete process.env[k];
		else process.env[k] = v;
	}
	const handlers = new Map<string, Array<(...args: unknown[]) => unknown>>();
	const api = {
		on(event: string, fn: (...args: unknown[]) => unknown) {
			const list = handlers.get(event) ?? [];
			list.push(fn);
			handlers.set(event, list);
		},
		registerCommand() {},
		registerTool() {},
	} as unknown as ExtensionAPI;
	try {
		outsideAgentExtension(api);
	} finally {
		process.env = saved;
	}
	return handlers;
}

test("before_agent_start injects h2-outside-agent section only for antigravity provider", () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "outside-agent-pi-test-"));
	const fakeScript = path.join(tmp, "outside-agent.sh");
	fs.writeFileSync(
		fakeScript,
		`#!/bin/sh\necho '{"agents":["kiro-cli:claude","kiro-cli:gpt"],"families":["claude","gpt"],"runners":["kiro-cli"]}'\n`,
		{ mode: 0o755 },
	);
	try {
		const handlers = setupExtension({ OUTSIDE_AGENT_SH: fakeScript, H2_WORKFLOW_DISABLE_OUTSIDE: undefined });
		const beforeStart = handlers.get("before_agent_start") ?? [];
		assert.ok(beforeStart.length > 0, "outside-agent must register before_agent_start");

		// Non-antigravity master: must NOT inject any section
		const claudeEvent = { systemPromptOptions: { sections: {} as Record<string, string> } };
		for (const fn of beforeStart) fn(claudeEvent, { model: { provider: "kiro-claude", id: "claude-opus-5.5" } });
		assert.equal(claudeEvent.systemPromptOptions.sections["h2-outside-agent"], undefined);

		// Antigravity gemini master: injects lazy MCP + outside-agent.sh guidance with --from gemini
		const agyGeminiEvent = { systemPromptOptions: { sections: {} as Record<string, string> } };
		const savedScript = process.env.OUTSIDE_AGENT_SH;
		process.env.OUTSIDE_AGENT_SH = fakeScript;
		try {
			for (const fn of beforeStart) {
				fn(agyGeminiEvent, { model: { provider: "antigravity", id: "gemini-pro-orchestrator-neon" } });
			}
			const section = agyGeminiEvent.systemPromptOptions.sections["h2-outside-agent"];
			assert.ok(section, "antigravity model must receive h2-outside-agent section");
			assert.match(section, /pi__outside_agent/);
			assert.match(section, /kiro-cli:claude/);
			assert.match(section, /mktemp -d/);
			assert.match(section, /--prompt-file/);
			assert.match(section, new RegExp(`${fakeScript.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")} gemini`));

			// Switching to antigravity Claude model updates the from-family argument to claude
			const agyClaudeEvent = { systemPromptOptions: { sections: {} as Record<string, string> } };
			for (const fn of beforeStart) {
				fn(agyClaudeEvent, { model: { provider: "antigravity", id: "claude-opus-5-5" } });
			}
			assert.match(
				agyClaudeEvent.systemPromptOptions.sections["h2-outside-agent"] ?? "",
				new RegExp(`${fakeScript.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")} claude`),
			);
		} finally {
			if (savedScript === undefined) delete process.env.OUTSIDE_AGENT_SH;
			else process.env.OUTSIDE_AGENT_SH = savedScript;
		}
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("H2_WORKFLOW_DISABLE_OUTSIDE=1 skips registering before_agent_start", () => {
	const handlers = setupExtension({ H2_WORKFLOW_DISABLE_OUTSIDE: "1" });
	assert.equal((handlers.get("before_agent_start") ?? []).length, 0);
});
