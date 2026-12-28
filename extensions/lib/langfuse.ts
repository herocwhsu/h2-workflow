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

// Redaction runs on raw text: formatPayload redacts string leaves before JSON.stringify, so escapes never hide a match.
// "sanitized" capture prefers over-redacting (e.g. `token = next()` in code) to leaking; "full" keeps everything.
// Name-based patterns start only where an identifier starts ((?<![\w.-])), which keeps them linear on long runs.
const SECRET_WORD = String.raw`(?:api[_-]?key|apikey|secret|token|passw(?:or)?d|passphrase|credentials?|authorization|private[_-]?key|access[_-]?key|signing[_-]?key|encryption[_-]?key|cookie|session[_-]?id)(?-i:(?![a-z]))`;
const SECRET_WORD_RE = new RegExp(SECRET_WORD, "i");
const SHORT_SECRET_SUFFIX_RE = /(?:^|[_.-])_?(?:pass|pwd|auths?)$/i;
const SECRET_FIELD = {
	test: (name: string): boolean => SECRET_WORD_RE.test(name) || SHORT_SECRET_SUFFIX_RE.test(name),
};
const NOT_REDACTED = String.raw`(?!(?:\w+\s+)?<REDACTED>(?:$|[\s"',;)}&\]\\]))`;

interface SecretPattern {
	re: RegExp;
	/** Extra check on the match, for patterns a regex alone cannot keep linear. */
	keep?: (match: string) => boolean;
}

interface NameValuePattern {
	/** Matches key + separator prefix; group 1 holds the identifier name. */
	head: RegExp;
	/** Sticky (`y`) value pattern matched at head's end only when SECRET_FIELD matches. */
	value: RegExp;
}

const SECRET_PATTERNS: readonly SecretPattern[] = [
	{ re: /-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|$)/g },
	{ re: /\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}/g },
	{ re: /\b(?:sk|pk)-lf-[A-Za-z0-9_-]{8,}/g },
	{ re: /\bsk-[A-Za-z0-9_-]{16,}/g, keep: (m) => !/[A-Za-z0-9_]{16}/.test(m.slice(3)) },
	{ re: /\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}/g },
	{ re: /\bgithub_pat_[A-Za-z0-9_]{20,}/g },
	{ re: /\bgh[pousr]_[A-Za-z0-9]{20,}/g },
	{ re: /\bglpat-[A-Za-z0-9_-]{20,}/g },
	{ re: /\bnpm_[A-Za-z0-9]{30,}/g },
	{ re: /\bxox[abeprs]-[A-Za-z0-9-]{10,}/g },
	{ re: /\bxapp-[A-Za-z0-9-]{10,}/g },
	{ re: /\bAIza[0-9A-Za-z_-]{30,}/g },
	{ re: /\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g },
	{ re: /((?<![a-z0-9+.-])[a-z][a-z0-9+.-]*:\/\/[^\s:/@]*:)[^\s@/]+(?=@)/gi },
	{ re: /([?&](?:key|api[_-]?key|token|access[_-]?token|auth|sig|signature|secret|client[_-]?secret|password)=)[^&\s#"']+/gi },
	{ re: /((?:Proxy-)?Authorization["']?\s*:\s*["']?(?:(?:Bearer|Basic|Token|Digest)\s+)?)[^\s"']+/gi },
	{ re: /((?:Set-)?Cookie["']?\s*:\s*["']?)[^\r\n"']+/gi },
	{ re: /(\bBearer\s+)(?=[A-Za-z0-9._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{12,}/gi },
	{ re: /(\bmachine[ \t]+\S+[ \t][^\n]{0,256}?\bpassword[ \t]+)\S+/gi },
	{ re: /(\s(?:-u|--user)\s+["']?[^\s:"'`]+:)[^\s"']+/g },
];

const XML_TAG_HEAD_RE = /<([\w.-]+)>/gi;

// Two-stage scanning: match only key+separator first, then sticky-match the value iff the key is secret.
// Skipping a non-secret key resumes right after its separator so nested secrets (`Error: password=...`) are never masked,
// while staying O(n) on repeated non-secret prefixes (`a:a:a:...`).
const NAME_VALUE_PATTERNS: readonly NameValuePattern[] = [
	{
		head: /name:[ \t]*["']?(?<![\w.-])([\w.-]+)["']?[ \t]*\r?\n[ \t]*(?:-[ \t]+)?value:[ \t]*/gi,
		value: new RegExp(String.raw`${NOT_REDACTED}\S[^\n]*`, "yi"),
	},
	{
		head: /^[ \t]*(?:-[ \t]+)?["']?([\w.-]+)["']?[ \t]*:[ \t]*/gim,
		value: new RegExp(String.raw`(?![|>{\[])${NOT_REDACTED}\S[^\n]*`, "yi"),
	},
	{
		head: /(?<![\w.-])([\w.-]+)["']?\s*[:=](?!=)\s*"/gi,
		value: new RegExp(String.raw`${NOT_REDACTED}(?:\\.|[^"\\\n])+(?=")`, "yi"),
	},
	{
		head: /(?<![\w.-])([\w.-]+)["']?\s*[:=](?!=)\s*'/gi,
		value: new RegExp(String.raw`${NOT_REDACTED}(?:\\.|[^'\\\n])+(?=')`, "yi"),
	},
	{
		head: /(?<![\w.-])([\w.-]+)["']?[ \t]*[:=](?!=)[ \t]*/gi,
		value: new RegExp(String.raw`${NOT_REDACTED}[^\s"'\`;&,)}\]]+`, "yi"),
	},
	{
		// Indented next-line unquoted scalar (allows blank lines; unindented next lines stay untouched
		// so empty env vars like `API_KEY=\nNODE_ENV=production` do not swallow the following assignment).
		// Skip structural child keys (`key: val` or `key=val`), while still redacting base64 `==` and `a:b`.
		head: /(?<![\w.-])([\w.-]+)["']?[ \t]*[:=](?!=)(?:[ \t]*\r?\n)+[ \t]+/gi,
		value: new RegExp(
			String.raw`(?!["']?[\w.-]+["']?[ \t]*(?::(?=\s|$)|=(?![=\s"',;)}\]]|$)))${NOT_REDACTED}[^\s"'\`;&,)}\]]+`,
			"yi",
		),
	},
	{
		head: /(?<!\\)\\+"([\w.-]+)\\+"\s*:\s*\\+"/gi,
		value: new RegExp(String.raw`${NOT_REDACTED}[^"\\]+`, "yi"),
	},
];
/** Enough slack past a clip limit that a secret starting before the limit is redacted whole. */
const REDACT_MARGIN = 4096;
const MAX_DEPTH = 64;

function redactXmlTags(text: string): string {
	XML_TAG_HEAD_RE.lastIndex = 0;
	let parts: string[] | null = null;
	let last = 0;
	let m: RegExpExecArray | null;
	while ((m = XML_TAG_HEAD_RE.exec(text)) !== null) {
		const prefixEnd = XML_TAG_HEAD_RE.lastIndex;
		const name = m[1];
		if (SECRET_FIELD.test(name)) {
			const closeStart = text.indexOf("<", prefixEnd);
			const closing = `</${name}>`;
			if (
				closeStart > prefixEnd &&
				text.slice(closeStart, closeStart + closing.length).toLowerCase() === closing.toLowerCase()
			) {
				if (!parts) parts = [];
				parts.push(text.slice(last, prefixEnd), "<REDACTED>");
				last = closeStart;
				XML_TAG_HEAD_RE.lastIndex = closeStart + closing.length;
			}
		}
	}
	if (!parts) return text;
	parts.push(text.slice(last));
	return parts.join("");
}

function redactNameValues(text: string, { head, value }: NameValuePattern): string {
	head.lastIndex = 0;
	let parts: string[] | null = null;
	let last = 0;
	let m: RegExpExecArray | null;
	while ((m = head.exec(text)) !== null) {
		const prefixEnd = head.lastIndex;
		if (SECRET_FIELD.test(m[1])) {
			value.lastIndex = prefixEnd;
			const vm = value.exec(text);
			if (vm) {
				if (!parts) parts = [];
				parts.push(text.slice(last, prefixEnd), "<REDACTED>");
				last = value.lastIndex;
				head.lastIndex = value.lastIndex;
			}
		}
	}
	if (!parts) return text;
	parts.push(text.slice(last));
	return parts.join("");
}

export function redactText(text: string): string {
	let out = text;
	for (const { re, keep } of SECRET_PATTERNS) {
		out = out.replace(re, (match, ...args) => {
			if (keep?.(match)) return match;
			// When a regex has a capture group, args[0] is the captured prefix string;
			// otherwise args[0] is the numeric match offset.
			const prefix = typeof args[0] === "string" ? args[0] : "";
			return `${prefix}<REDACTED>`;
		});
	}
	out = redactXmlTags(out);
	for (const pat of NAME_VALUE_PATTERNS) {
		out = redactNameValues(out, pat);
	}
	return out;
}

/** A cut through the text can split a secret so no pattern matches it; this much is dropped before the cut. */
const UNSAFE_TAIL = 1024;

/**
 * Redact at most `limit` chars. When the text is cut, the last UNSAFE_TAIL chars of the redacted result go too,
 * since they may hold half a secret; earlier redactions can shrink the text, so this is measured after redacting.
 */
function redactWindow(text: string, limit: number): string {
	if (text.length <= limit) return redactText(text);
	const redacted = redactText(text.slice(0, limit));
	return redacted.slice(0, Math.max(0, redacted.length - UNSAFE_TAIL));
}

export function clipText(text: string, maxChars = MAX_CHARS): string {
	if (text.length <= maxChars) return text;
	return `${text.slice(0, maxChars)}\n...[truncated ${text.length - maxChars} chars]`;
}

/** Redact, then clip; text far past the limit is dropped first so huge outputs stay cheap. */
export function redactClip(text: string, maxChars = MAX_CHARS): string {
	const redacted = redactWindow(text, maxChars + REDACT_MARGIN);
	if (text.length <= maxChars && redacted.length <= maxChars) return redacted;
	return `${redacted.slice(0, maxChars)}\n...[truncated ${Math.max(0, text.length - maxChars)} chars]`;
}

/**
 * Redact every string in a JSON-like value; anything under a secret-named key is dropped whole.
 * Stops walking once about `maxChars + REDACT_MARGIN` chars are covered, since the caller clips there.
 */
export function redactValue(value: unknown, maxChars = MAX_CHARS): unknown {
	let budget = maxChars + REDACT_MARGIN;
	const stack = new Set<object>();
	const walk = (v: unknown, depth: number, secret: boolean): unknown => {
		if (typeof v === "string") {
			const limit = Math.max(0, budget);
			budget -= v.length + 2;
			if (secret) return "<REDACTED>";
			const out = redactWindow(v, limit);
			return v.length > limit ? `${out}\n...[truncated ${v.length - out.length} chars]` : out;
		}
		if (typeof v === "bigint") return walk(v.toString(), depth, secret);
		if (v === null || typeof v !== "object") {
			budget -= 6;
			return secret && v !== undefined && typeof v !== "function" && typeof v !== "symbol" ? "<REDACTED>" : v;
		}
		if (stack.has(v)) return "[circular]";
		if (depth >= MAX_DEPTH) return "[too deep]";
		const json = (v as { toJSON?: () => unknown }).toJSON;
		if (typeof json === "function") return walk(json.call(v), depth + 1, secret);
		stack.add(v);
		try {
			if (Array.isArray(v)) {
				const out: unknown[] = [];
				for (const item of v) {
					if (budget <= 0) {
						out.push("[clipped]");
						break;
					}
					out.push(walk(item, depth + 1, secret));
				}
				return out;
			}
			const out: Record<string, unknown> = {};
			for (const [k, item] of Object.entries(v)) {
				if (budget <= 0) {
					out["[clipped]"] = true;
					break;
				}
				budget -= k.length + 4;
				out[redactText(k)] = walk(item, depth + 1, secret || SECRET_FIELD.test(k));
			}
			return out;
		} finally {
			stack.delete(v);
		}
	};
	return walk(value, 0, false);
}

function stringify(value: unknown): string {
	if (typeof value === "string") return value;
	try {
		return JSON.stringify(value) ?? String(value);
	} catch {
		return String(value);
	}
}

export function formatPayload(value: unknown, capture: CaptureMode): unknown {
	if (value === undefined || value === null) return undefined;
	if (capture === "metadata") {
		if (typeof value === "string") return { length: value.length };
		try {
			const serialized = JSON.stringify(value);
			return serialized === undefined ? { type: typeof value } : { bytes: serialized.length };
		} catch {
			return { type: typeof value };
		}
	}
	if (capture === "full") return clipText(stringify(value));
	if (typeof value === "string") return redactClip(value);
	try {
		return clipText(stringify(redactValue(value)));
	} catch {
		// Fail closed: a value that cannot be walked (throwing getter, revoked proxy) is not sent.
		return "[unserializable]";
	}
}

export function formatStatusMessage(value: unknown, capture: CaptureMode, maxChars = 500): string | undefined {
	if (value === undefined || value === null || capture === "metadata") return undefined;
	if (typeof value === "string") {
		const trimmed = value.trim();
		if (!trimmed) return undefined;
		return capture === "sanitized" ? redactClip(trimmed, maxChars) : clipText(trimmed, maxChars);
	}
	try {
		const payload = capture === "sanitized" ? redactValue(value, maxChars) : value;
		const text = stringify(payload).trim();
		if (!text) return undefined;
		return clipText(text, maxChars);
	} catch {
		return "[unserializable]";
	}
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

export interface OtlpTraceContext {
	name?: string;
	sessionId?: string;
	tags?: string[];
}

export function parseStringArrayEnv(raw: string | undefined): string[] | undefined {
	if (!raw?.trim()) return undefined;
	try {
		const parsed: unknown = JSON.parse(raw);
		if (Array.isArray(parsed) && parsed.length > 0 && parsed.every((item) => typeof item === "string")) {
			return parsed;
		}
	} catch {
		// Invalid JSON env value
	}
	return undefined;
}

export function isPermanentHttpStatus(status: number): boolean {
	return status === 400 || status === 404 || status === 413 || status === 422;
}

export interface IngestionCheckResult {
	error: string | null;
	retryEvents: IngestionEvent[];
	droppedCount: number;
}

export function inspectIngestionResponse(
	status: number,
	bodyText: string,
	batch: IngestionEvent[],
): IngestionCheckResult {
	if (!bodyText.trim()) return { error: null, retryEvents: [], droppedCount: 0 };
	let parsed: unknown;
	try {
		parsed = JSON.parse(bodyText);
	} catch {
		return {
			error: `Non-JSON response (HTTP ${status}): ${bodyText.slice(0, 120)}`,
			retryEvents: batch,
			droppedCount: 0,
		};
	}
	if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
		return {
			error: `Invalid ingestion response object (HTTP ${status}): ${bodyText.slice(0, 120)}`,
			retryEvents: batch,
			droppedCount: 0,
		};
	}
	if ("errors" in parsed) {
		const errors = (parsed as { errors?: unknown }).errors;
		if (errors !== undefined && errors !== null) {
			if (!Array.isArray(errors)) {
				return {
					error: `HTTP ${status}: invalid ingestion errors field: ${JSON.stringify(errors).slice(0, 120)}`,
					retryEvents: batch,
					droppedCount: 0,
				};
			}
			if (errors.length > 0) {
				const error = `HTTP ${status}: ${errors.length} ingestion error(s): ${JSON.stringify(errors[0]).slice(0, 200)}`;
				const byId = new Set(batch.map((e) => e.id));
				const retryIds = new Set<string>();
				const permanentIds = new Set<string>();
				let unmapped = false;
				let allPermanent = true;
				for (const item of errors) {
					const obj = item && typeof item === "object" && !Array.isArray(item)
						? (item as { id?: unknown; status?: unknown })
						: null;
					const itemStatus = typeof obj?.status === "number" ? obj.status : undefined;
					const perm = itemStatus !== undefined && isPermanentHttpStatus(itemStatus);
					if (!perm) allPermanent = false;
					if (typeof obj?.id === "string" && byId.has(obj.id)) {
						if (perm) permanentIds.add(obj.id);
						else retryIds.add(obj.id);
					} else {
						unmapped = true;
					}
				}
				if (!unmapped) {
					const retryEvents = batch.filter((e) => retryIds.has(e.id));
					let droppedCount = 0;
					for (const id of permanentIds) {
						if (!retryIds.has(id)) droppedCount += 1;
					}
					return { error, retryEvents, droppedCount };
				}
				return allPermanent
					? { error, retryEvents: [], droppedCount: batch.length }
					: { error, retryEvents: batch, droppedCount: 0 };
			}
		}
	}
	return { error: null, retryEvents: [], droppedCount: 0 };
}

export function checkIngestionResponse(status: number, bodyText: string): string | null {
	return inspectIngestionResponse(status, bodyText, []).error;
}

export interface OtlpCheckResult {
	error: string | null;
	retryable: boolean;
	rejectedCount: number;
}

export function inspectOtlpResponse(status: number, bodyText: string): OtlpCheckResult {
	if (!bodyText.trim()) return { error: null, retryable: false, rejectedCount: 0 };
	let parsed: unknown;
	try {
		parsed = JSON.parse(bodyText);
	} catch {
		return { error: `OTLP non-JSON response (HTTP ${status}): ${bodyText.slice(0, 120)}`, retryable: true, rejectedCount: 0 };
	}
	if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
		return { error: `OTLP invalid response object (HTTP ${status}): ${bodyText.slice(0, 120)}`, retryable: true, rejectedCount: 0 };
	}
	if ("partialSuccess" in parsed) {
		const ps = (parsed as { partialSuccess?: unknown }).partialSuccess;
		if (ps !== undefined && ps !== null && (typeof ps !== "object" || Array.isArray(ps))) {
			return { error: `OTLP invalid partialSuccess field: ${JSON.stringify(ps).slice(0, 120)}`, retryable: true, rejectedCount: 0 };
		}
		if (ps && typeof ps === "object" && !Array.isArray(ps) && "rejectedSpans" in ps) {
			const raw = (ps as { rejectedSpans?: unknown; errorMessage?: unknown }).rejectedSpans;
			if (raw !== undefined && raw !== null) {
				let rejected: number;
				if (typeof raw === "number") {
					rejected = raw;
				} else if (typeof raw === "string" && /^\d+$/.test(raw.trim())) {
					rejected = Number(raw.trim());
				} else {
					return { error: `OTLP invalid rejectedSpans value: ${String(raw)}`, retryable: true, rejectedCount: 0 };
				}
				if (!Number.isInteger(rejected) || rejected < 0) {
					return { error: `OTLP invalid rejectedSpans value: ${String(raw)}`, retryable: true, rejectedCount: 0 };
				}
				if (rejected > 0) {
					const errMsg = (ps as { errorMessage?: unknown }).errorMessage;
					const detail = errMsg ? ` (${String(errMsg)})` : "";
					// Per OTLP/HTTP spec, partialSuccess MUST NOT be retried.
					return {
						error: `OTLP partial failure: ${rejected} span(s) rejected${detail}`,
						retryable: false,
						rejectedCount: rejected,
					};
				}
			}
		}
	}
	return { error: null, retryable: false, rejectedCount: 0 };
}

export function checkOtlpResponse(status: number, bodyText: string): string | null {
	return inspectOtlpResponse(status, bodyText).error;
}

function parseIsoNano(iso: unknown): bigint | null {
	if (typeof iso !== "string") return null;
	const ms = Date.parse(iso);
	if (!Number.isFinite(ms)) return null;
	return BigInt(Math.trunc(ms)) * 1_000_000n;
}

function definedEntries(obj: Record<string, unknown>): Record<string, unknown> {
	const out: Record<string, unknown> = {};
	for (const [k, v] of Object.entries(obj)) {
		if (v !== undefined) out[k] = v;
	}
	return out;
}

function shallowMergeMetadata(prev: unknown, next: unknown): unknown {
	if (prev && typeof prev === "object" && next && typeof next === "object") {
		return { ...(prev as Record<string, unknown>), ...(next as Record<string, unknown>) };
	}
	return next ?? prev;
}

export function buildOtlpPayload(
	events: IngestionEvent[],
	traceContext?: OtlpTraceContext,
): Record<string, unknown> | null {
	const traceMeta = new Map<string, Record<string, unknown>>();
	const traceBounds = new Map<string, { start: bigint; end: bigint }>();
	const recordBound = (rawTid: string, start: bigint | null, end: bigint | null) => {
		const cur = traceBounds.get(rawTid);
		const lo = start ?? end;
		const hi = end ?? start;
		if (lo === null || hi === null) return;
		if (!cur) {
			traceBounds.set(rawTid, { start: lo, end: hi > lo ? hi : lo });
			return;
		}
		if (lo < cur.start) cur.start = lo;
		if (hi > cur.end) cur.end = hi;
	};

	for (const ev of events) {
		if (ev.type === "trace-create") {
			const tid = String(ev.body.id ?? "");
			if (!tid) continue;
			const prev = traceMeta.get(tid) ?? {};
			const metadata = shallowMergeMetadata(prev.metadata, ev.body.metadata);
			traceMeta.set(tid, {
				...prev,
				...definedEntries(ev.body),
				...(metadata !== undefined ? { metadata } : {}),
			});
			const outerNano = parseIsoNano(ev.timestamp);
			const bodyStart = parseIsoNano(ev.body.timestamp);
			const bodyEnd = parseIsoNano(ev.body.endTime);
			if (bodyStart !== null) recordBound(tid, bodyStart, bodyStart);
			if (bodyEnd !== null) recordBound(tid, bodyEnd, bodyEnd);
			if (outerNano !== null) recordBound(tid, outerNano, outerNano);
		}
	}

	type SpanEntry = {
		obsId: string;
		isGen: boolean;
		body: Record<string, unknown>;
		timestamp: string;
		updateTimestamp?: string;
		type: string;
	};
	const childEntries: SpanEntry[] = [];
	const mergedSpans = new Map<string, SpanEntry>();

	for (const ev of events) {
		if (ev.type !== "generation-create" && ev.type !== "span-create" && ev.type !== "span-update") continue;
		const b = ev.body;
		const rawTid = String(b.traceId ?? "");
		if (!rawTid) continue;

		const obsId = String(b.id ?? ev.id);
		if (ev.type === "generation-create") {
			childEntries.push({ obsId, isGen: true, body: b, timestamp: ev.timestamp, type: ev.type });
			continue;
		}

		const key = `${rawTid}\0${obsId}`;
		const existing = mergedSpans.get(key);
		if (!existing) {
			const entry: SpanEntry = {
				obsId,
				isGen: false,
				type: "span-create",
				timestamp: ev.timestamp,
				...(ev.type === "span-update" ? { updateTimestamp: ev.timestamp } : {}),
				body: {
					...b,
					...(b.metadata && typeof b.metadata === "object"
						? { metadata: { ...(b.metadata as Record<string, unknown>) } }
						: {}),
				},
			};
			mergedSpans.set(key, entry);
			childEntries.push(entry);
			continue;
		}

		const prev = existing.body;
		const nextMeta = shallowMergeMetadata(prev.metadata, b.metadata);
		if (ev.type === "span-update") {
			existing.updateTimestamp = ev.timestamp;
			existing.body = {
				...b,
				...prev,
				...(prev.name !== undefined ? { name: prev.name } : {}),
				...(prev.startTime !== undefined ? { startTime: prev.startTime } : {}),
				...(prev.parentObservationId !== undefined ? { parentObservationId: prev.parentObservationId } : {}),
				...(prev.input !== undefined ? { input: prev.input } : {}),
				...(prev.model !== undefined ? { model: prev.model } : {}),
				...(b.endTime !== undefined ? { endTime: b.endTime } : {}),
				...(b.output !== undefined ? { output: b.output } : {}),
				...(b.level !== undefined ? { level: b.level } : {}),
				...(b.statusMessage !== undefined ? { statusMessage: b.statusMessage } : {}),
				...(nextMeta !== undefined ? { metadata: nextMeta } : {}),
			};
		} else {
			existing.timestamp = ev.timestamp;
			existing.body = {
				...prev,
				...b,
				...(prev.endTime !== undefined ? { endTime: prev.endTime } : {}),
				...(prev.output !== undefined ? { output: prev.output } : {}),
				...(prev.level !== undefined ? { level: prev.level } : {}),
				...(prev.statusMessage !== undefined ? { statusMessage: prev.statusMessage } : {}),
				...(shallowMergeMetadata(b.metadata, prev.metadata) !== undefined
					? { metadata: shallowMergeMetadata(b.metadata, prev.metadata) }
					: {}),
			};
		}
	}

	const childSpans: Record<string, unknown>[] = [];
	for (const entry of childEntries) {
		const b = entry.body;
		const rawTid = String(b.traceId ?? "");
		const traceId = toHexId(rawTid, 32);
		const spanId = toHexId(entry.obsId, 16);
		const parentSpanId = b.parentObservationId
			? toHexId(b.parentObservationId, 16)
			: traceMeta.has(rawTid)
				? toHexId(rawTid, 16)
				: undefined;
		const tm = traceMeta.get(rawTid);
		const traceName = tm?.name ?? traceContext?.name;
		const sessionId = tm?.sessionId ?? traceContext?.sessionId;
		const tmTags = Array.isArray(tm?.tags) && tm.tags.length > 0 ? tm.tags : undefined;
		const ctxTags = Array.isArray(traceContext?.tags) && traceContext.tags.length > 0 ? traceContext.tags : undefined;
		const tags = tmTags ?? ctxTags;

		const attrs: Record<string, unknown>[] = [];
		const push = (k: string, v: unknown) => {
			const a = otlpAttr(k, v);
			if (a) attrs.push(a);
		};
		push("langfuse.observation.type", entry.isGen ? "generation" : "span");
		if (traceName) push("langfuse.trace.name", traceName);
		if (sessionId) push("langfuse.session.id", sessionId);
		if (tags) push("langfuse.trace.tags", tags);
		if (b.model) push("langfuse.observation.model.name", b.model);
		if (b.level) push("langfuse.observation.level", b.level);
		if (b.statusMessage) push("langfuse.observation.status_message", b.statusMessage);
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
		const startNano = isoToUnixNano(b.startTime ?? entry.timestamp);
		const rawEndNano = isoToUnixNano(b.endTime ?? entry.updateTimestamp ?? b.startTime ?? entry.timestamp);
		const endNano = BigInt(rawEndNano) < BigInt(startNano) ? startNano : rawEndNano;
		recordBound(rawTid, BigInt(startNano), BigInt(endNano));
		childSpans.push({
			traceId,
			spanId,
			...(parentSpanId && parentSpanId !== spanId ? { parentSpanId } : {}),
			name: String(b.name ?? entry.type),
			kind: 1,
			startTimeUnixNano: startNano,
			endTimeUnixNano: endNano,
			...(b.level === "ERROR"
				? { status: { code: 2, ...(b.statusMessage ? { message: String(b.statusMessage) } : {}) } }
				: {}),
			attributes: attrs,
		});
	}

	const spans: Record<string, unknown>[] = [];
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
		const bounds = traceBounds.get(rawTid);
		const fallbackNano = isoToUnixNano(body.timestamp);
		const startNano = bounds ? String(bounds.start) : fallbackNano;
		const endNano = bounds ? String(bounds.end > bounds.start ? bounds.end : bounds.start) : fallbackNano;
		spans.push({
			traceId,
			spanId: rootSpanId,
			name: String(body.name ?? "pi:trace"),
			kind: 1,
			startTimeUnixNano: startNano,
			endTimeUnixNano: endNano,
			attributes: attrs,
		});
	}

	spans.push(...childSpans);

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

export interface SpoolEntry {
	events: IngestionEvent[];
	traceContext?: OtlpTraceContext;
}

function sanitizeTraceContext(raw: unknown): OtlpTraceContext | undefined {
	if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
	const r = raw as Record<string, unknown>;
	const name = typeof r.name === "string" && r.name ? r.name : undefined;
	const sessionId = typeof r.sessionId === "string" && r.sessionId ? r.sessionId : undefined;
	const tags =
		Array.isArray(r.tags) && r.tags.length > 0 && r.tags.every((t) => typeof t === "string")
			? (r.tags as string[])
			: undefined;
	if (!name && !sessionId && !tags) return undefined;
	return {
		...(name ? { name } : {}),
		...(sessionId ? { sessionId } : {}),
		...(tags ? { tags } : {}),
	};
}

function isValidIngestionEvent(item: unknown): item is IngestionEvent {
	if (!item || typeof item !== "object" || Array.isArray(item)) return false;
	const rec = item as Record<string, unknown>;
	return (
		typeof rec.type === "string" &&
		rec.type.length > 0 &&
		Boolean(rec.body) &&
		typeof rec.body === "object" &&
		!Array.isArray(rec.body)
	);
}

export function parseSpoolEntry(parsed: unknown): SpoolEntry | null {
	if (Array.isArray(parsed)) {
		return parsed.length > 0 && parsed.every(isValidIngestionEvent)
			? { events: parsed }
			: null;
	}
	if (parsed && typeof parsed === "object" && Array.isArray((parsed as { events?: unknown }).events)) {
		const events = (parsed as { events: unknown[] }).events;
		if (events.length === 0 || !events.every(isValidIngestionEvent)) return null;
		const traceContext = sanitizeTraceContext((parsed as { traceContext?: unknown }).traceContext);
		return {
			events,
			...(traceContext ? { traceContext } : {}),
		};
	}
	return null;
}

export function serializeSpoolEntry(batch: IngestionEvent[], traceContext?: OtlpTraceContext): string {
	const cleanCtx = sanitizeTraceContext(traceContext);
	return cleanCtx ? JSON.stringify({ events: batch, traceContext: cleanCtx }) : JSON.stringify(batch);
}

const CONTEXT_SPOOL_SUFFIX = ".json.v2";

export function isSpoolFile(name: string): boolean {
	return !name.startsWith(".") && (name.endsWith(".json") || name.endsWith(CONTEXT_SPOOL_SUFFIX));
}

export function appendSpool(
	agentDir: string,
	host: string,
	batch: IngestionEvent[],
	traceContext?: OtlpTraceContext,
): void {
	if (batch.length === 0) return;
	const dir = spoolDirForHost(agentDir, host);
	try {
		fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
		// Older sessions delete object entries when draining .json files.
		const suffix = traceContext ? CONTEXT_SPOOL_SUFFIX : ".json";
		const name = `${Date.now()}-${process.pid}-${randomUUID().slice(0, 8)}${suffix}`;
		const tmp = path.join(dir, `.${name}.tmp`);
		const dst = path.join(dir, name);
		fs.writeFileSync(tmp, serializeSpoolEntry(batch, traceContext), { mode: 0o600 });
		fs.chmodSync(tmp, 0o600);
		fs.renameSync(tmp, dst);

		const files = fs
			.readdirSync(dir)
			.filter(isSpoolFile)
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

const AGY_BRIDGE_TOOL_PREFIXES = ["agy-replay-", "pi-bridge-", "agy-native-"] as const;

export function isAgyBridgeToolHop(msg: AssistantMessage): boolean {
	if (msg.provider !== "antigravity" || msg.stopReason !== "toolUse") return false;
	if (msg.errorMessage) return false;
	if (!msg.usage) return false;
	if (
		(msg.usage.input ?? 0) !== 0 ||
		(msg.usage.output ?? 0) !== 0 ||
		(msg.usage.cacheRead ?? 0) !== 0 ||
		(msg.usage.cacheWrite ?? 0) !== 0 ||
		(msg.usage.totalTokens ?? 0) !== 0 ||
		(msg.usage.cost?.total ?? 0) !== 0
	) {
		return false;
	}
	let toolCallCount = 0;
	for (const part of msg.content) {
		if (part.type === "text" && part.text.trim().length > 0) return false;
		if (part.type === "thinking" && part.thinking.trim().length > 0) return false;
		if (part.type === "toolCall") {
			if (typeof part.id !== "string" || !AGY_BRIDGE_TOOL_PREFIXES.some((p) => part.id.startsWith(p) && part.id.length > p.length)) {
				return false;
			}
			toolCallCount += 1;
		}
	}
	return toolCallCount > 0;
}
