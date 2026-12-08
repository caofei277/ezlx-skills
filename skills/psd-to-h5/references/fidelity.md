# Fidelity And Failure Modes

## Reliable Cases

Layered UI screens with a known canvas, ordinary or multi-style text layers, transparent icons, flat/gradient shapes, clipping masks, blend modes, and simple groups convert reliably while keeping responsive stage fidelity.

## Risky Cases

- **Smart objects** may expose only a rendered thumbnail instead of editable source content.
- **CMYK / Lab PSDs**: `manifest.canvas.color_mode` records the document color space and emits a warning when non-RGB, as browser sRGB rendering may shift colors.
- **Shape & layer effects**: vector masks, `GradientOverlay`, `ColorOverlay`, `Stroke`, `DropShadow`, and `OuterGlow` require `psd-tools[composite]`. The exporter fails instead of silently falling back to `topil()`.
- **Text effects, warp, and rotation**: text layers with Photoshop effects, warp deformation, or rotation > 0.5° cannot be represented accurately by flat HTML spans. The exporter flags them `semantic_eligible: false` so semantic builds keep their faithful raster PNG while retaining text metadata.
- **Missing fonts**: exact PSD fonts on visible text layers are required for semantic text. Fonts appearing solely on hidden draft layers are recorded in `hiddenRequired` and do not block builds.
- **Font collections**: `.ttf`/`.otf` filenames may actually be TTC/OTC collections (`ttcf` signature). The builder inspects collection faces, honors explicit `fontNumber` or auto-matches by PSD font name, and records selection evidence in `font-audit.json`.
- **Bundled fallbacks**: subsetted `Source Han Sans CN`, `PingFang SC`, `Roboto`, and `Arvo` are always copied into `output/fonts/` and appended after the exact WebFont in CSS `font-family` (ordered by `cjk`, `latin`, or `serif`). They improve runtime resilience but never clear a missing exact-font audit.
- **Single-line & manual-break text**: PSD glyph bounds are tight; single-line text uses `white-space: nowrap` and `overflow: visible`. Manual `\r` line breaks are compared against `psd_line_count` (computed with intra-glyph gap merging so characters like `二`/`三`/`=` are never split) and switched to `white-space: pre` if font-metric variance introduces an extra wrap.
- **Clipping masks**: `psd-tools` composites visible `clipping=True` children directly into their base layer's `composite()`. The exporter consolidates clipped children onto the base layer (recording `clipped_layers` metadata) instead of exporting unclipped duplicate rectangles on top.
- **Group flattening**: ordinary groups are structural containers (their bounds are recorded in `manifest.groups[]` for hotspot lookup, with no image asset). A group asset is allowed only when the PSD itself applies an enabled layer effect on that group (`asset_scope: "group-effect"`, `flatten_reason: "group-level-effect"`).
- **Solid-color backgrounds & decode memory**: large fully-opaque single-color layers (without effects or non-normal blend modes) are flagged `css_background_eligible: true` with `solid_color: "#rrggbb"` and rendered as CSS `background-color` `<div>` nodes instead of decoded bitmaps, avoiding multi-megabyte mobile bitmap buffers.
- **Placeholder & embedded smart-object diagnostics**: large opaque solid-black shapes/bitmaps (`>= 10000 px²`) emit a non-blocking `placeholder_hint: "large-solid-black-region"` warning so missing designer artwork is caught early without blocking valid dark UI cards. Embedded PSD/PSB smart objects are inspected best-effort for `embedded_text` and reported as non-blocking notes when baked text may need an interactive form control.
- **Baked inputs merged into bitmaps (Snap-to-Edges & Clean-Plate)**: when a designer merges a text box/search bar into a smart object or banner bitmap, do not cut a hole in the outer frame (which causes 1px corner/shadow seams) and do not rely on LLM coordinate guesses. Use `scripts/semantic_regions.py annotate` to inspect one Set-of-Mark preview image, `snap` to lock ±1px widget bounds and `inner_safe_bounds` via color/component boundaries, and `clean-plate` to erase only the baked interior placeholder text before overlaying a transparent `elements[].type: "input"`.

## Transparent Effect Synthesis & Bounds

Outer strokes (`Stroke` with `OutF`/`CtrF`), `DropShadow`, and `OuterGlow` extend outside `layer.bbox`. The exporter expands the viewport (`effect_padding`) around both leaf layers and `group-effect` groups, renders the isolated layer onto a transparent canvas via `layer.composite(viewport=expanded_bounds)`, and synthesizes enabled `DropShadow`/`OuterGlow` directly from the isolated alpha channel behind the layer (`render_mode: "composite-effect"`). This avoids cropping the flattened PSD and prevents opaque background or upper-layer leakage into rounded corners and page overlays.

## Visual Verification & Recovery

1. Run `scripts/validate_output.py <output-dir>` to verify manifests, assets, fonts, and interaction hotspots.
2. Run `scripts/diff_preview.py <preview.png> <screenshot.png> --manifest <manifest.json> --out-dir <review/>` to get an SSIM score, red diff heatmap, side-by-side comparison, and `top_mismatched_layers` ranked by changed-pixel ratio.
3. For any layer with composite failure, confirm `psd-tools[composite]` is installed; if a Photoshop-only filter/adjustment still differs, export that single layer as a transparent PNG from Photoshop/Photopea at the exact same bounds and z-index.
4. Re-run `diff_preview.py` until every visible mismatch is resolved or traced to a documented layer cause.
