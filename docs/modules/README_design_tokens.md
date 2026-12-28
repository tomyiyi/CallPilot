# Design tokens for a macOS voice app

`design_tokens.py` is the source of truth for SwiftUI and CSS. It runs on Python 3.10+
with the standard library. Only the tests require pytest.

| Theme | Swift namespace | Design |
| --- | --- | --- |
| `liquid_glass` | `ThemeTokens.LiquidGlass` | Cool light surfaces, blue controls, generous radii |
| `swiss_paper` | `ThemeTokens.SwissPaper` | Warm white surfaces, red accent, tight corners |
| `obsidian_pro` | `ThemeTokens.ObsidianPro` | Dark surfaces, bright speaker labels, blue controls |

## Run the CLI

Run from the directory containing `design_tokens.py`. Each command prints one JSON
document to stdout by default. Omit `--theme` or use `--theme all` to select all three themes.

```sh
python3 design_tokens.py dump --theme obsidian_pro
python3 design_tokens.py audit
python3 design_tokens.py export-swift --output /tmp/ThemeTokens.swift
python3 design_tokens.py export-css --theme swiss_paper -o /tmp/theme-tokens.css
```

- `dump` returns an object keyed by theme name, even for a single selection.
- `audit` returns `standard`, `passes`, `total`, `passed`, `failed` and `themes`.
  Each theme includes its counts, a `colors` table of hex values and relative
  luminances, and a `checks` array. Each check refers to color paths in that table.
- Both exports return `themes`, `filename` and the source string in `content` by
  default. With `-o PATH` or `--output PATH`, the command writes UTF-8 source
  directly to the given path, replacing an existing file, and reports `path`
  in place of `content`. The parent directory must exist. Export order is
  deterministic and the output contains no timestamps.

Exit code **0** means success, **1** means the audit found contrast failures,
and **2** means an argument, color or file error. Errors use `{"error": "..."}`.
Use `--help` for plain-text usage.

### Stream audit checks in CI

Use `audit --format jsonl` for one JSON object per contrast pair. The default
`--format json` keeps the full report with totals.

```sh
python3 design_tokens.py audit --format jsonl > /tmp/contrast.jsonl
python3 design_tokens.py audit --theme swiss_paper --format jsonl
```

The auditor checks one theme at a time so it can recommend a shared color
across surfaces. It flushes each line to stdout, with 72 lines per theme and
216 for all themes. There is no header or summary line.

Each record contains `standard`, `theme`, `foreground`, `background`, `usage`,
`ratio`, `minimum` and `passes`. The two token paths also have matching
`_hex` and `_luminance` fields, so each line can be processed independently.
Failed checks include `suggestion`. The command emits all checks before
returning **1** if any failed. An invalid override produces one JSON error
line and exits with **2**. When piping through another command in Bash or
Zsh, use `set -o pipefail` to preserve the audit failure in CI.

## What the audit checks

Each theme has five backgrounds in `surfaces` — `canvas`, `sidebar`, `card`,
`recessed` and `elevated`. The seven fills are `accent` and the six colors in
`semantic` — `ok`, `warn`, `danger`, `caller`, `ai` and `human`.

| Foreground | Backgrounds | Usage | AA minimum | Checks per theme |
| --- | --- | --- | ---: | ---: |
| `text.primary`, `text.secondary`, `text.muted` | All surfaces | Normal | 4.5 | 15 |
| Accent and semantic colors as text or icons | All surfaces | Normal | 4.5 | 35 |
| `text.on_fill` for control and badge labels | All seven fills | Normal | 4.5 | 7 |
| `text.timer` with timer typography | All surfaces | Large | 3.0 | 5 |
| `borders.hairline.color`, `borders.focus.color` | All surfaces | UI | 3.0 | 10 |

There are **72 checks per theme**, or **216** in total. Use the timer color
only with the large timer style. The auditor applies 4.5 if that style drops
below 24 logical units, keeping the 24 CSS px large-text cutoff across both
exports. All general-purpose text uses 4.5 regardless of size.

The calculator accepts opaque `#RGB` and `#RRGGBB`. It divides each channel
by 255, linearizes sRGB at the 0.04045 breakpoint, and uses luminance weights
0.2126, 0.7152 and 0.0722. The ratio is
`(lighter + 0.05) / (darker + 0.05)`. Pass/fail decisions use the unrounded
ratio. See WCAG 2.1 [text contrast](https://www.w3.org/TR/WCAG21/#contrast-minimum)
and [non-text contrast](https://www.w3.org/TR/WCAG21/#non-text-contrast).

These checks cover the listed token combinations. Shadows are decorative.
The glass palette represents final opaque surface colors. If a view uses live
vibrancy, transparency or imagery, test the composited colors against the
actual backdrops. The token report alone cannot establish app-wide compliance.

### Try a change and verify the fix

Pass one or more quoted `--set PATH=HEX` arguments to override colors in memory
for an audit. This example intentionally fails and exits with code 1.

```sh
python3 design_tokens.py audit --theme liquid_glass --set 'text.muted=#FFF'
```

One of the failing checks looks like this.

```json
{
  "foreground": "text.muted",
  "background": "surfaces.canvas",
  "usage": "normal",
  "ratio": 1.1167135849811667,
  "minimum": 4.5,
  "passes": false,
  "suggestion": {
    "scope": "token",
    "color": "#656565",
    "ratio": 5.219703518347448
  }
}
```

The auditor tries progressively stronger mixes toward black and white in
8-bit sRGB, measuring each quantized candidate. A `token` suggestion passes
every check involving the changed foreground, including its uses as a fill
background, with all other colors held fixed. A `pair` suggestion is verified
only for the stated check. Use a separate foreground for that placement when
no common candidate is found. Re-audit combined edits together.

```sh
python3 design_tokens.py audit --theme liquid_glass --set 'text.muted=#656565'
```

Overrides do not persist. To ship an edit, update the corresponding `Theme`
in `THEMES`, run the audit again, then regenerate the exports.

## Use the tokens

| Group | Meaning and units |
| --- | --- |
| `typography` | Caption, body, headline, title and timer sizes, numeric weights and line heights |
| `radii` | Small, control, card and window corner radii |
| `borders` | Hairline and focus widths and colors |
| `shadows` | Card, popover and window colors, opacity, blur radii and x/y offsets |
| `motion` | Press, panel and incoming-call springs with response and blend duration in seconds and unitless damping fraction |

### SwiftUI

Add the generated `ThemeTokens.swift` to the macOS app target. The static
namespaces expose sRGB `Color`, `CGFloat` measurements in points, system
`Font` values and spring `Animation` values. The timer uses monospaced digits.
Line heights are separate measurements for layout.

```swift
import SwiftUI

struct CallTimer: View {
    typealias T = ThemeTokens.ObsidianPro
    let elapsed: String

    var body: some View {
        Text(elapsed)
            .font(T.timerFont)
            .foregroundColor(T.textTimer)
            .padding(T.radiusControl)
            .background(T.surfaceCard)
            .cornerRadius(T.radiusCard)
    }
}
```

### CSS

Set `data-theme="swiss_paper"` on an ancestor to select a palette. CSS
uses one pixel per logical point. Shadows are ready for `box-shadow`.
The spring parameters are exported individually for an animation engine.

```css
.call-badge {
  background: var(--semantic-caller);
  color: var(--text-on-fill);
  border-radius: var(--radii-control);
  box-shadow: var(--shadows-card);
  font-size: var(--typography-body-size);
  line-height: var(--typography-body-line-height);
}
```

### Python

```python
from design_tokens import THEMES, audit_theme, contrast_ratio, generate_swift

theme = THEMES["obsidian_pro"]
report = audit_theme(theme, {"text.muted": "#98A7C2"})
assert report["passes"]
ratio = contrast_ratio(theme.semantic["caller"], theme.surfaces["card"])
source = generate_swift([theme])
```

## Verify

```sh
python3 -B -m pytest -q -p no:cacheprovider test_design_tokens.py
```

The suite checks reference sRGB values, AA boundaries, pair coverage, suggested
fixes, JSONL parity with JSON, export determinism and CLI processes with site
packages disabled. On macOS, `swiftc -warnings-as-errors` compiles the combined
SwiftUI export with a sample call badge. It also compiles `swiss_paper` and
`obsidian_pro` separately with a Swift consumer that references their `Color`,
`CGFloat` and `Animation` members. Compiler tests skip without a macOS Swift toolchain.
