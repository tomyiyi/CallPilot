"""Deterministic HFP pre-flight tests. No Bluetooth access, listeners or audio I/O."""

from dataclasses import replace
import json
import math
import random
import struct
import subprocess
from unittest.mock import MagicMock, Mock
import wave

import pytest

import hfp_diagnostics as hfp


PHONE = hfp.Device("Test iPhone", "Phone", connected=True, paired=True, hfp=True,
                   codec="mSBC", sample_rate_hz=16000)


def fake_probes(*devices, mic=True, reachable=True):
    return hfp.Probes(inventory=Mock(return_value=devices),
                      port=Mock(return_value=reachable),
                      microphone=Mock(return_value=mic))


@pytest.fixture
def signal():
    return hfp.generate_test_signal()


def snapshot():
    return {
        "SPBluetoothDataType": [{
            "device_connected": [
                {"Test iPhone": {"device_majorType": "Phone", "device_minorType": "Smartphone",
                                 "device_paired": "attrib_Yes", "device_active_codec": "mSBC",
                                 "device_services": ["Hands-Free Audio Gateway"]}},
                {"Test AirPods": {"device_minorType": "Headphones", "device_codec": "CVSD"}},
            ],
            "device_not_connected": [{"Speaker": {"device_paired": True}}],
        }],
        "SPAudioDataType": [{"_items": [
            {"_name": "Test AirPods", "coreaudio_device_transport": "Bluetooth",
             "coreaudio_device_srate": 8000},
            {"_name": "Test iPhone", "coreaudio_device_transport": "coreaudio_device_transport_bluetooth",
             "coreaudio_device_srate": 16000},
        ]}],
    }


def test_profiler_matches_core_audio_to_bluetooth_by_name():
    phone, airpods, speaker = hfp.parse_profiler(snapshot())
    assert phone.kind == "Phone Smartphone"
    assert phone.paired and phone.hfp and phone.connected
    assert phone.sample_rate_hz == 16000 and phone.codec == "mSBC"
    assert airpods.sample_rate_hz == 8000 and airpods.codec == "CVSD"
    assert not speaker.connected
    assert hfp.detect_contention([phone, airpods, speaker]).metrics == {"count": 1, "types": ["AirPods"]}


def test_profiler_does_not_borrow_unrelated_rates():
    data = snapshot()
    routes = data["SPAudioDataType"][0]["_items"]
    routes[1]["coreaudio_device_transport"] = "Built-in"
    routes.append(dict(routes[1], coreaudio_device_transport="Bluetooth", coreaudio_device_srate=48000))
    assert hfp.parse_profiler(data)[0].sample_rate_hz is None


def test_ambiguous_core_audio_rates_stay_unknown():
    data = snapshot()
    routes = data["SPAudioDataType"][0]["_items"]
    routes.append(dict(routes[1], coreaudio_device_srate=8000))
    assert hfp.parse_profiler(data)[0].sample_rate_hz is None


def test_legacy_device_flags_and_explicit_rate():
    data = {"SPBluetoothDataType": [{"devices_list": [
        {"_name": "Phone", "device_type": "Phone", "device_connected": "Yes",
         "device_paired": "No", "supports_hfp": True, "sample_rate": "8 kHz"},
        {"Headset": {"device_isconnected": "attrib_No"}},
    ]}]}
    phone, headset = hfp.parse_profiler(data)
    assert phone.connected is True and phone.paired is False and phone.hfp is True
    assert phone.sample_rate_hz == 8000
    assert headset.connected is False


@pytest.mark.parametrize("data", [
    {}, {"SPBluetoothDataType": [{}]}, {"SPBluetoothDataType": [None]},
    {"SPBluetoothDataType": [{"device_connected": {}}]},
    {"SPBluetoothDataType": [{"device_connected": [{"Headset": None}]}]},
    {"SPBluetoothDataType": [{"device_connected": []}], "SPAudioDataType": [None]},
])
def test_invalid_snapshot_is_not_a_confirmed_empty_inventory(data):
    with pytest.raises(ValueError):
        hfp.parse_profiler(data)


def test_macos_adapter_invokes_both_reports_with_a_timeout(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(snapshot()).encode()))
    monkeypatch.setattr(hfp.subprocess, "run", run)
    assert hfp.system_profiler()[0].sample_rate_hz == 16000
    args, kwargs = run.call_args
    assert args[0] == ["/usr/sbin/system_profiler", "-json", "SPBluetoothDataType", "SPAudioDataType"]
    assert kwargs["check"] and kwargs["capture_output"] and 0 < kwargs["timeout"] <= 15


@pytest.mark.parametrize("codec, rate", [("mSBC", 16000), ("MSBC (wideband)", "16 kHz"), ("msbc", None)])
def test_wideband(codec, rate):
    result = hfp.inspect_codec(codec, rate)
    assert result.status == "pass"
    assert result.metrics["codec"] == "mSBC"
    assert result.metrics["band"] == "wideband" and not result.metrics["muffled_risk"]


@pytest.mark.parametrize("codec, rate", [("CVSD", 8000), ("cvsd", None), (None, "8,000 Hz")])
def test_cvsd_or_narrow_rate_warns_about_muffled_speech(codec, rate):
    result = hfp.inspect_codec(codec, rate)
    assert result.status == "warn"
    assert result.metrics["muffled_risk"] and result.metrics["band"] == "narrowband"
    assert "muffled" in result.summary and "mSBC" in result.actions[0]


@pytest.mark.parametrize("codec, rate", [("mSBC", 8000), ("CVSD", 16000)])
def test_conflicting_metadata_does_not_hide_narrowband(codec, rate):
    result = hfp.inspect_codec(codec, rate)
    assert {"codec_rate_mismatch", "narrowband"} == set(result.issues)
    assert result.metrics["muffled_risk"]


def test_rate_only_is_inferred():
    result = hfp.inspect_codec(None, "16.0 kHz")
    assert result.metrics["band"] == "wideband"
    assert result.metrics["codec"] is None


@pytest.mark.parametrize("codec, rate", [("SBC", 44100), ("CVSD, mSBC", "auto"), (None, None)])
def test_unknown_or_advertised_formats_are_inconclusive(codec, rate):
    result = hfp.inspect_codec(codec, rate)
    assert result.status == "unknown"
    assert result.metrics["muffled_risk"] is None


@pytest.mark.parametrize("peripheral, label", [
    (hfp.Device("AirPods Pro", "", True), "AirPods"),
    (hfp.Device("Desk", "Loudspeaker", True), "speaker"),
    (hfp.Device("Sport", "Headset", True), "headset"),
    (hfp.Device("Music", "Headphones", True), "headset"),
    (hfp.Device("Car", "", True, profiles="A2DP, HFP"), "audio device"),
])
def test_connected_peripheral_has_actionable_remediation(peripheral, label):
    result = hfp.detect_contention([PHONE, peripheral])
    assert result.status == "warn" and result.metrics["types"] == [label]
    assert "Disconnect" in result.actions[0] and "iPhone" in result.actions[1]


def test_keyboard_disconnected_airpods_and_phone_do_not_compete():
    result = hfp.detect_contention([PHONE, hfp.Device("AirPods", "", False),
                                    hfp.Device("Typing", "Keyboard", True)])
    assert result.status == "pass" and result.metrics["count"] == 0


def test_multiple_contenders_count_devices_and_group_types():
    result = hfp.detect_contention([hfp.Device("Left", "Speaker", True),
                                    hfp.Device("Right", "Speaker", True),
                                    hfp.Device("AirPods", "", True)])
    assert result.metrics == {"count": 3, "types": ["AirPods", "speaker"]}


def test_unconfirmed_peripheral_connection_is_not_a_warning_about_a_connected_device():
    result = hfp.detect_contention([hfp.Device("Buds", "Headset", None)])
    assert result.status == "unknown" and result.metrics["count"] == 0


def test_all_checks_pass_with_one_shared_snapshot(signal):
    probes = fake_probes(PHONE)
    report = hfp.run_preflight(probes, captures={"loopback": signal})
    assert report.status == "pass"
    assert all(check.status == "pass" for check in report.checks.values())
    probes.inventory.assert_called_once_with()
    probes.port.assert_called_once_with("127.0.0.1", 10808, 1.0)
    probes.microphone.assert_called_once_with()


def test_real_socket_adapter_closes_connection(monkeypatch):
    connection = MagicMock()
    connect = Mock(return_value=connection)
    monkeypatch.setattr(hfp.socket, "create_connection", connect)
    assert hfp.tcp_reachable("localhost", 2345, 0.25)
    connect.assert_called_once_with(("localhost", 2345), timeout=0.25)
    connection.__exit__.assert_called_once()


@pytest.mark.parametrize("failure", [TimeoutError(), ConnectionRefusedError()])
def test_socket_failures_are_unreachable(monkeypatch, failure):
    monkeypatch.setattr(hfp.socket, "create_connection", Mock(side_effect=failure))
    assert not hfp.tcp_reachable("127.0.0.1", 10808, 0.5)


def test_sandbox_restriction_cannot_confirm_proxy_failure(monkeypatch):
    monkeypatch.setattr(hfp.socket, "create_connection", Mock(side_effect=PermissionError()))
    probes = replace(fake_probes(PHONE), port=hfp.tcp_reachable)
    result = hfp.run_preflight(probes)
    assert result.status == "warn"
    assert result.checks["proxy"].status == "unknown"
    assert result.checks["proxy"].issues == ["proxy_probe_blocked"]


def test_unreachable_proxy_does_not_skip_other_checks():
    probes = fake_probes(PHONE, reachable=False)
    report = hfp.run_preflight(probes, host="localhost", port=8080, timeout=0.25)
    probes.port.assert_called_once_with("localhost", 8080, 0.25)
    assert report.status == "fail"
    assert report.checks["proxy"].issues == ["proxy_unreachable"]
    assert report.checks["phone"].status == "pass"


@pytest.mark.parametrize("kwargs", [{"port": 0}, {"port": 65536}, {"timeout": 0}, {"timeout": math.nan}])
def test_bad_proxy_settings_fail_before_connect(kwargs):
    probes = fake_probes(PHONE)
    with pytest.raises(ValueError):
        hfp.run_preflight(probes, **kwargs)
    probes.port.assert_not_called()


@pytest.mark.parametrize("mic, status, code", [(False, "fail", "mic_denied"), (None, "warn", "mic_unknown")])
def test_microphone_permission(mic, status, code):
    report = hfp.run_preflight(fake_probes(PHONE, mic=mic))
    assert report.status == status and code in report.checks["microphone"].issues


def test_probe_errors_are_isolated_and_redacted():
    probes = fake_probes(PHONE)
    probes.inventory.side_effect = subprocess.TimeoutExpired("fixture-only", 1)
    probes.microphone.side_effect = RuntimeError("fixture-only")
    report = hfp.run_preflight(probes)
    assert report.status == "warn"
    assert report.checks["proxy"].status == "pass"
    assert all(report.checks[name].status == "unknown" for name in ("microphone", "phone", "codec", "contention"))
    assert "fixture-only" not in json.dumps(report.to_dict())


def test_no_phone_even_when_headset_has_hfp():
    headset = hfp.Device("AirPods", "Headset", True, hfp=True, codec="mSBC")
    report = hfp.run_preflight(fake_probes(headset))
    assert report.status == "fail" and "phone_missing" in report.checks["phone"].issues
    assert report.checks["codec"].status == "unknown"
    assert report.checks["contention"].status == "warn"


@pytest.mark.parametrize("fields, status, code", [
    ({"paired": False}, "fail", "phone_ineligible"),
    ({"hfp": False}, "fail", "phone_ineligible"),
    ({"connected": False}, "fail", "phone_disconnected"),
    ({"connected": None}, "unknown", "phone_state_unknown"),
    ({"paired": None}, "unknown", "phone_unconfirmed"),
    ({"hfp": None}, "unknown", "phone_unconfirmed"),
])
def test_phone_requirements(fields, status, code):
    result = hfp.run_preflight(fake_probes(replace(PHONE, **fields))).checks["phone"]
    assert result.status == status and code in result.issues


def test_select_the_right_phone_instead_of_guessing():
    probes = fake_probes(PHONE, replace(PHONE, name="Second iPhone", codec="CVSD", sample_rate_hz=8000))
    assert "phone_ambiguous" in hfp.run_preflight(probes).checks["phone"].issues
    report = hfp.run_preflight(probes, phone_name="second iphone")
    assert report.status == "warn"
    assert report.checks["codec"].metrics["codec"] == "CVSD"


def test_selecting_a_headset_by_name_does_not_turn_it_into_a_phone():
    headset = hfp.Device("Test AirPods", "Headset", True, paired=True, hfp=True)
    report = hfp.run_preflight(fake_probes(PHONE, headset), phone_name=headset.name)
    assert report.checks["phone"].status == "fail"
    assert report.checks["contention"].status == "warn"


# Loopback analysis


def test_reference_is_repeatable_faded_and_has_both_tones(signal):
    assert signal == hfp.generate_test_signal()
    assert len(signal) == 3200 and max(map(abs, signal)) < 32767
    assert signal[0] == signal[-1] == 0
    tone = signal[1920:]
    for frequency in (700, 1300):
        projection = sum(x * math.sin(math.tau * frequency * i / 16000) for i, x in enumerate(tone))
        assert projection / len(tone) > 3500


def test_library_accepts_little_endian_capture_bytes(signal):
    raw = bytes(320) + struct.pack("<3200h", *signal)
    result = hfp.analyze_loopback(raw)
    assert result.status == "pass"
    assert result.metrics["frames"] == 3360 and result.metrics["latency_ms"] == 10


@pytest.mark.parametrize("lag", [0, 1, 1237, 4800, 4801])
def test_round_trip_lag_with_padding_and_inverted_gain(signal, lag):
    samples = [0] * lag + [-x // 2 for x in signal] + [0] * 200
    result = hfp.analyze_loopback(samples)
    assert result.metrics["latency_ms"] == pytest.approx(lag / 16, abs=0.001)
    assert result.metrics["snr_db"] > 75
    assert ("high_latency" in result.issues) == (lag > 4800)


@pytest.mark.parametrize("samples", [[], [0] * 3200, [2, -2] * 2000])
def test_silence_has_no_invented_latency_or_snr(samples):
    result = hfp.analyze_loopback(samples)
    assert result.status == "fail" and "silence" in result.issues
    assert result.metrics["silent"] is True
    assert result.metrics["latency_ms"] is None and result.metrics["snr_db"] is None


def test_constant_bias_is_dc_and_silence():
    result = hfp.analyze_loopback([4096] * 3200)
    assert set(result.issues) == {"dc_offset", "silence"}
    assert result.metrics["dc_offset"] == 0.125


@pytest.mark.parametrize("bias", [-1500, 1500])
def test_biased_signal_does_not_lower_snr(signal, bias):
    result = hfp.analyze_loopback([x + bias for x in signal])
    assert result.issues == ["dc_offset"]
    assert result.metrics["dc_offset"] == pytest.approx(bias / 32768, abs=0.0001)
    assert result.metrics["snr_db"] == 120


def test_pcm_clipping_counts_rails_and_preserves_delay(signal):
    clipped = [max(-32768, min(32767, 3 * x)) for x in signal]
    result = hfp.analyze_loopback([0] * 160 + clipped)
    assert result.status == "warn" and "clipping" in result.issues
    assert result.metrics["clipped_frames"] == sum(abs(x) >= 32760 for x in clipped)
    assert result.metrics["latency_ms"] == 10


def test_known_additive_noise_snr(signal):
    rng = random.Random(72)
    noise = [rng.randint(-8000, 8000) for _ in signal]
    samples = [x + y for x, y in zip(signal, noise)]
    result = hfp.analyze_loopback([0] * 511 + samples)
    expected = 10 * math.log10(sum(x*x for x in signal) / sum(y*y for y in noise))
    assert result.issues == ["low_snr"]
    assert result.metrics["snr_db"] == pytest.approx(expected, abs=0.35)
    assert result.metrics["latency_ms"] == pytest.approx(511 / 16, abs=0.001)


def test_uncorrelated_audio_is_not_silence_or_a_valid_return():
    rng = random.Random(42)
    result = hfp.analyze_loopback([rng.randrange(-3000, 3000) for _ in range(8000)])
    assert result.status == "fail" and result.issues == ["signal_missing"]
    assert result.metrics["silent"] is False
    assert result.metrics["latency_ms"] is None and result.metrics["snr_db"] is None


@pytest.mark.parametrize("frames", [1200, 2300])
def test_incomplete_return_is_a_failure(signal, frames):
    result = hfp.analyze_loopback(signal[:frames])
    assert "truncated" in result.issues and result.metrics["snr_db"] is None


@pytest.mark.parametrize("samples", [[32768], [-32769], [0.5], [0] * 80001])
def test_rejects_invalid_pcm(samples):
    with pytest.raises(ValueError):
        hfp.analyze_loopback(samples)


@pytest.mark.parametrize("silent, audible", [("downlink", "uplink"), ("uplink", "downlink")])
def test_one_way_audio_names_the_silent_direction(signal, silent, audible):
    captures = {silent: [0] * len(signal), audible: signal}
    report = hfp.run_preflight(fake_probes(PHONE), captures=captures)
    assert report.status == "fail" and report.checks[audible].status == "pass"
    assert "one_way_audio" in report.checks[silent].issues
    assert f"silent {silent}" in report.human()


@pytest.mark.parametrize("names", [("loopback",), ("uplink",), ("uplink", "downlink")])
def test_silence_without_healthy_peer_does_not_claim_one_way_audio(names):
    report = hfp.run_preflight(fake_probes(PHONE), captures={key: [0] * 3200 for key in names})
    assert report.status == "fail"
    for name in names:
        assert report.checks[name].issues == ["silence"]


def test_incorrect_capture_name_cannot_override_a_check(signal):
    with pytest.raises(ValueError):
        hfp.run_preflight(fake_probes(PHONE), captures={"proxy": signal})


# File formats and CLI


def test_wav_generation_and_capture_round_trip(tmp_path, signal, capsys):
    path = tmp_path / "probe.wav"
    probes = fake_probes(PHONE)
    assert hfp.main(["--generate", str(path)], probes=probes) == 0
    probes.inventory.assert_not_called()
    probes.port.assert_not_called()
    assert hfp.read_capture(path) == signal
    capsys.readouterr()
    assert hfp.main(["--loopback", str(path), "--json"], probes=probes) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "pass"
    loopback = data["checks"]["loopback"]
    assert loopback["status"] == "pass" and loopback["metrics"]["latency_ms"] == 0
    assert math.isfinite(loopback["metrics"]["snr_db"])


@pytest.mark.parametrize("channels, width, rate", [(2, 2, 16000), (1, 1, 16000), (1, 2, 8000)])
def test_incompatible_wav_is_rejected(tmp_path, channels, width, rate):
    path = tmp_path / "other.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(400))
    with pytest.raises(ValueError, match="16 kHz mono PCM16"):
        hfp.read_capture(path)


def test_cli_little_endian_pcm_one_way_banner(tmp_path, capsys, signal):
    up, down = tmp_path / "up.pcm", tmp_path / "down.pcm"
    up.write_bytes(struct.pack("<3200h", *signal))
    down.write_bytes(bytes(6400))
    assert hfp.read_capture(up) == signal
    code = hfp.main(["--json", "--uplink", str(up), "--downlink", str(down)], probes=fake_probes(PHONE))
    data = json.loads(capsys.readouterr().out)
    assert code == 1 and data["status"] == "fail"
    assert "one_way_audio" in data["checks"]["downlink"]["issues"]
    assert data["checks"]["uplink"]["status"] == "pass"


@pytest.mark.parametrize("name, raw", [("odd.pcm", b"abc"), ("long.pcm", bytes(160002)), ("bad.wav", b"")])
def test_bad_capture_reports_json_error(tmp_path, capsys, name, raw):
    path = tmp_path / name
    path.write_bytes(raw)
    code = hfp.main(["--json", "--loopback", str(path)], probes=fake_probes(PHONE))
    payload = json.loads(capsys.readouterr().out)
    assert code == 2 and payload["status"] == "error" and payload["error"]


def test_invalid_cli_arguments_are_machine_readable(capsys):
    code = hfp.main(["--proxy-port", "invalid", "--json"], probes=fake_probes(PHONE))
    result = json.loads(capsys.readouterr().out)
    assert code == 2 and result["status"] == "error"
    assert "--proxy-port" in result["error"]


def test_json_schema_and_injected_microphone_override(capsys):
    probes = fake_probes(PHONE, mic=True)
    code = hfp.main(["--json", "--mic", "denied"], probes=probes)
    data = json.loads(capsys.readouterr().out)
    assert code == 1 and data["schema_version"] == 1
    assert data["checks"]["microphone"]["issues"] == ["mic_denied"]
    assert data["checks"]["loopback"]["status"] == "skipped"
    for check in data["checks"].values():
        assert set(check) == {"status", "summary", "metrics", "issues", "actions"}
    probes.microphone.assert_not_called()


def test_cli_profile_and_concise_human_output(tmp_path, capsys):
    path = tmp_path / "devices.json"
    path.write_text(json.dumps(snapshot()), encoding="utf-8")
    probes = fake_probes()
    code = hfp.main(["--profile", str(path), "--mic", "granted"], probes=probes)
    output = capsys.readouterr().out
    assert code == 0 and "HFP pre-flight: WARN" in output
    assert "mSBC" in output and "AirPods" in output and "Disconnect" in output
    assert "Test AirPods" not in output and "Test iPhone" not in output
    probes.inventory.assert_not_called()


def test_cli_combined_faults_survive_aggregation(capsys):
    devices = [replace(PHONE, codec="CVSD", sample_rate_hz=8000), hfp.Device("AirPods", "", True)]
    code = hfp.main(["--json"], probes=fake_probes(*devices, reachable=False))
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["status"] == "fail"
    checks = report["checks"]
    assert checks["proxy"]["issues"] == ["proxy_unreachable"]
    assert checks["codec"]["issues"] == ["narrowband"]
    assert checks["contention"]["issues"] == ["bluetooth_contention"]


# Synthetic Sonoma and Sequoia profiler layouts. No device identifiers required.


def test_sonoma_nested_device_lists_keep_connection_state_and_ignore_controller():
    data = {"SPBluetoothDataType": [{
        "controller_properties": {"device_name": "Controller", "device_services": "HFP"},
        "devices_list": [{
            "device_connected": [
                {"Test iPhone": {"device_majorType": "Phone", "device_paired": "attrib_Yes",
                                 "device_services": ["Hands-Free Audio Gateway"],
                                 "device_codec": "CVSD", "device_sampleRate": "8 kHz"}},
                {"Test AirPods": {"device_minorType": "Headphones"}},
            ],
            "device_not_connected": [{"Saved speaker": {"device_isConnected": "Yes"}}],
        }],
    }]}
    devices = hfp.parse_profiler(data)
    assert [d.connected for d in devices] == [True, True, False]
    assert devices[0].paired and devices[0].hfp
    report = hfp.run_preflight(fake_probes(*devices))
    assert report.checks["codec"].metrics["sample_rate_hz"] == 8000
    assert report.checks["contention"].metrics == {"count": 1, "types": ["AirPods"]}


@pytest.mark.parametrize("connected, saved", [("Connected", "Not Connected"),
                                             ("device_connected", "device_not_connected")])
def test_sequoia_named_items_with_multiple_devices(connected, saved):
    data = {"SPBluetoothDataType": [{"_name": "Bluetooth", "_items": [
        {"_name": connected, "_items": [
            {"_name": "Test iPhone", "device_major_type": "Phone", "device_isPaired": "Yes",
             "device_services": "HFP", "active_codec": "mSBC"},
            {"device_name": "Test speaker", "device_minor_type": "Speaker"},
        ]},
        {"_name": saved, "_items": [{"AirPods": {"device_minorType": "Headphones"}}]},
    ]}]}
    devices = hfp.parse_profiler(data)
    assert [d.connected for d in devices] == [True, True, False]
    assert devices[0].codec == "mSBC" and devices[0].paired and devices[0].hfp
    assert hfp.detect_contention(devices).metrics["types"] == ["speaker"]


def test_sequoia_named_devices_and_nested_connection_dictionaries():
    data = {"SPBluetoothDataType": [{"devices": {
        "device_connected": {"_items": [{"Phone": {"device_type": "Phone", "device_paired": True}}]},
        "device_not_connected": {"AirPods": {"device_minorType": "Headphones"}},
    }}]}
    phone, saved = hfp.parse_profiler(data)
    assert phone.connected and phone.paired
    assert not saved.connected


def test_nested_leaf_flags_do_not_become_subsections():
    data = {"SPBluetoothDataType": [{"_items": [{"devices_list": [
        {"device_name": "Test iPhone", "device_connected": "attrib_Yes", "device_isPaired": "No"},
        {"_name": "Test AirPods", "device_isConnected": "No"},
    ]}]}]}
    phone, pods = hfp.parse_profiler(data)
    assert phone.connected and phone.paired is False
    assert pods.connected is False


def test_nested_malformed_group_is_not_an_empty_inventory():
    with pytest.raises(ValueError):
        hfp.parse_profiler({"SPBluetoothDataType": [{"_items": [{"device_connected": [None]}]}]})


def test_nested_devices_wrapper_inherits_parent_connection_status():
    data = {"SPBluetoothDataType": [{"device_connected": [
        {"_name": "Devices", "_items": [{"AirPods": {"device_minorType": "Headphones"}}]},
    ]}]}
    assert hfp.parse_profiler(data)[0].connected is True


# SwiftUI contract


@pytest.mark.parametrize("mic, expected", [(True, "ok"), (None, "warning"), (False, "blocking")])
def test_swiftui_banner_levels(mic, expected):
    data = hfp.run_preflight(fake_probes(PHONE, mic=mic)).to_dict()
    assert data["banner_level"] == expected
    if mic is False:
        assert "麦克风" in data["remediation_zh"][0]
    else:
        assert data["remediation_zh"] == []


@pytest.mark.parametrize("side, direction", [("downlink", "下行"), ("uplink", "上行")])
def test_ordered_blockers_then_contention_then_codec(signal, side, direction):
    devices = [replace(PHONE, codec="CVSD", sample_rate_hz=8000),
               hfp.Device("Test AirPods", "Headset", True), hfp.Device("Speaker", "Audio", True)]
    captures = {"uplink": signal, "downlink": signal}
    captures[side] = [0] * len(signal)
    report = hfp.run_preflight(fake_probes(*devices, reachable=False), captures=captures)
    data = report.to_dict()
    assert data["banner_level"] == "blocking" and data["status"] == "fail"
    proxy, silence, pods, codec = data["remediation_zh"]
    assert "10808" in proxy and "代理" in proxy
    assert "单向" in silence and direction in silence and "无声" in silence
    assert "AirPods" in pods and "Test AirPods" not in pods
    assert all(s in codec for s in ("CVSD", "8 kHz", "mSBC", "16 kHz"))
    reversed_checks = dict(reversed(list(report.checks.items())))
    assert hfp.Report(reversed_checks).remediation_zh == data["remediation_zh"]


def test_silence_without_a_confirmed_direction_has_one_neutral_tip():
    report = hfp.run_preflight(fake_probes(PHONE), captures={"uplink": [], "downlink": []})
    assert report.banner_level == "blocking" and len(report.remediation_zh) == 1
    assert "静音" in report.remediation_zh[0] and "单向" not in report.remediation_zh[0]


def test_contention_warns_without_inventing_airpods():
    speaker = hfp.Device("Test speaker", "Audio", True)
    data = hfp.run_preflight(fake_probes(PHONE, speaker)).to_dict()
    assert data["banner_level"] == "warning"
    assert "音箱" in data["remediation_zh"][0] and "AirPods" not in data["remediation_zh"][0]


def test_rate_only_tip_does_not_claim_confirmed_cvsd():
    phone = replace(PHONE, codec=None, sample_rate_hz=8000)
    result = hfp.run_preflight(fake_probes(phone), quick=True)
    assert result.banner_level == "warning"
    tip, = result.remediation_zh
    assert "8 kHz" in tip and "mSBC" in tip and "CVSD" not in tip


def test_cli_proxy_tip_respects_configured_port(capsys):
    code = hfp.main(["--json", "--proxy-port", "2345"], probes=fake_probes(PHONE, reachable=False))
    data = json.loads(capsys.readouterr().out)
    assert code == 1 and data["banner_level"] == "blocking"
    assert "2345" in data["remediation_zh"][0] and "10808" not in data["remediation_zh"][0]


# Quick mode


def test_quick_cli_never_reads_or_analyzes_capture_files(monkeypatch, capsys):
    read = Mock(side_effect=AssertionError("read_capture called in quick mode"))
    analyze = Mock(side_effect=AssertionError("analyze_loopback called in quick mode"))
    monkeypatch.setattr(hfp, "read_capture", read)
    monkeypatch.setattr(hfp, "analyze_loopback", analyze)
    probes = fake_probes(PHONE)
    code = hfp.main(["--quick", "--json", "--loopback", "a.wav", "--uplink", "b.pcm",
                     "--downlink", "c.pcm"], probes=probes)
    data = json.loads(capsys.readouterr().out)
    assert code == 0 and data["banner_level"] == "ok"
    assert data["checks"]["loopback"]["status"] == "skipped"
    assert not {"uplink", "downlink"}.intersection(data["checks"])
    read.assert_not_called()
    analyze.assert_not_called()
    probes.inventory.assert_called_once_with()
    probes.microphone.assert_called_once_with()
    probes.port.assert_called_once()
    assert 0 < probes.port.call_args.args[-1] < 0.3


def test_quick_api_ignores_pcm_and_retains_bluetooth_and_proxy_problems():
    probes = fake_probes(replace(PHONE, codec="CVSD", sample_rate_hz=8000),
                         hfp.Device("AirPods", "", True), reachable=False)
    result = hfp.run_preflight(probes, timeout=0.01, quick=True, captures={"loopback": [32768]})
    probes.port.assert_called_once_with("127.0.0.1", 10808, 0.01)
    assert result.checks["loopback"].status == "skipped"
    assert result.banner_level == "blocking"
    assert len(result.remediation_zh) == 3


def test_quick_macos_adapter_requests_only_bluetooth(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(snapshot()).encode()))
    monkeypatch.setattr(hfp.subprocess, "run", run)
    probes = replace(fake_probes(), inventory=hfp.system_profiler)
    report = hfp.run_preflight(probes, quick=True)
    run.assert_called_once()
    args, kwargs = run.call_args
    assert args[0] == ["/usr/sbin/system_profiler", "-json", "SPBluetoothDataType"]
    assert 0 < kwargs["timeout"] < hfp.QUICK_BUDGET < 0.3
    assert report.checks["codec"].metrics["sample_rate_hz"] is None
    assert report.banner_level == "warning" and "AirPods" in report.remediation_zh[0]


def test_quick_snapshot_skips_core_audio_and_honors_mic(tmp_path, capsys):
    path = tmp_path / "quick.json"
    data = snapshot()
    data["SPAudioDataType"] = [None]
    path.write_text(json.dumps(data), encoding="utf-8")
    probes = fake_probes()
    code = hfp.main(["--quick", "--profile", str(path), "--mic", "denied", "--json"], probes=probes)
    payload = json.loads(capsys.readouterr().out)
    assert code == 1 and payload["banner_level"] == "blocking"
    assert payload["checks"]["microphone"]["issues"] == ["mic_denied"]
    assert payload["checks"]["phone"]["status"] == "pass"
    probes.inventory.assert_not_called()
    probes.microphone.assert_not_called()


def test_quick_rejects_generate_without_writing(tmp_path, capsys):
    path = tmp_path / "probe.wav"
    code = hfp.main(["--quick", "--generate", str(path), "--json"], probes=fake_probes(PHONE))
    assert code == 2 and json.loads(capsys.readouterr().out)["status"] == "error"
    assert not path.exists()


def test_quick_system_profiler_timeout_is_unknown():
    probes = fake_probes(PHONE)
    probes.inventory.side_effect = subprocess.TimeoutExpired("system_profiler", 0.15)
    result = hfp.run_preflight(probes, quick=True)
    assert result.banner_level == "warning"
    for name in ("phone", "codec", "contention"):
        assert result.checks[name].status == "unknown"
        assert result.checks[name].issues == ["quick_timeout"]


def test_quick_deadline_preserves_fast_results_while_other_probes_are_blocked():
    from threading import Event

    release = Event()
    probes = fake_probes(PHONE, mic=False)
    probes.inventory.side_effect = lambda: release.wait(2) and [PHONE]
    probes.port.side_effect = lambda *args: release.wait(2)
    try:
        result = hfp.run_preflight(probes, quick=True)
        assert result.checks["proxy"].issues == ["quick_timeout"]
        assert result.checks["phone"].issues == ["quick_timeout"]
        assert result.checks["microphone"].issues == ["mic_denied"]
        assert result.banner_level == "blocking"
    finally:
        release.set()
