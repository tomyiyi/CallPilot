"""Voice provider health checks, circuit breakers, routing and JSON CLI."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import math
import os
import statistics
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable, Iterable, Sequence
from urllib.parse import SplitResult, urlsplit


@dataclass(frozen=True)
class VoiceProviderSpec:
    id: str
    route: str
    languages: tuple[str, ...]
    capabilities: tuple[str, ...]
    endpoint: str | None
    zero_cost: bool = False

    def supports(self, language: str, required: Iterable[str]) -> bool:
        return normalize_language(language) in self.languages and set(required).issubset(
            self.capabilities
        )


def normalize_language(language: str) -> str:
    tag = language.strip().lower().replace("_", "-")
    if tag in {"zh", "zh-cn", "zh-hans", "zh-hans-cn", "cmn", "cmn-cn", "mandarin"}:
        return "zh-CN"
    if tag in {"zh-hk", "yue", "yue-hk", "yue-cn", "cantonese"}:
        return "yue-HK"
    if tag in {"en", "en-us", "en-gb", "english"}:
        return "en"
    return tag


_REALTIME = ("duplex", "broadcast")
MATRIX = (
    VoiceProviderSpec(
        "gemini_live", "overseas_relay", ("en", "zh-CN"), _REALTIME,
        "tcp://generativelanguage.googleapis.com:443",
    ),
    VoiceProviderSpec(
        "openai_realtime", "overseas_relay", ("en", "zh-CN"), _REALTIME,
        "tcp://api.openai.com:443",
    ),
    VoiceProviderSpec(
        "qwen_omni", "cn_direct", ("zh-CN", "yue-HK", "en"), _REALTIME,
        "tcp://dashscope.aliyuncs.com:443",
    ),
    VoiceProviderSpec(
        "doubao_realtime", "cn_direct", ("zh-CN",), _REALTIME + ("natural_chinese",),
        "tcp://openspeech.bytedance.com:443",
    ),
    VoiceProviderSpec(
        "edge_tts_local", "local_direct", ("zh-CN", "yue-HK", "en"),
        ("broadcast", "offline"), None, zero_cost=True,
    ),
)
PROVIDERS = {spec.id: spec for spec in MATRIX}
DEFAULT_PRIMARY = "gemini_live"


class Grade(str, Enum):
    FAST = "FAST"
    NORMAL = "NORMAL"
    DEGRADED = "DEGRADED"


def _number(value: float, name: str) -> float:
    if (
        isinstance(value, bool) or not isinstance(value, (int, float))
        or value < 0 or not math.isfinite(value)
    ):
        raise ValueError(f"{name} must be a finite nonnegative number")
    return value


@dataclass(frozen=True)
class Health:
    """One health check. A missing RTT represents complete transport failure."""

    rtt_ms: float | None
    loss_pct: float = 0.0

    def __post_init__(self) -> None:
        if _number(self.loss_pct, "loss_pct") > 100:
            raise ValueError("loss_pct cannot exceed 100")
        if self.rtt_ms is None:
            object.__setattr__(self, "loss_pct", 100.0)
        else:
            _number(self.rtt_ms, "rtt_ms")

    @property
    def grade(self) -> Grade:
        if self.rtt_ms is None or self.rtt_ms > 600 or self.loss_pct >= 5:
            return Grade.DEGRADED
        # Keep the unspecified (500, 600] band NORMAL until the explicit cutoff.
        return Grade.FAST if self.rtt_ms < 200 else Grade.NORMAL


Prober = Callable[[str], Awaitable[float | Health | None]]


def summarize(samples: Iterable[float | Health | None]) -> Health:
    """Use median RTT and equal-weight loss, counting missed attempts as 100%."""
    readings = [s if isinstance(s, Health) else Health(s) for s in samples]
    if not readings:
        raise ValueError("at least one sample is required")
    rtts = [s.rtt_ms for s in readings if s.rtt_ms is not None]
    if not rtts:
        return Health(None)
    return Health(statistics.median(rtts), statistics.fmean(s.loss_pct for s in readings))


def _parse_endpoint(endpoint: str) -> SplitResult:
    parts = urlsplit(endpoint)
    if (
        parts.scheme not in ("tcp", "ws", "wss") or not parts.hostname
        or parts.username is not None or parts.fragment or parts.query
        or not endpoint.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in endpoint)
        or parts.port == 0
        or (parts.scheme == "tcp" and (parts.port is None or parts.path))
    ):
        raise ValueError("expected tcp://host:port or ws[s]://host[:port]/path")
    return parts


async def _websocket_upgrade(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, host: str, path: str
) -> None:
    """Validate the RFC 6455 server handshake without sending application data."""
    key = base64.b64encode(os.urandom(16))
    writer.write(
        f"GET {path} HTTP/1.1\r\nHost: {host}\r\n".encode("ascii")
        + b"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
        + b"Sec-WebSocket-Key: " + key + b"\r\n\r\n"
    )
    await writer.drain()
    try:
        response = await reader.readuntil(b"\r\n\r\n")
    except asyncio.LimitOverrunError as exc:
        raise OSError("oversized WebSocket headers") from exc
    status, *lines = response.split(b"\r\n")
    headers = {}
    for line in lines:
        name, _, value = line.partition(b":")
        headers[name.lower()] = value.strip()
    accept = base64.b64encode(
        hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()
    )
    connection = headers.get(b"connection", b"").lower().split(b",")
    if (
        status.split()[:2] != [b"HTTP/1.1", b"101"]
        or headers.get(b"upgrade", b"").lower() != b"websocket"
        or b"upgrade" not in (token.strip() for token in connection)
        or headers.get(b"sec-websocket-accept") != accept
    ):
        raise OSError("WebSocket upgrade rejected")


async def handshake_rtt(endpoint: str) -> float:
    """Measure connect time, including DNS and any TLS and WebSocket handshake."""
    parts = _parse_endpoint(endpoint)
    tls = parts.scheme == "wss"
    start = time.perf_counter()
    reader, writer = await asyncio.open_connection(
        parts.hostname, parts.port or (443 if tls else 80), ssl=tls
    )
    try:
        if parts.scheme != "tcp":
            await _websocket_upgrade(reader, writer, parts.netloc, parts.path or "/")
        elapsed_ms = (time.perf_counter() - start) * 1000
    except asyncio.CancelledError:
        # A stalled TLS peer must not extend a timeout during cleanup.
        writer.transport.abort()
        raise
    finally:
        writer.close()
    await writer.wait_closed()
    return elapsed_ms


async def probe_endpoint(
    endpoint: str, *, prober: Prober = handshake_rtt, samples: int = 3, timeout: float = 2.0
) -> Health:
    """Run bounded attempts in order. Cancellation and programming errors propagate."""
    if type(samples) is not int or samples < 1 or not _number(timeout, "timeout"):
        raise ValueError("samples and timeout must be positive")
    results = []
    for _ in range(samples):
        try:
            results.append(await asyncio.wait_for(prober(endpoint), timeout))
        except (OSError, EOFError, asyncio.TimeoutError):
            results.append(None)
    return summarize(results)


class CircuitState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


_DISPLAY_NAMES = {
    "gemini_live": "Gemini Live",
    "openai_realtime": "OpenAI Realtime",
    "qwen_omni": "国内直连 Qwen-Omni",
    "doubao_realtime": "国内直连豆包（Doubao）",
    "edge_tts_local": "本地语音播报",
}


def _ui_fields(
    health: Health | None, state: CircuitState, name: str, fallback_action: str | None
) -> dict:
    if state != CircuitState.CLOSED or (health and health.grade == Grade.DEGRADED):
        color = "red"
        if state == CircuitState.HALF_OPEN:
            action = "冷却结束，请重新测速，确认恢复后再切回。"
        else:
            if health is None or health.rtt_ms is None:
                issue = "连接失败"
            elif health.rtt_ms > 600:
                issue = "延迟超过 600 毫秒"
            else:
                issue = "丢包率达到或超过 5%"
            if fallback_action:
                action = f"{issue}，{fallback_action}"
            elif name in PROVIDERS and PROVIDERS[name].route == "overseas_relay":
                action = f"{issue}，建议优先尝试国内直连的 Qwen-Omni 或豆包（Doubao）。"
            else:
                action = f"{issue}，请切换到可用的备用引擎。"
    elif health is None:
        color, action = "yellow", "尚未检测，请先测速。"
    elif health.grade == Grade.FAST:
        color, action = "green", "连接流畅，可继续使用。"
    else:
        color, action = "yellow", "延迟适中，可继续使用并留意变化。"
    return {"badge_color": color, "recommended_action_zh": action}


class CircuitBreaker:
    """A cooldown permits a trial check, never unverified production traffic."""

    def __init__(
        self, failure_threshold: int = 2, cooldown: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if type(failure_threshold) is not int or failure_threshold < 1:
            raise ValueError("failure_threshold must be a positive integer")
        if not _number(cooldown, "cooldown"):
            raise ValueError("cooldown must be positive")
        self.failure_threshold = failure_threshold
        self.cooldown = cooldown
        self.clock = clock
        self._retry_at: float | None = None
        self.failures = 0
        self.last: Health | None = None
        self.checked_at_unix: float | None = None

    @property
    def retry_after_s(self) -> float:
        return 0.0 if self._retry_at is None else max(0.0, self._retry_at - self.clock())

    @property
    def state(self) -> CircuitState:
        if self._retry_at is None:
            return CircuitState.CLOSED
        return CircuitState.OPEN if self.retry_after_s else CircuitState.HALF_OPEN

    @property
    def available(self) -> bool:
        return (
            self.state == CircuitState.CLOSED and self.last is not None
            and self.last.grade != Grade.DEGRADED
        )

    def record(self, health: Health, *, checked_at_unix: float | None = None) -> bool:
        """Suppress checks during cooldown and repeated snapshot observations."""
        if checked_at_unix is not None:
            _number(checked_at_unix, "checked_at_unix")
            if self.checked_at_unix is not None and checked_at_unix <= self.checked_at_unix:
                return False
        state = self.state
        if state == CircuitState.OPEN:
            return False
        self.checked_at_unix = time.time() if checked_at_unix is None else checked_at_unix
        self.last = health
        self.failures = self.failures + 1 if health.rtt_ms is None else 0
        if health.grade != Grade.DEGRADED:
            self._retry_at = None
        elif (
            health.rtt_ms is not None or self.failures >= self.failure_threshold
            or state == CircuitState.HALF_OPEN
        ):
            self._retry_at = self.clock() + self.cooldown
        return True

    def badge(self, name: str = "", *, fallback_action: str | None = None) -> dict:
        state = self.state
        return {
            "rtt_ms": self.last.rtt_ms if self.last else None,
            "loss_pct": self.last.loss_pct if self.last else None,
            "grade": self.last.grade.value if self.last else "UNKNOWN",
            "circuit": state.value,
            "consecutive_failures": self.failures,
            "retry_after_s": self.retry_after_s,
            **_ui_fields(self.last, state, name, fallback_action),
        }

    def saved_state(self) -> dict | None:
        """Persist lockouts and failure streaks only. Healthy routes need fresh checks."""
        if self.last is None or self.available:
            return None
        return {
            "last": asdict(self.last),
            "consecutive_failures": self.failures,
            "checked_at_unix": self.checked_at_unix,
            "retry_at_unix": None if self._retry_at is None else time.time() + self.retry_after_s,
        }

    def restore(self, data: dict) -> None:
        """Validate a full record before changing this circuit."""
        if not isinstance(data, dict):
            raise ValueError("invalid circuit record")
        last = _read_health(data.get("last"))
        failures = data.get("consecutive_failures")
        checked = _number(data.get("checked_at_unix"), "checked_at_unix")
        if (
            last.grade != Grade.DEGRADED or type(failures) is not int or failures < 0
            or (last.rtt_ms is None) != (failures > 0) or "retry_at_unix" not in data
        ):
            raise ValueError("inconsistent circuit record")
        deadline = data["retry_at_unix"]
        retry_at = None
        if deadline is not None:
            remaining = _number(deadline, "retry_at_unix") - time.time()
            # Rebuild a process-local monotonic deadline, bounding wall clock skew.
            retry_at = self.clock() + max(0.0, min(remaining, self.cooldown))
        elif failures == 0 or failures >= self.failure_threshold:
            raise ValueError("missing circuit deadline")
        self.last = last
        self.failures = failures
        self.checked_at_unix = checked
        self._retry_at = retry_at


@dataclass(frozen=True)
class RoutePlan:
    primary: str
    selected: str | None
    fallbacks: tuple[str, ...]
    reason: str


class VoiceRouter:
    """Keep one router per event loop across successive health check cycles."""

    def __init__(
        self, *, providers: Iterable[VoiceProviderSpec] = MATRIX,
        prober: Prober = handshake_rtt, failure_threshold: int = 2,
        cooldown: float = 30.0, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.providers = {spec.id: spec for spec in providers}
        self.prober = prober
        self.circuits = {
            name: CircuitBreaker(failure_threshold, cooldown, clock) for name in self.providers
        }
        self._checking: set[str] = set()
        for spec in self.providers.values():
            if spec.endpoint is None:
                self.circuits[spec.id].record(Health(0.0))

    async def check(self, name: str, *, samples: int = 3, timeout: float = 2.0) -> bool:
        """Run at most one check per provider at a time, including half-open trials."""
        circuit = self.circuits[name]
        endpoint = self.providers[name].endpoint
        if endpoint is None or name in self._checking or circuit.state == CircuitState.OPEN:
            return False
        self._checking.add(name)
        try:
            health = await probe_endpoint(
                endpoint, prober=self.prober, samples=samples, timeout=timeout
            )
            return circuit.record(health)
        finally:
            self._checking.remove(name)

    async def probe(
        self, names: Iterable[str] | None = None, *, samples: int = 3, timeout: float = 2.0
    ) -> dict:
        """Check providers concurrently and return their latest badges."""
        ids = list(self.providers if names is None else dict.fromkeys(names))
        await asyncio.gather(*(self.check(n, samples=samples, timeout=timeout) for n in ids))
        return {n: self.circuits[n].badge(n) for n in ids}

    def select(
        self, primary: str = DEFAULT_PRIMARY, *, language: str = "zh-CN",
        mode: str = "duplex", require: Iterable[str] = (), failover: bool = False,
    ) -> RoutePlan:
        """Plan from the current snapshot. Only confirmed healthy routes are eligible."""
        required = {mode, *require}
        preferred = self.providers[primary]
        circuit = self.circuits[primary]
        if failover:
            reason = "manual"
        elif not preferred.supports(language, required):
            reason = "incompatible"
        elif circuit.state != CircuitState.CLOSED:
            reason = circuit.state.value.lower()
        elif circuit.last is None:
            reason = "unprobed"
        elif not circuit.available:
            reason = "unreachable"
        else:
            reason = "primary"

        priority = {"cn_direct": 0, "local_direct": 1, "overseas_relay": 2}

        def rank(spec: VoiceProviderSpec) -> tuple:
            health = self.circuits[spec.id].last
            assert health is not None
            return priority[spec.route], health.rtt_ms, health.loss_pct, spec.id

        alternatives = sorted(
            (spec for spec in self.providers.values() if spec.id != primary
             and spec.supports(language, required) and self.circuits[spec.id].available),
            key=rank,
        )
        chain = [spec.id for spec in alternatives]
        if reason == "primary":
            chain.insert(0, primary)
        return RoutePlan(primary, chain[0] if chain else None, tuple(chain[1:]), reason)


def _provider(name: str) -> str:
    if not isinstance(name, str) or name not in PROVIDERS:
        raise ValueError(f"unknown provider {name!r}")
    return name


def _load_json(path: str):
    if path == "-":
        return json.load(sys.stdin)
    with open(path, encoding="utf-8") as stream:
        return json.load(stream)


def _read_health(data: dict) -> Health:
    if not isinstance(data, dict) or "rtt_ms" not in data:
        raise ValueError("expected an object with rtt_ms")
    return Health(data["rtt_ms"], data.get("loss_pct", 0.0))


def _load_state(router: VoiceRouter, path: Path) -> None:
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
    except (FileNotFoundError, ValueError, RecursionError):
        return
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return
    circuits = data.get("circuits")
    if not isinstance(circuits, dict):
        return
    for name, record in circuits.items():
        if name not in router.providers or router.providers[name].endpoint is None:
            continue
        try:
            router.circuits[name].restore(record)
        except (ValueError, OverflowError):
            # Keep valid lockouts when a single provider record is corrupt.
            continue


def _save_state(router: VoiceRouter, path: Path) -> None:
    circuits = {
        name: record for name, breaker in router.circuits.items()
        if (record := breaker.saved_state()) is not None
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
    )
    try:
        with temp:
            json.dump({"schema_version": 1, "circuits": circuits}, temp, allow_nan=False)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _plan(router: VoiceRouter, args: argparse.Namespace) -> dict:
    return asdict(router.select(
        args.primary, language=args.language, mode=args.mode, require=args.require,
        failover=args.failover,
    ))


def _snapshot(router: VoiceRouter, path: str) -> None:
    data = _load_json(path)
    if (
        not isinstance(data, dict) or data.get("schema_version") != 1
        or data.get("command") != "probe" or not isinstance(data.get("health"), dict)
    ):
        raise ValueError("expected a version 1 probe snapshot")
    for name, badge in data["health"].items():
        spec = PROVIDERS[_provider(name)]
        if spec.endpoint is not None:
            router.circuits[name].record(
                _read_health(badge), checked_at_unix=badge.get("checked_at_unix")
            )


def _demo(primary: str, cooldown: float) -> list[dict]:
    baseline = {"gemini_live": 105, "openai_realtime": 110, "qwen_omni": 82, "doubao_realtime": 95}
    events = [
        {"at": 0, "provider": name, "rtt_ms": rtt}
        for name, rtt in baseline.items() if name != primary
    ]
    if PROVIDERS[primary].endpoint is not None:
        events.extend([
            {"at": 0, "rtt_ms": 150},
            {"at": 1, "rtt_ms": 120, "loss_pct": 5},
            {"at": 1 + cooldown / 2, "rtt_ms": 120},
            {"at": 1 + cooldown, "rtt_ms": 140},
        ])
    return events


def _simulate(args: argparse.Namespace) -> dict:
    events = _load_json(args.events) if args.events is not None else _demo(args.primary, args.cooldown)
    if not isinstance(events, list) or not events:
        raise ValueError("expected a nonempty JSON array of events")
    now = 0.0
    router = VoiceRouter(
        failure_threshold=args.failure_threshold, cooldown=args.cooldown, clock=lambda: now
    )
    steps = []
    for event in events:
        if not isinstance(event, dict) or "at" not in event:
            raise ValueError("every event needs an at time in seconds")
        if _number(event["at"], "at") < now:
            raise ValueError("event times must be nondecreasing")
        now = event["at"]
        name = _provider(event.get("provider", args.primary))
        if PROVIDERS[name].endpoint is None:
            raise ValueError("local broadcast has no network checks")
        if "samples_ms" in event:
            if not isinstance(event["samples_ms"], list) or {"rtt_ms", "loss_pct"} & event.keys():
                raise ValueError("provide either samples_ms or rtt_ms with optional loss_pct")
            health = summarize(event["samples_ms"])
        else:
            health = _read_health(event)
        breaker = router.circuits[name]
        before = breaker.state.value
        accepted = breaker.record(health)
        steps.append({
            "at": now, "provider": name, "before": before, "accepted": accepted,
            "health": breaker.badge(name), "plan": _plan(router, args),
        })
    return {"steps": steps}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("matrix", help="list the provider capabilities")
    probe = commands.add_parser("probe", help="measure one or more providers")
    probe.add_argument("providers", nargs="*", type=_provider, metavar="PROVIDER")
    select = commands.add_parser("select", help="rank routes from live checks or a snapshot")
    simulate = commands.add_parser("simulate", help="replay health events offline")
    for cmd in (probe, select):
        cmd.add_argument("--state-file", type=Path, metavar="PATH", help="persist circuit state")
        cmd.add_argument("--samples", type=int, default=3, help="attempts per check")
        cmd.add_argument("--timeout", type=float, default=2.0, help="seconds per attempt")
        source = cmd.add_mutually_exclusive_group()
        source.add_argument("--endpoint", action="append", default=[], metavar="PROVIDER=URL")
        if cmd is select:
            source.add_argument("--snapshot", metavar="FILE", help="read probe JSON, - for stdin")
    for cmd in (select, simulate):
        cmd.add_argument("--primary", default=DEFAULT_PRIMARY, choices=PROVIDERS)
        cmd.add_argument("--language", default="zh-CN")
        cmd.add_argument("--mode", default="duplex", choices=("duplex", "broadcast"))
        cmd.add_argument("--require", action="append", default=[], help="additional capability")
        cmd.add_argument("--failover", action="store_true", help="exclude the primary")
    simulate.add_argument("--events", metavar="FILE", help="read JSON events, - for stdin")
    simulate.add_argument("--failure-threshold", type=int, default=2)
    simulate.add_argument("--cooldown", type=float, default=30.0, help="seconds until a trial")
    return parser


def _banner(badge: dict) -> dict:
    return {key: badge[key] for key in ("badge_color", "recommended_action_zh")}


async def _run(args: argparse.Namespace) -> dict:
    if args.command == "matrix":
        return {"providers": [asdict(spec) for spec in MATRIX]}
    if args.command == "simulate":
        return _simulate(args)

    providers = PROVIDERS.copy()
    for override in args.endpoint:
        name, _, url = override.partition("=")
        spec = providers[_provider(name)]
        if spec.endpoint is None:
            raise ValueError("cannot override local broadcast")
        _parse_endpoint(url)
        providers[name] = replace(spec, endpoint=url)
    if args.samples < 1 or not _number(args.timeout, "timeout"):
        raise ValueError("samples and timeout must be positive")
    router = VoiceRouter(providers=providers.values())
    if args.state_file is not None:
        _load_state(router, args.state_file)
    if args.command == "probe":
        health = await router.probe(args.providers or None, samples=args.samples, timeout=args.timeout)
        if args.state_file is not None:
            for name, badge in health.items():
                badge["checked_at_unix"] = router.circuits[name].checked_at_unix
        severity = {"green": 0, "yellow": 1, "red": 2}
        worst = max(health.values(), key=lambda badge: severity[badge["badge_color"]])
        result = {"health": health, **_banner(worst)}
    else:
        if args.snapshot is not None:
            _snapshot(router, args.snapshot)
        else:
            required = {args.mode, *args.require}
            names = [s.id for s in MATRIX if s.supports(args.language, required)
                     and not (args.failover and s.id == args.primary)]
            await router.probe(names, samples=args.samples, timeout=args.timeout)
        plan = _plan(router, args)
        selected = plan["selected"]
        fallback = (f"建议切换至{_DISPLAY_NAMES[selected]}。" if selected
                    else "暂无可用线路，请稍后重试。")
        health = {
            name: circuit.badge(name, fallback_action=fallback if name == args.primary else None)
            for name, circuit in router.circuits.items()
        }
        if plan["reason"] in {"open", "half_open", "unreachable"}:
            banner = _banner(health[args.primary])
        elif selected:
            banner = _banner(health[selected])
        else:
            banner = {"badge_color": "red", "recommended_action_zh": fallback}
        result = {"health": health, "plan": plan, **banner}
    if args.state_file is not None:
        _save_state(router, args.state_file)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    header = {"schema_version": 1, "command": argv[0] if argv else None}
    try:
        args = _parser().parse_args(argv)
        result = asyncio.run(_run(args))
        print(json.dumps({**header, **result}, ensure_ascii=False, allow_nan=False))
    except (ValueError, OSError, OverflowError) as exc:
        error = {**header, "error": str(exc)}
        if header["command"] in ("probe", "select"):
            error["badge_color"] = "red"
            error["recommended_action_zh"] = (
                "文件操作失败，请检查路径和读写权限。" if isinstance(exc, OSError)
                else "请求无效，请检查参数和输入数据。"
            )
        print(json.dumps(error, ensure_ascii=False))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
