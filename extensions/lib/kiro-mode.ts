import path from "node:path";

export function kiroStatePath(agentDir: string, override: string | undefined): string {
	return override || path.join(agentDir, "kiro-gateway.state");
}

export function kiroMode(config: string, stateExists: boolean): "local" | "none" {
	try {
		const mode = JSON.parse(config)?.kiroGateway?.mode;
		if (mode === "local" || mode === "none") return mode;
	} catch {}
	return stateExists ? "local" : "none";
}
