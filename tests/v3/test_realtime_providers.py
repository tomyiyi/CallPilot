"""Offline tests. Server fixtures are authored independently of the adapter encoders."""

import asyncio
import base64
import gzip
import json
import math
import shutil
import struct
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

import pytest

import realtime_providers as rp


PROVIDERS = ("qwen_omni", "doubao_realtime", "openai_realtime", "gemini_live")
REALTIME = ("qwen_omni", "openai_realtime")
DOUBAO = "doubao_realtime"
GEMINI = "gemini_live"
ARGS = {"date": "2030-02-20", "time": "18:30", "party_size": 3}
SID = "demo-session"


def pcm(*values):
    return struct.pack(f"<{len(values)}h", *values)


def b64(data):
    return base64.b64encode(data).decode()


def reference(values, source, target):
    count = math.floor(Fraction(len(values) * target, source) + Fraction(1, 2))
    out = []
    for j in range(count):
        pos = Fraction(j * source, target)
        index = int(pos)
        left, right = values[index], values[min(index + 1, len(values) - 1)]
        out.append(math.floor(left + (right - left) * (pos - index) + Fraction(1, 2)))
    return pcm(*out)


@pytest.mark.parametrize("source,target", [(16000, 24000), (24000, 16000), (16000, 16000)])
@pytest.mark.parametrize("size", [1, 2, 17, 320, 1237])
def test_chunked_reference_no_phase_drift(source, target, size):
    values = [-32768, 32767, -100, 0, 320, 500, -200] * 313
    raw = pcm(*values)
    conv = rp.PCM16Resampler(source, target)
    chunks = [conv.process(raw[i:i + 2 * size]) for i in range(0, len(raw), 2 * size)]
    assert b"".join(chunks) + conv.flush() == reference(values, source, target)
    assert conv.flush() == b""


@pytest.mark.parametrize("count", [0, 1, 2, 3, 4, 5, 160, 321])
def test_resampler_short_lengths_and_endpoints(count):
    for source, target in [(24000, 16000), (16000, 24000)]:
        values = [i * -17 for i in range(count)]
        assert rp.resample_pcm16(pcm(*values), source, target) == reference(values, source, target)


def test_sample_alignment_and_reset():
    c = rp.PCM16Resampler(16000, 24000)
    assert c.process(pcm(0)) == pcm(0)
    with pytest.raises(ValueError, match="whole"):
        c.process(b"\0")
    assert c.process(b"") == b""
    assert c.process(pcm(300)) == pcm(200)
    assert c.flush() == pcm(300)
    c.process(pcm(-30000))
    c.reset()
    assert c.process(pcm(300, 600)) == pcm(300, 500)
    with pytest.raises(TypeError):
        c.process("text")


@pytest.mark.parametrize("pair", [(8000, 24000), (24000, 44100), (0, 16000)])
def test_invalid_rates(pair):
    with pytest.raises(ValueError):
        rp.PCM16Resampler(*pair)


def u32(n):
    return struct.pack(">I", n)


def sized(data):
    return u32(len(data)) + data


def server(event, payload, sid=SID, *, compressed=False):
    """Volcengine v1 full/audio server message, with an event and an ID."""
    audio = isinstance(payload, bytes)
    raw = payload if audio else json.dumps(payload).encode()
    header = bytes([0x11, 0xB4 if audio else 0x94, (0 if audio else 16) + compressed, 0])
    if compressed:
        raw = gzip.compress(raw)
    return header + u32(event) + sized(sid.encode()) + sized(raw)


def read_request(frame, event, *, audio=False):
    """Check every outbound Doubao field without using the library decoder."""
    assert frame[:4] == (b"\x11\x24\x01\x00" if audio else b"\x11\x14\x11\x00")
    assert frame[4:8] == u32(event)
    index = 8
    if event not in (1, 2):
        assert frame[index:index + 4 + len(SID)] == sized(SID.encode())
        index += 4 + len(SID)
    assert frame[index:index + 4] == u32(len(frame) - index - 4)
    raw = gzip.decompress(frame[index + 4:])
    return raw if audio else json.loads(raw)


def setup(provider):
    if provider == DOUBAO:
        return [server(50, {}, "connection"), server(150, {}, compressed=True)]
    if provider == GEMINI:
        return ['{"setupComplete":{}}']
    return ['{"type":"session.created"}', '{"type":"session.updated"}']


def live(provider, *messages, **options):
    socket = rp.MemoryTransport(setup(provider) + list(messages))
    return rp.create_adapter(provider, socket, session_id=SID, **options), socket


def audio_frame(provider, raw):
    if provider == DOUBAO:
        return server(352, raw, compressed=True)
    if provider == GEMINI:
        part = {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": b64(raw)}}
        return json.dumps({"serverContent": {"modelTurn": {"parts": [part]}}}).encode()
    return json.dumps({"type": "response.audio.delta", "delta": b64(raw)})


def done(provider):
    if provider == DOUBAO:
        return server(359, {})
    if provider == GEMINI:
        return '{"serverContent":{"turnComplete":true}}'
    return '{"type":"response.done","response":{"status":"completed"}}'


def tool_frames(provider, name, args, cid="call-1"):
    if provider == DOUBAO:
        body = json.dumps({"tool_call": {"id": cid, "name": name, "arguments": args}})
        return [server(550, {"content": body[:10]}), server(550, {"content": body[10:]}),
                server(559, {})]
    if provider == GEMINI:
        call = {"name": name, "args": args, "id": cid}
        return [json.dumps({"toolCall": {"functionCalls": [call]}})]
    return [json.dumps({"type": "response.function_call_arguments.done",
                        "call_id": cid, "name": name, "arguments": json.dumps(args)})]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_factory_capabilities(provider):
    a = rp.create_adapter(provider)
    assert isinstance(a, rp.RealtimeVoiceAdapter)
    assert a.provider == provider
    assert a.spec.input_rate == (24000 if provider == "openai_realtime" else 16000)
    assert a.spec.output_rate == 24000
    assert a.spec.cn_direct == (provider in ("qwen_omni", DOUBAO))
    assert a.url.startswith("wss://")


def test_unknown_provider_and_unsupported_locale():
    with pytest.raises(ValueError, match="unknown provider"):
        rp.create_adapter("random")
    with pytest.raises(ValueError, match="unsupported language"):
        rp.create_adapter(DOUBAO, language="en")
    with pytest.raises(ValueError, match="transport"):
        asyncio.run(rp.create_adapter(GEMINI).connect())


@pytest.mark.parametrize("language,tag,word", [("yue-HK", "yue-HK", "廣東話"),
                                              ("Cantonese", "yue-HK", "粵語"),
                                              ("zh_HK", "yue-HK", "粵語"),
                                              ("Mandarin", "zh-CN", "普通话")])
def test_dashscope_update_and_language(language, tag, word):
    a = rp.QwenOmniAdapter(language=language, voice="Cherry", instructions="demo")
    assert a.url == "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen3-omni-flash-realtime"
    assert a.language == tag
    frame, = a.handshake_frames()
    body = json.loads(frame)
    assert body["type"] == "session.update"
    session = body["session"]
    assert session["modalities"] == ["text", "audio"]
    assert word in session["instructions"] and "demo" in session["instructions"]
    assert session["input_audio_format"] == session["output_audio_format"] == "pcm"
    assert session["voice"] == "Cherry"
    assert session["turn_detection"]["type"] == "server_vad"
    assert {t["name"] for t in session["tools"]} == {"end_call", "create_booking"}


def test_openai_ga_session_schema_and_model_url():
    a = rp.OpenAIRealtimeAdapter(model="demo&version=2", language="en", voice="coral")
    assert a.url == "wss://api.openai.com/v1/realtime?model=demo%26version%3D2"
    msg = json.loads(a.handshake_frames()[0])
    assert msg["type"] == "session.update"
    s = msg["session"]
    assert s["type"] == "realtime"
    assert s["output_modalities"] == ["audio"]
    assert "modalities" not in s
    assert s["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert s["audio"]["output"]["voice"] == "coral"
    assert s["audio"]["output"]["format"] == s["audio"]["input"]["format"]
    assert all(t["type"] == "function" for t in s["tools"])


def test_gemini_bidi_setup_voice_activity_and_declarations():
    a = rp.GeminiLiveAdapter(model="models/demo", voice="Aoede")
    assert a.url.endswith("v1beta.GenerativeService.BidiGenerateContent")
    body = json.loads(a.handshake_frames()[0])["setup"]
    assert body["model"] == "models/demo"
    config = body["generationConfig"]
    assert config["responseModalities"] == ["AUDIO"]
    assert config["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Aoede"
    cfg = body["realtimeInputConfig"]
    assert cfg["automaticActivityDetection"]["disabled"] is True
    assert cfg["activityHandling"] == "START_OF_ACTIVITY_INTERRUPTS"
    declarations = body["tools"][0]["functionDeclarations"]
    assert [d["name"] for d in declarations] == ["end_call", "create_booking"]
    assert declarations[1]["parameters"]["properties"]["party_size"]["type"] == "INTEGER"


def test_doubao_negotiates_before_start_session_and_tears_down():
    class OrderedSocket(rp.MemoryTransport):
        async def connect(self, url, headers):
            assert url == "wss://openspeech.bytedance.com/api/v3/realtime/dialogue"
            assert headers["X-Api-Resource-Id"] == "volc.speech.dialog"
            assert headers["X-Api-Connect-Id"] == SID
            assert headers["Demo"] == "pass-through"
            await super().connect(url, headers)

        async def recv(self):
            assert len(self.sent) == 3 - len(self.incoming)
            return await super().recv()

    async def run():
        ws = OrderedSocket(setup(DOUBAO))
        a = rp.DoubaoRealtimeAdapter(ws, session_id=SID)
        await a.connect({"Demo": "pass-through"})
        assert "Demo" not in a.handshake_preview()["headers"]
        assert read_request(ws.sent[0], 1) == {}
        config = read_request(ws.sent[1], 100)
        assert config["tts"]["audio_config"] == {
            "sample_rate": 24000, "format": "pcm_s16le", "channel": 1}
        assert "普通话" in config["dialog"]["system_role"]
        assert config["dialog"]["extra"]["input_mod"] == "audio"
        await a.close()
        await a.close()
        assert len(ws.sent) == 4
        assert read_request(ws.sent[2], 102) == read_request(ws.sent[3], 2) == {}
        assert ws.closed
    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_input_wire_and_resampling_across_writes(provider):
    async def run():
        a, ws = live(provider)
        await a.connect()
        await a.send_audio(b"")
        await a.send_audio(pcm(-300))
        await a.send_audio(pcm(0, 300))
        await a.end_input()
        await a.end_input()
        if provider in REALTIME:
            chunks = [json.loads(f) for f in ws.sent[1:]]
            assert all(m["type"] == "input_audio_buffer.append" for m in chunks)
            raw = b"".join(base64.b64decode(m["audio"]) for m in chunks)
            assert raw == reference([-300, 0, 300], 16000, a.spec.input_rate)
        elif provider == DOUBAO:
            assert [read_request(f, 200, audio=True) for f in ws.sent[2:]] == [pcm(-300), pcm(0, 300)]
        else:
            start, first, second, end = [json.loads(f)["realtimeInput"] for f in ws.sent[1:]]
            assert start == {"activityStart": {}} and end == {"activityEnd": {}}
            assert first["audio"] == {"mimeType": "audio/pcm;rate=16000", "data": b64(pcm(-300))}
            assert second["audio"]["data"] == b64(pcm(0, 300))
        await a.close()
    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_output_wire_resampling_and_turn(provider):
    async def run():
        values = [0, 99, 300, 500, -600, -500, -300]
        a, _ = live(provider, *(audio_frame(provider, pcm(v)) for v in values),
                    done(provider), output_rate=16000)
        await a.connect()
        events = [event async for event in a]
        assert events[-1] == {"type": "turn_complete", "interrupted": False}
        assert all(e["type"] == "audio_delta" and e["sample_rate"] == 16000 for e in events[:-1])
        assert b"".join(e["audio"] for e in events[:-1]) == reference(values, 24000, 16000)
        await a.close()
    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_cancel_drops_late_audio_resets_phase_and_resumes(provider):
    async def run():
        a, ws = live(provider, audio_frame(provider, pcm(101)), audio_frame(provider, pcm(123)),
                     done(provider), audio_frame(provider, pcm(999, 888)), output_rate=16000)
        await a.connect()
        assert (await a.recv())["audio"] == pcm(101)
        await a.barge_in()
        frame = ws.sent[-1]
        if provider in REALTIME:
            assert json.loads(frame)["type"] == "response.cancel"
        elif provider == GEMINI:
            assert json.loads(frame) == {"realtimeInput": {"activityStart": {}}}
            await a.send_audio(pcm(1))
            assert len(ws.sent) == 3  # no duplicate activityStart
        else:
            assert read_request(frame, 515) == {}
        assert await a.recv() == {"type": "turn_complete", "interrupted": True}
        assert (await a.recv())["audio"] == pcm(999)
        await a.close()
    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("name,args", [("create_booking", ARGS), ("end_call", {"reason": "好了"})])
def test_sync_and_async_tools_round_trip_once(provider, name, args):
    async def run():
        a, ws = live(provider, *tool_frames(provider, name, args))
        await a.connect()
        call = await a.recv()
        assert call == {"type": "tool_call", "name": name, "arguments": args, "call_id": "call-1"}
        calls = []
        result = {"ok": True, "note": "已处理"}

        def end(**kwargs):
            calls.append(kwargs)
            return result

        async def book(**kwargs):
            await asyncio.sleep(0)
            calls.append(kwargs)
            return result

        handlers = {"create_booking": book, "end_call": end}
        assert calls == []
        assert await a.dispatch_tool("call-1", handlers) == result
        with pytest.raises(ValueError):
            await a.dispatch_tool("call-1", handlers)
        assert calls == [args]
        if provider in REALTIME:
            wrapper = json.loads(ws.sent[-2])
            assert wrapper["type"] == "conversation.item.create"
            item = wrapper["item"]
            assert item["type"] == "function_call_output" and item["call_id"] == "call-1"
            assert json.loads(item["output"]) == result
            assert json.loads(ws.sent[-1])["type"] == "response.create"
        elif provider == GEMINI:
            replies = json.loads(ws.sent[-1])["toolResponse"]["functionResponses"]
            assert replies == [{"id": "call-1", "name": name, "response": result}]
        else:
            text = read_request(ws.sent[-1], 501)["content"]
            assert json.loads(text) == {"tool_result": {"name": name, "id": "call-1", "result": result}}
        await a.close()
    asyncio.run(run())


@pytest.mark.parametrize("name,args", [("other", {}), ("end_call", {"unknown": 1}),
                                        ("create_booking", dict(ARGS, party_size=True)),
                                        ("create_booking", {"date": "2030-01-01"})])
def test_invalid_tool_never_invokes_handler(name, args):
    async def run():
        a, ws = live(GEMINI, *tool_frames(GEMINI, name, args))
        await a.connect()
        call = await a.recv()
        called = []
        reply = await a.dispatch_tool(call["call_id"], {name: lambda **kw: called.append(kw)})
        assert called == []
        assert "error" in reply
        assert json.loads(ws.sent[-1])["toolResponse"]["functionResponses"][0]["response"] == reply
        await a.close()
    asyncio.run(run())


def test_handler_failure_reported_without_exception_text():
    def failure():
        raise RuntimeError("private diagnostic")

    async def run():
        a, ws = live(GEMINI, *tool_frames(GEMINI, "end_call", {}))
        await a.connect()
        call = await a.recv()
        result = await a.dispatch_tool(call["call_id"], {"end_call": failure})
        assert result == {"error": "tool handler failed"}
        assert "private diagnostic" not in ws.sent[-1]
        await a.close()
    asyncio.run(run())


def test_pending_tool_cannot_be_dispatched_twice_concurrently():
    async def run():
        a, ws = live(GEMINI, *tool_frames(GEMINI, "end_call", {}))
        await a.connect()
        call_id = (await a.recv())["call_id"]
        started, finish = asyncio.Event(), asyncio.Event()

        async def handler():
            started.set()
            await finish.wait()
            return {"ok": True}

        task = asyncio.create_task(a.dispatch_tool(call_id, {"end_call": handler}))
        await started.wait()
        with pytest.raises(ValueError):
            await a.dispatch_tool(call_id, {"end_call": handler})
        with pytest.raises(ValueError):
            await a.send_tool_result(call_id, {})
        finish.set()
        assert await task == {"ok": True}
        assert len(ws.sent) == 2
        await a.close()
    asyncio.run(run())


@pytest.mark.parametrize("provider", REALTIME)
def test_streamed_function_arguments_reassembled_and_deduplicated(provider):
    a = rp.create_adapter(provider)
    item = {"type": "function_call", "id": "i", "call_id": "c", "name": "end_call"}
    assert a.parse_frame(json.dumps({"type": "response.output_item.added", "item": item})) == []
    for fragment in ('{"reason":', '"done"}'):
        assert not a.parse_frame(json.dumps({"type": "response.function_call_arguments.delta",
                                            "item_id": "i", "delta": fragment}))
    events = a.parse_frame('{"type":"response.function_call_arguments.done","item_id":"i"}')
    assert events == [{"type": "tool_call", "name": "end_call", "call_id": "c",
                       "arguments": {"reason": "done"}}]
    item["arguments"] = '{"reason":"done"}'
    assert not a.parse_frame(json.dumps({"type": "response.output_item.done", "item": item}))
    final = a.parse_frame(json.dumps({"type": "response.done", "response": {"output": [item]}}))
    assert final == [{"type": "turn_complete", "interrupted": False}]


def test_gemini_multiple_calls_cancellation_and_manual_result():
    async def run():
        calls = [{"id": cid, "name": "end_call", "args": {}} for cid in ("one", "two")]
        a, ws = live(GEMINI, json.dumps({"toolCall": {"functionCalls": calls}}),
                     '{"toolCallCancellation":{"ids":["two"]}}', done(GEMINI))
        await a.connect()
        assert (await a.recv())["call_id"] == "one"
        assert (await a.recv())["call_id"] == "two"
        assert (await a.recv())["type"] == "turn_complete"
        with pytest.raises(ValueError):
            await a.send_tool_result("two", {})
        await a.send_tool_result("one", {"approved": False})
        assert json.loads(ws.sent[-1]) == {"toolResponse": {"functionResponses": [
            {"id": "one", "name": "end_call", "response": {"approved": False}}]}}
        await a.close()
    asyncio.run(run())


def test_gemini_interrupted_turn_and_queued_pcm():
    async def run():
        part = {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": b64(pcm(321))}}
        combined = {"serverContent": {"modelTurn": {"parts": [part, part]}}}
        a, _ = live(GEMINI, json.dumps(combined),
                    '{"serverContent":{"interrupted":true,"turnComplete":true}}',
                    audio_frame(GEMINI, pcm(-1)))
        await a.connect()
        assert (await a.recv())["audio"] == pcm(321)
        await a.barge_in()
        assert await a.recv() == {"type": "turn_complete", "interrupted": True}
        assert (await a.recv())["audio"] == pcm(-1)
        await a.close()
    asyncio.run(run())


@pytest.mark.parametrize("provider", REALTIME)
def test_transcripts_input_and_output_variants(provider):
    a = rp.create_adapter(provider)
    for kind in ["audio_transcript", "output_audio_transcript", "text", "output_text"]:
        raw = json.dumps({"type": f"response.{kind}.delta", "delta": "Hello"})
        assert a.parse_frame(raw) == [{"type": "transcript_delta", "role": "assistant", "text": "Hello"}]
    prefix = "conversation.item.input_audio_transcription."
    assert a.parse_frame(json.dumps({"type": prefix + "delta", "delta": "你好"})) == [
        {"type": "transcript_delta", "role": "user", "text": "你好"}]
    assert a.parse_frame(json.dumps({"type": prefix + "completed", "transcript": "你好！"})) == [
        {"type": "transcript_delta", "role": "user", "text": "！"}]


def test_openai_ga_output_and_ignore_late_response_id():
    a = rp.OpenAIRealtimeAdapter()
    a.parse_frame('{"type":"response.created","response":{"id":"r2"}}')
    assert not a.parse_frame('{"type":"response.done","response":{"id":"r1"}}')
    delta = {"type": "response.output_audio.delta", "response_id": "r1", "delta": b64(pcm(300))}
    assert not a.parse_frame(json.dumps(delta))
    assert a.parse_frame(json.dumps(dict(delta, response_id="r2")))[0]["audio"] == pcm(300)
    failure = {"status": "failed", "status_details": {"error": {"message": "bad", "code": "x"}}}
    events = a.parse_frame(json.dumps({"type": "response.done", "response": failure}))
    assert events[0] == {"type": "error", "message": "bad", "code": "x"}
    assert events[1] == {"type": "turn_complete", "interrupted": True}


def test_gemini_mixed_parts_and_transcription():
    a = rp.GeminiLiveAdapter()
    content = {"inputTranscription": {"text": "u"}, "outputTranscription": {"text": "a"},
               "modelTurn": {"parts": [{"text": "ignore", "thought": True}, {"text": "part"}]},
               "generationComplete": True}
    events = a.parse_frame(json.dumps({"serverContent": content}))
    assert [(e["role"], e["text"]) for e in events] == [
        ("user", "u"), ("assistant", "part"), ("assistant", "a")]
    assert a.parse_frame(done(GEMINI))[0]["type"] == "turn_complete"


def test_doubao_transcripts_and_ordinary_json_do_not_execute_tools():
    a = rp.DoubaoRealtimeAdapter(session_id=SID)
    interim = {"results": [{"is_interim": True, "text": "我"}]}
    assert not a.parse_frame(server(451, interim))
    confirmed = {"results": [{"is_interim": False, "text": "我们"}]}
    assert a.parse_frame(server(451, confirmed)) == [
        {"type": "transcript_delta", "text": "我们", "role": "user"}]
    assert not a.parse_frame(server(451, confirmed))
    assert a.parse_frame(server(550, {"content": "您好"}))[0]["text"] == "您好"
    assert not a.parse_frame(server(559, {}))
    plain = '{"name":"end_call"}'
    assert not a.parse_frame(server(550, {"content": plain}))
    assert a.parse_frame(server(559, {})) == [
        {"type": "transcript_delta", "text": plain, "role": "assistant"}]


def test_doubao_sequence_extra_header_and_binary_error():
    raw = b"\x12\xb5\x00\x00EXT!" + u32(3) + u32(352) + sized(SID.encode()) + sized(pcm(-10))
    data = rp.decode_doubao_frame(raw)
    assert data["sequence"] == 3 and data["payload"] == pcm(-10)
    a = rp.DoubaoRealtimeAdapter(session_id=SID)
    err = b"\x11\xf0\x01\x00" + u32(4001) + sized(gzip.compress(b"bad audio"))
    assert a.parse_frame(err) == [{"type": "error", "code": "4001", "message": "bad audio"}]


@pytest.mark.parametrize("raw", [b"", b"{}", b"\x10\x94\x00\x00", server(352, pcm(1))[:-1],
                                 server(352, pcm(1)) + b"x", server(352, pcm(1), "foreign"),
                                 server(352, b"x"), server(352, pcm(1), compressed=True)[:-2],
                                 b"\x11\xb4\x01\x00" + u32(352) + sized(SID.encode()) + sized(b"broken")])
def test_doubao_invalid_frames_become_errors(raw):
    a = rp.DoubaoRealtimeAdapter(session_id=SID)
    assert a.parse_frame(raw)[0]["type"] == "error"


@pytest.mark.parametrize("provider,raw", [
    ("qwen_omni", '{"type":"response.audio.delta","delta":"!!!"}'),
    ("openai_realtime", '{"type":"response.audio.delta","delta":"AA=="}'),
    ("openai_realtime", '{"type":"response.function_call_arguments.done","name":"end_call",'
                        '"call_id":"x","arguments":"{"}'),
    (GEMINI, '{"serverContent":{"modelTurn":{"parts":[{"inlineData":{"mimeType":'
             '"audio/pcm;rate=16000","data":"AA=="}}]}}}'),
    (GEMINI, "not JSON"), ("qwen_omni", "[]"),
])
def test_malformed_json_message_does_not_break_next_frame(provider, raw):
    a = rp.create_adapter(provider)
    assert a.parse_frame(raw)[0]["type"] == "error"
    assert a.parse_frame('{"unknown":1}') == []
    assert a.parse_frame(done(provider))[0]["type"] == "turn_complete"


@pytest.mark.parametrize("provider", PROVIDERS)
def test_server_error_during_handshake_closes_socket(provider):
    async def run():
        error = server(51, {"message": "denied"}) if provider == DOUBAO else (
            '{"type":"error","error":{"message":"denied","code":400}}')
        ws = rp.MemoryTransport([error])
        a = rp.create_adapter(provider, ws, session_id=SID)
        with pytest.raises(ConnectionError, match="denied"):
            await a.connect()
        assert ws.closed
        assert len(ws.sent) == 1
        with pytest.raises(RuntimeError):
            await a.send_audio(pcm(0))
    asyncio.run(run())


def test_eof_missing_ack_and_single_use_lifecycle():
    async def run():
        ws = rp.MemoryTransport()
        a = rp.OpenAIRealtimeAdapter(ws)
        with pytest.raises(RuntimeError):
            await a.barge_in()
        with pytest.raises(ConnectionError, match="EOF"):
            await a.connect()
        assert ws.closed
        with pytest.raises(RuntimeError):
            await a.connect()
        await a.close()
    asyncio.run(run())


def cli_output(*args, status=0):
    result = subprocess.run([sys.executable, "-B", str(Path(rp.__file__)), *args],
                            capture_output=True, timeout=10)
    assert result.returncode == status, result.stderr
    if status:
        assert not result.stdout
        return result.stderr
    assert not result.stderr
    return result.stdout


def cli(*args, status=0):
    return json.loads(cli_output(*args, status=status))


def test_cli_registry_and_json_errors():
    rows = cli("list-protocols")["protocols"]
    assert {r["provider"] for r in rows} == set(PROVIDERS)
    assert "error" in cli("simulate-session", "invalid", status=2)
    assert "error" in cli("handshake-preview", DOUBAO, "--language", "en", status=2)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_cli_previews_and_complete_offline_simulations(provider):
    preview = cli("handshake-preview", "--provider", provider)
    assert preview["provider"] == provider and preview["url"].startswith("wss://")
    assert preview["frames"] and not set(preview["headers"]).intersection(preview["auth_headers"])
    sim = cli("simulate-session", provider, "--output-rate", "16000")
    assert sim == cli("simulate-session", provider, "--output-rate", "16000")
    assert sim["provider"] == provider
    assert {e["type"] for e in sim["events"]} == {
        "audio_delta", "transcript_delta", "tool_call", "turn_complete"}
    assert any(e.get("interrupted") for e in sim["events"])
    assert sim["events"][-1] == {"type": "turn_complete", "interrupted": False}
    assert len(sim["tool_results"]) == 2
    for e in sim["events"]:
        if e["type"] == "audio_delta":
            assert len(base64.b64decode(e["audio"], validate=True)) == 8 and e["sample_rate"] == 16000


@pytest.mark.parametrize("provider", REALTIME)
def test_active_response_defers_tools_and_resumes_once(provider):
    async def run():
        a, ws = live(provider)
        await a.connect()
        assert not a.parse_frame('{"type":"response.created","response":{"id":"r"}}')
        for name, args, cid in [("create_booking", ARGS, "b"), ("end_call", {}, "e")]:
            frame, = tool_frames(provider, name, args, cid)
            assert not a.parse_frame(frame)
        final = {"type": "response.done", "response": {"id": "r", "status": "completed"}}
        events = a.parse_frame(json.dumps(final))
        assert [e["type"] for e in events] == ["tool_call", "tool_call", "turn_complete"]
        await a.send_tool_result("e", {"ended": True})
        assert json.loads(ws.sent[-1])["type"] == "conversation.item.create"
        await a.send_tool_result("b", {"ok": True})
        assert [json.loads(frame)["type"] for frame in ws.sent[1:]] == [
            "conversation.item.create", "conversation.item.create", "response.create"]
        await a.close()
    asyncio.run(run())


@pytest.mark.parametrize("provider", REALTIME)
def test_cancelled_active_turn_never_exposes_staged_call(provider):
    async def run():
        a, ws = live(provider, '{"type":"response.created","response":{"id":"r"}}',
                     *tool_frames(provider, "create_booking", ARGS),
                     '{"type":"response.done","response":{"status":"cancelled"}}')
        await a.connect()
        assert await a.recv() == {"type": "turn_complete", "interrupted": True}
        with pytest.raises(ValueError):
            await a.send_tool_result("call-1", {"ok": True})
        assert len(ws.sent) == 1
        await a.close()
    asyncio.run(run())


def test_peer_eof_does_not_send_to_closed_socket():
    async def run():
        a, ws = live(DOUBAO)
        await a.connect()
        assert await a.recv() is None and await a.recv() is None
        with pytest.raises(RuntimeError):
            await a.send_audio(pcm(0))
        await a.close()
        assert len(ws.sent) == 2 and ws.closed
    asyncio.run(run())


def test_handshake_timeout_releases_transport():
    async def run():
        a, ws = live(GEMINI)
        with pytest.raises(asyncio.TimeoutError):
            await a.connect(timeout=0)
        assert ws.closed and not ws.sent
    asyncio.run(run())


def test_dashscope_unique_event_ids_and_stable_preview():
    async def run():
        a, ws = live("qwen_omni")
        assert a.handshake_preview() == a.handshake_preview()
        await a.connect()
        await a.send_audio(pcm(1))
        await a.send_audio(pcm(2))
        await a.barge_in()
        ids = [json.loads(f)["event_id"] for f in ws.sent]
        assert len(set(ids)) == len(ids) == 4
        await a.close()
    asyncio.run(run())


def test_invalid_function_arguments_preserve_sibling_call_and_completion():
    a = rp.OpenAIRealtimeAdapter()
    bad = {"type": "function_call", "call_id": "bad", "name": "end_call", "arguments": "{"}
    valid = dict(bad, call_id="valid", arguments="{}")
    frame = {"type": "response.done", "response": {"output": [bad, valid]}}
    events = a.parse_frame(json.dumps(frame))
    assert [e["type"] for e in events] == ["error", "tool_call", "turn_complete"]
    assert events[1]["call_id"] == "valid"


@pytest.mark.parametrize("source,target", [(16000, 24000), (24000, 16000), (16000, 16000)])
@pytest.mark.parametrize("chunk_size", [1, 3, 7])
def test_split_samples_across_odd_byte_chunks(source, target, chunk_size):
    values = [-32768, 1, 300, -900, 0, 32767, -1] * 29
    raw = pcm(*values)
    converter = rp.PCM16Resampler(source, target, allow_partial=True)
    chunks = []
    for i in range(0, len(raw), chunk_size):
        chunk = converter.process(memoryview(raw)[i:i + chunk_size])
        assert len(chunk) % 2 == 0
        assert converter.process(b"") == b""
        chunks.append(chunk)
    assert b"".join(chunks) + converter.flush() == reference(values, source, target)


def test_dangling_byte_is_recoverable_and_reset_discards_it():
    conv = rp.PCM16Resampler(16000, 24000, allow_partial=True)
    start = conv.process(pcm(-400, 900)[:3])
    with pytest.raises(ValueError, match="incomplete PCM16"):
        conv.flush()
    assert start + conv.process(pcm(900)[1:]) + conv.flush() == pcm(-400, 467, 900)
    assert conv.process(b"\xff") == b""
    conv.reset()
    assert conv.process(pcm(100, 400)) + conv.flush() == pcm(100, 300, 400)
    with pytest.raises(ValueError, match="whole"):
        rp.resample_pcm16(b"\xff", 16000, 24000)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_microphone_chunk_split_never_sends_half_a_sample(provider):
    async def run():
        a, ws = live(provider)
        await a.connect()
        setup_count = len(ws.sent)
        values = [-201, 999, -1, 2, 32000]
        raw = pcm(*values)
        await a.send_audio(raw[:1])
        with pytest.raises(ValueError, match="incomplete"):
            await a.end_input()
        assert len(ws.sent) == setup_count
        for i in range(1, len(raw), 3):
            await a.send_audio(raw[i:i + 3])
        await a.end_input()
        frames = ws.sent[setup_count:]
        if provider in REALTIME:
            chunks = [base64.b64decode(json.loads(f)["audio"]) for f in frames]
        elif provider == DOUBAO:
            chunks = [read_request(f, 200, audio=True) for f in frames]
        else:
            inputs = [json.loads(f)["realtimeInput"] for f in frames]
            assert inputs[0] == {"activityStart": {}} and inputs[-1] == {"activityEnd": {}}
            chunks = [base64.b64decode(m["audio"]["data"]) for m in inputs[1:-1]]
        assert all(c and len(c) % 2 == 0 for c in chunks)
        assert b"".join(chunks) == reference(values, 16000, a.spec.input_rate)
        await a.close()
    asyncio.run(run())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_unknown_tool_returns_one_correlated_error_and_session_recovers(provider):
    async def run():
        a, ws = live(provider, *tool_frames(provider, "unlisted", {}, "unknown"),
                     *tool_frames(provider, "end_call", {}, "next"))
        await a.connect()
        called = []
        handlers = {"unlisted": lambda: called.append(True), "end_call": lambda: {"ok": True}}
        event = await a.recv()
        assert event["type"] == "tool_call" and event["call_id"] == "unknown"
        reply = await a.dispatch_tool("unknown", handlers)
        assert not called
        assert reply == {"code": "unknown_tool", "error": "unknown tool"}
        if provider in REALTIME:
            item = json.loads(ws.sent[-2])["item"]
            assert item["call_id"] == "unknown" and json.loads(item["output"]) == reply
        elif provider == GEMINI:
            result, = json.loads(ws.sent[-1])["toolResponse"]["functionResponses"]
            assert result == {"id": "unknown", "name": "unlisted", "response": reply}
        else:
            result = json.loads(read_request(ws.sent[-1], 501)["content"])["tool_result"]
            assert result == {"id": "unknown", "name": "unlisted", "result": reply}
        count = len(ws.sent)
        for bad_id in ("unknown", "never-received"):
            with pytest.raises(ValueError, match="not pending"):
                await a.dispatch_tool(bad_id, handlers)
        assert len(ws.sent) == count
        assert (await a.recv())["call_id"] == "next"
        assert await a.dispatch_tool("next", handlers) == {"ok": True}
        await a.close()
    asyncio.run(run())


def test_capabilities_match_callpilot_routes_and_native_pcm_input():
    expected = {
        "qwen_omni": (True, False, 16000),
        "doubao_realtime": (False, False, 16000),
        "openai_realtime": (False, True, 24000),
        "gemini_live": (False, True, 16000),
    }
    for row in cli("list-protocols")["protocols"]:
        name = row["provider"]
        cantonese, proxy, rate = expected[name]
        badges = row["capabilities"]
        assert badges == rp.PROTOCOLS[name].capabilities == {
            "supports_cantonese": cantonese, "requires_proxy": proxy,
            "native_barge_in": True, "sample_rate_hz": rate,
        }
        assert type(badges["sample_rate_hz"]) is int and badges["sample_rate_hz"] == row["input_rate"]
        assert all(type(badges[k]) is bool for k in badges if k != "sample_rate_hz")
        badges.clear()
        assert rp.PROTOCOLS[name].capabilities


# A real Foundation consumer, kept inline to avoid a generated Swift project.
_SWIFT_DECODER = r"""
import Foundation

struct Badges: Decodable {
    let supportsCantonese, requiresProxy, nativeBargeIn: Bool
    let sampleRateHz: Int
}
struct Descriptor: Decodable {
    let provider, voice, toolMode: String
    let endpoint: URL
    let model: String?
    let languages, authHeaders: [String]
    let inputRate, outputRate: Int
    let cnDirect: Bool
    let capabilities: Badges
}
struct Registry: Decodable { let protocols: [Descriptor] }

struct Preview: Decodable {
    struct Frame: Decodable {
        struct Session: Decodable { let instructions: String }
        struct Setup: Decodable { let model: String }
        struct Payload: Decodable {
            struct Dialog: Decodable { let systemRole: String }
            let dialog: Dialog?
        }
        let type, sessionId: String?
        let session: Session?
        let setup: Setup?
        let kind, event: Int?
        let gzip: Bool?
        let payload: Payload?
    }
    let provider, language: String
    let url: URL
    let authHeaders: [String]
    let headers: [String: String]
    let frames: [Frame]
}
struct Simulation<Sent: Decodable>: Decodable {
    struct Event: Decodable {
        struct Arguments: Decodable {
            let reason, date, time: String?
            let partySize: Int?
        }
        let type: String
        let name, callId, text, role: String?
        let arguments: Arguments?
        let audio: Data?
        let sampleRate: Int?
        let interrupted: Bool?
    }
    struct Result: Decodable { let bookingId: String?; let ended: Bool? }
    let provider, language: String
    let events: [Event]
    let toolResults: [String: Result]
    let sent: [Sent]
}

enum ContractError: Error { case invalid(String) }
let decoder = JSONDecoder()
decoder.keyDecodingStrategy = .convertFromSnakeCase
let bytes = FileHandle.standardInput.readDataToEndOfFile()
var docs = Array(bytes).split(separator: 10).makeIterator()
func decode<T: Decodable>(_ type: T.Type) throws -> T {
    guard let raw = docs.next() else { throw ContractError.invalid("missing CLI output") }
    return try decoder.decode(type, from: Data(raw))
}

func verify<Sent>(_ run: Simulation<Sent>, _ preview: Preview) throws {
    let events = run.events
    guard run.provider == preview.provider, run.language == preview.language,
          !run.sent.isEmpty,
          events.contains(where: { $0.type == "audio_delta" && $0.audio?.count == 8 && $0.sampleRate == 16000 }),
          events.contains(where: { $0.type == "turn_complete" && $0.interrupted == true }),
          events.contains(where: { $0.name == "create_booking" && $0.arguments?.partySize == 2 }),
          events.contains(where: { $0.role == "assistant" && $0.text == (run.language == "yue-HK" ? "確認咗" : "已确认") }),
          run.toolResults["demo-1"]?.bookingId == "demo-booking", run.toolResults["demo-2"]?.ended == true
    else { throw ContractError.invalid(run.provider + " simulation") }
}

do {
    let registry = try decode(Registry.self)
    for row in registry.protocols {
        let badges = row.capabilities
        let preview = try decode(Preview.self)
        guard row.provider == preview.provider, preview.url.host == row.endpoint.host,
              badges.supportsCantonese == row.languages.contains("yue-HK"),
              badges.requiresProxy != row.cnDirect, badges.nativeBargeIn,
              badges.sampleRateHz == row.inputRate, let first = preview.frames.first
        else { throw ContractError.invalid(row.provider + " descriptor") }
        switch row.provider {
        case "doubao_realtime":
            guard row.model == nil, preview.frames.map({ $0.event }) == [1, 100],
                  first.gzip == true, preview.frames.last?.payload?.dialog?.systemRole != nil
            else { throw ContractError.invalid("Doubao preview") }
            try verify(decode(Simulation<Int>.self), preview)
        case "gemini_live":
            guard first.setup?.model.hasPrefix("models/") == true
            else { throw ContractError.invalid("Gemini preview") }
            try verify(decode(Simulation<String>.self), preview)
        default:
            guard first.type == "session.update", first.session?.instructions != nil
            else { throw ContractError.invalid("Realtime preview") }
            try verify(decode(Simulation<String>.self), preview)
        }
        print(row.provider)
    }
    guard docs.next() == nil else { throw ContractError.invalid("extra CLI output") }
} catch {
    print(error)
    exit(1)
}
"""


@pytest.mark.skipif(shutil.which("swift") is None, reason="Swift Foundation toolchain unavailable")
def test_swift_foundation_decodes_all_cli_outputs():
    outputs = [cli_output("list-protocols")]
    for provider in PROVIDERS:
        language = "yue-HK" if provider == "qwen_omni" else "zh-CN"
        outputs.append(cli_output("handshake-preview", provider, "--language", language))
        outputs.append(cli_output("simulate-session", provider, "--language", language,
                                  "--output-rate", "16000"))
    # Stream original stdout bytes. A Python JSON round trip could hide wire issues.
    with tempfile.TemporaryDirectory() as cache:
        swift = subprocess.run(["swift", "-module-cache-path", cache, "-e", _SWIFT_DECODER],
                               input=b"".join(outputs), capture_output=True, timeout=120)
    assert swift.returncode == 0, (swift.stdout + swift.stderr).decode(errors="replace")
    assert swift.stdout.decode().splitlines() == list(PROVIDERS)
