# Per-repo `agent-harness.json`

Put it at the repo root. Every field is optional:

```json
{
  "schema_version": 1,
  "project": { "name": "atelier" },
  "stack": ["python", "ts", "shell"],
  "skills": ["cve-audit"],
  "semgrep": {
    "extends": ["python", "ts"],
    "rulesets": ["p/python", "p/secrets"],
    "include": ["services/**/*.yaml", "**/*.sh"],
    "exclude": ["tests/fixtures/**"],
    "extraConfig": ".semgrep.local.yml",
    "args": ["--severity", "ERROR"]
  },
  "verify": ["./init.sh"],
  "hooks": { "checkov": { "dir": "apps" }, "secretScan": { "scope": "branch" } }
}
```

- `verify` — commands the Pi gate (`harness-gates.ts`) runs before settling.
- `skills` — the `work` profile skills Pi loads in this repo; absent or `[]` loads none (`H2_WORKFLOW_WORK_SKILLS=all` overrides).
- `stack` — file types in Semgrep scope: `python`, `ts`, `go`, `rust`, `shell`, `yaml`.
- `semgrep` — when present, `hooks/semgrep-runner.sh` scans the files changed since the merge-base with upstream (plus untracked files), with `--baseline-commit` at that merge-base so only new findings block. `extends` names `templates/semgrep/*.yml` (default: the stacks that have one); `rulesets` adds registry packs (`p/<name>`, `r/<id>`). `include` limits the scan to paths matching one of its globs and `exclude` drops matches, both gitignore-style like semgrep's flags: a pattern without `/` matches at any depth, a matched directory covers everything below it, `**` must be a whole segment; `[...]`, `!` and `./` are rejected. It runs in the Pi gate and in the global Stop hook (`hooks/global-hook.sh`) for Claude, Codex, and agy, unless the repo wires its own `semgrep-guard.sh` or `semgrep-runner.sh`.
- `hooks` — settings for the shared hooks (`checkov`, `placeholder`, `verify`, `secretScan`); see [Shared hooks](hooks.md).

`python3 scripts/check-repo-harness.py [repo ...]` (default: the git repos beside this checkout) fails on legacy agent-skills-setup keys, unknown `skills`, a `semgrep` block the runner rejects, and retired `.agent-skills-setup` / `pi-workflow` paths outside history files (`PROGRESS.md`, `CHANGELOG*`, `docs/archive|specs|superpowers/`).
