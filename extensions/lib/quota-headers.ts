import * as fs from "node:fs";
import * as path from "node:path";
import * as crypto from "node:crypto";

export function writeObservedQuota(agentDir: string, reading: { group: string; windows: QuotaWindows }, now = Date.now()): void {
 if (reading.group !== "claude-sub" && reading.group !== "chatgpt-sub") return;
 let tmp = "";
 try {
  const dir = path.join(agentDir, "state");
  const file = path.join(dir, `quota-observed-${reading.group}.json`);
  fs.mkdirSync(dir, { recursive: true });
  let old: { at?: unknown; windows?: unknown } | null = null;
  try {
   const parsed = JSON.parse(fs.readFileSync(file, "utf8"));
   if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) old = parsed;
  } catch { /* absent or invalid */ }
  if (old && typeof old.at === "string" && now - Date.parse(old.at) >= 0 && now - Date.parse(old.at) < 60_000 && JSON.stringify(old.windows) === JSON.stringify(reading.windows)) return;
  const data = { at: new Date(now).toISOString(), windows: reading.windows };
  tmp = path.join(dir, `.quota-observed-${reading.group}-${process.pid}-${crypto.randomUUID()}.tmp`);
  fs.writeFileSync(tmp, JSON.stringify(data, null, 2) + "\n", { mode: 0o600 });
  fs.renameSync(tmp, file);
 } catch { if (tmp) { try { fs.unlinkSync(tmp); } catch { /* best effort */ } } }
}

export interface QuotaWindow { usedRatio: number; resetsAt: string | null }
export type QuotaWindows = Partial<Record<"5h" | "weekly", QuotaWindow>>;

export function quotaHeaders(provider: string, headers: Record<string, string>): { group: string; windows: QuotaWindows } | undefined {
 const anthropic = provider === "anthropic";
 if (!anthropic && provider !== "openai-codex") return undefined;
 const windows: QuotaWindows = {};
 for (const [name, prefix] of [["5h", anthropic ? "anthropic-ratelimit-unified-5h" : "x-codex-primary"], ["weekly", anthropic ? "anthropic-ratelimit-unified-7d" : "x-codex-secondary"]] as const) {
  const raw = headers[`${prefix}-${anthropic ? "utilization" : "used-percent"}`];
  const resetRaw = headers[`${prefix}-${anthropic ? "reset" : "reset-at"}`];
  if (!raw?.trim()) continue;
  const ratio = Number(raw) / (anthropic ? 1 : 100);
  if (!Number.isFinite(ratio) || ratio < 0 || ratio > 1) continue;
  let resetsAt: string | null = null;
  if (resetRaw?.trim()) {
   const reset = Number(resetRaw);
   if (!Number.isFinite(reset) || !Number.isFinite(new Date(reset * 1000).getTime())) continue;
   resetsAt = new Date(reset * 1000).toISOString();
  }
  windows[name] = { usedRatio: ratio, resetsAt };
 }
 return Object.keys(windows).length ? { group: anthropic ? "claude-sub" : "chatgpt-sub", windows } : undefined;
}

export function shouldRefreshQuota(computedAt: unknown, now: number, running: boolean, child: boolean, disabled: boolean): boolean {
 if (running || child || disabled) return false;
 const at = typeof computedAt === "string" ? Date.parse(computedAt) : NaN;
 return !Number.isFinite(at) || now - at > 20 * 60_000;
}
