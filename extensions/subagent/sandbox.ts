/** Which Pi subagents must run with the repo write-protected, and what tools they get without a sandbox. */

const WRITE_TOOLS = ["edit", "write"];

/**
 * An agent that can run shell commands but has no edit/write tool is meant to be read-only, so it is
 * sandboxed whatever its frontmatter says. Deriving this from `tools` keeps a typo in `sandbox:` or a
 * user override that drops the field from silently removing the protection.
 */
export function needsRepoSandbox(tools: readonly string[] | undefined, field?: string): boolean {
	if (field === "readonly-repo") return true;
	if (!tools || tools.length === 0) return false;
	return tools.includes("bash") && !tools.some((t) => WRITE_TOOLS.includes(t));
}

/** Where no OS sandbox exists, a read-only agent loses `bash` instead of running unconfined. */
export function toolsWithoutSandbox(tools: readonly string[], sandboxAvailable: boolean, sandboxed: boolean): string[] {
	if (!sandboxed || sandboxAvailable) return [...tools];
	return tools.filter((t) => t !== "bash");
}

export function isInside(child: string, parent: string): boolean {
	const base = parent.endsWith("/") ? parent : `${parent}/`;
	return child === parent || child.startsWith(base);
}
