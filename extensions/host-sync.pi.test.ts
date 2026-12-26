import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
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
