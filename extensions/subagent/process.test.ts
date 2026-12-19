import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { test } from "node:test";
import { killProcessTree, OWN_PROCESS_GROUP } from "./process.ts";

const alive = (pid: number) => {
	try {
		process.kill(pid, 0);
		return true;
	} catch {
		return false;
	}
};

test("killProcessTree also stops what the child started", { skip: !OWN_PROCESS_GROUP }, async () => {
	const proc = spawn("bash", ["-c", "sleep 30 & echo $!; wait"], { detached: OWN_PROCESS_GROUP, stdio: ["ignore", "pipe", "ignore"] });
	const [chunk] = (await once(proc.stdout, "data")) as [Buffer];
	const grandchild = Number(chunk.toString().trim());
	assert.ok(alive(grandchild));
	assert.equal(killProcessTree(proc, "SIGTERM"), true);
	await once(proc, "exit");
	for (let i = 0; i < 50 && alive(grandchild); i++) await new Promise((r) => setTimeout(r, 20));
	assert.equal(alive(grandchild), false);
});

test("a tracked group is stopped when the parent exits", { skip: !OWN_PROCESS_GROUP }, async () => {
	const script = `
		import { spawn } from "node:child_process";
		import { stopGroupOnExit } from ${JSON.stringify(new URL("./process.ts", import.meta.url).href)};
		const proc = spawn("bash", ["-c", "sleep 30 & echo $!; wait"], { detached: true, stdio: ["ignore", "pipe", "ignore"] });
		stopGroupOnExit(proc);
		proc.stdout.once("data", (d) => { process.stdout.write(d); process.exit(0); });
	`;
	const parent = spawn(process.execPath, ["--input-type=module", "-e", script], { stdio: ["ignore", "pipe", "inherit"] });
	let out = "";
	parent.stdout.on("data", (d) => (out += d));
	await once(parent, "close");
	const grandchild = Number(out.trim());
	assert.ok(grandchild > 0, out);
	for (let i = 0; i < 50 && alive(grandchild); i++) await new Promise((r) => setTimeout(r, 20));
	assert.equal(alive(grandchild), false);
});
