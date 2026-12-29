/** Pure builders for Langfuse trace, observation, and score event payloads. */

import { randomUUID } from "node:crypto";
import * as path from "node:path";
import { type ApiMode, subagentModelMeta } from "./langfuse.ts";
import type { OtlpTraceContext } from "./langfuse-otlp.ts";
import { type CaptureMode, formatPayload, formatStatusMessage, redactClip } from "./langfuse-redact.ts";

export interface WorkMeta {
	workId?: string;
	workSource?: string;
	phase: string;
}

export interface ActiveRun {
	traceId: string;
	incomingParentSpanId?: string;
	parentObservationId?: string;
	isChildSubagent: boolean;
	subagentSpanId?: string;
	cwd: string;
	sessionId: string;
	traceContext: OtlpTraceContext;
	startedAt: string;
	turnStartedAt?: string;
	skillName: string;
	taskType: string;
	promptText: string;
	lastAssistantText: string;
	lastModel: string;
	lastProvider: string;
	hasError: boolean;
	totalInput: number;
	totalOutput: number;
	totalCacheRead: number;
	totalCacheWrite: number;
	totalCost: number;
	turns: number;
	agyBridgeHops: number;
	toolCalls: number;
	toolErrors: number;
	toolStarts: Map<string, { startedAt: string; toolName: string; args: unknown }>;
}

export interface GateScoreInput {
	gate: string;
	passed: boolean;
	status?: string;
	command?: string;
	exitCode?: number;
	detail?: string;
}

export interface EnqueueSpec {
	type: string;
	body: Record<string, unknown>;
}

export function buildTraceTags(project: string, skillName: string, work: WorkMeta): string[] {
	const tags = ["pi", "harness:pi", `project:${project}`, `skill:${skillName}`, `phase:${work.phase}`];
	if (work.workId) tags.push(`work:${work.workId}`);
	if (work.workSource) tags.push(`source:${work.workSource}`);
	const meta = subagentModelMeta();
	if (meta.model_family) tags.push(`model_family:${meta.model_family}`);
	if (meta.model_fallback) tags.push("model_fallback");
	return tags;
}

export function buildGateScoreBody(traceId: string, ev: GateScoreInput): Record<string, unknown> {
	const commentParts: string[] = [];
	if (ev.status) commentParts.push(`status=${ev.status}`);
	if (ev.command) commentParts.push(`cmd=${redactClip(ev.command, 400)}`);
	if (ev.exitCode !== undefined) commentParts.push(`exit=${ev.exitCode}`);
	if (ev.detail) commentParts.push(redactClip(ev.detail, 400));

	const isNotScanned = ev.status === "not_scanned";
	return {
		id: randomUUID(),
		traceId,
		name: isNotScanned ? `${ev.gate}_not_scanned` : ev.gate,
		value: isNotScanned ? 1 : ev.passed ? 1 : 0,
		...(commentParts.length > 0 ? { comment: commentParts.join(" | ") } : {}),
	};
}

export function buildRunStartEvent(
	run: ActiveRun,
	opts: {
		now: string;
		project: string;
		modelStr: string;
		provider: string;
		tags: string[];
		work: WorkMeta;
		capture: CaptureMode;
		apiMode: ApiMode;
	},
): EnqueueSpec | null {
	if (run.isChildSubagent && run.subagentSpanId) {
		return {
			type: "span-create",
			body: {
				id: run.subagentSpanId,
				traceId: run.traceId,
				...(run.incomingParentSpanId ? { parentObservationId: run.incomingParentSpanId } : {}),
				name: run.skillName,
				startTime: opts.now,
				input: formatPayload(run.promptText, opts.capture),
				metadata: {
					skill_name: run.skillName,
					task_type: run.taskType,
					model: opts.modelStr,
					project: opts.project,
					cwd: run.cwd,
					...(opts.work.workId ? { work_id: opts.work.workId } : {}),
					...(opts.work.workSource ? { work_source: opts.work.workSource } : {}),
					phase: opts.work.phase,
					...subagentModelMeta(),
				},
			},
		};
	}
	if (opts.apiMode !== "otel") {
		return {
			type: "trace-create",
			body: {
				id: run.traceId,
				timestamp: opts.now,
				name: run.skillName,
				sessionId: run.sessionId,
				tags: opts.tags,
				input: formatPayload(run.promptText, opts.capture),
				metadata: {
					skill_name: run.skillName,
					task_type: run.taskType,
					model: opts.modelStr,
					provider: opts.provider,
					project: opts.project,
					cwd: run.cwd,
					...(opts.work.workId ? { work_id: opts.work.workId } : {}),
					...(opts.work.workSource ? { work_source: opts.work.workSource } : {}),
					phase: opts.work.phase,
				},
			},
		};
	}
	return null;
}

export function buildAgyHopBody(
	run: ActiveRun,
	opts: {
		startTime: string;
		endTime: string;
		modelStr: string;
		provider: string | undefined;
		stopReason: string;
		assistantText: string;
		capture: CaptureMode;
	},
): Record<string, unknown> {
	return {
		id: randomUUID(),
		traceId: run.traceId,
		...(run.parentObservationId ? { parentObservationId: run.parentObservationId } : {}),
		name: `${run.skillName}:agy-hop-${run.agyBridgeHops}`,
		startTime: opts.startTime,
		endTime: opts.endTime,
		output: formatPayload(opts.assistantText, opts.capture),
		metadata: {
			agy_bridge_hop: true,
			skill_name: run.skillName,
			task_type: run.taskType,
			provider: opts.provider,
			model: opts.modelStr,
			stopReason: opts.stopReason,
		},
	};
}

export function buildGenerationBody(
	run: ActiveRun,
	opts: {
		startTime: string;
		endTime: string;
		modelStr: string;
		provider: string | undefined;
		stopReason: string;
		errorMessage?: string;
		assistantText: string;
		usage: {
			input: number;
			output: number;
			cacheRead: number;
			cacheWrite: number;
			total: number;
			costTotal: number;
		};
		capture: CaptureMode;
	},
): Record<string, unknown> {
	const { input, output, cacheRead, cacheWrite, total, costTotal } = opts.usage;
	const hasUsage = input > 0 || output > 0 || cacheRead > 0 || cacheWrite > 0;
	const genStatusMsg = opts.errorMessage ? formatStatusMessage(opts.errorMessage, opts.capture) : undefined;
	return {
		id: randomUUID(),
		traceId: run.traceId,
		...(run.parentObservationId ? { parentObservationId: run.parentObservationId } : {}),
		name: `${run.skillName}:turn-${run.turns}`,
		model: opts.modelStr,
		startTime: opts.startTime,
		endTime: opts.endTime,
		output: formatPayload(opts.assistantText, opts.capture),
		level: opts.stopReason === "error" ? "ERROR" : "DEFAULT",
		...(genStatusMsg ? { statusMessage: genStatusMsg } : {}),
		...(hasUsage
			? {
					usage: {
						input,
						output,
						total,
						unit: "TOKENS",
						...(costTotal > 0 ? { totalCost: costTotal } : {}),
					},
					usageDetails: {
						input,
						output,
						cache_read_input_tokens: cacheRead,
						cache_creation_input_tokens: cacheWrite,
						total,
					},
				}
			: {}),
		metadata: {
			skill_name: run.skillName,
			task_type: run.taskType,
			provider: opts.provider,
			stopReason: opts.stopReason,
			cache_read: cacheRead,
			cache_creation: cacheWrite,
			...(!hasUsage && opts.assistantText.length > 0 ? { usage_missing: true } : {}),
		},
	};
}

export function buildToolSpanBody(
	run: ActiveRun,
	opts: {
		toolName: string;
		toolCallId: string;
		startTime: string;
		endTime: string;
		args: unknown;
		result: unknown;
		isError: boolean;
		durationMs?: number;
		capture: CaptureMode;
	},
): Record<string, unknown> {
	const toolStatusMsg = opts.isError ? formatStatusMessage(opts.result, opts.capture) : undefined;
	return {
		id: randomUUID(),
		traceId: run.traceId,
		...(run.parentObservationId ? { parentObservationId: run.parentObservationId } : {}),
		name: `tool:${opts.toolName}`,
		startTime: opts.startTime,
		endTime: opts.endTime,
		level: opts.isError ? "ERROR" : "DEFAULT",
		...(toolStatusMsg ? { statusMessage: toolStatusMsg } : {}),
		input: formatPayload(opts.args, opts.capture),
		output: formatPayload(opts.result, opts.capture),
		metadata: {
			toolName: opts.toolName,
			toolCallId: opts.toolCallId,
			isError: opts.isError,
			...(opts.durationMs !== undefined ? { durationMs: opts.durationMs } : {}),
		},
	};
}

export function buildFinalizeEvents(
	run: ActiveRun,
	opts: {
		aborted: boolean;
		cwd: string;
		sessionId: string;
		now: string;
		work: WorkMeta;
		capture: CaptureMode;
	},
): EnqueueSpec[] {
	const project = path.basename(opts.cwd) || "workspace";

	if (run.isChildSubagent && run.subagentSpanId) {
		return [
			{
				type: "span-update",
				body: {
					id: run.subagentSpanId,
					traceId: run.traceId,
					name: run.skillName,
					startTime: run.startedAt,
					endTime: opts.now,
					input: formatPayload(run.promptText, opts.capture),
					...(run.incomingParentSpanId ? { parentObservationId: run.incomingParentSpanId } : {}),
					output: formatPayload(run.lastAssistantText, opts.capture),
					level: run.hasError || opts.aborted ? "ERROR" : "DEFAULT",
					metadata: {
						skill_name: run.skillName,
						model: run.lastModel,
						turns: run.turns,
						...(run.agyBridgeHops > 0 ? { agy_bridge_hops: run.agyBridgeHops } : {}),
						aborted: opts.aborted,
						error: run.hasError,
						cache_read: run.totalCacheRead,
						cache_creation: run.totalCacheWrite,
						...(opts.work.workId ? { work_id: opts.work.workId } : {}),
						...(opts.work.workSource ? { work_source: opts.work.workSource } : {}),
						phase: opts.work.phase,
						...subagentModelMeta(),
					},
				},
			},
		];
	}

	const events: EnqueueSpec[] = [
		{
			type: "trace-create",
			body: {
				id: run.traceId,
				timestamp: run.startedAt,
				endTime: opts.now,
				name: run.skillName,
				sessionId: opts.sessionId,
				tags: buildTraceTags(project, run.skillName, opts.work),
				input: formatPayload(run.promptText, opts.capture),
				output: formatPayload(run.lastAssistantText, opts.capture),
				metadata: {
					skill_name: run.skillName,
					task_type: run.taskType,
					model: run.lastModel,
					provider: run.lastProvider,
					project,
					cwd: opts.cwd,
					turns: run.turns,
					...(run.agyBridgeHops > 0 ? { agy_bridge_hops: run.agyBridgeHops } : {}),
					aborted: opts.aborted,
					error: run.hasError,
					input_tokens: run.totalInput,
					output_tokens: run.totalOutput,
					cache_read: run.totalCacheRead,
					cache_creation: run.totalCacheWrite,
					cost_usd: run.totalCost,
					...(opts.work.workId ? { work_id: opts.work.workId } : {}),
					...(opts.work.workSource ? { work_source: opts.work.workSource } : {}),
					phase: opts.work.phase,
				},
			},
		},
		{
			type: "score-create",
			body: { id: randomUUID(), traceId: run.traceId, name: "turns_per_trace", value: run.turns },
		},
		{
			type: "score-create",
			body: { id: randomUUID(), traceId: run.traceId, name: "tool_calls_per_trace", value: run.toolCalls },
		},
	];

	if (run.toolCalls > 0) {
		const ok = run.toolCalls - run.toolErrors;
		events.push({
			type: "score-create",
			body: {
				id: randomUUID(),
				traceId: run.traceId,
				name: "tool_success_rate",
				value: Number((ok / run.toolCalls).toFixed(4)),
				comment: `${ok}/${run.toolCalls} tool calls succeeded`,
			},
		});
	}

	const promptTokens = run.totalInput + run.totalCacheRead + run.totalCacheWrite;
	const kiroWithoutCacheData =
		run.totalCacheRead === 0 &&
		run.totalCacheWrite === 0 &&
		(run.lastProvider === "kiro-claude" ||
			run.lastProvider === "kiro-claude-acp" ||
			run.lastProvider === "kiro-codex");
	if (promptTokens > 0 && !kiroWithoutCacheData) {
		const hitRate = Number(Math.min(1, Math.max(0, run.totalCacheRead / promptTokens)).toFixed(4));
		events.push({
			type: "score-create",
			body: {
				id: randomUUID(),
				traceId: run.traceId,
				name: "cache_hit_rate",
				value: hitRate,
				comment: `${run.totalCacheRead}/${promptTokens} prompt tokens cached`,
			},
		});
	}

	return events;
}
