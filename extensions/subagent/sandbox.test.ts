import assert from "node:assert/strict";
import { test } from "node:test";
import { isInside, needsRepoSandbox, toolsWithoutSandbox } from "./sandbox.ts";

test("bash without edit/write is sandboxed even when the field is missing or misspelled", () => {
	assert.equal(needsRepoSandbox(["read", "bash"]), true);
	assert.equal(needsRepoSandbox(["read", "bash"], "readonly_repo"), true);
	assert.equal(needsRepoSandbox(["read", "bash"], "Readonly-Repo"), true);
});

test("agents that edit, or have no bash, are not sandboxed unless they ask", () => {
	assert.equal(needsRepoSandbox(["read", "edit", "write", "bash"]), false);
	assert.equal(needsRepoSandbox(["read", "grep", "find", "ls"]), false);
	assert.equal(needsRepoSandbox(undefined), false);
	assert.equal(needsRepoSandbox(["read"], "readonly-repo"), true);
});

test("without an OS sandbox a read-only agent loses bash but keeps its other tools", () => {
	assert.deepEqual(toolsWithoutSandbox(["read", "bash", "ls"], false, true), ["read", "ls"]);
	assert.deepEqual(toolsWithoutSandbox(["read", "bash"], true, true), ["read", "bash"]);
	assert.deepEqual(toolsWithoutSandbox(["read", "edit", "bash"], false, false), ["read", "edit", "bash"]);
});

test("isInside matches path segments, not string prefixes", () => {
	assert.equal(isInside("/a/repo/x", "/a/repo"), true);
	assert.equal(isInside("/a/repo", "/a/repo"), true);
	assert.equal(isInside("/a/repo2", "/a/repo"), false);
});
