# Realtime voice WebSocket adapters

`realtime_providers.py` runs on Python 3.10+ with the standard library. It translates WebSocket messages, converts audio and manages one voice session per adapter. Supply the desktop app's WebSocket transport for live use. The CLI, examples and tests run offline without credentials or microphone access.

## Try the desktop CLI

```sh
python3 -B realtime_providers.py list-protocols
python3 -B realtime_providers.py handshake-preview qwen_omni --language yue-HK
python3 -B realtime_providers.py handshake-preview --provider doubao_realtime
python3 -B realtime_providers.py simulate-session openai_realtime --input-rate 16000
python3 -B realtime_providers.py simulate-session gemini_live --output-rate 16000
```

Each command writes one JSON object to stdout. Invalid arguments produce JSON on stderr and exit code 2. Pass the provider ID once, positionally or with `--provider`. Preview and simulation accept `--language`, `--model`, `--voice`, `--input-rate` and `--output-rate`.

| Command | JSON fields |
| --- | --- |
| `list-protocols` | `protocols` lists endpoints, model and voice defaults, languages, wire rates in Hz, CN routing, authentication header names, tool mode and `capabilities` |
| `handshake-preview` | `provider`, `language`, `url`, public `headers`, `auth_headers` names and ordered `frames`. Doubao frames are decoded for inspection |
| `simulate-session` | `provider`, `language`, normalized `events`, simulated `tool_results` by call ID and `sent` message names or event numbers |

The simulation interrupts one reply, runs two in-memory handlers and plays back a scripted final turn. It never makes a booking or hangs up a device. CLI audio is standard base64 in the `audio` field. Python events carry raw bytes.

## SwiftUI ModelsView badges

Each `list-protocols` descriptor includes a `capabilities` object. Python callers can read the same values from `PROTOCOLS[provider].capabilities`.

| Provider | `supports_cantonese` | `requires_proxy` | `native_barge_in` | `sample_rate_hz` |
| --- | --- | --- | --- | --- |
| `qwen_omni` | true | false | true | 16000 |
| `doubao_realtime` | false | false | true | 16000 |
| `openai_realtime` | false | true | true | 24000 |
| `gemini_live` | false | true | true | 16000 |

`requires_proxy` follows CallPilot's mainland China routing profile. The app supplies the relay when needed. These badges describe configured capabilities and do not measure live connectivity. `native_barge_in` means that the adapter sends a provider-side interruption signal. `sample_rate_hz` is the provider's microphone wire rate before any app-side overrides. Use `output_rate` for the provider's playback rate and each audio event's `sample_rate` for converted playback.

Foundation can decode the UTF-8 stdout bytes directly. This minimal model reads the badge fields and ignores the other descriptor properties.

```swift
import Foundation

struct Badges: Decodable {
    let supportsCantonese, requiresProxy, nativeBargeIn: Bool
    let sampleRateHz: Int
}
struct VoiceProvider: Decodable {
    let provider: String
    let model: String?
    let capabilities: Badges
}
struct Registry: Decodable {
    let protocols: [VoiceProvider]
}
func decodeProviders(_ stdout: Data) throws -> [VoiceProvider] {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    return try decoder.decode(Registry.self, from: stdout).protocols
}
```

Doubao's default `model` is JSON null. In `handshake-preview`, decode the provider-specific `frames` as session updates, Gemini setup or Doubao event objects. In `simulate-session`, use `Data?` for event audio with the default base64 decoding strategy. The `sent` array holds `Int` event numbers for Doubao and `String` message names elsewhere. The test module includes typed Swift models for all three commands.

## Provider profiles

| Provider | Endpoint and session | Wire PCM input → output | Interruption |
| --- | --- | --- | --- |
| `qwen_omni` | CN direct to `dashscope.aliyuncs.com`, model in query, flat `session.update` | 16 → 24 kHz | `response.cancel` |
| `doubao_realtime` | CN direct to `openspeech.bytedance.com/api/v3/realtime/dialogue`, binary StartConnection then StartSession | 16 → 24 kHz | ClientInterrupt event 515 |
| `openai_realtime` | `api.openai.com/v1/realtime`, model in query, GA `session.update` with nested `audio` settings | 24 → 24 kHz | `response.cancel` |
| `gemini_live` | Google v1beta `BidiGenerateContent` with `setup`, `realtimeInput` and `toolResponse` | 16 → 24 kHz | `realtimeInput.activityStart` with manual activity detection |

The default language is Mandarin (`zh-CN`). Qwen also accepts `yue-HK`, `zh-HK` or `Cantonese` for Cantonese. The adapter sets the conversational language in the instructions. Choose a model and voice available for the requested language in your account. `list-protocols` reports the language profiles and defaults used here. Pass `model=`, `voice=` and `instructions=` to override them.

Qwen and OpenAI wrap base64 PCM in `input_audio_buffer.append`. Both accept `response.audio.delta` and `response.output_audio.delta`, text and audio transcript deltas, and `response.done`. Gemini accepts JSON text or UTF-8 binary messages, including multiple parts and transcriptions in one `serverContent`.

Doubao uses the v1 four-byte header, big-endian event numbers and length prefixes, UTF-8 IDs and gzip payloads. `encode_doubao_frame` and `decode_doubao_frame` expose the codec. The client waits for events 50 and 150 after sending 1 and 100 respectively. It sends microphone bytes with 200 and reads PCM16 TTS from 352. It emits finalized ASR text from 451, streams chat text from 550 and ends an audio turn on 359. An orderly local close sends 102 and 2.

## Run a Python session offline

```python
import asyncio
from realtime_providers import MemoryTransport, create_adapter

async def demo():
    ws = MemoryTransport([
        '{"type":"session.updated"}',
        '{"type":"response.audio_transcript.delta","delta":"Hello"}',
        '{"type":"response.audio.delta","delta":"AADoAwAA"}',
        '{"type":"response.done","response":{"status":"completed"}}',
    ])
    voice = create_adapter("openai_realtime", ws, language="en", output_rate=16000)
    await voice.connect()
    try:
        await voice.send_audio(bytes(640))  # 20 ms of 16 kHz mono silence
        await voice.end_input()
        async for event in voice:
            print(event)
    finally:
        await voice.close()

asyncio.run(demo())
```

## Connect a live transport

Implement `WebSocketTransport` with four async methods. Use one socket per adapter.

| Method | Contract |
| --- | --- |
| `connect(url, headers)` | Open a TLS WebSocket with the supplied URL and handshake headers |
| `send(frame)` | Send one complete text message for `str` or binary message for `bytes` |
| `recv()` | Return one complete message or `None` on clean EOF. Raise a transport exception on failure |
| `close()` | Release the socket, including after failed setup |

Call `await voice.connect(headers=runtime_headers, timeout=10.0)` with authentication from the app's credential store. Use bearer authorization for Qwen and OpenAI, `x-goog-api-key` for Gemini, and `X-Api-App-ID`, `X-Api-Access-Key` and `X-Api-App-Key` for Doubao. The adapter supplies the Doubao resource and connection IDs. It generates a session UUID unless you pass `session_id=`. Keep credentials out of command lines, model names, transcripts and logs.

Setup waits for `session.updated`, `setupComplete` or both Doubao acknowledgements. A failed handshake closes the transport and raises. Create a fresh adapter for reconnection. After setup, run a single reader using `async for event in voice` or `await voice.recv()`. Concurrent microphone, interrupt and tool writes are serialized. Always call `await voice.close()` in a `finally` block. Clean EOF ends iteration. Transport failures propagate to the app.

For a host that already owns message parsing and socket lifecycle, `handshake_frames()` returns the raw setup requests, `cancel_frame()` builds an interruption request and `parse_frame(frame)` returns zero or more events. Parsing is stateful. Feed each server message once, in order.

### Audio and barge-in

- Send signed little-endian PCM16 mono bytes without a WAV header. The app-side defaults are `input_rate=16000` and `output_rate=24000`. Both accept 16000 or 24000 independently.
- Microphone writes may split a sample. `send_audio()` retains a trailing byte until the next chunk. A dangling byte at `end_input()` raises `ValueError` without padding or ending the activity. Supply the missing byte and retry. For standalone streaming use `PCM16Resampler(..., allow_partial=True)` for the same behavior. The default converter, complete clips and incoming provider audio frames require whole samples.
- Call `await voice.send_audio(pcm)` for each chunk. For Gemini the first chunk opens an activity. Call `await voice.end_input()` at each utterance boundary to flush the converter and send `activityEnd`. For the server-VAD profiles, stream enough trailing silence for speech detection. `end_input()` only drains the converter there.
- On local interruption stop playback, clear the device queue and call `await voice.barge_in()`. The adapter drops queued audio, resets the playback converter and suppresses late audio for the interrupted response. Gemini reuses an already open activity. Continue sending the interrupting speech.
- `PCM16Resampler(input_rate, output_rate).process(pcm)` retains one source sample and an integer timing position across writes. Concatenate every returned chunk and the final `flush()`. The endpoint is held to the nearest output sample count, with half samples rounded up. `reset()` discards pending audio. Use `resample_pcm16(pcm, input_rate, output_rate)` for a complete clip. Linear interpolation has no anti-alias filter.

### Normalized events

| `type` | Other fields |
| --- | --- |
| `audio_delta` | `audio`, `sample_rate` in Hz |
| `transcript_delta` | `text`, `role` of `user` or `assistant` |
| `tool_call` | `call_id`, `name`, `arguments` object |
| `turn_complete` | `interrupted` boolean |
| `error` | `code` and `message` strings for provider errors or malformed frames |

Unknown extension events are ignored. A completed turn leaves the session open.

### Tool approval and responses

Receiving a tool event never executes a handler. Treat model arguments as untrusted. Check the booking details, permissions and user confirmation in the app. After approval, call `await voice.dispatch_tool(event["call_id"], handlers)`. The adapter invokes the matching sync or async function with keyword arguments and sends its JSON-compatible mapping back to the provider. To answer directly or decline, use `await voice.send_tool_result(event["call_id"], {"approved": False})` instead.

| Handler | Arguments |
| --- | --- |
| `end_call` | Optional string `reason` |
| `create_booking` | Local `date` and `time` strings such as `2030-06-01` and `18:30`, positive integer `party_size` |

The dispatcher checks argument names and basic types. The app owns date validation, timezone, availability, persistence and physical hangup. Missing handlers, invalid arguments and handler failures send an error result. Duplicate, unknown or cancelled call IDs cannot be answered. Use a durable idempotency key in the app for bookings across reconnects.

An unknown tool name still produces a `tool_call` event. Dispatching it returns and sends `{"error":"unknown tool","code":"unknown_tool"}` under the original call ID, even if a handler with that name was supplied. An unknown call ID raises `ValueError` before any reply is sent.

- Qwen and OpenAI declare functions in the session. During an active response the adapter assembles arguments and waits for `response.done` before exposing calls. It sends `conversation.item.create` with `function_call_output` for each reply, then a single `response.create`.
- Gemini declares functions in `setup`, consumes `toolCall.functionCalls`, honors `toolCallCancellation` and replies with `toolResponse.functionResponses`.
- **Doubao uses an application-level JSON convention** over dialogue chat events. The system role requests an entire chat message shaped like `{"tool_call":{"id":"c1","name":"end_call","arguments":{}}}`. The adapter assembles it through ChatEnded (559) or TTSEnd (359) and replies with a `tool_result` envelope in ChatTextQuery (501). This depends on the model following the prompt and the session accepting text queries. The service may vocalize the JSON. Require app approval before any side effect.

## Verification

The tests use independent wire fixtures, a scripted transport and subprocess CLI checks. The Python runtime uses only the standard library. The test runner needs pytest. With `swift` on PATH, the Foundation regression test feeds nine raw CLI outputs to `JSONDecoder` in one offline invocation using a temporary module cache. That test skips when Swift is unavailable.

```sh
PYTHONPATH=/private/tmp/nlv/lib/python3.14/site-packages PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -B -m pytest -p no:cacheprovider -q test_realtime_providers.py
```

Offline checks cover serialization, parsing, streaming continuity and cancellation. No live account was used. Before deployment verify current model availability, voice and function support, authentication and interruption behavior against each service, especially Doubao event 515 and the chat convention.
