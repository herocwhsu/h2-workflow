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

import * as fs from "node:fs";
import * as path from "node:path";
import { StringEnum } from "@earendil-works/pi-ai";
import {
	CONFIG_DIR_NAME,
	DEFAULT_MAX_BYTES,
	DEFAULT_MAX_LINES,
	type ExtensionAPI,
	getAgentDir,
	truncateHead,
} from "@earendil-works/pi-coding-agent";
import { Text } from "@earendil-works/pi-tui";
import { Type } from "typebox";
import { antigravitySubagentSection, isAntigravityProvider } from "../lib/antigravity-bridge.ts";
import { formatModelLabel, modelFamily, pickModels } from "../lib/model-family.ts";
import { type AgentConfig, type AgentScope, discoverAgents } from "./agents.ts";
import {
	candidatesOf,
	type DispatchDefaults,
	noteSkips,
	resolveCandidateModel,
	resolveOneModel,
} from "./models.ts";
import { renderSubagentResult, resultLabel } from "./render.ts";
import {
	getFinalOutput,
	getResultOutput,
	isFailedResult,
	type SingleResult,
	type SubagentDetails,
	substitutePrevious,
	truncateParallelOutput,
} from "./results.ts";
import {
	hostModelsFile,
	loadAllocation,
	type OnUpdateCallback,
	readonlyRepoProfile,
	readonlyRepoRoots,
	type ResolvedAgent,
	resolveAgent,
	runLimits,
	runSingleAgent,
} from "./runner.ts";

export { readonlyRepoProfile, readonlyRepoRoots };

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
		Type.Boolean({
			description: "Deprecated compatibility flag; untrusted project-local agents always require project trust or interactive UI confirmation.",
			default: true,
		}),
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

	pi.on("before_agent_start", (event, ctx) => {
		if (!isAntigravityProvider(ctx.model?.provider)) return;
		if (!event.systemPromptOptions?.sections) return;
		let roles: string[] = [];
		try {
			roles = discoverAgents(ctx.cwd, "user").agents.map((a) => a.name);
		} catch {
			roles = [];
		}
		event.systemPromptOptions.sections["h2-subagent"] = antigravitySubagentSection(roles);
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

			if (agentScope === "project" || agentScope === "both") {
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

				const realpathSafe = (p: string): string | undefined => {
					try {
						return fs.realpathSync(p);
					} catch {
						return undefined;
					}
				};
				const trustedProjectAgentsDir =
					Boolean(ctx.isProjectTrusted?.()) && discovery.projectAgentsDir
						? realpathSafe(discovery.projectAgentsDir)
						: undefined;
				const projectAgentsRequested = Array.from(projectAgentsByPath.values()).filter((agent) => {
					const agentDirReal = realpathSafe(path.dirname(agent.filePath));
					return !trustedProjectAgentsDir || !agentDirReal || agentDirReal !== trustedProjectAgentsDir;
				});
				if (projectAgentsRequested.length > 0) {
					const sources = projectAgentsRequested.map((agent) => `- ${agent.name}: ${agent.filePath}`).join("\n");
					const mode = hasChain ? "chain" : hasTasks ? "parallel" : "single";
					if (!ctx.hasUI) {
						return {
							content: [
								{
									type: "text",
									text: `Refused: untrusted project-local agents cannot run without interactive UI confirmation:\n${sources}`,
								},
							],
							details: makeDetails(mode, true)([]),
						};
					}
					const ok = await ctx.ui.confirm(
						"Run project-local agents?",
						`Sources:\n${sources}\n\nProject agents are repo-controlled. Only continue for trusted repositories.`,
					);
					if (!ok) {
						return {
							content: [{ type: "text", text: "Canceled: project-local agents not approved." }],
							details: makeDetails(mode)([]),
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
						const stepLabels = results.map((r, idx) => `${idx + 1}. ${resultLabel(r)}`).join(" | ");
						return {
							content: [
								{
									type: "text",
									text: truncateModelOutput(
										`[chain: ${stepLabels}]\n\nChain stopped at step ${i + 1} (${step.agent}): ${errorMsg}`,
									),
								},
							],
							details: makeDetails("chain")(results),
						};
					}
					previousOutput = getFinalOutput(result.messages);
				}
				const stepLabels = results.map((r, idx) => `${idx + 1}. ${resultLabel(r)}`).join(" | ");
				return {
					content: [
						{
							type: "text",
							text: truncateModelOutput(
								`[chain: ${stepLabels}]\n\n${getFinalOutput(results[results.length - 1].messages) || "(no output)"}`,
							),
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
				const crossWarnings: string[] = [];
				const failedCross: string[] = [];
				const sessionDefaultCross: string[] = [];
				const unverifiedCross: string[] = [];
				const familyCounts = new Map<string, number>();
				for (let i = 0; i < results.length; i++) {
					if (!resolvedTasks[i].agent?.crossFamily) continue;
					if (isFailedResult(results[i])) {
						failedCross.push(results[i].agent);
						continue;
					}
					const finalPick = picks[i];
					if (!finalPick?.model) sessionDefaultCross.push(results[i].agent);
					const finalFam = finalPick?.model ? finalPick.family : modelFamily(dispatchDefaults.model);
					if (finalFam === "other") {
						unverifiedCross.push(results[i].agent);
					} else {
						familyCounts.set(finalFam, (familyCounts.get(finalFam) ?? 0) + 1);
					}
				}
				if (failedCross.length > 0) {
					crossWarnings.push(`cross-family member failed (${failedCross.join(", ")})`);
				}
				const dupFamilies = Array.from(familyCounts.entries())
					.filter(([, count]) => count >= 2)
					.map(([fam]) => fam);
				if (dupFamilies.length > 0) {
					crossWarnings.push(`cross-family degraded: same model family (${dupFamilies.join(", ")})`);
				}
				if (unverifiedCross.length > 0) {
					crossWarnings.push(`cross-family diversity unverified (${unverifiedCross.join(", ")})`);
				}
				if (sessionDefaultCross.length > 0) {
					crossWarnings.push(`cross-family task on session default (${sessionDefaultCross.join(", ")})`);
				}
				const summaries = results.map((r) => {
					const output = truncateParallelOutput(getResultOutput(r));
					const status =
						isFailedResult(r) && r.stopReason && r.stopReason !== "end"
							? `${r.status} (${r.stopReason})`
							: r.status;
					return `### [${resultLabel(r)}] ${status}\n\n${output}`;
				});
				const header =
					crossWarnings.length > 0
						? `Parallel: ${successCount}/${results.length} succeeded\nWARNING: ${crossWarnings.join("; ")}`
						: `Parallel: ${successCount}/${results.length} succeeded`;
				return {
					content: [
						{
							type: "text",
							text: `${header}\n\n${summaries.join("\n\n---\n\n")}`,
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
