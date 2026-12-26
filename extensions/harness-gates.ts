/**
 * Harness Gates Extension for Pi
 *
 * Bridges a repo's `agent-harness.json` verify commands
 * into Pi's mechanical `agent_before_settle` lifecycle, plus quick shell-syntax checks
 * on `.sh` edits and `placeholder-guard.sh` on `.yaml`/`.yml` edits (when configured).
 *
 * Behavior:
 *   - Auto-activates in repos containing `agent-harness.json` (read from the merge-base
 *     via `hooks/hookcfg.py`, failing closed on symlink/corrupt/unreadable merge-base config).
 *   - Tracks whether `edit` or `write` modified files during the current run.
 *   - Runs `placeholder-guard.sh` right after YAML edits (before any commit can hide the diff).
 *   - Before settling after file edits, runs `verify` commands from `agent-harness.json`
 *     plus the bundled `hooks/semgrep-runner.sh`, `hooks/checkov-guard.sh`, and `hooks/secret-scan.sh`.
 *   - On failure, feeds error output back to the model and continues automatically
 *     (up to MAX_GATE_RETRIES per run to avoid infinite loops).
 *
 * Commands:
 *   /gates [status | on | off | run]
 */

import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { EditTracker } from "./lib/edit-tracker.ts";
import { type HarnessResolution, type RepoHarness, resolveRepoHarness } from "./lib/harness-gates.ts";
import { type CommandResult, runCommandArgv, runShellCommand } from "./lib/run-command.ts";
import { type GateResultEvent, WORKFLOW_EVENTS } from "./workflow-events.ts";

const MAX_GATE_RETRIES = 2;
const VERIFY_TIMEOUT_MS = 300_000;
const MAX_OUTPUT_CHARS = 5000;
const HOOKS_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "hooks");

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
	// Trusted verify list (from merge-base when available) determines whether bundled security scans are already covered.
	const trustedVerify = Array.isArray(harness.config.verify) ? harness.config.verify.filter(Boolean) : [];
	let commands = trustedVerify;
	// The merge-base list plus what the turn added (hookcfg.py verify-cmds), so a turn cannot drop the
	// commands it must pass by editing agent-harness.json. Same rule as the Stop hooks.
	const hookcfg = path.join(HOOKS_DIR, "hookcfg.py");
	if (fs.existsSync(hookcfg)) {
		const listed = await runCommandArgv("python3", [hookcfg, "verify-cmds", harness.rootDir], {
			cwd: harness.rootDir,
			timeoutMs: 20_000,
			signal,
			maxOutputChars: MAX_OUTPUT_CHARS,
			separateStdout: true,
		});
		if (!listed.ok) {
			return { ok: false, failedCmd: "hookcfg.py verify-cmds", exitCode: listed.exitCode, output: listed.output };
		}
		commands = (listed.stdout ?? "").split("\n").filter(Boolean);
	}
	for (const cmd of commands) {
		const res = await runCommand(cmd, harness.rootDir, signal);
		if (!res.ok) {
			return { ok: false, failedCmd: cmd, exitCode: res.exitCode, output: res.output };
		}
	}

	const alreadyRunsSemgrep = trustedVerify.some((cmd) => /\bsemgrep\b/.test(cmd));
	if (!alreadyRunsSemgrep && harness.config.semgrep && harness.config.semgrep.enabled !== false) {
		const bundledSemgrep = path.join(HOOKS_DIR, "semgrep-runner.sh");
		if (fs.existsSync(bundledSemgrep)) {
			const res = await runCommandArgv("bash", [bundledSemgrep], {
				cwd: harness.rootDir,
				timeoutMs: 90_000,
				signal,
				maxOutputChars: MAX_OUTPUT_CHARS,
			});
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
	const bundledCheckov = path.join(HOOKS_DIR, "checkov-guard.sh");
	if (fs.existsSync(bundledCheckov)) {
		const res = await runCommandArgv("bash", [bundledCheckov], {
			cwd: harness.rootDir,
			timeoutMs: 150_000,
			signal,
			maxOutputChars: MAX_OUTPUT_CHARS,
		});
		if (!res.ok) {
			return { ok: false, failedCmd: bundledCheckov, exitCode: res.exitCode, output: res.output };
		}
	}

	const alreadyScansSecrets = trustedVerify.some((cmd) => /\b(gitleaks|secret-scan\.sh)\b/.test(cmd));
	if (!alreadyScansSecrets) {
		const bundledSecretScan = path.join(HOOKS_DIR, "secret-scan.sh");
		if (fs.existsSync(bundledSecretScan)) {
			const res = await runCommandArgv("bash", [bundledSecretScan], {
				cwd: harness.rootDir,
				timeoutMs: 60_000,
				signal,
				maxOutputChars: MAX_OUTPUT_CHARS,
			});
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
	let pendingPlaceholderFailures = new Map<string, { exitCode: number; output: string; diffBase: string }>();
	let retriesThisRun = 0;

	const captureDiffBase = (dir: string): string => {
		try {
			const sha = execFileSync("git", ["-C", dir, "rev-parse", "--verify", "-q", "HEAD"], {
				encoding: "utf8",
				stdio: ["ignore", "pipe", "ignore"],
				timeout: 5000,
			}).trim();
			return sha || "__UNBORN__";
		} catch {
			return "__UNBORN__";
		}
	};

	const isEnabledFor = (res: HarnessResolution): boolean => {
		if (enabledOverride !== null) return enabledOverride;
		return res.status !== "none";
	};

	const updateStatus = (ctx: ExtensionContext) => {
		if (!ctx.hasUI) return;
		const res = resolveRepoHarness(ctx.cwd);
		if (!isEnabledFor(res) || res.status === "none") {
			ctx.ui.setStatus("harness-gates", undefined);
			return;
		}
		if (res.status === "error") {
			ctx.ui.setStatus("harness-gates", ctx.ui.theme.fg("error", "gates:ERR"));
			return;
		}
		const count = res.harness.config.verify?.length ?? 0;
		ctx.ui.setStatus("harness-gates", ctx.ui.theme.fg("dim", `gates:${count}`));
	};

	const resetRunState = () => {
		editedThisRun = false;
		editedShellFiles = new Set<string>();
		pendingPlaceholderFailures = new Map<string, { exitCode: number; output: string; diffBase: string }>();
		retriesThisRun = 0;
	};

	pi.on("session_start", (_event, ctx) => {
		resetRunState();
		updateStatus(ctx);
	});

	pi.on("agent_settled", () => {
		resetRunState();
	});

	const editTracker = new EditTracker();
	pi.on("tool_execution_start", (event) => {
		editTracker.start(event.toolCallId, event.toolName, event.args);
	});

	pi.on("tool_execution_end", async (event, ctx) => {
		const { edited, path: filePath } = editTracker.end(event.toolCallId, event.toolName, event.isError);
		if (!edited) return;

		editedThisRun = true;
		if (!filePath) return;
		const resolved = path.resolve(ctx.cwd, filePath);
		if (resolved.endsWith(".sh")) {
			editedShellFiles.add(resolved);
			return;
		}
		if (resolved.endsWith(".yaml") || resolved.endsWith(".yml")) {
			const res = resolveRepoHarness(ctx.cwd);
			if (!isEnabledFor(res) || res.status === "none") return;
			const placeholderConfigured =
				res.status === "ok" &&
				Boolean(res.harness.config.hooks?.placeholder && res.harness.config.hooks.placeholder.enabled !== false);
			if (res.status === "ok" && !placeholderConfigured) return;

			const bundledPlaceholderGuard = path.join(HOOKS_DIR, "placeholder-guard.sh");
			if (!fs.existsSync(bundledPlaceholderGuard) || !fs.existsSync(resolved)) return;
			const priorFailure = pendingPlaceholderFailures.get(resolved);
			const diffBase = priorFailure?.diffBase ?? captureDiffBase(path.dirname(resolved));
			const guard = await runCommandArgv("bash", [bundledPlaceholderGuard], {
				cwd: ctx.cwd,
				timeoutMs: 15_000,
				signal: ctx.signal,
				maxOutputChars: MAX_OUTPUT_CHARS,
				input: JSON.stringify({
					tool_input: { file_path: resolved },
					...(priorFailure ? { diff_base: diffBase } : {}),
				}),
			});
			if (!guard.ok) {
				pendingPlaceholderFailures.set(resolved, { exitCode: guard.exitCode, output: guard.output, diffBase });
				pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
					gate: "placeholder_guard",
					passed: false,
					exitCode: guard.exitCode,
					command: `placeholder-guard.sh ${path.basename(resolved)}`,
					detail: guard.output,
				} satisfies GateResultEvent);
			} else {
				pendingPlaceholderFailures.delete(resolved);
				if (placeholderConfigured) {
					pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
						gate: "placeholder_guard",
						passed: true,
						exitCode: 0,
						command: `placeholder-guard.sh ${path.basename(resolved)}`,
					} satisfies GateResultEvent);
				}
			}
		}
	});

	pi.on("agent_before_settle", async (event, ctx) => {
		if (event.outcome !== "completed" || !event.context.canContinue) return;
		if (!editedThisRun) return;

		const resolution = resolveRepoHarness(ctx.cwd);
		if (!isEnabledFor(resolution)) return;

		// Fast syntax check for any modified shell scripts
		for (const shFile of editedShellFiles) {
			if (!fs.existsSync(shFile)) continue;
			const syntax = await runCommandArgv("bash", ["-n", shFile], {
				cwd: ctx.cwd,
				timeoutMs: 15_000,
				signal: ctx.signal,
				maxOutputChars: MAX_OUTPUT_CHARS,
			});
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

		// Re-check pending YAML placeholder failures on disk against the pre-commit diffBase
		// (so fixing/deleting via bash clears them, while merely committing unfixed YAML cannot).
		if (pendingPlaceholderFailures.size > 0) {
			const bundledPlaceholderGuard = path.join(HOOKS_DIR, "placeholder-guard.sh");
			for (const [failedYaml, prior] of [...pendingPlaceholderFailures.entries()]) {
				if (!fs.existsSync(failedYaml)) {
					pendingPlaceholderFailures.delete(failedYaml);
					continue;
				}
				if (fs.existsSync(bundledPlaceholderGuard)) {
					const guard = await runCommandArgv("bash", [bundledPlaceholderGuard], {
						cwd: ctx.cwd,
						timeoutMs: 15_000,
						signal: ctx.signal,
						maxOutputChars: MAX_OUTPUT_CHARS,
						input: JSON.stringify({
							tool_input: { file_path: failedYaml },
							diff_base: prior.diffBase,
						}),
					});
					if (guard.ok) {
						pendingPlaceholderFailures.delete(failedYaml);
						pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
							gate: "placeholder_guard",
							passed: true,
							exitCode: 0,
							command: `placeholder-guard.sh ${path.basename(failedYaml)}`,
						} satisfies GateResultEvent);
					} else {
						pendingPlaceholderFailures.set(failedYaml, {
							exitCode: guard.exitCode,
							output: guard.output,
							diffBase: prior.diffBase,
						});
					}
				}
			}
		}

		// Block settling if any YAML edit still fails placeholder-guard.sh.
		if (pendingPlaceholderFailures.size > 0 && retriesThisRun < MAX_GATE_RETRIES) {
			const [failedYaml, failure] = pendingPlaceholderFailures.entries().next().value!;
			retriesThisRun += 1;
			return {
				entries: [
					...event.entries,
					{
						type: "custom_message",
						customType: "harness-gate-failed",
						content: [
							`[Harness Gate] Placeholder guard failed for ${failedYaml} (exit ${failure.exitCode}):`,
							"```",
							failure.output || "(no output)",
							"```",
							"Fix the placeholder-guard failure before finishing.",
						].join("\n"),
						display: true,
					},
				],
				continue: true,
			};
		}

		if (resolution.status === "none") return;
		if (retriesThisRun >= MAX_GATE_RETRIES) return;

		if (resolution.status === "error") {
			pi.events.emit(WORKFLOW_EVENTS.GATE_RESULT, {
				gate: "harness_verify",
				passed: false,
				exitCode: 2,
				command: "agent-harness.json",
				detail: resolution.reason,
			} satisfies GateResultEvent);
			retriesThisRun += 1;
			return {
				entries: [
					...event.entries,
					{
						type: "custom_message",
						customType: "harness-gate-failed",
						content: [
							"[Harness Gate] Failed to load agent-harness.json:",
							resolution.reason,
							"Fix the harness configuration error before finishing.",
						].join("\n"),
						display: true,
					},
				],
				continue: true,
			};
		}

		const harness = resolution.harness;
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
			pendingPlaceholderFailures.clear();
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
			const resolution = resolveRepoHarness(ctx.cwd);

			if (sub === "on") {
				enabledOverride = true;
				updateStatus(ctx);
				ctx.ui.notify("Harness gates: ON", "info");
				return;
			}
			if (sub === "off") {
				enabledOverride = false;
				updateStatus(ctx);
				ctx.ui.notify("Harness gates: OFF", "info",
				);
				return;
			}
			if (sub === "run") {
				if (resolution.status === "none") {
					ctx.ui.notify("No agent-harness.json found in this directory tree.", "warning");
					return;
				}
				if (resolution.status === "error") {
					ctx.ui.notify(`Harness config error: ${resolution.reason}`, "error");
					return;
				}
				const harness = resolution.harness;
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

			const enabled = isEnabledFor(resolution);
			const configInfo =
				resolution.status === "ok"
					? resolution.harness.configPath
					: resolution.status === "error"
						? `ERROR: ${resolution.reason}`
						: "none";
			const verifyList = resolution.status === "ok" ? resolution.harness.config.verify?.join(", ") || "none" : "none";
			ctx.ui.notify(
				`Harness gates: ${enabled ? "ON" : "OFF"} | config: ${configInfo} | verify: ${verifyList}`,
				"info",
			);
		},
	});
}
