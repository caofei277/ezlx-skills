#!/usr/bin/env python3
"""Build all PSD screens/states in a flow.json and generate a small H5 runtime."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from font_audit import audit_project_fonts, flow_psd_paths, scan_psd_paths, suggested_mapping
from render_common import (
    build_stage_css,
    infer_font_weight,
    map_blend_mode,
    sanitize_state_dir,
    sanitize_stem,
    semantic_eligibility,
    url_path,
)
from validate_flow import validate_generated_contract


def fail(message: str) -> None:
    print(f"[psd-to-h5] error: {message}", file=sys.stderr)
    raise SystemExit(2)


def normalize_key(value: str) -> str:
    if ":" in value:
        return value
    if "#" in value:
        screen_id, state_id = value.split("#", 1)
        return f"{screen_id}:{state_id}"
    return f"{value}:default"


def page_file_stem(title: Any, used: set[str]) -> str:
    """Create a readable, URL-safe, deterministic HTML stem from a screen title."""
    stem = sanitize_stem(title, fallback="页面", reserve_index=True)
    candidate = stem
    suffix = 2
    while candidate in used:
        candidate = f"{stem}-{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def page_file_map(screens: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    """Map screen IDs to isolated HTML and asset locations."""
    used: set[str] = {"fonts", "flow-build", "font-audit", "review"}
    result: dict[str, dict[str, str]] = {}
    for screen in screens:
        screen_id = screen["id"]
        title = screen.get("title") or screen_id
        stem = page_file_stem(title, used)
        result[screen_id] = {
            "title": str(title),
            "stem": stem,
            "html": f"{stem}.html",
            "asset_dir": f"{stem}.assets",
        }
    return result


def transition_target(transition: dict[str, Any], key: str) -> str:
    target = transition[key]
    if key == "to" and transition.get("overlay"):
        return f"{target}:{transition['overlay']}"
    return target


def transition_trigger_index(transitions: Any) -> dict[str, set[str]]:
    """Index declared triggers by normalized source state for element inference."""
    result: dict[str, set[str]] = {}
    if not isinstance(transitions, list):
        return result
    for transition in transitions:
        if not isinstance(transition, dict):
            continue
        source = transition.get("from")
        trigger = transition.get("trigger")
        if not isinstance(source, str) or not isinstance(trigger, str) or not source or not trigger:
            continue
        result.setdefault(normalize_key(source), set()).add(trigger)
    return result


def state_element_specs(
    screen: dict[str, Any],
    spec: dict[str, Any],
    mode: str,
    state_key: str,
    trigger_index: dict[str, set[str]],
) -> tuple[list[Any], str]:
    """Resolve state-owned elements without requiring users to duplicate page elements."""
    screen_elements = screen.get("elements", [])
    if not isinstance(screen_elements, list):
        screen_elements = []
    explicit = spec.get("elements")
    if mode != "overlay":
        return screen_elements, "screen"
    if isinstance(explicit, list) and explicit:
        return explicit, "overlay"
    triggers = trigger_index.get(state_key, set())
    inherited = [
        element for element in screen_elements
        if isinstance(element, dict) and element.get("id") in triggers
    ]
    return inherited, "screen-transition-inferred"


def build_bounds_index(layers: list[dict[str, Any]], groups: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Index layers and visible groups by full PSD path and bare name (tracking collisions)."""
    by_path: dict[str, list[int]] = {}
    by_name: dict[str, list[list[int]]] = {}
    for collection in (layers or [], groups or []):
        for entry in collection:
            if not isinstance(entry, dict):
                continue
            bounds = entry.get("bounds")
            if not isinstance(bounds, list) or len(bounds) != 4:
                continue
            name = entry.get("name")
            path = entry.get("path")
            if isinstance(path, list) and path:
                by_path["/".join(str(p) for p in path)] = bounds
            if isinstance(name, str) and name:
                by_name.setdefault(name, []).append(bounds)
    return {"by_path": by_path, "by_name": by_name}


def lookup_layer_bounds(
    selector: Any,
    primary: dict[str, Any],
    fallback: dict[str, Any],
    state_key: str,
    element_id: str,
    warnings: list[str],
) -> list[int] | None:
    """Resolve bounds by full path ('Group/Layer') or bare name across layers & groups."""
    if not isinstance(selector, str) or not selector:
        return None
    for index in (primary, fallback):
        if selector in index["by_path"]:
            return index["by_path"][selector]
        matches = index["by_name"].get(selector)
        if matches:
            if len(matches) > 1:
                warnings.append(
                    f"[{state_key}] element {element_id!r} matched {len(matches)} layers/groups named {selector!r}; "
                    "using the top-most match (specify 'Group/Layer' path or explicit bounds to disambiguate)"
                )
            return matches[-1]
    return None


def resolve_layout(project: dict[str, Any], width: int) -> dict[str, Any]:
    """Resolve one canvas scaling contract for mobile, universal, and PC targets."""
    platform = project.get("platform", "universal")
    if platform not in ("universal", "mobile", "pc"):
        fail("project.platform must be universal, mobile, or pc")
    raw = project.get("layout", {})
    if not isinstance(raw, dict):
        fail("project.layout must be an object")
    mode = raw.get("mode", "canvas")
    scale = raw.get("scale", "down-only")
    if mode != "canvas":
        fail("project.layout.mode currently supports only canvas")
    if scale != "down-only":
        fail("project.layout.scale currently supports only down-only")
    try:
        max_stage_width = int(raw.get("maxStageWidth", width))
        min_viewport_width = int(raw.get("minViewportWidth", 1024 if platform == "pc" else 320))
    except (TypeError, ValueError) as exc:
        fail("project.layout maxStageWidth and minViewportWidth must be integers")
        raise exc
    if max_stage_width <= 0 or min_viewport_width <= 0:
        fail("project.layout maxStageWidth and minViewportWidth must be positive")
    return {
        "platform": platform,
        "mode": mode,
        "scale": scale,
        "maxStageWidth": max_stage_width,
        "minViewportWidth": min_viewport_width,
        "center": bool(raw.get("center", True)),
    }


def page_layout_config(project: dict[str, Any], canvas_width: int) -> dict[str, Any]:
    """Adapt the project canvas defaults to a screen-specific PSD width."""
    config = {
        "platform": project.get("platform", "universal"),
        "layout": dict(project.get("layout", {}) or {}),
    }
    layout = config["layout"]
    configured_max = layout.get("maxStageWidth")
    project_width = project.get("designWidth")
    if configured_max is None or configured_max == project_width:
        layout["maxStageWidth"] = canvas_width
    else:
        try:
            layout["maxStageWidth"] = min(int(configured_max), canvas_width)
        except (TypeError, ValueError):
            layout["maxStageWidth"] = canvas_width
    return config


def layer_matches_exclusion(layer: dict[str, Any], exclusions: list[Any]) -> bool:
    """Match explicit layer names or PSD paths used to remove duplicate overlay bases."""
    path = layer.get("path", [])
    name = layer.get("name")
    for exclusion in exclusions:
        if isinstance(exclusion, str) and (name == exclusion or "/".join(path) == exclusion):
            return True
        if isinstance(exclusion, list) and path[: len(exclusion)] == exclusion:
            return True
    return False


def css_family_name(font_name: str) -> str:
    return "PSD_" + re.sub(r"[^A-Za-z0-9_-]+", "_", font_name).strip("_")


FALLBACK_CATEGORY_ORDER = {
    "cjk": ("cjk", "latin"),
    "latin": ("latin", "cjk"),
    "serif": ("serif", "cjk", "latin"),
}

SYSTEM_FALLBACKS = {
    "cjk": ('"PingFang SC"', '"Microsoft YaHei"', '"Noto Sans CJK SC"', "sans-serif"),
    "latin": ('"Arial"', '"Helvetica Neue"', "sans-serif"),
    "serif": ('"Georgia"', '"Times New Roman"', "serif"),
}


def bundled_fallback_root() -> Path:
    return Path(__file__).resolve().parent.parent / "assets" / "fonts"


def load_bundled_fallbacks(output: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Copy the skill's local fallback fonts and return browser-ready records."""
    root = bundled_fallback_root()
    manifest_path = root / "fallback-fonts.json"
    audit: dict[str, Any] = {"manifest": str(manifest_path), "fonts": [], "errors": []}
    if not manifest_path.is_file():
        audit["errors"].append({"reason": "bundled fallback manifest is missing", "path": str(manifest_path)})
        return {}, audit
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        audit["errors"].append({"reason": f"cannot read bundled fallback manifest: {exc}"})
        return {}, audit
    records: dict[str, dict[str, Any]] = {}
    output_fonts = output / "fonts"
    output_fonts.mkdir(parents=True, exist_ok=True)
    for item in manifest.get("fonts", []):
        if not isinstance(item, dict) or not item.get("id") or not item.get("family"):
            audit["errors"].append({"reason": "invalid bundled fallback entry", "entry": item})
            continue
        files: list[dict[str, str]] = []
        for key, flavor in (("woff2", "woff2"), ("woff", "woff"), ("source", "truetype")):
            raw_name = item.get(key)
            if not isinstance(raw_name, str):
                continue
            source = (root / raw_name).resolve()
            try:
                source.relative_to(root.resolve())
            except ValueError:
                audit["errors"].append({"id": item["id"], "reason": "fallback path escapes assets/fonts", "path": raw_name})
                continue
            if not source.is_file():
                audit["errors"].append({"id": item["id"], "reason": "fallback font file is missing", "path": str(source)})
                continue
            destination = output_fonts / source.name
            shutil.copy2(source, destination)
            files.append({"path": destination.relative_to(output).as_posix(), "format": flavor})
        if not files:
            continue
        record = {
            "id": item["id"],
            "family": item["family"],
            "category": item.get("category", "latin"),
            "weight": int(item.get("weight", 400)),
            "style": item.get("style", "normal"),
            "files": files,
        }
        records[item["id"]] = record
        audit["fonts"].append(record)
    return records, audit


def infer_font_category(font_name: Any, text: Any = "", override: Any = None) -> str:
    """Choose a conservative fallback family group from PSD metadata and text."""
    if override in FALLBACK_CATEGORY_ORDER:
        return str(override)
    token = normalize_font_token(font_name)
    if any(value in token for value in ("serif", "arvo", "song", "ming")):
        return "serif"
    if re.search(r"[\u2e80-\u9fff\u3400-\u4dbf\uf900-\ufaff]", str(text or "")):
        return "cjk"
    if any(value in token for value in ("han", "cjk", "pingfang", "yahei", "heiti", "noto")):
        return "cjk"
    return "latin"


def fallback_stack(bundled: dict[str, dict[str, Any]], category: str) -> str:
    """Return a CSS family stack with category-ordered bundled and system fonts."""
    ordered_categories = FALLBACK_CATEGORY_ORDER.get(category, FALLBACK_CATEGORY_ORDER["latin"])
    families: list[str] = []
    for wanted_category in ordered_categories:
        for record in bundled.values():
            if record["category"] == wanted_category:
                family = f'"{record["family"]}"'
                if family not in families:
                    families.append(family)
    for family in SYSTEM_FALLBACKS.get(category, SYSTEM_FALLBACKS["latin"]):
        if family not in families:
            families.append(family)
    return ", ".join(families)


def normalize_font_token(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def font_face_names(font: Any) -> list[str]:
    names: list[str] = []
    if "name" not in font:
        return names
    table = font["name"]
    for record in table.names:
        if record.nameID not in (1, 2, 4, 6, 16, 17):
            continue
        try:
            value = record.toUnicode().strip()
        except Exception:
            continue
        if value and value not in names:
            names.append(value)
    return names


def select_font_face(source: Path, source_name: str, mapping: dict[str, Any]) -> dict[str, Any]:
    """Inspect TTF/OTF/TTC/OTC and choose a deterministic font face."""
    try:
        from fontTools.ttLib import TTCollection
    except ImportError as exc:
        raise RuntimeError("missing font tools; install with: python3 -m pip install fonttools brotli") from exc

    signature = source.read_bytes()[:4]
    if signature not in (b"ttcf",):
        return {"container": "single", "font_number": None, "faces": [], "selection": "single-font"}

    collection = TTCollection(str(source))
    faces: list[dict[str, Any]] = []
    for index, font in enumerate(collection.fonts):
        faces.append({"font_number": index, "names": font_face_names(font)})

    explicit = mapping.get("fontNumber")
    if explicit is not None:
        try:
            selected = int(explicit)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"fontNumber must be an integer for {source_name}") from exc
        if selected < 0 or selected >= len(faces):
            raise RuntimeError(f"fontNumber {selected} is outside the available range 0-{len(faces) - 1}")
        return {"container": "collection", "font_number": selected, "faces": faces, "selection": "explicit-fontNumber"}

    targets = [source_name, mapping.get("family"), mapping.get("postScriptName"), mapping.get("fullName")]
    target_tokens = [normalize_font_token(value) for value in targets if normalize_font_token(value)]
    scored: list[tuple[int, int]] = []
    for face in faces:
        score = 0
        for raw_name in face["names"]:
            face_token = normalize_font_token(raw_name)
            for target in target_tokens:
                if face_token == target:
                    score = max(score, 100)
                elif target and target in face_token:
                    score = max(score, 80)
                elif face_token and face_token in target:
                    score = max(score, 70)
                if "ui" in face_token and "ui" not in target:
                    score -= 5
        scored.append((score, face["font_number"]))
    best_score = max((item[0] for item in scored), default=0)
    selected = min(index for score, index in scored if score == best_score) if scored else 0
    selection = "name-match" if best_score > 0 else "default-first-face"
    return {
        "container": "collection",
        "font_number": selected,
        "faces": faces,
        "selection": selection,
        "match_score": best_score,
    }


def collect_font_text(states: dict[str, Any]) -> tuple[set[str], dict[str, str], str]:
    """Collect required fonts and per-font character sets across all style runs."""
    required: set[str] = set()
    per_font_chars: dict[str, set[str]] = {}
    all_parts: list[str] = []
    for state in states.values():
        for layer in state.get("layers", []):
            layer_text = str(layer.get("text") or "")
            if layer_text:
                all_parts.append(layer_text)
            runs = layer.get("text_runs") or []
            if runs:
                for run in runs:
                    font_name = str(run.get("font_family") or layer.get("font_family") or "").strip()
                    run_text = str(run.get("text") or "")
                    if font_name:
                        required.add(font_name)
                        per_font_chars.setdefault(font_name, set()).update(run_text)
            else:
                font_name = str(layer.get("font_family") or "").strip()
                if font_name:
                    required.add(font_name)
                    per_font_chars.setdefault(font_name, set()).update(layer_text)
                for style in layer.get("text_styles") or []:
                    s_font = str(style.get("font_family") or "").strip()
                    if s_font:
                        required.add(s_font)
                        per_font_chars.setdefault(s_font, set()).update(layer_text)
    all_text = "".join(all_parts)
    per_font_text = {
        name: "".join(sorted(chars)) if chars else (all_text or " ")
        for name, chars in per_font_chars.items()
    }
    return required, per_font_text, all_text


def subset_font(source: Path, destination: Path, text: str, flavor: str, font_number: int | None = None) -> None:
    try:
        from fontTools import subset
        from fontTools.ttLib import TTFont
    except ImportError as exc:
        raise RuntimeError("missing font tools; install with: python3 -m pip install fonttools brotli") from exc
    options = subset.Options()
    options.flavor = flavor
    options.layout_features = ["*"]
    options.name_IDs = [0, 1, 2, 3, 4, 5, 6, 16, 17]
    font = TTFont(str(source), fontNumber=font_number) if font_number is not None else TTFont(str(source))
    subsetter = subset.Subsetter(options=options)
    subsetter.populate(text=text or " ")
    subsetter.subset(font)
    destination.parent.mkdir(parents=True, exist_ok=True)
    font.save(str(destination))


def build_fonts(flow_path: Path, output: Path, project: dict[str, Any], states: dict[str, Any]) -> dict[str, Any]:
    configured = project.get("fonts", {}) or {}
    required, per_font_text, all_text = collect_font_text(states)
    bundled, bundled_audit = load_bundled_fallbacks(output)
    audit: dict[str, Any] = {
        "required": sorted(required),
        "missing": [],
        "unconfigured": [],
        "compression_errors": [],
        "source_analysis": [],
        "generated": [],
        "bundled_fallbacks": bundled_audit,
    }
    fonts: dict[str, Any] = {}
    output_fonts = output / "fonts"
    output_fonts.mkdir(parents=True, exist_ok=True)
    for name in sorted(required):
        mapping = configured.get(name)
        if not isinstance(mapping, dict):
            audit["unconfigured"].append(name)
            continue
        source_value = mapping.get("file")
        source = (flow_path.parent / source_value).resolve() if isinstance(source_value, str) else None
        if source is None or not source.is_file():
            audit["missing"].append({"name": name, "file": source_value})
            continue
        css_family = str(mapping.get("cssFamily") or css_family_name(name))
        font_chars = per_font_text.get(name, all_text or " ")
        category = infer_font_category(name, font_chars, mapping.get("fallbackCategory"))
        stem = css_family_name(name)
        woff2 = output_fonts / f"{stem}.woff2"
        woff = output_fonts / f"{stem}.woff"
        try:
            selection = select_font_face(source, name, mapping)
            audit["source_analysis"].append({"name": name, "file": str(source), **selection})
            font_number = selection["font_number"]
            subset_font(source, woff2, font_chars, "woff2", font_number)
            subset_font(source, woff, font_chars, "woff", font_number)
        except Exception as exc:
            audit["compression_errors"].append({"name": name, "file": str(source), "reason": str(exc)})
            continue
        font_record = {
            "source_name": name,
            "family": css_family,
            "display_family": mapping.get("family", name),
            "weight": infer_font_weight(name, override=mapping.get("weight")),
            "style": mapping.get("style", "italic" if "Italic" in name else "normal"),
            "woff2": (woff2.relative_to(output)).as_posix(),
            "woff": (woff.relative_to(output)).as_posix(),
            "glyph_count": len(set(font_chars)),
            "fallback_category": category,
            "fallback_css_family": fallback_stack(bundled, category),
        }
        font_record["css_stack"] = f'"{css_family}", {font_record["fallback_css_family"]}'
        if selection["container"] == "collection":
            font_record["source_container"] = "ttc/otc"
            font_record["source_font_number"] = selection["font_number"]
            font_record["source_face_selection"] = selection["selection"]
        fonts[name] = font_record
        audit["generated"].append(font_record)
    return {"fonts": fonts, "audit": audit, "text": all_text, "bundled": bundled}


def load_flow(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        fail(f"cannot read flow.json: {exc}")
    if not isinstance(data, dict) or data.get("version") != 1:
        fail("flow.json must be an object with version=1")
    contract_errors: list[str] = []
    contract_warnings: list[str] = []
    validate_generated_contract(data, contract_errors, contract_warnings, True)
    if contract_errors:
        fail("invalid flow.json initialization contract: " + "; ".join(contract_errors))
    return data


def prepare_font_config(flow_path: Path, data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Discover visible PSD fonts and persist suggested mappings before build work."""
    project = data.setdefault("project", {})
    if not isinstance(project, dict):
        fail("project must be an object")
    configured = project.setdefault("fonts", {})
    if not isinstance(configured, dict):
        fail("project.fonts must be an object")
    psd_paths = [path for path in flow_psd_paths(data, flow_path.parent) if path.is_file()]
    try:
        scan = scan_psd_paths(psd_paths, flow_path.parent)
    except RuntimeError as exc:
        fail(str(exc))
    added: list[str] = []
    for item in scan["required"]:
        name = item["name"]
        if name not in configured:
            configured[name] = suggested_mapping(name)
            added.append(name)
    audit = audit_project_fonts(scan["required"], project, flow_path.parent)
    if added:
        data["_fontAudit"] = {
            "说明": "由 build_flow.py 根据可见 PSD 文本图层自动补齐；用户必须把对应 TTF/OTF 放入 fonts/ 并确认 project.fonts 路径。",
            "required": scan["required"],
            "hiddenRequired": scan.get("hidden_required", []),
            "missingMapping": audit["missing_mapping"],
            "missingSource": audit["missing_source"],
            "scanErrors": scan["errors"],
        }
        flow_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return scan, audit, added


def write_runtime(page_dir: Path, runtime: dict[str, Any], html_path: Path, output_root: Path) -> None:
    """Write one isolated document runtime for one root screen."""
    runtime_json = json.dumps(runtime, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    (page_dir / "flow-runtime.js").write_text(f"window.PSD_H5_FLOW = {runtime_json};\n", encoding="utf-8")
    (page_dir / "app.js").write_text(
        """(() => {
  const runtime = window.PSD_H5_FLOW;
  const stage = document.querySelector('.flow-stage');
  const title = document.querySelector('[data-flow-title]');
  const baseHost = document.createElement('div');
  baseHost.className = 'flow-base-layers';
  const overlayHost = document.createElement('div');
  overlayHost.className = 'flow-overlay-layers';
  const hotspotHost = document.createElement('div');
  hotspotHost.className = 'flow-hotspots';
  stage.append(baseHost, overlayHost, hotspotHost);

  let current = runtime.initial;
  let mountedBaseKey = null;

  function cssPosition(bounds) {
    const [left, top, right, bottom] = bounds;
    return `--x:${left};--y:${top};--w:${right - left};--h:${bottom - top};`;
  }

  function createLayerNode(layer, zIndex) {
    const isSemantic = (runtime.textMode || runtime.text_mode) === 'semantic'
      && Boolean(layer.text)
      && Boolean(layer.font_css_family)
      && layer.semantic_eligible !== false;
    const isSolid = !isSemantic && Boolean(layer.css_background_eligible) && Boolean(layer.solid_color);
    const node = document.createElement(isSemantic ? 'span' : (isSolid ? 'div' : 'img'));
    const opacity = layer.rendered_opacity ? 1 : (layer.opacity / 255);
    const blend = layer.css_blend_mode ? `mix-blend-mode:${layer.css_blend_mode};` : '';
    node.dataset.layer = layer.name;
    node.style.cssText = cssPosition(layer.bounds) + `--z:${zIndex};--opacity:${opacity};` + blend;

    if (isSemantic) {
      const fontSize = layer.font_size || 16;
      const boxHeight = layer.bounds ? (layer.bounds[3] - layer.bounds[1]) : fontSize;
      const isParagraph = layer.text_layout === 'paragraph' || boxHeight > fontSize * 1.4;
      const cssLineHeight = isParagraph ? (layer.line_height || fontSize) : boxHeight;
      const halfLeading = (isParagraph && cssLineHeight > fontSize) ? (cssLineHeight - fontSize) / 2 : 0;

      node.className = isParagraph ? 'flow-text flow-paragraph' : 'flow-text';
      node.style.fontFamily = layer.font_css_family;
      node.style.setProperty('--font-size', String(fontSize));
      node.style.setProperty('--line-height', String(cssLineHeight));
      node.style.setProperty('--half-leading', String(halfLeading));
      node.style.setProperty('--font-weight', String(layer.font_weight || 400));
      node.style.setProperty('--font-style', layer.font_style || 'normal');
      node.style.setProperty('--letter-spacing', (layer.letter_spacing || 0) + 'em');
      node.style.setProperty('--color', layer.text_color || '#3d3026');
      node.style.setProperty('--text-align', layer.text_align || 'left');
      node.style.setProperty('--first-line-indent', String(layer.first_line_indent || 0));
      node.style.setProperty('--start-indent', String(layer.start_indent || 0));
      node.style.setProperty('--end-indent', String(layer.end_indent || 0));

      const runs = Array.isArray(layer.text_runs) ? layer.text_runs : [];
      if (runs.length > 1) {
        for (const run of runs) {
          const span = document.createElement('span');
          span.className = 'flow-run';
          span.textContent = String(run.text || '').replace(/\\r/g, '\\n');
          if (run.font_css_family) span.style.fontFamily = run.font_css_family;
          if (run.font_size != null) span.style.setProperty('--font-size', String(run.font_size));
          if (run.font_weight != null) span.style.setProperty('--font-weight', String(run.font_weight));
          if (run.font_style) span.style.setProperty('--font-style', run.font_style);
          if (run.letter_spacing != null) span.style.setProperty('--letter-spacing', run.letter_spacing + 'em');
          if (run.color) span.style.setProperty('--color', run.color);
          node.append(span);
        }
      } else {
        node.textContent = String(layer.text).replace(/\\r/g, '\\n');
      }

      if (layer.psd_line_count > 0 && layer.text && layer.text.indexOf('\\r') !== -1) {
        const segCount = layer.text.split('\\r').length;
        if (layer.psd_line_count === segCount) {
          node.dataset.fixManualLines = String(layer.psd_line_count);
        }
      }
    } else if (isSolid) {
      node.className = 'flow-layer flow-solid';
      node.dataset.solidColor = layer.solid_color;
      node.style.backgroundColor = layer.solid_color;
    } else {
      node.className = 'flow-layer';
      node.alt = layer.text || '';
      node.src = layer.asset_url || layer.asset;
    }
    return node;
  }

  function mountLayers(host, layers, zOffset) {
    const fragment = document.createDocumentFragment();
    layers.forEach((layer, index) => {
      fragment.append(createLayerNode(layer, zOffset + index));
    });
    host.replaceChildren(fragment);
  }

  function render(stateKey) {
    const state = runtime.states[stateKey];
    if (!state) return;
    current = stateKey;
    stage.dataset.state = stateKey;

    const isOverlay = state.mode === 'overlay';
    stage.dataset.overlay = isOverlay ? 'true' : 'false';
    const baseKey = isOverlay ? (state.base || runtime.initial) : stateKey;
    const baseState = runtime.states[baseKey];

    // Keep base-page DOM nodes mounted across overlay open/close to prevent flicker.
    if (mountedBaseKey !== baseKey) {
      mountLayers(baseHost, baseState ? baseState.layers : [], 0);
      mountedBaseKey = baseKey;
    }
    if (isOverlay) {
      const zOffset = baseState ? baseState.layers.length : 0;
      mountLayers(overlayHost, state.layers, zOffset);
    } else {
      overlayHost.replaceChildren();
    }

    const hsFragment = document.createDocumentFragment();
    for (const element of state.elements) {
      if (element.type === 'input') {
        const input = document.createElement('input');
        input.className = 'flow-input';
        input.type = element.inputType || 'text';
        input.placeholder = element.placeholder || '';
        input.ariaLabel = element.description || element.id;
        input.dataset.trigger = element.id;
        if (element.name) input.name = element.name;
        input.style.cssText = cssPosition(element.bounds);
        if (element.fontSize != null) input.style.setProperty('--font-size', String(element.fontSize));
        if (element.color) input.style.setProperty('--color', String(element.color));
        if (element.placeholderColor) input.style.setProperty('--placeholder-color', String(element.placeholderColor));
        if (element.paddingX != null) input.style.setProperty('--padding-x', String(element.paddingX));
        if (element.borderRadius != null) input.style.setProperty('--radius', String(element.borderRadius));
        input.addEventListener('keydown', (ev) => {
          if (ev.key === 'Enter') {
            stage.dispatchEvent(new CustomEvent('psd-flow-input', { detail: { id: element.id, value: input.value } }));
            transition(element.id);
          }
        });
        hsFragment.append(input);
        continue;
      }
      const button = document.createElement('button');
      button.className = 'flow-hotspot';
      button.type = 'button';
      button.ariaLabel = element.description || element.id;
      button.dataset.trigger = element.id;
      button.style.cssText = cssPosition(element.bounds);
      button.addEventListener('click', () => transition(element.id));
      hsFragment.append(button);
    }
    hotspotHost.replaceChildren(hsFragment);

    title.textContent = state.title || runtime.page.title || stateKey;
    fixManualLineBreaks();
  }

  function fixManualLineBreaks() {
    for (const node of stage.querySelectorAll('.flow-text[data-fix-manual-lines]')) {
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

  function transition(trigger) {
    const match = runtime.transitions.find(item => item.from === current && item.trigger === trigger);
    if (!match) return;
    if (match.navigation === 'cross-page') {
      const targetState = match.target_state && match.target_state !== 'default'
        ? '#' + encodeURIComponent(match.target_state)
        : '';
      window.location.assign(match.href + targetState);
      return;
    }
    history.pushState({}, '', `#${encodeURIComponent(match.to)}`);
    render(match.to);
  }

  function renderFromHash() {
    const requested = location.hash ? decodeURIComponent(location.hash.slice(1)) : runtime.initial;
    render(runtime.states[requested] ? requested : runtime.initial);
  }

  renderFromHash();
  window.addEventListener('popstate', renderFromHash);
  window.addEventListener('hashchange', renderFromHash);
})();
""",
        encoding="utf-8",
    )
    width = runtime["canvas"]["width"]
    height = runtime["canvas"]["height"]
    layout = runtime["layout"]
    font_faces = []

    def css_font_url(path: str) -> str:
        rel = Path(os.path.relpath(output_root / path, page_dir)).as_posix()
        return url_path(rel)

    for font in runtime.get("fonts", {}).values():
        font_faces.append(
            "@font-face { "
            f'font-family: "{font["family"]}"; '
            f'src: url("{css_font_url(font["woff2"])}") format("woff2"), url("{css_font_url(font["woff"])}") format("woff"); '
            f'font-weight: {font["weight"]}; font-style: {font["style"]}; font-display: swap; '
            "}"
        )
    for font in runtime.get("fallback_fonts", {}).values():
        sources = ", ".join(
            f'url("{css_font_url(item["path"])}") format("{item["format"]}")' for item in font.get("files", [])
        )
        if sources:
            font_faces.append(
                "@font-face { "
                f'font-family: "{font["family"]}"; '
                f"src: {sources}; "
                f'font-weight: {font["weight"]}; font-style: {font["style"]}; font-display: swap; '
                "}"
            )
    font_face_css = "\n".join(font_faces)
    css = build_stage_css(
        width=width,
        height=height,
        max_stage_width=layout["maxStageWidth"],
        min_viewport_width=layout["minViewportWidth"],
        center=layout["center"],
        platform=layout["platform"],
        prefix="flow",
        font_face_css=font_face_css,
        root_font_family='"PSD_Fallback_SourceHanSansCN", "PSD_Fallback_Roboto", -apple-system, BlinkMacSystemFont, "Helvetica Neue", "PingFang SC", sans-serif',
        include_hotspot=True,
    )
    (page_dir / "styles.css").write_text(css, encoding="utf-8")
    page_title = html.escape(str(runtime.get("page", {}).get("title") or "PSD H5 Page"), quote=True)
    asset_dir_url = url_path(page_dir.name)
    html_path.write_text(
        f"""<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
    <link rel="icon" href="data:," />
    <title>{page_title}</title>
    <link rel="stylesheet" href="./{asset_dir_url}/styles.css" />
  </head>
  <body>
    <main class="flow-preview" aria-label="PSD H5 page preview">
      <span class="sr-only" data-flow-title aria-live="polite"></span>
      <div class="flow-stage"></div>
    </main>
    <script src="./{asset_dir_url}/flow-runtime.js"></script>
    <script src="./{asset_dir_url}/app.js"></script>
  </body>
</html>
""",
        encoding="utf-8",
    )


def page_runtime(
    runtime: dict[str, Any],
    screen_id: str,
    page_info: dict[str, str],
    screens: dict[str, dict[str, str]],
    transitions: list[dict[str, Any]],
    project_config: dict[str, Any],
    canvas: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Project the global build records into one screen-local runtime."""
    if canvas is None:
        canvas = runtime.get("state_canvas", {}).get(f"{screen_id}:default") or runtime["canvas"]
    layout = resolve_layout(page_layout_config(project_config, canvas["width"]), canvas["width"])
    prefix = f"{screen_id}:"
    states: dict[str, Any] = {}
    for key, state in runtime["states"].items():
        if not key.startswith(prefix):
            continue
        state_id = key[len(prefix):]
        record = json.loads(json.dumps(state, ensure_ascii=False))
        if record.get("mode") == "overlay":
            base = str(record.get("base", ""))
            record["base"] = base[len(prefix):] if base.startswith(prefix) else "default"
        states[state_id] = record

    local_transitions: list[dict[str, Any]] = []
    for transition in transitions:
        source = normalize_key(transition["from"])
        source_screen, source_state = source.split(":", 1)
        if source_screen != screen_id:
            continue
        target_screen = transition["to"]
        target_state = transition.get("overlay") or "default"
        if target_screen == screen_id:
            local_transitions.append({
                "from": source_state,
                "trigger": transition["trigger"],
                "to": target_state,
                "navigation": "same-page",
            })
            continue
        target = screens.get(target_screen)
        if not target:
            continue
        local_transitions.append({
            "from": source_state,
            "trigger": transition["trigger"],
            "navigation": "cross-page",
            "target_screen": target_screen,
            "target_state": target_state,
            "href": url_path(target["html"]),
        })

    return {
        "canvas": canvas,
        "layout": layout,
        "initial": "default",
        "states": states,
        "transitions": local_transitions,
        "text_mode": runtime.get("text_mode", "raster"),
        "fonts": runtime.get("fonts", {}),
        "fallback_fonts": runtime.get("fallback_fonts", {}),
        "font_stack_policy": runtime.get("font_stack_policy"),
        "font_audit": runtime.get("font_audit", {}),
        "page": page_info,
    }


def validate_screen_canvases(
    screens: list[dict[str, Any]],
    state_canvas: dict[str, dict[str, int]],
) -> None:
    """Require page-owned overlays to share the default page canvas."""
    for screen in screens:
        screen_id = screen["id"]
        default_key = f"{screen_id}:default"
        default_canvas = state_canvas.get(default_key)
        if not default_canvas:
            fail(f"{screen_id} default PSD manifest has no canvas dimensions")
        entries: list[dict[str, Any]] = []
        for overlay in screen.get("overlays", []) or []:
            entries.append({"id": overlay.get("id"), "psd": overlay.get("psd")})
        for state in screen.get("states", []) or []:
            if state.get("mode", "overlay") == "overlay":
                entries.append({"id": state.get("id"), "psd": state.get("psd")})
        for entry in entries:
            state_id = entry.get("id")
            actual = state_canvas.get(f"{screen_id}:{state_id}")
            if not actual:
                fail(f"{screen_id}:{state_id} PSD manifest has no canvas dimensions")
            if actual != default_canvas:
                fail(
                    f"{screen_id}:{state_id} canvas {actual['width']}x{actual['height']} "
                    f"does not match default canvas {default_canvas['width']}x{default_canvas['height']}; "
                    "page-owned overlays must use the same canvas and coordinates"
                )


def attach_layer_font_stack(
    layer: dict[str, Any],
    fonts: dict[str, Any],
    bundled: dict[str, Any],
    project_fonts: dict[str, Any],
) -> None:
    """Attach exact-first CSS font stack to both top-level text layer and multi-style runs."""
    def resolve_stack(font_name: Any, sample_text: Any) -> tuple[str, str, bool]:
        exact = fonts.get(font_name)
        if exact:
            return exact["css_stack"], exact["fallback_category"], False
        mapping = project_fonts.get(font_name, {})
        category = infer_font_category(
            font_name,
            sample_text,
            mapping.get("fallbackCategory") if isinstance(mapping, dict) else None,
        )
        return fallback_stack(bundled, category), category, True

    font_name = layer.get("font_family")
    exact = fonts.get(font_name)
    if exact:
        layer["font_css_family"] = exact["css_stack"]
        layer["font_fallback_category"] = exact["fallback_category"]
        layer["font_fallback_available"] = True
        layer["font_fallback_used"] = False
        layer["font_stack_policy"] = "exact-first-with-bundled-fallback-always"
        # Match registered @font-face weight unless faux-bold explicitly overrides it.
        if layer.get("font_weight") != exact["weight"]:
            layer["font_weight"] = exact["weight"]
    elif layer.get("text"):
        stack, category, _ = resolve_stack(font_name, layer.get("text"))
        layer["font_css_family"] = stack
        layer["font_fallback_category"] = category
        layer["font_fallback_available"] = bool(bundled)
        layer["font_fallback_used"] = True
        layer["font_fallback_reason"] = "PSD 原字体未成功生成，使用内置兜底字体"
        layer["font_stack_policy"] = "bundled-fallback-with-system-fallback"

    for run in layer.get("text_runs") or []:
        r_font = run.get("font_family") or font_name
        stack, _, used_fallback = resolve_stack(r_font, run.get("text") or layer.get("text"))
        run["font_css_family"] = stack
        if not used_fallback and r_font in fonts:
            run["font_weight"] = fonts[r_font]["weight"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("flow", type=Path)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--allow-missing-fonts", action="store_true", help="Allow an incomplete preview to use the bundled CSS font fallback stack; still report missing PSD fonts")
    args = parser.parse_args()
    flow_path = args.flow.expanduser().resolve()
    data = load_flow(flow_path)
    font_scan, source_audit, added_fonts = prepare_font_config(flow_path, data)
    if added_fonts:
        print("[psd-to-h5] flow.json updated with required PSD font mappings:", file=sys.stderr)
        for name in added_fonts:
            print(f"  - {name}: {data['project']['fonts'][name]['file']}", file=sys.stderr)
    project = data.get("project", {})
    asset_format = str(project.get("assetFormat", "png"))
    if asset_format not in ("png", "webp", "auto"):
        fail("project.assetFormat must be png, webp, or auto")
    target_width = int(project.get("targetWidth", 0) or 0)
    asset_dpr = float(project.get("assetDpr", 1.0) or 1.0)
    if target_width < 0:
        fail("project.targetWidth must be non-negative")
    if asset_dpr <= 0:
        fail("project.assetDpr must be positive")
    output = (flow_path.parent / project.get("outputDir", "output")).resolve()
    if output.exists() and any(output.iterdir()) and not args.force:
        fail(f"output is not empty: {output}; pass --force to regenerate")
    output.mkdir(parents=True, exist_ok=True)

    exporter = Path(__file__).with_name("export_psd.py")
    screens = data.get("screens", [])
    screen_files = page_file_map(screens)
    project_config = {
        "platform": project.get("platform", "universal"),
        "layout": project.get("layout", {}),
        "designWidth": project.get("designWidth", 750),
    }
    runtime: dict[str, Any] = {
        "canvas": {"width": int(project.get("designWidth", 750)), "height": int(project.get("designHeight", 1630))},
        "initial": "",
        "states": {},
        "pages": screen_files,
        "transitions": [],
        "text_mode": "raster",
        "asset_format": asset_format,
        "fonts": {},
        "font_audit": {},
        "state_canvas": {},
    }
    runtime["layout"] = resolve_layout(project, runtime["canvas"]["width"])
    trigger_index = transition_trigger_index(data.get("transitions", []))
    interaction_gaps: list[dict[str, str]] = []
    lookup_warnings: list[str] = []
    state_specs: list[tuple[str, str, str, str, dict[str, Any]]] = []
    for screen in screens:
        screen_id = screen["id"]
        state_specs.append((screen_id, "default", screen["default"], "page", screen))
        for overlay in screen.get("overlays", []):
            state_specs.append((screen_id, overlay["id"], overlay["psd"], "overlay", {"screen": screen, **overlay}))
        for state in screen.get("states", []):
            state_specs.append((screen_id, state["id"], state["psd"], state.get("mode", "overlay"), {"screen": screen, **state}))
    if not state_specs:
        fail("flow.json must contain at least one screen")
    runtime["initial"] = f"{state_specs[0][0]}:default"

    used_state_dirs: dict[str, set[str]] = {}
    state_bounds_indexes: dict[str, dict[str, Any]] = {}

    for screen_id, state_id, psd_rel, mode, spec in state_specs:
        source = (flow_path.parent / psd_rel).resolve()
        if not source.is_file():
            fail(f"missing PSD: {psd_rel}")
        page_dir = output / screen_files[screen_id]["asset_dir"]
        screen_used = used_state_dirs.setdefault(screen_id, set())
        state_dir_name = "default" if state_id == "default" else sanitize_state_dir(state_id, screen_used)
        if state_id == "default":
            screen_used.add("default")
        state_dir = page_dir / state_dir_name
        command = [
            sys.executable,
            str(exporter),
            str(source),
            str(state_dir),
            "--format",
            asset_format,
            "--platform",
            project_config["platform"],
        ]
        if target_width > 0:
            command.extend(["--target-width", str(target_width), "--asset-dpr", str(asset_dpr)])
        if args.force:
            command.append("--force")
        subprocess.run(command, check=True)
        manifest = json.loads((state_dir / "manifest.json").read_text(encoding="utf-8"))
        key = f"{screen_id}:{state_id}"
        current_index = build_bounds_index(manifest.get("layers", []), manifest.get("groups", []))
        state_bounds_indexes[key] = current_index
        base_key = normalize_key(spec.get("base", screen_id)) if mode == "overlay" else ""
        base_index = state_bounds_indexes.get(base_key, {"by_path": {}, "by_name": {}})

        elements: list[dict[str, Any]] = []
        element_specs, element_source = state_element_specs(
            spec.get("screen", spec) if isinstance(spec.get("screen", spec), dict) else {},
            spec,
            mode,
            key,
            trigger_index,
        )
        for element in element_specs:
            if not isinstance(element, dict) or not element.get("id"):
                continue
            bounds = element.get("bounds")
            if not bounds and element.get("layer"):
                bounds = lookup_layer_bounds(
                    element["layer"],
                    current_index,
                    base_index,
                    key,
                    element["id"],
                    lookup_warnings,
                )
            if not isinstance(bounds, list) or len(bounds) != 4:
                continue
            el_record = {
                "id": element["id"],
                "description": element.get("description", element["id"]),
                "bounds": bounds,
                "source": element_source,
            }
            for opt_key in ("type", "placeholder", "inputType", "fontSize", "color", "placeholderColor", "paddingX", "borderRadius", "name"):
                if element.get(opt_key) is not None:
                    el_record[opt_key] = element[opt_key]
            elements.append(el_record)
        element_ids = {element["id"] for element in elements}
        for trigger in sorted(trigger_index.get(key, set())):
            if trigger not in element_ids:
                interaction_gaps.append({
                    "state": key,
                    "trigger": trigger,
                    "reason": "transition has no element with resolvable bounds",
                })
        layers = []
        for layer in manifest.get("layers", []):
            if mode == "overlay" and layer_matches_exclusion(layer, spec.get("excludeLayers", [])):
                continue
            asset = layer.get("asset")
            if not asset:
                continue
            rel_asset = (state_dir / asset).relative_to(output).as_posix()
            enriched = {
                **layer,
                "asset": rel_asset,
                "asset_url": url_path(rel_asset),
            }
            blend = map_blend_mode(layer.get("blend_mode"))
            if blend:
                enriched["css_blend_mode"] = blend
            if "text" in enriched and "semantic_eligible" not in enriched:
                eligible, reason = semantic_eligibility(enriched)
                enriched["semantic_eligible"] = eligible
                if reason:
                    enriched["semantic_ineligible_reason"] = reason
            layers.append(enriched)
        state_record = {
            "title": spec.get("description", key),
            "mode": mode,
            "layers": layers,
            "elements": elements,
            "manifest": (state_dir / "manifest.json").relative_to(output).as_posix(),
        }
        if mode == "overlay":
            state_record["base"] = normalize_key(spec.get("base", screen_id))
        runtime["states"][key] = state_record
        manifest_canvas = manifest.get("canvas")
        if isinstance(manifest_canvas, dict) and manifest_canvas.get("width") and manifest_canvas.get("height"):
            runtime["state_canvas"][key] = {
                "width": int(manifest_canvas["width"]),
                "height": int(manifest_canvas["height"]),
            }

    validate_screen_canvases(screens, runtime["state_canvas"])
    font_result = build_fonts(flow_path, output, project, runtime["states"])
    runtime["fonts"] = font_result["fonts"]
    runtime["fallback_fonts"] = font_result["bundled"]
    runtime["font_stack_policy"] = "exact-first-with-bundled-fallback-always"
    runtime["font_audit"] = font_result["audit"]
    runtime["font_audit"]["psd_required"] = font_scan["required"]
    runtime["font_audit"]["hidden_required"] = font_scan.get("hidden_required", [])
    runtime["font_audit"]["missing_mapping"] = source_audit["missing_mapping"]
    runtime["font_audit"]["missing_source"] = source_audit["missing_source"]
    runtime["font_audit"]["format_mismatches"] = source_audit.get("format_mismatches", [])
    runtime["font_audit"]["scan_errors"] = font_scan["errors"]
    runtime["font_audit"]["unconfigured"] = [item["name"] for item in source_audit["missing_mapping"]]
    runtime["font_audit"]["missing"] = source_audit["missing_source"]

    requested_text_mode = project.get("textMode", "raster")
    font_blockers = bool(
        font_result["audit"]["missing"]
        or font_result["audit"]["unconfigured"]
        or font_result["audit"]["compression_errors"]
    )
    can_use_semantic = requested_text_mode == "semantic" and (not font_blockers or args.allow_missing_fonts)
    runtime["text_mode"] = "semantic" if can_use_semantic else "raster"
    runtime["semantic_font_fallback"] = bool(font_blockers and args.allow_missing_fonts and can_use_semantic)
    project_fonts = project.get("fonts", {}) or {}
    for state in runtime["states"].values():
        for layer in state["layers"]:
            attach_layer_font_stack(layer, runtime["fonts"], font_result["bundled"], project_fonts)

    for transition in data.get("transitions", []):
        if not all(isinstance(transition.get(key), str) for key in ("from", "trigger", "to")):
            continue
        runtime["transitions"].append({
            "from": normalize_key(transition["from"]),
            "trigger": transition["trigger"],
            "to": normalize_key(transition_target(transition, "to")),
            "overlay": transition.get("overlay"),
        })

    (output / "font-audit.json").write_text(json.dumps(runtime["font_audit"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    runtime["interaction_gaps"] = interaction_gaps
    runtime["layer_lookup_warnings"] = lookup_warnings
    runtime["initial_html"] = screen_files[screens[0]["id"]]["html"]
    (output / "flow-build.json").write_text(json.dumps(runtime, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for screen in screens:
        screen_id = screen["id"]
        page_info = screen_files[screen_id]
        page_dir = output / page_info["asset_dir"]
        page_dir.mkdir(parents=True, exist_ok=True)
        local_runtime = page_runtime(
            runtime,
            screen_id,
            page_info,
            screen_files,
            data.get("transitions", []),
            project_config,
        )
        local_runtime["interaction_gaps"] = [
            gap for gap in interaction_gaps if gap.get("state", "").startswith(f"{screen_id}:")
        ]
        write_runtime(page_dir, local_runtime, output / page_info["html"], output)

    for warning in lookup_warnings:
        print(f"[psd-to-h5] warning: {warning}", file=sys.stderr)
    font_gaps = [item["name"] for item in runtime["font_audit"].get("missing_mapping", [])]
    font_gaps += [item["name"] for item in runtime["font_audit"].get("missing_source", [])]
    font_build_errors = [item["name"] for item in runtime["font_audit"].get("compression_errors", []) if item.get("name")]
    font_failures = sorted(set(font_gaps + font_build_errors))
    if font_failures:
        print("[psd-to-h5] FONT INPUT REQUIRED: provide these PSD fonts in project.fonts and fonts/:", file=sys.stderr)
        for name in font_failures:
            print(f"  - {name}", file=sys.stderr)
    if interaction_gaps:
        print("[psd-to-h5] INTERACTION INPUT REQUIRED: these transitions have no clickable element:", file=sys.stderr)
        for gap in interaction_gaps:
            print(f"  - {gap['state']} -> {gap['trigger']}: {gap['reason']}", file=sys.stderr)
    print(json.dumps({
        "output": str(output),
        "initial_html": runtime["initial_html"],
        "pages": {screen_id: info["html"] for screen_id, info in screen_files.items()},
        "states": len(runtime["states"]),
        "transitions": len(runtime["transitions"]),
        "text_mode": runtime["text_mode"],
        "asset_format": asset_format,
        "missing_fonts": font_failures,
        "hidden_fonts": [item["name"] for item in font_scan.get("hidden_required", [])],
        "missing_font_mappings": runtime["font_audit"].get("unconfigured", []),
        "font_compression_errors": runtime["font_audit"].get("compression_errors", []),
        "interaction_gaps": interaction_gaps,
        "lookup_warnings": lookup_warnings,
    }, ensure_ascii=False))
    if interaction_gaps:
        print("[psd-to-h5] build stopped: add overlay elements or resolvable screen elements for every transition trigger.", file=sys.stderr)
        raise SystemExit(4)
    if font_failures and not args.allow_missing_fonts:
        print("[psd-to-h5] build stopped: provide the listed font files, then run build_flow.py again.", file=sys.stderr)
        raise SystemExit(3)


if __name__ == "__main__":
    main()
