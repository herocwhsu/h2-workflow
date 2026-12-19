/** Signals for a subagent child that also reach the processes it started in its own process group. */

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

function stopLiveGroups(): void {
	for (const group of liveGroups) {
		try {
			process.kill(-group, "SIGTERM");
		} catch {
			// Already gone
		}
	}
}

/** Terminal signals no longer reach a child in its own group; pass them on while any child runs. */
const TERMINAL_SIGNALS: NodeJS.Signals[] = ["SIGINT", "SIGQUIT"];
const signalHooks = new Map<NodeJS.Signals, () => void>(
	TERMINAL_SIGNALS.map((sig) => [
		sig,
		() => {
			stopLiveGroups();
			// Alone, this listener would stop Node's default action (exit): restore it and re-raise.
			if (process.listenerCount(sig) === 1) {
				removeSignalHooks();
				process.kill(process.pid, sig);
			}
		},
	]),
);

function removeSignalHooks(): void {
	for (const [sig, hook] of signalHooks) process.removeListener(sig, hook);
}

/**
 * A child in its own group no longer gets the terminal's signals: stop it when Pi exits or gets SIGINT/SIGQUIT.
 * Only SIGTERM is sent; the child Pi stops the shells it started itself. Returns the function to call once
 * the child has closed.
 */
export function stopGroupOnExit(proc: ChildProcess): () => void {
	const pid = proc.pid;
	if (!OWN_PROCESS_GROUP || !pid) return () => {};
	if (!exitHookInstalled) {
		exitHookInstalled = true;
		process.on("exit", stopLiveGroups);
	}
	if (liveGroups.size === 0) for (const [sig, hook] of signalHooks) process.on(sig, hook);
	liveGroups.add(pid);
	return () => {
		if (liveGroups.delete(pid) && liveGroups.size === 0) removeSignalHooks();
	};
}
