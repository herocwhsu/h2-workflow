/** Pure helpers for extensions/langfuse-trace.ts: config, message helpers, and re-exports. */

import * as fs from "node:fs";
import * as path from "node:path";
import type { AssistantMessage } from "@earendil-works/pi-ai";
import type { CaptureMode } from "./langfuse-redact.ts";

export * from "./langfuse-otlp.ts";
export * from "./langfuse-redact.ts";
export * from "./langfuse-spool.ts";

export type ApiMode = "ingestion" | "otel";

export interface LangfuseConfig {
	host: string;
	publicKey: string;
	secretKey: string;
	cfClientId?: string;
	cfClientSecret?: string;
	apiMode: ApiMode;
	capture: CaptureMode;
	source: "env" | "file" | "none";
}

export function parseEnvFile(filePath: string): Record<string, string> {
	const result: Record<string, string> = {};
	if (!fs.existsSync(filePath)) return result;
	try {
		const raw = fs.readFileSync(filePath, "utf-8");
		for (const line of raw.split("\n")) {
			const trimmed = line.trim();
			if (!trimmed || trimmed.startsWith("#")) continue;
			const eq = trimmed.indexOf("=");
			if (eq <= 0) continue;
			const key = trimmed.slice(0, eq).trim();
			let val = trimmed.slice(eq + 1).trim();
			if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
				val = val.slice(1, -1);
			}
			result[key] = val;
		}
	} catch {
		// Fail open
	}
	return result;
}

export function parseCaptureMode(raw: string | undefined): CaptureMode {
	const v = raw?.trim().toLowerCase();
	if (v === "metadata" || v === "sanitized" || v === "full") return v;
	return "sanitized";
}

export function parseApiMode(raw: string | undefined): ApiMode {
	const v = raw?.trim().toLowerCase();
	if (v === "otel" || v === "v4") return "otel";
	return "ingestion";
}

export function parseStringArrayEnv(raw: string | undefined): string[] | undefined {
	if (!raw?.trim()) return undefined;
	try {
		const parsed: unknown = JSON.parse(raw);
		if (Array.isArray(parsed) && parsed.length > 0 && parsed.every((item) => typeof item === "string")) {
			return parsed;
		}
	} catch {
		// Invalid JSON env value
	}
	return undefined;
}

export function loadConfig(agentDir: string, env: NodeJS.ProcessEnv = process.env): LangfuseConfig {
	const envFile = path.join(agentDir, "langfuse.env");
	const fileVars = parseEnvFile(envFile);

	const envHost = env.LANGFUSE_HOST?.trim() || env.LANGFUSE_BASE_URL?.trim();
	const envPk = env.LANGFUSE_PUBLIC_KEY?.trim();
	const envSk = env.LANGFUSE_SECRET_KEY?.trim();

	const hasEnvCreds = Boolean(envPk && envSk);
	const host = (envHost || fileVars.LANGFUSE_HOST || fileVars.LANGFUSE_BASE_URL || "http://localhost:3000").replace(
		/\/+$/,
		"",
	);
	const publicKey = hasEnvCreds ? envPk! : (fileVars.LANGFUSE_PUBLIC_KEY || "");
	const secretKey = hasEnvCreds ? envSk! : (fileVars.LANGFUSE_SECRET_KEY || "");
	const cfClientId = (env.CF_ACCESS_CLIENT_ID?.trim() || fileVars.CF_ACCESS_CLIENT_ID || "").trim();
	const cfClientSecret = (env.CF_ACCESS_CLIENT_SECRET?.trim() || fileVars.CF_ACCESS_CLIENT_SECRET || "").trim();
	const apiMode = parseApiMode(env.LANGFUSE_API_MODE || fileVars.LANGFUSE_API_MODE);
	const capture = parseCaptureMode(env.LANGFUSE_CAPTURE || fileVars.LANGFUSE_CAPTURE);

	const validKeys = publicKey.startsWith("pk-lf-") && secretKey.startsWith("sk-lf-");
	return {
		host,
		publicKey: validKeys ? publicKey : "",
		secretKey: validKeys ? secretKey : "",
		...(cfClientId && cfClientSecret ? { cfClientId, cfClientSecret } : {}),
		apiMode,
		capture,
		source: validKeys ? (hasEnvCreds ? "env" : "file") : "none",
	};
}

export function inferSkillAndTask(promptText: string, cwd: string): { skillName: string; taskType: string } {
	const trimmed = promptText.trim();
	const skillCmd = trimmed.match(/^\/skill:([a-z0-9._-]+)/i);
	if (skillCmd) return { skillName: skillCmd[1].toLowerCase(), taskType: "skill" };

	const slashCmd = trimmed.match(/^\/([a-z0-9._-]+)/i);
	if (slashCmd) return { skillName: slashCmd[1].toLowerCase(), taskType: "workflow" };

	if (process.env.PI_LANGFUSE_AGENT_NAME) {
		return { skillName: `subagent:${process.env.PI_LANGFUSE_AGENT_NAME}`, taskType: "subagent" };
	}

	return { skillName: `pi:${path.basename(cwd) || "session"}`, taskType: "interactive" };
}

/** Subagent role names do not say which model family ran; the parent passes what actually did. */
export function subagentModelMeta(): { model_family?: string; model_fallback?: boolean } {
	const family = process.env.PI_LANGFUSE_MODEL_FAMILY?.trim();
	if (!family) return {};
	return { model_family: family, model_fallback: process.env.PI_LANGFUSE_MODEL_FALLBACK === "1" };
}

export function extractAssistantText(msg: AssistantMessage): string {
	const textParts: string[] = [];
	const toolCalls: string[] = [];
	for (const part of msg.content) {
		if (part.type === "text" && part.text.trim()) {
			textParts.push(part.text);
		} else if (part.type === "toolCall") {
			toolCalls.push(part.name);
		}
	}
	let out = textParts.join("\n").trim();
	if (toolCalls.length > 0) {
		const suffix = `[tool_calls: ${toolCalls.join(", ")}]`;
		out = out ? `${out}\n${suffix}` : suffix;
	}
	return out;
}

const AGY_BRIDGE_TOOL_PREFIXES = ["agy-replay-", "pi-bridge-", "agy-native-"] as const;

export function isAgyBridgeToolHop(msg: AssistantMessage): boolean {
	if (msg.provider !== "antigravity" || msg.stopReason !== "toolUse") return false;
	if (msg.errorMessage) return false;
	if (!msg.usage) return false;
	if (
		(msg.usage.input ?? 0) !== 0 ||
		(msg.usage.output ?? 0) !== 0 ||
		(msg.usage.cacheRead ?? 0) !== 0 ||
		(msg.usage.cacheWrite ?? 0) !== 0 ||
		(msg.usage.totalTokens ?? 0) !== 0 ||
		(msg.usage.cost?.total ?? 0) !== 0
	) {
		return false;
	}
	let toolCallCount = 0;
	for (const part of msg.content) {
		if (part.type === "text" && part.text.trim().length > 0) return false;
		if (part.type === "thinking" && part.thinking.trim().length > 0) return false;
		if (part.type === "toolCall") {
			if (
				typeof part.id !== "string" ||
				!AGY_BRIDGE_TOOL_PREFIXES.some((p) => part.id.startsWith(p) && part.id.length > p.length)
			) {
				return false;
			}
			toolCallCount += 1;
		}
	}
	return toolCallCount > 0;
}
