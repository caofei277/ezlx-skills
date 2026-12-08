#!/usr/bin/env python3
"""Compare a browser H5 screenshot against preview.png with SSIM, diff heatmap, and layer attribution."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path, help="Path to PSD preview.png")
    parser.add_argument("screenshot", type=Path, help="Path to browser screenshot PNG/WEBP/JPG")
    parser.add_argument("--manifest", type=Path, default=None, help="Optional manifest.json for per-layer diff attribution")
    parser.add_argument("--out-dir", type=Path, default=None, help="Directory to write diff heatmap and side-by-side images")
    parser.add_argument("--threshold", type=float, default=0.95, help="Minimum SSIM score to pass (default: 0.95)")
    parser.add_argument("--pixel-delta", type=int, default=18, help="Per-channel RGB diff threshold (0-255, default: 18)")
    parser.add_argument("--top-layers", type=int, default=10, help="Maximum mismatched layers to report (default: 10)")
    parser.add_argument("--no-fail", action="store_true", help="Always exit 0 even when SSIM is below threshold")
    return parser.parse_args()


def load_rgb(path: Path):
    from PIL import Image

    img = Image.open(path)
    if img.mode == "RGBA":
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        bg.alpha_composite(img)
        return bg.convert("RGB")
    return img.convert("RGB")


def compute_ssim(ref_arr, shot_arr) -> float | None:
    try:
        from skimage.metrics import structural_similarity as ssim
    except ImportError:
        return None
    h, w = ref_arr.shape[:2]
    win_size = min(7, h, w)
    if win_size % 2 == 0:
        win_size -= 1
    if win_size < 3:
        return None
    return float(ssim(ref_arr, shot_arr, channel_axis=-1, data_range=255, win_size=win_size))


def attribute_layers(manifest_path: Path, max_diff, pixel_delta: int, top_n: int) -> list[dict[str, Any]]:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    h, w = max_diff.shape[:2]
    canvas = data.get("canvas") or {}
    cw = float(canvas.get("width") or w)
    ch = float(canvas.get("height") or h)
    sx = w / cw if cw else 1.0
    sy = h / ch if ch else 1.0

    results: list[dict[str, Any]] = []
    for layer in data.get("layers") or []:
        bounds = layer.get("bounds")
        if not isinstance(bounds, list) or len(bounds) != 4:
            continue
        x0 = max(0, min(w, int(round(bounds[0] * sx))))
        y0 = max(0, min(h, int(round(bounds[1] * sy))))
        x1 = max(0, min(w, int(round(bounds[2] * sx))))
        y1 = max(0, min(h, int(round(bounds[3] * sy))))
        if x1 <= x0 or y1 <= y0:
            continue
        region = max_diff[y0:y1, x0:x1]
        changed_ratio = float((region > pixel_delta).mean())
        mean_diff = float(region.mean())
        if changed_ratio > 0.005 or mean_diff > 4.0:
            results.append({
                "index": layer.get("index"),
                "name": layer.get("name"),
                "kind": layer.get("kind"),
                "bounds": bounds,
                "changed_ratio": round(changed_ratio, 4),
                "mean_diff": round(mean_diff, 2),
                "has_text": bool(layer.get("text")),
                "effects": layer.get("effects") or [],
                "render_mode": layer.get("render_mode"),
            })
    results.sort(key=lambda item: (item["changed_ratio"], item["mean_diff"]), reverse=True)
    return results[:top_n]


def write_visual_artifacts(ref_img, shot_img, max_diff, pixel_delta: int, out_dir: Path, stem: str) -> dict[str, str]:
    import numpy as np
    from PIL import Image

    out_dir.mkdir(parents=True, exist_ok=True)
    ref_arr = np.asarray(ref_img, dtype=np.float32)
    heatmap = ref_arr * 0.35
    mask = max_diff > pixel_delta
    intensity = np.clip((max_diff - pixel_delta) / max(1.0, 255.0 - pixel_delta), 0.25, 1.0)
    heatmap[mask, 0] = np.clip(heatmap[mask, 0] + 255.0 * intensity[mask], 0, 255)
    heatmap[mask, 1] = heatmap[mask, 1] * 0.35
    heatmap[mask, 2] = heatmap[mask, 2] * 0.35
    diff_img = Image.fromarray(heatmap.astype(np.uint8), "RGB")

    diff_path = out_dir / f"{stem}-diff.png"
    diff_img.save(diff_path, "PNG", optimize=True)

    w, h = ref_img.size
    compare = Image.new("RGB", (w * 3, h), (255, 255, 255))
    compare.paste(ref_img, (0, 0))
    compare.paste(shot_img, (w, 0))
    compare.paste(diff_img, (w * 2, 0))
    compare_path = out_dir / f"{stem}-compare.png"
    compare.save(compare_path, "PNG", optimize=True)
    return {"diff_heatmap": str(diff_path), "side_by_side": str(compare_path)}


def main() -> int:
    args = parse_args()
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        print("[psd-to-h5] error: missing dependencies; run: python3 -m pip install Pillow numpy", file=sys.stderr)
        return 2

    ref_path = args.reference.expanduser().resolve()
    shot_path = args.screenshot.expanduser().resolve()
    if not ref_path.is_file():
        print(f"[psd-to-h5] error: reference image not found: {ref_path}", file=sys.stderr)
        return 2
    if not shot_path.is_file():
        print(f"[psd-to-h5] error: screenshot image not found: {shot_path}", file=sys.stderr)
        return 2

    ref_img = load_rgb(ref_path)
    shot_img = load_rgb(shot_path)
    ref_size = list(ref_img.size)
    shot_size = list(shot_img.size)
    resized = False
    warnings: list[str] = []

    if shot_img.size != ref_img.size:
        ref_ratio = ref_img.size[0] / max(1, ref_img.size[1])
        shot_ratio = shot_img.size[0] / max(1, shot_img.size[1])
        if abs(ref_ratio - shot_ratio) / max(ref_ratio, 1e-6) > 0.02:
            warnings.append(
                f"aspect ratio mismatch: reference {ref_size[0]}x{ref_size[1]} vs screenshot {shot_size[0]}x{shot_size[1]}"
            )
        shot_img = shot_img.resize(ref_img.size, Image.Resampling.LANCZOS)
        resized = True

    ref_arr = np.asarray(ref_img, dtype=np.int16)
    shot_arr = np.asarray(shot_img, dtype=np.int16)
    abs_diff = np.abs(ref_arr - shot_arr)
    max_diff = abs_diff.max(axis=2)
    mae = float(abs_diff.mean())
    changed_ratio = float((max_diff > args.pixel_delta).mean())
    ssim_score = compute_ssim(ref_arr.astype(np.uint8), shot_arr.astype(np.uint8))

    report: dict[str, Any] = {
        "reference": str(ref_path),
        "screenshot": str(shot_path),
        "reference_size": ref_size,
        "screenshot_size": shot_size,
        "resized_to_reference": resized,
        "ssim": round(ssim_score, 5) if ssim_score is not None else None,
        "mae": round(mae, 3),
        "changed_pixel_ratio": round(changed_ratio, 5),
        "pixel_delta": args.pixel_delta,
        "threshold": args.threshold,
        "passed": (ssim_score >= args.threshold) if ssim_score is not None else (changed_ratio <= 0.05),
        "warnings": warnings,
    }

    if args.manifest is not None:
        manifest_path = args.manifest.expanduser().resolve()
        if manifest_path.is_file():
            report["top_mismatched_layers"] = attribute_layers(
                manifest_path, max_diff, args.pixel_delta, args.top_layers
            )
        else:
            warnings.append(f"manifest not found: {manifest_path}")

    if args.out_dir is not None:
        out_dir = args.out_dir.expanduser().resolve()
        stem = shot_path.stem or "preview"
        report["artifacts"] = write_visual_artifacts(ref_img, shot_img, max_diff, args.pixel_delta, out_dir, stem)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["passed"] and not args.no_fail:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
