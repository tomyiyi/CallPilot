# CallPilot v3.1 showcase

A self-contained GitHub Pages landing page for CallPilot v3.1, a macOS Bluetooth HFP phone copilot that can route live calls through Gemini Live, Qwen-Omni, Doubao real-time, OpenAI Realtime, or a local fallback.

## Run locally

Open `index.html` directly in a browser, or serve this folder with any static server.

```bash
python3 -m http.server 8000 --directory callpilot-showcase
```

Then visit `http://localhost:8000` and try the simulator, theme switcher, provider failover demo, and Cmd+T controls.

## Verify

The test suite uses Python and pytest only. It checks HTML5 landmarks, accessibility hooks, zero-CDN and zero-remote assets, balanced inline CSS and JavaScript, theme tokens, all interactive IDs and data attributes, the five-provider demo, ten architecture engines, and English/中文 copy integrity.

```bash
pytest -q callpilot-showcase/test_showcase.py
```

The page has no build step, package manager, font download, image request, or JavaScript dependency. The only files needed for the showcase are `index.html`, `test_showcase.py`, and this document.
## Round-2 interaction hardening

The local install control opens an accessible drawer with a one-click copy action for `git clone git@github.com:callpilot/callpilot.git && bash scripts/build_app.sh`. Copy success is announced as `已复制`. The drawer returns focus to its trigger, closes with Escape, and locks background scrolling while open. Visible `:focus-visible` rings cover keyboard Tab navigation, and the CSS includes a dedicated `390px` mobile breakpoint.

