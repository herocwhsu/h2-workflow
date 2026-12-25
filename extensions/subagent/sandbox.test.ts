import assert from "node:assert/strict";
import { test } from "node:test";
import { effectiveTools, isInside, isReadOnlyAgent, needsRepoSandbox, unsandboxedFallback } from "./sandbox.ts";

test("bash without edit/write is sandboxed even when the field is missing or misspelled", () => {
	assert.equal(needsRepoSandbox(["read", "bash"]), true);
	assert.equal(needsRepoSandbox(["read", "bash"], "readonly_repo"), true);
	assert.equal(needsRepoSandbox(["read", "bash"], "Readonly-Repo"), true);
});

test("globs and +/- modifiers are resolved the way pi resolves them", () => {
	assert.equal(needsRepoSandbox(["read", "b*"]), true);
	assert.equal(needsRepoSandbox(["read", "grep", "b*sh"]), true);
	assert.equal(needsRepoSandbox(["*sh"]), true);
	assert.equal(needsRepoSandbox(["-edit", "-write"]), true);
	assert.equal(needsRepoSandbox(["+grep", "-edit", "-write"]), true);
	assert.equal(needsRepoSandbox(["read", "*"]), false, "* includes edit and write");
	assert.deepEqual(effectiveTools(["-edit", "-write"]), ["read", "bash"]);
	assert.deepEqual(effectiveTools(["read", "b*"]), ["read", "bash"]);
});

test("agents that edit, or have no bash, are not sandboxed unless they ask", () => {
	assert.equal(needsRepoSandbox(["read", "edit", "write", "bash"]), false);
	assert.equal(needsRepoSandbox(["read", "grep", "find", "ls"]), false);
	assert.equal(needsRepoSandbox(["read"], "readonly-repo"), true);
});

test("no tools field means pi's defaults, which include edit and write, so no automatic sandbox", () => {
	assert.deepEqual(effectiveTools(undefined), ["read", "bash", "edit", "write"]);
	assert.equal(needsRepoSandbox(undefined), false);
});

test("without an OS sandbox a read-only agent loses bash and never falls back to pi's defaults", () => {
	assert.deepEqual(unsandboxedFallback(["read", "bash", "ls"]), { tools: ["read", "ls"] });
	assert.deepEqual(unsandboxedFallback(["bash"]), { noTools: true });
	assert.deepEqual(unsandboxedFallback(["b*"]), { noTools: true });
	assert.deepEqual(unsandboxedFallback(undefined), { tools: ["read"] });
	assert.deepEqual(unsandboxedFallback(["-edit", "-write"]), { tools: ["read"] });
});

test("isInside matches path segments, not string prefixes", () => {
	assert.equal(isInside("/a/repo/x", "/a/repo"), true);
	assert.equal(isInside("/a/repo", "/a/repo"), true);
	assert.equal(isInside("/a/repo2", "/a/repo"), false);
});

test("isReadOnlyAgent allows retrying sandboxed and strictly read-only built-in agents", () => {
	assert.equal(isReadOnlyAgent(["read", "grep", "find", "ls"]), true);
	assert.equal(isReadOnlyAgent(["read", "bash"], "readonly-repo"), true);
	assert.equal(isReadOnlyAgent(["-bash", "-edit", "-write"]), true);
	assert.equal(isReadOnlyAgent(undefined), false);
	assert.equal(isReadOnlyAgent(["read", "edit"]), false);
	assert.equal(isReadOnlyAgent(["read", "mcp_write"]), false);
	assert.equal(isReadOnlyAgent(["read", "r*"]), false);
	assert.equal(isReadOnlyAgent(["-*"]), false);
});
