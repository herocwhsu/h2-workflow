import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { test } from "node:test";
import { redactSecrets } from "./redact.ts";

test("key-like tokens are replaced, the rest of the message survives", () => {
	const out = redactSecrets(
		"401 Incorrect API key provided: sk-proj-abcDEF1234567890xyz. Bearer eyJhbGciOiJIUzI1NiJ9.e30.abc ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8 AIzaSyA1234567890abcdefghijklmnopqrstu",
	);
	assert.doesNotMatch(out, /sk-proj-abc|eyJhbGci|ghp_A1b2|AIzaSyA123/);
	assert.match(out, /Incorrect API key provided/);
	assert.equal((out.match(/\[redacted\]/g) ?? []).length, 4);
});

test("ordinary text is unchanged", () => {
	assert.equal(redactSecrets('Model "kiro-claude/claude-opus-5.5" not found'), 'Model "kiro-claude/claude-opus-5.5" not found');
});

test("redactSecrets matches shared short redaction vectors", () => {
	const vectors = JSON.parse(
		fs.readFileSync(path.join(path.dirname(new URL(import.meta.url).pathname), "redaction.cases.json"), "utf8"),
	) as { short: Array<{ name: string; parts: string[]; expected: string }> };
	for (const c of vectors.short) {
		assert.equal(redactSecrets(c.parts.join("")), c.expected, `vector ${c.name}`);
	}
});
