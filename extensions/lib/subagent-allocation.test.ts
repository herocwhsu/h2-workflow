import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import { readHostModels } from "./host-models.ts";
import { HostAllocation } from "./subagent-allocation.ts";

const CATALOG = {
	tiers: { strong: ["claude-opus-5-5", "gpt-5.6-terra", "gemini-4-neon"], fast: ["gemini-4-hydrogen"] },
	providerOrder: ["kiro-claude", "anthropic", "antigravity"],
};

function listOutput(specs: string[]): string {
	return ["provider model", ...specs.map((s) => s.replace("/", " "))].join("\n");
}

function setup(fresh: string[]) {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "alloc-"));
	const calls = { n: 0 };
	const deps = (session: string[], listed = fresh) => ({
		file: path.join(dir, "state", "host-models.json"),
		sessionInventory: session,
		listModels: async () => {
			calls.n += 1;
			return listOutput(listed);
		},
		now: () => "2026-12-19T00:00:00.000Z",
		catalog: CATALOG,
	});
	return { dir, calls, deps };
}

test("probes once, then reuses the file while the session inventory is unchanged", async () => {
	const { dir, calls, deps } = setup(["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"]);
	const session = ["kiro-claude/claude-opus-5.5", "anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"];
	const a = await HostAllocation.load(deps(session));
	assert.equal(calls.n, 1);
	assert.deepEqual(a.usable(), ["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"]);
	await HostAllocation.load(deps(session));
	assert.equal(calls.n, 1);
	await HostAllocation.load(deps([...session, "x/new"]));
	assert.equal(calls.n, 2);
	fs.rmSync(dir, { recursive: true });
});

test("tier agents get the tier's usable models; explicit model lists are kept", async () => {
	const { dir, deps } = setup(["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon", "antigravity/gemini-4-hydrogen"]);
	const a = await HostAllocation.load(deps(["s/1"]));
	assert.deepEqual(a.candidatesFor({ tier: "strong" }), ["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"]);
	assert.deepEqual(a.candidatesFor({ tier: "fast" }), ["antigravity/gemini-4-hydrogen"]);
	assert.deepEqual(a.candidatesFor({ models: ["x/y"], tier: "strong" }), ["x/y"]);
	assert.equal(a.candidatesFor({}), undefined);
	fs.rmSync(dir, { recursive: true });
});

test("resolve accepts only usable models, by full spec or bare id", async () => {
	const { dir, deps } = setup(["anthropic/claude-opus-5-5"]);
	const a = await HostAllocation.load(deps(["kiro-claude/claude-opus-5.5", "anthropic/claude-opus-5-5"]));
	assert.equal(a.resolve("anthropic/claude-opus-5-5"), "anthropic/claude-opus-5-5");
	assert.equal(a.resolve("claude-opus-5-5"), "anthropic/claude-opus-5-5");
	assert.equal(a.resolve("kiro-claude/claude-opus-5.5"), undefined);
	fs.rmSync(dir, { recursive: true });
});

test("an auth failure marks the model without re-probing; model-not-found re-probes", async () => {
	const { dir, calls, deps } = setup(["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"]);
	const session = ["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"];
	const a = await HostAllocation.load(deps(session));
	await a.markUnusable("anthropic/claude-opus-5-5", "401 Unauthorized", { reprobe: false });
	assert.equal(calls.n, 1);
	assert.deepEqual(a.usable(), ["antigravity/gemini-4-neon"]);
	await a.markUnusable("antigravity/gemini-4-neon", 'Model "antigravity/gemini-4-neon" not found', { reprobe: true });
	assert.equal(calls.n, 2);
	fs.rmSync(dir, { recursive: true });
});

test("marks from another session are kept when this one writes", async () => {
	const { dir, deps } = setup(["a/x", "b/y", "c/z"]);
	const session = ["a/x", "b/y", "c/z"];
	const one = await HostAllocation.load(deps(session));
	const two = await HostAllocation.load(deps(session));
	await one.markUnusable("a/x", "401", { reprobe: false });
	await two.markUnusable("b/y", "401", { reprobe: false });
	const three = await HostAllocation.load(deps(session));
	assert.deepEqual(three.usable(), ["c/z"]);
	fs.rmSync(dir, { recursive: true });
});

test("a run-time failure marks the model, re-probes once, and persists the mark", async () => {
	const { dir, calls, deps } = setup(["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"]);
	const session = ["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"];
	const a = await HostAllocation.load(deps(session));
	await a.markUnusable("anthropic/claude-opus-5-5", "401 Unauthorized", { reprobe: true });
	assert.equal(calls.n, 2);
	assert.deepEqual(a.candidatesFor({ tier: "strong" }), ["antigravity/gemini-4-neon"]);
	const reloaded = await HostAllocation.load(deps(session));
	assert.equal(calls.n, 2);
	assert.deepEqual(reloaded.usable(), ["antigravity/gemini-4-neon"]);
	assert.equal(readHostModels(deps(session).file)?.unusable["anthropic/claude-opus-5-5"]?.reason, "401 Unauthorized");
	fs.rmSync(dir, { recursive: true });
});

test("when the probe fails, the session inventory is used and nothing is written", async () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "alloc-"));
	const file = path.join(dir, "host-models.json");
	const a = await HostAllocation.load({
		file,
		sessionInventory: ["anthropic/claude-opus-5-5"],
		listModels: async () => undefined,
		now: () => "t",
		catalog: CATALOG,
	});
	assert.deepEqual(a.usable(), ["anthropic/claude-opus-5-5"]);
	assert.equal(fs.existsSync(file), false);
	fs.rmSync(dir, { recursive: true });
});
