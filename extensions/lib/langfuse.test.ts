import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import {
	appendSpool,
	buildOtlpPayload,
	checkIngestionResponse,
	checkOtlpResponse,
	clipText,
	formatPayload,
	formatStatusMessage,
	type IngestionEvent,
	inferSkillAndTask,
	inspectOtlpResponse,
	isAgyBridgeToolHop,
	loadConfig,
	parseEnvFile,
	parseSpoolEntry,
	parseStringArrayEnv,
	pruneStaleSpools,
	redactClip,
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
	const args = { command: `export GITHUB_TOKEN=${"ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"}` };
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

test("redactText hides plain sk- keys, Google and AWS keys, and private key blocks", () => {
	const out = redactText(
		[
			`${"sk-"}abcdefghijklmnopqrstuvwx123`,
			`${"AIza"}SyA1234567890abcdefghijklmnopqrstu`,
			`${"AKIA"}IOSFODNN7EXAMPLE`,
			`${"-----BEGIN"} OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n${"-----END"} OPENSSH PRIVATE KEY-----`,
		].join(" "),
	);
	assert.doesNotMatch(out, /abcdefghijkl|AIzaSyA123|IOSFODNN7|b3BlbnNzaC1r/);
});

test("redactText hides secrets in JSON fields and bare tokens in env assignments", () => {
	const json = JSON.stringify({ OPENAI_API_KEY: "plainvalue1", password: "hunter2", headers: { Authorization: "Bearer tok.en.value" }, max_tokens: 5 });
	const out = redactText(json);
	assert.doesNotMatch(out, /plainvalue1|hunter2|tok\.en\.value/);
	assert.match(out, /"max_tokens":5/);
	assert.doesNotThrow(() => JSON.parse(out));
	assert.equal(redactText("NPM_TOKEN=npmvalue123 next"), "NPM_TOKEN=<REDACTED> next");
});

test("formatPayload redacts before clipping, so a secret cut at the limit leaves no fragment", () => {
	const secret = `${"ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"}`;
	const text = `${"x".repeat(7989)} ${secret}`;
	assert.doesNotMatch(String(formatPayload(text, "sanitized")), /ghp_A1b2/);
});

const sanitized = (v: unknown) => String(formatPayload(v, "sanitized"));
const toolResult = (text: string) => ({ content: [{ type: "text", text }] });

test("sanitized tool payloads stay valid JSON and hide secrets after newlines, in quotes and in nested JSON", () => {
	const cases: [unknown, RegExp][] = [
		[toolResult("line1\nsk-abcdefghijklmnopqrstuvwx123\nend"), /abcdefghijkl/],
		[toolResult(`token:\n${"ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"}`), /A1b2C3d4/],
		[toolResult(`\t${"AKIA"}IOSFODNN7EXAMPLE`), /IOSFODNN7/],
		[toolResult(JSON.stringify({ api_key: "supersecret999", password: "MyPassword123", authorization: "Basic dXNlcjpwYXNz" }, null, 2)), /supersecret999|MyPassword123|dXNlcjpwYXNz/],
		[{ path: "config.json", content: '{"client_secret":"s3cr3tVal","passwd":"hunter2"}' }, /s3cr3tVal|hunter2/],
		[{ command: `curl -H "Authori${"zation"}: Bearer abc123secret" https://x` }, /abc123secret/],
		[{ command: 'export NPM_TOKEN="npm_AbC123secretvalue" API_KEY=\'quoted123\'' }, /AbC123secret|quoted123/],
		[toolResult("DB_PASSWORD=mysecret\nAPP_NAME=\"demo\""), /mysecret/],
		[toolResult(`${"-----BEGIN"} RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA`), /MIIEpAIBAA/],
		[toolResult(`AWS_SECRET_ACCESS_KEY=${"wJalrXUtnFEMI"}/K7MDENG/bPxRfiCYEXAMPLEKEY\n[default]\naws_secret_access_key = ${"wJalrXUtnFEMI"}2`), /wJalrXUtnFEMI/],
		[{ apiKey: "plainvalue1", headers: { Authorization: "Token 9944b0919" } }, /plainvalue1|9944b0919/],
	];
	for (const [input, leak] of cases) {
		const out = sanitized(input);
		assert.doesNotMatch(out, leak, out);
		if (typeof input !== "string") assert.doesNotThrow(() => JSON.parse(out), out);
	}
	assert.match(sanitized(toolResult("APP_NAME=demo")), /APP_NAME=demo/);
});

test("redactText covers URL credentials, cookies, secret headers, query tokens and more token formats", () => {
	const inputs = [
		"git clone https://alice:s3cr3tPass@github.com/org/repo.git",
		"DATABASE_URL=postgres://admin:SuperSecret99@db:5432/app",
		"Cookie: session_id=abcSESSION; CF_Authorization=jwtvalue",
		`curl -H "X-${"API-Key"}: super-secret-api-key" -H "CF-Access-Client-Secret: cf-secret-999"`,
		"https://api.example.com/v1/items?key=my-secret-key&page=2",
		`${"github_pat_"}11AAAAAA0123456789abcd_ABCDEFGHIJKLMNOPQRSTUV`,
		`${"sk_live_"}51H1234567890abcdefGHIJ ${"npm_"}1234567890abcdefGHIJKLMNOPQRSTUV1234`,
		`${"eyJhbGci"}OiJIUzI1NiJ9.${"eyJzdWIi"}OiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U`,
		`${"-----BEGIN"} PGP PRIVATE KEY BLOCK-----\nlQOYBF\n${"-----END"} PGP PRIVATE KEY BLOCK-----`,
		"header: bearer eyJhbGc1OiJIUzI1NiJ9abc",
	];
	const leaks = /s3cr3tPass|SuperSecret99|abcSESSION|super-secret-api-key|cf-secret-999|my-secret-key|0123456789abcd_ABC|51H1234567890|1234567890abcdefGHIJKLMNOP|dozjgNryP4J3|lQOYBF|eyJhbGc1/;
	for (const input of inputs) assert.doesNotMatch(redactText(input), leaks, input);
	assert.match(redactText("https://api.example.com/v1/items?key=my-secret-key&page=2"), /&page=2$/);
});

test("redactText leaves ordinary code, prose and kebab-case names alone", () => {
	for (const text of [
		'if (token == "x") { return next(); }',
		"kubectl get pod sk-production-worker-01 --namespace sk-default-workspace",
		"Use Bearer token-based auth",
		"max_tokens: 100",
	]) {
		assert.equal(redactText(text), text);
	}
});

test("formatPayload copes with values JSON cannot encode and with circular objects", () => {
	assert.equal(typeof formatPayload(Symbol("s"), "sanitized"), "string");
	const loop: Record<string, unknown> = { a: 1 };
	loop.self = loop;
	assert.match(sanitized(loop), /circular/);
});

test("redactClip redacts the whole secret at the clip limit and reports the cut", () => {
	const out = redactClip(`${"x ".repeat(198)}ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4 tail`, 400);
	assert.doesNotMatch(out, /ghp_A1b2/);
	assert.match(redactClip("y".repeat(20_000), 10), /^y{10}\n\.\.\.\[truncated 19990 chars\]$/);
});

test("sanitized payloads hide secrets in common config and CLI formats", () => {
	const leaks: [unknown, RegExp][] = [
		[toolResult(`{\n  "Credentials": {\n    "AccessKeyId": "${"ASIA"}EXAMPLE",\n    "SecretAccessKey": "${"wJalrXUtnFEMI"}K7MDENG",\n    "SessionToken": "${"FwoGZXIv"}YXdz"\n  }\n}`), /wJalrXUtnFEMI|FwoGZXIvYXdz/],
		[{ details: { [`secret${"AccessKey"}`]: `${"wJalrXUtnFEMI"}K7MDENG` } }, /wJalrXUtnFEMI/],
		[toolResult(`PRIVATE_${"KEY"}=0x4c0883a6\nENCRYPTION_${"KEY"}=enc123\nJWT_SIGNING_${"KEY"}=jwt123\nDB_PASS=hunter2\nMYSQL_PWD=hunter3`), /4c0883a6|enc123|jwt123|hunter2|hunter3/],
		[toolResult("spring.datasource.password=hunter2\ndb.password = hunter3\nmail.smtp.password:hunter4"), /hunter2|hunter3|hunter4/],
		[toolResult("Password=hunter2\nServer=x;User Id=sa;Password=MyS3cretPw!;"), /hunter2|MyS3cretPw/],
		[{ command: `mysql --password=hunter2 && curl ${"-u"} admin:S3cretPw https://x` }, /hunter2|S3cretPw/],
		[toolResult("//registry.example.com/:_authToken=abcdef0123\n_auth=dXNlcjpw"), /abcdef0123|dXNlcjpw/],
		[toolResult("env:\n  - name: DB_PASSWORD\n    value: hunter2"), /hunter2/],
		[toolResult("<server><password>hunter2</password></server>"), /hunter2/],
		[toolResult("machine api.example.com login bob password hunter2"), /hunter2/],
		[toolResult("REDIS_URL=redis://:p4ssw0rdXYZ@cache:6379/0"), /p4ssw0rdXYZ/],
		[{ command: `curl --header "PRIVATE-${"TOKEN"}: ${"glpat-"}AbCdEf0123456789xyz" -H "api-${"key"}: 0123cdef" -H "api${"key"}: supa123"` }, /AbCdEf0123|0123cdef|supa123/],
		[{ headers: { cookie: "session=s3cr3t" } }, /s3cr3t/],
		[toolResult(`{"auths":{"ghcr.io":{"${"auth"}":"dXNlcjpwYXNzd29yZA=="}}}`), /dXNlcjpwYXNz/],
		[{ auths: { "ghcr.io": { auth: `${"dXNlcjpwYXNz"}d29yZA==` } } }, /dXNlcjpwYXNz/],
		[{ password: 12345678, token: ["abc123secret"], secret: { value: "topsecret" } }, /12345678|abc123secret|topsecret/],
	];
	for (const [input, leak] of leaks) {
		const out = sanitized(input);
		assert.doesNotMatch(out, leak, out);
		assert.doesNotThrow(() => JSON.parse(out), out);
	}
});

test("a secret near the redaction window cannot shift into the clipped output", () => {
	const head = `Set-Cookie: session=${"z".repeat(5000)}\n`;
	const url = "postgres://app:Sup3rS3cretPw@db/x";
	for (let pad = 12000 - head.length - 40; pad < 12000 - head.length + 40; pad++) {
		const text = `${head}${"p".repeat(pad)} ${url} ${"q".repeat(9000)}`;
		assert.doesNotMatch(redactClip(text), /Sup3rS3c/);
		assert.doesNotMatch(sanitized({ stdout: text }), /Sup3rS3c/);
	}
});

test("redaction stays fast on adversarial and large inputs", () => {
	const inputs = [
		"\n".repeat(20_000),
		"\r\n".repeat(10_000),
		"-".repeat(20_000),
		"sk-".repeat(7_000),
		"x-".repeat(10_000),
		"a".repeat(20_000),
		"token".repeat(4_000),
		"a=".repeat(10_000),
		"-----BEGIN PRIVATE KEY-----".repeat(700),
		`machine ${"x".repeat(20_000)}\n`,
		`machine ${"x ".repeat(2_000)}y`,
		`${"token_".repeat(4_000)}x`,
		`<${"token_".repeat(2_000)}x`,
		`${"\\".repeat(8_000)}a`,
	];
	for (const input of inputs) {
		const t0 = performance.now();
		sanitized({ a: input, b: input, c: input });
		redactClip(input);
		assert.ok(performance.now() - t0 < 200, `${JSON.stringify(input.slice(0, 12))} took ${performance.now() - t0} ms`);
	}
	const largePayload = {
		files: Array.from({ length: 1_000_000 }, (_, i) => `/repo/src/file-${i}.ts`),
		bytes: new Uint8Array(2_000_000),
	};
	const t0 = performance.now();
	sanitized(largePayload);
	assert.ok(performance.now() - t0 < 500, `large payload took ${performance.now() - t0} ms`);
});

test("sanitized payloads fail closed on values that cannot be walked, and keep shared references", () => {
	const bad = {
		get boom() {
			throw new Error("boom");
		},
	};
	assert.equal(formatPayload(bad, "sanitized"), "[unserializable]");
	let deep: unknown = "leaf";
	for (let i = 0; i < 5000; i++) deep = [deep];
	assert.doesNotThrow(() => formatPayload(deep, "sanitized"));
	const shared = { path: "/a" };
	assert.equal(sanitized({ a: shared, b: shared }), '{"a":{"path":"/a"},"b":{"path":"/a"}}');
	assert.equal(sanitized({ n: 10n }), '{"n":"10"}');
});

test("secret words inside longer ordinary words are left alone", () => {
	for (const text of ["secretary=no", "max_tokens: 100", "tokenizer = load()", "passport: valid"]) {
		assert.equal(redactText(text), text);
	}
});

test("a half secret at a cut stays hidden even when earlier redactions shrink the text", () => {
	const token = "1//0gLx9QwErTyUiOpAsDfGhJkLzXcVbNm1234567890abcdefREFRESHTOKENSECRET";
	for (let len = 5800; len < 7600; len += 3) {
		const body = `{"scope":"${"u".repeat(len)}","refresh_token":"${token}","x":"${"t".repeat(3000)}"}`;
		const payload = { details: { request: { headers: { cookie: `SID=${"a".repeat(4500)}` } }, body } };
		assert.doesNotMatch(sanitized(payload), /0gLx9QwE/);
		assert.doesNotMatch(redactClip(`SESSION_COOKIE=${"c".repeat(5000)}\n${body}`), /0gLx9QwE/);
	}
	const phrase = `${"w ".repeat(5000)}"password": "correct horse battery staple cow pony" ${"v ".repeat(5000)}`;
	for (let shift = 0; shift < 200; shift += 3) {
		assert.doesNotMatch(redactClip("p".repeat(shift) + phrase), /correct horse/);
	}
});

test("object keys are redacted too", () => {
	const out = sanitized({ remotes: { ghp_abcdefghijklmnopqrstuvwxyz0123: 1, "https://bob:hunter2pw@git.example/x": 2 } });
	assert.doesNotMatch(out, /abcdefghijklmnop|hunter2pw/);
});

type OtlpSpan = {
	traceId: string;
	spanId: string;
	parentSpanId?: string;
	name: string;
	startTimeUnixNano: string;
	endTimeUnixNano: string;
	status?: { code: number; message?: string };
	attributes: { key: string; value: Record<string, unknown> }[];
};

const getSpans = (payload: Record<string, unknown> | null): OtlpSpan[] => {
	assert.ok(payload, "expected non-null OTLP payload");
	const p = payload as { resourceSpans: { scopeSpans: { spans: OtlpSpan[] }[] }[] };
	return p.resourceSpans[0].scopeSpans[0].spans;
};

const getAttr = (span: OtlpSpan, key: string) => span.attributes.find((a) => a.key === key)?.value;

test("buildOtlpPayload merges span-create and span-update by (traceId, id) without merging generation-create", () => {
	const traceId = "11111111-2222-3333-4444-555555555555";
	const subId = "22222222-3333-4444-5555-666666666666";
	const parentId = "33333333-4444-5555-6666-777777777777";
	const events: IngestionEvent[] = [
		{
			id: "e1",
			type: "span-create",
			timestamp: "2026-01-01T00:00:01Z",
			body: {
				id: subId,
				traceId,
				parentObservationId: parentId,
				name: "subagent:worker",
				startTime: "2026-01-01T00:00:01Z",
				input: "task input",
				model: "claude-sonnet",
				metadata: { a: 1, b: "create" },
			},
		},
		{
			id: "e2",
			type: "generation-create",
			timestamp: "2026-01-01T00:00:02Z",
			body: {
				id: subId,
				traceId,
				parentObservationId: subId,
				name: "subagent:worker:turn-1",
				startTime: "2026-01-01T00:00:02Z",
				endTime: "2026-01-01T00:00:03Z",
				model: "claude-sonnet",
			},
		},
		{
			id: "e3",
			type: "span-update",
			timestamp: "2026-01-01T00:00:05Z",
			body: {
				id: subId,
				traceId,
				name: "should-not-override",
				startTime: "2026-01-01T00:00:99Z",
				parentObservationId: "44444444-5555-6666-7777-888888888888",
				input: "should-not-override",
				model: "should-not-override",
				endTime: "2026-01-01T00:00:05Z",
				output: "done",
				level: "ERROR",
				statusMessage: "boom",
				metadata: { b: "update", c: 3 },
			},
		},
	];
	const spans = getSpans(buildOtlpPayload(events));
	assert.equal(spans.length, 2);
	const merged = spans.find((s) => getAttr(s, "langfuse.observation.type")?.stringValue === "span");
	const gen = spans.find((s) => getAttr(s, "langfuse.observation.type")?.stringValue === "generation");
	assert.ok(merged && gen);
	assert.equal(merged.name, "subagent:worker");
	assert.equal(merged.parentSpanId, toHexId(parentId, 16));
	assert.equal(merged.startTimeUnixNano, String(Date.parse("2026-01-01T00:00:01Z") * 1_000_000));
	assert.equal(merged.endTimeUnixNano, String(Date.parse("2026-01-01T00:00:05Z") * 1_000_000));
	assert.deepEqual(getAttr(merged, "langfuse.observation.input"), { stringValue: "task input" });
	assert.deepEqual(getAttr(merged, "langfuse.observation.output"), { stringValue: "done" });
	assert.deepEqual(getAttr(merged, "langfuse.observation.model.name"), { stringValue: "claude-sonnet" });
	assert.deepEqual(getAttr(merged, "langfuse.observation.level"), { stringValue: "ERROR" });
	assert.deepEqual(getAttr(merged, "langfuse.observation.status_message"), { stringValue: "boom" });
	assert.deepEqual(getAttr(merged, "langfuse.observation.metadata.a"), { intValue: "1" });
	assert.deepEqual(getAttr(merged, "langfuse.observation.metadata.b"), { stringValue: "update" });
	assert.deepEqual(getAttr(merged, "langfuse.observation.metadata.c"), { intValue: "3" });
	assert.deepEqual(merged.status, { code: 2, message: "boom" });
	assert.equal(gen.name, "subagent:worker:turn-1");
	assert.equal(gen.status, undefined);
});

test("buildOtlpPayload computes root span duration across trace-create and child observations", () => {
	const traceId = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
	const events: IngestionEvent[] = [
		{
			id: "t1",
			type: "trace-create",
			timestamp: "2026-01-01T00:00:10Z",
			body: { id: traceId, timestamp: "2026-01-01T00:00:05Z", name: "root", input: "hi" },
		},
		{
			id: "g1",
			type: "generation-create",
			timestamp: "2026-01-01T00:00:12Z",
			body: { id: "1111111111111111", traceId, startTime: "2026-01-01T00:00:02Z", endTime: "2026-01-01T00:00:12Z", name: "gen" },
		},
		{
			id: "s1",
			type: "span-create",
			timestamp: "2026-01-01T00:00:25Z",
			body: { id: "2222222222222222", traceId, startTime: "2026-01-01T00:00:15Z", endTime: "2026-01-01T00:00:25Z", name: "tool" },
		},
		{
			id: "t2",
			type: "trace-create",
			timestamp: "2026-01-01T00:00:30Z",
			body: { id: traceId, timestamp: "2026-01-01T00:00:05Z", endTime: "2026-01-01T00:00:30Z", name: "root", output: "bye" },
		},
	];
	const spans = getSpans(buildOtlpPayload(events));
	const root = spans.find((s) => !s.parentSpanId);
	assert.ok(root);
	assert.equal(root.startTimeUnixNano, String(Date.parse("2026-01-01T00:00:02Z") * 1_000_000));
	assert.equal(root.endTimeUnixNano, String(Date.parse("2026-01-01T00:00:30Z") * 1_000_000));
	assert.deepEqual(getAttr(root, "langfuse.trace.input"), { stringValue: "hi" });
	assert.deepEqual(getAttr(root, "langfuse.trace.output"), { stringValue: "bye" });
});

test("buildOtlpPayload propagates trace identity only (not input/output/metadata) to children from traceMeta or traceContext", () => {
	const traceId = "12345678-1234-1234-1234-1234567890ab";
	const rootEvents: IngestionEvent[] = [
		{
			id: "t1",
			type: "trace-create",
			timestamp: "2026-01-01T00:00:00Z",
			body: {
				id: traceId,
				timestamp: "2026-01-01T00:00:00Z",
				name: "root-trace",
				sessionId: "sess-1",
				tags: ["pi", "phase:tdd"],
				input: "secret-root-in",
				output: "secret-root-out",
				metadata: { cost_usd: 1.5 },
			},
		},
		{
			id: "s1",
			type: "span-create",
			timestamp: "2026-01-01T00:00:01Z",
			body: { id: "abcdef0123456789", traceId, name: "tool:bash" },
		},
	];
	const rootSpans = getSpans(buildOtlpPayload(rootEvents));
	const child = rootSpans.find((s) => s.name === "tool:bash");
	assert.ok(child);
	assert.deepEqual(getAttr(child, "langfuse.trace.name"), { stringValue: "root-trace" });
	assert.deepEqual(getAttr(child, "langfuse.session.id"), { stringValue: "sess-1" });
	assert.deepEqual(getAttr(child, "langfuse.trace.tags"), {
		arrayValue: { values: [{ stringValue: "pi" }, { stringValue: "phase:tdd" }] },
	});
	assert.equal(getAttr(child, "langfuse.trace.input"), undefined);
	assert.equal(getAttr(child, "langfuse.trace.output"), undefined);
	assert.equal(getAttr(child, "langfuse.trace.metadata.cost_usd"), undefined);

	const childOnlySpans = getSpans(
		buildOtlpPayload(
			[
				{
					id: "c1",
					type: "generation-create",
					timestamp: "2026-01-01T00:00:01Z",
					body: { id: "fedcba9876543210", traceId, name: "sub:turn-1", level: "ERROR" },
				},
			],
			{ name: "inherited-trace", sessionId: "sess-2", tags: ["pi", "inherited"] },
		),
	);
	assert.equal(childOnlySpans.length, 1);
	const childGen = childOnlySpans[0];
	assert.deepEqual(getAttr(childGen, "langfuse.trace.name"), { stringValue: "inherited-trace" });
	assert.deepEqual(getAttr(childGen, "langfuse.session.id"), { stringValue: "sess-2" });
	assert.deepEqual(getAttr(childGen, "langfuse.trace.tags"), {
		arrayValue: { values: [{ stringValue: "pi" }, { stringValue: "inherited" }] },
	});
	assert.deepEqual(childGen.status, { code: 2 });

	const noTagsSpans = getSpans(
		buildOtlpPayload(
			[{ id: "c2", type: "span-create", timestamp: "2026-01-01T00:00:01Z", body: { id: "fedcba9876543211", traceId, name: "sub" } }],
			{ name: "inherited-trace", tags: [] },
		),
	);
	assert.equal(getAttr(noTagsSpans[0], "langfuse.trace.tags"), undefined);
});

test("parseStringArrayEnv validates JSON arrays of strings", () => {
	assert.deepEqual(parseStringArrayEnv('["pi","phase:tdd"]'), ["pi", "phase:tdd"]);
	assert.equal(parseStringArrayEnv(undefined), undefined);
	assert.equal(parseStringArrayEnv(""), undefined);
	assert.equal(parseStringArrayEnv("not-json"), undefined);
	assert.equal(parseStringArrayEnv('{"a":1}'), undefined);
	assert.equal(parseStringArrayEnv('["ok",123]'), undefined);
	assert.equal(parseStringArrayEnv("[]"), undefined);
});

test("checkIngestionResponse and checkOtlpResponse flag 207 errors, rejectedSpans, and non-JSON bodies", () => {
	assert.equal(checkIngestionResponse(200, ""), null);
	assert.equal(checkIngestionResponse(200, '{"successes":[{"id":"1"}],"errors":[]}'), null);
	assert.match(checkIngestionResponse(207, '{"errors":[{"id":"1","status":400,"message":"bad"}]}') ?? "", /1 ingestion error/i);
	assert.match(checkIngestionResponse(200, "<html>Cloudflare Access</html>") ?? "", /non-JSON/i);

	assert.equal(checkOtlpResponse(200, ""), null);
	assert.equal(checkOtlpResponse(200, '{"partialSuccess":{}}'), null);
	assert.equal(checkOtlpResponse(200, '{"partialSuccess":{"rejectedSpans":"0"}}'), null);
	assert.match(checkOtlpResponse(200, '{"partialSuccess":{"rejectedSpans":"2","errorMessage":"bad span"}}') ?? "", /2 span\(s\) rejected/i);
	assert.match(checkOtlpResponse(200, "<html>login</html>") ?? "", /non-JSON/i);
});

test("buildOtlpPayload clamps inverted child interval and falls back to ev.id for spanId", () => {
	const traceId = "1234567890abcdef1234567890abcdef";
	const spans = getSpans(
		buildOtlpPayload([
			{
				id: "aabbccddeeff0011",
				type: "span-create",
				timestamp: "2026-01-01T00:00:10Z",
				body: {
					traceId,
					name: "skewed",
					startTime: "2026-01-01T00:00:10Z",
					endTime: "2026-01-01T00:00:05Z",
				},
			},
		]),
	);
	assert.equal(spans.length, 1);
	assert.equal(spans[0].spanId, "aabbccddeeff0011");
	assert.equal(spans[0].endTimeUnixNano, spans[0].startTimeUnixNano);
});

test("redactText hides escaped-JSON secrets and values prefixed with <REDACTED>", () => {
	const escaped = `log: {\\"api_${"key"}\\":\\"${"sup3rsec"}retvalue123\\"}`;
	assert.doesNotMatch(redactText(escaped), /sup3rsecretvalue123/);
	assert.doesNotMatch(redactText(`password=<REDACTED>${"real"}pass99`), /realpass99/);
	assert.equal(redactText("password=<REDACTED> ok"), "password=<REDACTED> ok");
});

const makeAgyMsg = (overrides: Record<string, unknown> = {}) =>
	({
		role: "assistant",
		provider: "antigravity",
		model: "gemini-2.5-pro",
		stopReason: "toolUse",
		usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0 },
		content: [{ type: "toolCall", id: "agy-replay-1", name: "bash", arguments: {} }],
		...overrides,
	}) as Parameters<typeof isAgyBridgeToolHop>[0];

test("isAgyBridgeToolHop returns true for antigravity zero-usage bridge tool hops", () => {
	assert.equal(isAgyBridgeToolHop(makeAgyMsg()), true);
	assert.equal(
		isAgyBridgeToolHop(makeAgyMsg({ content: [{ type: "toolCall", id: "pi-bridge-2", name: "read", arguments: {} }] })),
		true,
	);
	assert.equal(
		isAgyBridgeToolHop(makeAgyMsg({ content: [{ type: "toolCall", id: "agy-native-3", name: "grep", arguments: {} }] })),
		true,
	);
	assert.equal(
		isAgyBridgeToolHop(
			makeAgyMsg({
				content: [
					{ type: "text", text: "   \n\t  " },
					{ type: "toolCall", id: "agy-replay-1", name: "read", arguments: {} },
					{ type: "toolCall", id: "pi-bridge-2", name: "edit", arguments: {} },
					{ type: "toolCall", id: "agy-native-3", name: "bash", arguments: {} },
				],
			}),
		),
		true,
	);
});

test("isAgyBridgeToolHop returns false for non-bridge assistant messages", () => {
	assert.equal(isAgyBridgeToolHop(makeAgyMsg({ provider: "anthropic" })), false);
	assert.equal(isAgyBridgeToolHop(makeAgyMsg({ stopReason: "stop" })), false);
	assert.equal(isAgyBridgeToolHop(makeAgyMsg({ stopReason: "error" })), false);
	assert.equal(isAgyBridgeToolHop(makeAgyMsg({ errorMessage: "upstream reset" })), false);
	assert.equal(isAgyBridgeToolHop(makeAgyMsg({ usage: undefined })), false);
	assert.equal(
		isAgyBridgeToolHop(makeAgyMsg({ usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0, cost: { total: 0.05 } } })),
		false,
	);
	assert.equal(
		isAgyBridgeToolHop(
			makeAgyMsg({
				content: [
					{ type: "thinking", thinking: "reasoning" },
					{ type: "toolCall", id: "agy-native-1", name: "read", arguments: {} },
				],
			}),
		),
		false,
	);
	assert.equal(
		isAgyBridgeToolHop(makeAgyMsg({ content: [{ type: "toolCall", id: "agy-replay-", name: "bash", arguments: {} }] })),
		false,
	);
	assert.equal(
		isAgyBridgeToolHop(makeAgyMsg({ usage: { input: 1, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0 } })),
		false,
	);
	assert.equal(
		isAgyBridgeToolHop(makeAgyMsg({ usage: { input: 0, output: 1, cacheRead: 0, cacheWrite: 0, totalTokens: 0 } })),
		false,
	);
	assert.equal(
		isAgyBridgeToolHop(makeAgyMsg({ usage: { input: 0, output: 0, cacheRead: 5, cacheWrite: 0, totalTokens: 0 } })),
		false,
	);
	assert.equal(
		isAgyBridgeToolHop(makeAgyMsg({ usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 2, totalTokens: 0 } })),
		false,
	);
	assert.equal(
		isAgyBridgeToolHop(makeAgyMsg({ usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 10 } })),
		false,
	);
	assert.equal(
		isAgyBridgeToolHop(
			makeAgyMsg({
				content: [
					{ type: "text", text: "Let me check that." },
					{ type: "toolCall", id: "agy-replay-1", name: "bash", arguments: {} },
				],
			}),
		),
		false,
	);
	assert.equal(isAgyBridgeToolHop(makeAgyMsg({ content: [] })), false);
	assert.equal(isAgyBridgeToolHop(makeAgyMsg({ content: [{ type: "text", text: "" }] })), false);
	assert.equal(
		isAgyBridgeToolHop(makeAgyMsg({ content: [{ type: "toolCall", id: "toolu_123", name: "bash", arguments: {} }] })),
		false,
	);
	assert.equal(
		isAgyBridgeToolHop(
			makeAgyMsg({
				content: [
					{ type: "toolCall", id: "agy-replay-1", name: "read", arguments: {} },
					{ type: "toolCall", id: "toolu_123", name: "bash", arguments: {} },
				],
			}),
		),
		false,
	);
});

test("formatStatusMessage respects capture mode and redacts structured objects", () => {
	assert.equal(formatStatusMessage("secret api_key=" + "abc123" + "def456", "metadata"), undefined);
	assert.equal(formatStatusMessage({ error: "secret" }, "metadata"), undefined);
	assert.equal(formatStatusMessage("   ", "sanitized"), undefined);
	const nested = formatStatusMessage({ credentials: { host: "db.internal", val: "topsecret123" } }, "sanitized");
	assert.ok(nested);
	assert.doesNotMatch(nested, /db\.internal|topsecret123/);
	const quoted = formatStatusMessage({ error: 'password="foo\\"bar_real_secret"' }, "sanitized");
	assert.ok(quoted);
	assert.doesNotMatch(quoted, /bar_real_secret/);
	assert.equal(formatStatusMessage("raw error text", "full"), "raw error text");
});

test("checkIngestionResponse and checkOtlpResponse fail closed on non-object JSON and malformed rejectedSpans", () => {
	for (const body of ['"ok"', "true", "null", "[]"]) {
		assert.ok(checkIngestionResponse(200, body), `ingestion should reject ${body}`);
		assert.ok(checkOtlpResponse(200, body), `otlp should reject ${body}`);
	}
	for (const badErr of ['"boom"', '{"msg":"fail"}', "1"]) {
		assert.ok(
			checkIngestionResponse(200, `{"errors":${badErr}}`),
			`ingestion should reject non-array errors=${badErr}`,
		);
	}
	for (const badPs of ['"error"', "[1,2]", "1"]) {
		assert.ok(
			checkOtlpResponse(200, `{"partialSuccess":${badPs}}`),
			`otlp should reject non-object partialSuccess=${badPs}`,
		);
	}
	for (const val of [true, "all", 1.5, -1, "", [], [0], "0.0", "0x0"]) {
		const body = JSON.stringify({ partialSuccess: { rejectedSpans: val } });
		assert.ok(checkOtlpResponse(200, body), `otlp should reject rejectedSpans=${JSON.stringify(val)}`);
	}
	assert.equal(checkOtlpResponse(200, JSON.stringify({ partialSuccess: { rejectedSpans: 0 } })), null);
	assert.equal(checkOtlpResponse(200, JSON.stringify({ partialSuccess: { rejectedSpans: "0" } })), null);
	assert.ok(checkOtlpResponse(200, JSON.stringify({ partialSuccess: { rejectedSpans: "2" } })));
});

test("buildOtlpPayload preserves outer span-update timestamp when span-create arrives out of order", () => {
	const tid = "trace-ooo-1";
	const sid = "span-ooo-1";
	const payload = buildOtlpPayload([
		{
			id: "e-upd",
			type: "span-update",
			timestamp: "2026-12-20T00:00:10.000Z",
			body: { id: sid, traceId: tid, output: "done" },
		},
		{
			id: "e-cre",
			type: "span-create",
			timestamp: "2026-12-20T00:00:02.000Z",
			body: { id: sid, traceId: tid, name: "orig", startTime: "2026-12-20T00:00:02.000Z" },
		},
	]);
	assert.ok(payload);
	const spans = (payload.resourceSpans as Array<{ scopeSpans: Array<{ spans: Array<Record<string, unknown>> }> }>)[0]
		.scopeSpans[0].spans;
	assert.equal(spans.length, 1);
	assert.ok(BigInt(String(spans[0].endTimeUnixNano)) > BigInt(String(spans[0].startTimeUnixNano)));
	assert.equal(spans[0].name, "orig");
});

test("redactText catches secrets preceded by non-secret labels, newlines, flags, or braces", () => {
	const leakCases: [string, RegExp][] = [
		["Error: password=hunter2value", /hunter2value/],
		["env:API_KEY=hunter2value", /hunter2value/],
		["DEBUG=\nDB_PASSWORD=hunter2value", /hunter2value/],
		[`cmd: ${"TOK"}EN=${"secret1234567890"}`, /secret1234567890/],
		["args: --password=hunter2value", /hunter2value/],
		["log: {password: hunter2value}", /hunter2value/],
		["Environment:\nDB_PASSWORD=hunter2value", /hunter2value/],
		['{"error": "password=hunter2value"}', /hunter2value/],
		['foo="password=hunter2value"', /hunter2value/],
		['msg: "api_key": "hunter2value"', /hunter2value/],
		["<log><password>hunter2value</password></log>", /hunter2value/],
		["name: MESSAGE\nvalue: password=hunter2value", /hunter2value/],
		["password:\n  hunter2value", /hunter2value/],
		["password:\n\n  hunter2value", /hunter2value/],
		["password:\n  c2VjcmV0cGFzc3dvcmQxMg==", /c2VjcmV0/],
		['{"password":\n  c2VjcmV0cGFzcw==}', /c2VjcmV0/],
		["password:\n  abc:def123", /abc:def123/],
		['{"password":\n 12345678}', /12345678/],
	];
	for (const [input, leak] of leakCases) {
		const out = redactText(input);
		assert.doesNotMatch(out, leak, `leaked in: ${JSON.stringify(input)} -> ${JSON.stringify(out)}`);
	}
	// Empty secret env var must not consume the next line's public assignment
	assert.equal(redactText("API_KEY=\nNODE_ENV=production"), "API_KEY=\nNODE_ENV=production");
	assert.equal(redactText("API_KEY=\n  NODE_ENV=production"), "API_KEY=\n  NODE_ENV=production");
	// YAML nested mapping under a secret block key must not redact child key names
	const nestedYaml = redactText("credentials:\n  username: alice\n  password: hunter2value");
	assert.match(nestedYaml, /username: alice/);
	assert.doesNotMatch(nestedYaml, /hunter2value/);

	// Linear-time guard against repeated non-secret key prefixes and blank lines
	for (const adversarial of [
		"a:".repeat(15_000),
		"a=".repeat(15_000),
		"name: a\nvalue: ".repeat(3_000),
		"a:\n ".repeat(15_000),
		`a:${"\n".repeat(25_000)}x`,
	]) {
		const t0 = performance.now();
		redactText(adversarial);
		assert.ok(performance.now() - t0 < 200, `adversarial input took ${performance.now() - t0} ms`);
	}
});

test("inspectOtlpResponse returns exact rejectedCount and parseSpoolEntry rejects malformed elements", () => {
	const r = inspectOtlpResponse(200, JSON.stringify({ partialSuccess: { rejectedSpans: 2 } }));
	assert.equal(r.retryable, false);
	assert.equal(r.rejectedCount, 2);
	assert.equal(parseSpoolEntry([null]), null);
	assert.equal(parseSpoolEntry({ events: [null] }), null);
	assert.equal(parseSpoolEntry([{ type: "trace-create" }]), null);
});

test("redactText matches shared TS/Python redaction vectors", () => {
	const vectors = JSON.parse(
		fs.readFileSync(path.join(path.dirname(new URL(import.meta.url).pathname), "redaction.cases.json"), "utf8"),
	) as { full: Array<{ name: string; parts: string[]; expected: string }> };
	for (const c of vectors.full) {
		assert.equal(redactText(c.parts.join("")), c.expected, `vector ${c.name}`);
	}
});
