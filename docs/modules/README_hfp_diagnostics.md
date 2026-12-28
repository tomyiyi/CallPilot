# Bluetooth HFP audio path and loopback diagnostics

`hfp_diagnostics.py` checks the macOS side of an iPhone Hands-Free Profile (HFP) call. It runs on Python 3.10+ using only the standard library. The test runner needs pytest. The suite never initiates a call, changes Bluetooth settings, prompts for permission or records audio.

## Run a pre-flight

```sh
python3 hfp_diagnostics.py --quick --json
python3 hfp_diagnostics.py
python3 hfp_diagnostics.py --json --proxy-host 127.0.0.1 --proxy-port 10808 --timeout 1
python3 hfp_diagnostics.py --help
```

- The TCP check opens and closes a socket. Success confirms a listener. Timeouts and refused connections fail. A local permission restriction produces an unknown result with `proxy_probe_blocked`. Tunnel authentication, routing and upstream service health are outside this check.
- Supply the calling app's microphone state with `--mic granted`, `--mic denied` or `--mic unknown`. In Swift, use `AVCaptureDevice.authorizationStatus(for: .audio)`. Map authorized to granted, denied or restricted to denied, and undetermined to unknown. The Python process defaults to unknown because access is app-specific.
- Full mode takes one `/usr/sbin/system_profiler -json SPBluetoothDataType SPAudioDataType` snapshot. The parser accepts Sonoma and Sequoia layouts with direct or nested connection groups, named `_items` sections and `devices_list` entries. If several phones are connected, use `--phone "Test iPhone"` to select an exact name, ignoring case. Use `--profile snapshot.json` to replay that JSON format. Keep snapshots local since they can contain device names and addresses.
- The phone check requires a connected, paired HFP phone. Missing pairing or HFP evidence yields `unknown`. A confirmed missing, disconnected, unpaired or unsupported phone fails the check. An unavailable inventory leaves Bluetooth checks unknown. The app can inject its own pairing and profile state.
- The codec check uses the selected phone's active codec and rate. A unique 8 or 16 kHz Bluetooth Core Audio rate with the same device name can fill a missing rate. A rate alone suggests bandwidth and leaves `codec` null. CVSD or 8 kHz warns about muffled speech even when the other field disagrees. mSBC with 16 kHz indicates wideband. Start HFP audio before checking negotiated metadata if macOS omits it while idle.
- Connected AirPods, headsets, speakers and other Bluetooth audio devices can compete for the call route. Disconnect the flagged device types in **System Settings → Bluetooth**, reselect the iPhone call route in the app and retry. Reports omit Bluetooth names, addresses and raw profiler records.

## Quick mode for app startup

Use `--quick --json` or `run_preflight(probes, quick=True)` for the initial banner. The proxy, microphone hook and Bluetooth inventory run concurrently. The macOS adapter requests only `SPBluetoothDataType`. The phone, contention and codec findings all come from that inventory. The codec may be unknown until a full check can read Core Audio.

Quick mode ignores all capture arguments without opening the files and returns `checks.loopback.status` as `skipped`. It cannot be combined with `--generate`. Run a full check with the app's captures before asserting that two-way audio works.

The startup target is under 300 ms. Quick mode allows 170 ms total for the probes and caps the profiler and TCP timeouts at 150 ms each. A shorter `--timeout` still applies to TCP. A stalled callback or profiler yields `unknown` with `quick_timeout`. Completed checks keep their results. A TCP connection that returns a refusal or timeout reports `proxy_unreachable`.

Python startup, OS scheduling and loading an explicit `--profile` file can add time outside the probe budget. Launch the CLI off the SwiftUI main thread. Injected quick-mode callbacks should be thread-safe, bounded and read-only. A late callback may finish after the report returns and its result is discarded.

## Measure a real return

1. Run `python3 hfp_diagnostics.py --generate probe.wav`. The 200 ms reference contains a 120 ms 350–3150 Hz chirp followed by 80 ms of 700 and 1300 Hz tones. Both parts have 5 ms fades.
2. In a controlled test, have the app send the signal through the call path and capture the return. Start the recording timeline at the send instant, preserve leading silence and include the entire return. Use an agreed echo endpoint to measure round-trip time. Play at a safe level.
3. Supply up to five seconds per capture as 16 kHz mono signed PCM16 WAV or headerless little-endian `.pcm`. The CLI reads the app's files without resampling.

```sh
python3 hfp_diagnostics.py --loopback return.wav --json
python3 hfp_diagnostics.py --uplink phone-received.pcm --downlink mac-received.pcm --json
```

For separate directions send the reference each way. Uplink means Mac to phone and downlink means phone to Mac. A silent direction with a confirmed signal on the opposite direction gets `one_way_audio`. A single silent round trip cannot locate the faulty leg. Per-direction delays require aligned send and capture clocks. Passing `probe.wav` itself to `--loopback` is an analyzer self-test with zero delay.

| Metric or issue | Interpretation |
| --- | --- |
| `rms`, `silent` | AC RMS over the whole capture as a fraction of full scale. Empty input or RMS below 0.001 (−60 dBFS) fails. |
| `clipped_frames` | Any sample with absolute value ≥ 32760 warns about clipping. |
| `dc_offset` | Signed mean divided by 32768. Magnitude above 0.03 warns. |
| `correlation` | Absolute normalized chirp correlation. A score below 0.35 fails with `signal_missing`. Incomplete returns fail with `truncated`. |
| `latency_ms` | Offset of the matched chirp from frame zero. Above 300 ms warns. Only the loopback capture measures round-trip latency. |
| `snr_db` | Estimated signal-to-residual power ratio after fitting gain and DC to the aligned signal. Below 15 dB warns. Filtering, resampling, distortion and noise all contribute to the residual. Results are bounded to ±120 dB. |

## SwiftUI pre-flight banner

Read stdout with `--json` even on exit code 1. Completed reports keep `schema_version` 1 and add two top-level fields. Bind the banner style to `banner_level` and display the strings in `remediation_zh` in the supplied order. A Swift decoder can read just these fields.

```swift
struct PreflightBanner: Decodable {
    enum Level: String, Decodable { case ok, warning, blocking }
    let banner_level: Level
    let remediation_zh: [String]
}
```

Chinese tips prioritize proxy, microphone and phone blockers, then audio silence, Bluetooth contention and narrowband fallback. Each category contributes at most one tip. The proxy tip uses the configured port. Only a confirmed one-way fault names the affected direction. An empty list is valid, including for unknown checks. Use the individual check summaries and actions for additional details.

| Overall status | `banner_level` | Exit | Interpretation |
| --- | --- | --- | --- |
| `pass` | `ok` | 0 | All performed checks passed. Skipped checks are neutral. |
| `warn` | `warning` | 0 | At least one check is `warn` or `unknown`, with no failures. |
| `fail` | `blocking` | 1 | At least one check failed. Other warnings remain visible. |

Exit code 2 signals an input error. With `--json`, read the `error` message instead of decoding a banner. The standalone `--generate` operation also has its own response.

The `checks` object contains `proxy`, `microphone`, `phone`, `codec`, `contention` and the supplied capture names. Without captures, `loopback` is skipped. Each entry includes `status`, `summary`, `metrics`, machine-readable `issues` and suggested `actions`. Unavailable measurements are null. This example shows `checks.codec`.

```json
{
  "status": "warn",
  "summary": "CVSD, 8000 Hz (narrowband fallback, speech may sound muffled).",
  "metrics": {"codec": "CVSD", "sample_rate_hz": 8000, "band": "narrowband", "muffled_risk": true},
  "issues": ["narrowband"],
  "actions": ["Reconnect the iPhone HFP route and verify mSBC at 16 kHz on both ends."]
}
```

## Inject probes and test

The inventory callback returns `Device` objects, the TCP callback accepts host, port and timeout in seconds, and the microphone callback returns `True`, `False` or `None`. Python callers can supply capture sequences directly as signed 16-bit integers or little-endian PCM16 bytes.

```python
from hfp_diagnostics import Device, Probes, generate_test_signal, run_preflight

phone = Device("Test iPhone", "Phone", connected=True, paired=True, hfp=True,
               codec="mSBC", sample_rate_hz=16000)
probes = Probes(inventory=lambda: [phone],
                port=lambda host, port, timeout: True,
                microphone=lambda: True)
samples = [0] * 1600 + generate_test_signal()
report = run_preflight(probes, captures={"loopback": samples})
assert report.status == "pass"
assert report.to_dict()["checks"]["loopback"]["metrics"]["latency_ms"] == 100
startup = run_preflight(probes, quick=True).to_dict()
assert startup["banner_level"] == "ok" and startup["remediation_zh"] == []
```

Run `python3 -m pytest -q test_hfp_diagnostics.py`. Tests use mock probes, seeded synthetic audio and temporary files. They need no hardware, live network or macOS permissions.
