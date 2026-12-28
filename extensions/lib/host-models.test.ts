import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import {
	applyProbe,
	inventoryFingerprint,
	markUnusable,
	needsProbe,
	parseListModels,
	readHostModels,
	usableModels,
	writeHostModels,
} from "./host-models.ts";

const LIST = `provider     model                         context  max-out  thinking  images
anthropic    claude-opus-5-5               1M       128K     yes       yes
antigravity  gemini-4-neon                 1M       65.5K    yes       yes

`;

test("parseListModels reads provider/model pairs from pi --list-models", () => {
	assert.deepEqual(parseListModels(LIST), ["anthropic/claude-opus-5-5", "antigravity/gemini-4-neon"]);
	assert.deepEqual(parseListModels(""), []);
});

test("fingerprint ignores order", () => {
	assert.equal(inventoryFingerprint(["b/x", "a/y"]), inventoryFingerprint(["a/y", "b/x"]));
	assert.notEqual(inventoryFingerprint(["a/y"]), inventoryFingerprint(["a/y", "b/x"]));
});

test("a probe is needed when the file is missing or the session inventory changed", () => {
	const inv = inventoryFingerprint(["a/x"]);
	const file = applyProbe(["a/x"], inv, "2026-12-19T00:00:00Z");
	assert.equal(needsProbe(undefined, inv), true);
	assert.equal(needsProbe(file, inv), false);
	assert.equal(needsProbe(file, inventoryFingerprint(["a/x", "b/y"])), true);
});

const T0 = "2026-12-19T00:00:00.000Z";
const T1 = "2026-12-19T01:00:00.000Z";

test("a model that failed stays unusable across re-probes of the same inventory", () => {
	const inv = inventoryFingerprint(["a/x", "b/y"]);
	let file = applyProbe(["a/x", "b/y"], inv, T0);
	file = markUnusable(file, "a/x", "401 Unauthorized", T0);
	assert.deepEqual(usableModels(file, T1), ["b/y"]);
	file = applyProbe(["a/x", "b/y"], inv, T1, file);
	assert.deepEqual(usableModels(file, T1), ["b/y"]);
	assert.equal(file.unusable["a/x"].reason, "401 Unauthorized");
});

test("a changed inventory clears failure marks (a key may have been added)", () => {
	let file = applyProbe(["a/x"], inventoryFingerprint(["a/x"]), "t0");
	file = markUnusable(file, "a/x", "no key", T0);
	file = applyProbe(["a/x", "b/y"], inventoryFingerprint(["a/x", "b/y"]), T1, file);
	assert.deepEqual(usableModels(file, T1), ["a/x", "b/y"]);
});

test("write then read round-trips; a corrupt or missing file reads as undefined", () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "hm-"));
	const f = path.join(dir, "state", "host-models.json");
	assert.equal(readHostModels(f), undefined);
	const file = applyProbe(["a/x"], inventoryFingerprint(["a/x"]), "t0");
	writeHostModels(f, file);
	assert.deepEqual(readHostModels(f), file);
	fs.writeFileSync(f, "{not json");
	assert.equal(readHostModels(f), undefined);
	fs.rmSync(dir, { recursive: true });
});

test("a failure mark expires after a day, so a fixed key is tried again", () => {
	let file = applyProbe(["a/x"], inventoryFingerprint(["a/x"]), T0);
	file = markUnusable(file, "a/x", "401", T0);
	assert.deepEqual(usableModels(file, "2026-12-19T23:59:00.000Z"), []);
	assert.deepEqual(usableModels(file, "2026-12-20T00:01:00.000Z"), ["a/x"]);
});

test("marks are stored redacted", () => {
	const file = markUnusable(applyProbe(["a/x"], "i", T0), "a/x", "Incorrect API key provided: sk-proj-abcDEF1234567890xyz", T0);
	assert.doesNotMatch(file.unusable["a/x"].reason, /sk-proj/);
});

test("the cache file is private to the user", () => {
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "hm-"));
	const f = path.join(dir, "host-models.json");
	writeHostModels(f, applyProbe(["a/x"], "i", T0));
	assert.equal(fs.statSync(f).mode & 0o777, 0o600);
	fs.rmSync(dir, { recursive: true });
});

test("updateHostModels atomically merges updates under a lock without losing marks", async () => {
	const { updateHostModels } = await import("./host-models.ts");
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "hm-lock-"));
	try {
		const f = path.join(dir, "host-models.json");
		writeHostModels(f, applyProbe(["a/x", "b/y"], "i", T0));
		updateHostModels(f, (cur) => markUnusable(cur!, "a/x", "401", T0));
		updateHostModels(f, (cur) => markUnusable(cur!, "b/y", "403", T0));
		const final = readHostModels(f)!;
		assert.ok(final.unusable["a/x"]);
		assert.ok(final.unusable["b/y"]);
		assert.equal(fs.existsSync(`${f}.lock`), false);

		// A fresh lock held by another writer causes updateHostModels to fail instead of writing unlocked.
		fs.writeFileSync(`${f}.lock`, "99999\n");
		assert.throws(() => updateHostModels(f, (cur) => markUnusable(cur!, "c/z", "500", T0)), /Timed out acquiring lock/);
		assert.equal(readHostModels(f)!.unusable["c/z"], undefined);
	} finally {
		fs.rmSync(dir, { recursive: true, force: true });
	}
});
