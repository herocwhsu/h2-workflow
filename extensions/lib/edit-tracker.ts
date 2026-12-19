/**
 * Pi 1.10's `tool_execution_end` carries no `args`; remember them from
 * `tool_execution_start` (keyed by toolCallId) to learn which file an edit touched.
 */

const EDIT_TOOLS = new Set(["edit", "write"]);

export interface EditOutcome {
	edited: boolean;
	path?: string;
}

function pathOf(args: unknown): string | undefined {
	if (!args || typeof args !== "object") return undefined;
	const a = args as Record<string, unknown>;
	if (typeof a.path === "string") return a.path;
	if (typeof a.file_path === "string") return a.file_path;
	return undefined;
}

export class EditTracker {
	private readonly paths = new Map<string, string | undefined>();

	start(toolCallId: string, toolName: string, args: unknown): void {
		if (EDIT_TOOLS.has(toolName)) this.paths.set(toolCallId, pathOf(args));
	}

	end(toolCallId: string, toolName: string, isError: boolean): EditOutcome {
		const path = this.paths.get(toolCallId);
		this.paths.delete(toolCallId);
		if (isError || !EDIT_TOOLS.has(toolName)) return { edited: false };
		return { edited: true, path };
	}
}
