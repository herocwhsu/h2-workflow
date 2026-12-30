/**
 * Automatic Host Setup Sync Extension for Pi (`/workflow-sync`)
 *
 * Keeps every host automatically aligned with `h2-workflow/host-config.json` and
 * `h2-workflow/catalog.json` whenever `h2-workflow` updates (via
 * `git pull` or `pi update --extensions`) — no manual re-configuration needed.
 *
 * Behavior:
 *   1. On load (factory): hydrates unset `env` defaults from `host-config.json`
 *      into `process.env` so Pi providers (e.g. `pi-agy-provider`) and child CLIs
 *      pick them up immediately without overwriting explicit user env vars.
 *   2. On `session_start` (`startup` | `reload`): compares a fast SHA-256
 *      fingerprint against `~/.pi/agent/h2-workflow-sync-state.json`.
 *      - Unchanged: <1ms no-op.
 *      - Changed: runs `scripts/sync-host.py --apply --no-install-packages --json`
 *        in the background and notifies if anything changed.
 *   3. Commands:
 *      /workflow-sync [status | check | apply | pull]
 *
 * Opt out of automatic reconciliation with `H2_WORKFLOW_DISABLE_AUTO_SYNC=1`.
 */

import { execFile } from "node:child_process";
import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { type ExtensionAPI, type ExtensionContext, getAgentDir } from "@earendil-works/pi-coding-agent";
import { quotaWarning } from "./lib/limits-client.ts";
import { quotaHeaders, shouldRefreshQuota, writeObservedQuota } from "./lib/quota-headers.ts";

const STATE_FILENAME = "h2-workflow-sync-state.json";
const LEGACY_STATE_FILENAMES = ["pi-workflow-sync-state.json"];
const HOST_LOCAL_FILENAME = "host-local.json";
const EXTERNAL_SKILLS_DIRNAME = "external-skills";
const SYNC_TIMEOUT_MS = 30_000;
const PULL_TIMEOUT_MS = 120_000;

interface ExternalSkillSpec {
	name?: string;
	repo?: string;
	ref?: string;
	subpath?: string;
}

interface ProfileSpec {
	skillDir?: string;
	externalSkills?: ExternalSkillSpec[];
}

interface HostConfig {
	schemaVersion?: number;
	catalog?: string;
	packages?: string[];
	env?: Record<string, string>;
	profiles?: Record<string, ProfileSpec>;
	cliHooks?: Record<string, { enabled?: boolean }>;
}

interface SyncState {
	schemaVersion?: number;
	fingerprint?: string;
	converged?: boolean;
	uninstalled?: boolean;
	repoDir?: string;
	syncedAt?: string;
	lastChanged?: string[];
	activeProfiles?: string[];
	missingPackages?: string[];
	missingExternalSkills?: string[];
	warnings?: string[];
}

export const AUTO_SYNC_RETRY_MS = 60 * 60 * 1000;

export function shouldAutoSync(prev: SyncState | null, currentFp: string, nowMs = Date.now()): boolean {
	if (prev?.uninstalled) return false;
	if (!prev || prev.fingerprint !== currentFp) return true;
	const converged =
		typeof prev.converged === "boolean"
			? prev.converged
			: !(prev.warnings && prev.warnings.length > 0) &&
				!(prev.missingPackages && prev.missingPackages.length > 0) &&
				!(prev.missingExternalSkills && prev.missingExternalSkills.length > 0);
	if (converged) return false;
	const syncedMs = prev.syncedAt ? Date.parse(prev.syncedAt) : Number.NaN;
	return !Number.isFinite(syncedMs) || nowMs < syncedMs || nowMs - syncedMs >= AUTO_SYNC_RETRY_MS;
}

interface SyncResult {
	fingerprint: string;
	mode: "apply" | "check";
	repoDir: string;
	changed: string[];
	unchanged: string[];
	skipped: string[];
	activeProfiles?: string[];
	activeSkillPaths?: string[];
	missingPackages?: string[];
	warnings: string[];
	needsReload: boolean;
	needsNewShell: boolean;
	pull?: { ok: boolean; message: string };
}

function getPackageRoot(): string {
	const raw = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
	try {
		return fs.realpathSync(raw);
	} catch {
		return raw;
	}
}

function readTextOrEmpty(filePath: string): string {
	try {
		return fs.readFileSync(filePath, "utf-8");
	} catch {
		return "";
	}
}

export function loadHostConfig(pkgRoot: string): HostConfig {
	const raw = readTextOrEmpty(path.join(pkgRoot, "host-config.json"));
	if (!raw) return {};
	try {
		const parsed = JSON.parse(raw);
		return parsed && typeof parsed === "object" ? (parsed as HostConfig) : {};
	} catch {
		return {};
	}
}

/** Deterministic SHA-256 matching scripts/host_sync/reconciler.py:compute_fingerprint. */
export function computeFingerprint(pkgRoot: string): string {
	let resolved = pkgRoot;
	try {
		resolved = fs.realpathSync(pkgRoot);
	} catch {
		// keep pkgRoot
	}
	const cfgRaw = readTextOrEmpty(path.join(resolved, "host-config.json"));
	let catalogRel = "catalog.json";
	if (cfgRaw) {
		try {
			const parsed = JSON.parse(cfgRaw) as HostConfig;
			if (typeof parsed?.catalog === "string" && parsed.catalog) {
				catalogRel = parsed.catalog;
			}
		} catch {
			// keep default
		}
	}
	const catalogRaw = readTextOrEmpty(path.join(resolved, catalogRel));
	const payload = `v3\n${resolved}\n---host-config---\n${cfgRaw}\n---catalog---\n${catalogRaw}`;
	return crypto.createHash("sha256").update(payload, "utf-8").digest("hex");
}

function readSyncState(agentDir: string): SyncState | null {
	for (const name of [STATE_FILENAME, ...LEGACY_STATE_FILENAMES]) {
		const raw = readTextOrEmpty(path.join(agentDir, name));
		if (!raw) continue;
		try {
			const parsed = JSON.parse(raw);
			if (parsed && typeof parsed === "object") return parsed as SyncState;
		} catch {
			// try next candidate
		}
	}
	return null;
}

export function readHostProfiles(agentDir: string): string[] {
	const raw = readTextOrEmpty(path.join(agentDir, HOST_LOCAL_FILENAME));
	if (!raw) return [];
	try {
		const parsed = JSON.parse(raw) as { profiles?: unknown };
		if (!Array.isArray(parsed?.profiles)) return [];
		const out: string[] = [];
		for (const item of parsed.profiles) {
			if (typeof item !== "string") continue;
			const name = item.trim().toLowerCase();
			if (name && name !== "common" && !out.includes(name)) out.push(name);
		}
		return out;
	} catch {
		return [];
	}
}

function isExistingDir(p: string): boolean {
	try {
		return fs.statSync(p).isDirectory();
	} catch {
		return false;
	}
}

function findRepoHarnessSkills(cwd: string): string[] | null {
	let current = path.resolve(cwd);
	while (true) {
		const candidate = path.join(current, "agent-harness.json");
		if (fs.existsSync(candidate)) {
			try {
				const parsed = JSON.parse(fs.readFileSync(candidate, "utf-8")) as { skills?: unknown };
				if (Array.isArray(parsed?.skills)) {
					return parsed.skills
						.filter((s): s is string => typeof s === "string" && /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(s.trim()))
						.map((s) => s.trim());
				}
				return [];
			} catch {
				return null;
			}
		}
		const parent = path.dirname(current);
		if (parent === current) return null;
		current = parent;
	}
}

export function resolveProfileSkillPaths(pkgRoot: string, agentDir: string, cwd = process.cwd()): string[] {
	const cfg = loadHostConfig(pkgRoot);
	const profilesCfg = cfg.profiles;
	if (!profilesCfg || typeof profilesCfg !== "object") return [];
	const active = readHostProfiles(agentDir);
	const repoSkills = process.env.H2_WORKFLOW_WORK_SKILLS === "all" ? null : findRepoHarnessSkills(cwd);
	const paths: string[] = [];
	for (const prof of active) {
		const spec = profilesCfg[prof];
		if (!spec || typeof spec !== "object") continue;
		if (typeof spec.skillDir === "string" && spec.skillDir) {
			const candidate = path.resolve(pkgRoot, spec.skillDir);
			if (isExistingDir(candidate)) {
				if (prof === "work" && repoSkills !== null) {
					for (const name of repoSkills) {
						const skillDir = path.join(candidate, name);
						if (isExistingDir(skillDir)) paths.push(skillDir);
					}
				} else {
					paths.push(candidate);
				}
			}
		}
		if (Array.isArray(spec.externalSkills)) {
			for (const ext of spec.externalSkills) {
				if (!ext || typeof ext.name !== "string" || !/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(ext.name)) continue;
				const extRoot = path.resolve(agentDir, EXTERNAL_SKILLS_DIRNAME, ext.name);
				if (!isExistingDir(extRoot)) continue;
				const sub = typeof ext.subpath === "string" && ext.subpath ? ext.subpath : ".";
				const candidate = path.resolve(extRoot, sub);
				if (!isExistingDir(candidate)) continue;
				try {
					const realRoot = fs.realpathSync(extRoot);
					const realCand = fs.realpathSync(candidate);
					if (realCand === realRoot || realCand.startsWith(`${realRoot}${path.sep}`)) {
						paths.push(realCand);
					}
				} catch {
					// ignore unreadable or broken paths
				}
			}
		}
	}
	return paths;
}

function hydrateEnvDefaults(cfg: HostConfig): string[] {
	const applied: string[] = [];
	const envMap = cfg.env;
	if (!envMap || typeof envMap !== "object") return applied;
	for (const [key, val] of Object.entries(envMap)) {
		if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) continue;
		if (typeof val !== "string" || !val || val.includes("\n") || val.includes("\r")) continue;
		if (!process.env[key]) {
			process.env[key] = val;
			applied.push(`${key}=${val}`);
		}
	}
	return applied;
}

function runSyncScript(
	pkgRoot: string,
	extraArgs: string[],
	timeoutMs: number,
): Promise<{ ok: boolean; result?: SyncResult; error?: string }> {
	const scriptPath = path.join(pkgRoot, "scripts", "sync-host.py");
	if (!fs.existsSync(scriptPath)) {
		return Promise.resolve({ ok: false, error: `sync-host.py not found at ${scriptPath}` });
	}
	return new Promise((resolve) => {
		execFile(
			"python3",
			[scriptPath, "--repo-dir", pkgRoot, "--json", ...extraArgs],
			{ timeout: timeoutMs, maxBuffer: 2 * 1024 * 1024 },
			(err, stdout, stderr) => {
				if (err) {
					const detail = (stderr || stdout || err.message).trim();
					resolve({ ok: false, error: detail.slice(0, 300) });
					return;
				}
				try {
					const parsed = JSON.parse(stdout) as SyncResult;
					resolve({ ok: true, result: parsed });
				} catch (parseErr) {
					resolve({
						ok: false,
						error: `invalid JSON from sync-host.py: ${parseErr instanceof Error ? parseErr.message : String(parseErr)}`,
					});
				}
			},
		);
	});
}

function formatSyncSummary(res: SyncResult, prefix: string): string {
	const parts: string[] = [];
	if (res.pull) {
		parts.push(`pull: ${res.pull.ok ? res.pull.message.split("\n")[0] : `WARN (${res.pull.message})`}`);
	}
	if (res.changed.length > 0) {
		const verb = res.mode === "check" ? "pending" : "updated";
		parts.push(`${verb}: ${res.changed.join(", ")}`);
	} else {
		parts.push("already in sync");
	}
	if (res.missingPackages && res.missingPackages.length > 0) {
		parts.push(`missing packages: ${res.missingPackages.join(", ")} (run /workflow-sync apply or pi install)`);
	}
	if (res.warnings.length > 0) {
		parts.push(`warnings: ${res.warnings.join("; ")}`);
	}
	if (res.mode === "apply" && res.needsReload) {
		parts.push("run /reload or restart Pi");
	}
	return `${prefix} ${parts.join(" | ")}`;
}

export default function (pi: ExtensionAPI) {
	const pkgRoot = getPackageRoot();
	const disabled = process.env.H2_WORKFLOW_DISABLE_AUTO_SYNC === "1";

	// Hydrate unset env defaults synchronously before providers/subprocesses read process.env
	let hydratedEnv: string[] = [];
	if (!disabled) {
		hydratedEnv = hydrateEnvDefaults(loadHostConfig(pkgRoot));
	}

	let autoSyncRunning = false;
	let quotaRefreshRunning = false;

	pi.on("after_provider_response", async (event, ctx) => {
		try {
			const reading = quotaHeaders(ctx.model?.provider ?? "", event.headers);
			if (reading) writeObservedQuota(path.resolve(getAgentDir()), reading);
		} catch { /* best effort */ }
	});

	pi.on("agent_settled", async () => {
		let computedAt: unknown;
		try { computedAt = JSON.parse(readTextOrEmpty(path.join(getAgentDir(), "state", "quota-snapshot.json"))).computedAt; } catch { /* refresh missing or invalid snapshot */ }
		if (!shouldRefreshQuota(computedAt, Date.now(), quotaRefreshRunning, !!process.env.PI_LANGFUSE_AGENT_NAME, process.env.H2_WORKFLOW_DISABLE_QUOTA === "1")) return;
		quotaRefreshRunning = true;
		execFile("python3", [path.join(pkgRoot, "scripts", "quota.py"), "snapshot", "--refresh", "--json"], { timeout: 30_000, maxBuffer: 2 * 1024 * 1024 }, () => { quotaRefreshRunning = false; });
	});

	async function maybeAutoSync(ctx: ExtensionContext): Promise<void> {
		if (disabled || autoSyncRunning) return;
		// Skip inside child subagent processes so parallel subagents don't race on startup
		if (process.env.PI_LANGFUSE_AGENT_NAME) return;

		const agentDir = path.resolve(getAgentDir());
		const currentFp = computeFingerprint(pkgRoot);
		const prev = readSyncState(agentDir);
		if (!shouldAutoSync(prev, currentFp)) return;

		autoSyncRunning = true;
		try {
			const out = await runSyncScript(
				pkgRoot,
				["--apply", "--no-install-packages"],
				SYNC_TIMEOUT_MS,
			);
			if (!out.ok || !out.result) {
				ctx.ui.notify(`[h2-workflow] Auto-sync failed: ${out.error ?? "unknown error"}`, "warning");
				return;
			}
			const res = out.result;
			const hasMissing = (res.missingPackages?.length ?? 0) > 0;
			if (res.changed.length > 0 || res.warnings.length > 0 || hasMissing) {
				ctx.ui.notify(
					formatSyncSummary(res, "[h2-workflow] Auto-synced host setup:"),
					res.warnings.length > 0 || hasMissing ? "warning" : "info",
				);
			}
		} finally {
			autoSyncRunning = false;
		}
	}

	pi.on("resources_discover", async (event) => {
		const agentDir = path.resolve(getAgentDir());
		const cwd = typeof event?.cwd === "string" && event.cwd ? event.cwd : process.cwd();
		const skillPaths = resolveProfileSkillPaths(pkgRoot, agentDir, cwd);
		return skillPaths.length > 0 ? { skillPaths } : {};
	});

	pi.on("session_start", async (event, ctx) => {
		if (event.reason === "startup" || event.reason === "reload") {
			void maybeAutoSync(ctx).catch(() => {});
			if (process.env.H2_WORKFLOW_DISABLE_QUOTA !== "1" && !process.env.PI_LANGFUSE_AGENT_NAME && !quotaRefreshRunning) {
				quotaRefreshRunning = true;
				// ctx goes stale once the session ends or reloads, which can happen before these callbacks run.
				const model = ctx.model;
				execFile("python3", [path.join(pkgRoot, "scripts", "quota.py"), "snapshot", "--refresh", "--json"], { timeout: 30_000, maxBuffer: 2 * 1024 * 1024 }, (error, stdout) => {
					quotaRefreshRunning = false;
					if (error || !model) return;
					const spec = `model:${model.provider}/${model.id}`;
					execFile("python3", [path.join(pkgRoot, "scripts", "limits.py"), "check", spec], { timeout: 15_000 }, (checkError, checkOutput) => {
						if (checkError) return;
						try {
							const group = JSON.parse(checkOutput)[spec]?.group;
							const entry = JSON.parse(stdout).groups?.[group];
							const message = entry && quotaWarning(group, entry);
							if (message) ctx.ui.notify(message, "warning");
						} catch { /* best effort */ }
					});
				});
			}
		}
	});

	pi.registerCommand("workflow-sync", {
		description: "Sync h2-workflow host setup (/workflow-sync [status|check|apply|pull|profile <spec>])",
		handler: async (args, ctx) => {
			const tokens = args.trim().split(/\s+/).filter(Boolean);
			const sub = (tokens[0] || "status").toLowerCase();

			switch (sub) {
				case "profile": {
					const spec = tokens.slice(1).join(",").trim();
					const agentDir = path.resolve(getAgentDir());
					if (!spec || spec === "status") {
						const active = readHostProfiles(agentDir);
						const label = active.length > 0 ? `common, ${active.join(", ")}` : "common";
						ctx.ui.notify(
							`[h2-workflow] Active skill profiles: ${label} (set with /workflow-sync profile work | private | work,private | off)`,
							"info",
						);
						return;
					}
					const out = await runSyncScript(pkgRoot, ["--apply", "--profile", spec], PULL_TIMEOUT_MS);
					if (!out.ok || !out.result) {
						ctx.ui.notify(`[h2-workflow] Profile update failed: ${out.error ?? "unknown error"}`, "error");
						return;
					}
					const res = out.result;
					const active = res.activeProfiles ?? [];
					const label = active.length > 0 ? `common, ${active.join(", ")}` : "common";
					ctx.ui.notify(
						`${formatSyncSummary(res, `[h2-workflow] Profiles (${label}):`)}`,
						res.warnings.length > 0 ? "warning" : "info",
					);
					return;
				}
				case "check": {
					const out = await runSyncScript(pkgRoot, ["--check"], SYNC_TIMEOUT_MS);
					if (!out.ok || !out.result) {
						ctx.ui.notify(`[h2-workflow] Check failed: ${out.error ?? "unknown error"}`, "error");
						return;
					}
					ctx.ui.notify(
						formatSyncSummary(out.result, "[h2-workflow] Check:"),
						out.result.changed.length > 0 ? "warning" : "info",
					);
					return;
				}
				case "apply": {
					const out = await runSyncScript(pkgRoot, ["--apply"], PULL_TIMEOUT_MS);
					if (!out.ok || !out.result) {
						ctx.ui.notify(`[h2-workflow] Apply failed: ${out.error ?? "unknown error"}`, "error");
						return;
					}
					hydrateEnvDefaults(loadHostConfig(pkgRoot));
					ctx.ui.notify(
						formatSyncSummary(out.result, "[h2-workflow] Apply:"),
						out.result.warnings.length > 0 ? "warning" : "info",
					);
					return;
				}
				case "pull": {
					const out = await runSyncScript(pkgRoot, ["--pull", "--apply"], PULL_TIMEOUT_MS);
					if (!out.ok || !out.result) {
						ctx.ui.notify(`[h2-workflow] Pull+sync failed: ${out.error ?? "unknown error"}`, "error");
						return;
					}
					hydrateEnvDefaults(loadHostConfig(pkgRoot));
					const res = out.result;
					const msg = formatSyncSummary(res, "[h2-workflow] Pull+sync:");
					ctx.ui.notify(
						res.pull?.ok && !res.needsReload ? `${msg} | run /reload if code changed` : msg,
						res.warnings.length > 0 || res.pull?.ok === false ? "warning" : "info",
					);
					return;
				}
				default: {
					const agentDir = path.resolve(getAgentDir());
					const currentFp = computeFingerprint(pkgRoot);
					const prev = readSyncState(agentDir);
					const inSync = prev?.fingerprint === currentFp;
					const activeProfiles = readHostProfiles(agentDir);
					const profileLabel = activeProfiles.length > 0 ? `common,${activeProfiles.join(",")}` : "common";
					const parts = [
						`host-sync: ${disabled ? "DISABLED" : inSync ? "IN_SYNC" : "DRIFT"}`,
						`profiles: ${profileLabel}`,
						`fp: ${currentFp.slice(0, 10)}`,
						`lastSync: ${prev?.syncedAt ?? "never"}`,
					];
					if (hydratedEnv.length > 0) parts.push(`envApplied: ${hydratedEnv.join(",")}`);
					if (prev?.missingPackages && prev.missingPackages.length > 0) {
						parts.push(`missingPackages: ${prev.missingPackages.join(",")}`);
					}
					if (prev?.warnings && prev.warnings.length > 0) {
						parts.push(`warnings: ${prev.warnings.length}`);
					}
					ctx.ui.notify(
						parts.join(" | "),
						inSync && !(prev?.missingPackages?.length) && !(prev?.warnings?.length) ? "info" : "warning",
					);
				}
			}
		},
	});
}
