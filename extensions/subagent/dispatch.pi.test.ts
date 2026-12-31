import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import subagentExtension from "./index.ts";
import type { SubagentDetails } from "./results.ts";

function makeFakePi(dir: string): { binPath: string; logPath: string } {
	const binPath = path.join(dir, "fake-pi.mjs");
	const logPath = path.join(dir, "calls.jsonl");
	const script = `#!/usr/bin/env node
import * as fs from "node:fs";
const args = process.argv.slice(2);
const modelIdx = args.indexOf("--model");
const model = modelIdx >= 0 ? args[modelIdx + 1] : "default";
const task = args[args.length - 1] || "";
const logPath = process.env.FAKE_PI_LOG;
fs.appendFileSync(logPath, JSON.stringify({ model, task, args }) + "\\n");

function emitMsg(msg) {
	const line = JSON.stringify({ type: "message_end", message: msg }) + "\\n";
	if (task.includes("SPLIT_UTF8")) {
		const buf = Buffer.from(line, "utf8");
		// Split right inside a 3-byte UTF-8 character ("中")
		const idx = buf.indexOf(0xe4);
		if (idx > 0) {
			process.stdout.write(buf.subarray(0, idx + 1));
			setTimeout(() => process.stdout.write(buf.subarray(idx + 1)), 20);
			return;
		}
	}
	process.stdout.write(line);
}

if (model === "prov/overloaded") {
	emitMsg({
		role: "assistant",
		provider: "prov",
		model: "overloaded",
		content: [],
		stopReason: "error",
		errorMessage: "529 overloaded_error",
		usage: { input: 1, output: 0, cacheRead: 0, cacheWrite: 0, cost: { total: 0 }, totalTokens: 1 },
	});
	process.exit(1);
}

if (model === "prov/partial-fail") {
	emitMsg({
		role: "assistant",
		provider: "prov",
		model: "partial-fail",
		content: [{ type: "toolCall", id: "c1", name: "edit", arguments: { path: "x.ts" } }],
		stopReason: "toolUse",
		usage: { input: 5, output: 5, cacheRead: 0, cacheWrite: 0, cost: { total: 0.01 }, totalTokens: 10 },
	});
	emitMsg({
		role: "assistant",
		provider: "prov",
		model: "partial-fail",
		content: [],
		stopReason: "error",
		errorMessage: "529 overloaded_error after edit",
		usage: { input: 1, output: 0, cacheRead: 0, cacheWrite: 0, cost: { total: 0 }, totalTokens: 1 },
	});
	process.exit(1);
}

const reply = task.includes("EMIT_SPECIAL")
	? "special=$$ match=$& after=$' group=$1"
	: task.includes("SPLIT_UTF8")
		? "中文OK"
		: \`ok:\${model}:\${task}\`;

emitMsg({
	role: "assistant",
	provider: model.includes("/") ? model.split("/")[0] : "prov",
	model: model.includes("/") ? model.split("/")[1] : model,
	content: [{ type: "text", text: reply }],
	stopReason: "stop",
	usage: { input: 10, output: 5, cacheRead: 0, cacheWrite: 0, cost: { total: 0.001 }, totalTokens: 15 },
});
`;
	fs.writeFileSync(binPath, script, { mode: 0o755 });
	return { binPath, logPath };
}

function writeAgent(dir: string, name: string, frontmatter: string, body = "Be concise."): void {
	const agentsDir = path.join(dir, "agents");
	fs.mkdirSync(agentsDir, { recursive: true });
	fs.writeFileSync(path.join(agentsDir, `${name}.md`), `---\nname: ${name}\ndescription: test\n${frontmatter}\n---\n\n${body}\n`, "utf8");
}

function setupSubagentExtension() {
	let execute:
		| ((
				id: string,
				params: Record<string, unknown>,
				signal: AbortSignal | undefined,
				onUpdate: unknown,
				ctx: unknown,
		  ) => Promise<{ content: Array<{ text?: string }>; details: SubagentDetails }>)
		| undefined;
	const handlers = new Map<string, Array<(...args: unknown[]) => unknown>>();
	const api = {
		on(event: string, fn: (...args: unknown[]) => unknown) {
			const list = handlers.get(event) ?? [];
			list.push(fn);
			handlers.set(event, list);
		},
		registerCommand() {},
		registerTool(spec: { name: string; execute: typeof execute }) {
			if (spec.name === "subagent") execute = spec.execute;
		},
	} as unknown as ExtensionAPI;
	subagentExtension(api);
	assert.ok(execute, "subagent tool must register");
	return { execute: execute!, handlers };
}

function setupSubagentTool() {
	return setupSubagentExtension().execute;
}

function makeCtx(
	cwd: string,
	models: Array<{ provider: string; id: string }>,
	opts: { hasUI?: boolean; trusted?: boolean; confirmResult?: boolean; onConfirm?: () => void } = {},
) {
	return {
		cwd,
		hasUI: opts.hasUI ?? false,
		isProjectTrusted: () => opts.trusted ?? false,
		model: models[0],
		modelRegistry: { getAvailable: () => models },
		ui: {
			confirm: async () => {
				opts.onConfirm?.();
				return opts.confirmResult ?? true;
			},
			notify: () => {},
		},
	};
}

test("subagent dispatch: UTF-8 streaming, retry on overload, no retry after tool call, chain $$-safe, parallel", async () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "subagent-dispatch-"));
	const agentDir = path.join(tmp, "agent");
	const workDir = path.join(tmp, "work");
	fs.mkdirSync(agentDir, { recursive: true });
	fs.mkdirSync(workDir, { recursive: true });
	const { binPath, logPath } = makeFakePi(tmp);

	const models = [
		{ provider: "prov", id: "overloaded" },
		{ provider: "prov", id: "healthy" },
		{ provider: "prov", id: "partial-fail" },
	];
	// Seed host-models cache so probe doesn't run real pi --list-models
	const stateDir = path.join(agentDir, "state");
	fs.mkdirSync(stateDir, { recursive: true });
	const specs = models.map((m) => `${m.provider}/${m.id}`);
	fs.writeFileSync(
		path.join(stateDir, "host-models.json"),
		JSON.stringify({
			schemaVersion: 1,
			probedAt: new Date().toISOString(),
			inventory: [...specs].sort().join(","),
			usable: specs,
			unusable: {},
		}),
		"utf8",
	);

	writeAgent(agentDir, "retry-worker", "model: prov/overloaded, prov/healthy\ntools: read, edit");
	writeAgent(agentDir, "partial-worker", "model: prov/partial-fail, prov/healthy\ntools: read, edit");
	writeAgent(agentDir, "plain-worker", "model: prov/healthy\ntools: read, edit");

	const savedEnv = { ...process.env };
	process.env.PI_CODING_AGENT_DIR = agentDir;
	process.env.H2_LIMITS_FILE = path.join(stateDir, "limits.json");
	process.env.H2_WORKFLOW_DISABLE_QUOTA = "1";
	process.env.H2_SUBAGENT_PI_BIN = binPath;
	process.env.FAKE_PI_LOG = logPath;

	try {
		const execTool = setupSubagentTool();
		const ctx = makeCtx(workDir, models);

		// 1. Single mode with split multibyte UTF-8
		const utf8Res = await execTool("t1", { agent: "plain-worker", task: "SPLIT_UTF8" }, undefined, undefined, ctx);
		assert.equal(utf8Res.details.isError, false);
		assert.match(utf8Res.content[0]?.text ?? "", /\n\n中文OK$/);
		assert.ok(!(utf8Res.content[0]?.text ?? "").includes("\ufffd"));

		// 2. Retry loop: first candidate fails with 529 overloaded before tool calls -> retries second candidate and succeeds
		const beforeRetry = fs.readFileSync(logPath, "utf8").trim().split("\n").length;
		const retryRes = await execTool("t2", { agent: "retry-worker", task: "do work" }, undefined, undefined, ctx);
		assert.equal(retryRes.details.isError, false, `expected retry to succeed: ${JSON.stringify(retryRes.details)}`);
		assert.match(retryRes.content[0]?.text ?? "", /ok:prov\/healthy/);
		const retryCalls = fs
			.readFileSync(logPath, "utf8")
			.trim()
			.split("\n")
			.slice(beforeRetry)
			.map((l) => JSON.parse(l).model);
		assert.deepEqual(retryCalls, ["prov/overloaded", "prov/healthy"]);

		// 3. Partial-work safety: first candidate made an edit tool call then failed -> MUST NOT retry second candidate
		const beforeLines = fs.readFileSync(logPath, "utf8").trim().split("\n").length;
		const partialRes = await execTool("t3", { agent: "partial-worker", task: "edit something" }, undefined, undefined, ctx);
		const afterLines = fs.readFileSync(logPath, "utf8").trim().split("\n").length;
		assert.equal(partialRes.details.isError, true, "partial work failure must NOT retry and must report error");
		assert.equal(afterLines - beforeLines, 1, "must invoke only 1 model attempt when tool calls were already made");

		// 4. Chain mode: {previous} containing $$ and $& passes literally to step 2
		const chainRes = await execTool(
			"t4",
			{
				chain: [
					{ agent: "plain-worker", task: "EMIT_SPECIAL" },
					{ agent: "plain-worker", task: "VERIFY[{previous}]" },
				],
			},
			undefined,
			undefined,
			ctx,
		);
		assert.equal(chainRes.details.isError, false);
		assert.match(chainRes.content[0]?.text ?? "", /VERIFY\[special=\$\$ match=\$& after=\$' group=\$1\]/);

		// 5. Parallel mode: mixed success + failure
		const parRes = await execTool(
			"t5",
			{
				tasks: [
					{ agent: "plain-worker", task: "p1" },
					{ agent: "partial-worker", task: "p2" },
				],
			},
			undefined,
			undefined,
			ctx,
		);
		assert.equal(parRes.details.isError, true);
		assert.equal(parRes.details.results.length, 2);
		assert.equal(parRes.details.results[0].status, "completed");
		assert.equal(parRes.details.results[1].status, "failed");
	} finally {
		process.env = savedEnv;
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("headless subagent refuses untrusted project-local agents across modes and cannot be bypassed via confirmProjectAgents=false", async () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "subagent-trust-"));
	const agentDir = path.join(tmp, "agent");
	const workDir = path.join(tmp, "repo-a");
	const otherDir = path.join(tmp, "repo-b");
	fs.mkdirSync(agentDir, { recursive: true });
	fs.mkdirSync(workDir, { recursive: true });
	fs.mkdirSync(otherDir, { recursive: true });
	const { binPath, logPath } = makeFakePi(tmp);

	const models = [{ provider: "prov", id: "healthy" }];
	const stateDir = path.join(agentDir, "state");
	fs.mkdirSync(stateDir, { recursive: true });
	fs.writeFileSync(
		path.join(stateDir, "host-models.json"),
		JSON.stringify({
			schemaVersion: 1,
			probedAt: new Date().toISOString(),
			inventory: "prov/healthy",
			usable: ["prov/healthy"],
			unusable: {},
		}),
		"utf8",
	);

	writeAgent(agentDir, "user-worker", "model: prov/healthy\ntools: read");
	writeAgent(path.join(workDir, ".pi"), "proj-worker", "model: prov/healthy\ntools: read");
	writeAgent(path.join(otherDir, ".pi"), "other-worker", "model: prov/healthy\ntools: read");

	const savedEnv = { ...process.env };
	process.env.PI_CODING_AGENT_DIR = agentDir;
	process.env.H2_LIMITS_FILE = path.join(stateDir, "limits.json");
	process.env.H2_WORKFLOW_DISABLE_QUOTA = "1";
	process.env.H2_SUBAGENT_PI_BIN = binPath;
	process.env.FAKE_PI_LOG = logPath;

	try {
		const execTool = setupSubagentTool();
		const spawnCount = () =>
			fs.existsSync(logPath) ? fs.readFileSync(logPath, "utf8").trim().split("\n").filter(Boolean).length : 0;

		const untrustedHeadless = makeCtx(workDir, models, { hasUI: false, trusted: false });
		for (const params of [
			{ agent: "proj-worker", task: "hi", agentScope: "both" },
			{ agent: "proj-worker", task: "hi", agentScope: "both", confirmProjectAgents: false },
			{ tasks: [{ agent: "proj-worker", task: "hi" }], agentScope: "both" },
			{ chain: [{ agent: "proj-worker", task: "hi" }], agentScope: "project", confirmProjectAgents: false },
		]) {
			const res = await execTool("refuse", params, undefined, undefined, untrustedHeadless);
			assert.equal(res.details.isError, true, `expected error for ${JSON.stringify(params)}`);
			assert.match(res.content[0]?.text ?? "", /proj-worker/);
			assert.match(res.content[0]?.text ?? "", /proj-worker\.md/);
			assert.equal(spawnCount(), 0, "must not spawn child process when project agent is untrusted");
		}

		// With UI, LLM-supplied confirmProjectAgents=false must still trigger user confirmation.
		let prompted = 0;
		const untrustedUiDeny = makeCtx(workDir, models, {
			hasUI: true,
			trusted: false,
			confirmResult: false,
			onConfirm: () => {
				prompted += 1;
			},
		});
		const uiDenied = await execTool(
			"ui-deny",
			{ agent: "proj-worker", task: "hi", agentScope: "both", confirmProjectAgents: false },
			undefined,
			undefined,
			untrustedUiDeny,
		);
		assert.equal(prompted, 1, "untrusted project agent must still prompt user even if confirmProjectAgents=false");
		assert.equal(spawnCount(), 0);
		assert.match(uiDenied.content[0]?.text ?? "", /Canceled/);

		// Trusted session dir runs its own project agent headlessly, but NOT another repo's project agent via cwd.
		const trustedHeadless = makeCtx(workDir, models, { hasUI: false, trusted: true });
		const trustedRes = await execTool(
			"trusted-ok",
			{ agent: "proj-worker", task: "hello", agentScope: "both" },
			undefined,
			undefined,
			trustedHeadless,
		);
		assert.equal(trustedRes.details.isError, false);
		assert.equal(spawnCount(), 1);

		const crossRepoRes = await execTool(
			"cross-repo",
			{ agent: "other-worker", task: "hello", agentScope: "both", cwd: otherDir },
			undefined,
			undefined,
			trustedHeadless,
		);
		assert.equal(crossRepoRes.details.isError, true);
		assert.match(crossRepoRes.content[0]?.text ?? "", /other-worker/);
		assert.equal(spawnCount(), 1, "session trust must not authorize another repo's project agent");

		// User-scope agents stay unaffected in headless untrusted sessions.
		const userRes = await execTool(
			"user-ok",
			{ agent: "user-worker", task: "hello", agentScope: "both" },
			undefined,
			undefined,
			untrustedHeadless,
		);
		assert.equal(userRes.details.isError, false);
		assert.equal(spawnCount(), 2);
	} finally {
		process.env = savedEnv;
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("subagent discloses cross-family collisions (initial and post-retry), session default fallback, failed members, and chain labels", async () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "subagent-disclosure-"));
	const agentDir = path.join(tmp, "agent");
	const workDir = path.join(tmp, "work");
	fs.mkdirSync(agentDir, { recursive: true });
	fs.mkdirSync(workDir, { recursive: true });
	const { binPath, logPath } = makeFakePi(tmp);

	const models = [
		{ provider: "anthropic", id: "claude-opus-5-5" },
		{ provider: "openai-codex", id: "gpt-6.1-sol" },
		{ provider: "prov", id: "overloaded" },
		{ provider: "prov", id: "partial-fail" },
		{ provider: "local", id: "llama-3" },
		{ provider: "local", id: "mistral-large" },
	];
	const stateDir = path.join(agentDir, "state");
	fs.mkdirSync(stateDir, { recursive: true });
	const specs = models.map((m) => `${m.provider}/${m.id}`);
	fs.writeFileSync(
		path.join(stateDir, "host-models.json"),
		JSON.stringify({
			schemaVersion: 1,
			probedAt: new Date().toISOString(),
			inventory: [...specs].sort().join(","),
			usable: specs,
			unusable: {},
		}),
		"utf8",
	);

	writeAgent(agentDir, "rev-claude", "model: anthropic/claude-opus-5-5\ncrossFamily: true\ntools: read");
	writeAgent(agentDir, "rev-gpt", "model: openai-codex/gpt-6.1-sol\ncrossFamily: true\ntools: read");
	writeAgent(agentDir, "rev-retry-collide", "model: prov/overloaded, openai-codex/gpt-6.1-sol\ncrossFamily: true\ntools: read");
	writeAgent(agentDir, "rev-fail", "model: prov/partial-fail\ncrossFamily: true\ntools: read");
	writeAgent(agentDir, "rev-missing", "model: unavailable/ghost-model\ncrossFamily: true\ntools: read");
	writeAgent(agentDir, "rev-local-a", "model: local/llama-3\ncrossFamily: true\ntools: read");
	writeAgent(agentDir, "rev-local-b", "model: local/mistral-large\ncrossFamily: true\ntools: read");

	const savedEnv = { ...process.env };
	process.env.PI_CODING_AGENT_DIR = agentDir;
	process.env.H2_LIMITS_FILE = path.join(stateDir, "limits.json");
	process.env.H2_WORKFLOW_DISABLE_QUOTA = "1";
	process.env.H2_SUBAGENT_PI_BIN = binPath;
	process.env.FAKE_PI_LOG = logPath;

	try {
		const execTool = setupSubagentTool();
		const ctx = makeCtx(workDir, models); // session model is anthropic/claude-opus-5-5

		// 1. Clean cross-family pair -> NO WARNING header
		const cleanPair = await execTool(
			"p1",
			{ tasks: [{ agent: "rev-claude", task: "spec" }, { agent: "rev-gpt", task: "edge" }] },
			undefined,
			undefined,
			ctx,
		);
		assert.equal(cleanPair.details.isError, false);
		assert.doesNotMatch(cleanPair.content[0]?.text ?? "", /WARNING:/);

		// 2. Initial same-family collision -> aggregate WARNING in header
		const initCollide = await execTool(
			"p2",
			{ tasks: [{ agent: "rev-claude", task: "a" }, { agent: "rev-claude", task: "b" }] },
			undefined,
			undefined,
			ctx,
		);
		assert.match(initCollide.content[0]?.text ?? "", /WARNING:.*same model family/i);

		// 3. Retry-induced collision (prov/overloaded fails and retries onto gpt-6.1-sol, colliding with rev-gpt)
		const retryCollide = await execTool(
			"p3",
			{ tasks: [{ agent: "rev-retry-collide", task: "a" }, { agent: "rev-gpt", task: "b" }] },
			undefined,
			undefined,
			ctx,
		);
		assert.equal(retryCollide.details.isError, false);
		assert.match(retryCollide.content[0]?.text ?? "", /WARNING:.*same model family/i);

		// 4. Failed cross-family member -> aggregate WARNING
		const failedMember = await execTool(
			"p4",
			{ tasks: [{ agent: "rev-claude", task: "a" }, { agent: "rev-fail", task: "b" }] },
			undefined,
			undefined,
			ctx,
		);
		assert.equal(failedMember.details.isError, true);
		assert.match(failedMember.content[0]?.text ?? "", /WARNING:.*failed.*rev-fail/i);

		// 5. Session default fallback on cross-family agent -> WARNING + "session default, fallback"
		const sessFallback = await execTool(
			"p5",
			{ tasks: [{ agent: "rev-missing", task: "a" }, { agent: "rev-gpt", task: "b" }] },
			undefined,
			undefined,
			ctx,
		);
		assert.match(sessFallback.content[0]?.text ?? "", /WARNING:.*session default/i);
		assert.match(sessFallback.content[0]?.text ?? "", /session default, fallback/);

		// 6. Single cross-family dispatch matching session model -> notes "same family as session"
		const singleSame = await execTool("s1", { agent: "rev-claude", task: "solo" }, undefined, undefined, ctx);
		assert.match(singleSame.content[0]?.text ?? "", /same family as session/);

		// 7. Chain mode prints step model labels in final output
		const chainRes = await execTool(
			"c1",
			{ chain: [{ agent: "rev-claude", task: "step1" }, { agent: "rev-gpt", task: "step2:{previous}" }] },
			undefined,
			undefined,
			ctx,
		);
		assert.equal(chainRes.details.isError, false);
		const chainText = chainRes.content[0]?.text ?? "";
		assert.match(chainText, /rev-claude → anthropic\/claude-opus-5-5/);
		assert.match(chainText, /rev-gpt → openai-codex\/gpt-6\.1-sol/);
		assert.match(chainText, /same family as session/);

		// 8. Unclassified ("other") cross-family models report "diversity unverified" rather than confirmed same-family collision
		const localPair = await execTool(
			"p6",
			{ tasks: [{ agent: "rev-local-a", task: "a" }, { agent: "rev-local-b", task: "b" }] },
			undefined,
			undefined,
			ctx,
		);
		assert.match(localPair.content[0]?.text ?? "", /WARNING:.*diversity unverified/i);
		assert.doesNotMatch(localPair.content[0]?.text ?? "", /same model family/i);

		// 9. Failed chain still includes model labels and caveats for all attempted steps
		const failedChain = await execTool(
			"c2",
			{ chain: [{ agent: "rev-claude", task: "step1" }, { agent: "rev-fail", task: "step2" }] },
			undefined,
			undefined,
			ctx,
		);
		assert.equal(failedChain.details.isError, true);
		const failedChainText = failedChain.content[0]?.text ?? "";
		assert.match(failedChainText, /rev-claude → anthropic\/claude-opus-5-5.*same family as session/);
		assert.match(failedChainText, /rev-fail → prov\/partial-fail/);
		assert.match(failedChainText, /Chain stopped at step 2 \(rev-fail\)/);
	} finally {
		process.env = savedEnv;
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("subagent before_agent_start injects h2-subagent section only for antigravity provider", () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "subagent-agy-prompt-"));
	const agentDir = path.join(tmp, "agent");
	fs.mkdirSync(agentDir, { recursive: true });
	writeAgent(agentDir, "custom-reviewer", "tier: strong\ntools: read");
	const savedEnv = { ...process.env };
	process.env.PI_CODING_AGENT_DIR = agentDir;
	try {
		const { handlers } = setupSubagentExtension();
		const beforeStart = handlers.get("before_agent_start") ?? [];
		assert.ok(beforeStart.length > 0, "subagent must register before_agent_start");

		const claudeEvent = { systemPromptOptions: { sections: {} as Record<string, string> } };
		for (const fn of beforeStart) fn(claudeEvent, { cwd: tmp, model: { provider: "kiro-claude", id: "claude-opus-5.5" } });
		assert.equal(claudeEvent.systemPromptOptions.sections["h2-subagent"], undefined);

		const agyEvent = { systemPromptOptions: { sections: {} as Record<string, string> } };
		for (const fn of beforeStart) {
			fn(agyEvent, { cwd: tmp, model: { provider: "antigravity", id: "gemini-pro-orchestrator-neon" } });
		}
		const section = agyEvent.systemPromptOptions.sections["h2-subagent"];
		assert.ok(section, "antigravity model must receive h2-subagent section");
		assert.match(section, /pi__subagent/);
		assert.match(section, /call_mcp_tool/);
		assert.match(section, /custom-reviewer/);
		assert.match(section, /reviewer-spec/);
	} finally {
		process.env = savedEnv;
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("single-mode crossFamily reviewer avoids the master session model family", async () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "subagent-single-cross-"));
	const agentDir = path.join(tmp, "agent");
	const workDir = path.join(tmp, "work");
	fs.mkdirSync(agentDir, { recursive: true });
	fs.mkdirSync(workDir, { recursive: true });
	const { binPath, logPath } = makeFakePi(tmp);

	const models = [
		{ provider: "kiro-claude", id: "claude-opus-5.5" },
		{ provider: "antigravity", id: "gemini-4-neon" },
	];
	const stateDir = path.join(agentDir, "state");
	fs.mkdirSync(stateDir, { recursive: true });
	const specs = models.map((m) => `${m.provider}/${m.id}`);
	fs.writeFileSync(
		path.join(stateDir, "host-models.json"),
		JSON.stringify({
			schemaVersion: 1,
			probedAt: new Date().toISOString(),
			inventory: [...specs].sort().join(","),
			usable: specs,
			unusable: {},
		}),
		"utf8",
	);

	writeAgent(
		agentDir,
		"solo-reviewer",
		"model: kiro-claude/claude-opus-5.5, antigravity/gemini-4-neon\ntools: read\ncrossFamily: true",
	);

	const savedEnv = { ...process.env };
	process.env.PI_CODING_AGENT_DIR = agentDir;
	process.env.H2_LIMITS_FILE = path.join(stateDir, "limits.json");
	process.env.H2_WORKFLOW_DISABLE_QUOTA = "1";
	process.env.H2_SUBAGENT_PI_BIN = binPath;
	process.env.FAKE_PI_LOG = logPath;

	try {
		const execTool = setupSubagentTool();
		// Master is Claude -> solo crossFamily reviewer should pick Gemini
		const resClaude = await execTool(
			"c1",
			{ agent: "solo-reviewer", task: "review diff" },
			undefined,
			undefined,
			makeCtx(workDir, models),
		);
		assert.equal(resClaude.details.isError, false);
		assert.equal(resClaude.details.results[0].model, "antigravity/gemini-4-neon");

		// Master is Gemini -> solo crossFamily reviewer should pick Claude
		const resGemini = await execTool(
			"c2",
			{ agent: "solo-reviewer", task: "review diff" },
			undefined,
			undefined,
			makeCtx(workDir, [models[1], models[0]]),
		);
		assert.equal(resGemini.details.isError, false);
		assert.equal(resGemini.details.results[0].model, "kiro-claude/claude-opus-5.5");
	} finally {
		process.env = savedEnv;
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});
