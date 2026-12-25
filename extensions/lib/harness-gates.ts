import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";

export interface AgentHarnessConfig {
	project?: { name?: string };
	stack?: string[];
	skills?: string[];
	semgrep?: {
		enabled?: boolean;
		extends?: string[];
		rulesets?: string[];
		include?: string[];
		exclude?: string[];
		extraConfig?: string;
		args?: string[];
	};
	hooks?: {
		placeholder?: {
			enabled?: boolean;
			include?: string[];
			exclude?: string[];
		};
		[key: string]: unknown;
	};
	verify?: string[];
}

export interface RepoHarness {
	rootDir: string;
	configPath: string;
	config: AgentHarnessConfig;
	fromMergeBase: boolean;
}

export type HarnessResolution =
	| { status: "ok"; harness: RepoHarness }
	| { status: "none" }
	| { status: "error"; reason: string };

const DEFAULT_HOOKCFG_PATH = path.resolve(
	path.dirname(fileURLToPath(import.meta.url)),
	"..",
	"..",
	"hooks",
	"hookcfg.py",
);

function parseHarnessJson(raw: string): AgentHarnessConfig | null {
	try {
		const parsed = JSON.parse(raw) as unknown;
		if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
		return parsed as AgentHarnessConfig;
	} catch {
		return null;
	}
}

function readWorkingTreeHarness(filePath: string, rootDir: string): HarnessResolution {
	let st: fs.Stats;
	try {
		st = fs.lstatSync(filePath);
	} catch {
		return { status: "none" };
	}
	if (st.isSymbolicLink()) {
		return { status: "error", reason: "agent-harness.json must not be a symlink" };
	}
	if (!st.isFile()) {
		return { status: "error", reason: "agent-harness.json is not a regular file" };
	}
	let raw: string;
	try {
		raw = fs.readFileSync(filePath, "utf-8");
	} catch (err) {
		return { status: "error", reason: `cannot read agent-harness.json: ${err instanceof Error ? err.message : String(err)}` };
	}
	const parsed = parseHarnessJson(raw);
	if (!parsed) {
		return { status: "error", reason: "agent-harness.json is not valid JSON object" };
	}
	return { status: "ok", harness: { rootDir, configPath: filePath, config: parsed, fromMergeBase: false } };
}

export function resolveRepoHarness(cwd: string, hookcfgPath = DEFAULT_HOOKCFG_PATH): HarnessResolution {
	const start = path.resolve(cwd);
	let repoRoot: string | null = null;
	try {
		const out = execFileSync("git", ["rev-parse", "--show-toplevel"], {
			cwd: start,
			encoding: "utf8",
			stdio: ["ignore", "pipe", "ignore"],
			timeout: 5000,
		}).trim();
		if (out) repoRoot = out;
	} catch {
		repoRoot = null;
	}

	if (repoRoot) {
		const workingCopy = path.join(repoRoot, "agent-harness.json");
		try {
			if (fs.lstatSync(workingCopy).isSymbolicLink()) {
				return { status: "error", reason: "agent-harness.json must not be a symlink" };
			}
		} catch {
			// Working copy may be deleted; still check merge-base below.
		}

		if (!fs.existsSync(hookcfgPath)) {
			return { status: "error", reason: `hookcfg.py not found at ${hookcfgPath}` };
		}

		let base = "";
		try {
			base = execFileSync("python3", [hookcfgPath, "base", repoRoot], {
				cwd: repoRoot,
				encoding: "utf8",
				stdio: ["ignore", "pipe", "ignore"],
				timeout: 5000,
			}).trim();
		} catch (err) {
			return {
				status: "error",
				reason: `failed to resolve git merge-base via hookcfg.py: ${err instanceof Error ? err.message : String(err)}`,
			};
		}

		if (!base) {
			// Unborn repo (no commits yet): inspect only the repo root, never parent directories.
			return readWorkingTreeHarness(workingCopy, repoRoot);
		}

		try {
			const tree = execFileSync("git", ["ls-tree", base, "--", "agent-harness.json"], {
				cwd: repoRoot,
				encoding: "utf8",
				stdio: ["ignore", "pipe", "ignore"],
				timeout: 5000,
			});
			if (tree.startsWith("120000")) {
				return { status: "error", reason: "agent-harness.json must not be a symlink at merge-base" };
			}
		} catch (err) {
			return {
				status: "error",
				reason: `failed to inspect agent-harness.json at merge-base: ${err instanceof Error ? err.message : String(err)}`,
			};
		}

		let raw = "";
		try {
			raw = execFileSync("python3", [hookcfgPath, "show", repoRoot, "agent-harness.json"], {
				cwd: repoRoot,
				encoding: "utf8",
				stdio: ["ignore", "pipe", "ignore"],
				timeout: 5000,
			});
		} catch (err) {
			const status = (err as { status?: number | null })?.status;
			// Exit 1 from `hookcfg.py show` means the file is absent at merge-base:
			// fall back to repo-root working copy only (never parent directories).
			if (status === 1) return readWorkingTreeHarness(workingCopy, repoRoot);
			return {
				status: "error",
				reason: `failed to read agent-harness.json at merge-base: ${err instanceof Error ? err.message : String(err)}`,
			};
		}

		const parsed = parseHarnessJson(raw);
		if (!parsed) {
			return { status: "error", reason: "agent-harness.json at merge-base is not a valid JSON object" };
		}
		return {
			status: "ok",
			harness: { rootDir: repoRoot, configPath: workingCopy, config: parsed, fromMergeBase: true },
		};
	}

	let current = start;
	while (true) {
		const candidate = path.join(current, "agent-harness.json");
		const res = readWorkingTreeHarness(candidate, current);
		if (res.status !== "none") return res;
		const parent = path.dirname(current);
		if (parent === current) return { status: "none" };
		current = parent;
	}
}

export function findRepoHarness(cwd: string, hookcfgPath = DEFAULT_HOOKCFG_PATH): RepoHarness | null {
	const res = resolveRepoHarness(cwd, hookcfgPath);
	return res.status === "ok" ? res.harness : null;
}
