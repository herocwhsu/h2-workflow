import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { test } from "node:test";
import { runCommandArgv, runShellCommand } from "./run-command.ts";

const here = process.cwd();

test("a passing command is ok and returns its output", async () => {
	const r = await runShellCommand("echo hi", { cwd: here, timeoutMs: 5000 });
	assert.deepEqual([r.ok, r.exitCode, r.timedOut, r.output], [true, 0, false, "hi"]);
});

test("a failing command reports its exit code, not a timeout", async () => {
	const r = await runShellCommand("echo no >&2; exit 3", { cwd: here, timeoutMs: 5000 });
	assert.deepEqual([r.ok, r.exitCode, r.timedOut], [false, 3, false]);
	assert.match(r.output, /no/);
});

test("the time limit is told apart from a failure, and the whole group is stopped", async () => {
	const tag = `71.${process.pid}`;
	const r = await runShellCommand(`(trap '' TERM; exec sleep ${tag}) & wait`, { cwd: here, timeoutMs: 300 });
	assert.deepEqual([r.ok, r.timedOut, r.exitCode], [false, true, 124]);
	await new Promise((resolve) => setTimeout(resolve, 2600));
	let alive = true;
	try {
		execFileSync("pgrep", ["-f", `sleep ${tag}`], { stdio: "ignore" });
	} catch {
		alive = false;
	}
	if (alive) execFileSync("pkill", ["-9", "-f", `sleep ${tag}`]);
	assert.equal(alive, false, "a child that ignores TERM survived the time limit");
});

test("an abort stops the command", async () => {
	const ac = new AbortController();
	const started = Date.now();
	const p = runShellCommand("sleep 30", { cwd: here, timeoutMs: 60000, signal: ac.signal });
	setTimeout(() => ac.abort(), 200);
	const r = await p;
	assert.equal(r.ok, false);
	assert.ok(Date.now() - started < 10000);
});

test("long output is cut to the end", async () => {
	const r = await runShellCommand("yes line | head -n 5000", { cwd: here, timeoutMs: 5000, maxOutputChars: 100 });
	assert.ok(r.output.startsWith("...[truncated]..."));
	assert.ok(r.output.length < 200);
});

test("input is written to stdin when provided", async () => {
	const r = await runShellCommand("cat", { cwd: here, timeoutMs: 5000, input: "hello stdin" });
	assert.deepEqual([r.ok, r.exitCode, r.output], [true, 0, "hello stdin"]);
});

test("runCommandArgv bypasses shell expansion and separates stdout when requested", async () => {
	const literal = "$(echo SHOULD_NOT_RUN)";
	const r = await runCommandArgv("printf", ["%s", literal], {
		cwd: here,
		timeoutMs: 5000,
		separateStdout: true,
	});
	assert.equal(r.ok, true);
	assert.equal(r.stdout, literal);
});

test("pre-aborted AbortSignal short-circuits without spawning the child", async () => {
	const ac = new AbortController();
	ac.abort();
	const r = await runCommandArgv("/nonexistent-h2-test-binary-should-not-spawn", [], {
		cwd: here,
		timeoutMs: 5000,
		signal: ac.signal,
		separateStdout: true,
	});
	assert.equal(r.ok, false);
	assert.equal(r.timedOut, false);
	assert.equal(r.stdout, "");
	assert.equal(r.output, "", "pre-aborted signal must short-circuit before spawn() (no ENOENT error)");
});

test("multibyte UTF-8 characters split across stdout/stderr chunks are decoded intact", async () => {
	const script =
		"process.stdout.write(Buffer.from([0xe4, 0xb8]));" +
		"setTimeout(() => { process.stdout.write(Buffer.from([0xad, 0xf0, 0x9f]));" +
		"setTimeout(() => process.stdout.write(Buffer.from([0x9a, 0x80])), 25); }, 25);";
	const r = await runCommandArgv(process.execPath, ["-e", script], {
		cwd: here,
		timeoutMs: 5000,
		separateStdout: true,
	});
	assert.equal(r.ok, true);
	assert.equal(r.stdout, "中🚀");
	assert.equal(r.output, "中🚀");
});

test("runCommandArgv supports custom env and separateStreams with bounded capture", async () => {
	const r = await runCommandArgv(
		process.execPath,
		["-e", "process.stdout.write(process.env.H2_TEST_ENV || ''); process.stderr.write('err-line');"],
		{
			cwd: here,
			timeoutMs: 5000,
			env: { ...process.env, H2_TEST_ENV: "ok-env" },
			separateStreams: true,
		},
	);
	assert.equal(r.ok, true);
	assert.equal(r.stdout, "ok-env");
	assert.equal(r.stderr, "err-line");

	const capped = await runCommandArgv(
		process.execPath,
		["-e", "process.stdout.write('START-' + 'x'.repeat(200) + '-END');"],
		{
			cwd: here,
			timeoutMs: 5000,
			separateStreams: true,
			maxStreamChars: 30,
		},
	);
	assert.equal(capped.ok, true);
	assert.ok(capped.stdout?.startsWith("START-"), "stdout cap must preserve opening text");
	assert.match(capped.stdout ?? "", /stdout truncated at 30 chars/);
});
