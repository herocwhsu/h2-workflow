/** Replace key-like tokens before error text is stored or logged. */
const SECRET_PATTERNS = [
	/\bsk-[A-Za-z0-9_-]{12,}/g,
	/\bBearer\s+[A-Za-z0-9._~+/=-]{12,}/g,
	/\bgh[pousr]_[A-Za-z0-9]{20,}/g,
	/\bAIza[0-9A-Za-z_-]{30,}/g,
	/\bxox[abprs]-[A-Za-z0-9-]{10,}/g,
];

export function redactSecrets(text: string): string {
	return SECRET_PATTERNS.reduce((t, re) => t.replace(re, "[redacted]"), text);
}
