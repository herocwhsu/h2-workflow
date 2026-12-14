---
name: confluence-tree
description: Use when the user wants to migrate a Confluence page tree to a new location. Fetches a source page and all descendants as markdown, lets the user edit locally, then uploads the tree under a different parent page. Drawio/Gliffy diagrams preserved as opaque blocks; other macros flattened. Self-hosted Server/DC only.
---

# confluence

Migrate a **self-hosted Confluence Server/DC** page tree to a new
location. Fetches a source page plus all descendants to local markdown,
lets the user edit and reorganize, then uploads the result as a brand
new page tree under a different parent.

## Overview

Three steps, run in order: **fetch** the source tree to local markdown,
**edit** the files in your editor of choice (rename, reorder, rewrite,
delete), then **upload** the edited tree under a destination parent.
Source and destination are independent — there is no version conflict
check, no push-back, no round-trip. Drawio and Gliffy diagrams are
preserved verbatim as opaque blocks so they continue to render after
upload; other Confluence macros are flattened to their best markdown
equivalent on fetch.

## Subcommands

| Command | What it does |
|---|---|
| `/utils-confluence-tree-fetch <page-id>` | Walk the source page and descendants; write each as `<slug>.md` with frontmatter, plus `<basename>.attachments/`, `<basename>.diagrams.json`, and `manifest.json` describing the tree shape |
| `/utils-confluence-tree-upload <local-dir> --parent <id> --space <KEY>` | Reconcile titles from on-disk frontmatter, create stub pages under `<id>` in `<KEY>` (pass 1), then upload content + attachments + diagrams (pass 2) |
| `/utils-confluence-link-rewrite-preview <local-dir> --parent <id>` | Dry-run: show how cross-tree links will rewrite given the destination parent. No network calls, no writes. |

## Frontmatter contract

Each fetched markdown file carries this YAML frontmatter. **Never edit
`source_page_id` by hand** — the upload pass uses it to match
cross-tree links and to detect manifest drift. Other fields are
informational; you can change `source_title` if you want to rename the
page on upload (the upload pass uses the on-disk filename slug for the
URL, but `source_title` for the page title).

```yaml
---
source_page_id: "12345678"
source_title: "VADP work / setup notes"
source_url: "https://confluence.example.com/display/RD/VADP-work"
source_version: 42
fetched_at: "2026-06-03"
attachments_dir: "./_root.attachments"
diagrams_file: "./_root.diagrams.json"
---
```

## Diagram sidecar contract

Drawio and Gliffy diagrams cannot be losslessly converted to markdown,
so the fetcher does not try. Each diagram is preserved as an entry in
the page's `<basename>.diagrams.json` sidecar keyed by an opaque ID, and referenced from the
markdown as a single line:

```
<!-- diagram:d1 -->
```

The sidecar stores the diagram's macro XML, attachment filename, and
source page ID. The upload pass replays diagrams as their original
macros pointing at the re-uploaded attachments — the diagrams render
in the destination tree exactly as they did in the source.

To **edit** a diagram, finish the migration first, then open the
destination page in Confluence's web editor and edit the diagram
there. Editing the JSON sidecar by hand is not supported.

## Auth

Reads `CONFLUENCE_HOST` and `CONFLUENCE_USER` from
`~/.pi/agent/config.sh`; reads the password/token from the
keychain via `require_secret`.

- **Default:** Basic Auth (`username:password`).
- **PAT auto-detect:** if the credential value matches PAT format
  (`[A-Za-z0-9_=-]{30,}` and contains no `:`), the skill switches to
  `Authorization: Bearer <token>` automatically. No credential-store
  change needed.

## Workflow: tree-fetch

Argument: the source page ID. Output lands at `./docs/confluence/<YYYY-MM-DD>-<page-id>/` relative to the user's CWD.

```bash
source ~/.pi/agent/lib.sh
SKILL_DIR=$(find_skill_dir utils/confluence-tree) || exit 1

load_config || exit 1
[[ -z "${CONFLUENCE_HOST:-}" ]] && { echo "ERROR: CONFLUENCE_HOST not in config.sh — run: bash scripts/credentials/service.sh confluence add" >&2; exit 1; }

PAGE_ID="$1"   # the slash-command argument
OUT_DIR="./docs/confluence/$(date +%Y-%m-%d)-${PAGE_ID}"

SLUG=$(service_slug confluence "https://$CONFLUENCE_HOST")
_PASS=$(require_secret "$SLUG" "$CONFLUENCE_USER") || exit 1

CONFLUENCE_PASS="$_PASS" python3 "$SKILL_DIR/lib/tree_fetch.py" \
  --host "$CONFLUENCE_HOST" \
  --user "$CONFLUENCE_USER" \
  --root-id "$PAGE_ID" \
  --out-dir "$OUT_DIR"

unset _PASS
echo "Done. Tree saved at: $OUT_DIR"
echo "Edit the markdown files, then run /confluence-tree-upload to push to a new parent."
```

## Workflow: tree-upload

Arguments: the local tree directory (produced by tree-fetch and optionally edited), the destination parent page ID, and the destination space key. The upload runs in two passes — stub creation, then content + attachments + diagrams — and aborts before pass 2 if any stub fails.

```bash
source ~/.pi/agent/lib.sh
SKILL_DIR=$(find_skill_dir utils/confluence-tree) || exit 1

load_config || exit 1
[[ -z "${CONFLUENCE_HOST:-}" ]] && { echo "ERROR: CONFLUENCE_HOST not in config.sh" >&2; exit 1; }

LOCAL_DIR="$1"
NEW_PARENT="$2"
SPACE_KEY="$3"

# Validate inputs
[[ -d "$LOCAL_DIR" ]] || { echo "ERROR: $LOCAL_DIR is not a directory" >&2; exit 1; }
[[ -f "$LOCAL_DIR/manifest.json" ]] || { echo "ERROR: $LOCAL_DIR/manifest.json missing — was this directory produced by /confluence-tree-fetch?" >&2; exit 1; }
[[ -n "$NEW_PARENT" ]] || { echo "ERROR: --parent <id> required" >&2; exit 1; }
[[ -n "$SPACE_KEY" ]] || { echo "ERROR: --space <KEY> required" >&2; exit 1; }

SLUG=$(service_slug confluence "https://$CONFLUENCE_HOST")
_PASS=$(require_secret "$SLUG" "$CONFLUENCE_USER") || exit 1

CONFLUENCE_PASS="$_PASS" python3 "$SKILL_DIR/lib/tree_upload.py" \
  --tree "$LOCAL_DIR" \
  --new-parent "$NEW_PARENT" \
  --space "$SPACE_KEY" \
  --host "$CONFLUENCE_HOST" \
  --user "$CONFLUENCE_USER"

unset _PASS
```

## Workflow: link-rewrite-preview

Dry-run via `tree_upload.py --dry-run`. No network operations, no credentials needed — confirms which `wiki://page/<title>` links would resolve against the local manifest versus pass through unchanged.

```bash
source ~/.pi/agent/lib.sh
SKILL_DIR=$(find_skill_dir utils/confluence-tree) || exit 1

LOCAL_DIR="$1"
NEW_PARENT="$2"

[[ -d "$LOCAL_DIR" ]] || { echo "ERROR: $LOCAL_DIR is not a directory" >&2; exit 1; }
[[ -n "$NEW_PARENT" ]] || { echo "ERROR: --parent <id> required" >&2; exit 1; }

# Dry-run mode skips network — no credentials needed.
# --space and --host are required by argparse but unused in dry-run; pass placeholders.
python3 "$SKILL_DIR/lib/tree_upload.py" \
  --tree "$LOCAL_DIR" \
  --new-parent "$NEW_PARENT" \
  --space PLACEHOLDER \
  --host "${CONFLUENCE_HOST:-placeholder.local}" \
  --user "${CONFLUENCE_USER:-preview}" \
  --dry-run
```

## Common Mistakes

| Mistake | Fix |
|---|---|
| Editing `source_page_id` in frontmatter by hand | The upload pass uses it as the join key for cross-tree links. Re-fetch the page if you need a clean ID. |
| Running `/confluence-tree-upload` before titles are reconciled | The upload entrypoint reconciles each page's title from on-disk frontmatter against the manifest on every run. If you bypass that step (e.g. call internal scripts directly), stub creation will use stale manifest titles. Always go through the subcommand. |
| `CONFLUENCE_HOST` missing from `~/.pi/agent/config.sh` | Run `bash scripts/credentials/service.sh confluence add` to populate config + keychain in one go. |
| Mixing PAT and Basic Auth credentials in the keychain | The auto-detect rule is value-shape based: long, no colon → Bearer. If your password happens to look PAT-shaped, the skill will guess wrong. Force Basic by adding any non-alphanumeric char to the password, or rotate to a real PAT. |
| Uploading to a parent in the wrong space | The upload pass uses `--space <KEY>` for ALL stub pages; if `<id>` lives in a different space, Confluence rejects with 400. Verify the parent's space before running. |
| Cross-tree link to a page outside the local tree | Links to pages whose `source_page_id` is not present in the manifest stay as the original URL (pointing at the source instance). Use `/confluence-link-rewrite-preview` to see which links rewrite vs. stay. |
| Macro that the converter doesn't recognize | Unknown macros are silently dropped (no placeholder left in output). |
| Attachment >100 MB | Server's default upload limit is 100 MB. The fetch step warns and skips; the upload step refuses to proceed if the local file is over the limit. Split the attachment or change the Confluence limit before retrying. |
| **Cross-space page moves** | The Confluence REST API (`PUT /rest/api/content/{id}`) rejects moves across spaces with HTTP 500. Use fetch + upload instead — the source and destination spaces can differ. |
| **Upload aborts mid-pass-2 (XHTML error)** | `tree_upload.py` aborts on first content error. Stubs are already created. Build a `stub_map.json` from the live tree (title → new_id) and use a resume script that skips pages already at version ≥ 2 and falls back to a placeholder on XHTML failure. |
| **Formatting lost after upload** | The markdown conversion is lossy for rich Confluence pages (panels, layouts, tables-in-macros). For pages where fidelity matters, bypass markdown: fetch the original XHTML storage body via `GET /rest/api/content/{src_id}?expand=body.storage` and PUT it directly to the destination page, rewriting `ri:content-id` and `pageId=` references using the stub_map. |
| **Page title collision on upload** | Confluence Server/DC enforces unique titles per space. If stubs from a failed run remain, delete them before retrying. If the source tree has titles that clash with existing pages, rename them in `manifest.json` before upload. |
| **`ac:structured-macro` in PUT body → HTTP 501** | Confluence Server/DC rejects `ac:structured-macro` (code blocks, info panels) in storage-format PUT bodies with 501 on older Server versions. Use `<pre>...</pre>` for code blocks instead; strip `ac:structured-macro` from generated content before PUT. |
| **Unreconciled page → HTTP 501 on PUT** | Pages created via API but never viewed in a browser return `Unable to save changes to unreconciled page ContentId{id=...}`. Fix: open `/pages/viewpage.action?pageId=<id>` in a browser once (GET alone does not reconcile it), then retry the PUT. |
| **`&` inside `<pre>` → HTTP 400** | Storage format is XML — unescaped `&`, `<`, `>` inside `<pre>` blocks fail. Always escape to `&amp;`, `&lt;`, `&gt;` before PUT. |
| **Credential slug mismatch (Python vs bash)** | `cred_provider.py`'s `_slugify_url()` must NOT collapse consecutive dashes. BSD sed (macOS) does not support `\+` the way GNU sed does, so bash's `slugify_url` leaves triple dashes in place (`https://` → `https---`). A Python-side collapse produces a different key and credential lookup silently fails. |
