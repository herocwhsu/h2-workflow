import assert from "node:assert/strict";
import { test } from "node:test";
import { keyResolves } from "./kiro-key.ts";

test("command key resolves only when the command prints a value", () => {
	assert.equal(keyResolves("!agent-cred get kiro-gateway proxy-key", () => "sk-123\n", {}), true);
	assert.equal(keyResolves("!agent-cred get kiro-gateway proxy-key", () => "  \n", {}), false);
	assert.equal(
		keyResolves("!agent-cred get kiro-gateway proxy-key", () => {
			throw new Error("exit 1");
		}, {}),
		false,
	);
});

test("env key resolves only when the variable is set and non-empty", () => {
	assert.equal(keyResolves("$KIRO_PROXY_KEY", () => "", { KIRO_PROXY_KEY: "k" }), true);
	assert.equal(keyResolves("$KIRO_PROXY_KEY", () => "", { KIRO_PROXY_KEY: "" }), false);
	assert.equal(keyResolves("$KIRO_PROXY_KEY", () => "", {}), false);
});

test("a literal key resolves when non-empty", () => {
	assert.equal(keyResolves("literal", () => "", {}), true);
	assert.equal(keyResolves("", () => "", {}), false);
});
