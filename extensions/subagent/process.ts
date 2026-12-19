/** Signals for a subagent child that also reach what it started (bash, test runners, servers). */

import type { ChildProcess } from "node:child_process";

/** Spawn children in their own process group so the whole group can be signalled. */
export const OWN_PROCESS_GROUP = process.platform !== "win32";

/** Signal the child's process group, or just the child where groups are unavailable. Returns whether a signal was sent. */
export function killProcessTree(proc: ChildProcess, signal: NodeJS.Signals): boolean {
	if (OWN_PROCESS_GROUP && proc.pid) {
		try {
			process.kill(-proc.pid, signal);
			return true;
		} catch {
			// Group already gone, or the child was not spawned detached: fall back to the child alone.
		}
	}
	return proc.kill(signal);
}

const liveGroups = new Set<number>();
let exitHookInstalled = false;

/**
 * A child in its own group no longer gets the terminal's SIGHUP, so stop it when Pi exits.
 * Returns the function to call once the child has closed.
 */
export function stopGroupOnExit(proc: ChildProcess): () => void {
	const pid = proc.pid;
	if (!OWN_PROCESS_GROUP || !pid) return () => {};
	liveGroups.add(pid);
	if (!exitHookInstalled) {
		exitHookInstalled = true;
		process.on("exit", () => {
			for (const group of liveGroups) {
				try {
					process.kill(-group, "SIGTERM");
				} catch {
					// Already gone
				}
			}
		});
	}
	return () => liveGroups.delete(pid);
}
