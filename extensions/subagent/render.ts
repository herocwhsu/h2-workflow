/** TUI rendering of subagent results: single, chain and parallel, collapsed and expanded. */

import * as os from "node:os";
import type { AgentToolResult } from "@earendil-works/pi-agent-core";
import { formatReadLineRange, getMarkdownTheme, type Theme } from "@earendil-works/pi-coding-agent";
import { Container, Markdown, Spacer, Text } from "@earendil-works/pi-tui";
import {
	aggregateUsage,
	type DisplayItem,
	getDisplayItems,
	getFailureSummary,
	getFinalOutput,
	isFailedResult,
	type SingleResult,
	type SubagentDetails,
} from "./results.ts";

const COLLAPSED_ITEM_COUNT = 10;

function formatTokens(count: number): string {
	if (count < 1000) return count.toString();
	if (count < 10000) return `${(count / 1000).toFixed(1)}k`;
	if (count < 1000000) return `${Math.round(count / 1000)}k`;
	return `${(count / 1000000).toFixed(1)}M`;
}

function formatUsageStats(
	usage: {
		input: number;
		output: number;
		cacheRead: number;
		cacheWrite: number;
		cost: number;
		contextTokens?: number;
		turns?: number;
	},
	model?: string,
): string {
	const parts: string[] = [];
	if (usage.turns) parts.push(`${usage.turns} turn${usage.turns > 1 ? "s" : ""}`);
	if (usage.input) parts.push(`↑${formatTokens(usage.input)}`);
	if (usage.output) parts.push(`↓${formatTokens(usage.output)}`);
	if (usage.cacheRead) parts.push(`R${formatTokens(usage.cacheRead)}`);
	if (usage.cacheWrite) parts.push(`W${formatTokens(usage.cacheWrite)}`);
	if (usage.cost) parts.push(`$${usage.cost.toFixed(4)}`);
	if (usage.contextTokens && usage.contextTokens > 0) {
		parts.push(`ctx:${formatTokens(usage.contextTokens)}`);
	}
	if (model) parts.push(model);
	return parts.join(" ");
}

function formatToolCall(
	toolName: string,
	args: Record<string, unknown>,
	themeFg: (color: any, text: string) => string,
): string {
	const shortenPath = (p: string) => {
		const home = os.homedir();
		return p.startsWith(home) ? `~${p.slice(home.length)}` : p;
	};

	switch (toolName) {
		case "bash": {
			const command = (args.command as string) || "...";
			const preview = command.length > 60 ? `${command.slice(0, 60)}...` : command;
			return themeFg("muted", "$ ") + themeFg("toolOutput", preview);
		}
		case "read": {
			const rawPath = (args.file_path || args.path || "...") as string;
			const filePath = shortenPath(rawPath);
			const lineRange = formatReadLineRange(args.offset, args.limit);
			let text = themeFg("accent", filePath);
			if (lineRange) {
				text += themeFg("warning", lineRange);
			}
			return themeFg("muted", "read ") + text;
		}
		case "write": {
			const rawPath = (args.file_path || args.path || "...") as string;
			const filePath = shortenPath(rawPath);
			const content = (args.content || "") as string;
			const lines = content.split("\n").length;
			let text = themeFg("muted", "write ") + themeFg("accent", filePath);
			if (lines > 1) text += themeFg("dim", ` (${lines} lines)`);
			return text;
		}
		case "edit": {
			const rawPath = (args.file_path || args.path || "...") as string;
			return themeFg("muted", "edit ") + themeFg("accent", shortenPath(rawPath));
		}
		case "ls": {
			const rawPath = (args.path || ".") as string;
			return themeFg("muted", "ls ") + themeFg("accent", shortenPath(rawPath));
		}
		case "find": {
			const pattern = (args.pattern || "*") as string;
			const rawPath = (args.path || ".") as string;
			return themeFg("muted", "find ") + themeFg("accent", pattern) + themeFg("dim", ` in ${shortenPath(rawPath)}`);
		}
		case "grep": {
			const pattern = (args.pattern || "") as string;
			const rawPath = (args.path || ".") as string;
			return (
				themeFg("muted", "grep ") +
				themeFg("accent", `/${pattern}/`) +
				themeFg("dim", ` in ${shortenPath(rawPath)}`)
			);
		}
		default: {
			const argsStr = JSON.stringify(args);
			const preview = argsStr.length > 50 ? `${argsStr.slice(0, 50)}...` : argsStr;
			return themeFg("accent", toolName) + themeFg("dim", ` ${preview}`);
		}
	}
}

/** Header text: the role plus the model and family it actually runs on. */
export function resultLabel(r: SingleResult): string {
	return r.modelLabel ?? r.agent;
}

export function renderSubagentResult(result: AgentToolResult<unknown>, expanded: boolean, theme: Theme) {
	const details = result.details as SubagentDetails | undefined;
	if (!details || details.results.length === 0) {
		const text = result.content[0];
		return new Text(text?.type === "text" ? text.text : "(no output)", 0, 0);
	}

	const mdTheme = getMarkdownTheme();
	const toolCallLine = (item: Extract<DisplayItem, { type: "toolCall" }>) =>
		theme.fg("muted", "→ ") + formatToolCall(item.name, item.args, theme.fg.bind(theme));

	const renderDisplayItems = (items: DisplayItem[], limit?: number) => {
		const toShow = limit ? items.slice(-limit) : items;
		const skipped = limit && items.length > limit ? items.length - limit : 0;
		let text = "";
		if (skipped > 0) text += theme.fg("muted", `... ${skipped} earlier items\n`);
		for (const item of toShow) {
			if (item.type === "text") {
				const preview = expanded ? item.text : item.text.split("\n").slice(0, 3).join("\n");
				text += `${theme.fg("toolOutput", preview)}\n`;
			} else {
				text += `${toolCallLine(item)}\n`;
			}
		}
		return text.trimEnd();
	};

	const resultIcon = (child: SingleResult): string => {
		if (child.status === "pending" || child.status === "running") return theme.fg("warning", "⏳");
		if (isFailedResult(child)) return theme.fg("error", "✗");
		return theme.fg("success", "✓");
	};

	/** Error, signal and stderr lines of one child. */
	const addProblems = (container: Container, r: SingleResult, error: boolean) => {
		if (error && r.errorMessage) container.addChild(new Text(theme.fg("error", `Error: ${r.errorMessage}`), 0, 0));
		if (r.terminationSignal) container.addChild(new Text(theme.fg("error", `Signal: ${r.terminationSignal}`), 0, 0));
		if (r.stderr.trim()) container.addChild(new Text(theme.fg("error", `stderr: ${r.stderr.trim()}`), 0, 0));
	};

	/** Tool calls, then the final output as markdown. */
	const addOutput = (container: Container, r: SingleResult) => {
		for (const item of getDisplayItems(r.messages)) {
			if (item.type === "toolCall") container.addChild(new Text(toolCallLine(item), 0, 0));
		}
		const finalOutput = getFinalOutput(r.messages);
		if (finalOutput) {
			container.addChild(new Spacer(1));
			container.addChild(new Markdown(finalOutput.trim(), 0, 0, mdTheme));
		}
	};

	const addTotal = (container: Container) => {
		const usageStr = formatUsageStats(aggregateUsage(details.results));
		if (usageStr) {
			container.addChild(new Spacer(1));
			container.addChild(new Text(theme.fg("dim", `Total: ${usageStr}`), 0, 0));
		}
	};

	if (details.mode === "single" && details.results.length === 1) {
		const r = details.results[0];
		const isError = isFailedResult(r);
		const isRunning = r.status === "pending" || r.status === "running";
		let header = `${resultIcon(r)} ${theme.fg("toolTitle", theme.bold(resultLabel(r)))}${theme.fg("muted", ` (${r.agentSource})`)}`;
		if (isRunning) header += ` ${theme.fg("warning", `[${r.status}]`)}`;
		else if (isError) header += ` ${theme.fg("error", `[${r.stopReason ?? r.status}]`)}`;
		const displayItems = getDisplayItems(r.messages);
		const usageStr = formatUsageStats(r.usage, r.model);

		if (expanded) {
			const container = new Container();
			container.addChild(new Text(header, 0, 0));
			addProblems(container, r, isError);
			container.addChild(new Spacer(1));
			container.addChild(new Text(theme.fg("muted", "─── Task ───"), 0, 0));
			container.addChild(new Text(theme.fg("dim", r.task), 0, 0));
			container.addChild(new Spacer(1));
			container.addChild(new Text(theme.fg("muted", "─── Output ───"), 0, 0));
			if (displayItems.length === 0 && !getFinalOutput(r.messages)) {
				container.addChild(new Text(theme.fg("muted", "(no output)"), 0, 0));
			} else {
				addOutput(container, r);
			}
			if (usageStr) {
				container.addChild(new Spacer(1));
				container.addChild(new Text(theme.fg("dim", usageStr), 0, 0));
			}
			return container;
		}

		let text = header;
		if (isError && r.errorMessage) text += `\n${theme.fg("error", `Error: ${r.errorMessage}`)}`;
		else if (displayItems.length === 0) text += `\n${theme.fg("muted", "(no output)")}`;
		else {
			text += `\n${renderDisplayItems(displayItems, COLLAPSED_ITEM_COUNT)}`;
			if (displayItems.length > COLLAPSED_ITEM_COUNT) text += `\n${theme.fg("muted", "(Ctrl+O to expand)")}`;
		}
		if (usageStr) text += `\n${theme.fg("dim", usageStr)}`;
		return new Text(text, 0, 0);
	}

	if (details.mode !== "chain" && details.mode !== "parallel") {
		const text = result.content[0];
		return new Text(text?.type === "text" ? text.text : "(no output)", 0, 0);
	}

	const isChain = details.mode === "chain";
	const running = details.results.filter((r) => r.status === "running").length;
	const pending = details.results.filter((r) => r.status === "pending").length;
	const successCount = details.results.filter((r) => r.status === "completed").length;
	const failCount = details.results.filter(isFailedResult).length;
	const isRunning = running > 0 || pending > 0;
	let icon: string;
	let title: string;
	if (isChain) {
		icon = isRunning ? theme.fg("warning", "⏳") : successCount === details.results.length ? theme.fg("success", "✓") : theme.fg("error", "✗");
		title = theme.fg("toolTitle", theme.bold("chain ")) + theme.fg("accent", `${successCount}/${details.results.length} steps`);
	} else {
		icon = isRunning ? theme.fg("warning", "⏳") : failCount > 0 ? theme.fg("warning", "◐") : theme.fg("success", "✓");
		const status = isRunning
			? `${successCount + failCount}/${details.results.length} done, ${running} running, ${pending} pending`
			: `${successCount}/${details.results.length} tasks`;
		title = theme.fg("toolTitle", theme.bold("parallel ")) + theme.fg("accent", status);
	}
	const heading = (r: SingleResult) =>
		`${theme.fg("muted", isChain ? `─── Step ${r.step}: ` : "─── ")}${theme.fg("accent", resultLabel(r))} ${resultIcon(r)}`;

	// A parallel dispatch that is still running keeps the collapsed view even when expanded.
	if (expanded && (isChain || !isRunning)) {
		const container = new Container();
		container.addChild(new Text(`${icon} ${title}`, 0, 0));
		for (const r of details.results) {
			container.addChild(new Spacer(1));
			container.addChild(new Text(heading(r), 0, 0));
			container.addChild(new Text(theme.fg("muted", "Task: ") + theme.fg("dim", r.task), 0, 0));
			addProblems(container, r, isFailedResult(r));
			addOutput(container, r);
			const usageStr = formatUsageStats(r.usage, r.model);
			if (usageStr) container.addChild(new Text(theme.fg("dim", usageStr), 0, 0));
		}
		addTotal(container);
		return container;
	}

	let text = `${icon} ${title}`;
	for (const r of details.results) {
		const displayItems = getDisplayItems(r.messages);
		text += `\n\n${heading(r)}`;
		if (displayItems.length === 0) {
			const failed = isFailedResult(r);
			let summary = "(no output)";
			if (r.status === "pending") summary = "(pending...)";
			else if (r.status === "running") summary = "(running...)";
			else if (failed) summary = getFailureSummary(r);
			text += `\n${theme.fg(failed ? "error" : "muted", summary)}`;
		} else {
			text += `\n${renderDisplayItems(displayItems, 5)}`;
		}
	}
	if (isChain || !isRunning) {
		const usageStr = formatUsageStats(aggregateUsage(details.results));
		if (usageStr) text += `\n\n${theme.fg("dim", `Total: ${usageStr}`)}`;
	}
	if (!expanded) text += `\n${theme.fg("muted", "(Ctrl+O to expand)")}`;
	return new Text(text, 0, 0);
}
