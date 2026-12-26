import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { findRepoHarness, resolveRepoHarness } from "./harness-gates.ts";
import { runCommandArgv } from "./run-command.ts";

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const PLACEHOLDER_GUARD = path.join(REPO_ROOT, "hooks", "placeholder-guard.sh");
const GIT_ENV = {
	...process.env,
	GIT_AUTHOR_NAME: "t",
	GIT_AUTHOR_EMAIL: "t@example.com",
	GIT_COMMITTER_NAME: "t",
	GIT_COMMITTER_EMAIL: "t@example.com",
};

function git(repo: string, ...args: string[]): string {
	return execFileSync("git", ["-C", repo, ...args], {
		encoding: "utf8",
		env: GIT_ENV,
		stdio: ["ignore", "pipe", "pipe"],
	});
}

function makePushedRepo(harness: Record<string, unknown> | string | null, files: Record<string, string> = {}): {
	tmp: string;
	repo: string;
} {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "harness-gates-test-"));
	const origin = path.join(tmp, "origin.git");
	const repo = path.join(tmp, "repo");
	execFileSync("git", ["init", "--bare", "-q", origin], { env: GIT_ENV });
	execFileSync("git", ["clone", "-q", origin, repo], { env: GIT_ENV });
	if (harness !== null) {
		const raw = typeof harness === "string" ? harness : JSON.stringify(harness);
		fs.writeFileSync(path.join(repo, "agent-harness.json"), raw, "utf8");
	}
	for (const [rel, body] of Object.entries(files)) {
		const full = path.join(repo, rel);
		fs.mkdirSync(path.dirname(full), { recursive: true });
		fs.writeFileSync(full, body, "utf8");
	}
	if (!fs.existsSync(path.join(repo, "README.md"))) {
		fs.writeFileSync(path.join(repo, "README.md"), "# demo\n", "utf8");
	}
	git(repo, "add", "-A");
	git(repo, "commit", "-q", "-m", "init");
	git(repo, "push", "-q", "-u", "origin", "HEAD");
	return { tmp, repo };
}

test("resolveRepoHarness reads merge-base config even when deleted or weakened in working tree", () => {
	const { tmp, repo } = makePushedRepo({
		project: { name: "demo" },
		semgrep: { enabled: true },
		verify: ["echo ok"],
	});
	try {
		fs.unlinkSync(path.join(repo, "agent-harness.json"));
		const afterDelete = findRepoHarness(repo);
		assert.ok(afterDelete);
		assert.equal(afterDelete.fromMergeBase, true);
		assert.deepEqual(afterDelete.config.verify, ["echo ok"]);
		assert.equal(afterDelete.config.semgrep?.enabled, true);

		fs.writeFileSync(
			path.join(repo, "agent-harness.json"),
			JSON.stringify({ semgrep: { enabled: false }, verify: [] }),
			"utf8",
		);
		const afterWeaken = findRepoHarness(repo);
		assert.ok(afterWeaken);
		assert.equal(afterWeaken.fromMergeBase, true);
		assert.deepEqual(afterWeaken.config.verify, ["echo ok"]);
		assert.equal(afterWeaken.config.semgrep?.enabled, true);
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("resolveRepoHarness fails closed on corrupt JSON or symlink at merge-base or working tree", () => {
	const bad = makePushedRepo("{not valid json");
	try {
		fs.writeFileSync(path.join(bad.repo, "agent-harness.json"), JSON.stringify({ verify: [] }), "utf8");
		const res = resolveRepoHarness(bad.repo);
		assert.equal(res.status, "error");
	} finally {
		fs.rmSync(bad.tmp, { recursive: true, force: true });
	}

	const sym = makePushedRepo({ verify: ["true"] });
	try {
		const outside = path.join(sym.tmp, "outside.json");
		fs.writeFileSync(outside, JSON.stringify({ verify: ["true"] }), "utf8");
		fs.unlinkSync(path.join(sym.repo, "agent-harness.json"));
		fs.symlinkSync(outside, path.join(sym.repo, "agent-harness.json"));
		assert.equal(resolveRepoHarness(sym.repo).status, "error");

		git(sym.repo, "add", "agent-harness.json");
		git(sym.repo, "commit", "-q", "-m", "symlink");
		git(sym.repo, "push", "-q");
		assert.equal(resolveRepoHarness(sym.repo).status, "error");
	} finally {
		fs.rmSync(sym.tmp, { recursive: true, force: true });
	}
});

test("resolveRepoHarness never walks above repoRoot when agent-harness.json is absent in a git repo", () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "harness-gates-parent-"));
	try {
		fs.writeFileSync(path.join(tmp, "agent-harness.json"), JSON.stringify({ verify: ["echo FROM_PARENT"] }), "utf8");
		const sub = path.join(tmp, "inner");
		fs.mkdirSync(sub);
		execFileSync("git", ["init", "-q", sub], { env: GIT_ENV });
		fs.writeFileSync(path.join(sub, "README.md"), "inner\n", "utf8");
		git(sub, "add", "README.md");
		git(sub, "commit", "-q", "-m", "init");
		assert.deepEqual(resolveRepoHarness(sub), { status: "none" });
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("resolveRepoHarness falls back to working-tree config only in unborn repos", () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "harness-gates-work-"));
	try {
		const repo = path.join(tmp, "repo");
		fs.mkdirSync(repo);
		execFileSync("git", ["init", "-q", repo], { env: GIT_ENV });
		fs.writeFileSync(path.join(repo, "agent-harness.json"), JSON.stringify({ verify: ["true"] }), "utf8");
		const found = resolveRepoHarness(repo);
		assert.equal(found.status, "ok");
		if (found.status === "ok") {
			assert.equal(found.harness.fromMergeBase, false);
			assert.deepEqual(found.harness.config.verify, ["true"]);
		}
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("placeholder-guard runs via runCommandArgv stdin and flags hardcoded IPs in YAML", async () => {
	const { tmp, repo } = makePushedRepo({ hooks: { placeholder: {} } });
	try {
		const badYaml = path.join(repo, "svc", "bad.yaml");
		fs.mkdirSync(path.dirname(badYaml), { recursive: true });
		fs.writeFileSync(badYaml, "host: 10.1.2.3\n", "utf8");
		const badRes = await runCommandArgv("bash", [PLACEHOLDER_GUARD], {
			cwd: repo,
			timeoutMs: 15_000,
			input: JSON.stringify({ tool_input: { file_path: badYaml } }),
		});
		assert.equal(badRes.ok, false);
		assert.equal(badRes.exitCode, 2);
		assert.match(badRes.output, /hardcoded IP/i);

		const cleanYaml = path.join(repo, "svc", "clean.yaml");
		fs.writeFileSync(cleanYaml, "host: <HOST_IP>\n", "utf8");
		const cleanRes = await runCommandArgv("bash", [PLACEHOLDER_GUARD], {
			cwd: repo,
			timeoutMs: 15_000,
			input: JSON.stringify({ tool_input: { file_path: cleanYaml } }),
		});
		assert.equal(cleanRes.ok, true);
		assert.equal(cleanRes.exitCode, 0);
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});

test("resolveRepoHarness fails closed when merge-base lists agent-harness.json but its blob is unreadable", () => {
	const { tmp, repo } = makePushedRepo({ verify: ["echo STRICT"] });
	try {
		// Find the committed blob SHA for agent-harness.json and remove it from .git/objects
		const blobSha = execFileSync("git", ["rev-parse", "HEAD:agent-harness.json"], {
			cwd: repo,
			encoding: "utf8",
			env: GIT_ENV,
		}).trim();
		const objPath = path.join(repo, ".git", "objects", blobSha.slice(0, 2), blobSha.slice(2));
		fs.chmodSync(objPath, 0o600);
		fs.unlinkSync(objPath);

		// Weaken the working-tree copy; resolver must NOT fall back to it
		fs.writeFileSync(path.join(repo, "agent-harness.json"), JSON.stringify({ verify: ["true"] }), "utf8");
		const res = resolveRepoHarness(repo);
		assert.equal(res.status, "error", `expected fail-closed error, got ${JSON.stringify(res)}`);
	} finally {
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});
