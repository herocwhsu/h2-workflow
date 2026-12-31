import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { formatModelLabel, modelFamily, pickModels, pickRetry } from "./model-family.ts";

test("modelFamily follows shared family vectors", () => {
	const cases: [string, string][] = JSON.parse(readFileSync(new URL("./model-family.cases.json", import.meta.url), "utf8"));
	for (const [model, family] of cases) assert.equal(modelFamily(model), family, model);
});

test("modelFamily classifies by provider and id", () => {
	assert.equal(modelFamily("kiro-claude/claude-opus-5.5"), "claude");
	assert.equal(modelFamily("anthropic/claude-opus-5-5"), "claude");
	assert.equal(modelFamily("antigravity/gemini-4-neon"), "gemini");
	assert.equal(modelFamily("kiro-codex/gpt-5.6-terra"), "gpt");
	assert.equal(modelFamily("openai-codex/gpt-5.3-codex"), "gpt");
	assert.equal(modelFamily("local/llama-3"), "other");
	assert.equal(modelFamily(undefined), "other");
});

const usable = (available: string[]) => (spec: string) => (available.includes(spec) ? spec : undefined);

test("pickModels takes the first usable candidate and flags a fallback", () => {
	const [p] = pickModels([{ candidates: ["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon"] }], usable(["antigravity/gemini-4-neon"]));
	assert.deepEqual(p, { model: "antigravity/gemini-4-neon", family: "gemini", fallback: true, collision: false });
});

test("first choice usable is not a fallback", () => {
	const [p] = pickModels([{ candidates: ["antigravity/gemini-4-neon"] }], usable(["antigravity/gemini-4-neon"]));
	assert.equal(p.fallback, false);
});

test("cross-family tasks re-pick to a different family when one is usable", () => {
	const avail = usable(["antigravity/gemini-4-neon", "anthropic/claude-opus-5-5"]);
	const picks = pickModels(
		[
			{ candidates: ["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon", "anthropic/claude-opus-5-5"], crossFamily: true },
			{ candidates: ["kiro-codex/gpt-5.6-terra", "antigravity/gemini-4-neon", "anthropic/claude-opus-5-5"], crossFamily: true },
		],
		avail,
	);
	assert.equal(picks[0].model, "antigravity/gemini-4-neon");
	assert.equal(picks[1].model, "anthropic/claude-opus-5-5");
	assert.equal(picks[1].collision, false);
});

test("cross-family collision with no alternative keeps the first usable and flags it", () => {
	const avail = usable(["antigravity/gemini-4-neon"]);
	const picks = pickModels(
		[
			{ candidates: ["antigravity/gemini-4-neon"], crossFamily: true },
			{ candidates: ["kiro-codex/gpt-5.6-terra", "antigravity/gemini-4-neon"], crossFamily: true },
		],
		avail,
	);
	assert.equal(picks[1].model, "antigravity/gemini-4-neon");
	assert.equal(picks[1].collision, true);
});

test("tasks without crossFamily are never re-picked", () => {
	const avail = usable(["antigravity/gemini-4-neon", "anthropic/claude-opus-5-5"]);
	const picks = pickModels(
		[
			{ candidates: ["antigravity/gemini-4-neon"] },
			{ candidates: ["antigravity/gemini-4-neon", "anthropic/claude-opus-5-5"] },
		],
		avail,
	);
	assert.equal(picks[1].model, "antigravity/gemini-4-neon");
	assert.equal(picks[1].collision, false);
});

test("no usable candidate leaves the model to the session default", () => {
	const [p] = pickModels([{ candidates: ["kiro-codex/gpt-5.6-terra"] }], usable([]));
	assert.equal(p.model, undefined);
	assert.equal(p.fallback, true);
});

test("formatModelLabel names the agent, model, family and caveats", () => {
	assert.equal(
		formatModelLabel("reviewer-edge", { model: "antigravity/gemini-4-neon", family: "gemini", fallback: true, collision: true }),
		"reviewer-edge → antigravity/gemini-4-neon [gemini, fallback, same family as another cross-family task]",
	);
	assert.equal(
		formatModelLabel("scout", { model: "anthropic/claude-sonnet-5-5", family: "claude", fallback: false, collision: false }),
		"scout → anthropic/claude-sonnet-5-5 [claude]",
	);
	assert.equal(
		formatModelLabel("scout", { model: undefined, family: "other", fallback: true, collision: false }, "anthropic/claude-opus-5-5"),
		"scout → anthropic/claude-opus-5-5 [claude, session default, fallback]",
	);
	assert.equal(
		formatModelLabel("scout", { model: undefined, family: "other", fallback: false, collision: false }, "anthropic/claude-opus-5-5"),
		"scout → anthropic/claude-opus-5-5 [claude, session default]",
	);
	assert.equal(
		formatModelLabel("reviewer-spec", { model: "anthropic/claude-opus-5-5", family: "claude", fallback: false, collision: false, sameAsSession: true }),
		"reviewer-spec → anthropic/claude-opus-5-5 [claude, same family as session]",
	);
});

test("model id wins over a multi-family provider name", () => {
	assert.equal(modelFamily("antigravity/gpt-oss-120b-medium"), "gpt");
	assert.equal(modelFamily("antigravity/claude-sonnet-4-6"), "claude");
	assert.equal(modelFamily("google/gemini-3-pro"), "gemini");
});

test("cross-family picking does not depend on task order", () => {
	const avail = usable(["antigravity/gemini-4-neon", "openai-codex/gpt-5.3-codex"]);
	const spec = { candidates: ["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon", "anthropic/claude-opus-4-5"], crossFamily: true };
	const edge = {
		candidates: ["kiro-codex/gpt-5.6-terra", "antigravity/gemini-4-neon", "openai-codex/gpt-5.3-codex"],
		crossFamily: true,
	};
	for (const [a, b] of [[spec, edge], [edge, spec]]) {
		const picks = pickModels([a, b], avail);
		assert.notEqual(picks[0].family, picks[1].family, JSON.stringify(picks));
		assert.ok(!picks.some((p) => p.collision));
	}
});

test("a cross-family task on the session default counts toward collisions", () => {
	const avail = usable(["openai-codex/gpt-5.3-codex"]);
	const picks = pickModels(
		[
			{ candidates: ["kiro-claude/claude-opus-5.5"], crossFamily: true },
			{ candidates: ["openai-codex/gpt-5.3-codex"], crossFamily: true },
		],
		avail,
		"openai-codex/gpt-5.3-codex",
	);
	assert.equal(picks[0].model, undefined);
	assert.equal(picks[0].family, "gpt");
	assert.ok(picks.some((p) => p.collision), JSON.stringify(picks));
});

test("every path segment before the model id counts as the provider", () => {
	assert.equal(modelFamily("openrouter/anthropic/some-model"), "claude");
	assert.equal(modelFamily("openrouter/openai/o3"), "gpt");
});

test("pickRetry skips failed models and prefers the same family", () => {
	const avail = usable(["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon", "anthropic/claude-opus-4-5"]);
	const candidates = ["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon", "anthropic/claude-opus-4-5"];
	const p = pickRetry(candidates, ["kiro-claude/claude-opus-5.5"], avail, "claude");
	assert.equal(p?.model, "anthropic/claude-opus-4-5");
	assert.deepEqual(p?.retriedAfter, ["kiro-claude/claude-opus-5.5"]);
	assert.equal(p?.fallback, true);
});

test("pickRetry falls back to another family, then gives up", () => {
	const avail = usable(["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon"]);
	const candidates = ["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon"];
	assert.equal(pickRetry(candidates, ["kiro-claude/claude-opus-5.5"], avail, "claude")?.model, "antigravity/gemini-4-neon");
	assert.equal(pickRetry(candidates, ["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon"], avail, "claude"), undefined);
});

test("formatModelLabel names the models that were unavailable", () => {
	assert.equal(
		formatModelLabel("planner", {
			model: "antigravity/gemini-4-neon",
			family: "gemini",
			fallback: true,
			collision: false,
			retriedAfter: ["kiro-claude/claude-opus-5.5"],
		}),
		"planner → antigravity/gemini-4-neon [gemini, fallback, kiro-claude/claude-opus-5.5 unavailable]",
	);
});

test("pickRetry avoids families other cross-family tasks hold, and flags it when it cannot", () => {
	const avail = usable(["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon", "openai-codex/gpt-5.3-codex"]);
	const candidates = ["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon", "openai-codex/gpt-5.3-codex"];
	const p = pickRetry(candidates, ["kiro-claude/claude-opus-5.5"], avail, "claude", ["gemini"]);
	assert.equal(p?.model, "openai-codex/gpt-5.3-codex");
	assert.equal(p?.collision, false);
	const q = pickRetry(candidates.slice(0, 2), ["kiro-claude/claude-opus-5.5"], avail, "claude", ["gemini"]);
	assert.equal(q?.model, "antigravity/gemini-4-neon");
	assert.equal(q?.collision, true);
});

test("the label says why a model was skipped when a note is given", () => {
	const avail = usable(["antigravity/gemini-4-neon"]);
	const p = pickRetry(["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"], ["anthropic/claude-opus-5-5"], avail, "claude", [], {
		"anthropic/claude-opus-5-5": "rate-limited until 15:03",
	});
	assert.equal(
		formatModelLabel("reviewer-spec", p!),
		"reviewer-spec → antigravity/gemini-4-neon [gemini, fallback, anthropic/claude-opus-5-5 rate-limited until 15:03]",
	);
});

test("single cross-family task avoids the master session model family when another family is usable", () => {
	const avail = usable(["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon"]);
	const candidates = ["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon"];

	const fromClaude = pickModels([{ candidates, crossFamily: true }], avail, "kiro-claude/claude-opus-5.5");
	assert.equal(fromClaude[0].model, "antigravity/gemini-4-neon");
	assert.equal(fromClaude[0].family, "gemini");
	assert.equal(fromClaude[0].collision, false);

	const fromGemini = pickModels([{ candidates, crossFamily: true }], avail, "antigravity/gemini-pro-orchestrator-neon");
	assert.equal(fromGemini[0].model, "kiro-claude/claude-opus-5.5");
	assert.equal(fromGemini[0].family, "claude");
	assert.equal(fromGemini[0].collision, false);
});

test("parallel cross-family tasks avoid the master session family on a 3-family host and still stay distinct on a 2-family host", () => {
	const three = usable(["kiro-claude/claude-opus-5.5", "openai-codex/gpt-5.3-codex", "antigravity/gemini-4-neon"]);
	const candidates = ["kiro-claude/claude-opus-5.5", "openai-codex/gpt-5.3-codex", "antigravity/gemini-4-neon"];
	const picksThree = pickModels(
		[
			{ candidates, crossFamily: true },
			{ candidates, crossFamily: true },
		],
		three,
		"kiro-claude/claude-opus-5.5",
	);
	assert.deepEqual(
		picksThree.map((p) => p.family).sort(),
		["gemini", "gpt"],
	);
	assert.ok(!picksThree.some((p) => p.collision));

	const two = usable(["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon"]);
	const picksTwo = pickModels(
		[
			{ candidates: ["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon"], crossFamily: true },
			{ candidates: ["kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon"], crossFamily: true },
		],
		two,
		"kiro-claude/claude-opus-5.5",
	);
	assert.deepEqual(
		picksTwo.map((p) => p.family).sort(),
		["claude", "gemini"],
	);
	assert.ok(!picksTwo.some((p) => p.collision));
});

test("single cross-family task falls back to the master family without peer collision when no other family is usable", () => {
	const avail = usable(["kiro-claude/claude-opus-5.5"]);
	const [p] = pickModels([{ candidates: ["kiro-claude/claude-opus-5.5"], crossFamily: true }], avail, "kiro-claude/claude-opus-5.5");
	assert.equal(p.model, "kiro-claude/claude-opus-5.5");
	assert.equal(p.collision, false);
});

test("pickRetry prefers a non-session family when retrying away from a failed preferred family", () => {
	const avail = usable(["openai-codex/gpt-5.3-codex", "kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon"]);
	const candidates = ["openai-codex/gpt-5.3-codex", "kiro-claude/claude-opus-5.5", "antigravity/gemini-4-neon"];
	const p = pickRetry(candidates, ["openai-codex/gpt-5.3-codex"], avail, "gpt", [], {}, "claude");
	assert.equal(p?.model, "antigravity/gemini-4-neon");
	assert.equal(p?.collision, false);
});
