import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import {
	appendSpool,
	buildOtlpPayload,
	clipText,
	formatPayload,
	type IngestionEvent,
	inferSkillAndTask,
	loadConfig,
	parseEnvFile,
	pruneStaleSpools,
	redactText,
	spoolDirForHost,
	toHexId,
} from "./langfuse.ts";

const tmpDir = () => fs.mkdtempSync(path.join(os.tmpdir(), "langfuse-test-"));

test("redactText hides Langfuse, Anthropic, GitHub and Slack tokens", () => {
	const out = redactText(
		"pk-lf-1234abcd sk-lf-5678efgh sk-ant-api03-AAAAbbbbCCCCdddd ghp_A1b2C3d4E5f6G7h8I9j0K1l2 xoxb-1234567890-abc",
	);
	assert.doesNotMatch(out, /1234abcd|5678efgh|AAAAbbbb|A1b2C3d4|1234567890/);
	assert.equal((out.match(/<REDACTED>/g) ?? []).length, 5);
});

test("redactText keeps the header or variable name and hides the value", () => {
	assert.equal(redactText("Authorization: Bearer abc.def.ghi"), "Authorization: Bearer <REDACTED>");
	assert.equal(redactText("OPENAI_API_KEY=xyz123 next"), "OPENAI_API_KEY=<REDACTED> next");
	assert.equal(redactText("db_password = hunter2"), "db_password = <REDACTED>");
});

test("redactText leaves ordinary text alone", () => {
	const text = "ran npm test in ./scripts; 3 passed, secretary=no";
	assert.equal(redactText(text), text);
});

test("clipText marks how much was cut", () => {
	assert.equal(clipText("abcdef", 4), "abcd\n...[truncated 2 chars]");
	assert.equal(clipText("abc", 4), "abc");
});

test("formatPayload: metadata mode sends sizes only", () => {
	assert.deepEqual(formatPayload("secret prompt", "metadata"), { length: 13 });
	assert.deepEqual(formatPayload({ a: 1 }, "metadata"), { bytes: 7 });
	assert.equal(formatPayload(undefined, "metadata"), undefined);
});

test("formatPayload: sanitized redacts, full does not", () => {
	const args = { command: "export GITHUB_TOKEN=ghp_A1b2C3d4E5f6G7h8I9j0K1l2" };
	assert.doesNotMatch(String(formatPayload(args, "sanitized")), /A1b2C3d4/);
	assert.match(String(formatPayload(args, "full")), /A1b2C3d4/);
});

test("parseEnvFile strips quotes, skips comments and missing files", () => {
	const dir = tmpDir();
	const file = path.join(dir, "x.env");
	fs.writeFileSync(file, "# c\nA=1\nB=\"two\"\nC='three'\n=bad\n");
	assert.deepEqual(parseEnvFile(file), { A: "1", B: "two", C: "three" });
	assert.deepEqual(parseEnvFile(path.join(dir, "missing.env")), {});
});

test("loadConfig prefers env keys, falls back to the file, rejects malformed keys", () => {
	const dir = tmpDir();
	fs.writeFileSync(
		path.join(dir, "langfuse.env"),
		"LANGFUSE_HOST=https://lf.example/\nLANGFUSE_PUBLIC_KEY=pk-lf-file\nLANGFUSE_SECRET_KEY=sk-lf-file\nLANGFUSE_CAPTURE=full\n",
	);
	const fromFile = loadConfig(dir, {});
	assert.equal(fromFile.host, "https://lf.example");
	assert.equal(fromFile.publicKey, "pk-lf-file");
	assert.equal(fromFile.source, "file");
	assert.equal(fromFile.capture, "full");
	assert.equal(fromFile.apiMode, "ingestion");

	const fromEnv = loadConfig(dir, { LANGFUSE_PUBLIC_KEY: "pk-lf-env", LANGFUSE_SECRET_KEY: "sk-lf-env", LANGFUSE_API_MODE: "v4" });
	assert.equal(fromEnv.secretKey, "sk-lf-env");
	assert.equal(fromEnv.source, "env");
	assert.equal(fromEnv.apiMode, "otel");

	const bad = loadConfig(tmpDir(), { LANGFUSE_PUBLIC_KEY: "nope", LANGFUSE_SECRET_KEY: "nope" });
	assert.equal(bad.source, "none");
	assert.equal(bad.secretKey, "");
	assert.equal(bad.capture, "sanitized");
	assert.equal(bad.host, "http://localhost:3000");
});

test("loadConfig keeps Cloudflare Access only when both id and secret are set", () => {
	assert.equal(loadConfig(tmpDir(), { CF_ACCESS_CLIENT_ID: "id" }).cfClientId, undefined);
	const both = loadConfig(tmpDir(), { CF_ACCESS_CLIENT_ID: "id", CF_ACCESS_CLIENT_SECRET: "s" });
	assert.equal(both.cfClientSecret, "s");
});

test("inferSkillAndTask reads skill and slash commands", () => {
	assert.deepEqual(inferSkillAndTask("/skill:Loki query", "/x/repo"), { skillName: "loki", taskType: "skill" });
	assert.deepEqual(inferSkillAndTask("/tdd go", "/x/repo"), { skillName: "tdd", taskType: "workflow" });
	if (!process.env.PI_LANGFUSE_AGENT_NAME) {
		assert.deepEqual(inferSkillAndTask("hello", "/x/repo"), { skillName: "pi:repo", taskType: "interactive" });
	}
});

test("toHexId keeps hex chars and pads to the requested length", () => {
	assert.equal(toHexId("ABCDEF01-2345-6789-abcd-ef0123456789", 32), "abcdef0123456789abcdef0123456789");
	assert.equal(toHexId("ABCDEF01-2345-6789-abcd-ef0123456789", 16), "abcdef0123456789");
	assert.match(toHexId("zz", 16), /^[0-9a-f]{16}$/);
});

test("buildOtlpPayload links spans to the root trace span", () => {
	const traceId = "11111111-2222-3333-4444-555555555555";
	const events: IngestionEvent[] = [
		{ id: "e1", type: "trace-create", timestamp: "2026-01-01T00:00:00Z", body: { id: traceId, timestamp: "2026-01-01T00:00:00Z", name: "t", tags: ["a"], metadata: { k: 1 } } },
		{
			id: "e2",
			type: "generation-create",
			timestamp: "2026-01-01T00:00:01Z",
			body: { id: "aaaaaaaaaaaaaaaa1", traceId, model: "m", usage: { input: 3, output: 4, totalCost: 0.5 } },
		},
		{ id: "e3", type: "score-create", timestamp: "2026-01-01T00:00:02Z", body: { traceId, name: "s", value: 1 } },
	];
	const payload = buildOtlpPayload(events) as { resourceSpans: { scopeSpans: { spans: Record<string, unknown>[] }[] }[] };
	const spans = payload.resourceSpans[0].scopeSpans[0].spans;
	assert.equal(spans.length, 2);
	const [root, gen] = spans;
	assert.equal(root.traceId, "11111111222233334444555555555555");
	assert.equal(gen.parentSpanId, root.spanId);
	assert.equal(root.startTimeUnixNano, String(Date.parse("2026-01-01T00:00:00Z") * 1_000_000));
	const attrs = gen.attributes as { key: string; value: Record<string, unknown> }[];
	const get = (k: string) => attrs.find((a) => a.key === k)?.value;
	assert.deepEqual(get("langfuse.observation.type"), { stringValue: "generation" });
	assert.deepEqual(get("langfuse.observation.usage_details"), { stringValue: '{"input":3,"output":4}' });
	assert.deepEqual(get("langfuse.observation.cost_details"), { stringValue: '{"total":0.5}' });
	assert.equal(buildOtlpPayload([events[2]]), null);
});

test("spoolDirForHost slugs the host under the agent dir", () => {
	assert.equal(spoolDirForHost("/a", "https://LF.Example.com:443/x"), path.join("/a", "langfuse-spool", "lf.example.com-443-x"));
	assert.equal(spoolDirForHost("/a", "https://"), path.join("/a", "langfuse-spool", "default"));
});

test("appendSpool writes private files and keeps only the newest 500", () => {
	const agentDir = tmpDir();
	const dir = spoolDirForHost(agentDir, "http://h");
	fs.mkdirSync(dir, { recursive: true });
	for (let i = 0; i < 500; i++) fs.writeFileSync(path.join(dir, `0000-${String(i).padStart(4, "0")}.json`), "[]");
	appendSpool(agentDir, "http://h", [{ id: "1", type: "t", timestamp: "x", body: {} }]);
	const files = fs.readdirSync(dir).sort();
	assert.equal(files.length, 500);
	assert.ok(!files.includes("0000-0000.json"));
	const fresh = files.at(-1) as string;
	assert.equal(fs.statSync(path.join(dir, fresh)).mode & 0o777, 0o600);
	appendSpool(agentDir, "http://fresh", [{ id: "1", type: "t", timestamp: "x", body: {} }]);
	assert.equal(fs.statSync(spoolDirForHost(agentDir, "http://fresh")).mode & 0o777, 0o700);
	appendSpool(agentDir, "http://h", []);
	assert.equal(fs.readdirSync(dir).length, 500);
});

test("pruneStaleSpools removes batches older than 14 days on every host", () => {
	const agentDir = tmpDir();
	const a = spoolDirForHost(agentDir, "http://a");
	const b = spoolDirForHost(agentDir, "http://b");
	for (const d of [a, b]) fs.mkdirSync(d, { recursive: true });
	fs.writeFileSync(path.join(a, "old.json"), "[]");
	fs.writeFileSync(path.join(b, "new.json"), "[]");
	const day = 24 * 60 * 60 * 1000;
	const old = (Date.now() - 15 * day) / 1000;
	fs.utimesSync(path.join(a, "old.json"), old, old);
	pruneStaleSpools(agentDir);
	assert.deepEqual(fs.readdirSync(a), []);
	assert.deepEqual(fs.readdirSync(b), ["new.json"]);
	pruneStaleSpools(tmpDir());
});
