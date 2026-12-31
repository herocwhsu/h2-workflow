import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import hostSyncExtension from "./host-sync.ts";

test("a quota refresh that finishes after the session ended does not throw", async () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "host-sync-test-"));
	const saved = { ...process.env };
	const done = path.join(tmp, "done");
	fs.writeFileSync(path.join(tmp, "python3"), `#!/bin/sh\necho '{"groups":{}}'\ntouch '${done}'\n`, { mode: 0o755 });
	Object.assign(process.env, {
		PATH: `${tmp}${path.delimiter}${process.env.PATH}`,
		PI_CODING_AGENT_DIR: tmp,
		H2_WORKFLOW_DISABLE_AUTO_SYNC: "1",
	});
	delete process.env.PI_LANGFUSE_AGENT_NAME;
	delete process.env.H2_WORKFLOW_DISABLE_QUOTA;
	const errors: unknown[] = [];
	const capture = (error: unknown) => errors.push(error);
	process.on("uncaughtException", capture);
	try {
		const handlers = new Map<string, (...args: unknown[]) => unknown>();
		hostSyncExtension({
			on: (event: string, fn: (...args: unknown[]) => unknown) => handlers.set(event, fn),
			registerCommand() {},
		} as unknown as ExtensionAPI);
		let stale = false;
		const assertActive = () => {
			if (stale) throw new Error("This extension ctx is stale");
		};
		await handlers.get("session_start")?.({ reason: "startup" }, {
			get model() {
				assertActive();
				return { provider: "anthropic", id: "claude-test" };
			},
			get ui() {
				assertActive();
				return { notify() {} };
			},
		});
		stale = true;
		for (let i = 0; i < 100 && !fs.existsSync(done); i++) await new Promise((r) => setTimeout(r, 50));
		await new Promise((r) => setTimeout(r, 500));
		assert.deepEqual(errors, []);
	} finally {
		process.off("uncaughtException", capture);
		process.env = saved;
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("shouldAutoSync retries non-converged state after cooldown and skips converged or uninstalled state", async () => {
	const { shouldAutoSync } = await import("./host-sync.ts");
	const fp = "fp-123";
	const now = Date.parse("2026-12-28T12:00:00.000Z");

	assert.equal(shouldAutoSync(null, fp, now), true);
	assert.equal(shouldAutoSync({ uninstalled: true, fingerprint: "old" }, fp, now), false);
	assert.equal(shouldAutoSync({ fingerprint: "old", converged: true }, fp, now), true);
	assert.equal(shouldAutoSync({ fingerprint: fp, converged: true, syncedAt: "2026-12-28T00:00:00.000Z" }, fp, now), false);
	// Non-converged within 1h cooldown: do not spam
	assert.equal(shouldAutoSync({ fingerprint: fp, converged: false, syncedAt: "2026-12-28T11:30:00.000Z" }, fp, now), false);
	// Non-converged past 1h cooldown: retry automatically
	assert.equal(shouldAutoSync({ fingerprint: fp, converged: false, syncedAt: "2026-12-28T10:30:00.000Z" }, fp, now), true);
	// Backward clock jump (syncedAt in the future): must not suppress retry indefinitely
	assert.equal(shouldAutoSync({ fingerprint: fp, converged: false, syncedAt: "2027-01-28T12:00:00.000Z" }, fp, now), true);
	// Legacy state without converged flag: treat missing packages / warnings as non-converged after cooldown
	assert.equal(
		shouldAutoSync({ fingerprint: fp, warnings: ["pkg failed"], syncedAt: "2026-12-28T10:30:00.000Z" }, fp, now),
		true,
	);
});

test("computeFingerprint matches Python reconciler.compute_fingerprint", async () => {
	const { execFileSync } = await import("node:child_process");
	const { computeFingerprint } = await import("./host-sync.ts");
	// test_ts_units runs under --preserve-symlinks inside a temp mirror without scripts/ or config files.
	const repoRoot = path.resolve(path.dirname(fs.realpathSync(fileURLToPath(import.meta.url))), "..");
	assert.ok(fs.existsSync(path.join(repoRoot, "host-config.json")), "expected real repoRoot with host-config.json");
	assert.ok(fs.existsSync(path.join(repoRoot, "catalog.json")), "expected real repoRoot with catalog.json");
	const tsFp = computeFingerprint(repoRoot);
	const pyFp = execFileSync(
		"python3",
		[
			"-c",
			"import pathlib, sys; sys.path.insert(0, sys.argv[1]); from host_sync.reconciler import compute_fingerprint; print(compute_fingerprint(pathlib.Path(sys.argv[2])))",
			path.join(repoRoot, "scripts"),
			repoRoot,
		],
		{ encoding: "utf8" },
	).trim();
	assert.equal(tsFp, pyFp);
});
