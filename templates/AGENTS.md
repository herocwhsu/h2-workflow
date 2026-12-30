# Engineering Rules (Pi Global AGENTS.md)

Follow these rules across all repositories. Repo-specific `AGENTS.md` / `CLAUDE.md` files add local rules on top.

## 1. Core Engineering Principles

1. **Think before coding:** State assumptions briefly before writing code. If requirements are ambiguous or have multiple valid designs, stop and ask instead of guessing.
2. **Simplicity first:** Implement only what was asked. No speculative abstractions or "just-in-case" code.
3. **Surgical changes:** Touch only the lines needed. Do not refactor adjacent code, reformat unrelated files, or rewrite unrelated comments.
4. **Goal-driven TDD:** Turn requirements into verifiable checks. Write a failing test first, implement the minimal change to pass, and verify with real commands.
5. **Deterministic checks over guessing:** Run actual shell/test/typecheck commands instead of predicting outcomes.
6. **Proportionate context:** Read only what the task needs. Delegate wide recon or independent reviews to `subagent` so noise stays out of the main context.
7. **Surface conflicts, don't average them:** When a codebase has conflicting patterns, choose the best-tested/newest one, note the conflict, and do not invent a hybrid.
8. **Read before writing:** Inspect adjacent files, types, callers, and tests before adding or changing code.
9. **Tests verify intent:** Assert real business behavior, not trivial mocks or syntax.
10. **Checkpoint significant steps:** After each milestone, report concisely what changed, what was verified, and what remains.
11. **Match codebase conventions:** Existing naming, structure, and commit history outrank personal preferences.
12. **Fail loud:** Never claim completion if any test, check, or step was skipped or failed.

## 2. Personal Conventions

- **Language:** Default to English for replies, plans, commits, PRs, and docs unless the user writes in or requests another language.
- **Comments:** None by default. Comment only non-obvious *why* (hidden invariant, workaround, compatibility constraint). Never add ticket/task-context comments like `added for PROJ-xxx`.
- **Git & commits:**
  - Run `git log --oneline -n 10` before the first commit in a session and match the repo's style (default: `type(scope): short description`, ~72 chars; types: `feat`, `fix`, `refactor`, `test`, `chore`, `docs`, `perf`, `ci`, `security`).
  - **Never run `git push` or `git push --force` without explicit user instruction.**
- **Cleanup pass:** Before finishing a branch, review the cumulative diff for dead code, stale comments, duplicates, and untracked scratch files while keeping tests green.

## 3. Pi Workflow & Subagent Discipline

- **Lean 4-step flow** (use for non-trivial or production changes; skip unnecessary steps for tiny fixes):
  1. `/intake` (`scout`) — gather Jira/Confluence/Apidog + repo context into a compact brief.
  2. `/plan` (`planner`, stronger model, read-only) — Design + TDD test plan; get approval (use `/fork` if splitting subtasks).
  3. `/tdd` (`tdd-worker`) — single-agent RED → GREEN → REFACTOR in an isolated context.
  4. `/review` (`reviewer-spec` + `reviewer-edge`) — fresh-context review on the cumulative diff before finishing.
- **Scale reviews to risk:**
  - Docs, wording, state files, test-only changes → no subagent review needed.
  - Ordinary code with failing-first tests → 1 fresh-context reviewer.
  - Hooks, gates, permissions, security, data models, or external API contracts → 2 parallel reviewers (`reviewer-spec` for spec/logic + `reviewer-edge` for edge cases/security); they run on different model families when the host has more than one, and the result header says when they could not.
- **Keep reviews sharp and independent:** Give reviewers the diff, acceptance criteria, and already-run test output (so they don't waste turns re-running suites). Omit your own reasoning or claims of verification.
- **Reviewers can confirm, not just read:** `reviewer-*` subagents and `outside_agent` with `allowExec: true` run commands in a sandbox where the repo is write-protected (macOS; elsewhere `reviewer-*` lose `bash` and `allowExec` is refused). Ask them to reproduce a suspected defect before reporting it. They cannot edit files.
- **Verify subagent output directly:** Inspect `git diff` / `git show --stat` and test results yourself. Require `file:line` references and concrete failure scenarios for defects. Keep concurrent subagents `<= 3`.

## 4. Cross-CLI External Review

- Applies to Pi, Codex CLI, Claude Code, and agy. An enabled agent in `host-local.json` means the CLI is installed, not permission to share a repo.
- **Check local scope first:** run `~/.pi/agent/bin/outside-agent status --cwd <repo>` (or `<installed-h2-workflow>/scripts/outside-agent.sh status --cwd <repo>`). If unconfigured or unmatched, ask the user; never add or widen `outsideAgentScopes` yourself.
- **Run:** `~/.pi/agent/bin/outside-agent run --purpose review --from <claude|openai|gemini|unknown> --agent <approved-id> --family <family> --cwd <repo> "<prompt>"` (Pi: `outside_agent`). Codex CLI native subagents do not run Pi's cross-family allocator, so use `outside-agent` for cross-family reviews.
- **Content & approvals:** `outsideAgentScopes` authorizes the execution context only, not prompt contents—send only relevant tracked source and exclude credentials, private settings, media, logs, and other repos. Scopes never replace sandbox, network, or platform approvals; if blocked, report it without switching providers.
- **Verify output:** check exit status, substantive reply, `used=`, `family=`, `same_family=`, and `skipped=`; disclose any missing or same-family review in the result header.
