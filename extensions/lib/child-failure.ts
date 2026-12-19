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

export function modelUnavailable(r: { failed: boolean; madeToolCalls: boolean; evidence: string }): boolean {
	if (!r.failed || r.madeToolCalls) return false;
	return UNAVAILABLE.some((re) => re.test(r.evidence));
}
