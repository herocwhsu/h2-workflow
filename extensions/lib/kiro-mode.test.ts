import assert from "node:assert/strict";
import { test } from "node:test";
import { kiroMode, kiroStatePath } from "./kiro-mode.ts";

test("state path honors the gateway override", () => {
	assert.equal(kiroStatePath("/agent", "/custom/state"), "/custom/state");
	assert.equal(kiroStatePath("/agent", ""), "/agent/kiro-gateway.state");
});

test("explicit modes override state; invalid or absent config falls back to state", () => {
	assert.equal(kiroMode('{"kiroGateway":{"mode":"none"}}', true), "none");
	assert.equal(kiroMode('{"kiroGateway":{"mode":"local"}}', false), "local");
	assert.equal(kiroMode('invalid', true), "local");
	assert.equal(kiroMode('{}', false), "none");
});
