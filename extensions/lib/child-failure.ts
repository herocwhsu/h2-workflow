/**
 * Whether a subagent child failed only because its model could not be used on this
 * host (not registered, no key, auth rejected), so another candidate may be tried.
 * A child that already ran tools may have changed files and is never retried.
 */

const UNAVAILABLE = [
	/model "[^"]+" not found/i,
	/api key auth failed/i,
	/failed to resolve api key/i,
	/no api key/i,
	/unauthori[sz]ed/i,
	/authentication_error/i,
	/invalid[_ -](x-)?api[_ -]key/i,
	/incorrect api key/i,
];

export interface ChildFailureInput {
	failed: boolean;
	madeToolCalls: boolean;
	evidence: string;
	canRetry?: boolean;
}

const TRANSIENT = [
	/\b(?:HTTP(?:\/\d\.\d)?|status(?:\s+code)?)\s*[:=]?\s*(?:500|502|503|504)\b/i,
	/(?:^|[\s("'])(?:500|502|503|504)\s*\{/i,
	/\b(?:500\s+internal server error|502\s+bad gateway|503\s+service unavailable|504\s+gateway time-?out)\b/i,
	/\b(?:internal server error|bad gateway|service unavailable|gateway time-?out)\b/i,
	/\b(?:ECONNRESET|ETIMEDOUT)\b/i,
	/\bfetch failed\b/i,
	/\bsocket hang up\b/i,
	/empty final output/i,
];

export function modelUnavailable(r: ChildFailureInput): boolean {
	if (!r.failed || r.madeToolCalls) return false;
	return UNAVAILABLE.some((re) => re.test(r.evidence));
}

/** Provider overloaded (529): try another model now, but record no limit. */
export function overloaded(r: ChildFailureInput): boolean {
	if (!r.failed || (r.madeToolCalls && !r.canRetry)) return false;
	return /(?:^|[\s("'])529(?=[\s:{,)]|$)|overloaded/i.test(r.evidence);
}

/** Transient server/network failure or empty final output: retry onto the next candidate when safe. */
export function transientFailure(r: ChildFailureInput): boolean {
	if (!r.failed || (r.madeToolCalls && !r.canRetry)) return false;
	return TRANSIENT.some((re) => re.test(r.evidence));
}
