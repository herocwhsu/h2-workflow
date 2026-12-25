/** Which Pi subagents must run with the repo write-protected, and what tools they get without a sandbox. */

/** Pi's default built-in tools when `--tools` is omitted or only has +name/-name entries. */
export const DEFAULT_TOOLS = ["read", "bash", "edit", "write"] as const;
const ALL_BUILTINS = [...DEFAULT_TOOLS, "grep", "find", "ls"] as const;
const WRITE_TOOLS = ["edit", "write"];
const READ_ONLY_BUILTINS = new Set(["read", "grep", "find", "ls"]);

function globToRegExp(glob: string): RegExp {
	const body = glob
		.split("*")
		.map((part) => part.replace(/[.+?^${}()|[\]\\]/g, "\\$&"))
		.join(".*");
	return new RegExp(`^${body}$`);
}

/**
 * The built-in tools that `--tools <list>` leaves enabled, following Pi's grammar: `name` or a `*`
 * pattern allowlists, `+name` adds to the defaults, `-name` removes from them, and a list that has
 * only +/- entries starts from the defaults. An undefined or empty list means the defaults.
 */
export function effectiveTools(tools: readonly string[] | undefined): string[] {
	const entries = (tools ?? []).map((t) => t.trim()).filter(Boolean);
	if (entries.length === 0) return [...DEFAULT_TOOLS];
	const modifiers = entries.filter((e) => e.startsWith("+") || e.startsWith("-"));
	const plain = entries.filter((e) => !e.startsWith("+") && !e.startsWith("-"));
	const set = new Set<string>(plain.length > 0 ? [] : DEFAULT_TOOLS);
	for (const entry of plain) {
		const re = globToRegExp(entry);
		for (const t of ALL_BUILTINS) if (re.test(t)) set.add(t);
	}
	for (const m of modifiers) {
		const re = globToRegExp(m.slice(1));
		for (const t of ALL_BUILTINS) {
			if (!re.test(t)) continue;
			if (m.startsWith("+")) set.add(t);
			else set.delete(t);
		}
	}
	return ALL_BUILTINS.filter((t) => set.has(t));
}

/**
 * An agent that can run shell commands but has no edit/write tool is meant to be read-only, so it is
 * sandboxed whatever its frontmatter says. Deriving this from the tools Pi will really enable keeps a
 * typo in `sandbox:`, a glob such as `b*`, or a user override that drops the field from silently
 * removing the protection.
 */
export function needsRepoSandbox(tools: readonly string[] | undefined, field?: string): boolean {
	if (field === "readonly-repo") return true;
	const t = effectiveTools(tools);
	return t.includes("bash") && !t.some((x) => WRITE_TOOLS.includes(x));
}

export function isReadOnlyAgent(tools: readonly string[] | undefined, sandbox?: string): boolean {
	if (sandbox === "readonly-repo") return true;
	const entries = (tools ?? []).map((t) => t.trim()).filter(Boolean);
	if (entries.length === 0) return false;
	for (const entry of entries) {
		if (entry.startsWith("-")) continue;
		const name = entry.startsWith("+") ? entry.slice(1) : entry;
		if (name.includes("*") || !READ_ONLY_BUILTINS.has(name)) return false;
	}
	const effective = effectiveTools(entries);
	return effective.length > 0 && effective.every((t) => READ_ONLY_BUILTINS.has(t));
}

export interface ToolArgs {
	tools?: string[];
	excludeTools?: string[];
	noTools?: boolean;
}

/**
 * Pi flags for a sandboxed read-only agent where no OS sandbox exists: it loses bash but keeps the rest
 * of what it declared. An empty or undeclared list is not passed through, because Pi would then enable
 * its defaults (read, bash, edit, write).
 */
export function unsandboxedFallback(tools: readonly string[] | undefined): ToolArgs {
	const kept = effectiveTools(tools).filter((t) => t !== "bash" && !WRITE_TOOLS.includes(t));
	if (kept.length === 0) return { noTools: true };
	return { tools: kept };
}

export function isInside(child: string, parent: string): boolean {
	const base = parent.endsWith("/") ? parent : `${parent}/`;
	return child === parent || child.startsWith(base);
}
