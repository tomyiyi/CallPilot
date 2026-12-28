"""Voice app themes, WCAG 2.1 AA checks and SwiftUI/CSS exports. Python 3.10+."""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Mapping


@dataclass(frozen=True)
class TextStyle:
    size: float
    weight: int
    line_height: float


@dataclass(frozen=True)
class Border:
    width: float
    color: str


@dataclass(frozen=True)
class Shadow:
    color: str
    opacity: float
    radius: float
    x: float
    y: float


@dataclass(frozen=True)
class Spring:
    response: float
    damping_fraction: float
    blend_duration: float


_REQUIRED_ROLES = {
    "surfaces": {"canvas", "sidebar", "card", "recessed", "elevated"},
    "text": {"primary", "secondary", "muted", "timer", "on_fill"},
    "semantic": {"ok", "warn", "danger", "caller", "ai", "human"},
    "borders": {"hairline", "focus"},
}


@dataclass(frozen=True)
class Theme:
    name: str
    surfaces: dict[str, str]
    text: dict[str, str]
    accent: str
    semantic: dict[str, str]
    typography: dict[str, TextStyle]
    radii: dict[str, float]
    borders: dict[str, Border]
    shadows: dict[str, Shadow]
    motion: dict[str, Spring]

    def colors(self) -> dict[str, str]:
        """Opaque colors keyed by the same paths used by the contrast report."""
        # A missing role must not silently reduce the number of audited pairs.
        for group, required in _REQUIRED_ROLES.items():
            missing = required.difference(getattr(self, group))
            if missing:
                raise ValueError(f"missing {group} roles: {', '.join(sorted(missing))}")
        return {
            **{f"surfaces.{k}": v for k, v in self.surfaces.items()},
            **{f"text.{k}": v for k, v in self.text.items()},
            "accent": self.accent,
            **{f"semantic.{k}": v for k, v in self.semantic.items()},
            **{f"borders.{k}.color": v.color for k, v in self.borders.items()},
        }


THEMES = {
    "liquid_glass": Theme(
        name="liquid_glass",
        surfaces=dict(canvas="#ECF3FD", sidebar="#E0EAF8", card="#F7FBFF",
                      recessed="#D8E5F4", elevated="#FFFFFF"),
        text=dict(primary="#112542", secondary="#344D69", muted="#4C617A",
                  timer="#597294", on_fill="#FFFFFF"),
        accent="#0658BD",
        semantic=dict(ok="#066347", warn="#854900", danger="#B3223D",
                      caller="#13599B", ai="#6636A6", human="#00646B"),
        typography=dict(caption=TextStyle(12, 500, 16), body=TextStyle(14, 400, 20),
                        headline=TextStyle(16, 600, 22), title=TextStyle(22, 600, 28),
                        timer=TextStyle(32, 500, 40)),
        radii=dict(small=6, control=10, card=16, window=22),
        borders=dict(hairline=Border(0.5, "#657C98"), focus=Border(2, "#1668C7")),
        shadows=dict(card=Shadow("#112542", 0.08, 6, 0, 2),
                     popover=Shadow("#112542", 0.14, 16, 0, 6),
                     window=Shadow("#112542", 0.20, 30, 0, 12)),
        motion=dict(press=Spring(0.20, 0.78, 0.02), panel=Spring(0.38, 0.84, 0.08),
                    incoming_call=Spring(0.52, 0.72, 0.10)),
    ),
    "swiss_paper": Theme(
        name="swiss_paper",
        surfaces=dict(canvas="#FAF9F6", sidebar="#F2F1ED", card="#FFFFFF",
                      recessed="#EAE8E2", elevated="#FFFEFA"),
        text=dict(primary="#191918", secondary="#42413F", muted="#615E57",
                  timer="#746F66", on_fill="#FFFFFF"),
        accent="#C12814",
        semantic=dict(ok="#196444", warn="#8B4F05", danger="#A32030",
                      caller="#205491", ai="#6D3F91", human="#106364"),
        typography=dict(caption=TextStyle(12, 500, 16), body=TextStyle(14, 400, 20),
                        headline=TextStyle(16, 700, 22), title=TextStyle(24, 700, 30),
                        timer=TextStyle(34, 600, 40)),
        radii=dict(small=1, control=3, card=4, window=8),
        borders=dict(hairline=Border(0.5, "#807E76"), focus=Border(2, "#1F61AB")),
        shadows=dict(card=Shadow("#191918", 0.05, 1, 0, 1),
                     popover=Shadow("#191918", 0.10, 6, 0, 2),
                     window=Shadow("#191918", 0.14, 14, 0, 5)),
        motion=dict(press=Spring(0.16, 1.0, 0.0), panel=Spring(0.26, 0.96, 0.04),
                    incoming_call=Spring(0.34, 0.90, 0.06)),
    ),
    "obsidian_pro": Theme(
        name="obsidian_pro",
        surfaces=dict(canvas="#101218", sidebar="#161922", card="#1B1F2B",
                      recessed="#0A0C11", elevated="#252B38"),
        text=dict(primary="#F2F5FD", secondary="#C6D0E3", muted="#98A7C2",
                  timer="#8092B0", on_fill="#0A0C11"),
        accent="#83B8FF",
        semantic=dict(ok="#55D6A1", warn="#F4BD63", danger="#FF8296",
                      caller="#73BCFF", ai="#C5A1FF", human="#56D5D2"),
        typography=dict(caption=TextStyle(12, 500, 16), body=TextStyle(14, 400, 20),
                        headline=TextStyle(16, 600, 22), title=TextStyle(22, 700, 28),
                        timer=TextStyle(32, 600, 40)),
        radii=dict(small=4, control=6, card=10, window=14),
        borders=dict(hairline=Border(0.5, "#72819A"), focus=Border(2, "#9AAEFF")),
        shadows=dict(card=Shadow("#000000", 0.22, 4, 0, 2),
                     popover=Shadow("#000000", 0.36, 12, 0, 5),
                     window=Shadow("#000000", 0.48, 24, 0, 10)),
        motion=dict(press=Spring(0.18, 0.82, 0.02), panel=Spring(0.32, 0.88, 0.06),
                    incoming_call=Spring(0.46, 0.76, 0.08)),
    ),
}


def hex_to_rgb(color: str) -> tuple[int, int, int]:
    """Parse opaque CSS hex only. Alpha requires a known composited backdrop."""
    if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?", color):
        raise ValueError(f"expected #RGB or #RRGGBB, got {color!r}")
    digits = color[1:]
    if len(digits) == 3:
        digits = "".join(c * 2 for c in digits)
    r, g, b = bytes.fromhex(digits)
    return r, g, b


def srgb_to_linear(channel: float) -> float:
    """Convert a normalized sRGB channel to linear light."""
    if not 0 <= channel <= 1:
        raise ValueError("sRGB channel must be between 0 and 1")
    if channel <= 0.04045:
        return channel / 12.92
    return ((channel + 0.055) / 1.055) ** 2.4


def relative_luminance(color: str) -> float:
    r, g, b = (srgb_to_linear(c / 255) for c in hex_to_rgb(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _ratio(a: float, b: float) -> float:
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


def contrast_ratio(foreground: str, background: str) -> float:
    return _ratio(relative_luminance(foreground), relative_luminance(background))


AA_STANDARD = "WCAG 2.1 AA"
AA_MINIMUM = {"normal": 4.5, "large": 3.0, "ui": 3.0}


def contrast_pairs(theme: Theme) -> Iterable[tuple[str, str, str]]:
    """Yield foreground path, background path and AA usage class."""
    fills = ["accent", *(f"semantic.{k}" for k in theme.semantic)]
    for surface in theme.surfaces:
        bg = f"surfaces.{surface}"
        for role in theme.text:
            if role == "on_fill":
                continue
            large = role == "timer" and theme.typography["timer"].size >= 24
            yield f"text.{role}", bg, "large" if large else "normal"
        for fill in fills:
            yield fill, bg, "normal"
        for border in theme.borders:
            yield f"borders.{border}.color", bg, "ui"
    for fill in fills:
        yield "text.on_fill", fill, "normal"


def _find_replacement(color: str, constraints: list[tuple[float, float]]) -> str | None:
    """Search both tint and shade ramps, checking each quantized sRGB result."""
    rgb = hex_to_rgb(color)
    for step in range(256):
        for end in (0, 255):
            candidate = "#" + "".join(
                f"{round(c + (end - c) * step / 255):02X}" for c in rgb
            )
            luminance = relative_luminance(candidate)
            if all(_ratio(luminance, other) >= minimum for other, minimum in constraints):
                return candidate
    return None


def suggest_foreground(foreground: str, background: str, minimum: float = 4.5) -> str:
    """Return a passing hex color or raise if neither ramp can meet the target."""
    if not 1 <= minimum <= 21:
        raise ValueError("minimum contrast must be between 1 and 21")
    result = _find_replacement(foreground, [(relative_luminance(background), minimum)])
    if result is None:
        raise ValueError("no foreground can meet this minimum on the given background")
    return result


def audit_theme(theme: Theme, overrides: Mapping[str, str] | None = None) -> dict:
    """Audit one theme without mutating it. Override keys are report color paths."""
    colors = theme.colors()
    for path, value in (overrides or {}).items():
        if path not in colors:
            raise ValueError(f"unknown color token: {path}")
        colors[path] = value
    luminance = {k: relative_luminance(v) for k, v in colors.items()}
    checks = []
    constraints: dict[str, list[tuple[float, float]]] = {k: [] for k in colors}
    for fg, bg, kind in contrast_pairs(theme):
        ratio = _ratio(luminance[fg], luminance[bg])
        minimum = AA_MINIMUM[kind]
        # A fill can be a foreground for a label and a background for a button.
        constraints[fg].append((luminance[bg], minimum))
        constraints[bg].append((luminance[fg], minimum))
        checks.append(dict(foreground=fg, background=bg, usage=kind, ratio=ratio,
                           minimum=minimum, passes=ratio >= minimum))

    replacements: dict[str, str | None] = {}
    failures = [check for check in checks if not check["passes"]]
    for check in failures:
        fg, bg = check["foreground"], check["background"]
        if fg not in replacements:
            replacements[fg] = _find_replacement(colors[fg], constraints[fg])
        replacement = replacements[fg]
        scope = "token"
        if replacement is None:
            # Mixed light and dark backdrops may require a contextual color.
            scope = "pair"
            replacement = suggest_foreground(colors[fg], colors[bg], check["minimum"])
        check["suggestion"] = dict(scope=scope, color=replacement,
                                   ratio=contrast_ratio(replacement, colors[bg]))

    return {
        "theme": theme.name,
        "passes": not failures,
        "total": len(checks),
        "passed": len(checks) - len(failures),
        "failed": len(failures),
        "colors": {k: {"hex": v, "luminance": luminance[k]} for k, v in colors.items()},
        "checks": checks,
    }


def audit_themes(themes: Iterable[Theme], overrides: Mapping[str, str] | None = None) -> dict:
    reports = {}
    for theme in themes:
        if theme.name in reports:
            raise ValueError(f"duplicate theme: {theme.name}")
        reports[theme.name] = audit_theme(theme, overrides)
    if not reports:
        raise ValueError("at least one theme is required")
    total = sum(report["total"] for report in reports.values())
    failed = sum(report["failed"] for report in reports.values())
    return dict(standard=AA_STANDARD, passes=failed == 0, total=total,
                passed=total - failed, failed=failed, themes=reports)


_SWIFT_WEIGHTS = {400: "regular", 500: "medium", 600: "semibold", 700: "bold"}


def _pascal(name: str) -> str:
    return "".join("AI" if part == "ai" else part.capitalize() for part in re.split(r"[._]", name))


def _camel(name: str) -> str:
    title = _pascal(name)
    return title[0].lower() + title[1:]


def _swift_color(color: str, opacity: float = 1) -> str:
    r, g, b = hex_to_rgb(color)
    return (f"Color(.sRGB, red: {r} / 255.0, green: {g} / 255.0, blue: {b} / 255.0, "
            f"opacity: {opacity})")


def _swift_members(theme: Theme) -> Iterable[str]:
    for path, color in sorted(theme.colors().items()):
        name = path.replace("surfaces.", "surface.").replace("borders.", "border.")
        yield f"static let {_camel(name)}: Color = {_swift_color(color)}"
    yield ""
    for name, style in sorted(theme.typography.items()):
        key = _camel(name)
        weight = _SWIFT_WEIGHTS[style.weight]
        digits = ".monospacedDigit()" if name == "timer" else ""
        yield f"static let {key}Size: CGFloat = {style.size}"
        yield f"static let {key}LineHeight: CGFloat = {style.line_height}"
        yield f"static let {key}Font: Font = .system(size: {key}Size, weight: .{weight}){digits}"
    yield ""
    for name, radius in sorted(theme.radii.items()):
        yield f"static let radius{_pascal(name)}: CGFloat = {radius}"
    for name, border in sorted(theme.borders.items()):
        yield f"static let border{_pascal(name)}Width: CGFloat = {border.width}"
    yield ""
    for name, shadow in sorted(theme.shadows.items()):
        key = "shadow" + _pascal(name)
        yield f"static let {key}Color: Color = {_swift_color(shadow.color, shadow.opacity)}"
        yield f"static let {key}Radius: CGFloat = {shadow.radius}"
        yield f"static let {key}X: CGFloat = {shadow.x}"
        yield f"static let {key}Y: CGFloat = {shadow.y}"
    yield ""
    for name, spring in sorted(theme.motion.items()):
        yield (f"static let motion{_pascal(name)}: Animation = .spring("
               f"response: {spring.response}, dampingFraction: {spring.damping_fraction}, "
               f"blendDuration: {spring.blend_duration})")


def generate_swift(themes: Iterable[Theme]) -> str:
    """Return one self-contained ThemeTokens.swift source file."""
    lines = ["// Generated by design_tokens.py", "import SwiftUI", "", "enum ThemeTokens {"]
    for theme in sorted(themes, key=lambda t: t.name):
        lines.append(f"    enum {_pascal(theme.name)} {{")
        lines.extend(f"        {member}" if member else "" for member in _swift_members(theme))
        lines.extend(["    }", ""])
    return "\n".join(lines).rstrip() + "\n}\n"


def _css_properties(theme: Theme) -> Iterable[tuple[str, str]]:
    yield from theme.colors().items()
    for name, style in theme.typography.items():
        yield f"typography.{name}.size", f"{style.size}px"
        yield f"typography.{name}.line_height", f"{style.line_height}px"
        yield f"typography.{name}.weight", str(style.weight)
    for name, radius in theme.radii.items():
        yield f"radii.{name}", f"{radius}px"
    for name, border in theme.borders.items():
        yield f"borders.{name}.width", f"{border.width}px"
    for name, shadow in theme.shadows.items():
        r, g, b = hex_to_rgb(shadow.color)
        yield (f"shadows.{name}", f"{shadow.x}px {shadow.y}px {shadow.radius}px "
               f"rgba({r}, {g}, {b}, {shadow.opacity})")
    for name, spring in theme.motion.items():
        yield f"motion.{name}.response", f"{spring.response}s"
        yield f"motion.{name}.damping_fraction", str(spring.damping_fraction)
        yield f"motion.{name}.blend_duration", f"{spring.blend_duration}s"


def generate_css(themes: Iterable[Theme]) -> str:
    """Return selector-scoped CSS, using one CSS pixel per logical point."""
    blocks = []
    for theme in sorted(themes, key=lambda t: t.name):
        lines = [f'[data-theme="{theme.name}"] {{']
        for path, value in sorted(_css_properties(theme)):
            key = path.replace(".", "-").replace("_", "-")
            lines.append(f"  --{key}: {value};")
        blocks.append("\n".join(lines) + "\n}")
    return "\n\n".join(blocks) + "\n"


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("audit", "export-swift", "export-css", "dump"):
        sub = commands.add_parser(command, allow_abbrev=False)
        sub.add_argument("--theme", choices=["all", *sorted(THEMES)], default="all")
        if command == "audit":
            sub.add_argument("--format", choices=("json", "jsonl"), default="json",
                             help="emit a JSON report (default) or one JSON line per pair")
            sub.add_argument("--set", dest="changes", action="append", default=[],
                             metavar="PATH=HEX", help="try a color override, repeatable")
        if command.startswith("export-"):
            sub.add_argument("-o", "--output", type=Path, help="write source to this path")
    return parser.parse_args(argv)


def _stream_audit(themes: Iterable[Theme], changes: Mapping[str, str]) -> int:
    """Buffer one theme for shared-color suggestions, then flush each pair to CI."""
    status = 0
    for theme in themes:
        report = audit_theme(theme, changes)
        if not report["passes"]:
            status = 1
        for check in report["checks"]:
            row = {"standard": AA_STANDARD, "theme": theme.name, **check}
            for role in ("foreground", "background"):
                color = report["colors"][check[role]]
                row[f"{role}_hex"] = color["hex"]
                row[f"{role}_luminance"] = color["luminance"]
            print(json.dumps(row, sort_keys=True, allow_nan=False), flush=True)
    return status


def _run(args: argparse.Namespace) -> tuple[dict | None, int]:
    names = sorted(THEMES) if args.theme == "all" else [args.theme]
    themes = [THEMES[name] for name in names]
    if args.command == "dump":
        return {theme.name: asdict(theme) for theme in themes}, 0
    if args.command == "audit":
        changes = {}
        for change in args.changes:
            key, sep, value = change.partition("=")
            if not sep or not key or not value:
                raise ValueError("--set expects PATH=HEX")
            changes[key] = value
        if args.format == "jsonl":
            return None, _stream_audit(themes, changes)
        report = audit_themes(themes, changes)
        return report, 0 if report["passes"] else 1

    if args.command == "export-swift":
        filename, content = "ThemeTokens.swift", generate_swift(themes)
    else:
        filename, content = "theme-tokens.css", generate_css(themes)
    result = {"themes": names, "filename": filename}
    if args.output is None:
        result["content"] = content
    else:
        args.output.write_text(content, encoding="utf-8", newline="\n")
        result["path"] = str(args.output)
    return result, 0


def main(argv: list[str] | None = None) -> int:
    try:
        result, status = _run(_parse_args(argv))
    except (ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    if result is not None:
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
