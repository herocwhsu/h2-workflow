import assert from "node:assert/strict";
import { test } from "node:test";
import { parseCheckDetails, parseCheckOutput, parseRecordOutput, rankByQuota, untilLabel } from "./limits-client.ts";

test("record output is read defensively", () => {
	assert.deepEqual(parseRecordOutput('{"limited": true, "key": "group:claude-sub", "kind": "exhausted", "n": "x", "until": "2026-12-19T15:03:00+08:00"}'), {
		limited: true,
		key: "group:claude-sub",
		kind: "exhausted",
		until: "2026-12-19T15:03:00+08:00",
	});
	assert.deepEqual(parseRecordOutput('{"limited": false}'), { limited: false });
	assert.deepEqual(parseRecordOutput("garbage"), { limited: false });
	assert.deepEqual(parseRecordOutput(undefined), { limited: false });
});

test("check output maps model specs to their until", () => {
	assert.deepEqual(
		parseCheckOutput('{"model:antigravity/gemini-4-neon": {"key": "group:antigravity", "until": "2026-12-19T15:00:00+08:00", "kind": "exhausted"}}'),
		{ "antigravity/gemini-4-neon": "2026-12-19T15:00:00+08:00" },
	);
	assert.deepEqual(parseCheckOutput("nope"), {});
});

test("untilLabel shows the time, and the date when it is not today", () => {
	const now = new Date("2026-12-19T06:00:00Z");
	const tz = "Asia/Taipei";
	assert.equal(untilLabel("2026-12-19T15:03:00+08:00", now, tz), "15:03");
	assert.equal(untilLabel("2026-12-21T17:00:00+08:00", now, tz), "12-21 17:00");
});

 test("quota metadata is parsed independently of old blocked output", async () => {
 const { parseQuotaOutput } = await import("./limits-client.ts");
 assert.deepEqual(parseQuotaOutput('{"model:a/x":{"group":"g","band":1,"bucket":8},"model:b/y":{"until":"x"}}'), {"a/x":{band:1,bucket:8}});
 assert.deepEqual(parseQuotaOutput('{}'), {});
 });

 test("quota warning formats demoted estimates only", async () => {
 const { quotaWarning } = await import("./limits-client.ts");
 assert.equal(quotaWarning("claude-sub", {band:1, usedRatio:0.83, source:"estimate", at:"2026-12-19T15:48:00Z"}, "UTC"), "quota: claude-sub 83% (estimate, 15:48) — current model is in a demoted group; other providers are preferred for subagents");
 assert.equal(quotaWarning("claude-sub", {band:2, usedRatio:0.92, window:"5h", source:"server", at:"2026-12-19T15:48:00Z"}, "UTC"), "quota: claude-sub 92% of 5h (server, 15:48) — current model is in a demoted group; other providers are preferred for subagents");
 assert.equal(quotaWarning("x", {band:0, usedRatio:0.1, source:"server", at:"2026-12-19T15:48:00Z"}, "UTC"), undefined);
 });

test("rankByQuota puts blocked last, then demoted groups, then fuller buckets, keeping ties in order", () => {
	const out = JSON.stringify({
		"model:anthropic/haiku": { group: "claude-sub", band: 1, bucket: 8 },
		"model:openai-codex/luna": { group: "chatgpt-sub", band: 0, bucket: 0 },
		"model:a/blocked": { group: "x", band: 0, bucket: 0, until: "2099-01-01T00:00:00Z" },
		"model:b/tie": { group: "y", band: 0, bucket: 0 },
	});
	assert.deepEqual(rankByQuota(["a/blocked", "anthropic/haiku", "openai-codex/luna", "b/tie"], out), [
		"openai-codex/luna",
		"b/tie",
		"anthropic/haiku",
		"a/blocked",
	]);
	assert.deepEqual(rankByQuota(["x/1", "x/2"], undefined), ["x/1", "x/2"]);
});

test("parseCheckDetails surfaces malformed JSON and backend _errors explicitly", () => {
	const bad = parseCheckDetails("not json");
	assert.deepEqual(bad.blocked, {});
	assert.deepEqual(bad.quota, {});
	assert.match(bad.error ?? "", /invalid json/i);

	const withErr = parseCheckDetails(JSON.stringify({
		"model:a/x": { group: "g", band: 1, bucket: 7, until: "2099-01-01T00:00:00Z" },
		_errors: ["quota: boom"],
	}));
	assert.equal(withErr.blocked["a/x"], "2099-01-01T00:00:00Z");
	assert.deepEqual(withErr.quota["a/x"], { band: 1, bucket: 7 });
	assert.match(withErr.error ?? "", /quota: boom/);

	const clean = parseCheckDetails(JSON.stringify({
		"model:a/x": { group: "g", band: 0, bucket: 2 },
	}));
	assert.equal(clean.error, undefined);
});
