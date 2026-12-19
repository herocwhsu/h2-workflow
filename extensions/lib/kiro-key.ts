/**
 * Whether a Pi provider apiKey expression yields a key on this host:
 * `!command` (stdout), `$VAR` (environment), or a literal.
 */
export function keyResolves(
	expr: string,
	runCommand: (command: string) => string,
	env: Record<string, string | undefined>,
): boolean {
	const e = expr.trim();
	if (e.startsWith("!")) {
		try {
			return runCommand(e.slice(1)).trim().length > 0;
		} catch {
			return false;
		}
	}
	if (e.startsWith("$")) return (env[e.slice(1)] ?? "").trim().length > 0;
	return e.length > 0;
}
