/**
 * Subagent process execution, sandbox invocation, model retry loop, and limits bridge.
 */

import { execFile, execFileSync, spawn } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import type { AgentToolResult } from "@earendil-works/pi-agent-core";
import type { Message } from "@earendil-works/pi-ai";
import {
	type ExtensionContext,
	getAgentDir,
	type JsonAgentSessionEvent,
	withFileMutationQueue,
} from "@earendil-works/pi-coding-agent";
import { findAgentByName } from "../lib/agent-names.ts";
import { modelUnavailable, overloaded, transientFailure } from "../lib/child-failure.ts";
import { parseCheckDetails, parseRecordOutput, untilLabel } from "../lib/limits-client.ts";
import {
	formatModelLabel,
	type ModelFamily,
	type ModelPick,
	markSameAsSession,
	modelFamily,
	pickModels,
	pickRetry,
} from "../lib/model-family.ts";
import { HostAllocation, type SubagentCatalog } from "../lib/subagent-allocation.ts";
import { appendUsage, subagentUsage } from "../lib/usage-ledger.ts";
import { type AgentConfig, type AgentScope, discoverAgents } from "./agents.ts";
import {
	candidatesOf,
	type DispatchDefaults,
	limitedOut,
	noteSkips,
	resolveOneModel,
} from "./models.ts";
import { killProcessTree, OWN_PROCESS_GROUP, stopGroupOnExit } from "./process.ts";
import {
	classifyExit,
	createUnstartedResult,
	getFinalOutput,
	madeToolCalls,
	type ProcessOutcome,
	type SingleResult,
	type SubagentDetails,
} from "./results.ts";
import { isInside, isReadOnlyAgent, unsandboxedFallback } from "./sandbox.ts";

export type OnUpdateCallback = (partial: AgentToolResult<SubagentDetails>) => void;

export interface ResolvedAgent {
	agent?: AgentConfig;
	available: AgentConfig[];
	cwd: string;
}

/** Families other cross-family tasks in the same dispatch hold, and a way to record a re-pick. */
export interface CrossFamilyPeers {
	others: () => ModelFamily[];
	update: (pick: ModelPick) => void;
}

export interface LimitsRun {
	stdout?: string;
	/** Set when scripts/limits.py could not run. */
	error?: string;
}

function repoRoot(): string {
	const here = fileURLToPath(import.meta.url);
	try {
		return path.resolve(path.dirname(fs.realpathSync(here)), "..", "..");
	} catch {
		return path.resolve(path.dirname(here), "..", "..");
	}
}

export async function writePromptToTempFile(
	agentName: string,
	prompt: string,
	avoidInside: string[] = [],
): Promise<{ dir: string; filePath: string }> {
	let base = fs.realpathSync(os.tmpdir());
	// A TMPDIR inside a protected repo would make this write modify it before the sandbox starts.
	if (avoidInside.some((root) => isInside(base, root))) base = fs.realpathSync("/tmp");
	const tmpDir = await fs.promises.mkdtemp(path.join(base, "pi-subagent-"));
	const safeName = agentName.replace(/[^\w.-]+/g, "_");
	const filePath = path.join(tmpDir, `prompt-${safeName}.md`);
	await withFileMutationQueue(filePath, async () => {
		await fs.promises.writeFile(filePath, prompt, { encoding: "utf-8", mode: 0o600 });
	});
	return { dir: tmpDir, filePath };
}

export function getPiInvocation(args: string[]): { command: string; args: string[] } {
	const override = process.env.H2_SUBAGENT_PI_BIN?.trim();
	if (override) {
		return { command: override, args };
	}

	const currentScript = process.argv[1];
	// Bun-compiled binaries report their embedded entry as argv[1]: "/$bunfs/root/..." on
	// POSIX and "B:/~BUN/root/..." on Windows. fs.existsSync() resolves these inside Bun.
	const isBunVirtualScript =
		currentScript !== undefined &&
		(currentScript.startsWith("/$bunfs/root/") || /^[A-Za-z]:[\\/]~BUN[\\/]root[\\/]/.test(currentScript));
	if (currentScript && !isBunVirtualScript && fs.existsSync(currentScript)) {
		return { command: process.execPath, args: [currentScript, ...args] };
	}

	const execName = path.basename(process.execPath).toLowerCase();
	const isGenericRuntime = /^(node|bun)(\.exe)?$/.test(execName);
	if (!isGenericRuntime) {
		return { command: process.execPath, args };
	}

	return { command: "pi", args };
}

function outsideAgentScript(): string {
	const override = process.env.OUTSIDE_AGENT_SH?.trim();
	if (override) return override;
	return path.join(repoRoot(), "scripts", "outside-agent.sh");
}

function sandboxCommand(args: string[]): string {
	try {
		return execFileSync("bash", [outsideAgentScript(), "sandbox-profile", ...args], {
			encoding: "utf-8",
			stdio: ["ignore", "pipe", "pipe"],
			timeout: 30000,
		});
	} catch (error) {
		const e = error as { stderr?: string; message?: string };
		throw new Error((e.stderr || e.message || "sandbox profile failed").trim());
	}
}

/** SBPL profile that write-protects the outermost git repo containing `cwd`; throws if it cannot be built. */
export function readonlyRepoProfile(cwd: string): string {
	return sandboxCommand(["--cwd", cwd]);
}

/** Real paths of the repos that readonlyRepoProfile protects, innermost first. Paths are not trimmed. */
export function readonlyRepoRoots(cwd: string): string[] {
	return sandboxCommand(["--cwd", cwd, "--print-root"]).split("\n").filter((line) => line.length > 0);
}

export function subagentCatalog(): SubagentCatalog {
	try {
		const file = path.join(repoRoot(), "catalog.json");
		const c = JSON.parse(fs.readFileSync(file, "utf-8")) as {
			subagentTiers?: Record<string, string[]>;
			subagentProviderOrder?: string[];
			subagentTierPatterns?: Record<string, string[]>;
			subagentLowPriority?: string[];
		};
		return {
			tiers: c.subagentTiers ?? {},
			providerOrder: c.subagentProviderOrder ?? [],
			tierPatterns: c.subagentTierPatterns ?? {},
			lowPriority: c.subagentLowPriority ?? [],
		};
	} catch {
		return { tiers: {}, providerOrder: [] };
	}
}

/** What a freshly started child pi can use: its `--list-models`, not this session's registry. */
export function listModelsFresh(): Promise<string | undefined> {
	const inv = getPiInvocation(["--list-models"]);
	return new Promise((resolve) => {
		execFile(
			inv.command,
			inv.args,
			{ timeout: 60_000, maxBuffer: 1 << 20, env: { ...process.env, POLISH_DISABLE: "1" } },
			(error, stdout) => resolve(error ? undefined : stdout),
		);
	});
}

function limitsScript(): string {
	return path.join(repoRoot(), "scripts", "limits.py");
}

/** Runs scripts/limits.py (the store shared with outside agents). */
export function runLimits(args: string[], stdin = ""): Promise<LimitsRun> {
	return new Promise((resolve) => {
		const child = execFile(
			"python3",
			[limitsScript(), ...args],
			{ timeout: 15_000, maxBuffer: 1 << 20 },
			(error, stdout, stderr) => {
				if (error) resolve({ error: (String(stderr).trim().split("\n").pop() || error.message).slice(0, 160) });
				else resolve({ stdout });
			},
		);
		// python3 may exit before reading a large stdin; an EPIPE must not take Pi down.
		child.stdin?.on("error", () => {});
		child.stdin?.end(stdin);
	});
}

export async function checkLimits(specs: string[], allocation?: HostAllocation): Promise<Record<string, string>> {
	if (specs.length === 0) return {};
	const run = await runLimits(["check", ...specs.map((s) => `model:${s}`)]);
	// Never clear within a dispatch: an earlier record may have failed.
	const parsed = parseCheckDetails(run.stdout);
	if (allocation) {
		const err = run.error ?? parsed.error;
		if (err) allocation.limitsError = err;
		allocation.setQuota(parsed.quota);
	}
	return parsed.blocked;
}

export function hostModelsFile(): string {
	return path.join(getAgentDir(), "state", "host-models.json");
}

export async function loadAllocation(registry: ExtensionContext["modelRegistry"]): Promise<HostAllocation> {
	const allocation = await HostAllocation.load({
		file: hostModelsFile(),
		sessionInventory: registry.getAvailable().map((m) => `${m.provider}/${m.id}`),
		listModels: listModelsFresh,
		now: () => new Date().toISOString(),
		catalog: subagentCatalog(),
	});
	const session = registry.getAvailable().map((m) => `${m.provider}/${m.id}`);
	allocation.block(await checkLimits([...new Set([...allocation.usable(), ...session])], allocation));
	return allocation;
}

export function resolveAgent(defaultCwd: string, scope: AgentScope, name: string, cwd?: string): ResolvedAgent {
	const effectiveCwd = path.resolve(defaultCwd, cwd ?? ".");
	const discovery = discoverAgents(effectiveCwd, scope);
	return {
		agent: findAgentByName(discovery.agents, name),
		available: discovery.agents,
		cwd: effectiveCwd,
	};
}

/** Runs the agent; when the picked model turns out unusable on this host, retries the next candidate. */
export async function runSingleAgent(
	dispatchDefaults: DispatchDefaults,
	resolvedAgent: ResolvedAgent,
	agentName: string,
	task: string,
	step: number | undefined,
	signal: AbortSignal | undefined,
	onUpdate: OnUpdateCallback | undefined,
	makeDetails: (results: SingleResult[]) => SubagentDetails,
	pick?: ModelPick,
	peers?: CrossFamilyPeers,
): Promise<SingleResult> {
	const agent = resolvedAgent.agent;
	const resolve = resolveOneModel(dispatchDefaults);
	let current =
		pick ??
		(agent
			? markSameAsSession(
					noteSkips(
						pickModels(
							[{ candidates: candidatesOf(dispatchDefaults, agent), crossFamily: agent.crossFamily }],
							resolve,
							dispatchDefaults.model,
						)[0],
						dispatchDefaults.allocation,
						agent,
					),
					agent.crossFamily,
					dispatchDefaults.model,
				)
			: undefined);
	const allLimited = agent && current && !current.model ? limitedOut(dispatchDefaults, current) : undefined;
	if (agent && allLimited) {
		return createUnstartedResult(agentName, task, step, "failed", allLimited);
	}
	const failed: string[] = [];
	const notes: Record<string, string> = {};
	for (;;) {
		const result = await runSingleAgentOnce(
			dispatchDefaults,
			resolvedAgent,
			agentName,
			task,
			step,
			signal,
			onUpdate,
			makeDetails,
			current,
		);
		if (!agent || signal?.aborted || result.status !== "failed") return result;
		const ranOn = current?.model ?? dispatchDefaults.model;
		if (!ranOn) return result;
		// Parallel mode keeps showing the last update; while a retry is decided, show a copy that is still running.
		onUpdate?.({
			content: [{ type: "text", text: "(checking whether another model can retry...)" }],
			details: makeDetails([{ ...result, status: "running", errorMessage: undefined, stderr: "", terminationSignal: undefined }]),
		});
		// Not the assistant's text: a reply that mentions "unauthorized" is not an auth failure.
		const evidence = [result.errorMessage ?? "", result.stderr].join("\n");
		const outcome = { failed: true, madeToolCalls: madeToolCalls(result), evidence };
		const allocation = dispatchDefaults.allocation;
		// The provider's own error when the child reported one; otherwise stderr (the exit-code text says nothing).
		const limitText = result.providerError?.trim() || result.stderr;
		const recorded = await runLimits(["record", "--source", `model:${ranOn}`, "--by", agent.name], limitText);
		if (recorded.error && allocation) allocation.limitsError = recorded.error;
		const limit = parseRecordOutput(recorded.stdout);
		if (!current?.model) {
			// Ran on the session model: record it so later dispatches know, but there is nothing to retry.
			if (limit.limited && limit.until) {
				result.modelLabel = `${result.modelLabel ?? agent.name} [${ranOn} rate-limited until ${untilLabel(limit.until)}]`;
				if (allocation) {
					// The session model may not be in the probed list: block it here for later steps.
					allocation.block({ [ranOn]: limit.until });
					allocation.block(await checkLimits(allocation.usable(), allocation));
				}
			}
			return result;
		}
		const canRetry = !outcome.madeToolCalls || isReadOnlyAgent(agent.tools, agent.sandbox);
		if (limit.limited && limit.until) {
			const note = `rate-limited until ${untilLabel(limit.until)}`;
			if (!canRetry) {
				// It may have changed files: never re-run it, say why it stopped.
				result.modelLabel = `${result.modelLabel ?? agent.name} [${note}; partial work, not re-run]`;
				return result;
			}
			notes[current.model] = note;
			// The limit may cover a whole quota group: re-check every model this dispatch may use.
			if (allocation) allocation.block(await checkLimits(allocation.usable(), allocation));
		} else if (modelUnavailable(outcome)) {
			// Record it so later dispatches skip it, and re-probe what this host can run.
			await allocation?.markUnusable(current.model, evidence.trim(), {
				reprobe: /model "[^"]+" not found/i.test(evidence),
			});
		} else if (overloaded({ ...outcome, canRetry })) {
			notes[current.model] = "overloaded";
		} else if (transientFailure({ ...outcome, canRetry })) {
			notes[current.model] = /empty final output/i.test(evidence) ? "empty output" : "transient failure";
		} else {
			return result;
		}
		failed.push(current.model);
		const avoid = agent.crossFamily && peers ? peers.others() : [];
		const avoidSession = agent.crossFamily && dispatchDefaults.model ? modelFamily(dispatchDefaults.model) : undefined;
		const next = pickRetry(candidatesOf(dispatchDefaults, agent), failed, resolve, current.family, avoid, notes, avoidSession);
		if (!next) return result;
		current = peers ? next : markSameAsSession(next, agent.crossFamily, dispatchDefaults.model);
		peers?.update(next);
	}
}

async function runSingleAgentOnce(
	dispatchDefaults: DispatchDefaults,
	resolvedAgent: ResolvedAgent,
	agentName: string,
	task: string,
	step: number | undefined,
	signal: AbortSignal | undefined,
	onUpdate: OnUpdateCallback | undefined,
	makeDetails: (results: SingleResult[]) => SubagentDetails,
	pick?: ModelPick,
): Promise<SingleResult> {
	if (signal?.aborted) {
		return createUnstartedResult(agentName, task, step, "aborted", "Subagent was aborted before starting");
	}

	const effectiveCwd = resolvedAgent.cwd;
	const agent = resolvedAgent.agent;
	if (!agent) {
		const available = resolvedAgent.available.map((candidate) => `"${candidate.name}"`).join(", ") || "none";
		return createUnstartedResult(
			agentName,
			task,
			step,
			"failed",
			`Unknown agent: "${agentName}". Available agents: ${available}.`,
		);
	}

	const args: string[] = ["--mode", "json", "-p", "--no-session"];
	const modelPick =
		pick ??
		pickModels(
			[{ candidates: candidatesOf(dispatchDefaults, agent), crossFamily: agent.crossFamily }],
			resolveOneModel(dispatchDefaults),
			dispatchDefaults.model,
		)[0];
	const inheritsDispatchConfig = !modelPick.model;
	const model = modelPick.model ?? dispatchDefaults.model;
	if (model) args.push("--model", model);
	const thinking = agent.thinking ?? (inheritsDispatchConfig ? dispatchDefaults.thinkingLevel : undefined);
	if (thinking) {
		args.push("--thinking", thinking);
	}
	const sandboxed = agent.sandbox === "readonly-repo";
	const sandboxAvailable = process.platform === "darwin";
	if (sandboxed && !sandboxAvailable) {
		const fallback = unsandboxedFallback(agent.tools);
		if (fallback.noTools) args.push("--no-tools");
		else if (fallback.tools) args.push("--tools", fallback.tools.join(","));
	} else if (agent.tools && agent.tools.length > 0) {
		args.push("--tools", agent.tools.join(","));
	}

	let tmpPromptDir: string | null = null;
	let tmpPromptPath: string | null = null;
	const currentResult: SingleResult = {
		agent: agentName,
		agentSource: agent.source,
		task,
		status: "running",
		exitCode: null,
		messages: [],
		stderr: "",
		usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, cost: 0, contextTokens: 0, turns: 0 },
		model,
		modelLabel:
			formatModelLabel(agent.name, modelPick, dispatchDefaults.model) +
			(dispatchDefaults.allocation?.limitsError
				? ` [usage limits not checked: ${dispatchDefaults.allocation.limitsError}]`
				: ""),
		step,
	};

	const emitUpdate = () => {
		onUpdate?.({
			content: [{ type: "text", text: getFinalOutput(currentResult.messages) || "(running...)" }],
			details: makeDetails([currentResult]),
		});
	};

	try {
		let protectedRoots: string[] = [];
		if (sandboxed && sandboxAvailable) {
			try {
				protectedRoots = readonlyRepoRoots(effectiveCwd);
			} catch (error) {
				currentResult.status = "failed";
				currentResult.errorMessage = `Failed to spawn subagent: ${agent.name} needs a read-only sandbox: ${(error as Error).message}`;
				return currentResult;
			}
		}
		if (agent.systemPrompt.trim()) {
			const tmp = await writePromptToTempFile(agent.name, agent.systemPrompt, protectedRoots);
			tmpPromptDir = tmp.dir;
			tmpPromptPath = tmp.filePath;
			args.push("--append-system-prompt", tmpPromptPath);
		}

		if (signal?.aborted) {
			currentResult.status = "aborted";
			currentResult.errorMessage = "Subagent was aborted before starting";
			return currentResult;
		}

		args.push(`Task: ${task}`);
		emitUpdate();
		let wasAborted = false;
		const nonJsonLines: string[] = [];
		let nonJsonBytes = 0;
		let nonJsonTruncated = false;
		const NON_JSON_BYTE_CAP = 4096;
		const NON_JSON_LINE_CAP = 50;

		const outcome = await new Promise<ProcessOutcome>((resolve) => {
			let invocation = getPiInvocation(args);
			if (sandboxed && !sandboxAvailable) {
				currentResult.stderr += `warning: ${agent.name} is read-only but no OS sandbox exists on this platform; it runs without bash\n`;
			} else if (sandboxed) {
				try {
					invocation = {
						command: "sandbox-exec",
						args: ["-p", readonlyRepoProfile(effectiveCwd), invocation.command, ...invocation.args],
					};
				} catch (error) {
					resolve({ code: null, signal: null, spawnError: new Error(`${agent.name} needs a read-only sandbox: ${(error as Error).message}`) });
					return;
				}
			}
			let settled = false;
			let exited = false;
			let closed = false;
			let killTimer: ReturnType<typeof setTimeout> | undefined;
			let buffer = "";

			const processLine = (line: string) => {
				if (!line.trim()) return;
				let event: JsonAgentSessionEvent;
				try {
					event = JSON.parse(line) as JsonAgentSessionEvent;
				} catch {
					const trimmed = line.trim();
					if (nonJsonLines.length >= NON_JSON_LINE_CAP || nonJsonBytes >= NON_JSON_BYTE_CAP) {
						nonJsonTruncated = true;
						return;
					}
					const remaining = NON_JSON_BYTE_CAP - nonJsonBytes;
					const piece = trimmed.length > remaining ? trimmed.slice(0, remaining) : trimmed;
					if (piece.length < trimmed.length) nonJsonTruncated = true;
					nonJsonLines.push(piece);
					nonJsonBytes += piece.length + 1;
					return;
				}
				if (event.type !== "message_end") return;
				const eventMessage = event.message;
				if (
					eventMessage.role !== "user" &&
					eventMessage.role !== "assistant" &&
					eventMessage.role !== "toolResult"
				) {
					return;
				}
				const message = eventMessage as Message;
				currentResult.messages.push(message);
				if (message.role === "assistant") {
					currentResult.usage.turns++;
					currentResult.usage.input += message.usage.input;
					currentResult.usage.output += message.usage.output;
					currentResult.usage.cacheRead += message.usage.cacheRead;
					currentResult.usage.cacheWrite += message.usage.cacheWrite;
					currentResult.usage.cost += message.usage.cost.total;
					currentResult.usage.contextTokens = message.usage.totalTokens;
					if (!currentResult.model) currentResult.model = message.model;
					currentResult.stopReason = message.stopReason;
					currentResult.errorMessage = message.errorMessage;
					currentResult.providerError = message.errorMessage;
				}
				emitUpdate();
			};

			let proc: ReturnType<typeof spawn>;
			let releaseGroup = () => {};
			const finish = (result: ProcessOutcome) => {
				if (settled) return;
				settled = true;
				closed = true;
				releaseGroup();
				if (killTimer) clearTimeout(killTimer);
				if (signal) signal.removeEventListener("abort", abortProcess);
				resolve(result);
			};
			const abortProcess = () => {
				if (closed) return;
				const childRunning = !exited && proc.exitCode === null && proc.signalCode === null;
				const signalled = killProcessTree(proc, "SIGTERM");
				if (childRunning && !signalled) return;
				wasAborted = true;
				// The child may be gone while something it started still holds stdout, so "close" never fires:
				// after the grace period, kill the group and stop waiting for the pipes.
				killTimer = setTimeout(
					() => {
						if (closed) return;
						killProcessTree(proc, "SIGKILL");
						proc.stdout?.destroy();
						proc.stderr?.destroy();
					},
					childRunning ? 5000 : 1000,
				);
			};

			try {
				proc = spawn(invocation.command, invocation.args, {
					cwd: effectiveCwd,
					shell: false,
					env: {
						...process.env,
						POLISH_DISABLE: "1",
						PI_LANGFUSE_AGENT_NAME: agent.name,
						PI_LANGFUSE_MODEL_FAMILY: modelFamily(model),
						PI_LANGFUSE_MODEL_FALLBACK: modelPick.fallback ? "1" : "0",
					},
					stdio: ["ignore", "pipe", "pipe"],
					detached: OWN_PROCESS_GROUP,
				});
				releaseGroup = stopGroupOnExit(proc);
			} catch (error) {
				finish({
					code: null,
					signal: null,
					spawnError: error instanceof Error ? error : new Error(String(error)),
				});
				return;
			}

			proc.stdout?.setEncoding("utf8");
			proc.stderr?.setEncoding("utf8");
			proc.stdout?.on("data", (data: string) => {
				// Split only the new text, so a long line arriving in many chunks is not rescanned per chunk.
				const lines = data.split("\n");
				lines[0] = buffer + lines[0];
				buffer = lines.pop() || "";
				for (const line of lines) processLine(line);
			});
			proc.stderr?.on("data", (data: string) => {
				currentResult.stderr += data;
			});
			proc.on("exit", () => {
				exited = true;
			});
			proc.on("close", (code, terminationSignal) => {
				if (buffer.trim()) processLine(buffer);
				finish({ code, signal: terminationSignal });
			});
			proc.on("error", (error) => {
				finish({ code: null, signal: null, spawnError: error });
			});

			if (signal) {
				if (signal.aborted) abortProcess();
				else signal.addEventListener("abort", abortProcess, { once: true });
			}
		});

		const ledgerEntry = subagentUsage(currentResult);
		if (ledgerEntry) appendUsage(ledgerEntry);
		currentResult.exitCode = outcome.code;
		currentResult.terminationSignal = outcome.signal ?? undefined;

		const final = classifyExit(currentResult, outcome, wasAborted, getFinalOutput(currentResult.messages));
		currentResult.status = final.status;
		currentResult.errorMessage = final.errorMessage;
		if (final.status === "failed" && nonJsonLines.length > 0) {
			const diag = `non-json stdout:\n${nonJsonLines.join("\n")}${nonJsonTruncated ? "\n...[truncated]" : ""}`;
			currentResult.stderr = currentResult.stderr ? `${currentResult.stderr.trimEnd()}\n${diag}\n` : `${diag}\n`;
		}
		return currentResult;
	} finally {
		if (tmpPromptPath) {
			try {
				fs.unlinkSync(tmpPromptPath);
			} catch {
				/* ignore */
			}
		}
		if (tmpPromptDir) {
			try {
				fs.rmdirSync(tmpPromptDir);
			} catch {
				/* ignore */
			}
		}
	}
}
