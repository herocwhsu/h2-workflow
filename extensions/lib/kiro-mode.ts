export function kiroMode(config: string, stateExists: boolean): "local" | "none" {
	try {
		const mode = JSON.parse(config)?.kiroGateway?.mode;
		if (mode === "local" || mode === "none") return mode;
	} catch {}
	return stateExists ? "local" : "none";
}
