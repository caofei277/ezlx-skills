#!/usr/bin/env python3
"""Read font requirements from PSD text layers without consulting system fonts."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable


def load_psd_image():
    try:
        from psd_tools import PSDImage
    except ImportError as exc:
        raise RuntimeError("missing dependencies; run: python3 -m pip install psd-tools Pillow") from exc
    return PSDImage


def _has_enabled_effects(layer: Any) -> bool:
    try:
        items = list(getattr(layer, "effects", ()) or ())
    except Exception:
        return False
    return any(getattr(effect, "enabled", True) for effect in items)


def walk_layers(
    node: Any,
    parent_visible: bool = True,
    in_raster_group: bool = False,
) -> Iterable[tuple[Any, bool]]:
    """Yield (layer, semantic_active) honoring visibility, clipping bases, and group-effect boundaries."""
    last_base_visible: bool | None = None
    for child in node:
        is_clipping = bool(getattr(child, "clipping", False))
        own_visible = bool(getattr(child, "visible", True))
        if is_clipping and last_base_visible is not None:
            visible = parent_visible and last_base_visible and own_visible
        else:
            visible = parent_visible and own_visible
            last_base_visible = visible
        kind = getattr(child, "kind", None)
        is_effect_group = kind == "group" and _has_enabled_effects(child)
        # Layers inside a group-effect boundary or with their own effects are
        # rasterized as PNG/WebP and do not require WebFont files.
        active = visible and not in_raster_group and not is_clipping and not _has_enabled_effects(child)
        yield child, active
        if kind == "group":
            yield from walk_layers(child, visible, in_raster_group or is_effect_group)


def layer_font_names(layer: Any) -> set[str]:
    if getattr(layer, "kind", None) != "type":
        return set()
    text = getattr(layer, "text", None)
    if not isinstance(text, str) or not text.strip():
        return set()
    try:
        resources = getattr(layer, "resource_dict", {}) or {}
        font_set = resources.get("FontSet", []) or []
        engine = getattr(layer, "engine_dict", {}) or {}
        runs = ((engine.get("StyleRun") or {}).get("RunArray") or [])
        names: set[str] = set()
        for run in runs:
            data = ((run.get("StyleSheet") or {}).get("StyleSheetData") or {})
            raw_index = data.get("Font")
            index = int(raw_index) if raw_index is not None else -1
            if 0 <= index < len(font_set):
                name = str(font_set[index].get("Name", "")).strip().strip("'\"")
                if name:
                    names.add(name)
        return names
    except Exception:
        return set()


def _display_path(path: Path, base_dir: Path | None) -> str:
    if base_dir is not None:
        try:
            return path.relative_to(base_dir).as_posix()
        except ValueError:
            pass
    return str(path)


def scan_psd_paths(
    paths: Iterable[Path],
    base_dir: Path | None = None,
    include_hidden: bool = False,
) -> dict[str, Any]:
    """Return exact font names and PSD sources.

    By default, `required` includes only fonts used on visible text layers so
    hidden draft layers do not block builds; hidden-only fonts are reported in
    `hidden_required`. Pass `include_hidden=True` to include all layers.
    """
    required: dict[str, dict[str, Any]] = {}
    hidden_only: dict[str, dict[str, Any]] = {}
    psds: list[str] = []
    canvases: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    seen_paths: set[Path] = set()
    PSDImage = load_psd_image()
    for raw_path in paths:
        path = raw_path.expanduser().resolve()
        if path in seen_paths:
            continue
        seen_paths.add(path)
        display_path = _display_path(path, base_dir)
        psds.append(display_path)
        if not path.is_file():
            errors.append({"psd": display_path, "reason": "file does not exist"})
            continue
        try:
            psd = PSDImage.open(path)
            w, h = int(psd.width), int(psd.height)
            canvases.append({
                "psd": display_path,
                "width": w,
                "height": h,
                "exceeds_30k": (w > 30000 or h > 30000),
            })
            visible_names: set[str] = set()
            hidden_names: set[str] = set()
            for layer, visible in walk_layers(psd):
                names = layer_font_names(layer)
                if not names:
                    continue
                if visible or include_hidden:
                    visible_names.update(names)
                else:
                    hidden_names.update(names)
            for name in sorted(visible_names):
                entry = required.setdefault(name, {"name": name, "psds": []})
                if display_path not in entry["psds"]:
                    entry["psds"].append(display_path)
            for name in sorted(hidden_names - visible_names):
                entry = hidden_only.setdefault(name, {"name": name, "psds": []})
                if display_path not in entry["psds"]:
                    entry["psds"].append(display_path)
        except Exception as exc:
            errors.append({"psd": display_path, "reason": str(exc)})
    # Remove any font from hidden_only if another PSD used it visibly.
    for name in list(hidden_only):
        if name in required:
            del hidden_only[name]
    return {
        "psds": sorted(psds),
        "canvases": canvases,
        "required": [required[name] for name in sorted(required)],
        "hidden_required": [hidden_only[name] for name in sorted(hidden_only)],
        "errors": errors,
    }


def flow_psd_paths(flow: dict[str, Any], base_dir: Path) -> list[Path]:
    paths: list[Path] = []
    for screen in flow.get("screens", []):
        if not isinstance(screen, dict):
            continue
        for key in ("default",):
            value = screen.get(key)
            if isinstance(value, str):
                paths.append(base_dir / value)
        for entry_name in ("overlays", "states"):
            for entry in screen.get(entry_name, []) or []:
                if isinstance(entry, dict) and isinstance(entry.get("psd"), str):
                    paths.append(base_dir / entry["psd"])
    return paths


def suggested_mapping(name: str) -> dict[str, str]:
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "font"
    return {
        "file": f"fonts/{safe_name}.otf",
        "format": "otf",
        "family": name,
    }


INTERACTION_KEYWORDS = (
    "搜索", "输入", "按钮", "btn", "button", "tab", "nav", "提交", "确认",
    "登录", "注册", "购买", "下单", "返回", "关闭", "close", "back", "search",
    "input", "更多", "详情", "客服", "购物车", "首页", "我的", "分类", "专区",
    "礼包", "签到", "菜单", "链接", "link",
)
INPUT_KEYWORDS = ("搜索", "输入", "input", "search", "|input")
EXPLICIT_SUFFIXES = ("|button", "|link", "|input")


def _candidate_reason(name: str) -> str | None:
    lower = name.lower()
    for suffix in EXPLICIT_SUFFIXES:
        if lower.endswith(suffix):
            return f"suffix:{suffix}"
    for kw in INTERACTION_KEYWORDS:
        if kw in lower:
            return f"keyword:{kw}"
    return None


def discover_interaction_candidates(psd: Any, coord_scale: float = 1.0, max_items: int = 40) -> list[dict[str, Any]]:
    """Scan visible PSD layers/groups for likely buttons, links, or inputs without guessing routes."""
    candidates: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, tuple[int, int, int, int]]] = set()

    def _walk(node: Any, parent_visible: bool = True, path: tuple[str, ...] = ()) -> None:
        if len(candidates) >= max_items:
            return
        for child in node:
            if len(candidates) >= max_items:
                return
            name = str(getattr(child, "name", "") or "").strip()
            visible = parent_visible and bool(getattr(child, "visible", True))
            cur_path = path + (name or "layer",)
            kind = str(getattr(child, "kind", "unknown"))
            if visible and name:
                reason = _candidate_reason(name)
                bbox = getattr(child, "bbox", None)
                if reason and bbox and len(bbox) == 4:
                    try:
                        l, t, r, b = (int(round(float(v) * coord_scale)) for v in bbox)
                    except (TypeError, ValueError):
                        l = t = r = b = 0
                    if r > l and b > t:
                        key = ("/".join(cur_path), (l, t, r, b))
                        if key not in seen_keys:
                            seen_keys.add(key)
                            lower = name.lower()
                            suggested_type = "input" if any(k in lower for k in INPUT_KEYWORDS) else (
                                "link" if lower.endswith("|link") else "button"
                            )
                            clean_id = re.sub(r"\|(button|link|input)$", "", name, flags=re.IGNORECASE).strip() or name
                            candidates.append({
                                "suggestedId": clean_id,
                                "layer": "/".join(cur_path),
                                "kind": kind,
                                "bounds": [l, t, r, b],
                                "suggestedType": suggested_type,
                                "reason": reason,
                                "note": "TODO: 请确认是否可交互；若需要，移入 elements[] 并补充 transitions[]",
                            })
            if kind == "group":
                _walk(child, visible, cur_path)

    _walk(psd)
    return candidates


def audit_project_fonts(required: list[dict[str, Any]], project: dict[str, Any], base_dir: Path) -> dict[str, Any]:
    configured = project.get("fonts", {}) if isinstance(project, dict) else {}
    configured = configured if isinstance(configured, dict) else {}
    missing_mapping: list[dict[str, Any]] = []
    missing_source: list[dict[str, Any]] = []
    format_mismatches: list[dict[str, Any]] = []
    for item in required:
        name = item["name"]
        mapping = configured.get(name)
        if not isinstance(mapping, dict):
            missing_mapping.append({**item, "suggested": suggested_mapping(name)})
            continue
        source_value = mapping.get("file")
        source = (base_dir / source_value).resolve() if isinstance(source_value, str) else None
        if source is None or not source.is_file():
            missing_source.append({
                **item,
                "file": source_value,
                "suggested": suggested_mapping(name),
            })
            continue
        suffix = source.suffix.lower().lstrip(".")
        declared = str(mapping.get("format", "")).lower().lstrip(".")
        if suffix in ("ttf", "otf", "ttc", "otc") and declared in ("ttf", "otf", "ttc", "otc") and suffix != declared:
            format_mismatches.append({
                **item,
                "file": source_value,
                "declared": declared,
                "detected": suffix,
                "message": "file path is authoritative; format is metadata only",
            })
    return {
        "required": required,
        "missing_mapping": missing_mapping,
        "missing_source": missing_source,
        "format_mismatches": format_mismatches,
        "ready": not missing_mapping and not missing_source,
    }
