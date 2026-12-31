/**
 * Outside Agent Extension for Pi
 *
 * Runs an outside agent (whichever of agy, claude, codex, kiro variants this host enables) through
 * h2-workflow's `scripts/outside-agent.sh run`, which owns agent
 * selection, model table, agy review allowlist, rate-limit state and attempt logging.
 *
 * No OAuth tokens are reused: each outside agent runs as its own official CLI.
 *
 * Tool:    outside_agent { purpose, prompt, runner?, family?, agent?, tier?, model?, effort?, allowEdits?, allowExec?, timeout?, cwd?, rubric? }
 * Command: /outside [status | delegate|review|investigate <prompt>]
 *
 * Env:
 *   OUTSIDE_AGENT_SH          override script path
 *   H2_WORKFLOW_DISABLE_OUTSIDE=1  disable this extension
 */

import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { StringEnum } from "@earendil-works/pi-ai";
import { type ExtensionAPI, truncateHead } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { antigravityOutsideAgentSection, isAntigravityProvider } from "./lib/antigravity-bridge.ts";
import { modelFamily } from "./lib/model-family.ts";
import { describeOutsideAgents, parseUsedLine, usedHeader } from "./lib/outside-text.ts";
import { runCommandArgv } from "./lib/run-command.ts";

type Purpose = "delegate" | "review" | "investigate";
type Family = "claude" | "openai" | "gemini" | "unknown";

const PURPOSES = ["delegate", "review", "investigate"] as const;
const FAMILIES = ["claude", "openai", "gemini", "unknown"] as const;
const MIN_TIMEOUT_S = 1200;
const DEFAULT_TIMEOUT_S: Record<Purpose, number> = {
	delegate: MIN_TIMEOUT_S,
	review: MIN_TIMEOUT_S,
	investigate: MIN_TIMEOUT_S,
};

export function effectiveTimeout(purpose: Purpose, timeout?: number): number {
	return Math.max(MIN_TIMEOUT_S, timeout ?? DEFAULT_TIMEOUT_S[purpose]);
}
const KILL_GRACE_MS = 15_000;
const MAX_OUTPUT_BYTES = 50 * 1024;

function scriptPath(): string {
	const override = process.env.OUTSIDE_AGENT_SH?.trim();
	if (override) return override;
	const here = fileURLToPath(import.meta.url);
	try {
		return path.resolve(path.dirname(fs.realpathSync(here)), "..", "scripts", "outside-agent.sh");
	} catch {
		return path.resolve(path.dirname(here), "..", "scripts", "outside-agent.sh");
	}
}

/** Map the current pi model to outside-agent.sh's `--from` family (so it picks a different agent). */
export function familyOf(provider?: string, id?: string): Family {
	const f = modelFamily(`${provider ?? ""}/${id ?? ""}`);
	return f === "gpt" ? "openai" : f === "gemini" ? "gemini" : f === "claude" ? "claude" : "unknown";
}

interface HostOutsideAgents {
	agents: string[];
	families: string[];
	runners: string[];
	capabilities?: Record<string, string[]>;
}

/** Agents enabled by host-local.json (or legacy outside-agents.conf); read once at load (`/reload` after editing). */
function readHostOutsideAgents(): HostOutsideAgents | undefined {
	try {
		const out = execFileSync("bash", [scriptPath(), "status", "--json"], {
			encoding: "utf-8",
			timeout: 5000,
			stdio: ["ignore", "pipe", "ignore"],
		});
		const parsed = JSON.parse(out) as Partial<HostOutsideAgents>;
		if (!Array.isArray(parsed.agents)) return undefined;
		return {
			agents: parsed.agents,
			families: parsed.families ?? [],
			runners: parsed.runners ?? [],
			...(parsed.capabilities ? { capabilities: parsed.capabilities } : {}),
		};
	} catch {
		return undefined;
	}
}

interface RunArgs {
	purpose: Purpose;
	prompt: string;
	from: Family;
	runner?: string;
	family?: string;
	agent?: string;
	tier?: "better" | "normal";
	model?: string;
	effort?: string;
	allowEdits?: boolean;
	allowExec?: boolean;
	needs?: string[];
	timeout?: number;
	cwd: string;
	rubric?: boolean;
}

export function buildArgv(a: RunArgs): string[] {
	const argv = ["run", "--purpose", a.purpose, "--from", a.from, "--cwd", a.cwd];
	if (a.timeout !== undefined) argv.push("--timeout", String(effectiveTimeout(a.purpose, a.timeout)));
	if (a.allowEdits) argv.push("--allow-edits");
	if (a.allowExec) argv.push("--allow-exec");
	for (const n of a.needs ?? []) argv.push("--needs", n);
	if (a.runner) argv.push("--runner", a.runner);
	if (a.family) argv.push("--family", a.family);
	if (a.agent) argv.push("--agent", a.agent);
	if (a.tier) argv.push("--tier", a.tier);
	if (a.model) argv.push("--model", a.model);
	if (a.effort) argv.push("--effort", a.effort);
	if (a.rubric) argv.push("--rubric");
	argv.push("--", a.prompt);
	return argv;
}

interface RunResult {
	code: number | null;
	stdout: string;
	stderr: string;
}

async function runScript(argv: string[], timeoutS: number, signal?: AbortSignal): Promise<RunResult> {
	// The script enforces --timeout per agent; this timeout is a backstop.
	// Own process group + stopGroupOnExit prevents tty hijacks (agy SIGTTIN) and orphan leaks on Pi exit.
	const r = await runCommandArgv("bash", [scriptPath(), ...argv], {
		cwd: process.cwd(),
		timeoutMs: timeoutS * 1000 * 3 + KILL_GRACE_MS,
		signal,
		env: { ...process.env, POLISH_DISABLE: "1" },
		separateStreams: true,
	});
	return { code: r.exitCode, stdout: r.stdout ?? "", stderr: r.stderr ?? "" };
}

export function lastLines(s: string, maxLines = 3, maxChars = 400): string {
	const lines = s
		.split("\n")
		.map((l) => l.trim())
		.filter(Boolean)
		.slice(-maxLines);
	const joined = lines.join("\n");
	return joined.length > maxChars ? `…${joined.slice(-(maxChars - 1))}` : joined;
}

export default function (pi: ExtensionAPI) {
	if (process.env.H2_WORKFLOW_DISABLE_OUTSIDE === "1") return;

	const run = async (a: RunArgs, signal?: AbortSignal) => {
		if (!fs.existsSync(scriptPath())) {
			return { ok: false, text: `outside-agent script not found at ${scriptPath()} (check h2-workflow/scripts/outside-agent.sh or set OUTSIDE_AGENT_SH)` };
		}
		const r = await runScript(buildArgv(a), effectiveTimeout(a.purpose, a.timeout), signal);
		if (r.code === 0) {
			const body = r.stdout.trim();
			const used = parseUsedLine(r.stderr);
			if (!body) {
				return {
					ok: false,
					text: `outside agent exited 0 with empty output${used ? ` (${usedHeader(used)})` : ""}`,
				};
			}
			if (!used) {
				return {
					ok: false,
					text: `outside agent exited 0 without used= metadata (stderr: ${lastLines(r.stderr) || "empty"})`,
				};
			}
			const t = truncateHead(body, { maxBytes: MAX_OUTPUT_BYTES });
			return { ok: true, text: `${usedHeader(used)}\n${t.content}${t.truncated ? "\n[output truncated]" : ""}` };
		}
		// Exit 2 = no outside agent worked: report its last stderr lines, do not work around it.
		const why = lastLines(r.stderr) || lastLines(r.stdout) || `exit ${r.code}`;
		return { ok: false, text: `outside agent failed (exit ${r.code}): ${why}` };
	};

	pi.on("tool_result", (event) => {
		if (event.toolName !== "outside_agent") return;
		if ((event.details as { isError?: boolean } | undefined)?.isError) return { isError: true };
	});

	const host = readHostOutsideAgents();
	const hostList = (items: string[] | undefined) => (items && items.length > 0 ? items.join(", ") : "none on this host");

	pi.on("before_agent_start", (event, ctx) => {
		if (!isAntigravityProvider(ctx.model?.provider)) return;
		if (!event.systemPromptOptions?.sections) return;
		event.systemPromptOptions.sections["h2-outside-agent"] = antigravityOutsideAgentSection({
			host,
			scriptPath: scriptPath(),
			from: familyOf(ctx.model?.provider, ctx.model?.id),
		});
	});

	pi.registerTool({
		name: "outside_agent",
		label: "Outside Agent",
		description: [
			"Run an outside agent via h2-workflow's outside-agent.sh.",
			describeOutsideAgents(host),
			"Use for an independent cross-model review, investigation, or delegated task.",
			"For review/investigate the script prefers a different model family than yours; narrow the pool with `runner` and/or `family`, or pin one with `agent`.",
			"The result starts with the agent and model that actually ran. On failure, report the error and do not work around it.",
		].join(" "),
		parameters: Type.Object({
			purpose: StringEnum(PURPOSES, { description: "delegate | review | investigate" }),
			prompt: Type.String({ description: "Self-contained prompt: request, acceptance checks, diff/test output as needed" }),
			runner: Type.Optional(Type.String({ description: `Filter by runner/transport (${hostList(host?.runners)})` })),
			family: Type.Optional(Type.String({ description: `Filter by model family (${hostList(host?.families)})` })),
			agent: Type.Optional(Type.String({ description: `Force a specific agent (${hostList(host?.agents)})` })),
			tier: Type.Optional(StringEnum(["better", "normal"] as const, { description: "Model tier override (better | normal). Default: review/investigate=better, delegate=normal" })),
			model: Type.Optional(Type.String({ description: "Explicit model for agy or pi (Pi: provider/id)" })),
			effort: Type.Optional(StringEnum(["low", "medium", "high", "xhigh", "max"] as const, { description: "agy effort; needs model" })),
			allowEdits: Type.Optional(Type.Boolean({ description: "Let a delegate edit files. Default false" })),
			allowExec: Type.Optional(Type.Boolean({ description: "review only: let the reviewer run commands (tests, scripts) with the repo write-protected by an OS sandbox (macOS). Default false" })),
			needs: Type.Optional(
				Type.Array(StringEnum(["git_read"] as const), {
					description: "review only: keep only agents that can run read-only git commands (git show/diff/log). Fails instead of falling back when none qualify; never widens permissions",
				}),
			),
			timeout: Type.Optional(Type.Number({ description: "Seconds per agent (default and minimum 1200)" })),
			cwd: Type.Optional(Type.String({ description: "Working directory (default: session cwd)" })),
			rubric: Type.Optional(Type.Boolean({ description: "Append evaluator rubric (review only)" })),
		}),
		async execute(_id, params, signal, onUpdate, ctx) {
			const from = familyOf(ctx.model?.provider, ctx.model?.id);
			onUpdate?.({ content: [{ type: "text", text: `outside agent: ${params.purpose} (from ${from})…` }], details: {} });
			const res = await run(
				{
					purpose: params.purpose as Purpose,
					prompt: params.prompt,
					from,
					runner: params.runner,
					family: params.family,
					agent: params.agent,
					tier: params.tier as RunArgs["tier"],
					model: params.model,
					effort: params.effort as string | undefined,
					allowEdits: params.allowEdits,
					allowExec: params.allowExec,
					needs: params.needs as string[] | undefined,
					timeout: params.timeout,
					cwd: params.cwd ? path.resolve(ctx.cwd, params.cwd) : ctx.cwd,
					rubric: params.rubric,
				},
				signal,
			);
			return { content: [{ type: "text", text: res.text }], details: { isError: !res.ok } };
		},
	});

	pi.registerCommand("outside", {
		description: `Outside agent via h2-workflow (${hostList(host?.agents)}): /outside status | /outside <delegate|review|investigate> <prompt>`,
		handler: async (args, ctx) => {
			const text = (args ?? "").trim();
			if (!text || text === "status") {
				if (!fs.existsSync(scriptPath())) {
					ctx.ui.notify(`outside-agent script not found at ${scriptPath()}`, "error");
					return;
				}
				const r = await runScript(["status"], 60);
				ctx.ui.notify(`outside-agent (${scriptPath()}):\n${(r.stdout + r.stderr).trim()}`, r.code === 0 ? "info" : "warning");
				return;
			}
			const [purpose, ...rest] = text.split(/\s+/);
			if (!PURPOSES.includes(purpose as Purpose) || rest.length === 0) {
				ctx.ui.notify("Usage: /outside status | /outside <delegate|review|investigate> <prompt>", "warning");
				return;
			}
			const from = familyOf(ctx.model?.provider, ctx.model?.id);
			ctx.ui.notify(`outside agent: ${purpose} (from ${from}) running…`, "info");
			const res = await run({ purpose: purpose as Purpose, prompt: rest.join(" "), from, cwd: ctx.cwd });
			ctx.ui.notify(res.text, res.ok ? "info" : "error");
		},
	});
}

export { FAMILIES };
