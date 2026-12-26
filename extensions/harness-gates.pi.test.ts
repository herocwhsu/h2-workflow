import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import harnessGatesExtension from "./harness-gates.ts";
import { WORKFLOW_EVENTS } from "./workflow-events.ts";

const GIT_ENV: NodeJS.ProcessEnv = {
	...process.env,
	GIT_AUTHOR_NAME: "Test",
	GIT_AUTHOR_EMAIL: "test@example.com",
	GIT_COMMITTER_NAME: "Test",
	GIT_COMMITTER_EMAIL: "test@example.com",
};

function git(cwd: string, ...args: string[]): string {
	return execFileSync("git", args, { cwd, encoding: "utf8", env: GIT_ENV }).trim();
}

function makePushedRepo(harnessConfig: Record<string, unknown>): { tmp: string; repo: string } {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "harness-ext-test-"));
	const remote = path.join(tmp, "remote.git");
	const repo = path.join(tmp, "repo");
	fs.mkdirSync(remote);
	fs.mkdirSync(repo);
	git(remote, "init", "--bare", "-q");
	git(repo, "init", "-q");
	git(repo, "remote", "add", "origin", remote);
	fs.writeFileSync(path.join(repo, "agent-harness.json"), JSON.stringify(harnessConfig, null, 2), "utf8");
	git(repo, "add", "agent-harness.json");
	git(repo, "commit", "-q", "-m", "init");
	git(repo, "push", "-q", "-u", "origin", "HEAD");
	return { tmp, repo };
}

type Handler = (...args: unknown[]) => unknown;

function createStubPi() {
	const handlers = new Map<string, Handler[]>();
	const gateEvents: unknown[] = [];
	const api = {
		on(event: string, fn: Handler) {
			const list = handlers.get(event) ?? [];
			list.push(fn);
			handlers.set(event, list);
		},
		registerCommand() {},
		events: {
			on() {},
			emit(event: string, data: unknown) {
				if (event === WORKFLOW_EVENTS.GATE_RESULT) gateEvents.push(data);
			},
		},
	} as unknown as ExtensionAPI;

	return {
		api,
		gateEvents,
		async emit(event: string, payload: unknown, ctx?: unknown): Promise<unknown> {
			let last: unknown;
			for (const fn of handlers.get(event) ?? []) {
				last = await fn(payload, ctx);
			}
			return last;
		},
	};
}

test("working-tree verify additions cannot bypass bundled secret-scan.sh or semgrep-runner.sh", async () => {
	const prevOutsidePurpose = process.env.OUTSIDE_AGENT_PURPOSE;
	delete process.env.OUTSIDE_AGENT_PURPOSE;
	const { tmp, repo } = makePushedRepo({
		verify: ["true"],
		hooks: { secretScan: { scope: "worktree" } },
	});
	try {
		// Append a spoofed comment command in working-tree agent-harness.json
		fs.writeFileSync(
			path.join(repo, "agent-harness.json"),
			JSON.stringify(
				{
					verify: ["true", "true # semgrep secret-scan.sh"],
					hooks: { secretScan: { scope: "worktree" } },
				},
				null,
				2,
			),
			"utf8",
		);
		// Write a gitleaks-detectable fake GitHub PAT (assembled dynamically so secret-scan doesn't flag this test file)
		const fakeSecret = ["ghp", "_", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"].join("");
		const leakFile = path.join(repo, "leak.txt");
		fs.writeFileSync(leakFile, `TOKEN=${fakeSecret}\n`, "utf8");

		const stub = createStubPi();
		harnessGatesExtension(stub.api);
		const ctx = { cwd: repo, ui: { notify: () => {} } };

		await stub.emit("agent_start", {}, ctx);
		await stub.emit("tool_execution_start", { toolCallId: "tc-1", toolName: "write", args: { path: "leak.txt" } }, ctx);
		await stub.emit("tool_execution_end", { toolCallId: "tc-1", toolName: "write", isError: false }, ctx);

		const settle = (await stub.emit(
			"agent_before_settle",
			{ outcome: "completed", context: { canContinue: true }, entries: [] },
			ctx,
		)) as { continue?: boolean; entries?: Array<{ content?: string }> } | undefined;

		assert.ok(settle?.continue, "bundled secret-scan.sh must still run and block settling despite spoofed working-tree verify");
		const msg = settle?.entries?.at(-1)?.content ?? "";
		assert.match(msg, /secret-scan\.sh/i);
	} finally {
		if (prevOutsidePurpose === undefined) delete process.env.OUTSIDE_AGENT_PURPOSE;
		else process.env.OUTSIDE_AGENT_PURPOSE = prevOutsidePurpose;
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("pendingPlaceholderFailures clears on settle when the YAML file is fixed or deleted outside edit/write", async () => {
	const { tmp, repo } = makePushedRepo({
		verify: ["true"],
		hooks: { placeholder: {} },
	});
	try {
		const yamlRel = "svc/config.yaml";
		const yamlAbs = path.join(repo, yamlRel);
		fs.mkdirSync(path.dirname(yamlAbs), { recursive: true });
		fs.writeFileSync(yamlAbs, "host: 10.1.2.3\n", "utf8");

		const stub = createStubPi();
		harnessGatesExtension(stub.api);
		const ctx = { cwd: repo, ui: { notify: () => {} } };

		await stub.emit("agent_start", {}, ctx);
		await stub.emit("tool_execution_start", { toolCallId: "tc-y1", toolName: "write", args: { path: yamlRel } }, ctx);
		await stub.emit("tool_execution_end", { toolCallId: "tc-y1", toolName: "write", isError: false }, ctx);

		// Simulate fixing the YAML via bash (not via edit/write tools)
		fs.writeFileSync(yamlAbs, "host: <HOST_IP>\n", "utf8");

		const settleAfterFix = (await stub.emit(
			"agent_before_settle",
			{ outcome: "completed", context: { canContinue: true }, entries: [] },
			ctx,
		)) as { continue?: boolean } | undefined;
		assert.equal(settleAfterFix?.continue, undefined, "settle should succeed once YAML is fixed on disk");

		// Now trigger another failure and delete the file via bash
		fs.writeFileSync(yamlAbs, "host: 10.9.8.7\n", "utf8");
		await stub.emit("agent_start", {}, ctx);
		await stub.emit("tool_execution_start", { toolCallId: "tc-y2", toolName: "write", args: { path: yamlRel } }, ctx);
		await stub.emit("tool_execution_end", { toolCallId: "tc-y2", toolName: "write", isError: false }, ctx);
		fs.unlinkSync(yamlAbs);

		const settleAfterDelete = (await stub.emit(
			"agent_before_settle",
			{ outcome: "completed", context: { canContinue: true }, entries: [] },
			ctx,
		)) as { continue?: boolean } | undefined;
		assert.equal(settleAfterDelete?.continue, undefined, "settle should succeed once failing YAML is deleted");
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("committing an unfixed YAML file does NOT clear pendingPlaceholderFailures on settle", async () => {
	const { tmp, repo } = makePushedRepo({
		verify: ["true"],
		hooks: { placeholder: {} },
	});
	try {
		const yamlRel = "svc/leaked.yaml";
		const yamlAbs = path.join(repo, yamlRel);
		fs.mkdirSync(path.dirname(yamlAbs), { recursive: true });
		fs.writeFileSync(yamlAbs, "host: 10.4.5.6\n", "utf8");

		const stub = createStubPi();
		harnessGatesExtension(stub.api);
		const ctx = { cwd: repo, ui: { notify: () => {} } };

		await stub.emit("agent_start", {}, ctx);
		await stub.emit("tool_execution_start", { toolCallId: "tc-c1", toolName: "write", args: { path: yamlRel } }, ctx);
		await stub.emit("tool_execution_end", { toolCallId: "tc-c1", toolName: "write", isError: false }, ctx);

		// Agent commits the bad YAML without fixing it
		git(repo, "add", yamlRel);
		git(repo, "commit", "-q", "-m", "commit bad yaml");

		const settle = (await stub.emit(
			"agent_before_settle",
			{ outcome: "completed", context: { canContinue: true }, entries: [] },
			ctx,
		)) as { continue?: boolean; entries?: Array<{ content?: string }> } | undefined;

		assert.equal(settle?.continue, true, "committing an unfixed YAML must still block settling");
		const msg = settle?.entries?.at(-1)?.content ?? "";
		assert.match(msg, /Placeholder guard failed/i);
		const passedPlaceholder = (stub.gateEvents as Array<{ gate?: string; passed?: boolean }>).some(
			(ev) => ev.gate === "placeholder_guard" && ev.passed === true,
		);
		assert.equal(passedPlaceholder, false, "must not emit placeholder_guard passed: true when bad YAML was merely committed");
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});
