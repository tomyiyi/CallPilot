#!/usr/bin/env python3
"""CallPilot P0 引擎单元测试（纯本地无外部网络/蓝牙依赖）"""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

# 为纯本地单测提供轻量依赖桩，避免无 PyAV/websockets 的系统 Python 无法导入
for mod_name in ("av", "numpy", "websockets"):
    if mod_name not in sys.modules:
        stub = types.ModuleType(mod_name)
        if mod_name == "av":
            stub.AudioFrame = object
            stub.AudioResampler = object
        sys.modules[mod_name] = stub

ENGINE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ENGINE_DIR))
if "voice_agent" not in sys.modules:
    va = types.ModuleType("voice_agent")
    sw = types.ModuleType("voice_agent.skywalk")
    sw.SkywalkPhone = object
    sys.modules["voice_agent"] = va
    sys.modules["voice_agent.skywalk"] = sw

import callpilot_cli  # noqa: E402


class TestCallPilotP0(unittest.TestCase):
    def test_build_gemini_setup_msg_has_p0_capabilities(self):
        msg = callpilot_cli.build_gemini_setup_msg(
            prompt="测试提示词",
            voice_name="Aoede",
            silence_ms=550,
            model="models/gemini-4-live",
            resumption_handle="hdl_123",
        )
        setup = msg["setup"]
        self.assertEqual(setup["model"], "models/gemini-4-live")
        self.assertIn("inputAudioTranscription", setup)
        self.assertIn("outputAudioTranscription", setup)
        self.assertIn("contextWindowCompression", setup)
        self.assertEqual(setup["sessionResumption"], {"handle": "hdl_123"})
        tool_names = [d["name"] for d in setup["tools"][0]["functionDeclarations"]]
        self.assertIn("end_call", tool_names)
        self.assertIn("send_dtmf", tool_names)
        self.assertIn("create_booking", tool_names)
        self.assertIn("AMD/IVR", setup["systemInstruction"]["parts"][0]["text"])

    def test_classify_greeting_amd(self):
        self.assertEqual(callpilot_cli.classify_greeting("您好，业务查询请按1，人工服务请按0"), "ivr")
        self.assertEqual(callpilot_cli.classify_greeting("Please leave a message after the tone"), "voicemail")
        self.assertEqual(callpilot_cli.classify_greeting("喂，你好，哪位？"), "human")

    def test_generate_dtmf_pcm_produces_valid_16bit_frames(self):
        pcm = callpilot_cli.generate_dtmf_pcm("10#", sample_rate=16000, tone_ms=100, gap_ms=50)
        # 3 个按键 × (1600 + 800) 采样 × 2 字节 = 14400 字节
        self.assertEqual(len(pcm), 3 * (1600 + 800) * 2)
        self.assertNotEqual(pcm[:200], bytes(200))

    def test_call_journal_writes_transcript_and_summary(self):
        with tempfile.TemporaryDirectory() as td:
            j = callpilot_cli.CallJournal(Path(td), number="+8613800138000", provider="gemini_live", model="models/gemini-4-live")
            j.log_event("answered", sco_rate=16000)
            j.append_transcript("助手", "您好，请问方便接听吗？")
            j.append_transcript("对方", "方便的，请讲。")
            summary_path = j.finalize(end_reason="ai_end_call")
            self.assertTrue(summary_path.is_file())
            self.assertTrue((Path(td) / "events.jsonl").is_file())
            self.assertTrue((Path(td) / "transcript.jsonl").is_file())
            txt = (Path(td) / "transcript.txt").read_text(encoding="utf-8")
            self.assertIn("助手: 您好，请问方便接听吗？", txt)
            self.assertIn("对方: 方便的，请讲。", txt)
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(summary["turn_count"], 2)
            self.assertEqual(summary["end_reason"], "ai_end_call")


if __name__ == "__main__":
    unittest.main()
