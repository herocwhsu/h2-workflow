/** Run a shell command in its own process group, with a time limit that stops the whole group. */

import { spawn } from "node:child_process";
import { OWN_PROCESS_GROUP, killProcessTree } from "../subagent/process.ts";

export interface CommandResult {
	ok: boolean;
	exitCode: number;
	output: string;
	/** The time limit (not the command) ended it. */
	timedOut: boolean;
}

const GRACE_MS = 2000;

export function runShellCommand(
	cmd: string,
	opts: { cwd: string; timeoutMs: number; signal?: AbortSignal; maxOutputChars?: number },
): Promise<CommandResult> {
	const cap = opts.maxOutputChars ?? 5000;
	return new Promise((resolve) => {
		const proc = spawn("bash", ["-c", cmd], {
			cwd: opts.cwd,
			detached: OWN_PROCESS_GROUP,
			stdio: ["ignore", "pipe", "pipe"],
		});
		let out = "";
		let timedOut = false;
		let settled = false;
		const take = (chunk: Buffer) => {
			out += chunk.toString("utf8");
			if (out.length > cap * 4) out = out.slice(-cap * 2);
		};
		proc.stdout?.on("data", take);
		proc.stderr?.on("data", take);

		let killTimer: NodeJS.Timeout | undefined;
		const stop = () => {
			killProcessTree(proc, "SIGTERM");
			killTimer = setTimeout(() => killProcessTree(proc, "SIGKILL"), GRACE_MS);
		};
		const timer = setTimeout(() => {
			timedOut = true;
			stop();
		}, opts.timeoutMs);
		const onAbort = () => stop();
		opts.signal?.addEventListener("abort", onAbort, { once: true });
		if (opts.signal?.aborted) onAbort();

		const finish = (exitCode: number, extra = "") => {
			if (settled) return;
			settled = true;
			clearTimeout(timer);
			if (killTimer) clearTimeout(killTimer);
			opts.signal?.removeEventListener("abort", onAbort);
			// whatever still holds the group after the leader is gone (a child that ignored TERM)
			if (timedOut || exitCode !== 0) killProcessTree(proc, "SIGKILL");
			const text = (out + extra).trim();
			const output = text.length > cap ? `...[truncated]...\n${text.slice(-cap)}` : text;
			resolve({ ok: exitCode === 0 && !timedOut, exitCode: timedOut ? 124 : exitCode, output, timedOut });
		};
		proc.on("error", (err) => finish(1, `\n${err.message}`));
		proc.on("close", (code, sig) => finish(typeof code === "number" ? code : sig ? 128 : 1));
	});
}
