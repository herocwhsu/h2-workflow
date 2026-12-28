import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import { parseSpoolEntry } from "./langfuse.ts";
import { drainSpoolDir, recoverStaleSpoolClaims } from "./langfuse-spool.ts";

test("recoverStaleSpoolClaims restores stale .json and .json.v2 claims but leaves fresh claims alone", () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "lf-spool-unit-"));
	try {
		const now = Date.now();
		const staleTs = now - 10 * 60 * 1000;
		const freshTs = now - 5_000;
		const staleV1 = path.join(dir, `2026-12-28T00-00-00.000Z-1-aaaa.json.sending.${staleTs}.123.abcd`);
		const staleV2 = path.join(dir, `2026-12-28T00-00-01.000Z-2-bbbb.json.v2.sending.${staleTs}.123.ef01`);
		const freshV1 = path.join(dir, `2026-12-28T00-00-02.000Z-3-cccc.json.sending.${freshTs}.123.2345`);
		for (const f of [staleV1, staleV2, freshV1]) fs.writeFileSync(f, "{}", "utf8");

		recoverStaleSpoolClaims(dir, now);

		const remaining = fs.readdirSync(dir).sort();
		assert.deepEqual(remaining, [
			"2026-12-28T00-00-00.000Z-1-aaaa.json",
			"2026-12-28T00-00-01.000Z-2-bbbb.json.v2",
			`2026-12-28T00-00-02.000Z-3-cccc.json.sending.${freshTs}.123.2345`,
		]);
	} finally {
		fs.rmSync(dir, { recursive: true, force: true });
	}
});

test("drainSpoolDir re-spools partial failures and deletes fully sent or corrupt files", async () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "lf-spool-drain-"));
	try {
		const corrupt = path.join(dir, "2026-12-28T00-00-00.000Z-0-0000.json");
		const partial = path.join(dir, "2026-12-28T00-00-01.000Z-1-1111.json");
		fs.writeFileSync(corrupt, "{bad json", "utf8");
		fs.writeFileSync(
			partial,
			JSON.stringify({
				events: [
					{ id: "e1", type: "trace-create", timestamp: "2026-12-28T00:00:00Z", body: { id: "t1" } },
					{ id: "e2", type: "trace-create", timestamp: "2026-12-28T00:00:01Z", body: { id: "t2" } },
				],
			}),
			"utf8",
		);

		const stats = await drainSpoolDir(dir, async (events) => ({
			retryable: events.slice(1),
			sent: 1,
			dropped: 0,
		}));
		assert.equal(stats.sent, 1);
		assert.equal(stats.dropped, 0);
		assert.equal(fs.existsSync(corrupt), false, "corrupt spool file must be removed");
		const left = parseSpoolEntry(JSON.parse(fs.readFileSync(partial, "utf8")));
		assert.deepEqual(left?.events.map((e) => e.id), ["e2"]);
	} finally {
		fs.rmSync(dir, { recursive: true, force: true });
	}
});

test("drainSpoolDir does not set clearedError when a later file fails, drops, or throws, and stops on retryable failure", async () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "lf-spool-err-"));
	const makeFile = (name: string, id: string) =>
		fs.writeFileSync(
			path.join(dir, name),
			JSON.stringify({ events: [{ id, type: "trace-create", timestamp: "2026-12-28T00:00:00Z", body: { id } }] }),
			"utf8",
		);
	try {
		// Case 1: file A succeeds, file B permanently drops -> clearedError must be false
		makeFile("2026-12-28T00-00-00.000Z-1-aaaa.json", "a");
		makeFile("2026-12-28T00-00-01.000Z-2-bbbb.json", "b");
		let idx = 0;
		const dropStats = await drainSpoolDir(dir, async () =>
			idx++ === 0 ? { retryable: [], sent: 1, dropped: 0 } : { retryable: [], sent: 0, dropped: 1 },
		);
		assert.equal(dropStats.sent, 1);
		assert.equal(dropStats.dropped, 1);
		assert.equal(dropStats.clearedError, false, "drop on later file must not clear earlier/new error");

		// Case 2: file A succeeds, file B returns retryable (full retry) -> clearedError false, stops before file C
		makeFile("2026-12-28T00-00-02.000Z-3-cccc.json", "c");
		makeFile("2026-12-28T00-00-03.000Z-4-dddd.json", "d");
		makeFile("2026-12-28T00-00-04.000Z-5-eeee.json", "e");
		const seen: string[] = [];
		const retryStats = await drainSpoolDir(dir, async (events) => {
			seen.push(events[0].id);
			if (events[0].id === "c") return { retryable: [], sent: 1, dropped: 0 };
			return { retryable: events, sent: 0, dropped: 0 };
		});
		assert.deepEqual(seen, ["c", "d"], "must stop draining before file e on retryable failure");
		assert.equal(retryStats.clearedError, false);
		assert.equal(fs.existsSync(path.join(dir, "2026-12-28T00-00-03.000Z-4-dddd.json")), true, "d restored");
		assert.equal(fs.existsSync(path.join(dir, "2026-12-28T00-00-04.000Z-5-eeee.json")), true, "e untouched");

		// Case 3: sendBatch throws -> clearedError false, error populated, claim restored
		const throwStats = await drainSpoolDir(dir, async () => {
			throw new Error("network down");
		});
		assert.equal(throwStats.clearedError, false);
		assert.equal(throwStats.error, "network down");
		assert.equal(fs.readdirSync(dir).some((f) => f.includes(".sending.")), false, "no stranded .sending claims");
	} finally {
		fs.rmSync(dir, { recursive: true, force: true });
	}
});
