/**
 * Langfuse Tracing & Evaluation Extension for Pi
 *
 * Zero-dependency HTTP exporter speaking Langfuse's `/api/public/ingestion` API
 * (compatible with BOTH local Langfuse v2 containers and remote Langfuse v3 servers
 * such as https://langfuse.example.com).
 *
 * Config resolution (live-reloadable via `/langfuse reload`):
 *   1. Environment variables: LANGFUSE_HOST (or LANGFUSE_BASE_URL),
 *      LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, LANGFUSE_CAPTURE
 *   2. Fallback file: `~/.pi/agent/langfuse.env` (created by `scripts/langfuse-up.sh`)
 *
 * Captures:
 *   - Root traces (`agent_start` -> `agent_settled`) with `skill_name`, `model`, `task_type`,
 *     and cumulative token/cache totals matching `langsmith-metrics/sync.py`.
 *   - Per-turn LLM generations (`turn_start` -> `message_end`) with `input`, `output`,
 *     `cache_read_input_tokens`, `cache_creation_input_tokens`, and cost.
 *   - Tool execution spans (`tool_execution_start` -> `tool_execution_end`).
 *   - Nested subagent correlation via `PI_LANGFUSE_TRACE_ID` env inheritance.
 *   - Fail-open: telemetry errors never block or break Pi turns.
 *
 * Commands:
 *   /langfuse [status | on | off | ping | reload | capture metadata|sanitized|full | score <name> <0..1> [comment]]
 */

import { randomUUID } from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import type { AssistantMessage } from "@earendil-works/pi-ai";
import { type ExtensionAPI, type ExtensionContext, getAgentDir } from "@earendil-works/pi-coding-agent";
import {
	appendSpool,
	buildOtlpPayload,
	type CaptureMode,
	extractAssistantText,
	formatPayload,
	formatStatusMessage,
	type IngestionEvent,
	inferSkillAndTask,
	inspectIngestionResponse,
	inspectOtlpResponse,
	isAgyBridgeToolHop,
	isPermanentHttpStatus,
	isSpoolFile,
	loadConfig,
	type OtlpTraceContext,
	parseSpoolEntry,
	parseStringArrayEnv,
	pruneStaleSpools,
	redactClip,
	redactText,
	serializeSpoolEntry,
	spoolDirForHost,
	subagentModelMeta,
	toHexId,
} from "./lib/langfuse.ts";
import { type GateResultEvent, WORKFLOW_EVENTS, type WorkContextEvent } from "./workflow-events.ts";
import { appendUsage, compactionUsage } from "./lib/usage-ledger.ts";

interface ActiveRun {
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

const FLUSH_TIMEOUT_MS = 5000;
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

	const resolveWork = (): { workId?: string; workSource?: string; phase: string } => {
		const workId = workCtx?.workId ?? process.env.PI_WORK_ID?.trim();
		const workSource = workCtx?.workSource ?? process.env.PI_WORK_SOURCE?.trim();
		const phase = workCtx?.phase ?? process.env.PI_WORK_PHASE?.trim() ?? "adhoc";
		return { ...(workId ? { workId } : {}), ...(workSource ? { workSource } : {}), phase };
	};

	const buildTags = (project: string, skillName: string): string[] => {
		const work = resolveWork();
		const tags = ["pi", "harness:pi", `project:${project}`, `skill:${skillName}`, `phase:${work.phase}`];
		if (work.workId) tags.push(`work:${work.workId}`);
		if (work.workSource) tags.push(`source:${work.workSource}`);
		const meta = subagentModelMeta();
		if (meta.model_family) tags.push(`model_family:${meta.model_family}`);
		if (meta.model_fallback) tags.push("model_fallback");
		return tags;
	};

	const currentCapture = (): CaptureMode => captureOverride ?? config.capture;
	const isReady = (): boolean => enabled && Boolean(config.publicKey && config.secretKey);

	const authHeader = (): string =>
		`Basic ${Buffer.from(`${config.publicKey}:${config.secretKey}`).toString("base64")}`;

	const cfHeaders = (): Record<string, string> =>
		config.cfClientId && config.cfClientSecret
			? {
					"CF-Access-Client-Id": config.cfClientId,
					"CF-Access-Client-Secret": config.cfClientSecret,
				}
			: {};

	const enqueue = (type: string, body: Record<string, unknown>, timestamp = new Date().toISOString()) => {
		if (!isReady()) return;
		queue.push({
			id: randomUUID(),
			type,
			timestamp,
			body,
		});
	};

	const sendBatch = async (
		batch: IngestionEvent[],
		traceContext?: OtlpTraceContext,
	): Promise<{ retryable: IngestionEvent[]; sent: number; dropped: number }> => {
		const baseHeaders: Record<string, string> = {
			"Content-Type": "application/json",
			Authorization: authHeader(),
			"User-Agent": "h2-workflow/1.0",
			...cfHeaders(),
		};

		if (config.apiMode === "otel") {
			const scoreEvents = batch
				.filter((e) => e.type === "score-create")
				.map((e) => ({
					...e,
					body: {
						...e.body,
						...(e.body.traceId ? { traceId: toHexId(e.body.traceId, 32) } : {}),
					},
				}));
			const spanSourceEvents = batch.filter((e) => e.type !== "score-create");
			const otlpPayload = buildOtlpPayload(spanSourceEvents, traceContext);
			const retryable: IngestionEvent[] = [];
			let sent = 0;
			let dropped = 0;
			const errors: string[] = [];

			if (otlpPayload) {
				const emittedSpans =
					(otlpPayload.resourceSpans as Array<{ scopeSpans: Array<{ spans: unknown[] }> }>)[0]?.scopeSpans[0]?.spans
						.length ?? spanSourceEvents.length;
				try {
					const res = await fetch(`${config.host}/api/public/otel/v1/traces`, {
						method: "POST",
						headers: { ...baseHeaders, "x-langfuse-ingestion-version": "4" },
						body: JSON.stringify(otlpPayload),
						signal: AbortSignal.timeout(FLUSH_TIMEOUT_MS),
					});
					if (!res.ok) {
						errors.push(`OTLP HTTP ${res.status} ${res.statusText}`);
						if (isPermanentHttpStatus(res.status)) dropped += spanSourceEvents.length;
						else retryable.push(...spanSourceEvents);
					} else {
						const check = inspectOtlpResponse(res.status, await res.text());
						if (check.error) {
							errors.push(check.error);
							if (check.retryable) {
								retryable.push(...spanSourceEvents);
							} else if (check.rejectedCount >= emittedSpans) {
								dropped += spanSourceEvents.length;
							} else {
								dropped += check.rejectedCount;
								sent += Math.max(0, emittedSpans - check.rejectedCount);
							}
						} else {
							sent += spanSourceEvents.length;
						}
					}
				} catch (err) {
					errors.push(err instanceof Error ? err.message : String(err));
					retryable.push(...spanSourceEvents);
				}
			}

			if (scoreEvents.length > 0) {
				try {
					const res = await fetch(`${config.host}/api/public/ingestion`, {
						method: "POST",
						headers: baseHeaders,
						body: JSON.stringify({ batch: scoreEvents }),
						signal: AbortSignal.timeout(FLUSH_TIMEOUT_MS),
					});
					if (!res.ok) {
						errors.push(`Score HTTP ${res.status} ${res.statusText}`);
						if (isPermanentHttpStatus(res.status)) dropped += scoreEvents.length;
						else retryable.push(...scoreEvents);
					} else {
						const check = inspectIngestionResponse(res.status, await res.text(), scoreEvents);
						if (check.error) {
							errors.push(check.error);
							retryable.push(...check.retryEvents);
							dropped += check.droppedCount;
							sent += Math.max(0, scoreEvents.length - check.retryEvents.length - check.droppedCount);
						} else {
							sent += scoreEvents.length;
						}
					}
				} catch (err) {
					errors.push(err instanceof Error ? err.message : String(err));
					retryable.push(...scoreEvents);
				}
			}

			if (errors.length > 0) lastError = errors.join("; ");
			return { retryable, sent, dropped };
		}

		const res = await fetch(`${config.host}/api/public/ingestion`, {
			method: "POST",
			headers: baseHeaders,
			body: JSON.stringify({ batch }),
			signal: AbortSignal.timeout(FLUSH_TIMEOUT_MS),
		});
		if (!res.ok) {
			lastError = `HTTP ${res.status} ${res.statusText}`;
			return isPermanentHttpStatus(res.status)
				? { retryable: [], sent: 0, dropped: batch.length }
				: { retryable: batch, sent: 0, dropped: 0 };
		}
		const check = inspectIngestionResponse(res.status, await res.text(), batch);
		if (check.error) {
			lastError = check.error;
			return {
				retryable: check.retryEvents,
				sent: Math.max(0, batch.length - check.retryEvents.length - check.droppedCount),
				dropped: check.droppedCount,
			};
		}
		return { retryable: [], sent: batch.length, dropped: 0 };
	};

	const SPOOL_CLAIM_STALE_MS = 5 * 60 * 1000;

	const recoverStaleSpoolClaims = (dir: string): void => {
		let entries: string[];
		try {
			entries = fs.readdirSync(dir);
		} catch {
			return;
		}
		const now = Date.now();
		for (const name of entries) {
			const match = /^(.*\.json(?:\.v2)?)\.sending\.(.+)$/.exec(name);
			if (!match) continue;
			const claimPath = path.join(dir, name);
			try {
				const parts = match[2].split(".");
				// Format: .sending.<claimEpochMs>.<pid>.<rand> (3 parts); fall back to ctimeMs for legacy names.
				const embeddedMs = parts.length >= 3 && /^\d{10,}$/.test(parts[0]) ? Number(parts[0]) : Number.NaN;
				const claimedAt = Number.isFinite(embeddedMs) ? embeddedMs : fs.statSync(claimPath).ctimeMs;
				if (now - claimedAt < SPOOL_CLAIM_STALE_MS) continue;
				const origPath = path.join(dir, match[1]);
				if (fs.existsSync(origPath)) {
					fs.unlinkSync(claimPath);
				} else {
					fs.renameSync(claimPath, origPath);
				}
			} catch {
				// another process may have moved or removed it
			}
		}
	};

	const drainSpool = async (): Promise<void> => {
		if (Date.now() - lastSpoolPrune >= SPOOL_PRUNE_INTERVAL_MS) {
			lastSpoolPrune = Date.now();
			pruneStaleSpools(getAgentDir());
		}
		const dir = spoolDirForHost(getAgentDir(), config.host);
		if (!fs.existsSync(dir)) return;
		recoverStaleSpoolClaims(dir);
		let files: string[];
		try {
			files = fs
				.readdirSync(dir)
				.filter(isSpoolFile)
				.sort();
		} catch {
			return;
		}
		for (const file of files) {
			const fullPath = path.join(dir, file);
			const claimPath = `${fullPath}.sending.${Date.now()}.${process.pid}.${randomUUID().slice(0, 8)}`;
			try {
				// Atomic rename claim with embedded claim timestamp prevents duplicate sends even for backlogged batches.
				fs.renameSync(fullPath, claimPath);
			} catch {
				continue;
			}
			let entry: ReturnType<typeof parseSpoolEntry>;
			try {
				entry = parseSpoolEntry(JSON.parse(fs.readFileSync(claimPath, "utf-8")));
				if (!entry) {
					try {
						fs.unlinkSync(claimPath);
					} catch {}
					continue;
				}
			} catch {
				// Quarantine/remove corrupt spool file so it never blocks valid queued batches
				try {
					fs.unlinkSync(claimPath);
				} catch {}
				continue;
			}
			try {
				const { retryable, sent, dropped } = await sendBatch(entry.events, entry.traceContext);
				sentCount += sent;
				failedCount += dropped;
				if (retryable.length === 0) {
					if (dropped === 0) lastError = null;
					try {
						fs.unlinkSync(claimPath);
					} catch {}
				} else {
					if (retryable.length < entry.events.length) {
						try {
							const tmp = `${fullPath}.${process.pid}.${randomUUID().slice(0, 8)}.tmp`;
							fs.writeFileSync(tmp, serializeSpoolEntry(retryable, entry.traceContext), { mode: 0o600 });
							fs.chmodSync(tmp, 0o600);
							fs.renameSync(tmp, fullPath);
							fs.unlinkSync(claimPath);
						} catch {}
					} else {
						try {
							fs.renameSync(claimPath, fullPath);
						} catch {}
					}
					break;
				}
			} catch (err) {
				lastError = err instanceof Error ? err.message : String(err);
				try {
					fs.renameSync(claimPath, fullPath);
				} catch {}
				break;
			}
		}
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

		const commentParts: string[] = [];
		if (ev.status) commentParts.push(`status=${ev.status}`);
		if (ev.command) commentParts.push(`cmd=${redactClip(ev.command, 400)}`);
		if (ev.exitCode !== undefined) commentParts.push(`exit=${ev.exitCode}`);
		if (ev.detail) commentParts.push(redactClip(ev.detail, 400));

		const isNotScanned = ev.status === "not_scanned";
		enqueue("score-create", {
			id: randomUUID(),
			traceId,
			name: isNotScanned ? `${ev.gate}_not_scanned` : ev.gate,
			value: isNotScanned ? 1 : ev.passed ? 1 : 0,
			...(commentParts.length > 0 ? { comment: commentParts.join(" | ") } : {}),
		});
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
		const tags = buildTags(project, skillName);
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

		const work = resolveWork();
		if (isChildSubagent && subagentSpanId) {
			enqueue(
				"span-create",
				{
					id: subagentSpanId,
					traceId,
					...(incomingParentSpanId ? { parentObservationId: incomingParentSpanId } : {}),
					name: skillName,
					startTime: now,
					input: formatPayload(promptText, currentCapture()),
					metadata: {
						skill_name: skillName,
						task_type: taskType,
						model: modelStr,
						project,
						cwd: ctx.cwd,
						...(work.workId ? { work_id: work.workId } : {}),
						...(work.workSource ? { work_source: work.workSource } : {}),
						phase: work.phase,
						...subagentModelMeta(),
					},
				},
				now,
			);
		} else if (config.apiMode !== "otel") {
			enqueue(
				"trace-create",
				{
					id: traceId,
					timestamp: now,
					name: skillName,
					sessionId,
					tags,
					input: formatPayload(promptText, currentCapture()),
					metadata: {
						skill_name: skillName,
						task_type: taskType,
						model: modelStr,
						provider: ctx.model?.provider ?? "",
						project,
						cwd: ctx.cwd,
						...(work.workId ? { work_id: work.workId } : {}),
						...(work.workSource ? { work_source: work.workSource } : {}),
						phase: work.phase,
					},
				},
				now,
			);
		}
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
				{
					id: randomUUID(),
					traceId: activeRun.traceId,
					...(activeRun.parentObservationId ? { parentObservationId: activeRun.parentObservationId } : {}),
					name: `${activeRun.skillName}:agy-hop-${activeRun.agyBridgeHops}`,
					startTime,
					endTime: now,
					output: formatPayload(assistantText, currentCapture()),
					metadata: {
						agy_bridge_hop: true,
						skill_name: activeRun.skillName,
						task_type: activeRun.taskType,
						provider: msg.provider,
						model: modelStr,
						stopReason: msg.stopReason,
					},
				},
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

		const hasUsage = inputTok > 0 || outputTok > 0 || cacheRead > 0 || cacheWrite > 0;
		const turnStartedAt = activeRun.turnStartedAt ?? now;
		activeRun.turnStartedAt = undefined;

		const genStatusMsg = msg.errorMessage ? formatStatusMessage(msg.errorMessage, currentCapture()) : undefined;
		enqueue(
			"generation-create",
			{
				id: randomUUID(),
				traceId: activeRun.traceId,
				...(activeRun.parentObservationId ? { parentObservationId: activeRun.parentObservationId } : {}),
				name: `${activeRun.skillName}:turn-${activeRun.turns}`,
				model: modelStr,
				startTime: turnStartedAt,
				endTime: now,
				output: formatPayload(assistantText, currentCapture()),
				level: msg.stopReason === "error" ? "ERROR" : "DEFAULT",
				...(genStatusMsg ? { statusMessage: genStatusMsg } : {}),
				...(hasUsage
					? {
							usage: {
								input: inputTok,
								output: outputTok,
								total: totalTok,
								unit: "TOKENS",
								...(costTotal > 0 ? { totalCost: costTotal } : {}),
							},
							usageDetails: {
								input: inputTok,
								output: outputTok,
								cache_read_input_tokens: cacheRead,
								cache_creation_input_tokens: cacheWrite,
								total: totalTok,
							},
						}
					: {}),
				metadata: {
					skill_name: activeRun.skillName,
					task_type: activeRun.taskType,
					provider: msg.provider,
					stopReason: msg.stopReason,
					cache_read: cacheRead,
					cache_creation: cacheWrite,
					...(!hasUsage && assistantText.length > 0 ? { usage_missing: true } : {}),
				},
			},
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

		const toolStatusMsg = event.isError ? formatStatusMessage(event.result, currentCapture()) : undefined;
		enqueue(
			"span-create",
			{
				id: randomUUID(),
				traceId: activeRun.traceId,
				...(activeRun.parentObservationId ? { parentObservationId: activeRun.parentObservationId } : {}),
				name: `tool:${event.toolName}`,
				startTime: started?.startedAt ?? now,
				endTime: now,
				level: event.isError ? "ERROR" : "DEFAULT",
				...(toolStatusMsg ? { statusMessage: toolStatusMsg } : {}),
				input: formatPayload(started?.args, currentCapture()),
				output: formatPayload(event.result, currentCapture()),
				metadata: {
					toolName: event.toolName,
					toolCallId: event.toolCallId,
					isError: event.isError,
					...(event.durationMs !== undefined ? { durationMs: event.durationMs } : {}),
				},
			},
			now,
		);
	});

	const finalizeActiveRun = (aborted: boolean, cwdOverride?: string, sessionIdOverride?: string) => {
		const run = activeRun;
		if (!run) return;
		activeRun = null;

		restoreInheritedEnv();

		const now = new Date().toISOString();
		const cwd = cwdOverride ?? run.cwd;
		const sessionId = sessionIdOverride ?? run.sessionId;
		const project = path.basename(cwd) || "workspace";

		const work = resolveWork();
		if (run.isChildSubagent && run.subagentSpanId) {
			enqueue(
				"span-update",
				{
					id: run.subagentSpanId,
					traceId: run.traceId,
					name: run.skillName,
					startTime: run.startedAt,
					endTime: now,
					input: formatPayload(run.promptText, currentCapture()),
					...(run.incomingParentSpanId ? { parentObservationId: run.incomingParentSpanId } : {}),
					output: formatPayload(run.lastAssistantText, currentCapture()),
					level: run.hasError || aborted ? "ERROR" : "DEFAULT",
					metadata: {
						skill_name: run.skillName,
						model: run.lastModel,
						turns: run.turns,
						...(run.agyBridgeHops > 0 ? { agy_bridge_hops: run.agyBridgeHops } : {}),
						aborted,
						error: run.hasError,
						cache_read: run.totalCacheRead,
						cache_creation: run.totalCacheWrite,
						...(work.workId ? { work_id: work.workId } : {}),
						...(work.workSource ? { work_source: work.workSource } : {}),
						phase: work.phase,
						...subagentModelMeta(),
					},
				},
				now,
			);
		} else {
			enqueue(
				"trace-create",
				{
					id: run.traceId,
					timestamp: run.startedAt,
					endTime: now,
					name: run.skillName,
					sessionId,
					tags: buildTags(project, run.skillName),
					input: formatPayload(run.promptText, currentCapture()),
					output: formatPayload(run.lastAssistantText, currentCapture()),
					metadata: {
						skill_name: run.skillName,
						task_type: run.taskType,
						model: run.lastModel,
						provider: run.lastProvider,
						project,
						cwd,
						turns: run.turns,
						...(run.agyBridgeHops > 0 ? { agy_bridge_hops: run.agyBridgeHops } : {}),
						aborted,
						error: run.hasError,
						input_tokens: run.totalInput,
						output_tokens: run.totalOutput,
						cache_read: run.totalCacheRead,
						cache_creation: run.totalCacheWrite,
						cost_usd: run.totalCost,
						...(work.workId ? { work_id: work.workId } : {}),
						...(work.workSource ? { work_source: work.workSource } : {}),
						phase: work.phase,
					},
				},
				now,
			);

			enqueue("score-create", { id: randomUUID(), traceId: run.traceId, name: "turns_per_trace", value: run.turns }, now);
			enqueue("score-create", { id: randomUUID(), traceId: run.traceId, name: "tool_calls_per_trace", value: run.toolCalls }, now);
			if (run.toolCalls > 0) {
				const ok = run.toolCalls - run.toolErrors;
				enqueue(
					"score-create",
					{
						id: randomUUID(),
						traceId: run.traceId,
						name: "tool_success_rate",
						value: Number((ok / run.toolCalls).toFixed(4)),
						comment: `${ok}/${run.toolCalls} tool calls succeeded`,
					},
					now,
				);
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
				enqueue(
					"score-create",
					{
						id: randomUUID(),
						traceId: run.traceId,
						name: "cache_hit_rate",
						value: hitRate,
						comment: `${run.totalCacheRead}/${promptTokens} prompt tokens cached`,
					},
					now,
				);
			}
		}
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
					try {
						const healthRes = await fetch(`${config.host}/api/public/health`, {
							headers: { ...cfHeaders() },
							signal: AbortSignal.timeout(FLUSH_TIMEOUT_MS),
						});
						const healthText = await healthRes.text();
						if (!config.publicKey || !config.secretKey) {
							ctx.ui.notify(
								`Langfuse health (${config.host}): HTTP ${healthRes.status} ${healthText.slice(0, 120)} | auth: not configured`,
								"warning",
							);
							return;
						}
						const projRes = await fetch(`${config.host}/api/public/ingestion`, {
							method: "POST",
							headers: {
								"Content-Type": "application/json",
								Authorization: authHeader(),
								...cfHeaders(),
							},
							body: JSON.stringify({ batch: [] }),
							signal: AbortSignal.timeout(FLUSH_TIMEOUT_MS),
						});
						ctx.ui.notify(
							`Langfuse ping (${config.host}): health=${healthRes.status} | auth=${projRes.status} (${projRes.ok ? "OK" : projRes.statusText})`,
							projRes.ok ? "info" : "warning",
						);
					} catch (err) {
						ctx.ui.notify(
							`Langfuse unreachable (${config.host}): ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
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
