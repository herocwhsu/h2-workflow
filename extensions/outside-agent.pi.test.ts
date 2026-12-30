import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import outsideAgentExtension, { familyOf } from "./outside-agent.ts";

function setupOutsideTool() {
	let execute:
		| ((
				id: string,
				params: Record<string, unknown>,
				signal: AbortSignal | undefined,
				onUpdate: unknown,
				ctx: unknown,
		  ) => Promise<{ content: Array<{ text?: string }>; details: { isError?: boolean } }>)
		| undefined;
	const api = {
		on() {},
		registerCommand() {},
		registerTool(spec: { name: string; execute: typeof execute }) {
			if (spec.name === "outside_agent") execute = spec.execute;
		},
	} as unknown as ExtensionAPI;
	outsideAgentExtension(api);
	assert.ok(execute, "outside_agent tool must register");
	return execute!;
}

test("familyOf returns unknown for unrecognized providers and models", () => {
	assert.equal(familyOf("anthropic", "claude-opus-5-5"), "claude");
	assert.equal(familyOf("openai-codex", "gpt-6.1-sol"), "openai");
	assert.equal(familyOf("antigravity", "gemini-4-neon"), "gemini");
	assert.equal(familyOf("local", "llama-3"), "unknown");
	assert.equal(familyOf(undefined, undefined), "unknown");
});

test("outside_agent fails loud on empty stdout or missing used= metadata and forwards unknown caller family", async () => {
	const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "outside-ext-"));
	const script = path.join(tmp, "fake-outside.sh");
	const argvLog = path.join(tmp, "argv.log");
	fs.writeFileSync(
		script,
		`#!/bin/sh
if [ "$1" = "status" ]; then
  echo '{"agents":["direct:claude"],"families":["claude"],"runners":["direct"]}'
  exit 0
fi
printf '%s\\n' "$@" > "$FAKE_ARGV_LOG"
case "$FAKE_MODE" in
  empty_stdout)
    echo "[outside-agent] used=direct:claude model=opus family=claude same_family=false skipped=-" >&2
    exit 0
    ;;
  missing_used)
    echo "Review looks fine"
    echo "[outside-agent] some unrelated log" >&2
    exit 0
    ;;
  degraded)
    echo "Review looks fine"
    echo "[outside-agent] used=direct:claude model=opus family=claude same_family=true skipped=direct:gpt(rate_limit until 12:00)" >&2
    exit 0
    ;;
esac
`,
		{ mode: 0o755 },
	);

	const saved = { ...process.env };
	process.env.OUTSIDE_AGENT_SH = script;
	process.env.FAKE_ARGV_LOG = argvLog;
	delete process.env.H2_WORKFLOW_DISABLE_OUTSIDE;

	try {
		const execTool = setupOutsideTool();
		const unknownCtx = { cwd: tmp, model: { provider: "local", id: "llama-3" } };

		process.env.FAKE_MODE = "empty_stdout";
		const emptyRes = await execTool("t1", { purpose: "review", prompt: "check" }, undefined, undefined, unknownCtx);
		assert.equal(emptyRes.details.isError, true, "exit 0 with empty stdout must fail loud");
		assert.match(emptyRes.content[0]?.text ?? "", /empty output/i);
		const passedArgs = fs.readFileSync(argvLog, "utf8").trim().split("\n");
		const fromIdx = passedArgs.indexOf("--from");
		assert.equal(passedArgs[fromIdx + 1], "unknown", "unknown session model must pass --from unknown");

		process.env.FAKE_MODE = "missing_used";
		const noMetaRes = await execTool("t2", { purpose: "review", prompt: "check" }, undefined, undefined, unknownCtx);
		assert.equal(noMetaRes.details.isError, true, "exit 0 without used= metadata must fail loud");
		assert.match(noMetaRes.content[0]?.text ?? "", /used=/i);

		process.env.FAKE_MODE = "degraded";
		const degRes = await execTool(
			"t3",
			{ purpose: "review", prompt: "check" },
			undefined,
			undefined,
			{ cwd: tmp, model: { provider: "anthropic", id: "claude-opus-5-5" } },
		);
		assert.equal(degRes.details.isError, false);
		const text = degRes.content[0]?.text ?? "";
		assert.match(text, /WARNING: same model family as caller/);
		assert.match(text, /skipped: direct:gpt\(rate_limit until 12:00\)/);
		assert.match(text, /Review looks fine/);
	} finally {
		process.env = saved;
		fs.rmSync(tmp, { recursive: true, force: true });
	}
});
