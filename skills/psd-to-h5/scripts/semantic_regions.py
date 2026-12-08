#!/usr/bin/env python3
"""Low-token visual helpers for psd-to-h5: SoM preview annotation, snap-to-edges, and clean-plate."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any


INTERACTION_TOKENS = (
    "搜索", "输入", "按钮", "btn", "button", "tab", "nav", "提交", "确认",
    "登录", "注册", "购买", "下单", "返回", "关闭", "close", "back", "search",
    "input", "更多", "详情", "客服", "购物车", "首页", "我的", "分类", "专区",
    "礼包", "签到", "菜单", "|button", "|link", "|input",
)


def parse_box(raw: str) -> list[int]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if len(parts) != 4:
        raise ValueError(f"expected 4 comma-separated numbers, got: {raw!r}")
    coords = [int(round(float(p))) for p in parts]
    if coords[2] <= coords[0] or coords[3] <= coords[1]:
        raise ValueError(f"invalid box bounds (right<=left or bottom<=top): {coords}")
    return coords


def _is_notable_layer(layer: dict[str, Any]) -> str | None:
    if layer.get("placeholder_hint"):
        return f"placeholder:{layer['placeholder_hint']}"
    if layer.get("embedded_text"):
        return "embedded_text"
    kind = str(layer.get("kind", ""))
    name = str(layer.get("name", ""))
    lower = name.lower()
    if any(tok in lower for tok in INTERACTION_TOKENS):
        return "interactive-keyword"
    if kind == "smartobject":
        return "smartobject"
    return None


def cmd_annotate(args: argparse.Namespace) -> int:
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        print("[psd-to-h5] error: Pillow is required", file=sys.stderr)
        return 2

    manifest = json.loads(args.manifest.expanduser().resolve().read_text(encoding="utf-8"))
    preview = Image.open(args.preview.expanduser().resolve()).convert("RGBA")
    canvas = manifest.get("canvas") or {}
    cw = float(canvas.get("width") or preview.size[0])
    ch = float(canvas.get("height") or preview.size[1])

    out_w = preview.size[0]
    out_h = preview.size[1]
    if args.max_width > 0 and out_w > args.max_width:
        scale = args.max_width / float(out_w)
        out_w = args.max_width
        out_h = max(1, int(round(out_h * scale)))
        preview = preview.resize((out_w, out_h), Image.Resampling.LANCZOS)

    sx = out_w / cw if cw else 1.0
    sy = out_h / ch if ch else 1.0

    overlay = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    step = max(20, int(args.grid_step))
    for x in range(step, int(cw), step):
        px = int(round(x * sx))
        draw.line([(px, 0), (px, out_h)], fill=(0, 140, 255, 45), width=1)
        draw.rectangle([(px + 1, 2), (px + 34, 15)], fill=(0, 90, 180, 150))
        draw.text((px + 3, 3), str(x), fill=(255, 255, 255, 230))
    for y in range(step, int(ch), step):
        py = int(round(y * sy))
        draw.line([(0, py), (out_w, py)], fill=(0, 140, 255, 45), width=1)
        draw.rectangle([(2, py + 1), (40, py + 14)], fill=(0, 90, 180, 150))
        draw.text((4, py + 2), str(y), fill=(255, 255, 255, 230))

    candidates: list[dict[str, Any]] = []
    for layer in manifest.get("layers") or []:
        bounds = layer.get("bounds")
        if not isinstance(bounds, list) or len(bounds) != 4:
            continue
        reason = _is_notable_layer(layer)
        if not reason:
            continue
        area = max(0, bounds[2] - bounds[0]) * max(0, bounds[3] - bounds[1])
        if area < 100 or area >= cw * ch * 0.9:
            continue
        candidates.append({
            "som_id": len(candidates) + 1,
            "index": layer.get("index"),
            "name": layer.get("name"),
            "path": layer.get("path"),
            "kind": layer.get("kind"),
            "bounds": bounds,
            "reason": reason,
            "embedded_text": layer.get("embedded_text"),
            "placeholder_hint": layer.get("placeholder_hint"),
            "asset": layer.get("asset"),
        })
        if len(candidates) >= args.max_boxes:
            break

    for item in candidates:
        b = item["bounds"]
        x0 = max(0, int(round(b[0] * sx)))
        y0 = max(0, int(round(b[1] * sy)))
        x1 = min(out_w - 1, max(x0 + 1, int(round(b[2] * sx))))
        y1 = min(out_h - 1, max(y0 + 1, int(round(b[3] * sy))))
        color = (220, 38, 38, 220) if item["reason"].startswith("placeholder:") else (234, 88, 12, 220)
        draw.rectangle([(x0, y0), (x1, y1)], outline=color, width=2)
        tag = f"#{item['som_id']}"
        tw = max(22, len(tag) * 7 + 8)
        ty0 = max(0, y0 - 15) if y0 >= 15 else y0
        draw.rectangle([(x0, ty0), (min(out_w - 1, x0 + tw), ty0 + 14)], fill=color)
        draw.text((x0 + 3, ty0 + 2), tag, fill=(255, 255, 255, 255))

    combined = Image.alpha_composite(preview, overlay).convert("RGB")
    out_path = args.out.expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    combined.save(out_path, "PNG", optimize=True)

    summary = {
        "annotated_image": str(out_path),
        "canvas": {"width": int(cw), "height": int(ch)},
        "candidate_count": len(candidates),
        "candidates": candidates,
    }
    if args.out_json is not None:
        json_path = args.out_json.expanduser().resolve()
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _largest_component_bbox(mask) -> tuple[int, int, int, int] | None:
    import numpy as np

    if not mask.any():
        return None
    try:
        from scipy import ndimage

        labeled, count = ndimage.label(mask)
        if count <= 0:
            return None
        sizes = np.bincount(labeled.ravel())
        sizes[0] = 0
        best = int(sizes.argmax())
        ys, xs = np.where(labeled == best)
    except Exception:
        ys, xs = np.where(mask)
    if len(xs) == 0 or len(ys) == 0:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _estimate_radius(fg_mask, lx0: int, ly0: int, lx1: int, ly1: int) -> int:
    h = ly1 - ly0
    w = lx1 - lx0
    if h < 6 or w < 6:
        return 0
    top_row = fg_mask[ly0, lx0:lx1]
    left_inset = 0
    for val in top_row:
        if val:
            break
        left_inset += 1
    right_inset = 0
    for val in top_row[::-1]:
        if val:
            break
        right_inset += 1
    inset = max(0, min(left_inset, right_inset, h // 2))
    return int(inset)


def cmd_snap(args: argparse.Namespace) -> int:
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        print("[psd-to-h5] error: Pillow and numpy are required", file=sys.stderr)
        return 2

    img = Image.open(args.image.expanduser().resolve()).convert("RGB")
    iw, ih = img.size
    cw = float(args.canvas_width or iw)
    ch = float(args.canvas_height or ih)
    sx = iw / cw if cw else 1.0
    sy = ih / ch if ch else 1.0

    coarse = parse_box(args.coarse)
    pad = max(4, int(args.margin))
    cx0 = max(0, int(round((coarse[0] - pad) * sx)))
    cy0 = max(0, int(round((coarse[1] - pad) * sy)))
    cx1 = min(iw, int(round((coarse[2] + pad) * sx)))
    cy1 = min(ih, int(round((coarse[3] + pad) * sy)))
    if cx1 <= cx0 + 4 or cy1 <= cy0 + 4:
        print("[psd-to-h5] error: coarse region too small after clipping", file=sys.stderr)
        return 2

    patch = np.asarray(img.crop((cx0, cy0, cx1, cy1)), dtype=np.float32)
    ph, pw = patch.shape[:2]

    border = max(1, min(4, ph // 8, pw // 8))
    perimeter = np.concatenate([
        patch[:border, :, :].reshape(-1, 3),
        patch[-border:, :, :].reshape(-1, 3),
        patch[:, :border, :].reshape(-1, 3),
        patch[:, -border:, :].reshape(-1, 3),
    ], axis=0)
    bg_rgb = np.median(perimeter, axis=0)

    iy0, iy1 = max(0, int(ph * 0.30)), min(ph, int(ph * 0.70))
    ix0, ix1 = max(0, int(pw * 0.30)), min(pw, int(pw * 0.70))
    center_pixels = patch[iy0:iy1, ix0:ix1].reshape(-1, 3)
    if len(center_pixels) == 0:
        center_pixels = patch.reshape(-1, 3)
    fg_rgb = np.median(center_pixels, axis=0)

    dist_bg = np.linalg.norm(patch - bg_rgb, axis=2)
    if float(np.linalg.norm(fg_rgb - bg_rgb)) < 16.0:
        # Fallback: pick the median color of pixels most distinct from background.
        far = patch[dist_bg > 20.0]
        if len(far) > 0:
            fg_rgb = np.median(far, axis=0)

    dist_fg = np.linalg.norm(patch - fg_rgb, axis=2)
    fg_mask = (dist_bg > 18.0) & (dist_fg <= dist_bg * 1.15)
    bbox = _largest_component_bbox(fg_mask)
    if bbox is None:
        snapped_px = [
            max(0, int(round(coarse[0] * sx))),
            max(0, int(round(coarse[1] * sy))),
            min(iw, int(round(coarse[2] * sx))),
            min(ih, int(round(coarse[3] * sy))),
        ]
        confidence = 0.0
        radius_px = 0
    else:
        lx0, ly0, lx1, ly1 = bbox
        snapped_px = [cx0 + lx0, cy0 + ly0, cx0 + lx1, cy0 + ly1]
        comp_area = float((lx1 - lx0) * (ly1 - ly0))
        fill_ratio = float(fg_mask[ly0:ly1, lx0:lx1].mean()) if comp_area > 0 else 0.0
        confidence = round(min(1.0, fill_ratio), 3)
        radius_px = _estimate_radius(fg_mask, lx0, ly0, lx1, ly1)

    snapped = [
        int(round(snapped_px[0] / sx)),
        int(round(snapped_px[1] / sy)),
        max(int(round(snapped_px[0] / sx)) + 1, int(round(snapped_px[2] / sx))),
        max(int(round(snapped_px[1] / sy)) + 1, int(round(snapped_px[3] / sy))),
    ]
    radius_canvas = int(round(radius_px / ((sx + sy) * 0.5)))
    sw = snapped[2] - snapped[0]
    sh = snapped[3] - snapped[1]
    pad_x = min(max(3, int(round(radius_canvas * 0.45))), max(1, (sw - 2) // 4))
    pad_y = min(max(2, int(round(sh * 0.12))), max(1, (sh - 2) // 4))
    inner_safe = [
        snapped[0] + pad_x,
        snapped[1] + pad_y,
        max(snapped[0] + pad_x + 1, snapped[2] - pad_x),
        max(snapped[1] + pad_y + 1, snapped[3] - pad_y),
    ]

    def _hex(rgb_arr) -> str:
        vals = [max(0, min(255, int(round(float(v))))) for v in rgb_arr]
        return f"#{vals[0]:02x}{vals[1]:02x}{vals[2]:02x}"

    result = {
        "coarse_bounds": coarse,
        "snapped_bounds": snapped,
        "inner_safe_bounds": inner_safe,
        "fill_color": _hex(fg_rgb),
        "bg_color": _hex(bg_rgb),
        "border_radius": radius_canvas,
        "confidence": confidence,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _parse_hex_rgb(value: str) -> tuple[int, int, int]:
    cleaned = value.strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", cleaned):
        raise ValueError(f"expected #rrggbb hex color, got: {value!r}")
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def cmd_clean_plate(args: argparse.Namespace) -> int:
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        print("[psd-to-h5] error: Pillow and numpy are required", file=sys.stderr)
        return 2

    src_path = args.image.expanduser().resolve()
    out_path = args.out.expanduser().resolve()
    if args.backup and src_path == out_path:
        backup_path = src_path.with_name(f"{src_path.stem}.orig{src_path.suffix}")
        if not backup_path.exists():
            shutil.copy2(src_path, backup_path)

    img = Image.open(src_path).convert("RGBA")
    iw, ih = img.size
    box = parse_box(args.box)

    if args.layer_bounds:
        lb = parse_box(args.layer_bounds)
        lw = float(lb[2] - lb[0])
        lh = float(lb[3] - lb[1])
        px0 = max(0, int(round((box[0] - lb[0]) * iw / lw)))
        py0 = max(0, int(round((box[1] - lb[1]) * ih / lh)))
        px1 = min(iw, int(round((box[2] - lb[0]) * iw / lw)))
        py1 = min(ih, int(round((box[3] - lb[1]) * ih / lh)))
    elif args.canvas_width and args.canvas_height:
        sx = iw / float(args.canvas_width)
        sy = ih / float(args.canvas_height)
        px0 = max(0, int(round(box[0] * sx)))
        py0 = max(0, int(round(box[1] * sy)))
        px1 = min(iw, int(round(box[2] * sx)))
        py1 = min(ih, int(round(box[3] * sy)))
    else:
        px0 = max(0, box[0])
        py0 = max(0, box[1])
        px1 = min(iw, box[2])
        py1 = min(ih, box[3])

    if px1 <= px0 or py1 <= py0:
        print("[psd-to-h5] error: mapped pixel box is empty", file=sys.stderr)
        return 2

    arr = np.array(img, dtype=np.uint8)
    used_fill: str | None = None

    if args.mode == "interp":
        top_y0 = max(0, py0 - 2)
        bot_y1 = min(ih, py1 + 2)
        top_strip = arr[top_y0:py0, px0:px1, :3].astype(np.float32)
        bot_strip = arr[py1:bot_y1, px0:px1, :3].astype(np.float32)
        if len(top_strip) == 0:
            top_strip = arr[py0 : py0 + 1, px0:px1, :3].astype(np.float32)
        if len(bot_strip) == 0:
            bot_strip = arr[py1 - 1 : py1, px0:px1, :3].astype(np.float32)
        top_row = np.median(top_strip, axis=0)
        bot_row = np.median(bot_strip, axis=0)
        rows = py1 - py0
        weights = np.linspace(0.0, 1.0, rows, dtype=np.float32)[:, None, None]
        grad = (1.0 - weights) * top_row[None, :, :] + weights * bot_row[None, :, :]
        arr[py0:py1, px0:px1, :3] = np.clip(np.round(grad), 0, 255).astype(np.uint8)
        used_fill = "vertical-interp"
    else:
        if args.fill and args.fill.lower() != "auto":
            rgb = _parse_hex_rgb(args.fill)
        else:
            # Sample 2px inside/perimeter edge of the clean-plate box to preserve true interior background.
            ring = np.concatenate([
                arr[py0 : min(py1, py0 + 2), px0:px1, :3].reshape(-1, 3),
                arr[max(py0, py1 - 2) : py1, px0:px1, :3].reshape(-1, 3),
                arr[py0:py1, px0 : min(px1, px0 + 2), :3].reshape(-1, 3),
                arr[py0:py1, max(px0, px1 - 2) : px1, :3].reshape(-1, 3),
            ], axis=0)
            med = np.median(ring, axis=0)
            rgb = tuple(max(0, min(255, int(round(float(v))))) for v in med)
        arr[py0:py1, px0:px1, 0] = rgb[0]
        arr[py0:py1, px0:px1, 1] = rgb[1]
        arr[py0:py1, px0:px1, 2] = rgb[2]
        used_fill = f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"

    out_img = Image.fromarray(arr, "RGBA")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ext = out_path.suffix.lower()
    if ext == ".webp":
        alpha_min = out_img.getchannel("A").getextrema()[0]
        if alpha_min == 255:
            out_img.convert("RGB").save(out_path, "WEBP", quality=92, method=4)
        else:
            out_img.save(out_path, "WEBP", lossless=True, method=4)
    else:
        out_img.save(out_path, "PNG", optimize=True)

    print(json.dumps({
        "output": str(out_path),
        "pixel_box": [px0, py0, px1, py1],
        "mode": args.mode,
        "fill": used_fill,
    }, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_ann = sub.add_parser("annotate", help="Generate Set-of-Mark annotated preview with grid & candidates")
    p_ann.add_argument("manifest", type=Path)
    p_ann.add_argument("preview", type=Path)
    p_ann.add_argument("--out", type=Path, required=True)
    p_ann.add_argument("--out-json", type=Path, default=None)
    p_ann.add_argument("--max-width", type=int, default=750)
    p_ann.add_argument("--grid-step", type=int, default=100)
    p_ann.add_argument("--max-boxes", type=int, default=40)

    p_snap = sub.add_parser("snap", help="Snap a coarse box onto exact pixel widget bounds")
    p_snap.add_argument("image", type=Path)
    p_snap.add_argument("--coarse", required=True, help="x0,y0,x1,y1")
    p_snap.add_argument("--canvas-width", type=int, default=0)
    p_snap.add_argument("--canvas-height", type=int, default=0)
    p_snap.add_argument("--margin", type=int, default=12)

    p_cp = sub.add_parser("clean-plate", help="Erase baked text inside box while preserving outer frame")
    p_cp.add_argument("image", type=Path)
    p_cp.add_argument("--box", required=True, help="x0,y0,x1,y1")
    p_cp.add_argument("--out", type=Path, required=True)
    p_cp.add_argument("--layer-bounds", default="", help="Optional layer canvas bounds lx0,ly0,lx1,ly1")
    p_cp.add_argument("--canvas-width", type=int, default=0)
    p_cp.add_argument("--canvas-height", type=int, default=0)
    p_cp.add_argument("--fill", default="auto", help="auto or #rrggbb (solid mode)")
    p_cp.add_argument("--mode", choices=("solid", "interp"), default="solid")
    p_cp.add_argument("--backup", action="store_true", help="Copy original to *.orig.* before overwriting")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.command == "annotate":
        return cmd_annotate(args)
    if args.command == "snap":
        return cmd_snap(args)
    if args.command == "clean-plate":
        return cmd_clean_plate(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
