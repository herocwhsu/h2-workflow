import assert from "node:assert/strict";
import { test } from "node:test";
import { renderSubagentResult } from "./render.ts";
import type { SingleResult } from "./results.ts";

const theme = { fg: (_c: string, t: string) => t, bold: (t: string) => t, bg: (_c: string, t: string) => t } as never;
const usage = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, cost: 0, contextTokens: 0, turns: 0 };
const child = (over: Partial<SingleResult>): SingleResult => ({
	agent: "worker",
	agentSource: "user",
	task: "do x",
	status: "completed",
	exitCode: 0,
	messages: [],
	stderr: "",
	usage,
	...over,
});
const render = (mode: string, results: SingleResult[], expanded: boolean) =>
	renderSubagentResult({ content: [], details: { mode, results, isError: false } }, expanded, theme)
		.render(200)
		.map((l) => l.trimEnd())
		.join("\n");

test("chain and parallel show each child's state, failures with their reason", () => {
	const results = [child({ step: 1 }), child({ step: 2, status: "failed", errorMessage: "bad" }), child({ step: 3, status: "running" })];
	const chain = render("chain", results, false);
	assert.match(chain, /─── Step 2: worker ✗\nbad/);
	assert.match(chain, /─── Step 3: worker ⏳\n\(running\.\.\.\)/);
	const parallel = render("parallel", results, true);
	assert.match(parallel, /^⏳ parallel 2\/3 done, 1 running, 0 pending/);
	assert.doesNotMatch(parallel, /Task: do x/, "a running parallel dispatch stays collapsed");
	assert.match(render("parallel", results.slice(0, 2), true), /Task: do x[\s\S]*Error: bad/);
});

test("a single failed child shows its error, signal and stderr when expanded", () => {
	const out = render("single", [child({ status: "failed", errorMessage: "boom", terminationSignal: "SIGTERM", stderr: "err" })], true);
	assert.match(out, /Error: boom\nSignal: SIGTERM\nstderr: err/);
});
