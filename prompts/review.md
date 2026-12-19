---
description: Step 4 — Run two parallel fresh-context reviewers, on different model families when the host has them
argument-hint: "[base-ref or focus]"
---
Run Step 4 (Independent Parallel Review) focusing on: ${@:-the current git diff against HEAD/main}.

Use the `subagent` tool in **parallel mode** (`tasks` array) to launch both fresh-context reviewers simultaneously:
1. `reviewer-spec`: Review `git diff` and changed files for spec conformance, business logic correctness, architecture fit, and test intent.
2. `reviewer-edge`: Independently review `git diff` and changed files for edge cases, security/secrets, error handling, concurrency, and subtle regressions.

On macOS both reviewers run their `pi` process in a write-protected sandbox (the repo is read-only, only git-ignored build and cache directories stay writable, and tests that call `sandbox-exec` cannot run inside it); elsewhere they run without `bash`. They may run tests or reproduce a suspected defect where the sandbox applies. Give them the diff, the acceptance criteria and the test output you already have. Ask for a command only when a finding needs one to be confirmed. For a second opinion from another runner, use `outside_agent` with `purpose: "review"` and `allowExec: true`.

Both reviewers are `crossFamily`, so the subagent tool steers them onto different model families when this host has more than one. Each result header shows the model and family that actually ran; if it says `same family as another cross-family task`, report that the review was not cross-model.

After both reviewers finish:
- Deduplicate and merge their findings into **Blocking (Must Fix)**, **Warnings (Should Fix)**, and **Verdict**.
- Clearly note where both reviewers agreed vs. where only one flagged an issue.
- Do not edit files yet unless I ask you to apply fixes.
