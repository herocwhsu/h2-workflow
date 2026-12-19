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
import { type GateResultEvent, WORKFLOW_EVENTS, type WorkContextEvent } from "./workflow-events.ts";

type CaptureMode = "metadata" | "sanitized" | "full";
type ApiMode = "ingestion" | "otel";

interface LangfuseConfig {
	host: string;
	publicKey: string;
	secretKey: string;
	cfClientId?: string;
	cfClientSecret?: string;
	apiMode: ApiMode;
	capture: CaptureMode;
	source: "env" | "file" | "none";
}

interface IngestionEvent {
	id: string;
	type: string;
	timestamp: string;
	body: Record<string, unknown>;
}

interface ActiveRun {
	traceId: string;
	parentObservationId?: string;
	isChildSubagent: boolean;
	subagentSpanId?: string;
	prevEnvTraceId?: string;
	prevEnvParentSpanId?: string;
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
	toolCalls: number;
	toolErrors: number;
	toolStarts: Map<string, { startedAt: string; toolName: string; args: unknown }>;
}

const MAX_CHARS = 8000;
const FLUSH_TIMEOUT_MS = 5000;
const MAX_SPOOL_LINES = 500;

const SECRET_PATTERNS: readonly RegExp[] = [
	/\b(?:sk|pk)-lf-[A-Za-z0-9_-]{8,}\b/g,
	/\bsk-(?:ant|proj|live|test)?-[A-Za-z0-9_-]{16,}\b/g,
	/\bgh[pousr]_[A-Za-z0-9]{20,}\b/g,
	/\bxox[baprs]-[A-Za-z0-9-]{10,}\b/g,
	/(Authorization\s*:\s*(?:Bearer|Basic)\s+)[^\s"']+/gi,
	/\b([A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|PASSWORD|SECRET)\s*=\s*)[^\s"'`]+/gi,
];

function redactText(text: string): string {
	let out = text;
	for (const re of SECRET_PATTERNS) {
		out = out.replace(re, (_match, ...args) => {
			// When a regex has a capture group, args[0] is the captured prefix string;
			// otherwise args[0] is the numeric match offset.
			const prefix = typeof args[0] === "string" ? args[0] : "";
			return `${prefix}<REDACTED>`;
		});
	}
	return out;
}

function clipText(text: string, maxChars = MAX_CHARS): string {
	if (text.length <= maxChars) return text;
	return `${text.slice(0, maxChars)}\n...[truncated ${text.length - maxChars} chars]`;
}

function formatPayload(value: unknown, capture: CaptureMode): unknown {
	if (value === undefined || value === null) return undefined;
	if (capture === "metadata") {
		if (typeof value === "string") return { length: value.length };
		try {
			const serialized = JSON.stringify(value);
			return { bytes: serialized.length };
		} catch {
			return { type: typeof value };
		}
	}

	let text: string;
	if (typeof value === "string") {
		text = value;
	} else {
		try {
			text = JSON.stringify(value);
		} catch {
			text = String(value);
		}
	}
	const clipped = clipText(text);
	return capture === "sanitized" ? redactText(clipped) : clipped;
}

function parseEnvFile(filePath: string): Record<string, string> {
	const result: Record<string, string> = {};
	if (!fs.existsSync(filePath)) return result;
	try {
		const raw = fs.readFileSync(filePath, "utf-8");
		for (const line of raw.split("\n")) {
			const trimmed = line.trim();
			if (!trimmed || trimmed.startsWith("#")) continue;
			const eq = trimmed.indexOf("=");
			if (eq <= 0) continue;
			const key = trimmed.slice(0, eq).trim();
			let val = trimmed.slice(eq + 1).trim();
			if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
				val = val.slice(1, -1);
			}
			result[key] = val;
		}
	} catch {
		// Fail open
	}
	return result;
}

function parseCaptureMode(raw: string | undefined): CaptureMode {
	const v = raw?.trim().toLowerCase();
	if (v === "metadata" || v === "sanitized" || v === "full") return v;
	return "sanitized";
}

function parseApiMode(raw: string | undefined): ApiMode {
	const v = raw?.trim().toLowerCase();
	if (v === "otel" || v === "v4") return "otel";
	return "ingestion";
}

function toHexId(raw: unknown, len: number): string {
	const clean = String(raw ?? "")
		.toLowerCase()
		.replace(/[^0-9a-f]/g, "");
	if (clean.length >= len) return clean.slice(0, len);
	return (clean + randomUUID().replace(/-/g, "")).slice(0, len);
}

function isoToUnixNano(iso: unknown): string {
	const ms = typeof iso === "string" ? Date.parse(iso) : NaN;
	const safeMs = Number.isFinite(ms) ? ms : Date.now();
	return String(BigInt(Math.trunc(safeMs)) * 1_000_000n);
}

function otlpAttr(key: string, value: unknown): Record<string, unknown> | null {
	if (value === undefined || value === null) return null;
	if (typeof value === "boolean") return { key, value: { boolValue: value } };
	if (typeof value === "number" && Number.isFinite(value)) {
		return Number.isInteger(value)
			? { key, value: { intValue: String(value) } }
			: { key, value: { doubleValue: value } };
	}
	if (Array.isArray(value)) {
		return {
			key,
			value: {
				arrayValue: {
					values: value.map((v) => ({ stringValue: String(v) })),
				},
			},
		};
	}
	const s = typeof value === "string" ? value : JSON.stringify(value);
	return { key, value: { stringValue: s } };
}

function buildOtlpPayload(events: IngestionEvent[]): Record<string, unknown> | null {
	const traceMeta = new Map<string, Record<string, unknown>>();
	for (const ev of events) {
		if (ev.type === "trace-create") {
			const tid = String(ev.body.id ?? "");
			if (tid) traceMeta.set(tid, { ...(traceMeta.get(tid) ?? {}), ...ev.body });
		}
	}

	const spans: Record<string, unknown>[] = [];
	const spanEvents = events.filter(
		(e) => e.type === "generation-create" || e.type === "span-create" || e.type === "span-update",
	);

	// Emit root trace span for each trace-create so trace-level input/output/tags/session always land in v4.
	for (const [rawTid, body] of traceMeta.entries()) {
		const traceId = toHexId(rawTid, 32);
		const rootSpanId = toHexId(rawTid, 16);
		const attrs: Record<string, unknown>[] = [];
		const push = (k: string, v: unknown) => {
			const a = otlpAttr(k, v);
			if (a) attrs.push(a);
		};
		push("langfuse.observation.type", "span");
		if (body.name) push("langfuse.trace.name", body.name);
		if (body.sessionId) push("langfuse.session.id", body.sessionId);
		if (Array.isArray(body.tags) && body.tags.length > 0) push("langfuse.trace.tags", body.tags);
		if (body.input !== undefined) push("langfuse.trace.input", body.input);
		if (body.output !== undefined) push("langfuse.trace.output", body.output);
		if (body.metadata && typeof body.metadata === "object") {
			for (const [mk, mv] of Object.entries(body.metadata as Record<string, unknown>)) {
				push(`langfuse.trace.metadata.${mk}`, mv);
			}
		}
		const tsNano = isoToUnixNano(body.timestamp);
		spans.push({
			traceId,
			spanId: rootSpanId,
			name: String(body.name ?? "pi:trace"),
			kind: 1,
			startTimeUnixNano: tsNano,
			endTimeUnixNano: tsNano,
			attributes: attrs,
		});
	}

	for (const ev of spanEvents) {
		const b = ev.body;
		const rawTid = String(b.traceId ?? "");
		if (!rawTid) continue;
		const traceId = toHexId(rawTid, 32);
		const spanId = toHexId(b.id ?? ev.id, 16);
		const parentSpanId = b.parentObservationId
			? toHexId(b.parentObservationId, 16)
			: traceMeta.has(rawTid)
				? toHexId(rawTid, 16)
				: undefined;
		const isGen = ev.type === "generation-create";
		const attrs: Record<string, unknown>[] = [];
		const push = (k: string, v: unknown) => {
			const a = otlpAttr(k, v);
			if (a) attrs.push(a);
		};
		push("langfuse.observation.type", isGen ? "generation" : "span");
		if (b.model) push("langfuse.observation.model.name", b.model);
		if (b.level) push("langfuse.observation.level", b.level);
		if (b.input !== undefined) push("langfuse.observation.input", b.input);
		if (b.output !== undefined) push("langfuse.observation.output", b.output);
		if (b.usageDetails && typeof b.usageDetails === "object") {
			push("langfuse.observation.usage_details", JSON.stringify(b.usageDetails));
		} else if (b.usage && typeof b.usage === "object") {
			const u = b.usage as Record<string, unknown>;
			const details: Record<string, number> = {};
			if (typeof u.input === "number") details.input = u.input;
			if (typeof u.output === "number") details.output = u.output;
			if (Object.keys(details).length > 0) push("langfuse.observation.usage_details", JSON.stringify(details));
		}
		if (b.usage && typeof (b.usage as Record<string, unknown>).totalCost === "number") {
			push(
				"langfuse.observation.cost_details",
				JSON.stringify({ total: (b.usage as Record<string, unknown>).totalCost }),
			);
		}
		if (b.metadata && typeof b.metadata === "object") {
			for (const [mk, mv] of Object.entries(b.metadata as Record<string, unknown>)) {
				push(`langfuse.observation.metadata.${mk}`, mv);
			}
		}
		const startNano = isoToUnixNano(b.startTime ?? ev.timestamp);
		const endNano = isoToUnixNano(b.endTime ?? b.startTime ?? ev.timestamp);
		spans.push({
			traceId,
			spanId,
			...(parentSpanId && parentSpanId !== spanId ? { parentSpanId } : {}),
			name: String(b.name ?? ev.type),
			kind: 1,
			startTimeUnixNano: startNano,
			endTimeUnixNano: endNano,
			attributes: attrs,
		});
	}

	if (spans.length === 0) return null;
	return {
		resourceSpans: [
			{
				resource: { attributes: [{ key: "service.name", value: { stringValue: "h2-workflow" } }] },
				scopeSpans: [{ scope: { name: "h2-workflow/langfuse-trace" }, spans }],
			},
		],
	};
}

function spoolDirForHost(host: string): string {
	const slug = host
		.toLowerCase()
		.replace(/^https?:\/\//, "")
		.replace(/[^a-z0-9.-]+/g, "-")
		.replace(/^-+|-+$/g, "")
		.slice(0, 48) || "default";
	return path.join(getAgentDir(), "langfuse-spool", slug);
}

const SPOOL_MAX_AGE_MS = 14 * 24 * 60 * 60 * 1000;

/** Drop spooled batches older than 14 days in every host's spool, including hosts no longer active. */
let lastSpoolPrune = 0;
function pruneStaleSpools(): void {
	if (Date.now() - lastSpoolPrune < 60 * 60 * 1000) return;
	lastSpoolPrune = Date.now();
	const root = path.join(getAgentDir(), "langfuse-spool");
	try {
		for (const slug of fs.readdirSync(root)) {
			const dir = path.join(root, slug);
			let names: string[];
			try {
				names = fs.readdirSync(dir);
			} catch {
				continue;
			}
			for (const name of names) {
				const full = path.join(dir, name);
				try {
					if (Date.now() - fs.statSync(full).mtimeMs > SPOOL_MAX_AGE_MS) fs.unlinkSync(full);
				} catch {
					// Ignore concurrent unlink
				}
			}
		}
	} catch {
		// No spool yet
	}
}

function appendSpool(host: string, batch: IngestionEvent[]): void {
	if (batch.length === 0) return;
	const dir = spoolDirForHost(host);
	try {
		fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
		const name = `${Date.now()}-${process.pid}-${randomUUID().slice(0, 8)}.json`;
		const tmp = path.join(dir, `.${name}.tmp`);
		const dst = path.join(dir, name);
		fs.writeFileSync(tmp, JSON.stringify(batch), { mode: 0o600 });
		fs.chmodSync(tmp, 0o600);
		fs.renameSync(tmp, dst);

		const files = fs
			.readdirSync(dir)
			.filter((f) => f.endsWith(".json") && !f.startsWith("."))
			.sort();
		if (files.length > MAX_SPOOL_LINES) {
			for (const old of files.slice(0, files.length - MAX_SPOOL_LINES)) {
				try {
					fs.unlinkSync(path.join(dir, old));
				} catch {
					// Ignore concurrent unlink
				}
			}
		}
	} catch {
		// Fail open
	}
}

function loadConfig(): LangfuseConfig {
	const envFile = path.join(getAgentDir(), "langfuse.env");
	const fileVars = parseEnvFile(envFile);

	const envHost = process.env.LANGFUSE_HOST?.trim() || process.env.LANGFUSE_BASE_URL?.trim();
	const envPk = process.env.LANGFUSE_PUBLIC_KEY?.trim();
	const envSk = process.env.LANGFUSE_SECRET_KEY?.trim();

	const hasEnvCreds = Boolean(envPk && envSk);
	const host = (envHost || fileVars.LANGFUSE_HOST || fileVars.LANGFUSE_BASE_URL || "http://localhost:3000").replace(
		/\/+$/,
		"",
	);
	const publicKey = hasEnvCreds ? envPk! : (fileVars.LANGFUSE_PUBLIC_KEY || "");
	const secretKey = hasEnvCreds ? envSk! : (fileVars.LANGFUSE_SECRET_KEY || "");
	const cfClientId = (process.env.CF_ACCESS_CLIENT_ID?.trim() || fileVars.CF_ACCESS_CLIENT_ID || "").trim();
	const cfClientSecret = (process.env.CF_ACCESS_CLIENT_SECRET?.trim() || fileVars.CF_ACCESS_CLIENT_SECRET || "").trim();
	const apiMode = parseApiMode(process.env.LANGFUSE_API_MODE || fileVars.LANGFUSE_API_MODE);
	const capture = parseCaptureMode(process.env.LANGFUSE_CAPTURE || fileVars.LANGFUSE_CAPTURE);

	const validKeys = publicKey.startsWith("pk-lf-") && secretKey.startsWith("sk-lf-");
	return {
		host,
		publicKey: validKeys ? publicKey : "",
		secretKey: validKeys ? secretKey : "",
		...(cfClientId && cfClientSecret ? { cfClientId, cfClientSecret } : {}),
		apiMode,
		capture,
		source: validKeys ? (hasEnvCreds ? "env" : "file") : "none",
	};
}

function inferSkillAndTask(promptText: string, cwd: string): { skillName: string; taskType: string } {
	const trimmed = promptText.trim();
	const skillCmd = trimmed.match(/^\/skill:([a-z0-9._-]+)/i);
	if (skillCmd) return { skillName: skillCmd[1].toLowerCase(), taskType: "skill" };

	const slashCmd = trimmed.match(/^\/([a-z0-9._-]+)/i);
	if (slashCmd) return { skillName: slashCmd[1].toLowerCase(), taskType: "workflow" };

	if (process.env.PI_LANGFUSE_AGENT_NAME) {
		return { skillName: `subagent:${process.env.PI_LANGFUSE_AGENT_NAME}`, taskType: "subagent" };
	}

	return { skillName: `pi:${path.basename(cwd) || "session"}`, taskType: "interactive" };
}

/** Subagent role names do not say which model family ran; the parent passes what actually did. */
function subagentModelMeta(): { model_family?: string; model_fallback?: boolean } {
	const family = process.env.PI_LANGFUSE_MODEL_FAMILY?.trim();
	if (!family) return {};
	return { model_family: family, model_fallback: process.env.PI_LANGFUSE_MODEL_FALLBACK === "1" };
}

function extractAssistantText(msg: AssistantMessage): string {
	const textParts: string[] = [];
	const toolCalls: string[] = [];
	for (const part of msg.content) {
		if (part.type === "text" && part.text.trim()) {
			textParts.push(part.text);
		} else if (part.type === "toolCall") {
			toolCalls.push(part.name);
		}
	}
	let out = textParts.join("\n").trim();
	if (toolCalls.length > 0) {
		const suffix = `[tool_calls: ${toolCalls.join(", ")}]`;
		out = out ? `${out}\n${suffix}` : suffix;
	}
	return out;
}

export default function (pi: ExtensionAPI) {
	let config = loadConfig();
	let enabled = process.env.LANGFUSE_DISABLE !== "1";
	let captureOverride: CaptureMode | null = null;
	let queue: IngestionEvent[] = [];
	let activeRun: ActiveRun | null = null;
	let workCtx: WorkContextEvent | null = null;
	let pendingPrompt = "";
	let lastTraceId: string | null = null;
	let sentCount = 0;
	let scoredCount = 0;
	let failedCount = 0;
	let lastError: string | null = null;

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

	const sendBatch = async (batch: IngestionEvent[]): Promise<boolean> => {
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
			const otlpPayload = buildOtlpPayload(batch);

			if (otlpPayload) {
				const res = await fetch(`${config.host}/api/public/otel/v1/traces`, {
					method: "POST",
					headers: { ...baseHeaders, "x-langfuse-ingestion-version": "4" },
					body: JSON.stringify(otlpPayload),
					signal: AbortSignal.timeout(FLUSH_TIMEOUT_MS),
				});
				if (!res.ok) {
					lastError = `OTLP HTTP ${res.status} ${res.statusText}`;
					return false;
				}
			}

			if (scoreEvents.length > 0) {
				const res = await fetch(`${config.host}/api/public/ingestion`, {
					method: "POST",
					headers: baseHeaders,
					body: JSON.stringify({ batch: scoreEvents }),
					signal: AbortSignal.timeout(FLUSH_TIMEOUT_MS),
				});
				if (!res.ok) {
					lastError = `Score HTTP ${res.status} ${res.statusText}`;
					return false;
				}
			}
			return true;
		}

		const res = await fetch(`${config.host}/api/public/ingestion`, {
			method: "POST",
			headers: baseHeaders,
			body: JSON.stringify({ batch }),
			signal: AbortSignal.timeout(FLUSH_TIMEOUT_MS),
		});
		if (!res.ok) {
			lastError = `HTTP ${res.status} ${res.statusText}`;
			return false;
		}
		return true;
	};

	const drainSpool = async (): Promise<void> => {
		pruneStaleSpools();
		const dir = spoolDirForHost(config.host);
		if (!fs.existsSync(dir)) return;
		let files: string[];
		try {
			files = fs
				.readdirSync(dir)
				.filter((f) => f.endsWith(".json") && !f.startsWith("."))
				.sort();
		} catch {
			return;
		}
		for (const file of files) {
			const fullPath = path.join(dir, file);
			let item: IngestionEvent[];
			try {
				const parsed = JSON.parse(fs.readFileSync(fullPath, "utf-8"));
				if (!Array.isArray(parsed) || parsed.length === 0) {
					try {
						fs.unlinkSync(fullPath);
					} catch {}
					continue;
				}
				item = parsed as IngestionEvent[];
			} catch {
				// Quarantine/remove corrupt spool file so it never blocks valid queued batches
				try {
					fs.unlinkSync(fullPath);
				} catch {}
				continue;
			}
			try {
				const ok = await sendBatch(item);
				if (ok) {
					sentCount += item.length;
					lastError = null;
					try {
						fs.unlinkSync(fullPath);
					} catch {}
				} else {
					break;
				}
			} catch (err) {
				lastError = err instanceof Error ? err.message : String(err);
				break;
			}
		}
	};

	const flush = async (): Promise<boolean> => {
		if (!isReady()) return true;
		await drainSpool();
		if (queue.length === 0) return true;
		const batch = queue;
		queue = [];

		try {
			const ok = await sendBatch(batch);
			if (ok) {
				sentCount += batch.length;
				lastError = null;
				return true;
			}
			failedCount += batch.length;
			appendSpool(config.host, batch);
			return false;
		} catch (err) {
			failedCount += batch.length;
			lastError = err instanceof Error ? err.message : String(err);
			appendSpool(config.host, batch);
			return false;
		}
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
		if (ev.command) commentParts.push(`cmd=${ev.command}`);
		if (ev.exitCode !== undefined) commentParts.push(`exit=${ev.exitCode}`);
		if (ev.detail) commentParts.push(redactText(clipText(ev.detail, 400)));

		enqueue("score-create", {
			id: randomUUID(),
			traceId,
			name: ev.gate,
			value: ev.passed ? 1 : 0,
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
		if (!isReady()) return;

		const now = new Date().toISOString();
		const parentTraceId = process.env.PI_LANGFUSE_TRACE_ID?.trim();
		const parentSpanId = process.env.PI_LANGFUSE_PARENT_SPAN_ID?.trim();
		const isChildSubagent = Boolean(parentTraceId);
		const traceId = parentTraceId || randomUUID();
		const subagentSpanId = isChildSubagent ? randomUUID() : undefined;

		const promptText = pendingPrompt;
		pendingPrompt = "";
		const { skillName, taskType } = inferSkillAndTask(promptText, ctx.cwd);
		const modelStr = ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : "";
		const project = path.basename(ctx.cwd) || "workspace";

		activeRun = {
			traceId,
			parentObservationId: subagentSpanId ?? parentSpanId,
			isChildSubagent,
			subagentSpanId,
			prevEnvTraceId: process.env.PI_LANGFUSE_TRACE_ID,
			prevEnvParentSpanId: process.env.PI_LANGFUSE_PARENT_SPAN_ID,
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
			toolCalls: 0,
			toolErrors: 0,
			toolStarts: new Map(),
		};

		lastTraceId = traceId;

		// Propagate trace context to any child `subagent` Pi processes spawned during this run
		process.env.PI_LANGFUSE_TRACE_ID = traceId;
		if (subagentSpanId) {
			process.env.PI_LANGFUSE_PARENT_SPAN_ID = subagentSpanId;
		}

		const work = resolveWork();
		if (isChildSubagent && subagentSpanId) {
			enqueue(
				"span-create",
				{
					id: subagentSpanId,
					traceId,
					...(parentSpanId ? { parentObservationId: parentSpanId } : {}),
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
		} else {
			enqueue(
				"trace-create",
				{
					id: traceId,
					timestamp: now,
					name: skillName,
					sessionId: ctx.sessionManager.getSessionId(),
					tags: buildTags(project, skillName),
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

		enqueue(
			"generation-create",
			{
				id: randomUUID(),
				traceId: activeRun.traceId,
				...(activeRun.parentObservationId ? { parentObservationId: activeRun.parentObservationId } : {}),
				name: `${activeRun.skillName}:turn-${activeRun.turns}`,
				model: modelStr,
				startTime: activeRun.turnStartedAt ?? now,
				endTime: now,
				output: formatPayload(assistantText, currentCapture()),
				level: msg.stopReason === "error" ? "ERROR" : "DEFAULT",
				...(msg.errorMessage ? { statusMessage: clipText(msg.errorMessage, 500) } : {}),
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
				metadata: {
					skill_name: activeRun.skillName,
					task_type: activeRun.taskType,
					provider: msg.provider,
					stopReason: msg.stopReason,
					cache_read: cacheRead,
					cache_creation: cacheWrite,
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

	pi.on("agent_settled", async (event, ctx) => {
		const run = activeRun;
		if (!run) return;
		activeRun = null;

		// Restore env so sibling/subsequent runs don't inherit a finished trace ID
		if (run.prevEnvTraceId === undefined) delete process.env.PI_LANGFUSE_TRACE_ID;
		else process.env.PI_LANGFUSE_TRACE_ID = run.prevEnvTraceId;
		if (run.prevEnvParentSpanId === undefined) delete process.env.PI_LANGFUSE_PARENT_SPAN_ID;
		else process.env.PI_LANGFUSE_PARENT_SPAN_ID = run.prevEnvParentSpanId;

		const now = new Date().toISOString();
		const project = path.basename(ctx.cwd) || "workspace";

		const work = resolveWork();
		if (run.isChildSubagent && run.subagentSpanId) {
			enqueue(
				"span-update",
				{
					id: run.subagentSpanId,
					traceId: run.traceId,
					endTime: now,
					output: formatPayload(run.lastAssistantText, currentCapture()),
					level: run.hasError || event.aborted ? "ERROR" : "DEFAULT",
					metadata: {
						skill_name: run.skillName,
						model: run.lastModel,
						turns: run.turns,
						aborted: event.aborted,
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
					name: run.skillName,
					sessionId: ctx.sessionManager.getSessionId(),
					tags: buildTags(project, run.skillName),
					output: formatPayload(run.lastAssistantText, currentCapture()),
					metadata: {
						skill_name: run.skillName,
						task_type: run.taskType,
						model: run.lastModel,
						provider: run.lastProvider,
						project,
						cwd: ctx.cwd,
						turns: run.turns,
						aborted: event.aborted,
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
			if (promptTokens > 0) {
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

		await flush();
	});

	pi.on("session_shutdown", async () => {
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
					config = loadConfig();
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
						config = loadConfig();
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
					config = loadConfig();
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
						...(commentParts.length > 0 ? { comment: commentParts.join(" ") } : {}),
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
