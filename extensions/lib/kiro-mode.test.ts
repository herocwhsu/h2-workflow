import assert from "node:assert/strict";
import { test } from "node:test";
import { kiroMode } from "./kiro-mode.ts";

test("explicit modes override state; invalid or absent config falls back to state", () => {
	assert.equal(kiroMode('{"kiroGateway":{"mode":"none"}}', true), "none");
	assert.equal(kiroMode('{"kiroGateway":{"mode":"local"}}', false), "local");
	assert.equal(kiroMode('invalid', true), "local");
	assert.equal(kiroMode('{}', false), "none");
});
