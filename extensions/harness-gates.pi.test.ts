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

test("exhausted verify retries still run final verification and surface a visible failure warning", async () => {
	const { tmp, repo } = makePushedRepo({
		verify: ["test -f ok.flag"],
	});
	try {
		const stub = createStubPi();
		harnessGatesExtension(stub.api);
		const warnings: string[] = [];
		const ctx = { cwd: repo, hasUI: true, ui: { notify: (msg: string, level?: string) => { if (level === "warning") warnings.push(msg); } } };

		await stub.emit("agent_start", {}, ctx);
		fs.writeFileSync(path.join(repo, "app.txt"), "v1\n", "utf8");
		await stub.emit("tool_execution_start", { toolCallId: "tc-e1", toolName: "write", args: { path: "app.txt" } }, ctx);
		await stub.emit("tool_execution_end", { toolCallId: "tc-e1", toolName: "write", isError: false }, ctx);

		// Retries 1 and 2 fail and continue
		const r1 = (await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { continue?: boolean } | undefined;
		assert.equal(r1?.continue, true);
		const r2 = (await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { continue?: boolean } | undefined;
		assert.equal(r2?.continue, true);

		// 3rd settle still failing: must still run verify, emit passed: false, and surface exhausted warning (not silent return)
		const beforeCount = stub.gateEvents.length;
		const r3 = (await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { continue?: boolean; entries?: Array<{ customType?: string; content?: string }> } | undefined;
		assert.equal(r3?.continue, undefined, "exhausted retry budget must not infinite-loop");
		assert.equal(stub.gateEvents.length, beforeCount + 1, "final verify must still run and emit GATE_RESULT");
		const lastEvent = stub.gateEvents.at(-1) as { gate?: string; passed?: boolean };
		assert.equal(lastEvent.gate, "harness_verify");
		assert.equal(lastEvent.passed, false);
		assert.ok(r3?.entries?.some((e) => e.customType === "harness-gate-exhausted"), "must append visible exhausted message");
		assert.ok(warnings.some((w) => /exhausted|still failing/i.test(w)));
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("syntax retries do not starve verify suite from running and blocking", async () => {
	const { tmp, repo } = makePushedRepo({
		verify: ["test -f ok.flag"],
	});
	try {
		const stub = createStubPi();
		harnessGatesExtension(stub.api);
		const ctx = { cwd: repo, ui: { notify: () => {} } };

		await stub.emit("agent_start", {}, ctx);
		const shFile = path.join(repo, "bad.sh");
		fs.writeFileSync(shFile, "if then\n", "utf8");
		await stub.emit("tool_execution_start", { toolCallId: "tc-s1", toolName: "write", args: { path: "bad.sh" } }, ctx);
		await stub.emit("tool_execution_end", { toolCallId: "tc-s1", toolName: "write", isError: false }, ctx);

		// 2 syntax failures consume preflight budget
		assert.equal(((await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { continue?: boolean } | undefined)?.continue, true);
		assert.equal(((await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { continue?: boolean } | undefined)?.continue, true);

		// Fix syntax, but verify still fails (no ok.flag) -> verify MUST still run and block with continue: true!
		fs.writeFileSync(shFile, "echo ok\n", "utf8");
		const rVerify = (await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { continue?: boolean; entries?: Array<{ content?: string }> } | undefined;
		assert.equal(rVerify?.continue, true, "verify suite must still get its retry budget after syntax retries");
		assert.match(rVerify?.entries?.at(-1)?.content ?? "", /Verification failed/i);
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("semgrep tool error (rc=1) emits not_scanned rather than passed: true", async () => {
	const { tmp, repo } = makePushedRepo({
		stack: ["python"],
		verify: ["true"],
		semgrep: { extraConfig: "broken.yml" },
	});
	try {
		const fakeBin = path.join(tmp, "bin");
		fs.mkdirSync(fakeBin);
		const fakeSemgrep = path.join(fakeBin, "semgrep");
		fs.writeFileSync(fakeSemgrep, "#!/bin/sh\necho 'simulated offline registry error' >&2\nexit 2\n", { mode: 0o755 });
		const prevPath = process.env.PATH;
		process.env.PATH = `${fakeBin}${path.delimiter}${prevPath ?? ""}`;
		try {
			fs.writeFileSync(path.join(repo, "app.py"), "x = 1\n", "utf8");
			const stub = createStubPi();
			harnessGatesExtension(stub.api);
			const ctx = { cwd: repo, ui: { notify: () => {} } };

			await stub.emit("agent_start", {}, ctx);
			await stub.emit("tool_execution_start", { toolCallId: "tc-sg1", toolName: "write", args: { path: "app.py" } }, ctx);
			await stub.emit("tool_execution_end", { toolCallId: "tc-sg1", toolName: "write", isError: false }, ctx);

			await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx);
			const ev = stub.gateEvents.find((e) => (e as { gate?: string }).gate === "harness_verify") as
				| { passed?: boolean; status?: string; detail?: string }
				| undefined;
			assert.ok(ev, "harness_verify event must be emitted");
			assert.equal(ev.passed, false, "semgrep tool failure must NOT emit passed: true");
			assert.equal(ev.status, "not_scanned");
		} finally {
			process.env.PATH = prevPath;
		}
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("bash/outside-agent file edits trigger verify while read-only turns on a dirty repo do not", async () => {
	const { tmp, repo } = makePushedRepo({
		verify: ["test -f ok.flag"],
	});
	try {
		// Make repo already dirty BEFORE agent_start
		fs.writeFileSync(path.join(repo, "preexisting.txt"), "dirty\n", "utf8");
		const stub = createStubPi();
		harnessGatesExtension(stub.api);
		const ctx = { cwd: repo, ui: { notify: () => {} } };

		// Read-only turn on already-dirty repo: must NOT trigger verify
		await stub.emit("agent_start", {}, ctx);
		const readOnlySettle = (await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { continue?: boolean } | undefined;
		assert.equal(readOnlySettle?.continue, undefined, "read-only turn in an already-dirty repo must not trigger verify");
		await stub.emit("agent_settled", {}, ctx);

		// Mutate a file via bash, then simulate mid-run agent_start continuation (e.g. auto-retry/compaction):
		// earlier edit must still be detected at settle!
		await stub.emit("agent_start", {}, ctx);
		fs.writeFileSync(path.join(repo, "bash_edited.txt"), "changed\n", "utf8");
		await stub.emit("agent_start", {}, ctx);
		const bashEditSettle = (await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { continue?: boolean; entries?: Array<{ content?: string }> } | undefined;
		assert.equal(bashEditSettle?.continue, true, "file edit outside edit/write tools must trigger harness verify even after mid-run agent_start continuation");
		assert.match(bashEditSettle?.entries?.at(-1)?.content ?? "", /Verification failed/i);
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("already-dirty tracked binary file modified via bash triggers verification", async () => {
	const { tmp, repo } = makePushedRepo({
		verify: ["test -f ok.flag"],
	});
	try {
		const binFile = path.join(repo, "data.bin");
		fs.writeFileSync(binFile, Buffer.from([0x00, 0x01, 0x02, 0xff]));
		git(repo, "add", "data.bin");
		git(repo, "commit", "-q", "-m", "add binary");
		git(repo, "push", "-q");
		// Make tracked binary dirty BEFORE agent_start
		fs.writeFileSync(binFile, Buffer.from([0x00, 0x01, 0x02, 0xfe]));

		const stub = createStubPi();
		harnessGatesExtension(stub.api);
		const ctx = { cwd: repo, ui: { notify: () => {} } };

		await stub.emit("agent_start", {}, ctx);
		// Modify the already-dirty binary file again during the run via bash
		await new Promise((r) => setTimeout(r, 20));
		fs.writeFileSync(binFile, Buffer.from([0x00, 0x01, 0x02, 0xfd, 0xaa]));

		const settle = (await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { continue?: boolean; entries?: Array<{ content?: string }> } | undefined;
		assert.equal(settle?.continue, true, "modifying an already-dirty tracked binary file must trigger verify");
		assert.match(settle?.entries?.at(-1)?.content ?? "", /Verification failed/i);
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("multiple failing YAML files are all listed when placeholder retries are exhausted", async () => {
	const { tmp, repo } = makePushedRepo({
		verify: ["true"],
		hooks: { placeholder: {} },
	});
	try {
		const aYaml = path.join(repo, "svc/a.yaml");
		const bYaml = path.join(repo, "svc/b.yaml");
		fs.mkdirSync(path.dirname(aYaml), { recursive: true });
		fs.writeFileSync(aYaml, "host: 10.1.1.1\n", "utf8");
		fs.writeFileSync(bYaml, "host: 10.2.2.2\n", "utf8");

		const stub = createStubPi();
		harnessGatesExtension(stub.api);
		const ctx = { cwd: repo, ui: { notify: () => {} } };

		await stub.emit("agent_start", {}, ctx);
		await stub.emit("tool_execution_start", { toolCallId: "y-a", toolName: "write", args: { path: "svc/a.yaml" } }, ctx);
		await stub.emit("tool_execution_end", { toolCallId: "y-a", toolName: "write", isError: false }, ctx);
		await stub.emit("tool_execution_start", { toolCallId: "y-b", toolName: "write", args: { path: "svc/b.yaml" } }, ctx);
		await stub.emit("tool_execution_end", { toolCallId: "y-b", toolName: "write", isError: false }, ctx);

		// Exhaust 2 preflight retries
		assert.equal(((await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { continue?: boolean } | undefined)?.continue, true);
		assert.equal(((await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { continue?: boolean } | undefined)?.continue, true);

		// 3rd settle: verify passes, exhausted notice MUST list BOTH a.yaml and b.yaml
		const r3 = (await stub.emit("agent_before_settle", { outcome: "completed", context: { canContinue: true }, entries: [] }, ctx)) as { entries?: Array<{ customType?: string; content?: string }> } | undefined;
		const exhausted = r3?.entries?.find((e) => e.customType === "harness-gate-exhausted");
		assert.ok(exhausted, "must emit harness-gate-exhausted");
		assert.match(exhausted.content ?? "", /a\.yaml/);
		assert.match(exhausted.content ?? "", /b\.yaml/);
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});
