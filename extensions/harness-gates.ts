/**
 * Harness Gates Extension for Pi
 *
 * Bridges a repo's `agent-harness.json` verify commands
 * into Pi's mechanical `agent_before_settle` lifecycle, plus quick shell-syntax checks
 * on `.sh` edits.
 *
 * Behavior:
 *   - Auto-activates in repos containing `agent-harness.json` (zero friction in other repos).
 *   - Tracks whether `edit` or `write` modified files during the current run.
 *   - Before settling after file edits, runs `verify` commands from `agent-harness.json`
 *     plus the bundled `hooks/semgrep-runner.sh` and `hooks/secret-scan.sh`.
 *   - On failure, feeds error output back to the model and continues automatically
 *     (up to MAX_GATE_RETRIES per run to avoid infinite loops).
 *
 * Commands:
 *   /gates [status | on | off | run]
 */

import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { EditTracker } from "./lib/edit-tracker.ts";
import { type CommandResult, runShellCommand } from "./lib/run-command.ts";
import { type GateResultEvent, WORKFLOW_EVENTS } from "./workflow-events.ts";

const MAX_GATE_RETRIES = 2;
const VERIFY_TIMEOUT_MS = 300_000;
const MAX_OUTPUT_CHARS = 5000;

interface AgentHarnessConfig {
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
	verify?: string[];
}

interface RepoHarness {
	rootDir: string;
	configPath: string;
	config: AgentHarnessConfig;
}

function findRepoHarness(cwd: string): RepoHarness | null {
	let current = path.resolve(cwd);
	while (true) {
		const candidate = path.join(current, "agent-harness.json");
		if (fs.existsSync(candidate)) {
			try {
				const parsed = JSON.parse(fs.readFileSync(candidate, "utf-8")) as AgentHarnessConfig;
				return { rootDir: current, configPath: candidate, config: parsed };
			} catch {
				return null;
			}
		}
		const parent = path.dirname(current);
		if (parent === current) return null;
		current = parent;
	}
}

function runCommand(
	cmd: string,
	cwd: string,
	signal?: AbortSignal,
	timeoutMs = VERIFY_TIMEOUT_MS,
): Promise<CommandResult> {
	return runShellCommand(cmd, { cwd, timeoutMs, signal, maxOutputChars: MAX_OUTPUT_CHARS });
}

async function runVerifySuite(
	harness: RepoHarness,
	signal?: AbortSignal,
): Promise<{ ok: boolean; failedCmd?: string; exitCode?: number; output?: string; warnings?: string[] }> {
	const warnings: string[] = [];
	let commands = Array.isArray(harness.config.verify) ? harness.config.verify.filter(Boolean) : [];
	// The merge-base list plus what the turn added (hookcfg.py verify-cmds), so a turn cannot drop the
	// commands it must pass by editing agent-harness.json. Same rule as the Stop hooks.
	const hookcfg = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "hooks", "hookcfg.py");
	if (fs.existsSync(hookcfg)) {
		const listed = await runCommand(`python3 "${hookcfg}" verify-cmds "${harness.rootDir}"`, harness.rootDir, signal, 20_000);
		if (!listed.ok) {
			return { ok: false, failedCmd: "hookcfg.py verify-cmds", exitCode: listed.exitCode, output: listed.output };
		}
		commands = listed.output.split("\n").filter(Boolean);
	}
	for (const cmd of commands) {
		const res = await runCommand(cmd, harness.rootDir, signal);
		if (!res.ok) {
			return { ok: false, failedCmd: cmd, exitCode: res.exitCode, output: res.output };
		}
	}

	const alreadyRunsSemgrep = commands.some((cmd) => /\bsemgrep\b/.test(cmd));
	if (!alreadyRunsSemgrep && harness.config.semgrep && harness.config.semgrep.enabled !== false) {
		const bundledSemgrep = path.resolve(
			path.dirname(fileURLToPath(import.meta.url)),
			"..",
			"hooks",
			"semgrep-runner.sh",
		);
		if (fs.existsSync(bundledSemgrep)) {
			const res = await runCommand(`bash "${bundledSemgrep}"`, harness.rootDir, signal, 90_000);
			// Exit 1 is a semgrep tool failure (offline registry), not a finding: retrying the turn
			// cannot fix it. A time-out is said as such: the scan is not skipped, it is too slow.
			if (res.timedOut) {
				warnings.push("semgrep timed out after 90 s and was stopped: the changed files were NOT scanned");
			} else if (!res.ok && res.exitCode === 1) {
				warnings.push(`semgrep did not run: ${res.output.slice(0, 200)}`);
			} else if (!res.ok) {
				return { ok: false, failedCmd: bundledSemgrep, exitCode: res.exitCode, output: res.output };
			}
		}
	}

	// Always run it: the script skips itself unless hooks.checkov is configured, and reads the
	// merge-base copy of agent-harness.json, which a turn must not be able to weaken.
	{
		const bundledCheckov = path.resolve(
			path.dirname(fileURLToPath(import.meta.url)),
			"..",
			"hooks",
			"checkov-guard.sh",
		);
		if (fs.existsSync(bundledCheckov)) {
			const res = await runCommand(`bash "${bundledCheckov}"`, harness.rootDir, signal, 150_000);
			if (!res.ok) {
				return { ok: false, failedCmd: bundledCheckov, exitCode: res.exitCode, output: res.output };
			}
		}
	}

	const alreadyScansSecrets = commands.some((cmd) => /\b(gitleaks|secret-scan\.sh)\b/.test(cmd));
	if (!alreadyScansSecrets) {
		const bundledSecretScan = path.resolve(
			path.dirname(fileURLToPath(import.meta.url)),
			"..",
			"hooks",
			"secret-scan.sh",
		);
		if (fs.existsSync(bundledSecretScan)) {
			const res = await runCommand(`bash "${bundledSecretScan}"`, harness.rootDir, signal, 60_000);
			if (!res.ok) {
				return { ok: false, failedCmd: bundledSecretScan, exitCode: res.exitCode, output: res.output };
			}
		}
	}

	return { ok: true, warnings };
}

export default function (pi: ExtensionAPI) {
	let enabledOverride: boolean | null =
		process.env.H2_WORKFLOW_DISABLE_GATES === "1" ? false : null;
	let editedThisRun = false;
	let editedShellFiles = new Set<string>();
	let retriesThisRun = 0;

	const isEnabledFor = (harness: RepoHarness | null): boolean => {
		if (enabledOverride !== null) return enabledOverride;
		return harness !== null;
	};

	const updateStatus = (ctx: ExtensionContext) => {
		if (!ctx.hasUI) return;
		const harness = findRepoHarness(ctx.cwd);
		if (!isEnabledFor(harness) || !harness) {
			ctx.ui.setStatus("harness-gates", undefined);
			return;
		}
		const count = harness.config.verify?.length ?? 0;
		ctx.ui.setStatus(
			"harness-gates",
			ctx.ui.theme.fg("dim", `gates:${count}`),
		);
	};

	pi.on("session_start", (_event, ctx) => {
		editedThisRun = false;
		editedShellFiles = new Set<string>();
		retriesThisRun = 0;
		updateStatus(ctx);
	});

	pi.on("agent_settled", () => {
		editedThisRun = false;
		editedShellFiles = new Set<string>();
		retriesThisRun = 0;
	});

	const editTracker = new EditTracker();
	pi.on("tool_execution_start", (event) => {
		editTracker.start(event.toolCallId, event.toolName, event.args);
	});

	pi.on("tool_execution_end", async (event, ctx) => {
		const { edited, path: filePath } = editTracker.end(event.toolCallId, event.toolName, event.isError);
		if (!edited) return;

		editedThisRun = true;
		if (filePath && filePath.endsWith(".sh")) {
			const resolved = path.resolve(ctx.cwd, filePath);
			editedShellFiles.add(resolved);
		}
	});

	pi.on("agent_before_settle", async (event, ctx) => {
		if (event.outcome !== "completed" || !event.context.canContinue) return;
		if (!editedThisRun) return;

		const harness = findRepoHarness(ctx.cwd);
		if (!isEnabledFor(harness)) return;

		// Fast syntax check for any modified shell scripts
		for (const shFile of editedShellFiles) {
			if (!fs.existsSync(shFile)) continue;
			const syntax = await runCommand(`bash -n "${shFile}"`, ctx.cwd, ctx.signal, 15_000);
			if (!syntax.ok) {
				pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
					gate: "shell_syntax",
					passed: false,
					exitCode: syntax.exitCode,
					command: `bash -n ${path.basename(shFile)}`,
					detail: syntax.output,
				} satisfies GateResultEvent);
			} else {
				pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
					gate: "shell_syntax",
					passed: true,
					exitCode: 0,
					command: `bash -n ${path.basename(shFile)}`,
				} satisfies GateResultEvent);
			}
			if (!syntax.ok && retriesThisRun < MAX_GATE_RETRIES) {
				retriesThisRun += 1;
				return {
					entries: [
						...event.entries,
						{
							type: "custom_message",
							customType: "harness-gate-failed",
							content: [
								`[Harness Gate] Shell syntax check failed for ${shFile}:`,
								"```",
								syntax.output,
								"```",
								"Fix the shell syntax error before finishing.",
							].join("\n"),
							display: true,
						},
					],
					continue: true,
				};
			}
		}

		if (!harness) return;
		if (retriesThisRun >= MAX_GATE_RETRIES) return;

		if (ctx.hasUI) {
			ctx.ui.notify(
				`Running harness verify (${harness.config.project?.name ?? path.basename(harness.rootDir)})...`,
				"info",
			);
		}

		const result = await runVerifySuite(harness, ctx.signal);
		if (ctx.hasUI) for (const w of result.warnings ?? []) ctx.ui.notify(w, "warning");
		pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
			gate: "harness_verify",
			passed: result.ok,
			exitCode: result.ok ? 0 : result.exitCode,
			command: result.ok ? harness.config.verify?.join(" && ") : result.failedCmd,
			detail: result.ok ? undefined : result.output,
		} satisfies GateResultEvent);
		if (result.ok) {
			editedThisRun = false;
			editedShellFiles.clear();
			return;
		}

		retriesThisRun += 1;
		return {
			entries: [
				...event.entries,
				{
					type: "custom_message",
					customType: "harness-gate-failed",
					content: [
						`[Harness Gate ${retriesThisRun}/${MAX_GATE_RETRIES}] Verification failed (exit ${result.exitCode}):`,
						`Command: ${result.failedCmd}`,
						"```",
						result.output || "(no output)",
						"```",
						"Fix the failure and re-verify before completing.",
					].join("\n"),
					display: true,
				},
			],
			continue: true,
		};
	});

	pi.registerCommand("gates", {
		description: "Inspect, toggle, or run agent-harness.json verification gates (status|on|off|run)",
		handler: async (args, ctx) => {
			const sub = (args.trim().split(/\s+/)[0] || "status").toLowerCase();
			const harness = findRepoHarness(ctx.cwd);

			if (sub === "on") {
				enabledOverride = true;
				updateStatus(ctx);
				ctx.ui.notify("Harness gates: ON", "info");
				return;
			}
			if (sub === "off") {
				enabledOverride = false;
				updateStatus(ctx);
				ctx.ui.notify("Harness gates: OFF", "info");
				return;
			}
			if (sub === "run") {
				if (!harness) {
					ctx.ui.notify("No agent-harness.json found in this directory tree.", "warning");
					return;
				}
				ctx.ui.notify(`Running verify suite in ${harness.rootDir}...`, "info");
				const res = await runVerifySuite(harness);
				for (const w of res.warnings ?? []) ctx.ui.notify(w, "warning");
				pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
					gate: "harness_verify",
					passed: res.ok,
					exitCode: res.ok ? 0 : res.exitCode,
					command: res.ok ? harness.config.verify?.join(" && ") : res.failedCmd,
					detail: res.ok ? undefined : res.output,
				} satisfies GateResultEvent);
				if (res.ok) {
					ctx.ui.notify("All harness gates passed.", "info");
				} else {
					ctx.ui.notify(`Gate failed (${res.failedCmd}, exit ${res.exitCode}): ${(res.output ?? "").slice(0, 200)}`, "error");
				}
				return;
			}

			const enabled = isEnabledFor(harness);
			const verifyList = harness?.config.verify?.join(", ") || "none";
			ctx.ui.notify(
				`Harness gates: ${enabled ? "ON" : "OFF"} | config: ${harness ? harness.configPath : "none"} | verify: ${verifyList}`,
				"info",
			);
		},
	});
}
