import assert from "node:assert/strict";
import { test } from "node:test";
import { quotaHeaders, shouldRefreshQuota, writeObservedQuota } from "./quota-headers.ts";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

test("maps both server windows and ignores invalid headers", () => {
 assert.deepEqual(quotaHeaders("anthropic", {"anthropic-ratelimit-unified-5h-utilization":"0.92", "anthropic-ratelimit-unified-5h-reset":"2000000000", "anthropic-ratelimit-unified-7d-utilization":"0.4", "anthropic-ratelimit-unified-7d-reset":"2000000100"}), {group:"claude-sub", windows:{"5h":{usedRatio:.92,resetsAt:new Date(2000000000*1000).toISOString()}, weekly:{usedRatio:.4,resetsAt:new Date(2000000100*1000).toISOString()}}});
 assert.deepEqual(quotaHeaders("openai-codex", {"x-codex-primary-used-percent":"80", "x-codex-primary-reset-at":"2000000000", "x-codex-secondary-used-percent":"bad"}), {group:"chatgpt-sub", windows:{"5h":{usedRatio:.8,resetsAt:new Date(2000000000*1000).toISOString()}}});
 assert.equal(quotaHeaders("other", {}), undefined);
});

test("observed readings write per-group files, ignore unknown groups, and throttle unchanged writes", () => {
 const dir = fs.mkdtempSync(path.join(os.tmpdir(), "quota-test-"));
 try {
  const reading = {group:"claude-sub", windows:{"5h":{usedRatio:.92,resetsAt:null}}};
  writeObservedQuota(dir, reading, 2000000000000);
  writeObservedQuota(dir, {group:"chatgpt-sub", windows:{weekly:{usedRatio:.4,resetsAt:null}}}, 2000000001000);
  writeObservedQuota(dir, reading, 2000000002000);
  writeObservedQuota(dir, {group:"../evil", windows:{weekly:{usedRatio:.9,resetsAt:null}}}, 2000000003000);
  assert.equal(fs.existsSync(path.join(dir, "state", "quota-observed.json")), false);
  assert.equal(fs.existsSync(path.join(dir, "state", "quota-observed-..json")), false);
  const claude = JSON.parse(fs.readFileSync(path.join(dir,"state","quota-observed-claude-sub.json"), "utf8"));
  const codex = JSON.parse(fs.readFileSync(path.join(dir,"state","quota-observed-chatgpt-sub.json"), "utf8"));
  assert.equal(claude.at, new Date(2000000000000).toISOString());
  assert.equal(claude.windows["5h"]?.usedRatio, .92);
  assert.equal(codex.windows.weekly.usedRatio, .4);
 } finally { fs.rmSync(dir, {recursive:true, force:true}); }
});

test("refresh decision respects age and gates", () => {
 const now = Date.parse("2026-12-26T12:00:00Z");
 assert.equal(shouldRefreshQuota("2026-12-26T11:39:59Z", now, false, false, false), true);
 assert.equal(shouldRefreshQuota("2026-12-26T11:50:00Z", now, false, false, false), false);
 assert.equal(shouldRefreshQuota("2026-12-26T11:00:00Z", now, true, false, false), false);
 assert.equal(shouldRefreshQuota("2026-12-26T11:00:00Z", now, false, true, false), false);
 assert.equal(shouldRefreshQuota("2026-12-26T11:00:00Z", now, false, false, true), false);
});
