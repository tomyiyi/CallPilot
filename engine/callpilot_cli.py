#!/usr/bin/env python3
"""
零硬件 + 零费用：M5 Mac 蓝牙 HFP (skywalk-hfp) AI 语音外呼工具 v2.0
基于 HFPilot 底层协议逆向迭代，吸收 5 大生产级音频/通话工程特性：
  1. withheld_credits 低延迟流控（压低蓝牙在途缓冲）
  2. PyAV AudioResampler 有状态连续重采样（零块边界爆音）
  3. 动态预填 + 防饥饿静音时钟（杜绝 SCO 断流卡顿）
  4. Gemini Live 秒级打断清队列 + end_call 自主挂机 + 响铃期预连
  5. 可选双轨自动录音（caller.wav + assistant.wav -> conversation.wav）

两种模式：
  1. --broadcast（默认）：本机 Edge-TTS 预合成 16kHz PCM，0ms 开口、零卡顿、不中断、说完自动挂断。
  2. --live：Google Gemini Live 双向实时对话（自动复用 127.0.0.1:10808 socks5h 138ms 极速通道）。

用法：
  # 通知播报（默认）
  python3 ~/.local/share/callpilot/callpilot_cli.py +8613800138000
  # 双向实时互动通话
  python3 ~/.local/share/callpilot/callpilot_cli.py +8613800138000 --live
  # 自定义提示词 + 自动录音
  python3 ~/.local/share/callpilot/callpilot_cli.py +8613800138000 --live --record --prompt "你是..."
"""
import argparse
import asyncio
import base64
from datetime import datetime
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time
import wave

try:
    from av import AudioFrame, AudioResampler
except ImportError:
    AudioFrame = None  # type: ignore[assignment]
    AudioResampler = None  # type: ignore[assignment]
try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]
try:
    import websockets
except ImportError:
    websockets = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR / "hfp_core"))
try:
    from voice_agent.skywalk import SkywalkPhone
except ImportError:
    SkywalkPhone = None  # type: ignore[assignment]

SKYWALK_BIN = "/Applications/HFPilot.app/Contents/Helpers/skywalk-hfp"
BOND_DIR = str(Path.home() / "Library" / "Application Support" / "HFPilot" / ".work" / "macos-hfp")
PHONE_JSON = str(Path(BOND_DIR) / "phone.json")
ENV_FILE = "/tmp/gemini_live.env"
MODEL = os.environ.get("CALLPILOT_GEMINI_MODEL", "models/gemini-4-live")
GEMINI_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

DTMF_FREQS = {
    "1": (697, 1209), "2": (697, 1336), "3": (697, 1477), "A": (697, 1633),
    "4": (770, 1209), "5": (770, 1336), "6": (770, 1477), "B": (770, 1633),
    "7": (852, 1209), "8": (852, 1336), "9": (852, 1477), "C": (852, 1633),
    "*": (941, 1209), "0": (941, 1336), "#": (941, 1477), "D": (941, 1633),
}


def generate_dtmf_pcm(digits: str, sample_rate: int = 16000, tone_ms: int = 160, gap_ms: int = 80) -> bytes:
    """生成标准带内 DTMF 双音多频 16-bit LE Mono PCM（源自 pipecat audio/dtmf 思路），用于 IVR 按键导航。"""
    out = bytearray()
    tone_samples = max(1, int(sample_rate * tone_ms / 1000))
    gap_bytes = bytes(max(0, int(sample_rate * gap_ms / 1000)) * 2)
    amp = 10000.0  # 温和电平，避免在 SCO 8k/16k 信道削波
    for ch in str(digits or "").upper():
        pair = DTMF_FREQS.get(ch)
        if not pair:
            continue
        f1, f2 = pair
        for i in range(tone_samples):
            t = i / sample_rate
            # 10ms 淡入淡出包络，消除按键爆音
            env = 1.0
            fade = min(tone_samples // 8, int(sample_rate * 0.008))
            if fade > 0:
                if i < fade:
                    env = i / fade
                elif i >= tone_samples - fade:
                    env = (tone_samples - 1 - i) / fade
            val = int(max(-32767, min(32767, env * amp * (math.sin(2.0 * math.pi * f1 * t) + math.sin(2.0 * math.pi * f2 * t)))))
            out.extend(struct.pack("<h", val))
        out.extend(gap_bytes)
    return bytes(out)


class CallJournal:
    """流式通话日志与转写落盘器（源自 HFPilot voice_agent/journal.py）。"""
    def __init__(self, record_dir: Path, number: str, provider: str, model: str):
        self.record_dir = record_dir
        self.record_dir.mkdir(parents=True, exist_ok=True)
        self.number = number
        self.provider = provider
        self.model = model
        self.started_at = time.time()
        self.events_path = record_dir / "events.jsonl"
        self.transcript_jsonl_path = record_dir / "transcript.jsonl"
        self.turns: list[dict] = []
        self.end_reason = ""
        self.resumption_handle = ""

    def log_event(self, kind: str, **payload) -> None:
        entry = {
            "ts": round(time.time() - self.started_at, 3),
            "at": datetime.now().isoformat(timespec="seconds"),
            "kind": kind,
            **payload,
        }
        with self.events_path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(entry, ensure_ascii=False) + "\n")
            fp.flush()

    def append_transcript(self, speaker: str, text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        now_rel = round(time.time() - self.started_at, 3)
        if self.turns and self.turns[-1]["speaker"] == speaker and (now_rel - self.turns[-1]["ts"]) <= 2.0:
            self.turns[-1]["text"] = (self.turns[-1]["text"] + " " + cleaned).strip()
            self.turns[-1]["ts"] = now_rel
        else:
            self.turns.append({"speaker": speaker, "text": cleaned, "ts": now_rel})
        with self.transcript_jsonl_path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps({"ts": now_rel, "speaker": speaker, "text": cleaned}, ensure_ascii=False) + "\n")
            fp.flush()

    def finalize(self, end_reason: str = "") -> Path:
        if end_reason:
            self.end_reason = end_reason
        duration_sec = round(max(0.0, time.time() - self.started_at), 1)
        lines = [f"[{t['ts']:6.1f}s] {t['speaker']}: {t['text']}" for t in self.turns]
        (self.record_dir / "transcript.txt").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        summary = {
            "number": self.number,
            "provider": self.provider,
            "model": self.model,
            "duration_sec": duration_sec,
            "turn_count": len(self.turns),
            "end_reason": self.end_reason or "completed",
            "ended_at": datetime.now().isoformat(timespec="seconds"),
            "preview": " / ".join(f"{t['speaker']}: {t['text'][:40]}" for t in self.turns[:4]),
        }
        out_path = self.record_dir / "summary.json"
        out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        return out_path


def classify_greeting(text: str) -> str:
    """AMD (Answering Machine / IVR Detection): 识别接通首句为 human / ivr / voicemail。"""
    t = (text or "").lower()
    voicemail_kw = (
        "语音信箱", "留言", "无人接听", "无法接通", "您拨打的电话", "关机", "不在服务区",
        "voicemail", "leave a message", "after the tone", "not available",
    )
    ivr_kw = (
        "请按", "分机", "按键", "人工服务", "欢迎致电", "业务查询", "返回上一级",
        "press 1", "press 0", "press ", "extension", "main menu", "for sales", "for support",
    )
    if any(k in t for k in voicemail_kw):
        return "voicemail"
    if any(k in t for k in ivr_kw):
        return "ivr"
    return "human"


def run_rehearse_mode(prompt: str, tts_voice: str = "zh-CN-XiaoxiaoNeural", text: str = "") -> Path:
    """免蓝牙本地彩排模式（源自 HFPilot v0.1.2）：不拨真号，生成可播放测试录音与摘要。"""
    import math
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    rec_root = Path.home() / ".local" / "share" / "callpilot" / "call_records"
    rec_dir = rec_root / f"{ts}_rehearse"
    rec_dir.mkdir(parents=True, exist_ok=True)
    journal = CallJournal(rec_dir, number="rehearse-local", provider="rehearse", model=tts_voice)
    sample_line = (text or prompt[:60] or "您好，这是灵犀外呼免蓝牙彩排测试。").strip()
    journal.append_transcript("助手", sample_line)
    journal.append_transcript("彩排", "已收到，本地通道与录音落盘正常。")
    wav_path = rec_dir / "conversation.wav"
    sr = 16000
    dur = 2.0
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        frames = [
            struct.pack("<h", int(11000 * min(1.0, (i / sr) * 20) * min(1.0, (dur - i / sr) * 10) * math.sin(2 * math.pi * (523.25 if (i / sr) < 1.0 else 659.25) * (i / sr))))
            for i in range(int(sr * dur))
        ]
        w.writeframes(b"".join(frames))
    summary_path = journal.finalize(end_reason="rehearse_ok")
    print(f"[REHEARSE] 免蓝牙彩排完成: {wav_path} ({wav_path.stat().st_size} bytes)", flush=True)
    print(f"[JOURNAL] 彩排摘要已保存: {summary_path}", flush=True)
    return summary_path


def build_gemini_setup_msg(
    prompt: str,
    voice_name: str = "Aoede",
    silence_ms: int = 550,
    model: str = MODEL,
    resumption_handle: str = "",
) -> dict:
    """构建 Gemini Live P0 生产级 setup 消息（双轨转写 + 上下文压缩 + 会话续传 + AMD/IVR + end_call/send_dtmf/create_booking）。"""
    amd_guard = (
        "\n\n[AMD/IVR 首句识别守卫] 接通前 3 秒先判断对方类型："
        "1) 若听到语音导航菜单（如“请按1”“press 1”），保持简短并调用 send_dtmf 按对应按键；"
        "2) 若听到语音信箱/无人接听/留言提示，简短留一句回电说明后调用 end_call 挂机；"
        "3) 若为真人接听，正常自然简短对话。"
    )
    setup: dict = {
        "model": model,
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {"voiceName": voice_name}
                }
            },
        },
        "systemInstruction": {"parts": [{"text": prompt + amd_guard}]},
        "inputAudioTranscription": {},
        "outputAudioTranscription": {},
        "contextWindowCompression": {"slidingWindow": {}},
        "sessionResumption": {"handle": resumption_handle} if resumption_handle else {},
        "realtimeInputConfig": {
            "automaticActivityDetection": {
                "disabled": False,
                "startOfSpeechSensitivity": "START_SENSITIVITY_HIGH",
                "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
                "prefixPaddingMs": 120,
                "silenceDurationMs": max(300, int(silence_ms)),
            }
        },
        "tools": [
            {
                "functionDeclarations": [
                    {
                        "name": "end_call",
                        "description": "当对方表示要挂断或通话自然结束时，先简短道别，再调用此工具挂断电话。",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "reason": {"type": "STRING", "description": "挂断原因"},
                                "farewell": {"type": "STRING", "description": "最后一句简短道别语"},
                            },
                            "required": ["reason"],
                        },
                    },
                    {
                        "name": "send_dtmf",
                        "description": "当电话进入语音导航(IVR)提示按数字键(如按1转人工、按#确认)时发送按键音。",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "digits": {"type": "STRING", "description": "要按的数字或符号，如 '1' 或 '0#'"}
                            },
                            "required": ["digits"],
                        },
                    },
                    {
                        "name": "create_booking",
                        "description": "当通话中双方确认了预约、订位、回访或待办事项（含时间/人数/地点/姓名等关键信息）时，调用此工具保存并返回预约单号。",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "summary": {"type": "STRING", "description": "简明准确的确认单摘要（如：今晚7点Mario Bistro两人靠窗位，姓名Tom）"}
                            },
                            "required": ["summary"],
                        },
                    },
                ]
            }
        ],
    }
    return {"setup": setup}


BOOKINGS_FILE = Path.home() / ".local" / "share" / "callpilot" / "bookings.json"


def save_shared_booking(summary: str, source: str = "hfp-live-tool") -> dict:
    """将确认单原子写入与 Web/Twilio 桥共享的 bookings.json。"""
    import random
    from datetime import datetime, timezone

    text = (summary or "").strip() or "Phone booking"
    BOOKINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    items = []
    if BOOKINGS_FILE.exists():
        try:
            loaded = json.loads(BOOKINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                items = loaded
        except Exception:
            items = []
    rec = {
        "id": f"CP-{random.randint(10000, 99999)}",
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": text,
        "source": source,
        "status": "confirmed",
    }
    items.insert(0, rec)
    tmp = BOOKINGS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items[:100], ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, BOOKINGS_FILE)
    return rec

DEFAULT_NOTICE = (
    "您好！这里是智能通知中心。"
    "通知您，明天12月17日周四下午两点到五点的“直播带货实操课”。"
    "因为企业微信暂未加上您，特意致电提醒，请您明天准时参加，谢谢您，再见！"
)

DEFAULT_LIVE_PROMPT = (
    "你是一位声音自然、反应极快的中文语音通话助手。正在通过真实电话与对方实时聊天。"
    "请用简短、口语化、自然亲切的中文回复，每次回复尽量控制在1到3句话以内，不要念标点符号或列表。"
    "如果对方明确表示要挂电话或说再见，请简短道别后调用 end_call 工具挂断电话。"
)


class StatefulResampler:
    """吸收 HFPilot PCMResampler：有状态连续重采样，消除块边界咔哒声"""
    def __init__(self, src_rate: int, dst_rate: int):
        self.src_rate = src_rate
        self.dst_rate = dst_rate
        self.pts = 0
        self.resampler = AudioResampler(format="s16", layout="mono", rate=dst_rate)

    def feed(self, pcm: bytes) -> bytes:
        if not pcm or self.src_rate == self.dst_rate:
            return pcm
        frame = AudioFrame(format="s16", layout="mono", samples=len(pcm) // 2)
        frame.planes[0].update(pcm)
        frame.sample_rate = self.src_rate
        frame.pts = self.pts
        frame.time_base = Fraction(1, self.src_rate)
        self.pts += frame.samples
        return b"".join(
            f.to_ndarray().astype("<i2", copy=False).tobytes()
            for f in self.resampler.resample(frame)
        )


def load_api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("GEMINI_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError(f"未找到 GEMINI_API_KEY（环境变量或 {ENV_FILE}）")


def ensure_socks5_tunnel(port: int = 10808, host_alias: str = "") -> str:
    """优先复用本机已存活的 SOCKS5/Clash 代理端口，仅在显式配置 SSH 别名时拉起隧道。"""
    def is_open(p: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.4)
            return s.connect_ex(("127.0.0.1", p)) == 0

    if is_open(port):
        return f"socks5h://127.0.0.1:{port}"
    alias = (host_alias or os.environ.get("CALLPILOT_SSH_TUNNEL_HOST", "")).strip()
    if alias and alias != "your-vps-alias":
        print(f"[NET] 本地 {port} 隧道未启动，正在自动拉起 ssh -fN -D 127.0.0.1:{port} {alias} ...", flush=True)
        subprocess.run(
            ["ssh", "-fN", "-o", "ConnectTimeout=5", "-D", f"127.0.0.1:{port}", alias],
            check=False,
        )
        for _ in range(20):
            if is_open(port):
                return f"socks5h://127.0.0.1:{port}"
            time.sleep(0.2)
    # 兜底检测本机 Clash Verge 混合端口（7897 / 7890）
    for fallback_port in (7897, 7890):
        if is_open(fallback_port):
            return f"socks5h://127.0.0.1:{fallback_port}"
    print("[NET] 未检测到本地 SOCKS5 代理端口，回退直连/系统代理", flush=True)
    return ""


def prepare_phone(buffer_ms: int = 200) -> tuple[SkywalkPhone, dict]:
    cfg = json.load(open(PHONE_JSON, encoding="utf-8"))
    address = cfg["address"]
    bond_file = os.path.join(BOND_DIR, cfg["bond"])
    subprocess.run(["pkill", "-x", "HFPilot"], check=False)
    subprocess.run(["pkill", "-x", "HFPilotBackend"], check=False)
    os.makedirs("/tmp/hfp_gemini_logs", exist_ok=True)
    phone = SkywalkPhone(
        address=address,
        binary=SKYWALK_BIN,
        bond_file=bond_file,
        timeout=90,
        log_root="/tmp/hfp_gemini_logs",
        buffer_ms=buffer_ms,
    )
    return phone, cfg


def synthesize_pcm(text: str, voice: str = "zh-CN-XiaoxiaoNeural", rate_str: str = "+15%", sample_rate: int = 16000) -> bytes:
    mp3_path = "/tmp/hfp_broadcast.mp3"
    wav_path = "/tmp/hfp_broadcast.wav"
    subprocess.run(
        [
            "/opt/homebrew/bin/edge-tts",
            "--voice", voice,
            "--rate", rate_str,
            "--pitch=+0Hz",
            "--text", text,
            "--write-media", mp3_path,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["afconvert", "-f", "WAVE", "-d", f"LEI16@{sample_rate}", "-c", "1", mp3_path, wav_path],
        check=True,
    )
    with wave.open(wav_path, "rb") as w:
        return w.readframes(w.getnframes())


async def run_broadcast(number: str, text: str, voice: str, rate_str: str):
    print(f"[TTS] 预合成语音 ({voice} {rate_str})...", flush=True)
    pcm_16k = synthesize_pcm(text, voice=voice, rate_str=rate_str, sample_rate=16000)
    print(f"[TTS] 完成 ({len(pcm_16k)}B, 约 {len(pcm_16k)/32000:.1f} 秒)", flush=True)

    phone, cfg = prepare_phone(buffer_ms=200)
    await asyncio.sleep(0.3)

    try:
        print(f"[HFP] 蓝牙连接 {cfg.get('name')} ({cfg['address']})...", flush=True)
        await phone.start()
        call_id = phone.outgoing_call()
        print(f"[HFP] 正在拨打 {number} ...", flush=True)
        await phone.dial(number, call_id)

        print("[HFP] 等待对方接听 (最多 35 秒)...", flush=True)
        await phone.wait(lambda: phone.state.get("call") == 1, 35)
        await phone.wait(lambda: phone.state.get("rate") in (8000, 16000), 10)
        sco_rate = phone.state.get("rate") or 16000
        await phone.request("audio-start", int(call_id), rate=sco_rate)
        print(f"[HFP] 已接通 ({sco_rate}Hz)！0ms 极速开播...", flush=True)

        resampler = StatefulResampler(16000, sco_rate)
        pcm_play = resampler.feed(pcm_16k)
        frame_bytes = (sco_rate // 50) * 2
        full_pcm = bytes(frame_bytes * 15) + pcm_play + bytes(frame_bytes * 30)

        loop = asyncio.get_running_loop()
        stop_ev = asyncio.Event()
        pcm_state = {"epoch": None, "credits": 0, "sent": 0}
        withheld = phone.playback_frames - phone.playback_target_frames

        async def credit_reader():
            while not stop_ev.is_set():
                if phone.state.get("call") != 1:
                    stop_ev.set()
                    break
                try:
                    pkt = await asyncio.wait_for(loop.sock_recv(phone.pcm, 1024), timeout=0.3)
                except asyncio.TimeoutError:
                    continue
                except Exception:
                    break
                if pkt and pkt[0] == 3 and len(pkt) == 9:
                    ep, cr = struct.unpack("<II", pkt[1:9])
                    if ep != pcm_state["epoch"]:
                        pcm_state["epoch"] = ep
                        pcm_state["sent"] = 0
                    pcm_state["credits"] = cr

        reader_task = asyncio.create_task(credit_reader())
        try:
            pos = 0
            total_frames = len(full_pcm) // frame_bytes
            while pos + frame_bytes <= len(full_pcm) and not stop_ev.is_set():
                if phone.state.get("call") != 1:
                    print("[HFP] 对方已提前挂断", flush=True)
                    break
                while (pcm_state["epoch"] is None or pcm_state["sent"] >= pcm_state["credits"] - withheld) and not stop_ev.is_set():
                    await asyncio.sleep(0.005)
                if stop_ev.is_set() or pcm_state["epoch"] is None:
                    break
                chunk = full_pcm[pos:pos + frame_bytes]
                pos += frame_bytes
                await loop.sock_sendall(phone.pcm, struct.pack("<I", pcm_state["epoch"]) + chunk)
                pcm_state["sent"] += 1
            print(f"[DONE] 播报完毕 ({pcm_state['sent']}/{total_frames} 帧)，自动挂断...", flush=True)
            await asyncio.sleep(0.8)
            try:
                await phone.hangup(call_id)
            except Exception:
                pass
        finally:
            stop_ev.set()
            reader_task.cancel()
    finally:
        try:
            await phone.stop()
        except Exception:
            pass
        print("[DONE] 本次外呼已结束并清理完成", flush=True)


async def run_live(
    number: str,
    prompt: str,
    voice_name: str = "Aoede",
    silence_ms: int = 550,
    max_duration: int = 300,
    record: bool = False,
    model: str = MODEL,
    idle_timeout: int = 25,
):
    api_key = load_api_key()
    proxy_url = ensure_socks5_tunnel(10808)
    ws_uri = f"{GEMINI_WS_URL}?key={api_key}"

    phone, cfg = prepare_phone(buffer_ms=200)
    await asyncio.sleep(0.3)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    rec_root = Path.home() / ".local" / "share" / "callpilot" / "call_records"
    rec_dir = rec_root / f"{ts}_{number.lstrip('+')}"
    journal = CallJournal(rec_dir, number=number, provider="gemini_live", model=model)
    journal.log_event("dial_init", proxy=proxy_url or "direct")
    wav_in = wav_out = None
    end_reason = "completed"

    try:
        print(f"[HFP] 蓝牙连接 {cfg.get('name')} ({cfg['address']})...", flush=True)
        await phone.start()
        call_id = phone.outgoing_call()
        print(f"[HFP] 正在拨打 {number}（响铃期同步预连 {model}）...", flush=True)
        await phone.dial(number, call_id)

        # 响铃期并行预连 Gemini Live WebSocket
        t0 = time.monotonic()
        connect_kwargs = {"max_size": 8 * 1024 * 1024, "ping_interval": 20}
        if proxy_url:
            connect_kwargs["proxy"] = proxy_url

        async with websockets.connect(ws_uri, **connect_kwargs) as ws:
            setup_msg = build_gemini_setup_msg(
                prompt=prompt,
                voice_name=voice_name,
                silence_ms=silence_ms,
                model=model,
            )
            await ws.send(json.dumps(setup_msg))
            setup_resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if "setupComplete" not in setup_resp:
                raise RuntimeError(f"Gemini Live setup 失败: {setup_resp}")
            print(f"[LIVE] Gemini Live 预连就绪 ({(time.monotonic()-t0)*1000:.0f}ms, model={model}, proxy={proxy_url or 'direct'})", flush=True)
            journal.log_event("setup_complete", latency_ms=round((time.monotonic() - t0) * 1000))

            print("[HFP] 等待对方接听 (最多 35 秒)...", flush=True)
            await phone.wait(lambda: phone.state.get("call") == 1, 35)
            await phone.wait(lambda: phone.state.get("rate") in (8000, 16000), 10)
            sco_rate = phone.state.get("rate") or 16000
            await phone.request("audio-start", int(call_id), rate=sco_rate)
            print(f"[HFP] 已接通 ({sco_rate}Hz)！进入双向实时语音对话...", flush=True)
            journal.log_event("answered", sco_rate=sco_rate)

            if record:
                wav_in = wave.open(str(rec_dir / "caller.wav"), "wb")
                wav_in.setnchannels(1); wav_in.setsampwidth(2); wav_in.setframerate(sco_rate)
                wav_out = wave.open(str(rec_dir / "assistant.wav"), "wb")
                wav_out.setnchannels(1); wav_out.setsampwidth(2); wav_out.setframerate(sco_rate)

            # 主动开场打招呼
            await ws.send(json.dumps({
                "clientContent": {
                    "turns": [{"role": "user", "parts": [{"text": "电话已接通，请用一句简短自然的话向对方打招呼。"}]}],
                    "turnComplete": True,
                }
            }))

            frame_bytes = (sco_rate // 50) * 2
            silence_frame = bytes(frame_bytes)
            up_resampler = StatefulResampler(sco_rate, 16000)
            down_resampler = StatefulResampler(24000, sco_rate)
            withheld = phone.playback_frames - phone.playback_target_frames

            loop = asyncio.get_running_loop()
            stop_ev = asyncio.Event()
            credit_ev = asyncio.Event()
            outgoing: asyncio.Queue[bytes] = asyncio.Queue(maxsize=60)
            pcm_state = {"epoch": None, "credits": 0, "sent": 0, "primed": False}
            hangup_deadline = {"ts": None}
            activity_state = {"last_active": time.monotonic(), "idle_nudged": False}

            def enqueue_pcm_frames(pcm_sco: bytes) -> None:
                for off in range(0, len(pcm_sco), frame_bytes):
                    chunk = pcm_sco[off:off + frame_bytes]
                    if len(chunk) < frame_bytes:
                        chunk = chunk + bytes(frame_bytes - len(chunk))
                    if outgoing.full():
                        try:
                            outgoing.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                    outgoing.put_nowait(chunk)

            async def hfp_recv_and_send_gemini():
                nonlocal end_reason
                mic_buf = bytearray()
                while not stop_ev.is_set():
                    if phone.state.get("call") != 1:
                        print("[HFP] 对方已挂断", flush=True)
                        end_reason = "remote_hangup"
                        stop_ev.set()
                        break
                    try:
                        pkt = await asyncio.wait_for(loop.sock_recv(phone.pcm, 1024), timeout=0.2)
                    except asyncio.TimeoutError:
                        continue
                    except Exception:
                        stop_ev.set()
                        break
                    if not pkt:
                        continue
                    kind = pkt[0]
                    if kind == 3 and len(pkt) == 9:
                        ep, cr = struct.unpack("<II", pkt[1:9])
                        if ep != pcm_state["epoch"]:
                            pcm_state["epoch"] = ep
                            pcm_state["sent"] = 0
                            pcm_state["primed"] = False
                        pcm_state["credits"] = cr
                        credit_ev.set()
                    elif kind == 1 and len(pkt) > 9:
                        raw = pkt[9:]
                        if wav_in:
                            wav_in.writeframesraw(raw)
                        pcm_16k = up_resampler.feed(raw)
                        mic_buf.extend(pcm_16k)
                        # 每 40ms (1280B @ 16kHz) 打包发给 Gemini，压低上行延迟
                        if len(mic_buf) >= 1280:
                            chunk = bytes(mic_buf)
                            mic_buf.clear()
                            await ws.send(json.dumps({
                                "realtimeInput": {
                                    "audio": {
                                        "mimeType": "audio/pcm;rate=16000",
                                        "data": base64.b64encode(chunk).decode("ascii"),
                                    }
                                }
                            }))

            async def gemini_recv():
                nonlocal end_reason
                out_buf = bytearray()
                async for raw_msg in ws:
                    if stop_ev.is_set():
                        break
                    msg = json.loads(raw_msg)
                    sru = msg.get("sessionResumptionUpdate")
                    if sru and sru.get("newHandle"):
                        journal.resumption_handle = str(sru["newHandle"])
                        journal.log_event("session_resumption_update")
                    if msg.get("goAway"):
                        journal.log_event("go_away", detail=msg.get("goAway"))
                        print(f"[LIVE] 收到服务端 goAway 预警: {msg.get('goAway')}", flush=True)
                    sc = msg.get("serverContent")
                    if sc:
                        in_tr = (sc.get("inputTranscription") or {}).get("text")
                        if in_tr:
                            activity_state["last_active"] = time.monotonic()
                            activity_state["idle_nudged"] = False
                            journal.append_transcript("对方", in_tr)
                            print(f"[对方] {in_tr}", flush=True)
                        out_tr = (sc.get("outputTranscription") or {}).get("text")
                        if out_tr:
                            activity_state["last_active"] = time.monotonic()
                            journal.append_transcript("助手", out_tr)
                            print(f"[助手] {out_tr}", flush=True)
                        if sc.get("interrupted"):
                            activity_state["last_active"] = time.monotonic()
                            out_buf.clear()
                            while not outgoing.empty():
                                try:
                                    outgoing.get_nowait()
                                except asyncio.QueueEmpty:
                                    break
                            pcm_state["primed"] = False
                            journal.log_event("barge_in")
                            print("[LIVE] 检测到对方插话，已清空播放缓冲", flush=True)
                        mt = sc.get("modelTurn")
                        if mt:
                            activity_state["last_active"] = time.monotonic()
                            for part in mt.get("parts", []):
                                inline = part.get("inlineData")
                                if inline and inline.get("data"):
                                    pcm_24k = base64.b64decode(inline["data"])
                                    pcm_sco = down_resampler.feed(pcm_24k)
                                    out_buf.extend(pcm_sco)
                                    while len(out_buf) >= frame_bytes:
                                        frame = bytes(out_buf[:frame_bytes])
                                        del out_buf[:frame_bytes]
                                        if outgoing.full():
                                            try:
                                                outgoing.get_nowait()
                                            except asyncio.QueueEmpty:
                                                pass
                                        outgoing.put_nowait(frame)
                    tc = msg.get("toolCall")
                    if tc:
                        for fc in tc.get("functionCalls", []):
                            fname = fc.get("name")
                            fargs = fc.get("args") or {}
                            if fname == "end_call":
                                end_reason = str(fargs.get("reason") or "ai_end_call")
                                print(f"[LIVE] AI 请求挂断 (5s 告别保护): {fargs}", flush=True)
                                journal.log_event("end_call_requested", args=fargs)
                                await ws.send(json.dumps({
                                    "toolResponse": {
                                        "functionResponses": [{
                                            "id": fc.get("id"),
                                            "name": "end_call",
                                            "response": {"status": "hanging_up_after_farewell"},
                                        }]
                                    }
                                }))
                                # 源自 HFPilot ending.py：固定 5 秒告别保护倒计时，确保告别语播完
                                if hangup_deadline["ts"] is None:
                                    hangup_deadline["ts"] = time.monotonic() + 5.0
                            elif fname == "send_dtmf":
                                digits = str(fargs.get("digits") or "").strip()
                                dtmf_pcm = generate_dtmf_pcm(digits, sample_rate=sco_rate)
                                enqueue_pcm_frames(dtmf_pcm)
                                journal.log_event("dtmf_sent", digits=digits)
                                print(f"[LIVE] 已发送带内 DTMF 按键: {digits}", flush=True)
                                await ws.send(json.dumps({
                                    "toolResponse": {
                                        "functionResponses": [{
                                            "id": fc.get("id"),
                                            "name": "send_dtmf",
                                            "response": {"status": "sent", "digits": digits},
                                        }]
                                    }
                                }))
                            elif fname == "create_booking":
                                summary = str(fargs.get("summary") or "").strip() or "Phone booking"
                                rec = save_shared_booking(summary, source="hfp-live-tool")
                                journal.log_event("booking_created", booking=rec)
                                print(f"[LIVE] 已写入共享预约单: {rec['id']} | {summary}", flush=True)
                                await ws.send(json.dumps({
                                    "toolResponse": {
                                        "functionResponses": [{
                                            "id": fc.get("id"),
                                            "name": "create_booking",
                                            "response": {"ok": True, "booking_id": rec["id"], "status": "confirmed"},
                                        }]
                                    }
                                }))

            async def idle_watchdog():
                nonlocal end_reason
                if idle_timeout <= 0:
                    return
                while not stop_ev.is_set():
                    await asyncio.sleep(2.0)
                    if hangup_deadline["ts"] is not None:
                        continue
                    idle_sec = time.monotonic() - activity_state["last_active"]
                    if idle_sec >= idle_timeout and not activity_state["idle_nudged"]:
                        activity_state["idle_nudged"] = True
                        activity_state["last_active"] = time.monotonic()
                        journal.log_event("idle_nudge", idle_sec=round(idle_sec, 1))
                        try:
                            await ws.send(json.dumps({
                                "clientContent": {
                                    "turns": [{"role": "user", "parts": [{"text": "对方已沉默较长时间，请温和简短地询问对方是否还在听。"}]}],
                                    "turnComplete": True,
                                }
                            }))
                        except Exception:
                            pass
                    elif idle_sec >= idle_timeout and activity_state["idle_nudged"]:
                        print(f"[LIVE] 连续静音超时 ({idle_timeout}s×2)，自动安全挂断", flush=True)
                        end_reason = "idle_timeout"
                        journal.log_event("idle_timeout_hangup")
                        stop_ev.set()
                        break

            async def hfp_play():
                nonlocal end_reason
                prefill = max(2, phone.output_prefill_frames)
                start_ts = time.monotonic()
                while not stop_ev.is_set():
                    if time.monotonic() - start_ts > max_duration:
                        print("[LIVE] 达到最大通话时长，自动挂断", flush=True)
                        end_reason = "max_duration"
                        stop_ev.set()
                        break
                    if hangup_deadline["ts"] and time.monotonic() >= hangup_deadline["ts"] and outgoing.empty():
                        stop_ev.set()
                        break
                    try:
                        await asyncio.wait_for(credit_ev.wait(), timeout=0.1)
                    except asyncio.TimeoutError:
                        continue
                    credit_ev.clear()
                    while pcm_state["epoch"] is not None and pcm_state["sent"] < pcm_state["credits"] - withheld:
                        if stop_ev.is_set():
                            break
                        if not pcm_state["primed"] and outgoing.qsize() >= prefill:
                            pcm_state["primed"] = True
                        if pcm_state["primed"]:
                            buffered = phone.playback_frames - (pcm_state["credits"] - pcm_state["sent"])
                            wait = max(0.005, buffered * 0.02 - 0.04)
                            try:
                                frame = await asyncio.wait_for(outgoing.get(), timeout=wait)
                            except asyncio.TimeoutError:
                                pcm_state["primed"] = False
                                frame = silence_frame
                        else:
                            frame = silence_frame
                        if wav_out:
                            wav_out.writeframesraw(frame)
                        await loop.sock_sendall(phone.pcm, struct.pack("<I", pcm_state["epoch"]) + frame)
                        pcm_state["sent"] += 1

            tasks = [
                asyncio.create_task(hfp_recv_and_send_gemini()),
                asyncio.create_task(gemini_recv()),
                asyncio.create_task(hfp_play()),
                asyncio.create_task(idle_watchdog()),
            ]
            try:
                await stop_ev.wait()
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                try:
                    await phone.hangup(call_id)
                except Exception:
                    pass
    finally:
        summary_path = journal.finalize(end_reason=end_reason)
        print(f"[JOURNAL] 通话转写与摘要已保存: {summary_path}", flush=True)
        try:
            summary_obj = json.loads(summary_path.read_text(encoding="utf-8"))
            preview = str(summary_obj.get("preview") or "通话已归档")[:100].replace('"', "'")
            reason_txt = str(summary_obj.get("end_reason") or "completed").replace('"', "'")
            if sys.platform == "darwin":
                subprocess.Popen(
                    ["osascript", "-e", f'display notification "{preview}" with title "灵犀外呼 · 通话结束 ({reason_txt})"'],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            hook_url = os.environ.get("CALLPILOT_WEBHOOK_URL", "").strip()
            if hook_url:
                import urllib.request as _ureq
                req = _ureq.Request(
                    hook_url,
                    data=json.dumps(summary_obj, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with _ureq.urlopen(req, timeout=5):
                    pass
                print(f"[WEBHOOK] 已推送通话摘要至 {hook_url}", flush=True)
        except Exception as _notify_exc:
            print(f"[NOTIFY] 通知/Webhook 跳过: {_notify_exc}", flush=True)
        if wav_in:
            wav_in.close()
        if wav_out:
            wav_out.close()
        if record and rec_dir and (rec_dir / "caller.wav").exists():
            try:
                from voice_agent.skywalk_audio import mix_recordings
                mix_recordings(rec_dir)
                print(f"[REC] 已保存双轨与混音录音: {rec_dir / 'conversation.wav'}", flush=True)
            except Exception as e:
                print(f"[REC] 混音失败: {e}", flush=True)
        try:
            await phone.stop()
        except Exception:
            pass
        print("[DONE] 本次实时通话已结束并清理完成", flush=True)


async def run_qwen_omni(
    number: str,
    prompt: str,
    voice_name: str = "Cherry",
    silence_ms: int = 400,
    max_duration: int = 300,
    record: bool = False,
):
    """阿里云通义千问 Qwen-Omni-Turbo-Realtime（国内直连免代理，支持粤语及多方言）"""
    api_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("未找到 DASHSCOPE_API_KEY（请在 CallPilot「模型与音色」填入阿里云 DashScope API Key）")

    ws_uri = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-omni-turbo-realtime"
    headers = {"Authorization": f"Bearer {api_key}"}

    phone, cfg = prepare_phone(buffer_ms=200)
    await asyncio.sleep(0.3)

    rec_dir = None
    wav_in = wav_out = None
    if record:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        rec_root = Path.home() / ".local" / "share" / "callpilot" / "call_records"
        rec_dir = rec_root / f"{ts}_{number.lstrip('+')}_qwen"
        rec_dir.mkdir(parents=True, exist_ok=True)

    try:
        print(f"[HFP] 蓝牙连接 {cfg.get('name')} ({cfg['address']})...", flush=True)
        await phone.start()
        call_id = phone.outgoing_call()
        print(f"[HFP] 正在拨打 {number}（国内直连 Qwen-Omni Realtime）...", flush=True)
        await phone.dial(number, call_id)

        t0 = time.monotonic()
        async with websockets.connect(ws_uri, additional_headers=headers, max_size=8 * 1024 * 1024, ping_interval=20) as ws:
            await ws.send(json.dumps({
                "type": "session.update",
                "session": {
                    "modalities": ["audio", "text"],
                    "voice": voice_name,
                    "input_audio_format": "pcm16",
                    "output_audio_format": "pcm16",
                    "instructions": prompt,
                    "turn_detection": {
                        "type": "server_vad",
                        "threshold": 0.5,
                        "silence_duration_ms": silence_ms,
                    },
                },
            }))
            print(f"[QWEN] 通义千问直连就绪 ({(time.monotonic()-t0)*1000:.0f}ms, 免代理)", flush=True)

            print("[HFP] 等待对方接听 (最多 35 秒)...", flush=True)
            await phone.wait(lambda: phone.state.get("call") == 1, 35)
            await phone.wait(lambda: phone.state.get("rate") in (8000, 16000), 10)
            sco_rate = phone.state.get("rate") or 16000
            await phone.request("audio-start", int(call_id), rate=sco_rate)
            print(f"[HFP] 已接通 ({sco_rate}Hz)！进入通义千问实时通话...", flush=True)

            if record and rec_dir:
                wav_in = wave.open(str(rec_dir / "caller.wav"), "wb")
                wav_in.setnchannels(1); wav_in.setsampwidth(2); wav_in.setframerate(sco_rate)
                wav_out = wave.open(str(rec_dir / "assistant.wav"), "wb")
                wav_out.setnchannels(1); wav_out.setsampwidth(2); wav_out.setframerate(sco_rate)

            await ws.send(json.dumps({
                "type": "response.create",
                "response": {"modalities": ["audio", "text"], "instructions": "电话已接通，请用一句简短自然的话向对方打招呼。"},
            }))

            frame_bytes = (sco_rate // 50) * 2
            silence_frame = bytes(frame_bytes)
            up_resampler = StatefulResampler(sco_rate, 16000)
            down_resampler = StatefulResampler(24000, sco_rate)
            withheld = phone.playback_frames - phone.playback_target_frames

            loop = asyncio.get_running_loop()
            stop_ev = asyncio.Event()
            credit_ev = asyncio.Event()
            outgoing: asyncio.Queue[bytes] = asyncio.Queue(maxsize=40)
            pcm_state = {"epoch": None, "credits": 0, "sent": 0, "primed": False}

            async def hfp_recv():
                mic_buf = bytearray()
                while not stop_ev.is_set():
                    if phone.state.get("call") != 1:
                        print("[HFP] 对方已挂断", flush=True)
                        stop_ev.set()
                        break
                    try:
                        pkt = await asyncio.wait_for(loop.sock_recv(phone.pcm, 1024), timeout=0.2)
                    except asyncio.TimeoutError:
                        continue
                    except Exception:
                        stop_ev.set()
                        break
                    if not pkt:
                        continue
                    kind = pkt[0]
                    if kind == 3 and len(pkt) == 9:
                        ep, cr = struct.unpack("<II", pkt[1:9])
                        if ep != pcm_state["epoch"]:
                            pcm_state["epoch"] = ep; pcm_state["sent"] = 0; pcm_state["primed"] = False
                        pcm_state["credits"] = cr
                        credit_ev.set()
                    elif kind == 1 and len(pkt) > 9:
                        raw = pkt[9:]
                        if wav_in:
                            wav_in.writeframesraw(raw)
                        mic_buf.extend(up_resampler.feed(raw))
                        if len(mic_buf) >= 1280:
                            chunk = bytes(mic_buf); mic_buf.clear()
                            await ws.send(json.dumps({
                                "type": "input_audio_buffer.append",
                                "audio": base64.b64encode(chunk).decode("ascii"),
                            }))

            async def qwen_recv():
                out_buf = bytearray()
                async for raw_msg in ws:
                    if stop_ev.is_set():
                        break
                    msg = json.loads(raw_msg)
                    t = msg.get("type", "")
                    if t == "input_audio_buffer.speech_started":
                        out_buf.clear()
                        while not outgoing.empty():
                            try: outgoing.get_nowait()
                            except asyncio.QueueEmpty: break
                        pcm_state["primed"] = False
                        print("[QWEN] 检测到插话，已清空缓冲", flush=True)
                    elif t == "response.audio.delta" and msg.get("delta"):
                        pcm_24k = base64.b64decode(msg["delta"])
                        out_buf.extend(down_resampler.feed(pcm_24k))
                        while len(out_buf) >= frame_bytes:
                            frame = bytes(out_buf[:frame_bytes]); del out_buf[:frame_bytes]
                            if outgoing.full():
                                try: outgoing.get_nowait()
                                except asyncio.QueueEmpty: pass
                            outgoing.put_nowait(frame)

            async def hfp_play():
                prefill = max(2, phone.output_prefill_frames)
                start_ts = time.monotonic()
                while not stop_ev.is_set():
                    if time.monotonic() - start_ts > max_duration:
                        stop_ev.set(); break
                    try:
                        await asyncio.wait_for(credit_ev.wait(), timeout=0.1)
                    except asyncio.TimeoutError:
                        continue
                    credit_ev.clear()
                    while pcm_state["epoch"] is not None and pcm_state["sent"] < pcm_state["credits"] - withheld:
                        if stop_ev.is_set(): break
                        if not pcm_state["primed"] and outgoing.qsize() >= prefill:
                            pcm_state["primed"] = True
                        if pcm_state["primed"]:
                            buffered = phone.playback_frames - (pcm_state["credits"] - pcm_state["sent"])
                            wait = max(0.005, buffered * 0.02 - 0.04)
                            try:
                                frame = await asyncio.wait_for(outgoing.get(), timeout=wait)
                            except asyncio.TimeoutError:
                                pcm_state["primed"] = False; frame = silence_frame
                        else:
                            frame = silence_frame
                        if wav_out:
                            wav_out.writeframesraw(frame)
                        await loop.sock_sendall(phone.pcm, struct.pack("<I", pcm_state["epoch"]) + frame)
                        pcm_state["sent"] += 1

            tasks = [asyncio.create_task(hfp_recv()), asyncio.create_task(qwen_recv()), asyncio.create_task(hfp_play())]
            try:
                await stop_ev.wait()
            finally:
                for task in tasks: task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                try: await phone.hangup(call_id)
                except Exception: pass
    finally:
        if wav_in: wav_in.close()
        if wav_out: wav_out.close()
        if record and rec_dir and (rec_dir / "caller.wav").exists():
            try:
                from voice_agent.skywalk_audio import mix_recordings
                mix_recordings(rec_dir)
                print(f"[REC] 已保存混音录音: {rec_dir / 'conversation.wav'}", flush=True)
            except Exception:
                pass
        try: await phone.stop()
        except Exception: pass
        print("[DONE] 通义千问通话已结束并清理完成", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="M5 Mac 蓝牙 HFP AI 外呼工具 v2.0")
    ap.add_argument("number", nargs="?", default="+8613800138000")
    ap.add_argument("--live", action="store_true", help="启用双向实时对话模式 (Gemini Live / Qwen-Omni)")
    ap.add_argument("--provider", default="gemini_live", choices=["gemini_live", "qwen_omni"], help="实时语音模型引擎")
    ap.add_argument("--broadcast", action="store_true", help="启用本机 Edge-TTS 0延迟广播模式（默认）")
    ap.add_argument("--text", default=DEFAULT_NOTICE, help="广播模式播报文案")
    ap.add_argument("--tts-voice", default="zh-CN-XiaoxiaoNeural", help="Edge-TTS 音色")
    ap.add_argument("--tts-rate", default="+15%", help="Edge-TTS 语速")
    ap.add_argument("--prompt", default=DEFAULT_LIVE_PROMPT, help="Live 模式系统提示词")
    ap.add_argument("--live-voice", default="Aoede", help="预设音色 (Gemini: Aoede/Kore; Qwen: Cherry/Ethan)")
    ap.add_argument("--model", default=MODEL, help="Gemini Live 模型名（默认 models/gemini-4-live）")
    ap.add_argument("--silence-ms", type=int, default=550, help="VAD 静音判停毫秒数")
    ap.add_argument("--idle-timeout", type=int, default=25, help="静音超时追问/自动挂断秒数（0 关闭）")
    ap.add_argument("--max-duration", type=int, default=300, help="Live 模式最大通话秒数")
    ap.add_argument("--record", action="store_true", help="自动保存双轨与混音通话录音")
    ap.add_argument("--rehearse", action="store_true", help="免蓝牙本地彩排模式（不拨真号，生成测试录音与摘要）")
    args = ap.parse_args()

    if args.rehearse:
        run_rehearse_mode(prompt=args.prompt, tts_voice=args.tts_voice, text=args.text)
    elif args.live:
        if args.provider == "qwen_omni":
            asyncio.run(
                run_qwen_omni(
                    number=args.number,
                    prompt=args.prompt,
                    voice_name=args.live_voice if args.live_voice in ("Cherry", "Serena", "Ethan", "Chelsie") else "Cherry",
                    silence_ms=args.silence_ms,
                    max_duration=args.max_duration,
                    record=args.record,
                )
            )
        else:
            asyncio.run(
                run_live(
                    number=args.number,
                    prompt=args.prompt,
                    voice_name=args.live_voice,
                    silence_ms=args.silence_ms,
                    max_duration=args.max_duration,
                    record=args.record,
                    model=args.model,
                    idle_timeout=args.idle_timeout,
                )
            )
    else:
        asyncio.run(run_broadcast(args.number, args.text, args.tts_voice, args.tts_rate))
