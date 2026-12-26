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

test("catalog tier patterns do not claim models listed in another tier", async () => {
	const catalog = JSON.parse(fs.readFileSync(new URL("../../catalog.json", import.meta.url), "utf8"));
	for (const [tier, ids] of Object.entries(catalog.subagentTiers) as [string, string[]][]) {
		for (const id of ids) {
			const spec = `p/${id}`;
			const { dir, deps } = setup([spec]);
			try {
				const allocation = await HostAllocation.load({ ...deps([spec]), catalog: { tiers: {}, providerOrder: [], tierPatterns: catalog.subagentTierPatterns } });
				for (const other of Object.keys(catalog.subagentTiers).filter((t) => t !== tier)) {
					assert.ok(!allocation.candidatesFor({ tier: other })?.includes(spec), `${id} is in ${tier} but matches ${other}`);
				}
			} finally {
				fs.rmSync(dir, { recursive: true, force: true });
			}
		}
	}
});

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

test("a failed probe falls back to the session inventory and is remembered, not retried every dispatch", async () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "alloc-"));
	const file = path.join(dir, "host-models.json");
	let calls = 0;
	const deps = {
		file,
		sessionInventory: ["anthropic/claude-opus-5-5"],
		listModels: async () => {
			calls += 1;
			return undefined;
		},
		now: () => "2026-12-19T00:00:00.000Z",
		catalog: CATALOG,
	};
	const a = await HostAllocation.load(deps);
	assert.deepEqual(a.usable(), ["anthropic/claude-opus-5-5"]);
	await HostAllocation.load(deps);
	assert.equal(calls, 1);
	assert.equal(readHostModels(file)?.probeFailed, true);
	fs.rmSync(dir, { recursive: true });
});

test("a tier with no usable listed model falls back to name patterns over what the host has", async () => {
	const { dir, deps } = setup(["acme/mega-opus-9", "acme/tiny-haiku-9", "other/plain"]);
	const catalog = { ...CATALOG, tierPatterns: { strong: ["opus", "neon"], fast: ["haiku"] } };
	const a = await HostAllocation.load({ ...deps(["s/1"]), catalog });
	assert.deepEqual(a.candidatesFor({ tier: "strong" }), ["acme/mega-opus-9"]);
	assert.deepEqual(a.candidatesFor({ tier: "fast" }), ["acme/tiny-haiku-9"]);
	fs.rmSync(dir, { recursive: true });
});

test("skippedFor names the limited candidates ahead of what was picked", async () => {
	const { dir, deps } = setup(["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"]);
	const a = await HostAllocation.load(deps(["s/1"]));
	a.block({ "anthropic/claude-opus-5-5": "2026-12-19T01:00:00.000Z" });
	assert.deepEqual(a.skippedFor({ tier: "strong" }), { "anthropic/claude-opus-5-5": "2026-12-19T01:00:00.000Z" });
	assert.deepEqual(a.skippedFor({ models: ["antigravity/gemini-4-neon"] }), {});
	fs.rmSync(dir, { recursive: true });
});

test("an unwritable state directory does not break allocation", async () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "alloc-"));
	fs.chmodSync(dir, 0o500);
	const a = await HostAllocation.load({
		file: path.join(dir, "state", "host-models.json"),
		sessionInventory: ["s/1"],
		listModels: async () => listOutput(["antigravity/gemini-4-neon"]),
		now: () => "2026-12-19T00:00:00.000Z",
		catalog: CATALOG,
	});
	assert.deepEqual(a.usable(), ["antigravity/gemini-4-neon"]);
	await a.markUnusable("antigravity/gemini-4-neon", "401", { reprobe: false });
	fs.chmodSync(dir, 0o700);
	fs.rmSync(dir, { recursive: true });
});

test("blocked models are skipped until their limit passes", async () => {
	const { dir, deps } = setup(["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"]);
	const a = await HostAllocation.load(deps(["s/1"]));
	a.block({ "anthropic/claude-opus-5-5": "2026-12-19T01:00:00.000Z" });
	assert.deepEqual(a.candidatesFor({ tier: "strong" }), ["antigravity/gemini-4-neon"]);
	assert.equal(a.resolve("anthropic/claude-opus-5-5"), undefined);
	assert.equal(a.blockedUntil("anthropic/claude-opus-5-5"), "2026-12-19T01:00:00.000Z");
	fs.rmSync(dir, { recursive: true });
});

test("pattern fallback keeps tiers apart and follows pattern order", async () => {
	const { dir, deps } = setup(["openai/gpt-5-nano", "openai/gpt-5-mini", "openai/gpt-5", "acme/neon-1"]);
	const catalog = { ...CATALOG, tierPatterns: { strong: ["neon", "gpt-5"], fast: ["mini", "nano"] } };
	const a = await HostAllocation.load({ ...deps(["s/1"]), catalog });
	assert.deepEqual(a.candidatesFor({ tier: "strong" }), ["acme/neon-1", "openai/gpt-5"]);
	assert.deepEqual(a.candidatesFor({ tier: "fast" }), ["openai/gpt-5-mini", "openai/gpt-5-nano"]);
	fs.rmSync(dir, { recursive: true });
});

test("pattern fragments match whole name parts: mini is not inside gemini, lite not inside satellite", async () => {
	const { dir, deps } = setup(["google/gemini-3-pro", "google/gemini-3-flash", "acme/satellite-pro", "openai/gpt-5.3-codex"]);
	const catalog = {
		...CATALOG,
		tierPatterns: { strong: ["opus", "pro", "gpt-5"], fast: ["flash", "mini", "lite"] },
	};
	const a = await HostAllocation.load({ ...deps(["s/1"]), catalog });
	assert.deepEqual(a.candidatesFor({ tier: "strong" }), ["google/gemini-3-pro", "acme/satellite-pro", "openai/gpt-5.3-codex"]);
	assert.deepEqual(a.candidatesFor({ tier: "fast" }), ["google/gemini-3-flash"]);
	fs.rmSync(dir, { recursive: true });
});

test("low-priority models go after every other candidate", async () => {
	const { dir, deps } = setup(["antigravity/claude-opus-5-5", "antigravity/gemini-4-neon", "anthropic/claude-opus-5-5"]);
	const catalog = { ...CATALOG, lowPriority: ["antigravity/claude-*"] };
	const a = await HostAllocation.load({ ...deps(["s/1"]), catalog });
	assert.deepEqual(a.candidatesFor({ tier: "strong" }), [
		"anthropic/claude-opus-5-5",
		"antigravity/gemini-4-neon",
		"antigravity/claude-opus-5-5",
	]);
	fs.rmSync(dir, { recursive: true });
});

 test("quota sorts tiers stably before low priority but never explicit lists", async () => {
 const specs = ["p/a", "p/b", "p/c", "p/d", "p/e"];
 const {dir, deps} = setup(specs);
 const a = await HostAllocation.load({...deps(specs), catalog:{tiers:{strong:["a","b","c","d","e"]}, providerOrder:["p"], lowPriority:["p/e"]}});
 assert.deepEqual(a.candidatesFor({tier:"strong"}), specs);
 a.setQuota({"p/a":{band:1,bucket:0}, "p/b":{band:0,bucket:4}, "p/c":{band:0,bucket:2}, "p/d":{band:0,bucket:2}, "p/e":{band:0,bucket:0}});
 assert.deepEqual(a.candidatesFor({tier:"strong"}), ["p/c","p/d","p/b","p/a","p/e"]);
 assert.deepEqual(a.candidatesFor({models:specs,tier:"strong"}), specs);
 fs.rmSync(dir,{recursive:true});
 });
