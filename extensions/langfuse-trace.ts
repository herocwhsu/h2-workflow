/**
 * Langfuse Tracing & Evaluation Extension for Pi
 *
 * Zero-dependency HTTP exporter speaking Langfuse's `/api/public/otel/v1/traces`
 * (v4 OTLP) and `/api/public/ingestion` APIs.
 *
 * Config resolution (live-reloadable via `/langfuse reload`):
 *   1. Environment variables: LANGFUSE_HOST (or LANGFUSE_BASE_URL),
 *      LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, LANGFUSE_CAPTURE
 *   2. Fallback file: `~/.pi/agent/langfuse.env` (created by `scripts/langfuse-up.sh`)
 *
 * Commands:
 *   /langfuse [status | on | off | ping | reload | switch <profile> | capture metadata|sanitized|full | score <name> <0..1> [comment]]
 */

import { randomUUID } from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import type { AssistantMessage } from "@earendil-works/pi-ai";
import { type ExtensionAPI, type ExtensionContext, getAgentDir } from "@earendil-works/pi-coding-agent";
import {
	appendSpool,
	type CaptureMode,
	extractAssistantText,
	type IngestionEvent,
	inferSkillAndTask,
	isAgyBridgeToolHop,
	loadConfig,
	type OtlpTraceContext,
	parseStringArrayEnv,
	pruneStaleSpools,
	redactText,
	spoolDirForHost,
	toHexId,
} from "./lib/langfuse.ts";
import {
	type ActiveRun,
	buildAgyHopBody,
	buildFinalizeEvents,
	buildGateScoreBody,
	buildGenerationBody,
	buildRunStartEvent,
	buildToolSpanBody,
	buildTraceTags,
	type WorkMeta,
} from "./lib/langfuse-events.ts";
import { drainSpoolDir } from "./lib/langfuse-spool.ts";
import { DEFAULT_FLUSH_TIMEOUT_MS, pingLangfuse, sendLangfuseBatch } from "./lib/langfuse-transport.ts";
import { appendUsage, compactionUsage } from "./lib/usage-ledger.ts";
import { type GateResultEvent, WORKFLOW_EVENTS, type WorkContextEvent } from "./workflow-events.ts";

const SPOOL_PRUNE_INTERVAL_MS = 60 * 60 * 1000;

export default function (pi: ExtensionAPI) {
	pi.on("session_compact", (event, ctx) => {
		const entry = compactionUsage(ctx.model, event.compactionEntry.usage);
		if (entry) appendUsage(entry);
	});
	const rawInheritedEnv = {
		PI_LANGFUSE_TRACE_ID: process.env.PI_LANGFUSE_TRACE_ID,
		PI_LANGFUSE_PARENT_SPAN_ID: process.env.PI_LANGFUSE_PARENT_SPAN_ID,
		PI_LANGFUSE_TRACE_NAME: process.env.PI_LANGFUSE_TRACE_NAME,
		PI_LANGFUSE_SESSION_ID: process.env.PI_LANGFUSE_SESSION_ID,
		PI_LANGFUSE_TRACE_TAGS: process.env.PI_LANGFUSE_TRACE_TAGS,
	};
	const INHERITED_TRACE_ID = rawInheritedEnv.PI_LANGFUSE_TRACE_ID?.trim() || undefined;
	const INHERITED_PARENT_SPAN_ID = rawInheritedEnv.PI_LANGFUSE_PARENT_SPAN_ID?.trim() || undefined;
	const INHERITED_TRACE_NAME = rawInheritedEnv.PI_LANGFUSE_TRACE_NAME?.trim() || undefined;
	const INHERITED_SESSION_ID = rawInheritedEnv.PI_LANGFUSE_SESSION_ID?.trim() || undefined;
	const INHERITED_TRACE_TAGS = parseStringArrayEnv(rawInheritedEnv.PI_LANGFUSE_TRACE_TAGS);
	const inheritedTraceContext: OtlpTraceContext | undefined =
		INHERITED_TRACE_NAME || INHERITED_SESSION_ID || INHERITED_TRACE_TAGS
			? {
					...(INHERITED_TRACE_NAME ? { name: INHERITED_TRACE_NAME } : {}),
					...(INHERITED_SESSION_ID ? { sessionId: INHERITED_SESSION_ID } : {}),
					...(INHERITED_TRACE_TAGS ? { tags: INHERITED_TRACE_TAGS } : {}),
				}
			: undefined;
	const restoreInheritedEnv = () => {
		for (const [key, val] of Object.entries(rawInheritedEnv)) {
			if (val === undefined) delete process.env[key];
			else process.env[key] = val;
		}
	};

	let config = loadConfig(getAgentDir());
	let enabled = process.env.LANGFUSE_DISABLE !== "1";
	let captureOverride: CaptureMode | null = null;
	let queue: IngestionEvent[] = [];
	let activeRun: ActiveRun | null = null;
	let workCtx: WorkContextEvent | null = null;
	let pendingPrompt = "";
	let lastTraceId: string | null = null;
	let lastTraceContext: OtlpTraceContext | undefined = inheritedTraceContext;
	let sentCount = 0;
	let scoredCount = 0;
	let failedCount = 0;
	let lastError: string | null = null;
	let lastSpoolPrune = 0;

	const resolveWork = (): WorkMeta => {
		const workId = workCtx?.workId ?? process.env.PI_WORK_ID?.trim();
		const workSource = workCtx?.workSource ?? process.env.PI_WORK_SOURCE?.trim();
		const phase = workCtx?.phase ?? process.env.PI_WORK_PHASE?.trim() ?? "adhoc";
		return { ...(workId ? { workId } : {}), ...(workSource ? { workSource } : {}), phase };
	};

	const currentCapture = (): CaptureMode => captureOverride ?? config.capture;
	const isReady = (): boolean => enabled && Boolean(config.publicKey && config.secretKey);

	const enqueue = (type: string, body: Record<string, unknown>, timestamp = new Date().toISOString()) => {
		if (!isReady()) return;
		queue.push({ id: randomUUID(), type, timestamp, body });
	};

	const sendBatch = async (batch: IngestionEvent[], traceContext?: OtlpTraceContext) => {
		const result = await sendLangfuseBatch(config, batch, traceContext, { timeoutMs: DEFAULT_FLUSH_TIMEOUT_MS });
		if (result.error) lastError = result.error;
		return result;
	};

	const drainSpool = async (): Promise<void> => {
		if (Date.now() - lastSpoolPrune >= SPOOL_PRUNE_INTERVAL_MS) {
			lastSpoolPrune = Date.now();
			pruneStaleSpools(getAgentDir());
		}
		const dir = spoolDirForHost(getAgentDir(), config.host);
		const drained = await drainSpoolDir(dir, sendBatch);
		sentCount += drained.sent;
		failedCount += drained.dropped;
		if (drained.error) lastError = drained.error;
		else if (drained.clearedError) lastError = null;
	};

	let flushChain: Promise<boolean> = Promise.resolve(true);

	const runFlush = async (ctx: OtlpTraceContext | undefined): Promise<boolean> => {
		if (!isReady()) return true;
		await drainSpool();
		if (queue.length === 0) return true;
		const batch = queue;
		queue = [];

		try {
			const { retryable, sent, dropped } = await sendBatch(batch, ctx);
			sentCount += sent;
			if (retryable.length === 0 && dropped === 0) {
				lastError = null;
				return true;
			}
			failedCount += retryable.length + dropped;
			if (retryable.length > 0) {
				appendSpool(getAgentDir(), config.host, retryable, ctx);
			}
			return false;
		} catch (err) {
			failedCount += batch.length;
			lastError = err instanceof Error ? err.message : String(err);
			appendSpool(getAgentDir(), config.host, batch, ctx);
			return false;
		}
	};

	const flush = (ctx?: OtlpTraceContext): Promise<boolean> => {
		const snapCtx = ctx ?? activeRun?.traceContext ?? lastTraceContext;
		const next = flushChain.catch(() => false).then(() => runFlush(snapCtx));
		flushChain = next;
		return next;
	};

	pi.events.on(WORKFLOW_EVENTS.WORK_CHANGED, (data) => {
		const payload = data as WorkContextEvent | undefined;
		if (payload && typeof payload.workId === "string") {
			workCtx = { ...payload };
		}
	});

	pi.events.on(WORKFLOW_EVENTS.GATE_RESULT, (data) => {
		const ev = data as GateResultEvent | undefined;
		if (!ev || !ev.gate) return;
		const traceId = activeRun?.traceId ?? lastTraceId;
		if (!traceId || !isReady()) return;

		enqueue("score-create", buildGateScoreBody(traceId, ev));
		scoredCount += 1;

		// Flush immediately when triggered outside an active run (e.g. manual `/gates run`)
		if (!activeRun) {
			void flush();
		}
	});

	pi.on("input", (event) => {
		if (event.source !== "extension") {
			pendingPrompt = event.text;
		}
		return { action: "continue" };
	});

	pi.on("agent_start", (_event, ctx) => {
		if (!isReady() || activeRun) return;

		const now = new Date().toISOString();
		const isChildSubagent = Boolean(INHERITED_TRACE_ID);
		const traceId = INHERITED_TRACE_ID || randomUUID();
		const incomingParentSpanId = isChildSubagent ? INHERITED_PARENT_SPAN_ID : undefined;
		const subagentSpanId = isChildSubagent ? randomUUID() : undefined;

		const promptText = pendingPrompt;
		pendingPrompt = "";
		const { skillName, taskType } = inferSkillAndTask(promptText, ctx.cwd);
		const modelStr = ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : "";
		const project = path.basename(ctx.cwd) || "workspace";
		const sessionId = ctx.sessionManager.getSessionId();
		const work = resolveWork();
		const tags = buildTraceTags(project, skillName, work);
		const traceContext: OtlpTraceContext = isChildSubagent
			? (inheritedTraceContext ?? {})
			: { name: skillName, sessionId, tags };

		activeRun = {
			traceId,
			incomingParentSpanId,
			parentObservationId: subagentSpanId ?? incomingParentSpanId,
			isChildSubagent,
			subagentSpanId,
			cwd: ctx.cwd,
			sessionId,
			traceContext,
			startedAt: now,
			skillName,
			taskType,
			promptText,
			lastAssistantText: "",
			lastModel: modelStr,
			lastProvider: ctx.model?.provider ?? "",
			hasError: false,
			totalInput: 0,
			totalOutput: 0,
			totalCacheRead: 0,
			totalCacheWrite: 0,
			totalCost: 0,
			turns: 0,
			agyBridgeHops: 0,
			toolCalls: 0,
			toolErrors: 0,
			toolStarts: new Map(),
		};

		lastTraceId = traceId;
		lastTraceContext = traceContext;

		// Propagate trace context to any child `subagent` Pi processes spawned during this run
		process.env.PI_LANGFUSE_TRACE_ID = traceId;
		process.env.PI_LANGFUSE_PARENT_SPAN_ID = subagentSpanId ? toHexId(subagentSpanId, 16) : toHexId(traceId, 16);
		if (!isChildSubagent) {
			process.env.PI_LANGFUSE_TRACE_NAME = skillName;
			process.env.PI_LANGFUSE_SESSION_ID = sessionId;
			process.env.PI_LANGFUSE_TRACE_TAGS = JSON.stringify(tags);
		}

		const startEvent = buildRunStartEvent(activeRun, {
			now,
			project,
			modelStr,
			provider: ctx.model?.provider ?? "",
			tags,
			work,
			capture: currentCapture(),
			apiMode: config.apiMode,
		});
		if (startEvent) enqueue(startEvent.type, startEvent.body, now);
	});

	pi.on("turn_start", () => {
		if (!activeRun) return;
		activeRun.turnStartedAt = new Date().toISOString();
	});

	pi.on("message_end", (event) => {
		if (!activeRun || event.message.role !== "assistant") return;
		const msg = event.message as AssistantMessage;
		const now = new Date().toISOString();
		const modelStr = msg.provider ? `${msg.provider}/${msg.model}` : msg.model;
		const assistantText = extractAssistantText(msg);

		if (isAgyBridgeToolHop(msg)) {
			activeRun.agyBridgeHops += 1;
			if (!activeRun.lastModel) activeRun.lastModel = modelStr;
			if (!activeRun.lastProvider) activeRun.lastProvider = msg.provider ?? "";
			const startTime = activeRun.turnStartedAt ?? now;
			activeRun.turnStartedAt = undefined;
			enqueue(
				"span-create",
				buildAgyHopBody(activeRun, {
					startTime,
					endTime: now,
					modelStr,
					provider: msg.provider,
					stopReason: msg.stopReason,
					assistantText,
					capture: currentCapture(),
				}),
				now,
			);
			return;
		}

		const inputTok = msg.usage?.input ?? 0;
		const outputTok = msg.usage?.output ?? 0;
		const cacheRead = msg.usage?.cacheRead ?? 0;
		const cacheWrite = msg.usage?.cacheWrite ?? 0;
		const totalTok = msg.usage?.totalTokens ?? inputTok + outputTok + cacheRead + cacheWrite;
		const costTotal = msg.usage?.cost?.total ?? 0;

		activeRun.turns += 1;
		activeRun.lastModel = modelStr;
		activeRun.lastProvider = msg.provider ?? activeRun.lastProvider;
		if (assistantText) activeRun.lastAssistantText = assistantText;
		if (msg.stopReason === "error") activeRun.hasError = true;
		activeRun.totalInput += inputTok;
		activeRun.totalOutput += outputTok;
		activeRun.totalCacheRead += cacheRead;
		activeRun.totalCacheWrite += cacheWrite;
		activeRun.totalCost += costTotal;

		const turnStartedAt = activeRun.turnStartedAt ?? now;
		activeRun.turnStartedAt = undefined;
		enqueue(
			"generation-create",
			buildGenerationBody(activeRun, {
				startTime: turnStartedAt,
				endTime: now,
				modelStr,
				provider: msg.provider,
				stopReason: msg.stopReason,
				errorMessage: msg.errorMessage,
				assistantText,
				usage: { input: inputTok, output: outputTok, cacheRead, cacheWrite, total: totalTok, costTotal },
				capture: currentCapture(),
			}),
			now,
		);
	});

	pi.on("tool_execution_start", (event) => {
		if (!activeRun) return;
		activeRun.toolStarts.set(event.toolCallId, {
			startedAt: new Date().toISOString(),
			toolName: event.toolName,
			args: event.args,
		});
	});

	pi.on("tool_execution_end", (event) => {
		if (!activeRun) return;
		activeRun.toolCalls += 1;
		if (event.isError) activeRun.toolErrors += 1;
		const now = new Date().toISOString();
		const started = activeRun.toolStarts.get(event.toolCallId);
		activeRun.toolStarts.delete(event.toolCallId);

		enqueue(
			"span-create",
			buildToolSpanBody(activeRun, {
				toolName: event.toolName,
				toolCallId: event.toolCallId,
				startTime: started?.startedAt ?? now,
				endTime: now,
				args: started?.args,
				result: event.result,
				isError: event.isError,
				durationMs: event.durationMs,
				capture: currentCapture(),
			}),
			now,
		);
	});

	const finalizeActiveRun = (aborted: boolean, cwdOverride?: string, sessionIdOverride?: string) => {
		const run = activeRun;
		if (!run) return;
		activeRun = null;

		restoreInheritedEnv();

		const now = new Date().toISOString();
		const events = buildFinalizeEvents(run, {
			aborted,
			cwd: cwdOverride ?? run.cwd,
			sessionId: sessionIdOverride ?? run.sessionId,
			now,
			work: resolveWork(),
			capture: currentCapture(),
		});
		for (const ev of events) enqueue(ev.type, ev.body, now);
	};

	pi.on("agent_settled", async (event, ctx) => {
		finalizeActiveRun(event.aborted, ctx.cwd, ctx.sessionManager.getSessionId());
		await flush();
	});

	pi.on("session_shutdown", async () => {
		if (activeRun) finalizeActiveRun(true);
		restoreInheritedEnv();
		await flush();
	});

	pi.registerCommand("langfuse", {
		description: "Manage Langfuse tracing (status|on|off|ping|reload|capture|score)",
		handler: async (args, ctx: ExtensionContext) => {
			const trimmed = args.trim();
			const [sub = "status", ...rest] = trimmed.split(/\s+/);

			switch (sub.toLowerCase()) {
				case "on":
					enabled = true;
					ctx.ui.notify("Langfuse tracing: ON", "info");
					return;
				case "off":
					enabled = false;
					ctx.ui.notify("Langfuse tracing: OFF", "info");
					return;
				case "reload":
					config = loadConfig(getAgentDir());
					ctx.ui.notify(
						`Langfuse reloaded: host=${config.host} | auth=${config.source} | cf=${config.cfClientId ? "on" : "off"} | capture=${currentCapture()}`,
						config.source === "none" ? "warning" : "info",
					);
					return;
				case "switch": {
					const profile = rest[0]?.trim();
					if (!profile || !/^[a-z0-9._-]+$/i.test(profile)) {
						ctx.ui.notify("Usage: /langfuse switch <profile> (e.g. local | remote)", "warning");
						return;
					}
					const agentDir = getAgentDir();
					const src = path.join(agentDir, `langfuse.${profile}.env`);
					const dst = path.join(agentDir, "langfuse.env");
					if (!fs.existsSync(src)) {
						ctx.ui.notify(`Profile not found: ${src}`, "error");
						return;
					}
					try {
						fs.copyFileSync(src, dst);
						fs.chmodSync(dst, 0o600);
						config = loadConfig(getAgentDir());
						ctx.ui.notify(
							`Langfuse switched to '${profile}': host=${config.host} | cf=${config.cfClientId ? "on" : "off"}`,
							"info",
						);
					} catch (err) {
						ctx.ui.notify(`Switch failed: ${err instanceof Error ? err.message : String(err)}`, "error");
					}
					return;
				}
				case "capture": {
					const mode = rest[0]?.toLowerCase();
					if (mode === "metadata" || mode === "sanitized" || mode === "full") {
						captureOverride = mode;
						ctx.ui.notify(`Langfuse capture mode: ${mode}`, "info");
					} else {
						ctx.ui.notify("Usage: /langfuse capture metadata|sanitized|full", "warning");
					}
					return;
				}
				case "ping": {
					config = loadConfig(getAgentDir());
					const ping = await pingLangfuse(config, { timeoutMs: DEFAULT_FLUSH_TIMEOUT_MS });
					ctx.ui.notify(ping.message, ping.severity);
					return;
				}
				case "score": {
					const [name, rawValue, ...commentParts] = rest;
					const value = Number(rawValue);
					if (!name || !Number.isFinite(value)) {
						ctx.ui.notify("Usage: /langfuse score <name> <number> [comment]", "warning");
						return;
					}
					if (!lastTraceId) {
						ctx.ui.notify("No trace recorded yet in this session.", "warning");
						return;
					}
					if (!isReady()) {
						ctx.ui.notify("Langfuse is not configured or disabled.", "warning");
						return;
					}
					enqueue("score-create", {
						id: randomUUID(),
						traceId: lastTraceId,
						name,
						value,
						...(commentParts.length > 0 ? { comment: redactText(commentParts.join(" ")) } : {}),
					});
					const ok = await flush();
					ctx.ui.notify(
						ok
							? `Logged score ${name}=${value} on trace ${lastTraceId.slice(0, 8)}...`
							: `Failed to log score: ${lastError}`,
						ok ? "info" : "error",
					);
					return;
				}
				default: {
					const work = resolveWork();
					const parts = [
						`langfuse: ${isReady() ? "ACTIVE" : enabled ? "UNCONFIGURED" : "OFF"}`,
						`host: ${config.host}`,
						`source: ${config.source}`,
						`capture: ${currentCapture()}`,
						`sent: ${sentCount}`,
					];
					if (scoredCount > 0) parts.push(`autoScores: ${scoredCount}`);
					if (work.workId) parts.push(`work: ${work.workId} (${work.phase})`);
					if (failedCount > 0) parts.push(`failed: ${failedCount}`);
					if (lastTraceId) parts.push(`lastTrace: ${lastTraceId.slice(0, 8)}...`);
					if (lastError) parts.push(`lastErr: ${lastError}`);
					ctx.ui.notify(parts.join(" | "), isReady() ? "info" : "warning");
				}
			}
		},
	});
}
