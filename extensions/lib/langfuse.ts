/** Pure helpers for extensions/langfuse-trace.ts: config, redaction, OTLP payload, spool files. */

import { randomUUID } from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import type { AssistantMessage } from "@earendil-works/pi-ai";

export type CaptureMode = "metadata" | "sanitized" | "full";
export type ApiMode = "ingestion" | "otel";

export interface LangfuseConfig {
	host: string;
	publicKey: string;
	secretKey: string;
	cfClientId?: string;
	cfClientSecret?: string;
	apiMode: ApiMode;
	capture: CaptureMode;
	source: "env" | "file" | "none";
}

export interface IngestionEvent {
	id: string;
	type: string;
	timestamp: string;
	body: Record<string, unknown>;
}


export const MAX_CHARS = 8000;
const MAX_SPOOL_LINES = 500;

const SECRET_PATTERNS: readonly RegExp[] = [
	/\b(?:sk|pk)-lf-[A-Za-z0-9_-]{8,}\b/g,
	/\bsk-(?:ant|proj|live|test)?-[A-Za-z0-9_-]{16,}\b/g,
	/\bgh[pousr]_[A-Za-z0-9]{20,}\b/g,
	/\bxox[baprs]-[A-Za-z0-9-]{10,}\b/g,
	/(Authorization\s*:\s*(?:Bearer|Basic)\s+)[^\s"']+/gi,
	/\b([A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|PASSWORD|SECRET)\s*=\s*)[^\s"'`]+/gi,
];

export function redactText(text: string): string {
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

export function clipText(text: string, maxChars = MAX_CHARS): string {
	if (text.length <= maxChars) return text;
	return `${text.slice(0, maxChars)}\n...[truncated ${text.length - maxChars} chars]`;
}

export function formatPayload(value: unknown, capture: CaptureMode): unknown {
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

export function parseEnvFile(filePath: string): Record<string, string> {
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

export function parseCaptureMode(raw: string | undefined): CaptureMode {
	const v = raw?.trim().toLowerCase();
	if (v === "metadata" || v === "sanitized" || v === "full") return v;
	return "sanitized";
}

export function parseApiMode(raw: string | undefined): ApiMode {
	const v = raw?.trim().toLowerCase();
	if (v === "otel" || v === "v4") return "otel";
	return "ingestion";
}

export function toHexId(raw: unknown, len: number): string {
	const clean = String(raw ?? "")
		.toLowerCase()
		.replace(/[^0-9a-f]/g, "");
	if (clean.length >= len) return clean.slice(0, len);
	return (clean + randomUUID().replace(/-/g, "")).slice(0, len);
}

export function isoToUnixNano(iso: unknown): string {
	const ms = typeof iso === "string" ? Date.parse(iso) : NaN;
	const safeMs = Number.isFinite(ms) ? ms : Date.now();
	return String(BigInt(Math.trunc(safeMs)) * 1_000_000n);
}

export function otlpAttr(key: string, value: unknown): Record<string, unknown> | null {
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

export function buildOtlpPayload(events: IngestionEvent[]): Record<string, unknown> | null {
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

export function spoolDirForHost(agentDir: string, host: string): string {
	const slug = host
		.toLowerCase()
		.replace(/^https?:\/\//, "")
		.replace(/[^a-z0-9.-]+/g, "-")
		.replace(/^-+|-+$/g, "")
		.slice(0, 48) || "default";
	return path.join(agentDir, "langfuse-spool", slug);
}

const SPOOL_MAX_AGE_MS = 14 * 24 * 60 * 60 * 1000;

/** Drop spooled batches older than 14 days in every host's spool, including hosts no longer active. */
export function pruneStaleSpools(agentDir: string, now = Date.now()): void {
	const root = path.join(agentDir, "langfuse-spool");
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
					if (now - fs.statSync(full).mtimeMs > SPOOL_MAX_AGE_MS) fs.unlinkSync(full);
				} catch {
					// Ignore concurrent unlink
				}
			}
		}
	} catch {
		// No spool yet
	}
}

export function appendSpool(agentDir: string, host: string, batch: IngestionEvent[]): void {
	if (batch.length === 0) return;
	const dir = spoolDirForHost(agentDir, host);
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

export function loadConfig(agentDir: string, env: NodeJS.ProcessEnv = process.env): LangfuseConfig {
	const envFile = path.join(agentDir, "langfuse.env");
	const fileVars = parseEnvFile(envFile);

	const envHost = env.LANGFUSE_HOST?.trim() || env.LANGFUSE_BASE_URL?.trim();
	const envPk = env.LANGFUSE_PUBLIC_KEY?.trim();
	const envSk = env.LANGFUSE_SECRET_KEY?.trim();

	const hasEnvCreds = Boolean(envPk && envSk);
	const host = (envHost || fileVars.LANGFUSE_HOST || fileVars.LANGFUSE_BASE_URL || "http://localhost:3000").replace(
		/\/+$/,
		"",
	);
	const publicKey = hasEnvCreds ? envPk! : (fileVars.LANGFUSE_PUBLIC_KEY || "");
	const secretKey = hasEnvCreds ? envSk! : (fileVars.LANGFUSE_SECRET_KEY || "");
	const cfClientId = (env.CF_ACCESS_CLIENT_ID?.trim() || fileVars.CF_ACCESS_CLIENT_ID || "").trim();
	const cfClientSecret = (env.CF_ACCESS_CLIENT_SECRET?.trim() || fileVars.CF_ACCESS_CLIENT_SECRET || "").trim();
	const apiMode = parseApiMode(env.LANGFUSE_API_MODE || fileVars.LANGFUSE_API_MODE);
	const capture = parseCaptureMode(env.LANGFUSE_CAPTURE || fileVars.LANGFUSE_CAPTURE);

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

export function inferSkillAndTask(promptText: string, cwd: string): { skillName: string; taskType: string } {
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
export function subagentModelMeta(): { model_family?: string; model_fallback?: boolean } {
	const family = process.env.PI_LANGFUSE_MODEL_FAMILY?.trim();
	if (!family) return {};
	return { model_family: family, model_fallback: process.env.PI_LANGFUSE_MODEL_FALLBACK === "1" };
}

export function extractAssistantText(msg: AssistantMessage): string {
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
