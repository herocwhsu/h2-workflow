/** Subagent child results: their shape, how a child's exit is classified, and what is reported from it. */

import type { Message } from "@earendil-works/pi-ai";
import type { AgentSource } from "./agents.ts";

const PER_TASK_OUTPUT_CAP = 50 * 1024;

export interface UsageStats {
	input: number;
	output: number;
	cacheRead: number;
	cacheWrite: number;
	cost: number;
	contextTokens: number;
	turns: number;
}

export type ChildStatus = "pending" | "running" | "completed" | "failed" | "aborted";

export interface SingleResult {
	agent: string;
	agentSource: AgentSource | "unknown";
	task: string;
	status: ChildStatus;
	exitCode: number | null;
	messages: Message[];
	stderr: string;
	usage: UsageStats;
	model?: string;
	/** `agent → provider/model [family, …]`, set once the model is picked. */
	modelLabel?: string;
	stopReason?: string;
	errorMessage?: string;
	/** The provider's own error from the child's last message, unlike the synthesized exit-code text. */
	providerError?: string;
	terminationSignal?: NodeJS.Signals;
	step?: number;
}

export interface SubagentDetails {
	mode: "single" | "parallel" | "chain";
	results: SingleResult[];
	isError: boolean;
}

export function getFinalOutput(messages: Message[]): string {
	for (let i = messages.length - 1; i >= 0; i--) {
		const msg = messages[i];
		if (msg.role === "assistant") {
			const parts: string[] = [];
			for (const part of msg.content) {
				if (part.type === "text" && part.text.trim().length > 0) parts.push(part.text);
			}
			if (parts.length > 0) return parts.join("\n");
		}
	}
	return "";
}

export function isFailedResult(result: SingleResult): boolean {
	return result.status === "failed" || result.status === "aborted";
}

export function getFailureEvidence(result: SingleResult): string {
	const evidence: string[] = [];
	const seen = new Set<string>();
	const add = (label: string, value: string | undefined) => {
		const text = value?.trim();
		if (!text || seen.has(text)) return;
		seen.add(text);
		evidence.push(`${label}: ${text}`);
	};

	add("Error", result.errorMessage);
	add("Signal", result.terminationSignal);
	add("stderr", result.stderr);
	add("Assistant output", getFinalOutput(result.messages));
	return evidence.join("\n\n") || "(no output)";
}

export function getFailureSummary(result: SingleResult): string {
	return (
		result.errorMessage?.trim() ||
		(result.terminationSignal ? `Terminated by signal ${result.terminationSignal}` : "") ||
		result.stderr.trim() ||
		getFinalOutput(result.messages) ||
		"(no output)"
	);
}

export function getResultOutput(result: SingleResult): string {
	return isFailedResult(result) ? getFailureEvidence(result) : getFinalOutput(result.messages) || "(no output)";
}

export function truncateParallelOutput(output: string): string {
	const byteLength = Buffer.byteLength(output, "utf8");
	if (byteLength <= PER_TASK_OUTPUT_CAP) return output;

	let truncated = output.slice(0, PER_TASK_OUTPUT_CAP);
	while (Buffer.byteLength(truncated, "utf8") > PER_TASK_OUTPUT_CAP) {
		truncated = truncated.slice(0, -1);
	}
	return `${truncated}\n\n[Output truncated: ${byteLength - Buffer.byteLength(truncated, "utf8")} bytes omitted. Full output preserved in tool details.]`;
}

export type DisplayItem = { type: "text"; text: string } | { type: "toolCall"; name: string; args: Record<string, any> };

export function getDisplayItems(messages: Message[]): DisplayItem[] {
	const items: DisplayItem[] = [];
	for (const msg of messages) {
		if (msg.role === "assistant") {
			for (const part of msg.content) {
				if (part.type === "text") items.push({ type: "text", text: part.text });
				else if (part.type === "toolCall") items.push({ type: "toolCall", name: part.name, args: part.arguments });
			}
		}
	}
	return items;
}

export function createUnstartedResult(
	agent: string,
	task: string,
	step: number | undefined,
	status: "aborted" | "failed",
	errorMessage?: string,
): SingleResult {
	return {
		agent,
		agentSource: "unknown",
		task,
		status,
		exitCode: null,
		messages: [],
		stderr: "",
		usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, cost: 0, contextTokens: 0, turns: 0 },
		errorMessage,
		step,
	};
}

export function madeToolCalls(result: SingleResult): boolean {
	return result.messages.some(
		(m) => m.role === "toolResult" || (m.role === "assistant" && m.content.some((part) => part.type === "toolCall")),
	);
}

export interface ProcessOutcome {
	code: number | null;
	signal: NodeJS.Signals | null;
	spawnError?: Error;
}

function emptyOutputErrorMessage(
	result: Pick<SingleResult, "stopReason" | "errorMessage"> & { messages?: Message[]; usage?: Partial<UsageStats> },
): string {
	const hasThinking = Boolean(
		result.messages?.some((m) => m.role === "assistant" && m.content.some((p) => p.type === "thinking")),
	);
	const hasToolCalls = Boolean(
		result.messages?.some(
			(m) => m.role === "toolResult" || (m.role === "assistant" && m.content.some((p) => p.type === "toolCall")),
		),
	);
	const details = [
		`stopReason=${result.stopReason ?? "unknown"}`,
		`turns=${result.usage?.turns ?? 0}`,
		`outputTokens=${result.usage?.output ?? 0}`,
		`thinking=${hasThinking ? "yes" : "no"}`,
		`toolCalls=${hasToolCalls ? "yes" : "no"}`,
	].join(", ");
	const msg = `Subagent exited 0 with empty final output (${details})`;
	return result.errorMessage ? `${result.errorMessage}; ${msg}` : msg;
}

/** Final status of a child that ran: abort wins, then spawn errors, signals, exit codes, then the last stop reason. */
export function classifyExit(
	result: Pick<SingleResult, "stopReason" | "errorMessage"> & { messages?: Message[]; usage?: Partial<UsageStats> },
	outcome: ProcessOutcome,
	wasAborted: boolean,
	finalOutput?: string,
): { status: ChildStatus; errorMessage?: string } {
	if (wasAborted) return { status: "aborted", errorMessage: result.errorMessage || "Subagent was aborted" };
	if (outcome.spawnError) {
		return { status: "failed", errorMessage: `Failed to spawn subagent: ${outcome.spawnError.message}` };
	}
	if (outcome.signal) {
		return { status: "failed", errorMessage: result.errorMessage || `Subagent terminated by signal ${outcome.signal}` };
	}
	if (outcome.code !== 0) {
		return { status: "failed", errorMessage: result.errorMessage || `Subagent exited with code ${outcome.code}` };
	}
	if (result.stopReason === "aborted") return { status: "aborted", errorMessage: result.errorMessage };
	if (result.stopReason === "error") return { status: "failed", errorMessage: result.errorMessage };
	const resolvedOutput = finalOutput ?? (result.messages !== undefined ? getFinalOutput(result.messages) : undefined);
	if (resolvedOutput !== undefined && resolvedOutput.trim() === "") {
		return { status: "failed", errorMessage: emptyOutputErrorMessage(result) };
	}
	return { status: "completed", errorMessage: result.errorMessage };
}

export function substitutePrevious(task: string, previousOutput: string): string {
	return task.replace(/\{previous\}/g, () => previousOutput);
}

export function aggregateUsage(results: SingleResult[]): UsageStats {
	const total: UsageStats = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, cost: 0, contextTokens: 0, turns: 0 };
	for (const result of results) {
		total.input += result.usage.input;
		total.output += result.usage.output;
		total.cacheRead += result.usage.cacheRead;
		total.cacheWrite += result.usage.cacheWrite;
		total.cost += result.usage.cost;
		total.turns += result.usage.turns;
	}
	return total;
}
