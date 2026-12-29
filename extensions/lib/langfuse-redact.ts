/** Redaction and clipping helpers for Langfuse payloads and status messages. */

export type CaptureMode = "metadata" | "sanitized" | "full";

export const MAX_CHARS = 8000;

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
