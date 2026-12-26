/**
 * Dynamic Kiro Gateway Provider Extension for Pi
 *
 * Registers providers declared in `h2-workflow/catalog.json` (e.g. `kiro-claude`)
 * directly via `pi.registerProvider()` so every host gets updated model IDs,
 * context windows, headers, and pricing on `/reload` or Pi restart without
 * maintaining static copies in `~/.pi/agent/models.json`.
 *
 * Authentication syntax (`!security ...`, `!secret-tool ...`, `$KIRO_PROXY_KEY`)
 * is resolved dynamically per OS (override with `PI_KIRO_KEY_MODE=keychain|secret-tool|env`).
 * Opt out with `H2_WORKFLOW_DISABLE_KIRO_PROVIDER=1`.
 */

import { execFileSync, execSync } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { getAgentDir, type ExtensionAPI, type ProviderConfig } from "@earendil-works/pi-coding-agent";
import { kiroMode, kiroStatePath } from "./lib/kiro-mode.ts";
import { keyResolves } from "./lib/kiro-key.ts";

interface CatalogFile {
	providers?: Record<string, ProviderConfig>;
}

function getPackageRoot(): string {
	const raw = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
	try {
		return fs.realpathSync(raw);
	} catch {
		return raw;
	}
}

function commandExists(cmd: string): boolean {
	try {
		execFileSync("which", [cmd], { stdio: "ignore", timeout: 1000 });
		return true;
	} catch {
		return false;
	}
}

function kiroAgentDir(): string {
	return getAgentDir();
}

export function detectKiroKeyExpr(mode = process.env.PI_KIRO_KEY_MODE || "auto"): string {
	let resolved = mode.trim().toLowerCase();
	if (!resolved || resolved === "auto") {
		if (process.platform === "darwin" && commandExists("security")) {
			resolved = "keychain";
		} else if (commandExists("secret-tool")) {
			resolved = "secret-tool";
		} else if (fs.existsSync(path.join(kiroAgentDir(), "credentials.json"))) {
			resolved = "keychain";
		} else {
			resolved = "env";
		}
	}
	switch (resolved) {
		case "keychain":
		case "secret-tool": {
			const cmd = `${kiroAgentDir()}/bin/agent-cred`.replace(/'/g, `'\\''`);
			return `!'${cmd}' get kiro-gateway proxy-key`;
		}
		case "env":
		default:
			return "$KIRO_PROXY_KEY";
	}
}

export function loadCatalogProviders(pkgRoot: string): Record<string, ProviderConfig> {
	let catalogRel = "catalog.json";
	try {
		const hostCfg = JSON.parse(fs.readFileSync(path.join(pkgRoot, "host-config.json"), "utf-8")) as {
			catalog?: unknown;
		};
		if (typeof hostCfg?.catalog === "string" && hostCfg.catalog) {
			catalogRel = hostCfg.catalog;
		}
	} catch {
		// fall back to default catalog.json
	}
	const catalogPath = path.join(pkgRoot, catalogRel);
	try {
		const parsed = JSON.parse(fs.readFileSync(catalogPath, "utf-8")) as CatalogFile;
		return parsed?.providers && typeof parsed.providers === "object" ? parsed.providers : {};
	} catch {
		return {};
	}
}

export default function (pi: ExtensionAPI) {
	if (process.env.H2_WORKFLOW_DISABLE_KIRO_PROVIDER === "1") return;

	const agentDir = getAgentDir();
	let hostConfig = "";
	try { hostConfig = fs.readFileSync(path.join(agentDir, "host-local.json"), "utf-8"); } catch {}
	const local = kiroMode(hostConfig, fs.existsSync(kiroStatePath(agentDir, process.env.KIRO_GATEWAY_STATE_FILE))) === "local";
	const pkgRoot = getPackageRoot();
	const providers = loadCatalogProviders(pkgRoot);
	const keyExpr = detectKiroKeyExpr();
	const unusable: string[] = [];
	let keyOk: boolean | undefined;
	// A provider whose key cannot resolve would still count as configured, so subagent
	// model fallback would pick it and then fail at request time instead of moving on.
	const kiroKeyUsable = () =>
		(keyOk ??= keyResolves(
			keyExpr,
			(cmd) => execSync(cmd, { encoding: "utf-8", timeout: 5000, stdio: ["ignore", "pipe", "ignore"] }),
			process.env,
		));

	for (const [providerName, rawConfig] of Object.entries(providers)) {
		if (!rawConfig || typeof rawConfig !== "object") continue;
		if (rawConfig.apiKey === "__KIRO_API_KEY_EXPR__" && (!local || !kiroKeyUsable())) {
			unusable.push(providerName);
			continue;
		}
		const config: ProviderConfig = {
			...rawConfig,
			apiKey: rawConfig.apiKey === "__KIRO_API_KEY_EXPR__" ? keyExpr : rawConfig.apiKey,
		};
		pi.registerProvider(providerName, config);
	}

	// `/reload` keeps providers an earlier load registered, and unregistering during load
	// only touches this load's pending list; drop now-unusable ones once bound.
	pi.on("session_start", () => {
		for (const name of unusable) pi.unregisterProvider(name);
	});
}
