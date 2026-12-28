# Real-time voice provider router

`provider_router.py` measures endpoint health and returns a provider ID and a
ranked fallback list. The application owns the voice session and switches
engines using that plan. The router uses Python 3.10+ and the standard library.
Only the tests need pytest.

## Try it offline

```sh
python3 provider_router.py matrix
python3 provider_router.py simulate --cooldown 10
python3 provider_router.py select --mode broadcast --require offline
python3 -m pytest -q test_provider_router.py
```

The demo starts with healthy alternatives, then introduces 5% loss on
`gemini_live`. The plan switches to `qwen_omni`, ignores a check during cooldown
and returns to Gemini after a successful trial. Simulation uses a virtual clock.
Tests use injected measurements and fake transports without vendor access.

## Capability matrix

| Provider | Route | Languages | Capabilities |
| --- | --- | --- | --- |
| `gemini_live` | Overseas / relay | Mandarin, English | Duplex, broadcast |
| `openai_realtime` | Overseas / relay | Mandarin, English | Duplex, broadcast |
| `qwen_omni` | CN direct | Cantonese, Mandarin, English | Duplex, broadcast |
| `doubao_realtime` | CN direct | Mandarin | Duplex, broadcast, `natural_chinese` |
| `edge_tts_local` | Local direct, zero cost | Cantonese, Mandarin, English | Broadcast, `offline` |

The local profile assumes an installed offline speech adapter with the listed
voices. It has a synthetic 0 ms network RTT and never opens a socket. Actual
speech startup time and voice availability depend on the application.

The default request uses `--primary gemini_live --language zh-CN --mode duplex`.
Language aliases include `Mandarin`, `zh`, `zh-CN`, `Cantonese`, `yue`, `zh-HK`,
`yue-HK`, `en` and `en-US`. Repeat `--require` to require all specified capabilities.
For example, `--require natural_chinese` narrows a Mandarin request to Doubao.

## Live checks and one-click failover

```sh
python3 provider_router.py probe --samples 3 --timeout 2
python3 provider_router.py probe qwen_omni doubao_realtime
python3 provider_router.py select --primary openai_realtime --language Mandarin
python3 provider_router.py select --language Cantonese --mode duplex
python3 provider_router.py probe | python3 provider_router.py select --snapshot -
```

Network defaults measure TCP connection time to the vendor hosts on port 443.
For relay measurements, supply the actual health endpoint in place of the example
hostname below. Repeat `--endpoint` for additional overrides on `probe` or live
`select`.

```sh
python3 provider_router.py probe gemini_live \
  --endpoint gemini_live=wss://relay.example/health
```

Use `tcp://host:port`, `ws://host[:port]/path` or `wss://host[:port]/path`.
WebSocket probes verify the HTTP upgrade response. WSS also verifies the TLS
certificate. Use a health endpoint that accepts unauthenticated upgrades.
Credentials, query strings and fragments are excluded. The reported time
includes DNS, connection setup and any TLS and WebSocket handshakes. A successful
check shows network reachability. Voice API authorization is a separate check.

## SwiftUI bridge and persistent state

Run `probe` and `select` with the same optional `--state-file PATH` to retain
failure counts and circuit cooldowns across short-lived processes. Use a separate
file for the latest probe output. A button can rerank that snapshot with
`--failover` to skip the primary without a new network request.

```sh
python3 provider_router.py probe --state-file circuits.json > health.json
python3 provider_router.py select --state-file circuits.json --snapshot health.json
python3 provider_router.py select --state-file circuits.json --snapshot health.json --failover
```

- Without `--state-file`, each invocation starts fresh. `matrix` and `simulate`
  always run independently of the live state.
- The versioned JSON file contains outstanding failure streaks and lockouts
  keyed by provider ID. Healthy checks remove the corresponding entry. Missing
  network readings stay unverified, so an old successful RTT cannot authorize
  traffic. Use one file per network or relay configuration.
- Cooldown deadlines use Unix seconds on disk and a monotonic timer in memory.
  An expired deadline allows a trial. It takes a successful check to resume
  traffic. With persistence enabled, probe badges include `checked_at_unix` so
  replaying the same failed observation during its streak does not increment
  the counter. Hand-authored readings without timestamps count as new checks.
- A missing file or invalid JSON document starts a fresh history. A malformed
  provider record is skipped individually. A successful command writes a
  temporary file beside the destination, flushes it, calls `fsync`, then commits
  with `os.replace`. Filesystem errors return a JSON error. An interrupted
  replacement leaves the previous file intact.
- Serialize invocations sharing a state file in the bridge. Atomic replacement
  protects file integrity. Concurrent writers can still overwrite each other's
  updates.

## JSON for a GUI

Each command emits one JSON object on stdout with `schema_version` equal to
`1` and a `command` name. Valid requests exit with code 0, including when all
routes are unavailable. Input and filesystem errors return an `error` string
and exit with code 2. Errors from `probe` and `select` also include a red
banner and Chinese guidance. Explicit `--help` prints text.

| Command | Additional fields |
| --- | --- |
| `matrix` | `providers` array of specs with ID, route, languages, capabilities, endpoint and zero-cost flag |
| `probe` | `health` keyed by requested provider ID and two banner fields |
| `select` | `health` for all providers, a `plan` object and two banner fields |
| `simulate` | `steps` array with `at`, `provider`, `before`, `accepted`, the resulting badge in `health` and the updated `plan` |

Decode `badge_color` and `recommended_action_zh` on each badge for provider
rows. The same fields at the top level drive the banner. A probe reports the
worst color in the batch. A selection keeps a failed primary's banner red while
its fallback can show a green row. Otherwise the banner describes the selected
provider, or indicates no available route in red. Use `plan.selected` to switch
engines. The Chinese recommendation is display text.

An example provider badge for a failed primary with a healthy Qwen fallback
appears below.

```json
{
  "rtt_ms": 740,
  "loss_pct": 0,
  "grade": "DEGRADED",
  "circuit": "OPEN",
  "consecutive_failures": 0,
  "retry_after_s": 30,
  "badge_color": "red",
  "recommended_action_zh": "延迟超过 600 毫秒，建议切换至国内直连 Qwen-Omni。"
}
```

The matching plan lists remaining alternatives after the selected route.

```json
{
  "primary": "gemini_live",
  "selected": "qwen_omni",
  "fallbacks": ["doubao_realtime", "openai_realtime"],
  "reason": "open"
}
```

`reason` describes the primary decision and can be `primary`, `manual`,
`incompatible`, `unprobed`, `unreachable`, `open` or `half_open`. A missing RTT
is JSON `null`. `select --snapshot` recomputes grades from the measurements in
one recent probe response without network activity.

## Health and recovery

Providers run concurrently. Each check makes three sequential attempts by default
with a two-second timeout per attempt. RTT is the median of successful attempts.
Loss is the average percentage across attempts. Each missed attempt contributes
100% and each successful built-in handshake contributes 0%. This estimates
transport failure rate. Supply measured packet loss through a custom prober when
available. With three attempts, one miss means 33.3% loss. Use 20 for 5% increments.

| Badge | Color | Rule |
| --- | --- | --- |
| `DEGRADED` | `red` | No successful attempt, RTT above 600 ms, or loss at least 5% |
| `FAST` | `green` | RTT below 200 ms and loss below 5% |
| `NORMAL` | `yellow` | RTT from 200 through 600 ms with loss below 5%. The unspecified range above 500 through 600 ms stays normal until the explicit degradation threshold is crossed. |
| `UNKNOWN` | `yellow` | No measurement yet. The row prompts the user to run a check. |

Each provider has its own circuit. Open and half-open circuits stay red.

1. **CLOSED** allows checks. A completed check with excessive RTT or loss opens
   the circuit immediately. A check with no successful attempts removes the route
   from selection immediately and counts as one failure. Two consecutive failed
   checks open the circuit by default. A successful check resets the counter.
2. **OPEN** suppresses checks and traffic for 30 seconds by default.
3. **HALF_OPEN** allows one check at a time after cooldown. Traffic stays on the
   fallback until a healthy check closes the circuit. A failed or degraded trial
   starts a fresh cooldown.

Selection keeps a healthy, compatible primary unless `--failover` excludes it.
Alternatives must match the language, mode and all required capabilities and have
a healthy reading on a closed circuit. They rank by CN direct, local direct, then
overseas relay. Within a group the lowest RTT wins, followed by lowest loss and
provider ID. Duplex never falls back to a broadcast-only engine. If no route
qualifies, `selected` is `null` and `fallbacks` is empty.

## Replay a custom incident

Pass a JSON array via `--events FILE` or stdin. Event times are nondecreasing
seconds. The provider defaults to the primary. Supply either `rtt_ms` with
optional `loss_pct` or a nonempty `samples_ms` array. Use `null` for a miss.
Include an initial check for each desired network fallback.

```sh
python3 provider_router.py simulate --events - --failure-threshold 2 --cooldown 5 <<'JSON'
[
  {"at": 0, "provider": "qwen_omni", "samples_ms": [91, 800, 95]},
  {"at": 0, "rtt_ms": 105},
  {"at": 1, "rtt_ms": null},
  {"at": 2, "rtt_ms": null},
  {"at": 4, "rtt_ms": 100},
  {"at": 7, "rtt_ms": 110}
]
JSON
```

The event at 4 seconds has `accepted: false`. At 7 seconds the trial succeeds.

## Python integration

```python
import asyncio
from provider_router import Health, VoiceRouter


async def custom_probe(endpoint: str) -> Health:
    # Replace this offline example with transport telemetry.
    return Health(rtt_ms=85, loss_pct=0.2)


async def main():
    router = VoiceRouter(prober=custom_probe, failure_threshold=2, cooldown=30)
    for _ in range(2):
        badges = await router.probe(samples=3, timeout=2)
        plan = router.select("gemini_live", language="zh-CN", mode="duplex")
        print(badges["gemini_live"]["grade"], plan.selected, plan.fallbacks)


asyncio.run(main())
```

Omit `prober` for live handshakes. The injected async callable receives one
endpoint per attempt and may return RTT in milliseconds, a `Health` value or
`None`. Network errors, EOF and timeouts count as misses. Cancellation and
programming errors propagate. Retain the router across periodic checks on one
event loop and call `router.select(failover=True)` for a manual switch using
the latest readings.
