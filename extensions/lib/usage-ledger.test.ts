import assert from "node:assert/strict";
import { test } from "node:test";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { appendUsage, subagentUsage, polishUsage, compactionUsage, LEDGER_ROTATE_BYTES } from "./usage-ledger.ts";

test("append records normalized usage and defaults", () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "usage-ledger-"));
	try {
		const file = path.join(dir, "state", "usage-ledger.jsonl");
		appendUsage({ source: "pi-polish", provider: "p", model: "m" }, file);
		const entry = JSON.parse(fs.readFileSync(file, "utf8"));
		assert.ok(!Number.isNaN(Date.parse(entry.ts)));
		assert.deepEqual({ ...entry, ts: "time" }, { ts: "time", source: "pi-polish", provider: "p", model: "m", input: 0, output: 0, cacheRead: 0, cacheWrite: 0, costUsd: 0 });
	} finally { fs.rmSync(dir, { recursive: true, force: true }); }
});

test("append never throws and rotates an oversized ledger to .1", () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "usage-ledger-"));
	try {
		fs.writeFileSync(path.join(dir, "not-a-directory"), "");
		assert.doesNotThrow(() => appendUsage({ source: "pi-polish", provider: "p", model: "m" }, path.join(dir, "not-a-directory", "x")));
		const file = path.join(dir, "ledger");
		fs.writeFileSync(`${file}.1`, "stale\n");
		fs.writeFileSync(file, `${JSON.stringify({ ts: new Date().toISOString(), marker: "old", padding: "x".repeat(LEDGER_ROTATE_BYTES) })}\n`);
		appendUsage({ source: "pi-polish", provider: "p", model: "m" }, file);
		const rotated = fs.readFileSync(`${file}.1`, "utf8").trim().split("\n").map((line) => JSON.parse(line));
		assert.equal(rotated[0].marker, "old");
		assert.equal(rotated[1].source, "pi-polish");
		assert.equal(fs.existsSync(file), false);
		appendUsage({ source: "pi-polish", provider: "p", model: "n" }, file);
		const fresh = fs.readFileSync(file, "utf8").trim().split("\n").map((line) => JSON.parse(line));
		assert.deepEqual(fresh.map((l) => l.model), ["n"]);
	} finally { fs.rmSync(dir, { recursive: true, force: true }); }
});

test("map child, polish and compaction usage", () => {
	const usage = { input: 2, output: 3, cacheRead: 4, cacheWrite: 5, cost: { total: 0.25 } };
	assert.deepEqual(subagentUsage({ agent: "worker", messages: [{ role: "assistant", provider: "p", model: "m" }], usage: { ...usage, cost: 0.25 } }), { source: "pi-subagent", role: "worker", provider: "p", model: "m", input: 2, output: 3, cacheRead: 4, cacheWrite: 5, costUsd: 0.25 });
	assert.deepEqual(polishUsage({ provider: "p", id: "m" }, usage), { source: "pi-polish", provider: "p", model: "m", input: 2, output: 3, cacheRead: 4, cacheWrite: 5, costUsd: 0.25 });
	assert.deepEqual(compactionUsage({ provider: "p", id: "m" }, usage), { source: "pi-compaction", provider: "p", model: "m", input: 2, output: 3, cacheRead: 4, cacheWrite: 5, costUsd: 0.25 });
	assert.equal(compactionUsage({ provider: "p", id: "m" }, undefined), undefined);
});
