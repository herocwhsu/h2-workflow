import assert from "node:assert/strict";
import { test } from "node:test";
import type { ModelPick } from "../lib/model-family.ts";
import type { HostAllocation } from "../lib/subagent-allocation.ts";
import type { AgentConfig } from "./agents.ts";
import { candidatesOf, limitedOut, type ModelRegistryLike, noteSkips, resolveCandidateModel, resolveOneModel } from "./models.ts";

type FakeModel = { provider: string; id: string; auth: boolean };

const registry = (models: FakeModel[]): ModelRegistryLike =>
	({
		getAvailable: () => models.filter((m) => m.auth),
		find: (provider: string, id: string) => models.find((m) => m.provider === provider && m.id === id),
		hasConfiguredAuth: (m: FakeModel) => m.auth,
	}) as unknown as ModelRegistryLike;

const agent = { name: "worker", models: ["a/x", "b/y"] } as unknown as AgentConfig;

const allocation = (blocked: Record<string, string> = {}, skipped: Record<string, string> = {}) =>
	({
		resolve: (spec: string) => (spec === "gone/z" ? undefined : spec),
		candidatesFor: () => ["host/one", "host/two"],
		blockedUntil: (spec: string) => blocked[spec],
		skippedFor: () => skipped,
	}) as unknown as HostAllocation;

test("resolveCandidateModel takes the first candidate with auth, by exact spec or bare id", () => {
	const reg = registry([
		{ provider: "p", id: "no-auth", auth: false },
		{ provider: "q", id: "m2", auth: true },
	]);
	assert.equal(resolveCandidateModel(["p/no-auth", " ", "M2"], reg), "q/m2");
	assert.equal(resolveCandidateModel(["q/m2"], reg), "q/m2");
	assert.equal(resolveCandidateModel(["p/no-auth"], reg), undefined);
	assert.equal(resolveCandidateModel([], reg), undefined);
});

test("with a host allocation, candidates and resolution come from it", () => {
	const alloc = allocation();
	assert.deepEqual(candidatesOf({ allocation: alloc }, agent), ["host/one", "host/two"]);
	assert.deepEqual(candidatesOf({}, agent), ["a/x", "b/y"]);
	assert.equal(candidatesOf({}, undefined), undefined);
	assert.equal(resolveOneModel({ allocation: alloc })("gone/z"), undefined);
	assert.equal(resolveOneModel({ resolveModel: (c) => c?.[0]?.toUpperCase() })("a/x"), "A/X");
	assert.equal(resolveOneModel({})("a/x"), "a/x");
});

test("noteSkips marks a pick that passed over usage-limited models", () => {
	const pick: ModelPick = { model: "host/two", family: "other", fallback: false, collision: false };
	assert.equal(noteSkips(pick, undefined, agent), pick);
	const noted = noteSkips(pick, allocation({}, { "host/one": "2026-12-20T03:00:00Z", "host/two": "x" }), agent);
	assert.equal(noted.fallback, true);
	assert.deepEqual(noted.retriedAfter, ["host/one"]);
	assert.match(noted.failureNotes?.["host/one"] ?? "", /^rate-limited until /);
});

test("limitedOut refuses to start only when every candidate and the session model are limited", () => {
	const pick: ModelPick = { model: undefined, family: "other", fallback: true, collision: false, retriedAfter: ["host/one"] };
	const until = "2026-12-20T03:00:00Z";
	assert.equal(limitedOut({ model: "s/m", allocation: allocation({ "host/one": until }) }, pick), undefined);
	assert.match(
		limitedOut({ model: "s/m", allocation: allocation({ "host/one": until, "s/m": "2026-12-20T05:00:00Z" }) }, pick) ?? "",
		/^All candidate models are usage-limited; earliest reset .+\. Not started\.$/,
	);
	assert.equal(limitedOut({ model: "s/m" }, pick), undefined);
});
