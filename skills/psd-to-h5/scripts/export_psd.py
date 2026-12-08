#!/usr/bin/env python3
"""Export visible PSD leaf layers and generate a responsive asset-based H5 render."""

from __future__ import annotations

import argparse
import io
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Iterable

from render_common import (
    MANUAL_LINE_BREAK_JS,
    build_stage_css,
    infer_font_weight,
    map_blend_mode,
    render_standalone_layer_html,
    sanitize_stem,
    semantic_eligibility,
)


def fail(message: str) -> None:
    print(f"[psd-to-h5] error: {message}", file=sys.stderr)
    raise SystemExit(2)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Path to a .psd or .psb file")
    parser.add_argument("output", type=Path, help="New output directory")
    parser.add_argument("--include-hidden", action="store_true", help="Export hidden leaf layers too")
    parser.add_argument("--text-mode", choices=("raster", "semantic"), default="raster")
    parser.add_argument("--format", dest="asset_format", choices=("png", "webp", "auto"), default="png", help="Asset image format (default: png; auto uses WebP for large opaque images)")
    parser.add_argument("--target-width", type=int, default=0, help="Optional target H5 canvas width (e.g. 750) to proportionally downscale oversized print/300DPI PSDs")
    parser.add_argument("--asset-dpr", type=float, default=1.0, help="Device pixel ratio multiplier for exported bitmaps when --target-width downscales (e.g. 2 for crisp @2x)")
    parser.add_argument("--platform", choices=("universal", "mobile", "pc"), default="universal", help="Target viewport family for standalone HTML preview")
    parser.add_argument("--allow-render-fallback", action="store_true", help="Allow effect-bearing layers to fall back to topil when composite rendering fails")
    parser.add_argument("--force", action="store_true", help="Allow overwriting generated files in an existing output directory")
    return parser.parse_args()


def load_dependencies(require_composite: bool = True):
    try:
        from PIL import Image  # noqa: F401
        from psd_tools import PSDImage
    except ImportError:
        fail("missing dependencies; run: python3 -m pip install psd-tools Pillow")
    if require_composite:
        missing = []
        for name in ("scipy", "aggdraw", "skimage"):
            try:
                __import__(name)
            except ImportError:
                missing.append(name)
        if missing:
            fail(
                "missing PSD composite dependencies: "
                + ", ".join(missing)
                + "; install with: python3 -m pip install 'psd-tools[composite]'"
            )
    return PSDImage


def safe_filename(name: str, index: int, ext: str = "png") -> str:
    ascii_name = name.encode("ascii", "ignore").decode("ascii")
    ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "-", ascii_name).strip("-.")[:48]
    return f"{index:04d}-{ascii_name or 'layer'}.{ext}"


def html_filename(source_stem: str) -> str:
    """Use the PSD title as the standalone preview document name."""
    return f"{sanitize_stem(source_stem, fallback='psd-page', reserve_index=True)}.html"


def as_bounds(value: Any) -> list[int] | None:
    if value is None:
        return None
    try:
        bounds = [int(round(float(item))) for item in value]
    except (TypeError, ValueError):
        return None
    return bounds if len(bounds) == 4 and bounds[2] > bounds[0] and bounds[3] > bounds[1] else None


def layer_text(layer: Any) -> str | None:
    if getattr(layer, "kind", None) != "type":
        return None
    value = getattr(layer, "text", None)
    return value if isinstance(value, str) else None


def layer_transform_metrics(layer: Any) -> tuple[float, float, float]:
    """Return (scale_x, scale_y, rotation_deg) from a type layer's 2D affine matrix."""
    transform = getattr(layer, "transform", None)
    if not transform or len(transform) < 4:
        return 1.0, 1.0, 0.0
    try:
        a, b, c, d = (float(transform[0]), float(transform[1]), float(transform[2]), float(transform[3]))
    except (TypeError, ValueError):
        return 1.0, 1.0, 0.0
    scale_x = math.hypot(a, b) or 1.0
    scale_y = math.hypot(c, d) or scale_x or 1.0
    rotation_deg = math.degrees(math.atan2(b, a))
    return scale_x, scale_y, round(rotation_deg, 3)


def layer_has_warp(layer: Any) -> bool:
    """Detect whether a Photoshop type layer has non-trivial warp deformation."""
    warp = getattr(layer, "warp", None)
    if not warp:
        return False
    try:
        style = warp.get(b"warpStyle") if hasattr(warp, "get") else None
        if style is not None:
            enum_val = getattr(style, "enum", style)
            if enum_val in (b"warpNone", "warpNone"):
                return False
            return True
    except Exception:
        return False
    return False


def _first_style_data(engine: dict[str, Any]) -> dict[str, Any]:
    runs = ((engine.get("StyleRun") or {}).get("RunArray") or [])
    if not runs:
        return {}
    return ((runs[0].get("StyleSheet") or {}).get("StyleSheetData") or {})


def _first_paragraph_properties(engine: dict[str, Any]) -> dict[str, Any]:
    runs = ((engine.get("ParagraphRun") or {}).get("RunArray") or [])
    if not runs:
        return {}
    return ((runs[0].get("ParagraphSheet") or {}).get("Properties") or {})


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _justification(value: Any) -> str:
    return {
        0: "left",
        1: "right",
        2: "center",
        3: "justify",
    }.get(value, "left")


def count_rendered_lines(image: Any, font_size: float = 16.0) -> int:
    """Count visual text lines in an RGBA image while merging intra-glyph stroke gaps.

    Characters such as 二, 三, =, or ： have transparent horizontal gaps inside a
    single line. Merging vertical gaps smaller than ~22% of font_size prevents
    splitting one visual line into multiple false blocks.
    """
    try:
        rgba = image.convert("RGBA") if getattr(image, "mode", None) != "RGBA" else image
        alpha = rgba.getchannel("A")
        w, h = rgba.size
        if w <= 0 or h <= 0:
            return 0
        try:
            import numpy as np

            active_rows = (np.asarray(alpha).max(axis=1) > 10).tolist()
        except Exception:
            raw = alpha.tobytes()
            active_rows = [max(raw[y * w : (y + 1) * w]) > 10 for y in range(h)]

        spans: list[tuple[int, int]] = []
        start: int | None = None
        for y, active in enumerate(active_rows):
            if active and start is None:
                start = y
            elif not active and start is not None:
                spans.append((start, y - 1))
                start = None
        if start is not None:
            spans.append((start, h - 1))
        if not spans:
            return 0
        min_gap = max(2, int(round(max(8.0, float(font_size or 16.0)) * 0.22)))
        merged = [spans[0]]
        for span_start, span_end in spans[1:]:
            prev_start, prev_end = merged[-1]
            if span_start - prev_end - 1 < min_gap:
                merged[-1] = (prev_start, span_end)
            else:
                merged.append((span_start, span_end))
        return len(merged)
    except Exception:
        return 0


def text_layout(layer: Any, text: str) -> dict[str, Any]:
    """Extract transform-scaled paragraph geometry and leading from Photoshop EngineData."""
    engine = getattr(layer, "engine_dict", {}) or {}
    style = _first_style_data(engine)
    paragraph = _first_paragraph_properties(engine)
    scale_x, scale_y, rotation_deg = layer_transform_metrics(layer)
    raw_font_size = _number(style.get("FontSize")) or 16.0
    font_size = raw_font_size * scale_y
    raw_leading = _number(style.get("Leading"))
    leading = raw_leading * scale_y if raw_leading is not None else None
    auto_leading = _number(paragraph.get("AutoLeading")) or 1.2
    use_auto_leading = bool(style.get("AutoLeading")) or leading is None or leading <= 0
    line_height = font_size * auto_leading if use_auto_leading else leading
    is_paragraph = bool(re.search(r"[\r\n]", text)) or paragraph.get("Justification") == 3
    return {
        "text_layout": "paragraph" if is_paragraph else "single-line",
        "line_height": round(line_height, 4),
        "line_height_source": "auto-leading" if use_auto_leading else "explicit-leading",
        "auto_leading": auto_leading,
        "text_align": _justification(paragraph.get("Justification", 0)),
        "first_line_indent": round((_number(paragraph.get("FirstLineIndent")) or 0.0) * scale_x, 4),
        "start_indent": round((_number(paragraph.get("StartIndent")) or 0.0) * scale_x, 4),
        "end_indent": round((_number(paragraph.get("EndIndent")) or 0.0) * scale_x, 4),
        "space_before": round((_number(paragraph.get("SpaceBefore")) or 0.0) * scale_y, 4),
        "space_after": round((_number(paragraph.get("SpaceAfter")) or 0.0) * scale_y, 4),
        "rotation_deg": rotation_deg,
        "has_warp": layer_has_warp(layer),
    }


def _extract_run_style(
    data: dict[str, Any],
    font_set: list[Any],
    paragraph: dict[str, Any],
    scale_x: float,
    scale_y: float,
) -> dict[str, Any]:
    raw_index = data.get("Font")
    index = int(raw_index) if raw_index is not None else -1
    font_name = ""
    if 0 <= index < len(font_set):
        font_name = str(font_set[index].get("Name", "")).strip().strip("'\"")
    raw_size = _number(data.get("FontSize"))
    font_size = raw_size * scale_y if raw_size is not None else None
    raw_leading = _number(data.get("Leading"))
    leading = raw_leading * scale_y if raw_leading is not None else None
    auto_leading = _number(paragraph.get("AutoLeading")) or 1.2
    use_auto_leading = bool(data.get("AutoLeading")) or leading is None or leading <= 0
    fill = data.get("FillColor") or {}
    values = fill.get("Values") or []
    color = None
    if len(values) >= 4:
        # Photoshop stores this color as alpha, red, green, blue.
        color = "#%02x%02x%02x" % tuple(max(0, min(255, round(float(value) * 255))) for value in values[1:4])
    # Tracking is in 1/1000 em relative to FontSize; because font_size already
    # includes scale_y, expressing letter_spacing in em only needs scale_x/scale_y.
    aspect_ratio = (scale_x / scale_y) if scale_y else 1.0
    tracking_em = float(data.get("Tracking", 0) or 0) / 1000.0 * aspect_ratio
    return {
        "font_family": font_name,
        "font_size": round(font_size, 4) if font_size is not None else None,
        "font_weight": infer_font_weight(font_name, faux_bold=bool(data.get("FauxBold"))),
        "font_style": "italic" if data.get("FauxItalic") else "normal",
        "letter_spacing": round(tracking_em, 6),
        "color": color,
        "line_height": round((font_size or 16.0) * auto_leading if use_auto_leading else leading, 4),
        "line_height_source": "auto-leading" if use_auto_leading else "explicit-leading",
        "transform_scale": [round(scale_x, 4), round(scale_y, 4)],
    }


def text_styles(layer: Any) -> list[dict[str, Any]]:
    """Extract browser-relevant character styles from Photoshop EngineData."""
    if getattr(layer, "kind", None) != "type":
        return []
    try:
        engine = getattr(layer, "engine_dict", {}) or {}
        resources = getattr(layer, "resource_dict", {}) or {}
        font_set = resources.get("FontSet", []) or []
        runs = ((engine.get("StyleRun") or {}).get("RunArray") or [])
        paragraph = _first_paragraph_properties(engine)
        scale_x, scale_y, _ = layer_transform_metrics(layer)
        styles: list[dict[str, Any]] = []
        for run in runs:
            data = ((run.get("StyleSheet") or {}).get("StyleSheetData") or {})
            styles.append(_extract_run_style(data, font_set, paragraph, scale_x, scale_y))
        return [style for style in styles if style.get("font_family") or style.get("font_size")]
    except Exception:
        return []


def text_runs(layer: Any, text: str) -> list[dict[str, Any]]:
    """Split text into styled runs using StyleRun.RunLengthArray when multi-styled."""
    if getattr(layer, "kind", None) != "type" or not text:
        return []
    try:
        engine = getattr(layer, "engine_dict", {}) or {}
        resources = getattr(layer, "resource_dict", {}) or {}
        font_set = resources.get("FontSet", []) or []
        style_run = engine.get("StyleRun") or {}
        run_array = style_run.get("RunArray") or []
        lengths = style_run.get("RunLengthArray") or []
        if not run_array or len(run_array) != len(lengths):
            return []
        paragraph = _first_paragraph_properties(engine)
        scale_x, scale_y, _ = layer_transform_metrics(layer)
        result: list[dict[str, Any]] = []
        cursor = 0
        total = len(text)
        for run, raw_len in zip(run_array, lengths):
            try:
                length = int(raw_len)
            except (TypeError, ValueError):
                continue
            if length <= 0 or cursor >= total:
                continue
            segment = text[cursor : min(cursor + length, total)]
            cursor += length
            if not segment:
                continue
            data = ((run.get("StyleSheet") or {}).get("StyleSheetData") or {})
            style = _extract_run_style(data, font_set, paragraph, scale_x, scale_y)
            result.append({"text": segment, **style})
        if cursor < total and result:
            result[-1]["text"] += text[cursor:]
        # Merge adjacent runs whose rendered style is identical (Photoshop often
        # splits uniform text layers into multiple identical runs on edits/newlines).
        merged: list[dict[str, Any]] = []
        for item in result:
            if merged:
                prev = merged[-1]
                same_style = all(
                    prev.get(k) == item.get(k)
                    for k in ("font_family", "font_size", "font_weight", "font_style", "letter_spacing", "color")
                )
                if same_style:
                    prev["text"] += item["text"]
                    continue
            merged.append(item)
        return merged
    except Exception:
        return []


def enabled_effects(layer: Any) -> list[Any]:
    try:
        items = list(getattr(layer, "effects", ()) or ())
    except Exception:
        return []
    return [effect for effect in items if getattr(effect, "enabled", True)]


def has_effects(layer: Any) -> bool:
    return bool(enabled_effects(layer))


def effect_padding(layer: Any) -> int:
    """Estimate the outward extent needed for effects that can exceed layer.bbox."""
    maximum = 0.0
    for effect in enabled_effects(layer):
        name = type(effect).__name__
        size = float(getattr(effect, "size", 0) or 0)
        distance = float(getattr(effect, "distance", 0) or 0)
        angle = math.radians(float(getattr(effect, "angle", 90) or 90))
        if name in ("DropShadow", "Shadow"):
            blur_reach = size * 1.5 + 4.0
            offset = max(abs(distance * math.cos(angle)), abs(distance * math.sin(angle)))
            maximum = max(maximum, blur_reach + offset)
        elif name == "OuterGlow":
            maximum = max(maximum, size * 1.5 + 4.0)
        elif name == "Stroke":
            position = getattr(effect, "position", b"OutF")
            if position in (b"OutF", "OutF", "OutsetFrame"):
                maximum = max(maximum, size + 2.0)
            elif position in (b"CtrF", "CtrF", "CenteredFrame"):
                maximum = max(maximum, size * 0.5 + 2.0)
    return int(math.ceil(maximum))


def _effect_rgb(effect: Any, default: tuple[int, int, int] = (0, 0, 0)) -> tuple[int, int, int]:
    desc = getattr(effect, "color", None)
    if desc is None or not hasattr(desc, "get"):
        return default
    try:
        r = desc.get(b"Rd  ")
        g = desc.get(b"Grn ")
        b = desc.get(b"Bl  ")
        if r is None or g is None or b is None:
            return default
        return (
            max(0, min(255, int(round(float(r))))),
            max(0, min(255, int(round(float(g))))),
            max(0, min(255, int(round(float(b))))),
        )
    except Exception:
        return default


def _has_outer_shadow_or_glow(layer: Any) -> bool:
    return any(type(e).__name__ in ("DropShadow", "OuterGlow", "Shadow") for e in enabled_effects(layer))


def synthesize_outer_effects(isolated: Any, layer: Any) -> Any:
    """Render enabled DropShadow and OuterGlow cleanly onto a transparent canvas.

    This avoids cropping the flattened PSD (which leaks opaque backgrounds and
    overlapping sibling/upper layers into transparent regions and overlays).
    """
    from PIL import Image, ImageChops, ImageFilter

    base = isolated.convert("RGBA")
    width, height = base.size
    source_alpha = base.getchannel("A")
    effects = [e for e in enabled_effects(layer) if type(e).__name__ in ("DropShadow", "OuterGlow", "Shadow")]
    if not effects:
        return base

    backdrop = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    for effect in effects:
        name = type(effect).__name__
        opacity_pct = float(getattr(effect, "opacity", 75.0) or 0.0)
        opacity = max(0.0, min(1.0, opacity_pct / 100.0))
        if opacity <= 0.0:
            continue
        size = max(0.0, float(getattr(effect, "size", 0.0) or 0.0))
        choke_pct = max(0.0, min(100.0, float(getattr(effect, "choke", 0.0) or 0.0)))
        default_rgb = (255, 255, 255) if name == "OuterGlow" else (0, 0, 0)
        rgb = _effect_rgb(effect, default_rgb)

        mask = source_alpha.copy()
        if name in ("DropShadow", "Shadow"):
            distance = float(getattr(effect, "distance", 0.0) or 0.0)
            angle = math.radians(float(getattr(effect, "angle", 90.0) or 90.0))
            # Photoshop angle points from shadow toward light source; screen Y goes down.
            dx = int(round(-distance * math.cos(angle)))
            dy = int(round(distance * math.sin(angle)))
            if dx != 0 or dy != 0:
                shifted = Image.new("L", (width, height), 0)
                shifted.paste(mask, (dx, dy))
                mask = shifted

        spread_px = int(round((size * (choke_pct / 100.0)) * 0.5))
        if spread_px >= 1:
            kernel = min(31, spread_px * 2 + 1)
            if kernel >= 3:
                mask = mask.filter(ImageFilter.MaxFilter(kernel))

        blur_radius = max(0.0, size * (1.0 - choke_pct / 200.0) * 0.5)
        if blur_radius > 0.1:
            mask = mask.filter(ImageFilter.GaussianBlur(radius=blur_radius))

        if opacity < 0.999:
            mask = mask.point(lambda value: int(round(value * opacity)))

        if name in ("DropShadow", "Shadow") and getattr(effect, "layer_knocks_out", True):
            inv_source = ImageChops.invert(source_alpha)
            mask = ImageChops.multiply(mask, inv_source)

        effect_img = Image.new("RGBA", (width, height), (*rgb, 0))
        effect_img.putalpha(mask)
        backdrop = Image.alpha_composite(backdrop, effect_img)

    return Image.alpha_composite(backdrop, base)


def clamp_bounds(bounds: list[int], canvas_size: tuple[int, int]) -> list[int]:
    width, height = canvas_size
    return [
        max(0, bounds[0]),
        max(0, bounds[1]),
        min(width, bounds[2]),
        min(height, bounds[3]),
    ]


def effect_context_bounds(bounds: list[int], padding: int, canvas_size: tuple[int, int]) -> list[int]:
    return clamp_bounds(
        [bounds[0] - padding, bounds[1] - padding, bounds[2] + padding, bounds[3] + padding],
        canvas_size,
    )


def render_embedded_preview(psd: Any, target_size: tuple[int, int], band_height: int = 4096):
    """Fast low-RAM decoder for Photoshop's embedded merged RGB/RGBA preview.

    Works even on oversized PSB canvases (>30000px per axis) where psd.topil()
    raises ValueError and composite(force=True) takes minutes.
    """
    if not getattr(psd, "has_preview", lambda: False)():
        return None
    raw_mode = getattr(psd, "color_mode", None)
    mode_name = getattr(raw_mode, "name", str(raw_mode)).upper()
    depth = int(getattr(psd, "depth", 8) or 8)
    if mode_name != "RGB" or depth != 8:
        return None
    import io
    import numpy as np
    from PIL import Image

    channels = psd._record.image_data.get_data(psd._record.header)
    if not isinstance(channels, list) or len(channels) < 3:
        return None
    width, height = int(psd.width), int(psd.height)
    out_w, out_h = target_size
    use_alpha = len(channels) >= 4
    ch_count = 4 if use_alpha else 3
    ch_arrs = [np.frombuffer(c, dtype=np.uint8).reshape(height, width) for c in channels[:ch_count]]
    stitched = Image.new("RGBA", (out_w, out_h), (255, 255, 255, 255))
    pil_mode = "RGBA" if use_alpha else "RGB"
    scale_y = out_h / height if height else 1.0
    for y in range(0, height, band_height):
        y1 = min(y + band_height, height)
        stack = np.stack([arr[y:y1] for arr in ch_arrs], axis=-1)
        piece = Image.fromarray(stack, pil_mode).convert("RGBA")
        if out_w != width or out_h != height:
            dst_y0 = int(round(y * scale_y))
            dst_y1 = out_h if y1 >= height else max(dst_y0 + 1, int(round(y1 * scale_y)))
            piece = piece.resize((out_w, dst_y1 - dst_y0), Image.Resampling.LANCZOS)
            stitched.paste(piece, (0, dst_y0))
        else:
            stitched.paste(piece, (0, y))
    # Apply embedded ICC profile -> sRGB on the compact target-sized preview so
    # preview.png color matches layer.composite(apply_icc=True).
    try:
        from PIL import ImageCms
        from psd_tools.constants import Resource

        resources = getattr(psd, "image_resources", None)
        if resources is not None and Resource.ICC_PROFILE in resources:
            icc_bytes = resources.get_data(Resource.ICC_PROFILE)
            if icc_bytes:
                src_prof = ImageCms.ImageCmsProfile(io.BytesIO(icc_bytes))
                dst_prof = ImageCms.createProfile("sRGB")
                rgb = ImageCms.profileToProfile(stitched.convert("RGB"), src_prof, dst_prof, outputMode="RGB")
                rgb = rgb.convert("RGBA")
                rgb.putalpha(stitched.getchannel("A"))
                stitched = rgb
    except Exception:
        pass
    return stitched


def composite_banded(psd: Any, band_height: int = 4096, target_size: tuple[int, int] | None = None):
    """Banded viewport composite fallback for canvases exceeding psd-tools' 30000px limit.

    When target_size is provided, each band is downscaled immediately before
    pasting so oversized 300DPI/PSB canvases do not allocate gigabyte buffers.
    """
    from PIL import Image

    width, height = int(psd.width), int(psd.height)
    out_w, out_h = target_size if target_size else (width, height)
    scale_y = out_h / height if height else 1.0
    stitched = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    y = 0
    while y < height:
        y1 = min(y + band_height, height)
        piece = psd.composite(viewport=(0, y, width, y1), force=True)
        if piece.mode != "RGBA":
            piece = piece.convert("RGBA")
        if target_size and (out_w != width or out_h != height):
            dst_y0 = int(round(y * scale_y))
            dst_y1 = out_h if y1 >= height else max(dst_y0 + 1, int(round(y1 * scale_y)))
            piece = piece.resize((out_w, dst_y1 - dst_y0), Image.Resampling.LANCZOS)
            stitched.paste(piece, (0, dst_y0))
        else:
            stitched.paste(piece, (0, y))
        y = y1
    return stitched


def scale_bounds(bounds: list[int], scale: float) -> list[int]:
    if abs(scale - 1.0) < 1e-6:
        return bounds
    l = int(round(bounds[0] * scale))
    t = int(round(bounds[1] * scale))
    r = max(l + 1, int(round(bounds[2] * scale)))
    b = max(t + 1, int(round(bounds[3] * scale)))
    return [l, t, r, b]


def scale_text_record(record: dict[str, Any], scale: float) -> None:
    if abs(scale - 1.0) < 1e-6:
        return
    for key in ("font_size", "line_height", "first_line_indent", "start_indent", "end_indent", "space_before", "space_after"):
        if record.get(key) is not None:
            record[key] = round(float(record[key]) * scale, 4)
    for collection_key in ("text_styles", "text_runs"):
        for item in record.get(collection_key) or []:
            for key in ("font_size", "line_height"):
                if item.get(key) is not None:
                    item[key] = round(float(item[key]) * scale, 4)


def walk_layers(
    node: Any,
    parent_visible: bool = True,
    path: tuple[str, ...] = (),
) -> Iterable[tuple[Any, bool, tuple[str, ...], list[Any]]]:
    """Yield (layer, visible, path, clipped_children).

    Clipping layers (layer.clipping == True) are associated with their preceding
    base layer because psd-tools already composites them into base.composite().
    Yielding them separately would export unmasked duplicate rectangles on top.
    """
    children = list(node)
    index = 0
    while index < len(children):
        child = children[index]
        current_path = path + (str(getattr(child, "name", "layer")),)
        visible = parent_visible and bool(getattr(child, "visible", True))
        clipped: list[Any] = []
        if not bool(getattr(child, "clipping", False)):
            next_index = index + 1
            while next_index < len(children) and bool(getattr(children[next_index], "clipping", False)):
                clipped.append(children[next_index])
                next_index += 1
            index = next_index
        else:
            index += 1
        yield child, visible, current_path, clipped
        # A group with its own Photoshop effect is an explicit raster boundary;
        # keep it as one effect asset. Ordinary groups remain structural.
        if getattr(child, "kind", None) == "group" and not has_effects(child):
            yield from walk_layers(child, visible, current_path)


def render_layer(
    layer: Any,
    psd: Any,
    canvas_size: tuple[int, int],
    context_image: Any = None,
    allow_render_fallback: bool = False,
):
    composite_error = None
    try:
        bounds = as_bounds(getattr(layer, "bbox", None))
        padding = effect_padding(layer)
        if padding and bounds:
            expanded_bounds = effect_context_bounds(bounds, padding, canvas_size)
            if expanded_bounds[2] > expanded_bounds[0] and expanded_bounds[3] > expanded_bounds[1]:
                isolated = layer.composite(viewport=tuple(expanded_bounds))
                if isolated is not None:
                    isolated = isolated.convert("RGBA")
                    if _has_outer_shadow_or_glow(layer):
                        rendered = synthesize_outer_effects(isolated, layer)
                        return rendered, "composite-effect", composite_error, expanded_bounds
                    return isolated, "composite", composite_error, expanded_bounds
        if bounds:
            image = layer.composite(viewport=tuple(bounds))
        else:
            image = layer.composite()
        if image is not None:
            return image.convert("RGBA"), "composite", composite_error, bounds
    except Exception as exc:
        composite_error = str(exc)
        if has_effects(layer) and not allow_render_fallback:
            raise RuntimeError(f"effect layer composite rendering failed: {composite_error}") from exc
    image = layer.topil()
    if image is None:
        raise RuntimeError("layer renderer returned no image")
    return image.convert("RGBA"), "topil-fallback", composite_error, as_bounds(getattr(layer, "bbox", None))


def inspect_solid_fill(image: Any) -> str | None:
    """Return #rrggbb when an exported layer image is a uniform, fully opaque solid color."""
    try:
        rgba = image.convert("RGBA") if getattr(image, "mode", None) != "RGBA" else image
        extrema = rgba.getextrema()
        if (
            len(extrema) == 4
            and extrema[3] == (255, 255)
            and extrema[0][0] == extrema[0][1]
            and extrema[1][0] == extrema[1][1]
            and extrema[2][0] == extrema[2][1]
        ):
            return f"#{extrema[0][0]:02x}{extrema[1][0]:02x}{extrema[2][0]:02x}"
    except Exception:
        return None
    return None


def detect_placeholder_hint(image: Any, scaled_bounds: list[int], kind: str) -> str | None:
    """Flag large opaque solid-black shapes/bitmaps as likely missing-artwork placeholders."""
    if kind not in ("shape", "pixel", "smartobject"):
        return None
    area = max(0, scaled_bounds[2] - scaled_bounds[0]) * max(0, scaled_bounds[3] - scaled_bounds[1])
    if area < 10000:
        return None
    try:
        import numpy as np

        rgba = image.convert("RGBA") if getattr(image, "mode", None) != "RGBA" else image
        arr = np.asarray(rgba)
        opaque = arr[:, :, 3] > 128
        opaque_count = int(opaque.sum())
        if opaque_count == 0 or (opaque_count / float(arr.shape[0] * arr.shape[1])) < 0.80:
            return None
        rgb_max = arr[:, :, :3].max(axis=2)
        black_ratio = float((rgb_max[opaque] <= 5).mean())
        if black_ratio >= 0.98:
            return "large-solid-black-region"
    except Exception:
        return None
    return None


def extract_smart_object_text(layer: Any, max_items: int = 20) -> list[str]:
    """Best-effort text extraction from embedded PSD/PSB smart objects."""
    if getattr(layer, "kind", None) != "smartobject":
        return []
    try:
        so = getattr(layer, "smart_object", None)
        data = getattr(so, "data", None)
        if not isinstance(data, (bytes, bytearray)):
            return []
        filetype = str(getattr(so, "filetype", "") or "").lower().strip(".")
        if data[:4] != b"8BPS" and filetype not in ("psd", "psb"):
            return []
        from psd_tools import PSDImage

        embedded = PSDImage.open(io.BytesIO(data))
        texts: list[str] = []
        seen: set[str] = set()

        def _walk_embedded(node: Any, parent_visible: bool = True) -> None:
            for child in node:
                visible = parent_visible and bool(getattr(child, "visible", True))
                if not visible:
                    continue
                if getattr(child, "kind", None) == "type":
                    raw = getattr(child, "text", None)
                    if isinstance(raw, str):
                        cleaned = re.sub(r"\s+", " ", raw.replace("\r", " ")).strip()
                        if cleaned and cleaned not in seen:
                            seen.add(cleaned)
                            texts.append(cleaned[:120])
                            if len(texts) >= max_items:
                                return
                elif getattr(child, "kind", None) == "group":
                    _walk_embedded(child, visible)
                    if len(texts) >= max_items:
                        return

        _walk_embedded(embedded)
        return texts
    except Exception:
        return []


def save_layer_asset(image: Any, assets_dir: Path, name: str, order: int, asset_format: str) -> tuple[str, str]:
    """Save a rendered RGBA image in png/webp/auto format and return (relative_asset, format)."""
    chosen = asset_format
    if chosen == "auto":
        w, h = image.size
        alpha_min = image.getchannel("A").getextrema()[0] if image.mode == "RGBA" else 255
        chosen = "webp" if (w >= 256 and h >= 256 and alpha_min == 255) else "png"

    if chosen == "webp":
        filename = safe_filename(name, order, ext="webp")
        target = assets_dir / filename
        alpha_min = image.getchannel("A").getextrema()[0] if image.mode == "RGBA" else 255
        if alpha_min == 255:
            image.convert("RGB").save(target, "WEBP", quality=90, method=4)
        else:
            image.save(target, "WEBP", lossless=True, method=4)
        return f"assets/{filename}", "webp"

    filename = safe_filename(name, order, ext="png")
    target = assets_dir / filename
    image.save(target, "PNG", optimize=True)
    return f"assets/{filename}", "png"


def write_h5(
    output: Path,
    width: int,
    height: int,
    layers: list[dict[str, Any]],
    text_mode: str,
    html_name: str,
    platform: str = "universal",
) -> None:
    html_layers = [render_standalone_layer_html(layer, index, text_mode) for index, layer in enumerate(layers)]
    semantic_note = "" if text_mode == "raster" else " Eligible text layers use semantic HTML; effect/warped/rotated text stays rasterized."
    manual_script = f"    <script>{MANUAL_LINE_BREAK_JS}</script>\n" if text_mode == "semantic" else ""
    html = f'''<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
    <link rel="icon" href="data:," />
    <title>PSD to H5 Preview</title>
    <link rel="stylesheet" href="./styles.css" />
  </head>
  <body>
    <main class="psd-preview" aria-label="PSD H5 preview">
      <div class="psd-stage">
{chr(10).join(html_layers)}
      </div>
    </main>
{manual_script}    <!-- Generated from real visible PSD leaf layers.{semantic_note} -->
  </body>
</html>
'''
    css = build_stage_css(
        width=width,
        height=height,
        max_stage_width=width,
        min_viewport_width=1024 if platform == "pc" else 320,
        center=True,
        platform=platform,
        prefix="psd",
    )
    (output / html_name).write_text(html, encoding="utf-8")
    (output / "styles.css").write_text(css, encoding="utf-8")


def main() -> None:
    args = parse_args()
    source = args.source.expanduser().resolve()
    output = args.output.expanduser().resolve()
    if not source.is_file():
        fail(f"source does not exist: {source}")
    if output.exists() and not args.force and any(output.iterdir()):
        fail(f"output is not empty: {output}; choose a new directory or pass --force")
    output.mkdir(parents=True, exist_ok=True)
    assets_dir = output / "assets"
    assets_dir.mkdir(exist_ok=True)

    PSDImage = load_dependencies(require_composite=not args.allow_render_fallback)
    try:
        psd = PSDImage.open(source)
    except Exception as exc:
        fail(f"could not open PSD: {exc}")

    orig_width, orig_height = map(int, psd.size)
    if args.target_width < 0:
        fail("--target-width must be non-negative")
    if args.asset_dpr <= 0:
        fail("--asset-dpr must be positive")
    if args.target_width and args.target_width < orig_width:
        coord_scale = args.target_width / float(orig_width)
        width = args.target_width
        height = max(1, int(round(orig_height * coord_scale)))
        pixel_scale = min(1.0, coord_scale * float(args.asset_dpr))
    else:
        coord_scale = 1.0
        width, height = orig_width, orig_height
        pixel_scale = 1.0

    raw_color_mode = getattr(psd, "color_mode", "RGB")
    color_mode = getattr(raw_color_mode, "name", str(raw_color_mode))
    depth = int(getattr(psd, "depth", 8) or 8)
    warnings: list[str] = []
    if "RGB" not in color_mode.upper() and "GRAY" not in color_mode.upper():
        warnings.append(f"PSD color mode is {color_mode}; browser sRGB colors may differ from Photoshop.")

    group_effects = [
        {"name": str(getattr(layer, "name", "layer")), "path": list(path), "effects": [type(effect).__name__ for effect in enabled_effects(layer)]}
        for layer, visible, path, _ in walk_layers(psd)
        if visible and getattr(layer, "kind", None) == "group" and has_effects(layer)
    ]
    errors: list[dict[str, Any]] = []
    layers: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    order = 0
    for layer, visible, path, clipped_children in walk_layers(psd):
        kind = str(getattr(layer, "kind", "unknown"))
        if kind == "group" and not has_effects(layer):
            if visible:
                group_bounds = as_bounds(getattr(layer, "bbox", None))
                if group_bounds is not None:
                    groups.append({
                        "name": str(getattr(layer, "name", "group")),
                        "path": list(path),
                        "bounds": scale_bounds(group_bounds, coord_scale),
                    })
            continue
        if not visible and not args.include_hidden:
            continue
        bounds = as_bounds(getattr(layer, "bbox", None))
        if bounds is None:
            errors.append({"name": getattr(layer, "name", "layer"), "reason": "invalid bounds"})
            continue
        name = str(getattr(layer, "name", "layer"))
        record: dict[str, Any] = {
            "index": order,
            "name": name,
            "path": list(path),
            "kind": kind,
            "visible": visible,
            "bounds": bounds,
            "opacity": int(getattr(layer, "opacity", 255) or 255),
            "rendered_opacity": True,
            "asset_scope": "group-effect" if kind == "group" else "leaf",
        }
        if kind == "group":
            record["flatten_reason"] = "group-level-effect"
        if clipped_children:
            record["clipped_layers"] = [
                {
                    "name": str(getattr(child, "name", "layer")),
                    "kind": str(getattr(child, "kind", "unknown")),
                    "visible": bool(getattr(child, "visible", True)),
                    **({"text": layer_text(child)} if layer_text(child) is not None else {}),
                }
                for child in clipped_children
            ]
        try:
            record["blend_mode"] = str(getattr(layer, "blend_mode", "normal"))
        except Exception:
            record["blend_mode"] = "normal"
        record["clipping"] = bool(getattr(layer, "clipping", False))
        record["has_mask"] = getattr(layer, "mask", None) is not None
        record["has_vector_mask"] = getattr(layer, "vector_mask", None) is not None
        record["effects"] = [type(effect).__name__ for effect in enabled_effects(layer)]
        record["effect_padding"] = effect_padding(layer)
        text = layer_text(layer)
        if text is not None:
            record["text"] = text
            record.update(text_layout(layer, text))
            styles = text_styles(layer)
            if styles:
                record["text_styles"] = styles
                record["font_family"] = styles[0].get("font_family", "")
                record["font_size"] = styles[0].get("font_size")
                record["font_weight"] = styles[0].get("font_weight", 400)
                record["font_style"] = styles[0].get("font_style", "normal")
                record["letter_spacing"] = styles[0].get("letter_spacing", 0)
                record["text_color"] = styles[0].get("color")
                if styles[0].get("line_height") is not None:
                    record["line_height"] = styles[0]["line_height"]
                    record["line_height_source"] = styles[0].get("line_height_source", record.get("line_height_source"))
            runs = text_runs(layer, text)
            if len(runs) > 1:
                record["text_runs"] = runs
            eligible, reason = semantic_eligibility(record)
            record["semantic_eligible"] = eligible
            if reason:
                record["semantic_ineligible_reason"] = reason
        try:
            image, render_mode, render_warning, rendered_bounds = render_layer(
                layer,
                psd,
                (orig_width, orig_height),
                allow_render_fallback=args.allow_render_fallback,
            )
            final_src_bounds = rendered_bounds or bounds
            record["bounds"] = scale_bounds(final_src_bounds, coord_scale)
            record["render_mode"] = render_mode
            record["rendered_opacity"] = render_mode in ("composite", "composite-context", "composite-effect")
            if render_warning:
                record["render_warning"] = render_warning
            if render_mode == "topil-fallback" and has_effects(layer):
                record["effect_fallback"] = True
            if text is not None:
                record["psd_line_count"] = count_rendered_lines(image, record.get("font_size") or 16.0)
                scale_text_record(record, coord_scale)
            else:
                solid_hex = inspect_solid_fill(image)
                canvas_area = max(1, width * height)
                layer_area = max(0, record["bounds"][2] - record["bounds"][0]) * max(0, record["bounds"][3] - record["bounds"][1])
                if (
                    solid_hex
                    and not record["effects"]
                    and map_blend_mode(record.get("blend_mode")) is None
                    and (layer_area >= canvas_area * 0.25 or layer_area >= 200000)
                ):
                    record["solid_color"] = solid_hex
                    record["css_background_eligible"] = True
                placeholder_hint = detect_placeholder_hint(image, record["bounds"], kind)
                if placeholder_hint:
                    record["placeholder_hint"] = placeholder_hint
                    warnings.append(
                        f"layer {name!r} ({kind}) looks like a placeholder ({placeholder_hint}); "
                        "verify whether artwork is missing in source PSD"
                    )
                if kind == "smartobject":
                    embedded = extract_smart_object_text(layer)
                    if embedded:
                        record["embedded_text"] = embedded
                        warnings.append(
                            f"smartobject layer {name!r} contains embedded text {embedded[:3]!r}; "
                            "consider semantic rebuild if interactive/editable"
                        )
            if pixel_scale < 0.999:
                from PIL import Image

                dst_w = max(1, int(round(image.size[0] * pixel_scale)))
                dst_h = max(1, int(round(image.size[1] * pixel_scale)))
                image = image.resize((dst_w, dst_h), Image.Resampling.LANCZOS)
            asset_rel, saved_format = save_layer_asset(image, assets_dir, name, order, args.asset_format)
            record["asset"] = asset_rel
            record["asset_format"] = saved_format
        except Exception as exc:
            record.pop("asset", None)
            errors.append({"name": name, "kind": kind, "bounds": bounds, "reason": str(exc), "fatal": has_effects(layer) and not args.allow_render_fallback})
            continue
        layers.append(record)
        order += 1

    try:
        preview_image = render_embedded_preview(psd, (width, height))
        if preview_image is None:
            if orig_height > 24000 or orig_width > 24000:
                preview_image = composite_banded(psd, target_size=(width, height))
            else:
                preview_image = psd.composite().convert("RGBA")
                if coord_scale < 0.999:
                    from PIL import Image

                    preview_image = preview_image.resize((width, height), Image.Resampling.LANCZOS)
        preview_image.save(output / "preview.png", "PNG", optimize=True)
    except Exception as exc:
        try:
            composite_banded(psd, target_size=(width, height)).save(output / "preview.png", "PNG", optimize=True)
        except Exception:
            errors.append({"name": "__composite__", "reason": str(exc)})

    manifest = {
        "source": str(source),
        "canvas": {"width": width, "height": height, "color_mode": color_mode, "depth": depth},
        "source_canvas": {"width": orig_width, "height": orig_height},
        "coordinate_scale": round(coord_scale, 6),
        "asset_dpr": float(args.asset_dpr),
        "layer_count": len(layers),
        "group_count": len(groups),
        "text_layer_count": sum(1 for layer in layers if "text" in layer),
        "text_mode": args.text_mode,
        "asset_format": args.asset_format,
        "asset_policy": "visible-leaf-plus-group-effect-boundaries",
        "composite_dependencies": not args.allow_render_fallback,
        "effect_layer_count": sum(1 for layer in layers if layer.get("effects")),
        "effect_fallback_count": sum(1 for layer in layers if layer.get("effect_fallback")),
        "group_effect_count": len(group_effects),
        "group_effects": group_effects,
        "groups": groups,
        "layers": layers,
        "warnings": warnings,
        "errors": errors,
    }
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    write_h5(output, width, height, layers, args.text_mode, html_filename(source.stem), platform=args.platform)
    print(json.dumps({
        "canvas": [width, height],
        "exported_layers": len(layers),
        "text_layers": manifest["text_layer_count"],
        "errors": len(errors),
        "warnings": len(warnings),
        "effect_fallbacks": manifest["effect_fallback_count"],
        "output": str(output),
    }, ensure_ascii=False))
    if any(error.get("fatal") for error in errors):
        raise SystemExit(3)


if __name__ == "__main__":
    main()
