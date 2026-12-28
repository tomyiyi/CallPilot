"""Pre-flight checks for a macOS HFP call and app-supplied loopback captures."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import heapq
import json
import math
from operator import mul
from pathlib import Path
from queue import Empty, Queue
import re
import socket
import struct
import subprocess
import sys
from threading import Thread
from time import monotonic
from typing import Any, Callable, Mapping, Sequence
import wave


@dataclass
class Check:
    status: str
    summary: str
    metrics: dict[str, Any] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)


@dataclass
class Report:
    checks: dict[str, Check]

    @property
    def status(self) -> str:
        states = {check.status for check in self.checks.values()}
        if "fail" in states:
            return "fail"
        if states.intersection({"warn", "unknown"}):
            return "warn"
        return "pass"

    @property
    def banner_level(self) -> str:
        return {"pass": "ok", "warn": "warning", "fail": "blocking"}[self.status]

    @property
    def remediation_zh(self) -> list[str]:
        """Show blockers first, in a stable order independent of probe completion."""
        issues = {issue for check in self.checks.values() for issue in check.issues}
        tips = []
        if "proxy_unreachable" in issues:
            port = self.checks["proxy"].metrics["port"]
            tips.append(f"启动代理或隧道，确认端口 {port} 正在监听。")
        if "mic_denied" in issues:
            tips.append("在“系统设置 → 隐私与安全性 → 麦克风”中允许 CallPilot 访问。")
        if issues.intersection({"phone_missing", "phone_ineligible", "phone_disconnected"}):
            tips.append("在蓝牙设置中配对并连接 iPhone，确认已启用 HFP 通话。")
        if "one_way_audio" in issues:
            if "one_way_audio" in self.checks["uplink"].issues:
                tips.append("单向无声（上行），请取消麦克风静音并重选 HFP 输入。")
            else:
                tips.append("单向无声（下行），请检查通话音量并重选 HFP 输出。")
        elif "silence" in issues:
            tips.append("检测到静音，请检查麦克风权限和 HFP 输入输出设备。")
        if "bluetooth_contention" in issues:
            if "AirPods" in self.checks["contention"].metrics["types"]:
                tips.append("将 AirPods 放回充电盒，断开其他蓝牙音频设备，再选择 iPhone 通话线路。")
            else:
                tips.append("断开其他蓝牙耳机或音箱，再选择 iPhone 通话线路。")
        if "narrowband" in issues:
            if self.checks["codec"].metrics["codec"] == "CVSD":
                tips.append("重连 iPhone，尝试从 CVSD（8 kHz）切换到 mSBC（16 kHz）。")
            else:
                tips.append("检测到 8 kHz 窄带，请重连 iPhone 并检查 mSBC（16 kHz）。")
        return tips

    def to_dict(self) -> dict[str, Any]:
        return {"schema_version": 1, "status": self.status, "banner_level": self.banner_level,
                "remediation_zh": self.remediation_zh, **asdict(self)}

    def human(self) -> str:
        lines = [f"HFP pre-flight: {self.status.upper()}"]
        for name, check in self.checks.items():
            lines.append(f"  {name} [{check.status}] {check.summary}")
            lines.extend(f"    {action}" for action in check.actions)
        return "\n".join(lines)


@dataclass(frozen=True)
class Device:
    name: str
    kind: str
    connected: bool | None
    paired: bool | None = None
    profiles: str = ""
    hfp: bool | None = None
    codec: str | None = None
    sample_rate_hz: int | None = None


def _first(record: Mapping[str, Any], *keys: str) -> Any:
    return next((record[key] for key in keys if record.get(key) is not None), None)


def _flag(value: Any) -> bool | None:
    text = str(value).strip().casefold()
    if text in {"true", "yes", "1", "attrib_yes", "connected", "paired"}:
        return True
    if text in {"false", "no", "0", "attrib_no", "disconnected", "not paired"}:
        return False
    return None


def _rate(value: Any) -> int | None:
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(k)?(?:hz)?",
                         str(value).strip().replace(",", ""), re.I)
    if not match:
        return None
    hz = float(match[1]) * (1000 if match[2] else 1)
    return int(hz) if hz.is_integer() and 0 < hz <= 768000 else None


def _codec(value: Any) -> str | None:
    # A capability list such as "CVSD, mSBC" doesn't identify the negotiated codec.
    found = set(re.findall(r"\b(msbc|cvsd)\b", str(value).casefold()))
    if found == {"msbc"}:
        return "mSBC"
    if found == {"cvsd"}:
        return "CVSD"
    return None


def inspect_codec(codec: str | None, sample_rate_hz: int | str | None) -> Check:
    """Inspect the active HFP route. A rate alone is evidence, not codec confirmation."""
    active, hz = _codec(codec), _rate(sample_rate_hz)
    narrow = active == "CVSD" or hz == 8000
    expected = {"mSBC": 16000, "CVSD": 8000}
    conflict = active is not None and hz is not None and hz != expected[active]
    band = "narrowband" if narrow else "wideband" if active == "mSBC" or hz == 16000 else "unknown"
    metrics = {"codec": active, "sample_rate_hz": hz, "band": band,
               "muffled_risk": narrow if band != "unknown" else None}
    label = f"{active or 'codec unconfirmed'}, {str(hz) + ' Hz' if hz else 'rate unavailable'}"
    if conflict or narrow:
        issues = []
        if conflict:
            issues.append("codec_rate_mismatch")
        if narrow:
            issues.append("narrowband")
        reason = "codec/rate mismatch" if conflict else "narrowband fallback"
        if narrow:
            reason += ", speech may sound muffled"
        return Check("warn", f"{label} ({reason}).", metrics, issues,
                     ["Reconnect the iPhone HFP route and verify mSBC at 16 kHz on both ends."])
    if band == "wideband":
        return Check("pass", f"{label} (wideband).", metrics)
    return Check("unknown", f"{label}. Cannot determine HFP bandwidth.", metrics,
                 ["codec_unknown"], ["Start the HFP audio session and recheck the active codec and rate."])


def _records(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError("Invalid system_profiler record list")
    return value


def _audio_routes(data: Mapping[str, Any]) -> dict[str, list[Mapping[str, Any]]]:
    routes: dict[str, list[Mapping[str, Any]]] = {}
    for group in _records(data.get("SPAudioDataType", [])):
        for item in _records(group.get("_items", [])):
            transport = str(item.get("coreaudio_device_transport", "")).casefold()
            if "bluetooth" in transport and isinstance(item.get("_name"), str):
                routes.setdefault(item["_name"].casefold(), []).append(item)
    return routes


def _parse_device(name: str, item: Mapping[str, Any], connected: bool | None,
                  routes: Sequence[Mapping[str, Any]]) -> Device:
    kind = " ".join(str(item[k]) for k in ("device_majorType", "device_minorType",
                    "device_major_type", "device_minor_type", "device_type", "kind") if k in item)
    if connected is None:
        connected = _flag(_first(item, "device_connected", "device_isconnected", "device_isConnected", "connected"))
    paired = _flag(_first(item, "device_paired", "device_ispaired", "device_isPaired", "paired"))
    services = _first(item, "profiles", "device_profiles", "device_services", "services")
    profiles = " ".join(map(str, services)) if isinstance(services, list) else str(services or "")
    hfp = _flag(_first(item, "supports_hfp", "hfp"))
    if hfp is None and re.search(r"\bhfp\b|hands[ _-]*free", profiles, re.I):
        hfp = True
    raw_codec = _first(item, "device_active_codec", "active_codec", "device_codec", "codec")
    rate = _rate(_first(item, "device_sample_rate", "device_sampleRate", "sample_rate_hz", "sample_rate"))
    if connected:
        # Avoid borrowing the rate from a built-in device, a peripheral or a stereo route.
        rates = {_rate(route.get("coreaudio_device_srate")) for route in routes}
        voice_rates = rates.intersection({8000, 16000})
        if rate is None and len(voice_rates) == 1:
            rate = voice_rates.pop()
        if raw_codec is None and len(routes) == 1:
            raw_codec = _first(routes[0], "coreaudio_device_codec", "active_codec", "codec")
    return Device(name, kind, connected, paired, profiles, hfp, _codec(raw_codec), rate)


def parse_profiler(data: Mapping[str, Any], *, bluetooth_only: bool = False) -> list[Device]:
    """Read grouped and nested Bluetooth lists, including named _items sections."""
    if not isinstance(data, Mapping) or "SPBluetoothDataType" not in data:
        raise ValueError("Missing Bluetooth inventory")
    routes = {} if bluetooth_only else _audio_routes(data)
    devices = []
    usable = False
    sections = {"device_connected": True, "device_not_connected": False,
                "devices_list": None, "devices": None}

    def visit(records: Any, connected: bool | None = None, in_section: bool = False) -> None:
        nonlocal usable
        for entry in _records(records):
            name = _first(entry, "_name", "device_name")
            # A leaf can have its own scalar device_connected flag. Only descend
            # into containers, never into service, battery or controller metadata.
            groups = [key for key in sections if isinstance(entry.get(key), (dict, list))]
            for key in groups:
                children = entry[key]
                usable = True
                state = sections[key] if sections[key] is not None else connected
                visit([children] if isinstance(children, dict) else children, state, True)
            if groups:
                continue
            if "_items" in entry:
                label = str(name).casefold().replace(" ", "_")
                if label in {"connected", "not_connected"}:
                    label = "device_" + label
                known = label in sections
                usable = usable or known
                state = sections.get(label)
                visit(entry["_items"], connected if state is None else state, in_section or known)
                continue
            if not in_section and not (name and any(k.startswith("device_") for k in entry)):
                continue
            if not entry:
                raise ValueError("Empty Bluetooth record")
            pairs = [(name, entry)] if name is not None else entry.items()
            for device_name, item in pairs:
                if not isinstance(item, dict) or not isinstance(device_name, str):
                    raise ValueError("Invalid Bluetooth device")
                usable = True
                devices.append(_parse_device(device_name, item, connected, routes.get(device_name.casefold(), [])))

    visit(data["SPBluetoothDataType"])
    if not usable:
        raise ValueError("Bluetooth inventory unavailable")
    return devices


QUICK_BUDGET = 0.170  # Reserve time for Python startup, serialization and process exit.
QUICK_PROBE_TIMEOUT = 0.150


def system_profiler(*, quick: bool = False) -> list[Device]:
    command = ["/usr/sbin/system_profiler", "-json", "SPBluetoothDataType"]
    if not quick:
        command.append("SPAudioDataType")
    result = subprocess.run(
        command, capture_output=True, timeout=QUICK_PROBE_TIMEOUT if quick else 12, check=True,
    )
    return parse_profiler(json.loads(result.stdout), bluetooth_only=quick)


def tcp_reachable(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except PermissionError:
        # A sandbox restriction tells us nothing about the listener.
        raise
    except OSError:
        return False


@dataclass(frozen=True)
class Probes:
    inventory: Callable[[], Sequence[Device]] = system_profiler
    port: Callable[[str, int, float], bool] = tcp_reachable
    microphone: Callable[[], bool | None] = lambda: None


def _is_phone(device: Device) -> bool:
    return bool(re.search(r"iphone|\b(?:smart|mobile|cellular)?phone\b", device.kind, re.I)
                or re.search(r"\biphone\b", device.name, re.I))


def _peripheral_type(device: Device) -> str | None:
    if _is_phone(device):
        return None
    description = f"{device.kind} {device.name}".casefold()
    for pattern, label in (
        (r"airpods?", "AirPods"), (r"speaker|soundbar", "speaker"),
        (r"head[ -]?(?:set|phone)|ear[ -]?(?:bud|phone)|hands[ -]?free", "headset"),
        (r"audio[ /_-]*video|\baudio\b", "audio device"),
    ):
        if re.search(pattern, description):
            return label
    if device.hfp or re.search(r"\b(?:hfp|hsp|a2dp)\b|audio sink|hands[ -]?free", device.profiles, re.I):
        return "audio device"
    return None


def detect_contention(devices: Sequence[Device]) -> Check:
    kinds = []
    uncertain = False
    for device in devices:
        kind = _peripheral_type(device)
        if kind and device.connected:
            kinds.append(kind)
        elif kind and device.connected is None:
            uncertain = True
    metrics = {"count": len(kinds), "types": sorted(set(kinds))}
    if kinds:
        labels = ", ".join(metrics["types"])
        return Check("warn", f"{len(kinds)} connected ({labels}) may take the HFP SCO route.",
                     metrics, ["bluetooth_contention"],
                     ["Disconnect those devices in System Settings > Bluetooth or put AirPods in their case.",
                      "Reselect the iPhone call route in the app and reconnect HFP."])
    if uncertain:
        return Check("unknown", "Audio peripheral connection state unavailable.", metrics,
                     ["connection_unknown"], ["Check connected devices in System Settings > Bluetooth."])
    return Check("pass", "No connected competing audio peripherals.", metrics)


def _phone_checks(devices: Sequence[Device], phone_name: str | None) -> tuple[Check, Check]:
    phones = [d for d in devices if _is_phone(d)]
    if phone_name:
        phones = [d for d in phones if d.name.casefold() == phone_name.casefold()]
    eligible = [d for d in phones if d.paired is not False and d.hfp is not False]
    connected = [d for d in eligible if d.connected]
    unavailable = Check("unknown", "No unique active phone route.", issues=["route_unknown"])
    if not eligible:
        code = "phone_ineligible" if phones else "phone_missing"
        return (Check("fail", "No eligible paired HFP phone.", issues=[code],
                      actions=["Pair the iPhone in System Settings > Bluetooth and enable HFP calling."]),
                unavailable)
    if len(connected or eligible) != 1:
        return (Check("unknown", "Multiple possible phone routes.", issues=["phone_ambiguous"],
                      actions=["Select the intended phone with --phone or disconnect the others."]), unavailable)
    phone = (connected or eligible)[0]
    metrics = {"connected": phone.connected, "paired": phone.paired, "hfp": phone.hfp}
    if not phone.connected:
        status, code = ("fail", "phone_disconnected") if phone.connected is False else ("unknown", "phone_state_unknown")
        return (Check(status, "No confirmed phone connection.", metrics, [code],
                      ["Connect the paired iPhone in System Settings > Bluetooth."]), unavailable)
    if phone.paired is None or phone.hfp is None:
        check = Check("unknown", "Phone connected, pairing or HFP support unconfirmed.", metrics,
                      ["phone_unconfirmed"], ["Confirm pairing and Hands-Free support in the app."])
    else:
        check = Check("pass", "Paired HFP phone connected.", metrics)
    return check, inspect_codec(phone.codec, phone.sample_rate_hz)


SAMPLE_RATE = 16_000
CHIRP_FRAMES = 1920
TONE_FRAMES = 1280
MAX_FRAMES = 5 * SAMPLE_RATE
FULL_SCALE = 32768


def generate_test_signal() -> list[int]:
    """200 ms of mono PCM16. The chirp provides a unique timing marker."""
    signal = []
    for length in (CHIRP_FRAMES, TONE_FRAMES):
        for i in range(length):
            t = i / SAMPLE_RATE
            if length == CHIRP_FRAMES:
                sweep = (3150 - 350) * SAMPLE_RATE / length
                value = math.sin(math.tau * (350 * t + 0.5 * sweep * t * t))
            else:
                value = (math.sin(math.tau * 700 * t) + math.sin(math.tau * 1300 * t)) / 2
            # 5 ms ramps avoid sharp clicks at the transition and endpoints.
            ramp = min(1.0, i / 80, (length - 1 - i) / 80)
            signal.append(round(0.55 * FULL_SCALE * ramp * value))
    return signal


def _correlation(x: Sequence[int], y: Sequence[int]) -> float:
    """Pearson correlation of equal-length PCM windows, independent of DC and gain."""
    n = len(x)
    sx, sy = sum(x), sum(y)
    xx = n * sum(map(mul, x, x)) - sx * sx
    yy = n * sum(map(mul, y, y)) - sy * sy
    if not xx or not yy:
        return 0.0
    return (n * sum(map(mul, x, y)) - sx * sy) / math.sqrt(xx * yy)


def _locate_chirp(samples: Sequence[int], signal: list[int]) -> tuple[float, int]:
    marker = signal[:CHIRP_FRAMES]
    # Score every possible lag using a sparse subset of the marker, then
    # verify the strongest candidates at full resolution. No FFT dependency.
    stride = 12
    sparse = marker[::stride]
    candidates = (
        (abs(_correlation(sparse, samples[i:i + CHIRP_FRAMES:stride])), i)
        for i in range(len(samples) - CHIRP_FRAMES + 1)
    )
    return max((abs(_correlation(marker, samples[i:i + CHIRP_FRAMES])), i)
               for _, i in heapq.nlargest(8, candidates))


def _decode_pcm(raw: bytes | bytearray) -> list[int]:
    if len(raw) > 2 * MAX_FRAMES or len(raw) % 2:
        raise ValueError("Invalid PCM length (expected whole samples, up to 5 seconds)")
    return list(struct.unpack(f"<{len(raw) // 2}h", raw))


def analyze_loopback(captured: Sequence[int]) -> Check:
    """Analyze an aligned 16 kHz PCM16 capture whose frame zero is the send time."""
    if isinstance(captured, (bytes, bytearray)):
        captured = _decode_pcm(captured)
    n = len(captured)
    if n > MAX_FRAMES or any(type(x) is not int or not -32768 <= x <= 32767 for x in captured):
        raise ValueError("Expected up to 5 seconds of signed 16-bit integer samples")
    mean = sum(captured) / n if n else 0.0
    rms = math.sqrt(sum((x - mean) ** 2 for x in captured) / n) / FULL_SCALE if n else 0.0
    clipped = sum(abs(x) >= 32760 for x in captured)
    metrics = {"frames": n, "rms": round(rms, 6), "dc_offset": round(mean / FULL_SCALE, 6),
               "clipped_frames": clipped, "silent": rms < 0.001,
               "correlation": None, "snr_db": None, "latency_ms": None}
    issues, actions = [], []
    if clipped:
        issues.append("clipping")
        actions.append("Reduce playback or input gain and repeat the capture.")
    if abs(mean) / FULL_SCALE > 0.03:
        issues.append("dc_offset")
        actions.append("Check input bias and DC removal in the capture path.")
    if metrics["silent"]:
        return Check("fail", "No audible return.", metrics, ["silence", *issues],
                     ["Check mute, microphone permission and the HFP input/output routes.", *actions])
    if n < CHIRP_FRAMES:
        return Check("fail", "Capture too short to locate the test chirp.", metrics,
                     ["truncated", *issues], ["Record the entire signal and its return.", *actions])

    signal = generate_test_signal()
    score, lag = _locate_chirp(captured, signal)
    metrics["correlation"] = round(score, 4)
    if score < 0.35:
        return Check("fail", "Audio present but no matching test chirp.", metrics,
                     ["signal_missing", *issues], ["Verify routing and the 16 kHz capture format.", *actions])
    latency = 1000 * lag / SAMPLE_RATE
    metrics["latency_ms"] = round(latency, 3)
    if lag + len(signal) > n:
        return Check("fail", "Return ends before the test signal finishes.", metrics,
                     ["truncated", *issues], ["Extend the capture window.", *actions])

    # Least-squares fit of gain and DC. The explained power fraction is r².
    # Residual includes noise, distortion and changes to the waveform.
    r2 = _correlation(signal, captured[lag:lag + len(signal)]) ** 2
    snr = 10 * math.log10(max(r2, 1e-12) / max(1 - r2, 1e-12))
    metrics["snr_db"] = round(snr, 2)
    if snr < 15:
        issues.append("low_snr")
        actions.append("Check for background noise, distortion or audio processing on the route.")
    if latency > 300:
        issues.append("high_latency")
        actions.append("Reduce buffering and check the tunnel delay.")
    summary = f"{latency:.1f} ms delay, {snr:.1f} dB SNR"
    if issues:
        summary += " (" + ", ".join(issue.replace("_", " ") for issue in issues) + ")"
    return Check("warn" if issues else "pass", summary + ".", metrics, issues, actions)


def _audio_checks(captures: Mapping[str, Sequence[int]]) -> dict[str, Check]:
    if not captures:
        return {"loopback": Check("skipped", "No capture supplied.")}
    if set(captures) - {"loopback", "uplink", "downlink"}:
        raise ValueError("Capture names must be loopback, uplink or downlink")
    checks = {name: analyze_loopback(samples) for name, samples in captures.items()}
    for side, other in (("uplink", "downlink"), ("downlink", "uplink")):
        if side in checks and other in checks:
            check = checks[side]
            if check.metrics["silent"] and checks[other].status in {"pass", "warn"}:
                check.issues.insert(0, "one_way_audio")
                check.summary = f"One-way audio: silent {side}, test signal present on {other}."
    return checks


def write_signal(path: Path) -> None:
    signal = generate_test_signal()
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        output.writeframes(struct.pack(f"<{len(signal)}h", *signal))


def read_capture(path: Path) -> list[int]:
    """Accept mono PCM16 WAVE or headerless signed little-endian .pcm."""
    if path.suffix.casefold() == ".pcm":
        with path.open("rb") as source:
            raw = source.read(2 * MAX_FRAMES + 1)
    else:
        with wave.open(str(path), "rb") as source:
            if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, SAMPLE_RATE):
                raise ValueError("WAV must be 16 kHz mono PCM16")
            raw = source.readframes(MAX_FRAMES + 1)
            if len(raw) < 2 * source.getnframes():
                raise ValueError("Truncated or oversized WAV capture")
    return _decode_pcm(raw)


def _proxy_check(probes: Probes, host: str, port: int, timeout: float) -> Check:
    metrics = {"host": host, "port": port}
    try:
        reachable = probes.port(host, port, timeout)
    except PermissionError:
        return Check("unknown", "TCP probe blocked by local permissions.", metrics, ["proxy_probe_blocked"],
                     ["Check the app's network permissions and retry from its execution environment."])
    except OSError:
        reachable = False
    except Exception:
        return Check("unknown", "TCP probe unavailable.", metrics, ["proxy_probe_error"],
                     ["Check the proxy probe adapter."])
    if reachable:
        return Check("pass", f"TCP listener reachable at {host}:{port}.", metrics)
    return Check("fail", f"Cannot connect to {host}:{port}.", metrics, ["proxy_unreachable"],
                 ["Start the local proxy or tunnel and verify its listening address and port."])


def _mic_check(probes: Probes) -> Check:
    try:
        permission = probes.microphone()
    except Exception:
        permission = None
    if permission is True:
        return Check("pass", "App microphone access granted.")
    if permission is False:
        return Check("fail", "App microphone access denied.", issues=["mic_denied"],
                     actions=["Enable the calling app in System Settings > Privacy & Security > Microphone."])
    return Check("unknown", "App microphone permission unavailable.", issues=["mic_unknown"],
                 actions=["Supply the calling app's microphone authorization status."])


def _quick_timeout() -> Check:
    return Check("unknown", "Quick check timed out.", issues=["quick_timeout"],
                 actions=["Retry with a full pre-flight."])


def _bluetooth_checks(probes: Probes, phone_name: str | None, quick: bool) -> dict[str, Check]:
    # All Bluetooth findings use one snapshot, even if the phone route changes.
    try:
        if quick and probes.inventory is system_profiler:
            devices = system_profiler(quick=True)
        else:
            devices = list(probes.inventory())
        phone, codec = _phone_checks(devices, phone_name)
        return {"phone": phone, "codec": codec, "contention": detect_contention(devices)}
    except Exception as exc:
        names = ("phone", "codec", "contention")
        if quick and isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)):
            return {name: _quick_timeout() for name in names}
        checks = {name: Check("unknown", "Bluetooth inventory unavailable.", issues=["inventory_unavailable"])
                  for name in names}
        checks["phone"].actions.append("Enable Bluetooth and check system_profiler access or supply a snapshot.")
        return checks


def _quick_checks(probes: Probes, host: str, port: int, timeout: float,
                  phone_name: str | None) -> dict[str, Check]:
    deadline = monotonic() + QUICK_BUDGET
    checks = {key: _quick_timeout() for key in ("proxy", "microphone", "phone", "codec", "contention")}
    results: Queue[dict[str, Check]] = Queue()
    jobs = (
        lambda: _bluetooth_checks(probes, phone_name, True),
        lambda: {"proxy": _proxy_check(probes, host, port, min(timeout, QUICK_PROBE_TIMEOUT))},
        lambda: {"microphone": _mic_check(probes)},
    )
    def run_probe(probe: Callable[[], dict[str, Check]]) -> None:
        results.put(probe())

    # A slow injected adapter must not hold up CLI exit or mutate a returned report.
    for job in jobs:
        Thread(target=run_probe, args=(job,), daemon=True).start()
    for _ in jobs:
        try:
            checks.update(results.get(timeout=max(0, deadline - monotonic())))
        except Empty:
            break
    checks["loopback"] = Check("skipped", "Quick mode skips PCM analysis.")
    return checks


def run_preflight(probes: Probes = Probes(), *, host: str = "127.0.0.1", port: int = 10808,
                  timeout: float = 1.0, phone_name: str | None = None,
                  captures: Mapping[str, Sequence[int]] | None = None, quick: bool = False) -> Report:
    if not host or not 1 <= port <= 65535 or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Provide a host, port 1–65535 and finite positive timeout")
    if quick:
        return Report(_quick_checks(probes, host, port, timeout, phone_name))
    checks = {"proxy": _proxy_check(probes, host, port, timeout), "microphone": _mic_check(probes)}
    checks.update(_bluetooth_checks(probes, phone_name, False))
    checks.update(_audio_checks(captures or {}))
    return Report(checks)


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # Keep invalid arguments on the same JSON error path as invalid capture files.
        raise ValueError(message)


def main(argv: Sequence[str] | None = None, *, probes: Probes | None = None) -> int:
    parser = _ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--json", action="store_true", help="emit one JSON object")
    parser.add_argument("--quick", action="store_true", help="run bounded startup checks, ignoring PCM files")
    parser.add_argument("--proxy-host", default="127.0.0.1")
    parser.add_argument("--proxy-port", type=int, default=10808)
    parser.add_argument("--timeout", type=float, default=1.0, help="TCP connect timeout in seconds")
    parser.add_argument("--phone", help="exact Bluetooth phone name to select (case insensitive)")
    parser.add_argument("--mic", choices=["granted", "denied", "unknown"], help="calling app permission")
    parser.add_argument("--profile", type=Path, help="read system_profiler JSON from a file")
    parser.add_argument("--generate", type=Path, metavar="SIGNAL.wav", help="write the reference WAV and exit")
    for name in ("loopback", "uplink", "downlink"):
        parser.add_argument(f"--{name}", type=Path, metavar="FILE", help="16 kHz mono PCM16 WAV or .pcm capture")
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = parser.parse_args(argv)
        paths = {name: getattr(args, name) for name in ("loopback", "uplink", "downlink")}
        if args.generate:
            if args.quick:
                raise ValueError("--quick cannot be combined with --generate")
            if any(paths.values()) or args.generate.suffix.lower() != ".wav":
                raise ValueError("--generate requires a .wav output path and no captures")
            write_signal(args.generate)
            print(json.dumps({"sample_rate_hz": SAMPLE_RATE, "frames": CHIRP_FRAMES + TONE_FRAMES})
                  if args.json else "Wrote 200 ms mono 16 kHz PCM16 reference WAV.")
            return 0
        adapter = probes or Probes()
        inventory = adapter.inventory
        microphone = adapter.microphone
        if args.profile:
            snapshot = parse_profiler(json.loads(args.profile.read_bytes()), bluetooth_only=args.quick)
            inventory = lambda: snapshot
        if args.mic:
            microphone = lambda: {"granted": True, "denied": False, "unknown": None}[args.mic]
        captures = {} if args.quick else {name: read_capture(path) for name, path in paths.items() if path}
        report = run_preflight(Probes(inventory, adapter.port, microphone), host=args.proxy_host,
                               port=args.proxy_port, timeout=args.timeout, phone_name=args.phone,
                               captures=captures, quick=args.quick)
    except (OSError, ValueError, wave.Error, EOFError, struct.error) as exc:
        message = str(exc) or "Incomplete input file"
        if "--json" in argv:
            print(json.dumps({"schema_version": 1, "status": "error", "error": message}))
        else:
            print(f"Input error: {message}", file=sys.stderr)
        return 2
    print(json.dumps(report.to_dict(), allow_nan=False, ensure_ascii=False) if args.json else report.human())
    return 1 if report.status == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
