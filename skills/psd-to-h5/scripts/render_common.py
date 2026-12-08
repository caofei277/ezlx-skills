#!/usr/bin/env python3
"""Shared rendering, sanitization, typography, and CSS helpers for psd-to-h5."""

from __future__ import annotations

from html import escape
import re
from typing import Any
from urllib.parse import quote


# Standard Photoshop BlendMode -> CSS mix-blend-mode mapping.
BLEND_MODE_MAP: dict[str, str] = {
    "multiply": "multiply",
    "screen": "screen",
    "overlay": "overlay",
    "darken": "darken",
    "lighten": "lighten",
    "color_dodge": "color-dodge",
    "color-dodge": "color-dodge",
    "color_burn": "color-burn",
    "color-burn": "color-burn",
    "hard_light": "hard-light",
    "hard-light": "hard-light",
    "soft_light": "soft-light",
    "soft-light": "soft-light",
    "difference": "difference",
    "exclusion": "exclusion",
    "hue": "hue",
    "saturation": "saturation",
    "color": "color",
    "luminosity": "luminosity",
}


def sanitize_stem(raw: Any, fallback: str = "psd-page", reserve_index: bool = True) -> str:
    """Create a filesystem- and URL-safe filename stem (no #, %, ?, &, /, etc.)."""
    text = str(raw or "").strip()
    stem = re.sub(r"[\x00-\x1f<>:\"/\\|?*#%&;+]+", "-", text)
    stem = re.sub(r"\s+", "-", stem)
    stem = re.sub(r"-{2,}", "-", stem).strip(" .-_") or fallback
    if reserve_index and stem.lower() in {".", "..", "index"}:
        stem = f"{stem}-page"
    return stem


def sanitize_state_dir(state_id: Any, used: set[str]) -> str:
    """Create a safe, unique, single-segment directory name for a flow state/overlay."""
    stem = sanitize_stem(state_id, fallback="state", reserve_index=False)
    if stem in {".", ".."}:
        stem = "state"
    candidate = stem
    suffix = 2
    while candidate in used:
        candidate = f"{stem}-{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def url_path(relative_path: str) -> str:
    """Percent-encode a POSIX relative path for safe use in HTML/CSS URLs."""
    return quote(str(relative_path), safe="/-_.~")


def infer_font_weight(font_name: Any, faux_bold: bool = False, override: Any = None) -> int:
    """Infer a CSS numeric font-weight (100-900) consistently across scripts."""
    if override is not None:
        try:
            weight = int(override)
            if 100 <= weight <= 900:
                return weight
        except (TypeError, ValueError):
            pass
    if faux_bold:
        return 700
    token = re.sub(r"[^a-z0-9]+", "", str(font_name or "").lower())
    # Order matters: check compound weights before shorter substrings.
    rules = (
        (("extralight", "ultralight", "xlight"), 200),
        (("thin", "hairline"), 100),
        (("light",), 300),
        (("semibold", "demibold", "demi"), 600),
        (("extrabold", "ultrabold", "heavy", "xbold"), 800),
        (("black", "ultra"), 900),
        (("medium",), 500),
        (("bold",), 700),
        (("regular", "normal", "book", "roman"), 400),
    )
    for keywords, value in rules:
        if any(keyword in token for keyword in keywords):
            return value
    return 400


def map_blend_mode(blend_mode: Any) -> str | None:
    """Map a Photoshop/psd-tools blend mode value to a CSS mix-blend-mode, or None."""
    if blend_mode is None:
        return None
    raw = str(blend_mode).strip()
    if "." in raw:
        raw = raw.rsplit(".", 1)[-1]
    key = raw.lower().strip()
    if key in ("", "normal", "pass_through", "passthrough", "pass-through"):
        return None
    return BLEND_MODE_MAP.get(key)


def semantic_eligibility(layer: dict[str, Any]) -> tuple[bool, str | None]:
    """Determine whether a text layer can be faithfully rendered as semantic HTML text."""
    text = layer.get("text")
    if not isinstance(text, str) or not text:
        return False, "no-text"
    if layer.get("effects"):
        return False, "has-layer-effects"
    if layer.get("has_warp"):
        return False, "has-text-warp"
    try:
        rotation = float(layer.get("rotation_deg", 0) or 0)
    except (TypeError, ValueError):
        rotation = 0.0
    if abs(rotation) > 0.5:
        return False, "has-rotation"
    return True, None


def is_card_preview(platform: str, max_stage_width: int) -> bool:
    """Only apply phone-card framing on desktop viewports for mobile/narrow stages."""
    return platform != "pc" and max_stage_width <= 960


def build_stage_css(
    *,
    width: int,
    height: int,
    max_stage_width: int,
    min_viewport_width: int,
    center: bool,
    platform: str,
    prefix: str = "psd",
    font_face_css: str = "",
    root_font_family: str = '-apple-system, BlinkMacSystemFont, "Helvetica Neue", "PingFang SC", sans-serif',
    include_hotspot: bool = False,
) -> str:
    """Generate unified stage CSS using container-query units (--u) with vw fallback."""
    justify = "center" if center else "flex-start"
    card_media = ""
    if is_card_preview(platform, max_stage_width):
        card_media = (
            f"@media (min-width: 520px) {{ "
            f".{prefix}-preview {{ padding: 28px 0; }} "
            f".{prefix}-stage {{ border-radius: 12px; box-shadow: 0 12px 40px rgba(34,24,14,.16); }} "
            f"}}\n"
        )
    hotspot_css = ""
    if include_hotspot:
        hotspot_css = (
            f".{prefix}-hotspot {{ position: absolute; "
            f"left: calc(var(--x) * 100% / var(--design-width)); "
            f"top: calc(var(--y) * 100% / var(--design-height)); "
            f"width: calc(var(--w) * 100% / var(--design-width)); "
            f"height: calc(var(--h) * 100% / var(--design-height)); "
            f"z-index: 10000; border: 0; background: transparent; cursor: pointer; }}\n"
            f".{prefix}-hotspot:focus-visible {{ outline: 2px solid #c88735; outline-offset: -2px; border-radius: 8px; }}\n"
            f".{prefix}-input {{ position: absolute; "
            f"left: calc(var(--x) * 100% / var(--design-width)); "
            f"top: calc(var(--y) * 100% / var(--design-height)); "
            f"width: calc(var(--w) * 100% / var(--design-width)); "
            f"height: calc(var(--h) * 100% / var(--design-height)); "
            f"z-index: 10001; border: 0; background: transparent; outline: none; font-family: inherit; "
            f"font-size: calc(var(--font-size, 26) * var(--u)); color: var(--color, #333333); "
            f"padding: 0 calc(var(--padding-x, 12) * var(--u)); }}\n"
            f".{prefix}-input::placeholder {{ color: var(--placeholder-color, #999999); }}\n"
            f".{prefix}-input:focus-visible {{ outline: 2px solid #c88735; outline-offset: -2px; "
            f"border-radius: calc(var(--radius, 8) * var(--u)); }}\n"
            ".sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; "
            "overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; border: 0; }\n"
            f".{prefix}-base-layers, .{prefix}-overlay-layers, .{prefix}-hotspots {{ "
            f"position: absolute; inset: 0; pointer-events: none; }}\n"
            f".{prefix}-text, .{prefix}-hotspot, .{prefix}-input {{ pointer-events: auto; }}\n"
            f'.{prefix}-stage[data-overlay="true"] .{prefix}-base-layers .{prefix}-text {{ pointer-events: none; }}\n'
        )
    prefix_css = f"{font_face_css}\n" if font_face_css else ""
    return (
        f"{prefix_css}"
        f":root {{ font-family: {root_font_family}; background: #f2f2f2; }}\n"
        "* { box-sizing: border-box; }\n"
        "html, body { margin: 0; min-height: 100%; }\n"
        f"body {{ min-width: {min_viewport_width}px; background: #f2f2f2; }}\n"
        f".{prefix}-preview {{ display: flex; justify-content: {justify}; min-height: 100vh; }}\n"
        f".{prefix}-stage {{ "
        f"--design-width: {width}; --design-height: {height}; --max-stage-width: {max_stage_width}px; "
        f"container-type: inline-size; position: relative; "
        f"width: min(100vw, var(--max-stage-width)); "
        f"aspect-ratio: var(--design-width) / var(--design-height); "
        f"overflow: hidden; background: #fff; isolation: isolate; align-self: flex-start; }}\n"
        f".{prefix}-stage * {{ --u: calc(min(100vw, var(--max-stage-width)) / var(--design-width)); }}\n"
        f"@supports (width: 1cqw) {{ .{prefix}-stage * {{ --u: calc(100cqw / var(--design-width)); }} }}\n"
        f".{prefix}-layer, .{prefix}-text {{ position: absolute; display: block; "
        f"left: calc(var(--x) * 100% / var(--design-width)); "
        f"top: calc(var(--y) * 100% / var(--design-height)); "
        f"width: calc(var(--w) * 100% / var(--design-width)); "
        f"height: calc(var(--h) * 100% / var(--design-height)); "
        f"z-index: var(--z); opacity: var(--opacity); }}\n"
        f".{prefix}-layer {{ user-select: none; -webkit-user-drag: none; }}\n"
        f".{prefix}-text {{ overflow: visible; color: var(--color, #3d3026); "
        f"font-size: calc(var(--font-size, 16) * var(--u)); "
        f"line-height: calc(var(--line-height, 16) * var(--u)); "
        f"margin-top: calc(var(--half-leading, 0) * -1 * var(--u)); "
        f"font-weight: var(--font-weight, 400); font-style: var(--font-style, normal); "
        f"letter-spacing: var(--letter-spacing, 0em); text-align: var(--text-align, left); "
        f"text-indent: calc(var(--first-line-indent, 0) * var(--u)); "
        f"padding-left: calc(var(--start-indent, 0) * var(--u)); "
        f"padding-right: calc(var(--end-indent, 0) * var(--u)); "
        f"white-space: nowrap; cursor: default; }}\n"
        f".{prefix}-paragraph {{ overflow: visible; white-space: pre-wrap; overflow-wrap: anywhere; }}\n"
        f".{prefix}-run {{ font-size: calc(var(--font-size, 16) * var(--u)); "
        f"font-weight: var(--font-weight, 400); font-style: var(--font-style, normal); "
        f"letter-spacing: var(--letter-spacing, 0em); color: var(--color, inherit); }}\n"
        f"{hotspot_css}"
        f"{card_media}"
    )


def format_css_family(value: Any) -> str:
    """Quote a bare font name while leaving an existing CSS font-family stack intact."""
    text = str(value or "").strip()
    if not text:
        return ""
    if "," in text or '"' in text or "'" in text:
        return text
    return f'"{text}"'


def render_standalone_layer_html(layer: dict[str, Any], index: int, text_mode: str) -> str:
    """Render one layer as HTML for standalone export_psd.py with full style parity."""
    left, top, right, bottom = layer["bounds"]
    w = right - left
    h = bottom - top
    text = layer.get("text")
    alt = escape(text or "", quote=True)
    opacity = 1.0 if layer.get("rendered_opacity") else float(layer.get("opacity", 255)) / 255.0
    blend = map_blend_mode(layer.get("blend_mode"))
    blend_css = f"mix-blend-mode:{blend};" if blend else ""
    base_style = f"--x:{left};--y:{top};--w:{w};--h:{h};--z:{index};--opacity:{opacity:.4f};{blend_css}"

    eligible = layer.get("semantic_eligible")
    if eligible is None:
        eligible, _ = semantic_eligibility(layer)
    use_semantic = text_mode == "semantic" and bool(text) and bool(eligible)
    if not use_semantic:
        if layer.get("css_background_eligible") and layer.get("solid_color"):
            solid_color = escape(str(layer["solid_color"]), quote=True)
            return (
                f'      <div class="psd-layer psd-solid" data-layer="{escape(layer["name"], quote=True)}" '
                f'data-kind="{escape(str(layer["kind"]), quote=True)}" data-solid-color="{solid_color}" '
                f'style="{base_style}background-color:{solid_color};"></div>'
            )
        src = url_path(layer["asset"])
        return (
            f'      <img class="psd-layer" src="{src}" alt="{alt}" '
            f'data-layer="{escape(layer["name"], quote=True)}" data-kind="{escape(str(layer["kind"]), quote=True)}" '
            f'data-text="{alt}" style="{base_style}" />'
        )

    font_size = max(1.0, float(layer.get("font_size") or h * 0.78))
    is_paragraph = layer.get("text_layout") == "paragraph" or h > font_size * 1.4
    css_line_height = float(layer.get("line_height") or font_size) if is_paragraph else float(h)
    half_leading = max(0.0, (css_line_height - font_size) / 2.0) if is_paragraph else 0.0
    font_weight = int(layer.get("font_weight") or 400)
    font_style = escape(str(layer.get("font_style") or "normal"), quote=True)
    letter_spacing = float(layer.get("letter_spacing") or 0.0)
    color = escape(str(layer.get("text_color") or "#3d3026"), quote=True)
    text_align = escape(str(layer.get("text_align") or "left"), quote=True)
    first_indent = float(layer.get("first_line_indent") or 0.0)
    start_indent = float(layer.get("start_indent") or 0.0)
    end_indent = float(layer.get("end_indent") or 0.0)

    text_style = (
        f"{base_style}"
        f"--font-size:{font_size:.4f};--line-height:{css_line_height:.4f};"
        f"--half-leading:{half_leading:.4f};--font-weight:{font_weight};"
        f"--font-style:{font_style};--letter-spacing:{letter_spacing:.4f}em;"
        f"--color:{color};--text-align:{text_align};"
        f"--first-line-indent:{first_indent:.4f};--start-indent:{start_indent:.4f};"
        f"--end-indent:{end_indent:.4f};"
    )
    font_family = format_css_family(layer.get("font_css_family") or layer.get("font_family"))
    if font_family:
        text_style += f"font-family:{escape(font_family, quote=True)};"

    text_class = "psd-text psd-paragraph" if is_paragraph else "psd-text"
    manual_attr = ""
    psd_line_count = int(layer.get("psd_line_count") or 0)
    if psd_line_count > 0 and "\r" in str(text):
        if psd_line_count == len(str(text).split("\r")):
            manual_attr = f' data-fix-manual-lines="{psd_line_count}"'

    runs = layer.get("text_runs") or []
    if len(runs) > 1:
        inner_parts: list[str] = []
        for run in runs:
            r_text = str(run.get("text", "")).replace("\r", "\n")
            r_size = float(run.get("font_size") or font_size)
            r_weight = int(run.get("font_weight") or font_weight)
            r_style = escape(str(run.get("font_style") or font_style), quote=True)
            r_ls = float(run.get("letter_spacing") if run.get("letter_spacing") is not None else letter_spacing)
            r_color = escape(str(run.get("color") or color), quote=True)
            r_css = (
                f"--font-size:{r_size:.4f};--font-weight:{r_weight};"
                f"--font-style:{r_style};--letter-spacing:{r_ls:.4f}em;--color:{r_color};"
            )
            r_family = format_css_family(run.get("font_css_family") or run.get("font_family"))
            if r_family:
                r_css += f"font-family:{escape(r_family, quote=True)};"
            inner_parts.append(f'<span class="psd-run" style="{r_css}">{escape(r_text)}</span>')
        inner_html = "".join(inner_parts)
    else:
        inner_html = escape(str(text).replace("\r", "\n"))

    return (
        f'      <span class="{text_class}" '
        f'data-layer="{escape(layer["name"], quote=True)}" data-kind="{escape(str(layer["kind"]), quote=True)}" '
        f'data-text="{alt}"{manual_attr} style="{text_style}">{inner_html}</span>'
    )


MANUAL_LINE_BREAK_JS = """(() => {
  function fixManualLineBreaks() {
    for (const node of document.querySelectorAll('[data-fix-manual-lines]')) {
      const expected = Number(node.dataset.fixManualLines);
      const range = document.createRange();
      range.selectNodeContents(node);
      const rects = Array.from(range.getClientRects()).filter(r => r.width > 1);
      if (rects.length > expected) {
        node.style.whiteSpace = 'pre';
        if (node.children.length === 0) {
          node.textContent = node.textContent.split('\\n').map(s => s.trimEnd()).join('\\n');
        }
      }
    }
  }
  const fontReady = document.fonts && document.fonts.ready ? document.fonts.ready : Promise.resolve();
  fontReady.then(fixManualLineBreaks);
})();
"""
