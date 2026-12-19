import assert from "node:assert/strict";
import { test } from "node:test";
import { EditTracker } from "./edit-tracker.ts";

test("an edit reports the path recorded when the call started", () => {
	const t = new EditTracker();
	t.start("c1", "edit", { path: "scripts/run.sh" });
	assert.deepEqual(t.end("c1", "edit", false), { edited: true, path: "scripts/run.sh" });
});

test("write with file_path is tracked too", () => {
	const t = new EditTracker();
	t.start("c2", "write", { file_path: "/abs/x.sh" });
	assert.deepEqual(t.end("c2", "write", false), { edited: true, path: "/abs/x.sh" });
});

test("failed calls and non-editing tools do not count", () => {
	const t = new EditTracker();
	t.start("c3", "edit", { path: "a.sh" });
	assert.deepEqual(t.end("c3", "edit", true), { edited: false });
	t.start("c4", "bash", { command: "ls" });
	assert.deepEqual(t.end("c4", "bash", false), { edited: false });
});

test("an edit whose start was missed still counts as an edit, without a path", () => {
	const t = new EditTracker();
	assert.deepEqual(t.end("unknown", "edit", false), { edited: true, path: undefined });
});

test("finished calls are forgotten", () => {
	const t = new EditTracker();
	t.start("c5", "edit", { path: "a.sh" });
	t.end("c5", "edit", false);
	assert.deepEqual(t.end("c5", "edit", false), { edited: true, path: undefined });
});
