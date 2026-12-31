/**
 * Agent discovery and configuration for h2-workflow subagents.
 *
 * Discovery precedence (lowest to highest):
 *   1. Bundled package agents (`<h2-workflow>/agents/*.md`)
 *   2. User agents (`~/.pi/agent/agents/*.md`)
 *   3. Project agents (`<repo>/.pi/agents/*.md`, when scope is "both" or "project")
 *
 * Frontmatter `model` accepts a single model ID or a comma-separated fallback list
 * (e.g. `kiro-claude/claude-opus-5.5, antigravity/gemini-4-neon`), so the same agent
 * definition works cleanly across different hosts and provider setups.
 */

import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import type { ThinkingLevel } from "@earendil-works/pi-agent-core";
import { CONFIG_DIR_NAME, getAgentDir, parseFrontmatter } from "@earendil-works/pi-coding-agent";
import { needsRepoSandbox } from "./sandbox.ts";

export type AgentScope = "user" | "project" | "both";
export type AgentSource = "package" | "user" | "project";

export interface AgentConfig {
	name: string;
	description: string;
	tools?: string[];
	/** `readonly-repo`: run under the OS sandbox that write-protects the git repo (macOS). */
	sandbox?: "readonly-repo";
	/** Ordered fallback list of `provider/modelId` or `modelId` specs; overrides `tier`. */
	models?: string[];
	/** Model tier (`catalog.json` `subagentTiers`), allocated from what this host can run. */
	tier?: string;
	thinking?: ThinkingLevel;
	/** Parallel tasks with this flag are steered onto distinct model families. */
	crossFamily?: boolean;
	systemPrompt: string;
	source: AgentSource;
	filePath: string;
}

export interface AgentDiscoveryResult {
	agents: AgentConfig[];
	projectAgentsDir: string | null;
}

type AgentFrontmatter = {
	name?: unknown;
	description?: unknown;
	tools?: unknown;
	sandbox?: unknown;
	model?: unknown;
	tier?: unknown;
	thinking?: unknown;
	crossFamily?: unknown;
};

const VALID_THINKING: ReadonlySet<string> = new Set([
	"off",
	"minimal",
	"low",
	"medium",
	"high",
	"xhigh",
	"max",
]);

function parseStringList(value: unknown): string[] | undefined {
	const raw = Array.isArray(value) ? value : typeof value === "string" ? value.split(",") : [];
	const items = raw
		.filter((item): item is string => typeof item === "string")
		.map((item) => item.trim())
		.filter(Boolean);
	return items.length > 0 ? items : undefined;
}

function parseThinking(value: unknown): ThinkingLevel | undefined {
	if (typeof value !== "string") return undefined;
	const normalized = value.trim().toLowerCase();
	return VALID_THINKING.has(normalized) ? (normalized as ThinkingLevel) : undefined;
}

function loadAgentsFromDir(dir: string, source: AgentSource): AgentConfig[] {
	const agents: AgentConfig[] = [];

	if (!fs.existsSync(dir)) {
		return agents;
	}

	let entries: fs.Dirent[];
	try {
		entries = fs.readdirSync(dir, { withFileTypes: true });
	} catch {
		return agents;
	}

	for (const entry of entries) {
		if (!entry.name.endsWith(".md")) continue;
		if (!entry.isFile() && !entry.isSymbolicLink()) continue;

		const filePath = path.join(dir, entry.name);
		let content: string;
		try {
			content = fs.readFileSync(filePath, "utf-8");
		} catch {
			continue;
		}

		const { frontmatter, body } = parseFrontmatter<AgentFrontmatter>(content);

		if (typeof frontmatter.name !== "string" || typeof frontmatter.description !== "string") {
			continue;
		}

		const tools = parseStringList(frontmatter.tools);
		agents.push({
			name: frontmatter.name,
			description: frontmatter.description,
			tools,
			sandbox: needsRepoSandbox(tools, typeof frontmatter.sandbox === "string" ? frontmatter.sandbox.trim() : undefined)
				? "readonly-repo"
				: undefined,
			models: parseStringList(frontmatter.model),
			tier: typeof frontmatter.tier === "string" && frontmatter.tier.trim() ? frontmatter.tier.trim() : undefined,
			thinking: parseThinking(frontmatter.thinking),
			crossFamily: frontmatter.crossFamily === true || frontmatter.crossFamily === "true",
			systemPrompt: body,
			source,
			filePath,
		});
	}

	return agents;
}

function isDirectory(p: string): boolean {
	try {
		return fs.statSync(p).isDirectory();
	} catch {
		return false;
	}
}

function findNearestProjectAgentsDir(cwd: string): string | null {
	let currentDir = cwd;
	while (true) {
		const candidate = path.join(currentDir, CONFIG_DIR_NAME, "agents");
		if (isDirectory(candidate)) return candidate;

		const parentDir = path.dirname(currentDir);
		if (parentDir === currentDir) return null;
		currentDir = parentDir;
	}
}

export function getPackageAgentsDir(): string {
	const here = fileURLToPath(import.meta.url);
	try {
		return path.resolve(path.dirname(fs.realpathSync(here)), "..", "..", "agents");
	} catch {
		return path.resolve(path.dirname(here), "..", "..", "agents");
	}
}

export function discoverAgents(cwd: string, scope: AgentScope): AgentDiscoveryResult {
	const packageDir = getPackageAgentsDir();
	const userDir = path.join(getAgentDir(), "agents");
	const projectAgentsDir = findNearestProjectAgentsDir(cwd);

	const packageAgents = scope === "project" ? [] : loadAgentsFromDir(packageDir, "package");
	const userAgents = scope === "project" ? [] : loadAgentsFromDir(userDir, "user");
	const projectAgents = scope === "user" || !projectAgentsDir ? [] : loadAgentsFromDir(projectAgentsDir, "project");

	const agentMap = new Map<string, AgentConfig>();

	if (scope === "both") {
		for (const agent of packageAgents) agentMap.set(agent.name, agent);
		for (const agent of userAgents) agentMap.set(agent.name, agent);
		for (const agent of projectAgents) agentMap.set(agent.name, agent);
	} else if (scope === "user") {
		for (const agent of packageAgents) agentMap.set(agent.name, agent);
		for (const agent of userAgents) agentMap.set(agent.name, agent);
	} else {
		for (const agent of projectAgents) agentMap.set(agent.name, agent);
	}

	return { agents: Array.from(agentMap.values()), projectAgentsDir };
}

export function formatAgentList(agents: AgentConfig[], maxItems: number): { text: string; remaining: number } {
	if (agents.length === 0) return { text: "none", remaining: 0 };
	const listed = agents.slice(0, maxItems);
	const remaining = agents.length - listed.length;
	return {
		text: listed.map((a) => `${a.name} (${a.source}): ${a.description}`).join("; "),
		remaining,
	};
}
