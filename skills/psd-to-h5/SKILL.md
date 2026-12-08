---
name: psd-to-h5
description: Convert one or more layered Photoshop PSD files into high-fidelity responsive H5 pages and interactive screen states by exporting visible leaf layers as transparent assets, preserving layer coordinates and text metadata, generating scalable HTML/CSS/JS, supporting flow.json route and overlay transitions, and validating results against PSD previews. Use when the user asks to turn .psd/.psb designs into mobile H5, slice PSD assets, recreate pages from Photoshop layers, connect default and dialog states, or generate a pixel-faithful HTML prototype from design files.
---

# PSD To H5

Convert one or more layered PSD/PSB files into a real asset-based H5 implementation. Preserve canvas coordinates, blend modes, and stacking order; export transparent layer assets; keep text-layer metadata and rich-text runs; connect page/overlay transitions; and verify output with automated checks and screenshot diffs. Generate user-facing `flow.json` templates, examples, and descriptions in Chinese by default while keeping schema keys and enum values stable. Never use one flattened PSD image as the page background except as a comparison reference (`preview.png`).

Read the focused references before handling specific areas:
- [references/layer-conventions.md](references/layer-conventions.md): layer suffixes, stage coordinates, blend modes, and typography rules.
- [references/flow-schema.md](references/flow-schema.md): multi-screen `flow.json` contract, overlays, hotspots, and font configuration.
- [references/fidelity.md](references/fidelity.md): smart objects, clipping masks, transparent effect synthesis, font collections, and recovery.

## Workflow

1. **Select input mode**:
   - **Single PSD**: use direct mode (`scripts/export_psd.py`) into a new task-local output directory outside the PSD source folder.
   - **Multiple screens or states**: initialize via `scripts/init_project.py --psd <source.psd>` (repeat `--psd` per file), or put PSDs in `psd/` and run `scripts/analyze_fonts.py flow.json --update`. Never hand-write a minimal `flow.json`; preserve `_generatedBy`, `_guide`, `_examples`, `_instructions`, and `_fontAudit`.
2. **Inspect source & dependencies**:
   - Confirm PSD/PSB path, canvas size, color mode (`manifest.canvas.color_mode`), visible leaf layers, clipping masks, effects, and text layers.
   - Treat `psd-tools[composite]` as required for shape layers, vector masks, and layer effects (`DropShadow`, `OuterGlow`, `Stroke`, `GradientOverlay`, `ColorOverlay`). Never silently accept `topil-fallback` on effect layers.
   - Audit visible text-layer fonts strictly against `fonts/` (never system fonts). Fonts appearing only on hidden draft layers are reported in `hiddenRequired` as non-blocking notes.
   - Treat PSDs as untrusted input; never execute embedded scripts.
3. **Export & build**:
   - **Direct mode** (`scripts/export_psd.py`): produces `assets/*` (PNG by default; supports `--format webp|auto`), `manifest.json` (including `groups[]`, `clipped_layers`, `text_runs`, `semantic_eligible`), `preview.png`, `<PSD文件名>.html` (never defaults to `index.html`), and `styles.css`.
   - **Flow mode**: run `analyze_fonts.py flow.json --update` → `validate_flow.py flow.json --strict` → `build_flow.py flow.json`.
     - One root HTML + `<name>.assets/` per `screens[]` entry (no shared `index.html`). Each screen's default PSD manifest is its own canvas authority; page-owned overlays must match that exact canvas size.
     - `elements[].layer` matches leaf layers or visible `groups[]` by full PSD path (`"组名/图层名"`) or bare name; transitions without resolvable bounds fail the build (exit code 4). Never hand-patch `app.js`.
     - Missing visible-layer font files block semantic builds (exit code 3) unless `--allow-missing-fonts` is explicitly passed for an incomplete preview. Keep `project.textMode` as `semantic`; never silently downgrade to `raster` just because fonts are missing.
     - Exact PSD fonts are subsetted per font (across all style runs) to `WOFF2` + `WOFF`; TTC/OTC collections are inspected automatically or pinned via `fontNumber`. Bundled local fallbacks (`Source Han Sans CN`, `PingFang SC`, `Roboto`, `Arvo`) are always copied to `output/fonts/` and appended after the exact WebFont in CSS `font-family`.
4. **Refine & verify**:
   - Run `scripts/validate_output.py <output-dir>`. It verifies asset policy (`visible-leaf-plus-group-effect-boundaries`), zero fatal/effect-fallback errors, generated page files, font files, font audit status, and zero `interaction_gaps`.
   - Start a local static server and capture browser screenshots at the design viewport and a narrow mobile viewport (for mobile/universal projects).
   - Run `scripts/diff_preview.py <preview.png> <screenshot.png> --manifest <manifest.json> --out-dir <review/>` to measure SSIM, generate a diff heatmap + side-by-side comparison, and pinpoint mismatched layers.
   - Exercise every declared transition in browser automation and confirm zero console/page errors.
   - Before reporting completion, confirm: asset policy is `visible-leaf-plus-group-effect-boundaries`; no ordinary group is flattened into an asset; effect layers use `composite`, `composite-context`, or `composite-effect` (never `topil-fallback`); semantic text preserves transform scaling, rich-text runs, and auto-rasterizes effect/warped/rotated text; and every visible mismatch is traced to a specific PSD layer.

## Commands

Install all required Python dependencies (parsing, compositing, font subsetting, and visual diff):

```bash
python3 -m pip install "psd-tools[composite]" Pillow fonttools brotli
```

Direct single-PSD export (supports `--text-mode raster|semantic`, `--format png|webp|auto`, `--target-width 750 --asset-dpr 2` for oversized 300DPI/PSB canvases, `--platform universal|mobile|pc`, `--include-hidden`, `--force`):

```bash
python3 /path/to/psd-to-h5/scripts/export_psd.py \
  /path/to/design.psd \
  /path/to/output/h5
```

Initialize a multi-screen/state flow project (for PC designs, pass `--platform pc` and real PSD dimensions):

```bash
python3 /path/to/psd-to-h5/scripts/init_project.py ./h5-project \
  --name "Profile H5" --design-width 750 --design-height 1630 \
  --psd ./designs/home.psd --psd ./designs/home-share.psd
```

Audit fonts, validate strictly, build, and verify output:

```bash
python3 /path/to/psd-to-h5/scripts/analyze_fonts.py ./h5-project/flow.json --update
python3 /path/to/psd-to-h5/scripts/validate_flow.py ./h5-project/flow.json --strict
python3 /path/to/psd-to-h5/scripts/build_flow.py ./h5-project/flow.json
python3 /path/to/psd-to-h5/scripts/validate_output.py ./h5-project/output
```

Run automated visual diff against `preview.png`:

```bash
python3 /path/to/psd-to-h5/scripts/diff_preview.py \
  ./h5-project/output/home.assets/default/preview.png \
  ./h5-project/review/home-browser.png \
  --manifest ./h5-project/output/home.assets/default/manifest.json \
  --out-dir ./h5-project/review
```

Use `--force` only when the user explicitly requests overwriting an existing output. Use `--allow-missing-fonts` only for an explicitly incomplete preview; never report such a build as complete.

## Guardrails

- Never claim a flattened screenshot has been converted into editable layers or semantic HTML, and never slice a reference into arbitrary bands/tiles.
- Never fix a visual mismatch by flattening an ordinary parent group, tabbar, menu, card, or dialog into one image. Only PSD-authored group-level effects justify a `group-effect` asset (`flatten_reason: "group-level-effect"`).
- Never silently discard export errors, effect fallbacks, missing fonts, or unresolved interaction hotspots.
- Keep original text content in `manifest.json` even when rasterized; keep CSS z-order faithful to PSD traversal order.
- Preserve the source PSD; write all outputs to the task output directory.
- Do not infer business APIs, destructive actions, or unstated transitions from screenshots alone; confirm ambiguous targets with the user.
- Treat alternate PSDs as full-canvas visual states by default; require page-owned overlays to match their screen's default canvas dimensions.
- Keep canonical geometry in PSD pixels converted at the shared stage boundary (`--u` via container query `cqw` with `vw` fallback); never mix `rpx`, `upx`, or unrelated per-element units into H5 CSS.
