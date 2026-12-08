# Layer Conventions

Layer names are metadata, not a substitute for inspecting the layer type and rendered result. Prefer explicit names when the designer provides them:

| Suffix | Meaning | H5 treatment |
| --- | --- | --- |
| `|text` | Editable text candidate | Use HTML text when `semantic_eligible` is true and fonts match; keep raster fallback |
| `|img` | Bitmap or smart object | Use the exported transparent asset |
| `|bg` | Background or gradient | Use a layer asset or CSS only when CSS matches the preview |
| `|button` | Interactive visual region | Wrap or bind as a semantic button hotspot |
| `|link` | Navigation visual region | Wrap or bind as an anchor/route transition |
| `|group` | Layout/container group | Keep structural (bounds recorded in `manifest.groups[]` for hotspot lookup); do not flatten unless group-level PSD effects exist |

When no suffix exists, use PSD layer kind and visual inspection. `type` layers are text candidates, `smartobject` layers are bitmap candidates, `shape` layers use composite raster output when effects/masks are present, and ordinary `group` layers remain structural containers.

## Coordinate & Blending Rules

- Use the PSD canvas as the design coordinate system and store bounds as `[left, top, right, bottom]` in source pixels.
- Render every target inside one container-queried stage (`container-type: inline-size`) whose width is `min(100vw, maxStageWidth)` and whose aspect ratio matches the PSD. Typography and indents scale via `--u: calc(100cqw / var(--design-width))` (with `min(100vw, var(--max-stage-width))` fallback), guaranteeing exact alignment even when `maxStageWidth < designWidth` or scrollbars are present.
- Apply desktop phone-card framing (`padding`, `border-radius`, `box-shadow`) only for narrow/mobile stages (`platform != "pc"` and `maxStageWidth <= 960`). PC designs render cleanly without phone-card chrome.
- Keep PSD pixels as the canonical unit; never mix `rpx` or `upx` into H5 CSS.
- Retain PSD z-order and map non-normal Photoshop blend modes (`multiply`, `screen`, `overlay`, `darken`, `lighten`, `soft-light`, `hard-light`, `color-dodge`, `color-burn`, `difference`, `exclusion`, `hue`, `saturation`, `color`, `luminosity`) to CSS `mix-blend-mode` inside the isolated stage (`isolation: isolate`).

## Text Rules

The `manifest.json` text entry is authoritative for content and transform-scaled metrics (`font_size`, `line_height`, `letter_spacing`, `first_line_indent`, `start_indent`, `end_indent`, and multi-style `text_runs`). Verify:

- exact WebFont family, weight (100–900), and bundled fallback category;
- transform scaling (`transform_scale`) and aspect-adjusted `letter_spacing` in `em`;
- paragraph wrapping, half-leading compensation (`--half-leading`), and `psd_line_count` manual-line-break detection;
- whether the layer has Photoshop layer effects, text warp (`has_warp`), or rotation (`rotation_deg`).

Layers with effects, warp, or rotation > 0.5° are marked `semantic_eligible: false` and stay rasterized automatically so styling is never lost while preserving `alt` / `data-text` accessibility.
