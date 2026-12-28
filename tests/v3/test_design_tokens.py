"""Schema, WCAG reference values, remediation, generated source and CLI tests."""

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path

import pytest

import design_tokens as dt


NAMES = ("liquid_glass", "swiss_paper", "obsidian_pro")
SURFACES = {"canvas", "sidebar", "card", "recessed", "elevated"}
SEMANTIC = {"ok", "warn", "danger", "caller", "ai", "human"}
PAPER = dt.THEMES["swiss_paper"]


@pytest.fixture(params=NAMES)
def theme(request):
    return dt.THEMES[request.param]


def test_theme_registry():
    assert set(dt.THEMES) == set(NAMES)
    assert all(name == value.name for name, value in dt.THEMES.items())
    assert len({theme.accent for theme in dt.THEMES.values()}) == 3


def test_palette_schema(theme):
    assert set(theme.surfaces) == SURFACES
    assert set(theme.semantic) == SEMANTIC
    assert set(theme.text) == {"primary", "secondary", "muted", "timer", "on_fill"}
    assert all(re.fullmatch("#[0-9A-F]{6}", c) for c in theme.colors().values())


def test_typography_scale(theme):
    scale = [theme.typography[k] for k in ("caption", "body", "headline", "title", "timer")]
    assert all(0 < s.size <= s.line_height and s.weight in (400, 500, 600, 700) for s in scale)
    assert all(a.size < b.size for a, b in zip(scale, scale[1:]))
    assert scale[-1].size >= 24


def test_control_geometry(theme):
    radii = [theme.radii[k] for k in ("small", "control", "card", "window")]
    assert radii == sorted(radii) and min(radii) >= 0
    assert 0 < theme.borders["hairline"].width <= 1 < theme.borders["focus"].width


def test_shadow_elevations(theme):
    shadows = [theme.shadows[k] for k in ("card", "popover", "window")]
    assert all(0 < s.opacity <= 1 and dt.hex_to_rgb(s.color) for s in shadows)
    assert 0 < shadows[0].radius < shadows[1].radius < shadows[2].radius


def test_voice_motion_presets(theme):
    assert set(theme.motion) == {"press", "panel", "incoming_call"}
    for spring in theme.motion.values():
        assert 0 < spring.response and 0 < spring.damping_fraction <= 1
        assert 0 <= spring.blend_duration <= spring.response


def test_missing_color_roles_cannot_pass_by_reducing_coverage():
    semantic = dict(PAPER.semantic)
    del semantic["caller"]
    with pytest.raises(ValueError, match="caller"):
        dt.audit_theme(replace(PAPER, semantic=semantic))


@pytest.mark.parametrize("color, rgb", [
    ("#000", (0, 0, 0)), ("#aBc", (170, 187, 204)), ("#00fF80", (0, 255, 128)),
])
def test_parse_hex(color, rgb):
    assert dt.hex_to_rgb(color) == rgb


@pytest.mark.parametrize("color", [
    "", "123456", "#12", "#1234", "#12345", "#112233FF", "#Z04", "#123\n", None,
])
def test_reject_invalid_or_translucent_input(color):
    with pytest.raises(ValueError, match="#RGB"):
        dt.relative_luminance(color)


@pytest.mark.parametrize("channel", [-0.1, 1.1, float("nan"), float("inf")])
def test_invalid_normalized_channels(channel):
    with pytest.raises(ValueError):
        dt.srgb_to_linear(channel)


def test_transfer_function_breakpoint():
    assert dt.srgb_to_linear(0.04045) == 0.04045 / 12.92
    assert dt.srgb_to_linear(0.04046) == ((0.04046 + 0.055) / 1.055) ** 2.4


@pytest.mark.parametrize("color, expected", [
    ("#000", 0), ("#FFF", 1), ("#F00", 0.2126), ("#0F0", 0.7152), ("#00F", 0.0722),
    ("#0A0A0A", 0.003035269835488375), ("#0B0B0B", 0.0033465357638991604),
    ("#808080", 0.21586050011389926), ("#123456", 0.03256466884775973),
])
def test_luminance_reference_vectors(color, expected):
    assert dt.relative_luminance(color) == pytest.approx(expected, abs=1e-14)


def test_ratio_extremes():
    assert dt.contrast_ratio("#fff", "#000") == 21
    assert dt.contrast_ratio("#123", "#112233") == 1


def test_ratio_symmetry():
    assert dt.contrast_ratio("#125", "#abc") == dt.contrast_ratio("#abc", "#125")


def test_reference_ratio():
    assert dt.contrast_ratio("#777", "#fff") == pytest.approx(4.478089453577214, abs=1e-12)


def test_audits_every_declared_foreground_background_pair(theme):
    fills = {"accent"} | {f"semantic.{role}" for role in SEMANTIC}
    normal = fills | {"text.primary", "text.secondary", "text.muted"}
    ui = {"borders.hairline.color", "borders.focus.color"}
    expected = {("text.on_fill", fill, "normal", 4.5) for fill in fills}
    for surface in SURFACES:
        bg = f"surfaces.{surface}"
        expected.update((fg, bg, "normal", 4.5) for fg in normal)
        expected.update((fg, bg, "ui", 3.0) for fg in ui)
        expected.add(("text.timer", bg, "large", 3.0))
    report = dt.audit_theme(theme)
    actual = {(c["foreground"], c["background"], c["usage"], c["minimum"])
              for c in report["checks"]}
    assert actual == expected
    assert len(actual) == len(report["checks"]) == 72


def test_all_builtin_ratios_are_reproducible_and_pass(theme):
    report = dt.audit_theme(theme)
    assert report["passes"] and report["failed"] == 0
    assert report["passed"] == report["total"] == 72
    colors = theme.colors()
    for path, color in colors.items():
        assert report["colors"][path] == {"hex": color, "luminance": dt.relative_luminance(color)}
    for check in report["checks"]:
        measured = dt.contrast_ratio(colors[check["foreground"]], colors[check["background"]])
        assert check["ratio"] == measured >= check["minimum"]
        assert check["passes"] and "suggestion" not in check


def test_overall_summary():
    report = dt.audit_themes(dt.THEMES.values())
    assert report["standard"] == "WCAG 2.1 AA"
    assert report["passes"] and report["passed"] == report["total"] == 216
    assert set(report["themes"]) == set(NAMES)


@pytest.mark.parametrize("themes", [[], [PAPER, PAPER]])
def test_invalid_audit_collections(themes):
    with pytest.raises(ValueError):
        dt.audit_themes(themes)


def find_check(report, fg, bg="surfaces.card"):
    return next(c for c in report["checks"] if c["foreground"] == fg and c["background"] == bg)


@pytest.mark.parametrize("role, color, expected", [
    ("text.primary", "#6F6FBB", 4.5),
    ("text.timer", "#959595", 3.0),
    ("borders.focus.color", "#8989F9", 3.0),
])
def test_never_round_up_to_a_pass(role, color, expected):
    check = find_check(dt.audit_theme(PAPER, {role: color}), role)
    assert check["ratio"] < expected == round(check["ratio"], 2)
    assert not check["passes"]
    assert check["suggestion"]["ratio"] >= expected


def test_large_and_ui_pass_while_normal_fails_for_the_same_color():
    roles = ("text.primary", "text.timer", "borders.hairline.color")
    report = dt.audit_theme(PAPER, dict.fromkeys(roles, "#808080"))
    assert [find_check(report, role)["passes"] for role in roles] == [False, True, True]


def test_smaller_timer_requires_normal_contrast():
    scale = dict(PAPER.typography, timer=dt.TextStyle(14, 400, 20))
    report = dt.audit_theme(replace(PAPER, typography=scale), {"text.timer": "#808080"})
    check = find_check(report, "text.timer")
    assert check["usage"] == "normal" and check["minimum"] == 4.5
    assert not check["passes"]


def test_suggestion_preserves_a_passing_color():
    assert dt.suggest_foreground("#123456", "#FFFFFF") == "#123456"


def test_suggestion_darkens_on_white():
    assert dt.suggest_foreground("#777", "#fff") == "#767676"


def test_suggestion_lightens_on_black():
    assert dt.suggest_foreground("#000", "#000") == "#757575"


def test_suggestion_uses_requested_threshold():
    assert dt.suggest_foreground("#959595", "#fff", 3.0) == "#949494"


@pytest.mark.parametrize("minimum", [0, 22, float("nan"), 21])
def test_invalid_or_unreachable_target(minimum):
    with pytest.raises(ValueError):
        dt.suggest_foreground("#fff", "#777", minimum)


def test_remediation_resolves_all_surfaces_and_keeps_theme_unchanged(theme):
    before = asdict(theme)
    bad = {"text.muted": theme.surfaces["card"]}
    report = dt.audit_theme(theme, bad)
    assert not report["passes"] and report["failed"] == 5 and report["passed"] == 67
    failures = [c for c in report["checks"] if not c["passes"]]
    fixes = {c["suggestion"]["color"] for c in failures}
    assert len(fixes) == 1
    color = fixes.pop()
    for check in failures:
        assert check["suggestion"]["scope"] == "token"
        ratio = dt.contrast_ratio(color, theme.colors()[check["background"]])
        assert check["suggestion"]["ratio"] == ratio >= check["minimum"]
    assert dt.audit_theme(theme, {"text.muted": color})["passes"]
    assert asdict(theme) == before


def test_fill_replacement_also_protects_button_text():
    report = dt.audit_theme(PAPER, {"accent": "#fff"})
    assert not find_check(report, "text.on_fill", "accent")["passes"]
    fix = find_check(report, "accent")["suggestion"]
    assert fix["scope"] == "token"
    assert dt.audit_theme(PAPER, {"accent": fix["color"]})["passes"]


def test_contextual_fix_for_incompatible_backdrops():
    report = dt.audit_theme(PAPER, {"surfaces.canvas": "#000"})
    fix = find_check(report, "text.primary", "surfaces.canvas")["suggestion"]
    assert fix["scope"] == "pair"
    assert dt.contrast_ratio(fix["color"], "#000") >= 4.5
    assert dt.contrast_ratio(fix["color"], PAPER.surfaces["recessed"]) < 4.5


@pytest.mark.parametrize("generate", [dt.generate_swift, dt.generate_css])
def test_output_independent_of_iteration_order(generate):
    themes = list(dt.THEMES.values())
    reordered = [replace(t, surfaces=dict(reversed(list(t.surfaces.items()))),
                         motion=dict(reversed(list(t.motion.items())))) for t in reversed(themes)]
    assert generate(themes) == generate(reordered)
    assert generate(themes).endswith("\n")


def test_swift_namespace_and_single_import():
    source = dt.generate_swift(dt.THEMES.values())
    assert source.count("import SwiftUI") == 1
    assert re.findall(r"enum (\w+)", source) == [
        "ThemeTokens", "LiquidGlass", "ObsidianPro", "SwissPaper",
    ]


def test_swift_color_values_are_exact_srgb(theme):
    source = dt.generate_swift([theme])
    for path, color in theme.colors().items():
        key = path.replace("surfaces.", "surface.").replace("borders.", "border.")
        parts = re.split(r"[._]", key)
        member = parts[0] + "".join("AI" if s == "ai" else s.title() for s in parts[1:])
        r, g, b = dt.hex_to_rgb(color)
        assert (f"static let {member}: Color = Color(.sRGB, red: {r} / 255.0, "
                f"green: {g} / 255.0, blue: {b} / 255.0, opacity: 1)") in source


def test_swift_typography_and_geometry():
    source = dt.generate_swift([PAPER])
    assert "static let bodyFont: Font = .system(size: bodySize, weight: .regular)" in source
    assert "weight: .semibold).monospacedDigit()" in source
    assert "static let titleLineHeight: CGFloat = 30" in source
    assert "static let radiusCard: CGFloat = 4" in source
    assert "static let borderHairlineWidth: CGFloat = 0.5" in source
    assert "static let shadowPopoverY: CGFloat = 2" in source
    assert re.search(r"shadowPopoverColor: Color = .*opacity: 0\.1\)", source)


def test_swift_spring_parameters(theme):
    source = dt.generate_swift([theme])
    for spring in theme.motion.values():
        assert (f"Animation = .spring(response: {spring.response}, "
                f"dampingFraction: {spring.damping_fraction}, "
                f"blendDuration: {spring.blend_duration})") in source


@pytest.fixture(scope="module")
def swift_compiler(tmp_path_factory):
    if sys.platform != "darwin" or not shutil.which("swiftc"):
        pytest.skip("SwiftUI compilation requires a macOS Swift toolchain")
    cache = tmp_path_factory.mktemp("swift-modules")
    return ["swiftc", "-warnings-as-errors", "-emit-object", "-module-cache-path", str(cache)]


def test_compiles_swiftui_with_real_call_view(tmp_path, swift_compiler):
    source = dt.generate_swift(dt.THEMES.values()) + """
    struct CallBadge: View {
        typealias T = ThemeTokens.LiquidGlass
        let active: Bool

        var body: some View {
            Text("00:42")
                .font(T.timerFont)
                .foregroundColor(T.textTimer)
                .padding(T.radiusControl)
                .background(T.surfaceCard)
                .cornerRadius(T.radiusCard)
                .shadow(color: T.shadowCardColor, radius: T.shadowCardRadius,
                        x: T.shadowCardX, y: T.shadowCardY)
                .animation(T.motionIncomingCall, value: active)
        }
    }
    """
    result = subprocess.run(
        [*swift_compiler, "-o", os.devnull, "-"],
        input=source, text=True, capture_output=True, cwd=tmp_path, timeout=120,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("name, namespace", [
    ("swiss_paper", "SwissPaper"), ("obsidian_pro", "ObsidianPro"),
])
def test_swift_export_compiles_with_typed_symbols(tmp_path, swift_compiler, name, namespace):
    tokens = tmp_path / "ThemeTokens.swift"
    cli("export-swift", "--theme", name, "-o", str(tokens))
    # A separate consumer catches missing members, wrong types and file-private access.
    consumer = tmp_path / "TokenConsumer.swift"
    consumer.write_text(f"""
    import SwiftUI

    func checkTokens() {{
        typealias T = ThemeTokens.{namespace}
        let _: [Color] = [
            T.surfaceCanvas, T.surfaceSidebar, T.surfaceCard, T.surfaceRecessed,
            T.surfaceElevated, T.textPrimary, T.textSecondary, T.textMuted, T.textTimer,
            T.textOnFill, T.accent, T.semanticOk, T.semanticWarn, T.semanticDanger,
            T.semanticCaller, T.semanticAI, T.semanticHuman, T.borderFocusColor,
            T.borderHairlineColor, T.shadowCardColor, T.shadowPopoverColor, T.shadowWindowColor
        ]
        let _: [CGFloat] = [
            T.bodySize, T.bodyLineHeight, T.captionSize, T.captionLineHeight,
            T.headlineSize, T.headlineLineHeight, T.timerSize, T.timerLineHeight,
            T.titleSize, T.titleLineHeight, T.radiusSmall, T.radiusControl, T.radiusCard,
            T.radiusWindow, T.borderFocusWidth, T.borderHairlineWidth, T.shadowCardRadius,
            T.shadowCardX, T.shadowCardY, T.shadowPopoverRadius, T.shadowPopoverX,
            T.shadowPopoverY, T.shadowWindowRadius, T.shadowWindowX, T.shadowWindowY
        ]
        let _: [Animation] = [T.motionPress, T.motionPanel, T.motionIncomingCall]
    }}
    """, encoding="utf-8")
    result = subprocess.run(
        [*swift_compiler, "-parse-as-library", tokens.name, consumer.name],
        text=True, capture_output=True, cwd=tmp_path, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert tokens.with_suffix(".o").stat().st_size > 0
    assert consumer.with_suffix(".o").stat().st_size > 0


def test_css_scopes_all_themes():
    source = dt.generate_css(dt.THEMES.values())
    assert re.findall(r'\[data-theme="(\w+)"\] \{', source) == sorted(NAMES)
    assert source.count("}") == 3


def test_css_includes_all_colors_without_duplicate_properties(theme):
    source = dt.generate_css([theme])
    declarations = re.findall(r"^  --([a-z-]+): ([^;]+);$", source, re.MULTILINE)
    assert len(declarations) == len(dict(declarations)) == len(source.splitlines()) - 2
    properties = dict(declarations)
    for path, color in theme.colors().items():
        assert properties[path.replace(".", "-").replace("_", "-")] == color


def test_css_metrics_units_and_shadow():
    source = dt.generate_css([PAPER])
    assert "--typography-title-size: 24px;" in source
    assert "--typography-title-line-height: 30px;" in source
    assert "--typography-title-weight: 700;" in source
    assert "--borders-hairline-width: 0.5px;" in source
    assert "--radii-card: 4px;" in source
    assert "--shadows-popover: 0px 2px 6px rgba(25, 25, 24, 0.1);" in source


def test_css_spring_parameters():
    source = dt.generate_css([PAPER])
    assert "--motion-incoming-call-response: 0.34s;" in source
    assert "--motion-incoming-call-damping-fraction: 0.9;" in source
    assert "--motion-incoming-call-blend-duration: 0.06s;" in source


def cli_stdout(*args, status=0):
    """Run the script with site packages disabled to verify the stdlib CLI."""
    script = (Path(__file__).resolve().parents[2] / "engine" / "design_tokens.py")
    result = subprocess.run([sys.executable, "-I", "-B", "-S", str(script), *args],
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == status, result.stderr or result.stdout[:400]
    assert not result.stderr
    return result.stdout


def cli(*args, status=0):
    return json.loads(cli_stdout(*args, status=status))


def test_dump_cli():
    assert cli("dump") == {k: asdict(v) for k, v in dt.THEMES.items()}


def test_single_theme_dump_cli():
    assert cli("dump", "--theme", PAPER.name) == {PAPER.name: asdict(PAPER)}


def test_audit_cli():
    assert cli("audit") == dt.audit_themes(dt.THEMES.values())


def test_explicit_json_is_the_default():
    assert cli_stdout("audit", "--format", "json") == cli_stdout("audit")


def test_jsonl_matches_every_json_check_with_inline_colors():
    report = cli("audit")
    output = cli_stdout("audit", "--format", "jsonl")
    assert output.endswith("\n")
    rows = [json.loads(line) for line in output.splitlines()]
    assert len(rows) == report["total"] == 216
    expected = [(name, check) for name, theme in report["themes"].items()
                for check in theme["checks"]]
    for row, (name, check) in zip(rows, expected, strict=True):
        assert row["theme"] == name and row["standard"] == report["standard"]
        assert check.items() <= row.items()
        for role in ("foreground", "background"):
            color = report["themes"][name]["colors"][check[role]]
            assert row[f"{role}_hex"] == color["hex"]
            assert row[f"{role}_luminance"] == color["luminance"]


def test_jsonl_filters_theme_and_includes_actionable_failures():
    output = cli_stdout("audit", "--format", "jsonl", "--theme", "swiss_paper",
                        "--set", "text.muted=#FFF", status=1)
    rows = [json.loads(line) for line in output.splitlines()]
    assert len(rows) == 72 and {row["theme"] for row in rows} == {"swiss_paper"}
    failures = [row for row in rows if not row["passes"]]
    assert len(failures) == 5
    for row in failures:
        assert row["foreground"] == "text.muted" and row["foreground_hex"] == "#FFF"
        fix = row["suggestion"]
        assert dt.contrast_ratio(fix["color"], row["background_hex"]) == fix["ratio"] >= 4.5


def test_jsonl_preserves_failure_status_when_last_theme_passes():
    output = cli_stdout("audit", "--format", "jsonl", "--set", "text.primary=#111", status=1)
    rows = [json.loads(line) for line in output.splitlines()]
    assert len(rows) == 216
    assert {row["theme"] for row in rows if not row["passes"]} == {"obsidian_pro"}
    assert rows[-1]["passes"]


def test_jsonl_invalid_override_is_one_error_line():
    output = cli_stdout("audit", "--format", "jsonl", "--set", "accent=#xyz", status=2)
    assert len(output.splitlines()) == 1
    assert "error" in json.loads(output)


def test_audit_cli_changes_and_failure_status():
    result = cli("audit", "--theme", "liquid_glass", "--set", "text.muted=#FFF",
                 "--set", "text.primary=#EEE", status=1)
    assert result["failed"] == 10 and not result["passes"]
    theme = result["themes"]["liquid_glass"]
    assert theme["colors"]["text.primary"]["hex"] == "#EEE"
    assert find_check(theme, "text.muted")["suggestion"]["ratio"] >= 4.5


@pytest.mark.parametrize("command, filename, generate", [
    ("export-swift", "ThemeTokens.swift", dt.generate_swift),
    ("export-css", "theme-tokens.css", dt.generate_css),
])
def test_export_to_json_and_to_file(tmp_path, command, filename, generate):
    inline = cli(command)
    assert inline["themes"] == sorted(NAMES)
    assert inline["filename"] == filename
    assert inline["content"] == generate(dt.THEMES.values())
    output = tmp_path / filename
    response = cli(command, "--theme", PAPER.name, "--output", str(output))
    assert response == {"filename": filename, "themes": [PAPER.name], "path": str(output)}
    assert output.read_bytes() == generate([PAPER]).encode("utf-8")


@pytest.mark.parametrize("args", [
    (), ("unknown",), ("dump", "--theme", "missing"), ("audit", "--set", "text.muted"),
    ("audit", "--set", "text.typo=#000"), ("audit", "--set", "accent=#XXY"),
    ("export-swift", "--bad-option"), ("audit", "--format", "csv"), ("dump", "--format", "jsonl"),
])
def test_cli_error_is_json(args):
    assert cli(*args, status=2)["error"]


def test_cli_unwritable_destination_is_json(tmp_path):
    error = cli("export-css", "-o", str(tmp_path), status=2)
    assert str(tmp_path) in error["error"]
