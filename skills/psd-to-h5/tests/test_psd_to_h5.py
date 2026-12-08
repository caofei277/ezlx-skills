#!/usr/bin/env python3
"""Automated regression tests for the psd-to-h5 skill scripts."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_flow
import export_psd
import font_audit
import render_common
import validate_output


def make_fake_type_layer(
    text: str = "Hello",
    transform: tuple[float, ...] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
    runs: list[dict] | None = None,
    run_lengths: list[int] | None = None,
    font_set: list[dict] | None = None,
    paragraph: dict | None = None,
    effects: list | None = None,
    warp: dict | None = None,
):
    if font_set is None:
        font_set = [{"Name": "SourceHanSansCN-Bold"}, {"Name": "Roboto-Medium"}]
    if runs is None:
        runs = [
            {
                "StyleSheet": {
                    "StyleSheetData": {
                        "Font": 0,
                        "FontSize": 20.0,
                        "Leading": 28.0,
                        "Tracking": 100,
                        "FillColor": {"Values": [1.0, 1.0, 0.0, 0.0]},
                    }
                }
            }
        ]
    style_run = {"RunArray": runs}
    if run_lengths is not None:
        style_run["RunLengthArray"] = run_lengths
    return SimpleNamespace(
        kind="type",
        name="title",
        visible=True,
        text=text,
        transform=transform,
        effects=effects or [],
        warp=warp,
        resource_dict={"FontSet": font_set},
        engine_dict={
            "StyleRun": style_run,
            "ParagraphRun": {
                "RunArray": [
                    {
                        "ParagraphSheet": {
                            "Properties": paragraph or {"AutoLeading": 1.2, "FirstLineIndent": 10, "StartIndent": 4, "EndIndent": 6}
                        }
                    }
                ]
            },
        },
    )


class TestRenderCommon(unittest.TestCase):
    def test_sanitize_stem_and_state_dir(self):
        self.assertEqual(render_common.sanitize_stem("100%中奖#活动?v=1"), "100-中奖-活动-v=1")
        self.assertEqual(render_common.sanitize_stem("index"), "index-page")
        used: set[str] = set()
        self.assertEqual(render_common.sanitize_state_dir("../弹窗#1", used), "弹窗-1")
        self.assertEqual(render_common.sanitize_state_dir("../弹窗#1", used), "弹窗-1-2")

    def test_infer_font_weight_consistency(self):
        self.assertEqual(render_common.infer_font_weight("SourceHanSansCN-Thin"), 100)
        self.assertEqual(render_common.infer_font_weight("SourceHanSansCN-ExtraLight"), 200)
        self.assertEqual(render_common.infer_font_weight("SourceHanSansCN-Light"), 300)
        self.assertEqual(render_common.infer_font_weight("SourceHanSansCN-Regular"), 400)
        self.assertEqual(render_common.infer_font_weight("SourceHanSansCN-Medium"), 500)
        self.assertEqual(render_common.infer_font_weight("PingFangSC-Semibold"), 600)
        self.assertEqual(render_common.infer_font_weight("SourceHanSansCN-Bold"), 700)
        self.assertEqual(render_common.infer_font_weight("SourceHanSansCN-Heavy"), 800)
        self.assertEqual(render_common.infer_font_weight("NotoSans-Black"), 900)
        self.assertEqual(render_common.infer_font_weight("RegularFont", faux_bold=True), 700)

    def test_blend_mode_mapping(self):
        self.assertEqual(render_common.map_blend_mode("BlendMode.MULTIPLY"), "multiply")
        self.assertEqual(render_common.map_blend_mode("BlendMode.SOFT_LIGHT"), "soft-light")
        self.assertIsNone(render_common.map_blend_mode("BlendMode.NORMAL"))
        self.assertIsNone(render_common.map_blend_mode("BlendMode.PASS_THROUGH"))

    def test_semantic_eligibility(self):
        self.assertEqual(render_common.semantic_eligibility({"text": "Hi"}), (True, None))
        self.assertEqual(render_common.semantic_eligibility({"text": "Hi", "effects": ["Stroke"]}), (False, "has-layer-effects"))
        self.assertEqual(render_common.semantic_eligibility({"text": "Hi", "has_warp": True}), (False, "has-text-warp"))
        self.assertEqual(render_common.semantic_eligibility({"text": "Hi", "rotation_deg": 15.0}), (False, "has-rotation"))

    def test_stage_css_uses_cqw_and_omits_card_for_pc(self):
        pc_css = render_common.build_stage_css(
            width=1440, height=900, max_stage_width=1440, min_viewport_width=1024,
            center=True, platform="pc", prefix="flow",
        )
        self.assertIn("container-type: inline-size", pc_css)
        self.assertIn("100cqw / var(--design-width)", pc_css)
        self.assertIn("calc(var(--half-leading, 0) * -1 * var(--u))", pc_css)
        self.assertNotIn("border-radius: 12px", pc_css)

        mobile_css = render_common.build_stage_css(
            width=750, height=1630, max_stage_width=750, min_viewport_width=320,
            center=True, platform="mobile", prefix="flow",
        )
        self.assertIn("border-radius: 12px", mobile_css)


class TestExportPsdFixes(unittest.TestCase):
    def test_transform_scaled_line_height_indents_and_letter_spacing(self):
        # 10x uniform transform scale: font_size=200, line_height=280, letter_spacing stays 0.1em!
        layer = make_fake_type_layer(text="第一行\r第二行", transform=(10.0, 0.0, 0.0, 10.0, 0.0, 0.0))
        layout = export_psd.text_layout(layer, layer.text)
        styles = export_psd.text_styles(layer)
        self.assertEqual(layout["line_height"], 280.0)
        self.assertEqual(layout["first_line_indent"], 100.0)
        self.assertEqual(layout["start_indent"], 40.0)
        self.assertEqual(layout["end_indent"], 60.0)
        self.assertEqual(styles[0]["font_size"], 200.0)
        self.assertEqual(styles[0]["line_height"], 280.0)
        self.assertAlmostEqual(styles[0]["letter_spacing"], 0.1, places=5)

    def test_multi_run_rich_text_extraction(self):
        runs = [
            {"StyleSheet": {"StyleSheetData": {"Font": 0, "FontSize": 24.0, "FillColor": {"Values": [1, 1, 0, 0]}}}},
            {"StyleSheet": {"StyleSheetData": {"Font": 1, "FontSize": 48.0, "FillColor": {"Values": [1, 0, 0, 1]}}}},
        ]
        layer = make_fake_type_layer(text="¥99.00", runs=runs, run_lengths=[1, 5])
        extracted = export_psd.text_runs(layer, layer.text)
        self.assertEqual(len(extracted), 2)
        self.assertEqual(extracted[0]["text"], "¥")
        self.assertEqual(extracted[0]["font_family"], "SourceHanSansCN-Bold")
        self.assertEqual(extracted[0]["font_size"], 24.0)
        self.assertEqual(extracted[1]["text"], "99.00")
        self.assertEqual(extracted[1]["font_family"], "Roboto-Medium")
        self.assertEqual(extracted[1]["font_weight"], 500)
        self.assertEqual(extracted[1]["color"], "#0000ff")

    def test_identical_adjacent_runs_merge_to_single_run(self):
        same = {"StyleSheet": {"StyleSheetData": {"Font": 0, "FontSize": 24.0, "FillColor": {"Values": [1, 0, 0, 0]}}}}
        layer = make_fake_type_layer(text="第一行\r第二行", runs=[same, same], run_lengths=[4, 3])
        extracted = export_psd.text_runs(layer, layer.text)
        self.assertEqual(len(extracted), 1)
        self.assertEqual(extracted[0]["text"], "第一行\r第二行")

    def test_count_rendered_lines_merges_intra_glyph_gaps(self):
        # Simulate character "三": 3 thin horizontal bars separated by 4px gaps (font_size=40 -> min_gap=9px).
        img = Image.new("RGBA", (60, 120), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rectangle((10, 10, 50, 14), fill=(0, 0, 0, 255))
        draw.rectangle((10, 19, 50, 23), fill=(0, 0, 0, 255))
        draw.rectangle((10, 28, 50, 32), fill=(0, 0, 0, 255))
        self.assertEqual(export_psd.count_rendered_lines(img, font_size=40.0), 1)
        # Add a genuine second line 25px below.
        draw.rectangle((10, 60, 50, 80), fill=(0, 0, 0, 255))
        self.assertEqual(export_psd.count_rendered_lines(img, font_size=40.0), 2)

    def test_walk_layers_consolidates_clipping_children(self):
        base = SimpleNamespace(name="avatar-mask", kind="shape", visible=True, clipping=False, effects=[])
        photo = SimpleNamespace(name="avatar-photo", kind="pixel", visible=True, clipping=True, effects=[])
        label = SimpleNamespace(name="username", kind="type", visible=True, clipping=False, effects=[])
        yielded = list(export_psd.walk_layers([base, photo, label]))
        self.assertEqual([item[0].name for item in yielded], ["avatar-mask", "username"])
        self.assertEqual([c.name for c in yielded[0][3]], ["avatar-photo"])

    def test_transparent_drop_shadow_synthesis(self):
        class DropShadow:
            enabled = True
            opacity = 60.0
            size = 8.0
            choke = 0.0
            distance = 6.0
            angle = 90.0
            layer_knocks_out = True
            color = {b"Rd  ": 0.0, b"Grn ": 0.0, b"Bl  ": 0.0}

        layer = SimpleNamespace(effects=[DropShadow()])
        self.assertGreaterEqual(export_psd.effect_padding(layer), 22)
        isolated = Image.new("RGBA", (80, 80), (0, 0, 0, 0))
        ImageDraw.Draw(isolated).rectangle((25, 25, 55, 55), fill=(255, 100, 50, 255))
        rendered = export_psd.synthesize_outer_effects(isolated, layer)
        # Corners stay 100% transparent (no baked background!)
        self.assertEqual(rendered.getpixel((0, 0))[3], 0)
        # Shadow appears below the rectangle (angle=90 -> dy=+6)
        self.assertGreater(rendered.getpixel((40, 60))[3], 0)
        # Original foreground stays intact
        self.assertEqual(rendered.getpixel((40, 40)), (255, 100, 50, 255))

    def test_save_layer_asset_auto_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp)
            big_opaque = Image.new("RGBA", (300, 300), (120, 180, 200, 255))
            rel1, fmt1 = export_psd.save_layer_asset(big_opaque, assets, "bg", 0, "auto")
            self.assertEqual(fmt1, "webp")
            self.assertTrue((assets / Path(rel1).name).is_file())

            icon_alpha = Image.new("RGBA", (300, 300), (120, 180, 200, 0))
            rel2, fmt2 = export_psd.save_layer_asset(icon_alpha, assets, "icon", 1, "auto")
            self.assertEqual(fmt2, "png")
            self.assertTrue((assets / Path(rel2).name).is_file())


class TestFontAuditAndFlowBuilder(unittest.TestCase):
    def test_hidden_layers_do_not_pollute_visible_walk(self):
        vis = SimpleNamespace(name="vis", kind="type", visible=True, clipping=False, effects=[])
        hid = SimpleNamespace(name="hid", kind="type", visible=False, clipping=False, effects=[])
        hid_group = [SimpleNamespace(name="nested", kind="type", visible=True, clipping=False, effects=[])]
        eff_child = [SimpleNamespace(name="in_effect_grp", kind="type", visible=True, clipping=False, effects=[])]

        class FakeGroup(list):
            kind = "group"
            visible = False
            clipping = False
            effects = []
            name = "g"

        class FakeEffectGroup(list):
            kind = "group"
            visible = True
            clipping = False
            effects = [SimpleNamespace(enabled=True)]
            name = "eg"

        result = list(font_audit.walk_layers([vis, hid, FakeGroup(hid_group), FakeEffectGroup(eff_child)]))
        vis_map = {layer.name: v for layer, v in result}
        self.assertTrue(vis_map["vis"])
        self.assertFalse(vis_map["hid"])
        self.assertFalse(vis_map["nested"])
        self.assertFalse(vis_map["in_effect_grp"])

    def test_collect_font_text_per_font_and_multi_run(self):
        states = {
            "home:default": {
                "layers": [
                    {
                        "text": "¥99",
                        "font_family": "FontA",
                        "text_runs": [
                            {"text": "¥", "font_family": "FontA"},
                            {"text": "99", "font_family": "FontB"},
                        ],
                    }
                ]
            }
        }
        required, per_font, _ = build_flow.collect_font_text(states)
        self.assertEqual(required, {"FontA", "FontB"})
        self.assertEqual(per_font["FontA"], "¥")
        self.assertEqual(per_font["FontB"], "9")

    def test_bounds_lookup_path_group_and_collision_warning(self):
        layers = [
            {"name": "关闭", "path": ["头部", "关闭"], "bounds": [10, 10, 40, 40]},
            {"name": "关闭", "path": ["弹窗", "关闭"], "bounds": [680, 20, 720, 60]},
        ]
        groups = [
            {"name": "立即购买", "path": ["底部栏", "立即购买"], "bounds": [50, 1400, 700, 1500]},
        ]
        idx = build_flow.build_bounds_index(layers, groups)
        empty = {"by_path": {}, "by_name": {}}
        warnings: list[str] = []
        # Exact path lookup -> no collision warning
        self.assertEqual(build_flow.lookup_layer_bounds("弹窗/关闭", idx, empty, "p:d", "close", warnings), [680, 20, 720, 60])
        self.assertEqual(warnings, [])
        # Group lookup -> resolves group bounds!
        self.assertEqual(build_flow.lookup_layer_bounds("立即购买", idx, empty, "p:d", "buy", warnings), [50, 1400, 700, 1500])
        # Ambiguous bare name -> resolves and warns
        self.assertEqual(build_flow.lookup_layer_bounds("关闭", idx, empty, "p:d", "close2", warnings), [680, 20, 720, 60])
        self.assertEqual(len(warnings), 1)


class TestEndToEndAndDiff(unittest.TestCase):
    def test_end_to_end_psd_flow_and_diff_preview(self):
        from psd_tools import PSDImage
        from psd_tools.api.layers import PixelLayer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            psd_path = root / "home.psd"
            psd = PSDImage.new("RGB", (200, 300), color=(255, 255, 255))
            card = Image.new("RGBA", (120, 80), (40, 120, 240, 255))
            layer = PixelLayer.frompil(card, psd, top=100, left=40)
            layer.name = "cta-btn"
            psd.append(layer)
            psd.save(psd_path)

            # Standalone export test (--format webp + --target-width + --asset-dpr)
            standalone_out = root / "standalone"
            subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "export_psd.py"),
                    str(psd_path), str(standalone_out),
                    "--format", "webp", "--target-width", "100", "--asset-dpr", "2",
                ],
                check=True, capture_output=True, text=True,
            )
            standalone_val = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "validate_output.py"), str(standalone_out)],
                capture_output=True, text=True,
            )
            self.assertEqual(standalone_val.returncode, 0, msg=standalone_val.stdout + standalone_val.stderr)
            standalone_manifest = json.loads((standalone_out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(standalone_manifest["layers"][0]["asset_format"], "webp")
            self.assertEqual(standalone_manifest["canvas"]["width"], 100)
            self.assertEqual(standalone_manifest["canvas"]["height"], 150)
            self.assertEqual(standalone_manifest["canvas"]["color_mode"], "RGB")
            self.assertEqual(standalone_manifest["warnings"], [])
            self.assertEqual(standalone_manifest["layers"][0]["bounds"], [20, 50, 80, 90])

            # Flow build test with overlay + sanitized URL-unsafe title & overlay ID
            overlay_psd_path = root / "modal.psd"
            overlay_psd = PSDImage.new("RGB", (200, 300), color=(255, 255, 255))
            close_img = Image.new("RGBA", (30, 30), (220, 50, 50, 255))
            close_layer = PixelLayer.frompil(close_img, overlay_psd, top=20, left=150)
            close_layer.name = "close-btn"
            overlay_psd.append(close_layer)
            overlay_psd.save(overlay_psd_path)

            proj = root / "proj"
            subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "init_project.py"), str(proj), "--design-width", "200", "--design-height", "300", "--psd", str(psd_path)],
                check=True, capture_output=True, text=True,
            )
            flow_path = proj / "flow.json"
            flow = json.loads(flow_path.read_text(encoding="utf-8"))
            flow["screens"][0]["title"] = "首页#100%"
            flow["screens"][0]["elements"] = [{"id": "click-cta", "layer": "cta-btn", "description": "点击按钮"}]
            flow["screens"][0]["overlays"] = [
                {
                    "id": "弹窗#100%",
                    "psd": str(overlay_psd_path),
                    "description": "测试弹层",
                    "elements": [{"id": "close-modal", "layer": "close-btn", "description": "关闭弹窗"}],
                }
            ]
            flow["transitions"] = [
                {"from": "home", "trigger": "click-cta", "to": "home", "overlay": "弹窗#100%"},
                {"from": "home#弹窗#100%", "trigger": "close-modal", "to": "home"},
            ]
            flow_path.write_text(json.dumps(flow, ensure_ascii=False, indent=2), encoding="utf-8")

            subprocess.run([sys.executable, str(SCRIPTS_DIR / "validate_flow.py"), str(flow_path), "--strict"], check=True, capture_output=True, text=True)
            subprocess.run([sys.executable, str(SCRIPTS_DIR / "build_flow.py"), str(flow_path)], check=True, capture_output=True, text=True)
            val = subprocess.run([sys.executable, str(SCRIPTS_DIR / "validate_output.py"), str(proj / "output")], capture_output=True, text=True)
            self.assertEqual(val.returncode, 0, msg=val.stdout + val.stderr)

            # Verify sanitized HTML name, overlay asset path, and resolved element bounds
            build_meta = json.loads((proj / "output" / "flow-build.json").read_text(encoding="utf-8"))
            self.assertNotIn("#", build_meta["initial_html"])
            self.assertNotIn("%", build_meta["initial_html"])
            self.assertNotIn("_project_config", build_meta)
            self.assertEqual(build_meta["states"]["home:default"]["elements"][0]["bounds"], [40, 100, 160, 180])
            overlay_state = build_meta["states"]["home:弹窗#100%"]
            self.assertEqual(overlay_state["elements"][0]["bounds"], [150, 20, 180, 50])
            self.assertNotIn("#", overlay_state["layers"][0]["asset"])
            self.assertNotIn("%", overlay_state["layers"][0]["asset"])

            # Test diff_preview.py on identical and modified screenshots
            preview_png = proj / "output" / build_meta["pages"]["home"]["asset_dir"] / "default" / "preview.png"
            manifest_json = preview_png.with_name("manifest.json")
            diff_ok = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "diff_preview.py"), str(preview_png), str(preview_png), "--manifest", str(manifest_json)],
                capture_output=True, text=True,
            )
            self.assertEqual(diff_ok.returncode, 0, msg=diff_ok.stdout + diff_ok.stderr)
            ok_report = json.loads(diff_ok.stdout)
            self.assertTrue(ok_report["passed"])
            self.assertEqual(ok_report["changed_pixel_ratio"], 0.0)

            # Paint a mismatch over cta-btn and verify attribution
            altered = Image.open(preview_png).convert("RGB")
            ImageDraw.Draw(altered).rectangle((40, 100, 160, 180), fill=(255, 0, 0))
            altered_path = root / "altered.png"
            altered.save(altered_path)
            diff_fail = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "diff_preview.py"),
                    str(preview_png), str(altered_path),
                    "--manifest", str(manifest_json),
                    "--out-dir", str(proj / "review"),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(diff_fail.returncode, 1)
            fail_report = json.loads(diff_fail.stdout)
            self.assertFalse(fail_report["passed"])
            self.assertEqual(fail_report["top_mismatched_layers"][0]["name"], "cta-btn")
            self.assertTrue(Path(fail_report["artifacts"]["diff_heatmap"]).is_file())
            self.assertTrue(Path(fail_report["artifacts"]["side_by_side"]).is_file())

    def test_validate_output_rejects_interaction_gaps_and_missing_fonts(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            failures: list[str] = []
            validate_output.check_flow_fonts_and_interactions(
                out,
                {
                    "text_mode": "semantic",
                    "interaction_gaps": [{"state": "a:default", "trigger": "btn", "reason": "missing"}],
                    "fonts": {"MyFont": {"woff2": "fonts/missing.woff2", "woff": "fonts/missing.woff"}},
                    "font_audit": {"missing": [{"name": "OtherFont"}]},
                },
                failures,
            )
            self.assertTrue(any("interaction" in f for f in failures))
            self.assertTrue(any("missing.woff2" in f for f in failures))
            self.assertTrue(any("font source file" in f for f in failures))


class TestV2Upgrades(unittest.TestCase):
    def test_solid_fill_and_placeholder_detection_and_html_div(self):
        from PIL import Image

        solid = Image.new("RGBA", (800, 600), (221, 221, 221, 255))
        self.assertEqual(export_psd.inspect_solid_fill(solid), "#dddddd")

        transparent_corner = solid.copy()
        transparent_corner.putpixel((0, 0), (221, 221, 221, 0))
        self.assertIsNone(export_psd.inspect_solid_fill(transparent_corner))

        black_block = Image.new("RGBA", (300, 120), (0, 0, 0, 255))
        self.assertEqual(
            export_psd.detect_placeholder_hint(black_block, [0, 0, 300, 120], "shape"),
            "large-solid-black-region",
        )
        small_black = Image.new("RGBA", (30, 30), (0, 0, 0, 255))
        self.assertIsNone(export_psd.detect_placeholder_hint(small_black, [0, 0, 30, 30], "shape"))

        html_div = render_common.render_standalone_layer_html(
            {
                "name": "背景",
                "kind": "pixel",
                "bounds": [0, 0, 750, 1000],
                "opacity": 255,
                "rendered_opacity": True,
                "asset": "assets/0000-layer.png",
                "solid_color": "#dddddd",
                "css_background_eligible": True,
            },
            0,
            "semantic",
        )
        self.assertIn('<div class="psd-layer psd-solid"', html_div)
        self.assertIn("background-color:#dddddd;", html_div)

    def test_input_element_css_and_flow_candidates_and_empty_warning(self):
        from PIL import Image
        from psd_tools import PSDImage
        from psd_tools.api.layers import PixelLayer

        css = render_common.build_stage_css(
            width=750,
            height=1334,
            max_stage_width=750,
            min_viewport_width=320,
            center=True,
            platform="mobile",
            prefix="flow",
            include_hotspot=True,
        )
        self.assertIn(".flow-input", css)
        self.assertIn(".flow-text, .flow-hotspot, .flow-input { pointer-events: auto; }", css)
        self.assertIn('.flow-stage[data-overlay="true"] .flow-base-layers .flow-text { pointer-events: none; }', css)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            psd_path = root / "home.psd"
            psd = PSDImage.new("RGB", (750, 1200), color=(221, 221, 221))
            bg_layer = PixelLayer.frompil(Image.new("RGBA", (750, 1200), (221, 221, 221, 255)), psd, top=0, left=0)
            bg_layer.name = "背景"
            search_layer = PixelLayer.frompil(Image.new("RGBA", (550, 56), (255, 255, 255, 255)), psd, top=42, left=174)
            search_layer.name = "搜索栏"
            psd.append(bg_layer)
            psd.append(search_layer)
            psd.save(psd_path)

            proj = root / "proj"
            subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "init_project.py"), str(proj), "--design-width", "750", "--design-height", "1200", "--psd", str(psd_path)],
                check=True, capture_output=True, text=True,
            )
            flow_path = proj / "flow.json"
            flow = json.loads(flow_path.read_text(encoding="utf-8"))
            self.assertIn("canvases", flow["_fontAudit"])
            self.assertEqual(flow["_fontAudit"]["canvases"][0]["width"], 750)
            cands = flow["screens"][0].get("_elementCandidates") or []
            self.assertTrue(any(c["suggestedId"] == "搜索栏" and c["suggestedType"] == "input" for c in cands))

            # Empty elements triggers non-blocking warning in validate_flow
            val_empty = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "validate_flow.py"), str(flow_path), "--strict"],
                capture_output=True, text=True,
            )
            self.assertEqual(val_empty.returncode, 0, msg=val_empty.stdout + val_empty.stderr)
            self.assertIn("no interactive elements", val_empty.stdout)

            # Configure an input element and build
            flow["screens"][0]["elements"] = [
                {
                    "id": "search-input",
                    "type": "input",
                    "bounds": [185, 48, 660, 92],
                    "placeholder": "输入搜索关键词",
                    "description": "商品搜索框",
                }
            ]
            flow_path.write_text(json.dumps(flow, ensure_ascii=False, indent=2), encoding="utf-8")
            subprocess.run([sys.executable, str(SCRIPTS_DIR / "validate_flow.py"), str(flow_path), "--strict"], check=True, capture_output=True, text=True)
            subprocess.run([sys.executable, str(SCRIPTS_DIR / "build_flow.py"), str(flow_path)], check=True, capture_output=True, text=True)

            build_meta = json.loads((proj / "output" / "flow-build.json").read_text(encoding="utf-8"))
            self.assertEqual(build_meta["states"]["home:default"]["elements"][0]["type"], "input")
            page_dir = proj / "output" / build_meta["pages"]["home"]["asset_dir"]
            app_js = (page_dir / "app.js").read_text(encoding="utf-8")
            self.assertIn("element.type === 'input'", app_js)
            self.assertIn("flow-solid", app_js)
            self.assertIn("stage.dataset.overlay", app_js)
            manifest = json.loads((page_dir / "default" / "manifest.json").read_text(encoding="utf-8"))
            bg_records = [l for l in manifest["layers"] if l["name"] == "背景"]
            self.assertTrue(bg_records and bg_records[0].get("css_background_eligible"))
            self.assertEqual(bg_records[0].get("solid_color"), "#dddddd")

    def test_semantic_regions_annotate_snap_and_clean_plate(self):
        import numpy as np
        from PIL import Image, ImageDraw

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Create synthetic 750x200 banner with a white rounded search bar at [174, 42, 727, 97]
            img = Image.new("RGBA", (750, 200), (210, 45, 45, 255))
            draw = ImageDraw.Draw(img)
            draw.rounded_rectangle((174, 42, 726, 96), radius=16, fill=(255, 255, 255, 255))
            # Draw dark placeholder text pixels strictly inside inner box
            draw.rectangle((210, 62, 360, 76), fill=(120, 120, 120, 255))
            preview_path = root / "preview.png"
            img.save(preview_path)

            manifest_path = root / "manifest.json"
            manifest_path.write_text(json.dumps({
                "canvas": {"width": 750, "height": 200},
                "layers": [
                    {"index": 0, "name": "搜索栏", "path": ["top", "搜索栏"], "kind": "smartobject", "bounds": [174, 42, 727, 97], "asset": "assets/0000.png"},
                ],
            }), encoding="utf-8")

            ann_png = root / "annotated.png"
            ann_json = root / "candidates.json"
            res_ann = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "semantic_regions.py"),
                    "annotate", str(manifest_path), str(preview_path),
                    "--out", str(ann_png), "--out-json", str(ann_json),
                ],
                check=True, capture_output=True, text=True,
            )
            ann_data = json.loads(res_ann.stdout)
            self.assertEqual(ann_data["candidate_count"], 1)
            self.assertTrue(ann_png.is_file())
            self.assertTrue(ann_json.is_file())

            # Test snap from a coarse bounding box
            res_snap = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "semantic_regions.py"),
                    "snap", str(preview_path), "--coarse", "160,34,736,106",
                ],
                check=True, capture_output=True, text=True,
            )
            snap_data = json.loads(res_snap.stdout)
            sb = snap_data["snapped_bounds"]
            self.assertLessEqual(abs(sb[0] - 174), 2)
            self.assertLessEqual(abs(sb[1] - 42), 2)
            self.assertLessEqual(abs(sb[2] - 727), 2)
            self.assertLessEqual(abs(sb[3] - 97), 2)
            self.assertEqual(snap_data["fill_color"], "#ffffff")
            self.assertGreater(snap_data["border_radius"], 0)

            # Test clean-plate preserves outer frame and erases interior text
            cleaned_path = root / "cleaned.png"
            ib = snap_data["inner_safe_bounds"]
            subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "semantic_regions.py"),
                    "clean-plate", str(preview_path),
                    "--box", f"{ib[0]},{ib[1]},{ib[2]},{ib[3]}",
                    "--out", str(cleaned_path),
                    "--backup",
                ],
                check=True, capture_output=True, text=True,
            )
            orig_arr = np.asarray(Image.open(preview_path).convert("RGBA"))
            clean_arr = np.asarray(Image.open(cleaned_path).convert("RGBA"))
            # Outer banner pixel untouched
            self.assertTrue(np.array_equal(orig_arr[0:35, :, :], clean_arr[0:35, :, :]))
            # Rounded border row at y=42 untouched
            self.assertTrue(np.array_equal(orig_arr[42, :, :], clean_arr[42, :, :]))
            # Interior text erased to pure white
            self.assertTrue(np.all(clean_arr[65:72, 220:340, :3] == 255))

            # Test clean-plate interp mode on gradient background
            grad = np.zeros((100, 100, 4), dtype=np.uint8)
            for y in range(100):
                grad[y, :, 0] = 100 + y
                grad[y, :, 1] = 150
                grad[y, :, 2] = 200
                grad[y, :, 3] = 255
            grad[40:60, 20:80, :3] = 0  # dark text
            grad_src = root / "grad.png"
            grad_out = root / "grad-clean.png"
            Image.fromarray(grad, "RGBA").save(grad_src)
            subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "semantic_regions.py"),
                    "clean-plate", str(grad_src), "--box", "20,40,80,60",
                    "--mode", "interp", "--out", str(grad_out),
                ],
                check=True, capture_output=True, text=True,
            )
            grad_clean = np.asarray(Image.open(grad_out).convert("RGBA"))
            # Middle row y=50 should be close to 100+50=150 instead of 0
            self.assertGreater(int(grad_clean[50, 50, 0]), 140)


if __name__ == "__main__":
    unittest.main()
