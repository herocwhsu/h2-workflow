/** Run a shell command in its own process group, with a time limit that stops the whole group. */

import { spawn } from "node:child_process";
import { OWN_PROCESS_GROUP, killProcessTree, stopGroupOnExit } from "../subagent/process.ts";

export interface CommandResult {
	ok: boolean;
	exitCode: number;
	output: string;
	stdout?: string;
	stderr?: string;
	/** The time limit (not the command) ended it. */
	timedOut: boolean;
}

const GRACE_MS = 2000;
const DEFAULT_MAX_STREAM_CHARS = 2 * 1024 * 1024;

export interface RunCommandOptions {
	cwd: string;
	timeoutMs: number;
	signal?: AbortSignal;
	env?: NodeJS.ProcessEnv;
	maxOutputChars?: number;
	maxStreamChars?: number;
	input?: string;
	separateStdout?: boolean;
	separateStreams?: boolean;
}

export function runCommandArgv(
	command: string,
	args: string[],
	opts: RunCommandOptions,
): Promise<CommandResult> {
	const wantStdout = Boolean(opts.separateStdout || opts.separateStreams);
	const wantStderr = Boolean(opts.separateStreams);
	if (opts.signal?.aborted) {
		return Promise.resolve({
			ok: false,
			exitCode: 1,
			output: "",
			...(wantStdout ? { stdout: "" } : {}),
			...(wantStderr ? { stderr: "" } : {}),
			timedOut: false,
		});
	}
	const cap = opts.maxOutputChars ?? 5000;
	const streamCap = opts.maxStreamChars ?? DEFAULT_MAX_STREAM_CHARS;
	return new Promise((resolve) => {
		const proc = spawn(command, args, {
			cwd: opts.cwd,
			env: opts.env,
			detached: OWN_PROCESS_GROUP,
			stdio: [opts.input !== undefined ? "pipe" : "ignore", "pipe", "pipe"],
		});
		const releaseGroup = stopGroupOnExit(proc);
		if (opts.input !== undefined && proc.stdin) {
			proc.stdin.on("error", () => {});
			proc.stdin.end(opts.input);
		}
		let out = "";
		let stdoutBuf = "";
		let stdoutTruncated = false;
		let stderrBuf = "";
		let stderrTruncated = false;
		let timedOut = false;
		let settled = false;
		const take = (s: string, isStdout: boolean) => {
			out += s;
			if (out.length > cap * 4) out = out.slice(-cap * 2);
			if (wantStdout && isStdout && !stdoutTruncated) {
				if (stdoutBuf.length + s.length > streamCap) {
					stdoutBuf += s.slice(0, Math.max(0, streamCap - stdoutBuf.length));
					stdoutTruncated = true;
				} else {
					stdoutBuf += s;
				}
			}
			if (wantStderr && !isStdout) {
				const next = stderrBuf + s;
				if (next.length > streamCap) {
					stderrBuf = next.slice(-streamCap);
					stderrTruncated = true;
				} else {
					stderrBuf = next;
				}
			}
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
			releaseGroup();
			// whatever still holds the group after the leader is gone (a child that ignored TERM)
			if (timedOut || exitCode !== 0) killProcessTree(proc, "SIGKILL");
			const text = (out + extra).trim();
			const output = text.length > cap ? `...[truncated]...\n${text.slice(-cap)}` : text;
			const finalStdout = stdoutTruncated ? `${stdoutBuf}\n...[stdout truncated at ${streamCap} chars]...` : stdoutBuf;
			const finalStderrBase = stderrTruncated ? `...[stderr truncated to last ${streamCap} chars]...\n${stderrBuf}` : stderrBuf;
			resolve({
				ok: exitCode === 0 && !timedOut,
				exitCode: timedOut ? 124 : exitCode,
				output,
				...(wantStdout ? { stdout: finalStdout } : {}),
				...(wantStderr ? { stderr: extra ? `${finalStderrBase}${extra}` : finalStderrBase } : {}),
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
