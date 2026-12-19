import assert from "node:assert/strict";
import { test } from "node:test";
import { parseCheckOutput, parseRecordOutput, untilLabel } from "./limits-client.ts";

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
