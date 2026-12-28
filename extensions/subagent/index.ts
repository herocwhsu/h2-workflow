/**
 * Subagent Tool - Delegate tasks to specialized agents
 *
 * Spawns a separate `pi` process for each subagent invocation,
 * giving it an isolated context window.
 *
 * Supports three modes:
 *   - Single: { agent: "name", task: "..." }
 *   - Parallel: { tasks: [{ agent: "name", task: "..." }, ...] }
 *   - Chain: { chain: [{ agent: "name", task: "... {previous} ..." }, ...] }
 *
 * Uses JSON mode to capture structured output from subagents.
 */

import { execFile, execFileSync, spawn } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import type { AgentToolResult } from "@earendil-works/pi-agent-core";
import type { Message } from "@earendil-works/pi-ai";
import { StringEnum } from "@earendil-works/pi-ai";
import {
	CONFIG_DIR_NAME,
	DEFAULT_MAX_BYTES,
	DEFAULT_MAX_LINES,
	type ExtensionAPI,
	type ExtensionContext,
	getAgentDir,
	type JsonAgentSessionEvent,
	truncateHead,
	withFileMutationQueue,
} from "@earendil-works/pi-coding-agent";
import { Text } from "@earendil-works/pi-tui";
import { Type } from "typebox";
import { type AgentConfig, type AgentScope, discoverAgents } from "./agents.ts";
import {
	candidatesOf,
	type DispatchDefaults,
	limitedOut,
	noteSkips,
	resolveCandidateModel,
	resolveOneModel,
} from "./models.ts";
import {
	classifyExit,
	createUnstartedResult,
	getFinalOutput,
	getResultOutput,
	isFailedResult,
	madeToolCalls,
	type ProcessOutcome,
	type SingleResult,
	type SubagentDetails,
	substitutePrevious,
	truncateParallelOutput,
} from "./results.ts";
import { renderSubagentResult, resultLabel } from "./render.ts";
import { killProcessTree, OWN_PROCESS_GROUP, stopGroupOnExit } from "./process.ts";
import { isInside, isReadOnlyAgent, unsandboxedFallback } from "./sandbox.ts";
import { findAgentByName } from "../lib/agent-names.ts";
import { appendUsage, subagentUsage } from "../lib/usage-ledger.ts";
import { modelUnavailable, overloaded, transientFailure } from "../lib/child-failure.ts";
import { parseCheckDetails, parseRecordOutput, untilLabel } from "../lib/limits-client.ts";
import { HostAllocation, type SubagentCatalog } from "../lib/subagent-allocation.ts";
import {
	formatModelLabel,
	type ModelFamily,
	type ModelPick,
	modelFamily,
	pickModels,
	pickRetry,
} from "../lib/model-family.ts";

const MAX_PARALLEL_TASKS = 8;
const MAX_CONCURRENCY = 4;
const TRUNCATION_NOTICE_RESERVE = 256;


function truncateModelOutput(output: string): string {
	const initial = truncateHead(output);
	if (!initial.truncated) return output;

	const body = truncateHead(output, {
		maxLines: DEFAULT_MAX_LINES - 2,
		maxBytes: DEFAULT_MAX_BYTES - TRUNCATION_NOTICE_RESERVE,
	});
	const omittedBytes = initial.totalBytes - body.outputBytes;
	const notice = `[Output truncated: ${omittedBytes} bytes omitted. Full output preserved in tool details.]`;
	return body.content ? `${body.content}\n\n${notice}` : notice;
}

async function mapWithConcurrencyLimit<TIn, TOut>(
	items: TIn[],
	concurrency: number,
	fn: (item: TIn, index: number) => Promise<TOut>,
): Promise<TOut[]> {
	if (items.length === 0) return [];
	const limit = Math.max(1, Math.min(concurrency, items.length));
	const results: TOut[] = new Array(items.length);
	let nextIndex = 0;
	const workers = new Array(limit).fill(null).map(async () => {
		while (true) {
			const current = nextIndex++;
			if (current >= items.length) return;
			results[current] = await fn(items[current], current);
		}
	});
	await Promise.all(workers);
	return results;
}

async function writePromptToTempFile(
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

function getPiInvocation(args: string[]): { command: string; args: string[] } {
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
	return path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "scripts", "outside-agent.sh");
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

type OnUpdateCallback = (partial: AgentToolResult<SubagentDetails>) => void;

function subagentCatalog(): SubagentCatalog {
	try {
		const file = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "catalog.json");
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
function listModelsFresh(): Promise<string | undefined> {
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
	return path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "scripts", "limits.py");
}

interface LimitsRun {
	stdout?: string;
	/** Set when scripts/limits.py could not run. */
	error?: string;
}

/** Runs scripts/limits.py (the store shared with outside agents). */
function runLimits(args: string[], stdin = ""): Promise<LimitsRun> {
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

async function checkLimits(specs: string[], allocation?: HostAllocation): Promise<Record<string, string>> {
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

function hostModelsFile(): string {
	return path.join(getAgentDir(), "state", "host-models.json");
}

async function loadAllocation(registry: ExtensionContext["modelRegistry"]): Promise<HostAllocation> {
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


interface ResolvedAgent {
	agent?: AgentConfig;
	available: AgentConfig[];
	cwd: string;
}

function resolveAgent(defaultCwd: string, scope: AgentScope, name: string, cwd?: string): ResolvedAgent {
	const effectiveCwd = path.resolve(defaultCwd, cwd ?? ".");
	const discovery = discoverAgents(effectiveCwd, scope);
	return {
		agent: findAgentByName(discovery.agents, name),
		available: discovery.agents,
		cwd: effectiveCwd,
	};
}

/** Families other cross-family tasks in the same dispatch hold, and a way to record a re-pick. */
interface CrossFamilyPeers {
	others: () => ModelFamily[];
	update: (pick: ModelPick) => void;
}

/** Runs the agent; when the picked model turns out unusable on this host, retries the next candidate. */
async function runSingleAgent(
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
			? noteSkips(
					pickModels([{ candidates: candidatesOf(dispatchDefaults, agent) }], resolve, dispatchDefaults.model)[0],
					dispatchDefaults.allocation,
					agent,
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
		const next = pickRetry(candidatesOf(dispatchDefaults, agent), failed, resolve, current.family, avoid, notes);
		if (!next) return result;
		current = next;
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
			[{ candidates: candidatesOf(dispatchDefaults, agent) }],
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

const TaskItem = Type.Object({
	agent: Type.String({ description: "Name of the agent to invoke" }),
	task: Type.String({ description: "Task to delegate to the agent" }),
	cwd: Type.Optional(Type.String({ description: "Working directory for the agent process" })),
});

const ChainItem = Type.Object({
	agent: Type.String({ description: "Name of the agent to invoke" }),
	task: Type.String({ description: "Task with optional {previous} placeholder for prior output" }),
	cwd: Type.Optional(Type.String({ description: "Working directory for the agent process" })),
});

const AgentScopeSchema = StringEnum(["user", "project", "both"] as const, {
	description: 'Which agent directories to use. Default: "user". Use "both" to include project-local agents.',
	default: "user",
});

const SubagentParams = Type.Object({
	agent: Type.Optional(Type.String({ description: "Name of the agent to invoke (for single mode)" })),
	task: Type.Optional(Type.String({ description: "Task to delegate (for single mode)" })),
	tasks: Type.Optional(Type.Array(TaskItem, { description: "Array of {agent, task} for parallel execution" })),
	chain: Type.Optional(Type.Array(ChainItem, { description: "Array of {agent, task} for sequential execution" })),
	agentScope: Type.Optional(AgentScopeSchema),
	confirmProjectAgents: Type.Optional(
		Type.Boolean({ description: "Prompt before running project-local agents. Default: true.", default: true }),
	),
	cwd: Type.Optional(Type.String({ description: "Working directory for the agent process (single mode)" })),
});

export default function (pi: ExtensionAPI) {
	// Tool execute results cannot set runtime error state directly, so patch it through the result hook.
	pi.on("tool_result", (event) => {
		if (event.toolName !== "subagent") return;
		const details = event.details as SubagentDetails | undefined;
		if (details?.isError) return { isError: true };
	});

	pi.registerCommand("agents", {
		description: "List available h2-workflow subagent roles and their resolved models on this host",
		handler: async (_args, ctx) => {
			const { agents } = discoverAgents(ctx.cwd, "both");
			if (agents.length === 0) {
				ctx.ui.notify("No subagents found.", "warning");
				return;
			}
			const fallback = ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : "(session default)";
			const defaults: DispatchDefaults = {
				model: ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : undefined,
				allocation: await loadAllocation(ctx.modelRegistry),
			};
			const picks = pickModels(
				agents.map((agent) => ({ candidates: candidatesOf(defaults, agent), crossFamily: agent.crossFamily })),
				resolveOneModel(defaults),
				defaults.model,
			).map((p, i) => noteSkips(p, defaults.allocation, agents[i]));
			const lines = agents.map((agent, i) => {
				const pick = picks[i];
				const thinking = agent.thinking ? ` thinking:${agent.thinking}` : "";
				const cross = agent.crossFamily ? " cross-family" : "";
				return `- ${formatModelLabel(agent.name, pick, fallback)} (${agent.source}${cross}${thinking})`;
			});
			const usable = defaults.allocation?.usable() ?? [];
			const probed = defaults.allocation?.probedAt() ?? "not probed";
			const status = await runLimits(["status"]);
			const limits = status.error ? `unavailable (${status.error})` : status.stdout?.trim() || "none";
			ctx.ui.notify(
				`Subagents:\n${lines.join("\n")}\n\nHost models: ${usable.length} usable (probed ${probed}; ${hostModelsFile()})\nUsage limits: ${limits}`,
				"info",
			);
		},
	});

	pi.registerTool({
		name: "subagent",
		label: "Subagent",
		description: [
			"Delegate tasks to specialized subagents with isolated context.",
			"Modes: single (agent + task), parallel (tasks array), chain (sequential with {previous} placeholder).",
			`Default agent scope is "user" (bundled package agents + ${path.join(getAgentDir(), "agents")}).`,
			`To enable project-local agents in ${CONFIG_DIR_NAME}/agents, set agentScope: "both" (or "project").`,
		].join(" "),
		parameters: SubagentParams,

		async execute(_toolCallId, params, signal, onUpdate, ctx) {
			const agentScope = (params.agentScope ?? "user") as AgentScope;
			const dispatchDefaults: DispatchDefaults = {
				model: ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : undefined,
				thinkingLevel: ctx.thinkingLevel,
				resolveModel: (candidates) => resolveCandidateModel(candidates, ctx.modelRegistry),
				allocation: await loadAllocation(ctx.modelRegistry),
			};
			const discovery = discoverAgents(ctx.cwd, agentScope);
			const agents = discovery.agents;
			const confirmProjectAgents = params.confirmProjectAgents ?? true;

			const hasChain = (params.chain?.length ?? 0) > 0;
			const hasTasks = (params.tasks?.length ?? 0) > 0;
			const hasSingle = Boolean(params.agent && params.task);
			const modeCount = Number(hasChain) + Number(hasTasks) + Number(hasSingle);

			const makeDetails =
				(mode: "single" | "parallel" | "chain", forceError = false) =>
				(results: SingleResult[]): SubagentDetails => ({
					mode,
					results,
					isError: forceError || results.some(isFailedResult),
				});

			if (modeCount !== 1) {
				const available = agents.map((a) => `${a.name} (${a.source})`).join(", ") || "none";
				return {
					content: [
						{
							type: "text",
							text: `Invalid parameters. Provide exactly one mode.\nAvailable agents: ${available}`,
						},
					],
					details: makeDetails("single", true)([]),
				};
			}

			const resolvedChain = (params.chain ?? []).map((step) =>
				resolveAgent(ctx.cwd, agentScope, step.agent, step.cwd),
			);
			const resolvedTasks = (params.tasks ?? []).map((task) =>
				resolveAgent(ctx.cwd, agentScope, task.agent, task.cwd),
			);
			const resolvedSingle = params.agent ? resolveAgent(ctx.cwd, agentScope, params.agent, params.cwd) : undefined;

			if ((agentScope === "project" || agentScope === "both") && confirmProjectAgents && ctx.hasUI) {
				let selectedAgents: ResolvedAgent[] = [];
				if (hasChain) selectedAgents = resolvedChain;
				else if (hasTasks) selectedAgents = resolvedTasks;
				else if (resolvedSingle) selectedAgents = [resolvedSingle];
				const projectAgentsByPath = new Map<string, AgentConfig>();
				for (const resolved of selectedAgents) {
					if (resolved.agent?.source === "project") {
						projectAgentsByPath.set(resolved.agent.filePath, resolved.agent);
					}
				}

				const trustedProjectAgentsDir =
					ctx.isProjectTrusted() && discovery.projectAgentsDir
						? fs.realpathSync(discovery.projectAgentsDir)
						: undefined;
				const projectAgentsRequested = Array.from(projectAgentsByPath.values()).filter(
					(agent) =>
						!trustedProjectAgentsDir || fs.realpathSync(path.dirname(agent.filePath)) !== trustedProjectAgentsDir,
				);
				if (projectAgentsRequested.length > 0) {
					const sources = projectAgentsRequested.map((agent) => `- ${agent.name}: ${agent.filePath}`).join("\n");
					const ok = await ctx.ui.confirm(
						"Run project-local agents?",
						`Sources:\n${sources}\n\nProject agents are repo-controlled. Only continue for trusted repositories.`,
					);
					if (!ok) {
						return {
							content: [{ type: "text", text: "Canceled: project-local agents not approved." }],
							details: makeDetails(hasChain ? "chain" : hasTasks ? "parallel" : "single")([]),
						};
					}
				}
			}

			if (params.chain && params.chain.length > 0) {
				const results: SingleResult[] = [];
				let previousOutput = "";

				for (let i = 0; i < params.chain.length; i++) {
					const step = params.chain[i];
					const taskWithContext = substitutePrevious(step.task, previousOutput);

					// Create update callback that includes all previous results
					const chainUpdate: OnUpdateCallback | undefined = onUpdate
						? (partial) => {
								// Combine completed results with current streaming result
								const currentResult = partial.details?.results[0];
								if (currentResult) {
									const allResults = [...results, currentResult];
									onUpdate({
										content: partial.content,
										details: makeDetails("chain")(allResults),
									});
								}
							}
						: undefined;

					const result = await runSingleAgent(
						dispatchDefaults,
						resolvedChain[i],
						step.agent,
						taskWithContext,
						i + 1,
						signal,
						chainUpdate,
						makeDetails("chain"),
					);
					results.push(result);

					const isError = isFailedResult(result);
					if (isError) {
						const errorMsg = getResultOutput(result);
						return {
							content: [
								{
									type: "text",
									text: truncateModelOutput(`Chain stopped at step ${i + 1} (${step.agent}): ${errorMsg}`),
								},
							],
							details: makeDetails("chain")(results),
						};
					}
					previousOutput = getFinalOutput(result.messages);
				}
				return {
					content: [
						{
							type: "text",
							text: truncateModelOutput(getFinalOutput(results[results.length - 1].messages) || "(no output)"),
						},
					],
					details: makeDetails("chain")(results),
				};
			}

			if (params.tasks && params.tasks.length > 0) {
				if (params.tasks.length > MAX_PARALLEL_TASKS)
					return {
						content: [
							{
								type: "text",
								text: `Too many parallel tasks (${params.tasks.length}). Max is ${MAX_PARALLEL_TASKS}.`,
							},
						],
						details: makeDetails("parallel", true)([]),
					};

				// Track all results for streaming updates
				const allResults: SingleResult[] = new Array(params.tasks.length);

				const picks = pickModels(
					resolvedTasks.map((r) => ({ candidates: candidatesOf(dispatchDefaults, r.agent), crossFamily: r.agent?.crossFamily })),
					resolveOneModel(dispatchDefaults),
					dispatchDefaults.model,
				).map((p, i) => noteSkips(p, dispatchDefaults.allocation, resolvedTasks[i].agent));

				// Initialize placeholder results
				for (let i = 0; i < params.tasks.length; i++) {
					const placeholderAgent = resolvedTasks[i].agent;
					allResults[i] = {
						modelLabel: placeholderAgent
							? formatModelLabel(placeholderAgent.name, picks[i], dispatchDefaults.model)
							: undefined,
						agent: params.tasks[i].agent,
						agentSource: "unknown",
						task: params.tasks[i].task,
						status: "pending",
						exitCode: null,
						messages: [],
						stderr: "",
						usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, cost: 0, contextTokens: 0, turns: 0 },
					};
				}

				const emitParallelUpdate = () => {
					if (onUpdate) {
						const running = allResults.filter((result) => result.status === "running").length;
						const pending = allResults.filter((result) => result.status === "pending").length;
						const done = allResults.length - running - pending;
						onUpdate({
							content: [
								{
									type: "text",
									text: `Parallel: ${done}/${allResults.length} done, ${running} running, ${pending} pending...`,
								},
							],
							details: makeDetails("parallel")([...allResults]),
						});
					}
				};

				const results = await mapWithConcurrencyLimit(params.tasks, MAX_CONCURRENCY, async (t, index) => {
					const result = await runSingleAgent(
						dispatchDefaults,
						resolvedTasks[index],
						t.agent,
						t.task,
						undefined,
						signal,
						// Per-task update callback
						(partial) => {
							if (partial.details?.results[0]) {
								allResults[index] = partial.details.results[0];
								emitParallelUpdate();
							}
						},
						makeDetails("parallel"),
						picks[index],
						{
							others: () =>
								picks.filter((_, j) => j !== index && resolvedTasks[j].agent?.crossFamily).map((p) => p.family),
							update: (p) => {
								picks[index] = p;
							},
						},
					);
					allResults[index] = result;
					emitParallelUpdate();
					return result;
				});

				const successCount = results.filter((r) => !isFailedResult(r)).length;
				const summaries = results.map((r) => {
					const output = truncateParallelOutput(getResultOutput(r));
					const status =
						isFailedResult(r) && r.stopReason && r.stopReason !== "end"
							? `${r.status} (${r.stopReason})`
							: r.status;
					return `### [${resultLabel(r)}] ${status}\n\n${output}`;
				});
				return {
					content: [
						{
							type: "text",
							text: `Parallel: ${successCount}/${results.length} succeeded\n\n${summaries.join("\n\n---\n\n")}`,
						},
					],
					details: makeDetails("parallel")(results),
				};
			}

			if (params.agent && params.task && resolvedSingle) {
				const result = await runSingleAgent(
					dispatchDefaults,
					resolvedSingle,
					params.agent,
					params.task,
					undefined,
					signal,
					onUpdate,
					makeDetails("single"),
				);
				const isError = isFailedResult(result);
				if (isError) {
					const errorMsg = getResultOutput(result);
					return {
						content: [
							{
								type: "text",
								text: truncateModelOutput(`Agent ${result.stopReason || result.status}: ${errorMsg}`),
							},
						],
						details: makeDetails("single")([result]),
					};
				}
				return {
					content: [
						{
							type: "text",
							text: truncateModelOutput(
								`[${resultLabel(result)}]\n\n${getFinalOutput(result.messages) || "(no output)"}`,
							),
						},
					],
					details: makeDetails("single")([result]),
				};
			}

			const available = agents.map((a) => `${a.name} (${a.source})`).join(", ") || "none";
			return {
				content: [{ type: "text", text: `Invalid parameters. Available agents: ${available}` }],
				details: makeDetails("single", true)([]),
			};
		},

		renderCall(args, theme, _context) {
			const scope = (args.agentScope ?? "user") as AgentScope;
			if (args.chain && args.chain.length > 0) {
				let text =
					theme.fg("toolTitle", theme.bold("subagent ")) +
					theme.fg("accent", `chain (${args.chain.length} steps)`) +
					theme.fg("muted", ` [${scope}]`);
				for (let i = 0; i < Math.min(args.chain.length, 3); i++) {
					const step = args.chain[i];
					// Clean up {previous} placeholder for display
					const cleanTask = step.task.replace(/\{previous\}/g, "").trim();
					const preview = cleanTask.length > 40 ? `${cleanTask.slice(0, 40)}...` : cleanTask;
					text +=
						"\n  " +
						theme.fg("muted", `${i + 1}.`) +
						" " +
						theme.fg("accent", step.agent) +
						theme.fg("dim", ` ${preview}`);
				}
				if (args.chain.length > 3) text += `\n  ${theme.fg("muted", `... +${args.chain.length - 3} more`)}`;
				return new Text(text, 0, 0);
			}
			if (args.tasks && args.tasks.length > 0) {
				let text =
					theme.fg("toolTitle", theme.bold("subagent ")) +
					theme.fg("accent", `parallel (${args.tasks.length} tasks)`) +
					theme.fg("muted", ` [${scope}]`);
				for (const t of args.tasks.slice(0, 3)) {
					const preview = t.task.length > 40 ? `${t.task.slice(0, 40)}...` : t.task;
					text += `\n  ${theme.fg("accent", t.agent)}${theme.fg("dim", ` ${preview}`)}`;
				}
				if (args.tasks.length > 3) text += `\n  ${theme.fg("muted", `... +${args.tasks.length - 3} more`)}`;
				return new Text(text, 0, 0);
			}
			const agentName = args.agent || "...";
			const preview = args.task ? (args.task.length > 60 ? `${args.task.slice(0, 60)}...` : args.task) : "...";
			let text =
				theme.fg("toolTitle", theme.bold("subagent ")) +
				theme.fg("accent", agentName) +
				theme.fg("muted", ` [${scope}]`);
			text += `\n  ${theme.fg("dim", preview)}`;
			return new Text(text, 0, 0);
		},

		renderResult(result, { expanded }, theme, _context) {
			return renderSubagentResult(result, expanded, theme);
		},

	});
}
