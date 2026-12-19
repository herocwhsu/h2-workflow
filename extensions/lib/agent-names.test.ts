import assert from "node:assert/strict";
import { test } from "node:test";
import { findAgentByName } from "./agent-names.ts";

const agents = [{ name: "reviewer-spec" }, { name: "reviewer-edge" }, { name: "scout" }];

test("finds an agent by its current name", () => {
	assert.equal(findAgentByName(agents, "reviewer-edge")?.name, "reviewer-edge");
});

test("old family-named reviewers resolve to the lens-named roles", () => {
	assert.equal(findAgentByName(agents, "reviewer-claude")?.name, "reviewer-spec");
	assert.equal(findAgentByName(agents, "reviewer-codex")?.name, "reviewer-edge");
});

test("an agent still defined under an old name wins over the alias", () => {
	const withOverride = [...agents, { name: "reviewer-codex" }];
	assert.equal(findAgentByName(withOverride, "reviewer-codex")?.name, "reviewer-codex");
});

test("unknown names stay unknown", () => {
	assert.equal(findAgentByName(agents, "nope"), undefined);
});
