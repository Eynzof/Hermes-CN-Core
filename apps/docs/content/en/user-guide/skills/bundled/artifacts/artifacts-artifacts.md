---
title: "Artifacts — Publish and version HTML pages, docs, slides, and assets"
sidebar_label: "Artifacts"
description: "Publish and version HTML pages, docs, slides, and assets"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Artifacts

Publish and version HTML pages, docs, slides, and assets.

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/artifacts` |
| Version | `1.0.0` |
| Author | Enzo (@Eynzof), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `artifacts`, `pages`, `slides`, `reports`, `publishing`, `versioning` |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Artifacts Skill

Publish, version, and incrementally edit rich deliverables (HTML pages,
Markdown documents, slide decks, SVG diagrams, code snippets, and asset
bundles) into the profile's Artifact Library via `hermes artifact`. It keeps
every revision immutable on disk with optimistic locking; it does not replace
project source repositories or modify `state.db`.

## When to Use

- Publishing a polished interactive dashboard, chart page, or web prototype (`page`).
- Publishing a structured report or specification (`markdown`).
- Creating a presentation deck with slide pagination and speaker notes (`slides`).
- Bundling structured media or downloadable manifests (`files`), vector graphics (`svg`), or standalone code (`code`).
- Making targeted, safe revisions to an existing deliverable without rewriting the entire file (`hermes artifact edit`).

## Prerequisites

- The `hermes` CLI is available in `terminal` (run `hermes artifact --help` to confirm).
- Use `write_file` to author multi-line HTML, CSS, JS, or Markdown files in a scratch directory before publishing with `--file`.

## How to Run

Run `hermes artifact` via `terminal`. Add `--json` whenever you need machine-readable fields such as `slug` and `current_version`.

```bash
hermes artifact publish --title "Q4 Dashboard" --kind page --project finance --file index.html --file app.js --json
hermes artifact edit <slug> --base-version 1 --old "Old Heading" --new "New Heading" --label "copy tweak" --json
hermes artifact list --project finance --json
hermes artifact read <slug> --json
```

## Quick Reference

| Kind | Default Entry | Format & Conventions |
| --- | --- | --- |
| `page` | `index.html` | Single or multi-file HTML/CSS/JS; include `<meta name="hermes:search" content="...">` for FTS5 summary; use `./relative` paths for sibling assets. |
| `markdown` | `doc.md` | Standard GitHub Flavored Markdown; ideal for reports, RFCs, and specs. |
| `slides` | `slides.md` | Markdown deck: separate slides with `---` on its own line; add speaker notes below a slide with `Note:` (e.g. `Note: Key talking point`). |
| `files` | `asset.json` | JSON manifest plus sibling attachments passed with repeated `--file`. |
| `svg` | `graphic.svg` | Self-contained SVG with explicit `viewBox`. |
| `code` | `snippet.<ext>` | Pass `--language` (e.g. `python`, `typescript`) to pick the default filename. |

### Light / Dark Theme Adaptation (`page` / `svg`)

The Desktop preview sandbox injects `data-theme="light"` or `data-theme="dark"` on `document.documentElement` along with CSS custom properties (`--hermes-bg`, `--hermes-fg`, `--hermes-surface`, `--hermes-accent`, `--hermes-border`). Style pages to adapt cleanly in both modes:

```css
:root {
  color-scheme: light dark;
  --bg: var(--hermes-bg, #ffffff);
  --fg: var(--hermes-fg, #18181b);
  --surface: var(--hermes-surface, #f4f4f5);
  --border: var(--hermes-border, #e4e4e7);
  --accent: var(--hermes-accent, #2563eb);
}
[data-theme="dark"] {
  --bg: var(--hermes-bg, #0f1115);
  --fg: var(--hermes-fg, #f4f4f5);
  --surface: var(--hermes-surface, #181b22);
  --border: var(--hermes-border, #2a2f3a);
}
body { background: var(--bg); color: var(--fg); }
```

## Procedure

1. **Author files locally.** Use `write_file` to create `index.html`, `slides.md`, `doc.md`, or companion assets (`./data.json`, `./app.js`).
   - For `page`: add `<meta name="hermes:search" content="2-3 sentence summary in Chinese or English">` in `<head>` so search indexing captures a concise summary automatically.
   - For `slides`: put `---` between slides and optional `Note:` blocks for presenter notes:

   ```markdown
   # Q4 Product Review

   Revenue grew 38% YoY.

   Note: Open with the headline metric before walking through channels.

   ---

   ## Regional Breakdown

   - APAC: +44%
   - EMEA: +31%
   ```

2. **Publish version 1.** Run `hermes artifact publish` with `--title`, `--kind`, `--file` (or `--content`), optional `--project` / `--icon`, and `--json`. Record the returned `slug` and `current_version`.
3. **Iterate safely with optimistic locking (乐观锁局部改版).**
   - For small text revisions, read the current version with `hermes artifact read <slug> --json`, then apply exact single-occurrence edits with `hermes artifact edit <slug> --base-version N --old "..." --new "..." --json` (or `--edits-file edits.json`).
   - For multi-file updates, run `hermes artifact publish --slug <slug> --base-version N --mode patch --file updated.js --remove obsolete.css --json` (use `--mode replace` to replace the whole file set).
   - If the command exits with `version_conflict`, re-read `current_version`, inspect the latest content with `read_file` or `hermes artifact read`, and retry with the new `--base-version`.

## Pitfalls

- **Ambiguous `--old` text fails atomically.** Every `old_text` in `hermes artifact edit` must match **exactly once**; include surrounding context lines if a phrase repeats, otherwise the whole edit rolls back without creating a new version.
- **Relative asset paths only.** Never use absolute filesystem paths or `../` in HTML `<script src>` / `<link href>` / `fetch()`; keep assets inside the published bundle and reference them as `./app.js` or `./data.json`.
- **No external runtime secrets.** Never embed API keys, `.env` contents, or local credentials in published artifacts.

## Verification

- Confirm `hermes artifact read <slug> --meta --json` returns the expected `current_version`, `entry_file`, `summary`, and `current_files` list.
- For `slides`, verify slide boundaries (`---`) and `Note:` blocks render cleanly in `hermes artifact read <slug>`.
- For `page`, confirm `<meta name="hermes:search">` is populated in `summary` and every referenced `./` asset appears in `current_files`.
