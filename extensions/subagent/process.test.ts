import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { test } from "node:test";
import { killProcessTree, OWN_PROCESS_GROUP, stopGroupOnExit } from "./process.ts";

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

test("Ctrl-C (SIGINT) on Pi still stops the child, and Pi still exits from it", { skip: !OWN_PROCESS_GROUP }, async () => {
	const script = `
		import { spawn } from "node:child_process";
		import { stopGroupOnExit } from ${JSON.stringify(new URL("./process.ts", import.meta.url).href)};
		const proc = spawn("bash", ["-c", "echo $$; exec sleep 30"], { detached: true, stdio: ["ignore", "pipe", "ignore"] });
		stopGroupOnExit(proc);
		proc.stdout.once("data", (d) => process.stdout.write(d));
		setInterval(() => {}, 1000);
	`;
	const parent = spawn(process.execPath, ["--input-type=module", "-e", script], { stdio: ["ignore", "pipe", "inherit"] });
	const [chunk] = (await once(parent.stdout, "data")) as [Buffer];
	const child = Number(chunk.toString().trim());
	parent.kill("SIGINT");
	const [, signal] = await once(parent, "exit");
	assert.equal(signal, "SIGINT");
	for (let i = 0; i < 50 && alive(child); i++) await new Promise((r) => setTimeout(r, 20));
	assert.equal(alive(child), false);
});

test("no signal listener is left once every child has closed", { skip: !OWN_PROCESS_GROUP }, async () => {
	const before = process.listenerCount("SIGINT");
	const proc = spawn("true", [], { detached: true, stdio: "ignore" });
	const release = stopGroupOnExit(proc);
	assert.equal(process.listenerCount("SIGINT"), before + 1);
	await once(proc, "exit");
	release();
	assert.equal(process.listenerCount("SIGINT"), before);
});
