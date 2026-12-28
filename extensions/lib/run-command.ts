/** Run a shell command in its own process group, with a time limit that stops the whole group. */

import { spawn } from "node:child_process";
import { OWN_PROCESS_GROUP, killProcessTree } from "../subagent/process.ts";

export interface CommandResult {
	ok: boolean;
	exitCode: number;
	output: string;
	stdout?: string;
	/** The time limit (not the command) ended it. */
	timedOut: boolean;
}

const GRACE_MS = 2000;

export interface RunCommandOptions {
	cwd: string;
	timeoutMs: number;
	signal?: AbortSignal;
	maxOutputChars?: number;
	input?: string;
	separateStdout?: boolean;
}

export function runCommandArgv(
	command: string,
	args: string[],
	opts: RunCommandOptions,
): Promise<CommandResult> {
	if (opts.signal?.aborted) {
		return Promise.resolve({
			ok: false,
			exitCode: 1,
			output: "",
			...(opts.separateStdout ? { stdout: "" } : {}),
			timedOut: false,
		});
	}
	const cap = opts.maxOutputChars ?? 5000;
	return new Promise((resolve) => {
		const proc = spawn(command, args, {
			cwd: opts.cwd,
			detached: OWN_PROCESS_GROUP,
			stdio: [opts.input !== undefined ? "pipe" : "ignore", "pipe", "pipe"],
		});
		if (opts.input !== undefined && proc.stdin) {
			proc.stdin.on("error", () => {});
			proc.stdin.end(opts.input);
		}
		let out = "";
		let stdoutBuf = "";
		let timedOut = false;
		let settled = false;
		const take = (s: string, isStdout: boolean) => {
			out += s;
			if (out.length > cap * 4) out = out.slice(-cap * 2);
			if (opts.separateStdout && isStdout) stdoutBuf += s;
		};
		proc.stdout?.setEncoding("utf8");
		proc.stderr?.setEncoding("utf8");
		proc.stdout?.on("data", (chunk: string) => take(chunk, true));
		proc.stderr?.on("data", (chunk: string) => take(chunk, false));

		let killTimer: NodeJS.Timeout | undefined;
		const stop = () => {
			killProcessTree(proc, "SIGTERM");
			if (!killTimer) {
				killTimer = setTimeout(() => killProcessTree(proc, "SIGKILL"), GRACE_MS);
			}
		};
		const timer = setTimeout(() => {
			timedOut = true;
			stop();
		}, opts.timeoutMs);
		const onAbort = () => stop();
		opts.signal?.addEventListener("abort", onAbort, { once: true });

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
			resolve({
				ok: exitCode === 0 && !timedOut,
				exitCode: timedOut ? 124 : exitCode,
				output,
				...(opts.separateStdout ? { stdout: stdoutBuf } : {}),
				timedOut,
			});
		};
		proc.on("error", (err) => finish(1, `\n${err.message}`));
		proc.on("close", (code, sig) => finish(typeof code === "number" ? code : sig ? 128 : 1));
	});
}

export function runShellCommand(cmd: string, opts: RunCommandOptions): Promise<CommandResult> {
	return runCommandArgv("bash", ["-c", cmd], opts);
}
