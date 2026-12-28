"""Real-time bilingual subtitles and domain glossary correction.

The module intentionally uses only the Python standard library.  A translator
adapter can be supplied through :class:`Translator`; the bundled translator is
small, deterministic, and useful for offline tests and demos.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, Sequence, runtime_checkable


# ---------------------------------------------------------------------------
# Transcript ingestion


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    value = float(value)
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


@dataclass(frozen=True)
class TranscriptChunk:
    """One partial or final ASR update.

    ``segment_id`` should remain stable across partial updates.  ``id`` is
    accepted by :meth:`StreamingTranscriptAssembler.ingest` for JSON payloads.
    Times are milliseconds and ``is_final`` marks the terminal update.
    """

    segment_id: str
    speaker: str
    start_ms: float
    end_ms: float
    text: str
    is_final: bool = False
    language: str = "auto"
    sequence: int | None = None

    def __post_init__(self) -> None:
        if not str(self.segment_id).strip():
            raise ValueError("segment_id is required")
        if not str(self.speaker).strip():
            raise ValueError("speaker is required")
        start = _number(self.start_ms, "start_ms")
        end = _number(self.end_ms, "end_ms")
        if end < start:
            raise ValueError("end_ms must be >= start_ms")
        if not isinstance(self.text, str):
            raise ValueError("text must be a string")
        if not isinstance(self.is_final, bool):
            raise ValueError("is_final must be bool")
        if self.sequence is not None and (
            isinstance(self.sequence, bool) or not isinstance(self.sequence, int)
        ):
            raise ValueError("sequence must be an integer or None")
        object.__setattr__(self, "segment_id", str(self.segment_id))
        object.__setattr__(self, "speaker", str(self.speaker).strip().lower())
        object.__setattr__(self, "start_ms", start)
        object.__setattr__(self, "end_ms", end)
        object.__setattr__(self, "language", normalize_language(self.language))

    @property
    def id(self) -> str:
        return self.segment_id

    @property
    def final(self) -> bool:
        return self.is_final

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["id"] = self.segment_id
        result["final"] = self.is_final
        return result


# Names used by a few ASR SDKs and by callers that prefer segment terminology.
ASRChunk = TranscriptChunk
TranscriptSegment = TranscriptChunk


def normalize_language(language: str | None) -> str:
    value = (language or "auto").strip().lower().replace("_", "-")
    aliases = {
        "zh-cn": "zh", "zh-hans": "zh", "zh-hans-cn": "zh", "cmn": "zh",
        "mandarin": "zh", "en-us": "en", "en-gb": "en", "english": "en",
        "中文": "zh", "普通话": "zh", "日文": "ja", "japanese": "ja",
    }
    return aliases.get(value, value)


class StreamingTranscriptAssembler:
    """Merge partial/final ASR chunks and suppress repeated updates.

    The latest update for a segment replaces its previous partial text.  A
    final segment is retained and every later duplicate is ignored.  ``ingest``
    returns the changed segment, or ``None`` for a duplicate update.
    """

    def __init__(self) -> None:
        self._segments: dict[str, TranscriptChunk] = {}
        self._fingerprints: dict[str, tuple[Any, ...]] = {}
        self._sequences: dict[str, int] = {}
        self._final_ids: set[str] = set()
        self._order: list[str] = []

    @staticmethod
    def _coerce(chunk: TranscriptChunk | Mapping[str, Any]) -> TranscriptChunk:
        if isinstance(chunk, TranscriptChunk):
            return chunk
        if not isinstance(chunk, Mapping):
            raise TypeError("chunk must be TranscriptChunk or a mapping")
        segment_id = chunk.get("segment_id", chunk.get("id", chunk.get("uid")))
        speaker = chunk.get("speaker", chunk.get("speaker_label", "assistant"))
        start = chunk.get("start_ms", chunk.get("start", chunk.get("start_time", 0)))
        end = chunk.get("end_ms", chunk.get("end", chunk.get("end_time", start)))
        text = chunk.get("text", chunk.get("transcript", chunk.get("content", "")))
        final = chunk.get("is_final", chunk.get("final", chunk.get("isFinal", False)))
        language = chunk.get("language", chunk.get("lang", "auto"))
        sequence = chunk.get("sequence", chunk.get("seq"))
        if segment_id is None:
            # Stable enough for ASR streams that omit IDs while retaining a
            # segment start and speaker across partial updates.
            segment_id = f"{str(speaker).strip().lower()}:{float(start):g}"
        return TranscriptChunk(segment_id, speaker, start, end, text, bool(final), language, sequence)

    def ingest(self, chunk: TranscriptChunk | Mapping[str, Any]) -> TranscriptChunk | None:
        item = self._coerce(chunk)
        fingerprint = (
            item.speaker, item.start_ms, item.end_ms, item.text, item.is_final,
            item.language, item.sequence,
        )
        if item.segment_id in self._final_ids:
            return None
        if (
            item.sequence is not None
            and item.segment_id in self._sequences
            and item.sequence < self._sequences[item.segment_id]
        ):
            return None
        if self._fingerprints.get(item.segment_id) == fingerprint:
            return None
        previous = self._segments.get(item.segment_id)
        if previous is not None and previous.is_final:
            return None
        self._segments[item.segment_id] = item
        self._fingerprints[item.segment_id] = fingerprint
        if item.sequence is not None:
            self._sequences[item.segment_id] = item.sequence
        if item.segment_id not in self._order:
            self._order.append(item.segment_id)
        if item.is_final:
            self._final_ids.add(item.segment_id)
        return item

    push = ingest
    add = ingest
    accept = ingest

    def get(self, segment_id: str) -> TranscriptChunk | None:
        return self._segments.get(str(segment_id))

    @property
    def segments(self) -> tuple[TranscriptChunk, ...]:
        ordered = sorted(
            (self._segments[key] for key in self._order),
            key=lambda item: (item.start_ms, item.end_ms, self._order.index(item.segment_id)),
        )
        return tuple(ordered)

    def snapshot(self, *, final_only: bool = False) -> tuple[TranscriptChunk, ...]:
        values = self.segments
        return tuple(item for item in values if item.is_final) if final_only else values

    def flush(self, *, include_partial: bool = True) -> tuple[TranscriptChunk, ...]:
        values = self.segments
        if include_partial:
            return values
        return tuple(item for item in values if item.is_final)

    def reset(self) -> None:
        self._segments.clear()
        self._fingerprints.clear()
        self._sequences.clear()
        self._final_ids.clear()
        self._order.clear()


# ---------------------------------------------------------------------------
# Glossary and digit normalisation


@dataclass(frozen=True)
class GlossaryReplacement:
    original: str
    canonical: str
    start: int
    end: int


@dataclass(frozen=True)
class DigitAmbiguity:
    token: str
    candidates: tuple[str, ...]
    start: int
    end: int
    reason: str = ""

    @property
    def read_back(self) -> str:
        return f"Please confirm {self.token}"


@dataclass(frozen=True)
class NormalizationResult:
    text: str
    replacements: tuple[GlossaryReplacement, ...] = ()
    ambiguities: tuple[DigitAmbiguity, ...] = ()
    normalized_digit_groups: tuple[str, ...] = ()

    @property
    def needs_confirmation(self) -> bool:
        return bool(self.ambiguities)

    @property
    def ambiguous_digits(self) -> tuple[DigitAmbiguity, ...]:
        return self.ambiguities

    @property
    def corrected_text(self) -> str:
        return self.text

    @property
    def digit_groups(self) -> tuple[str, ...]:
        return self.normalized_digit_groups

    @property
    def confirmation_required(self) -> bool:
        return self.needs_confirmation

    @property
    def read_back_prompt(self) -> str | None:
        if not self.ambiguities:
            return None
        return "Please read back the digits " + ", ".join(item.token for item in self.ambiguities)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "replacements": [asdict(item) for item in self.replacements],
            "ambiguities": [asdict(item) for item in self.ambiguities],
            "normalized_digit_groups": list(self.normalized_digit_groups),
            "needs_confirmation": self.needs_confirmation,
            "corrected_text": self.text,
        }


_DEFAULT_GLOSSARY: dict[str, str] = {
    "chat gpt": "ChatGPT", "chatgpt": "ChatGPT", "chat g b t": "ChatGPT",
    "chat gbt": "ChatGPT", "open a i": "OpenAI", "openai": "OpenAI",
    "open eye": "OpenAI", "a p i": "API", "a.p.i.": "API",
    "云闪付": "云闪付", "微信支付": "微信支付", "支付宝": "支付宝",
    "stripe": "Stripe", "strype": "Stripe", "web socket": "WebSocket",
    "websocket": "WebSocket", "json l": "JSONL", "j son": "JSON",
    "callpilot": "CallPilot", "call pilot": "CallPilot", "call-pilot": "CallPilot",
    "gemini live": "Gemini Live", "gemini-live": "Gemini Live", "gemini life": "Gemini Live",
    "qwen omni": "Qwen-Omni", "qwen-omni": "Qwen-Omni", "qwen omnie": "Qwen-Omni",
    "hfp": "HFP", "h f p": "HFP", "h.f.p.": "HFP",
    "msbc": "mSBC", "m sbc": "mSBC", "m s b c": "mSBC", "m.s.b.c.": "mSBC",
    "airpods": "AirPods", "air pods": "AirPods", "airpod": "AirPods", "ear pods": "AirPods",
    "sf express": "SF Express", "sfexpress": "SF Express", "s f express": "SF Express",
    "顺丰": "顺丰", "顺風": "顺丰", "顺风": "顺丰",
}

_EN_DIGITS = {
    "zero": "0", "oh": "0", "o": "0", "one": "1", "won": "1",
    "two": "2", "to": "2", "too": "2", "three": "3", "four": "4",
    "for": "4", "five": "5", "six": "6", "seven": "7", "eight": "8",
    "ate": "8", "nine": "9",
}
_ZH_DIGITS = {char: str(index) for index, char in enumerate("零一二三四五六七八九")}
_ZH_DIGITS.update({"〇": "0", "○": "0", "幺": "1", "两": "2"})
_AMBIGUOUS_EN = {"oh", "o", "to", "too", "for", "ate", "won"}
_AMBIGUOUS_ZH = {"两", "幺", "〇", "○"}


class GlossaryNormalizer:
    """Correct domain terms and turn spoken digit sequences into digits."""

    def __init__(
        self, glossary: Mapping[str, str] | None = None, *, include_defaults: bool = True
    ) -> None:
        self._glossary: dict[str, str] = dict(_DEFAULT_GLOSSARY) if include_defaults else {}
        if glossary:
            self._glossary.update({str(k): str(v) for k, v in glossary.items()})
        self._compiled: re.Pattern[str] | None = None
        self._rebuild()

    @property
    def glossary(self) -> dict[str, str]:
        return dict(self._glossary)

    def _rebuild(self) -> None:
        if self._glossary:
            keys = sorted(self._glossary, key=len, reverse=True)
            self._compiled = re.compile("|".join(re.escape(key) for key in keys), re.IGNORECASE)
        else:
            self._compiled = None

    def add(self, variant: str, canonical: str) -> None:
        if not str(variant).strip() or not str(canonical).strip():
            raise ValueError("variant and canonical must be non-empty")
        self._glossary[str(variant)] = str(canonical)
        self._rebuild()

    add_entry = add
    register = add

    @staticmethod
    def _replace_spoken_english(text: str) -> tuple[str, list[DigitAmbiguity], list[str]]:
        # At least two spoken tokens form a digit sequence.  Single words are
        # left alone so normal prose such as "one reason" is not mangled.
        # Longer alternatives must come first.  Otherwise ``one`` would be
        # consumed as the shorter ``o`` alternative.
        token = r"three|seven|eight|zero|five|four|nine|one|won|two|too|six|oh|to|for|ate|o"
        pattern = re.compile(rf"(?<![A-Za-z])(?:{token})(?:(?:[\s-]+)(?:{token}))+(?![A-Za-z])", re.I)
        ambiguities: list[DigitAmbiguity] = []
        groups: list[str] = []

        def repl(match: re.Match[str]) -> str:
            raw = match.group(0)
            words = re.findall(rf"(?<![A-Za-z])({token})(?![A-Za-z])", raw, re.I)
            digits = "".join(_EN_DIGITS[word.lower()] for word in words)
            groups.append(digits)
            cursor = 0
            for word in words:
                if word.lower() in _AMBIGUOUS_EN:
                    # Offset points into the original source phrase.
                    offset = raw.lower().find(word.lower(), cursor)
                    cursor = offset + len(word)
                    ambiguities.append(DigitAmbiguity(word, (word, _EN_DIGITS[word.lower()]), match.start() + offset, match.start() + offset + len(word), "homophone"))
                else:
                    offset = raw.lower().find(word.lower(), cursor)
                    cursor = offset + len(word)
            return digits

        return pattern.sub(repl, text), ambiguities, groups

    @staticmethod
    def _replace_spoken_chinese(text: str) -> tuple[str, list[DigitAmbiguity], list[str]]:
        chars = set(_ZH_DIGITS)
        char_class = re.escape("".join(chars))
        pattern = re.compile(rf"(?<![{char_class}])([{char_class}](?:\s*[{char_class}]){{1,}})(?![{char_class}])")
        ambiguities: list[DigitAmbiguity] = []
        groups: list[str] = []

        def repl(match: re.Match[str]) -> str:
            raw = match.group(0)
            digits = "".join(_ZH_DIGITS[char] for char in raw if not char.isspace())
            groups.append(digits)
            for offset, char in enumerate(raw):
                if char.isspace():
                    continue
                if char in _AMBIGUOUS_ZH:
                    ambiguities.append(DigitAmbiguity(char, (char, _ZH_DIGITS[char]), match.start() + offset, match.start() + offset + 1, "variant pronunciation"))
            return digits

        return pattern.sub(repl, text), ambiguities, groups

    @staticmethod
    def _replace_numeric_spacing(text: str) -> tuple[str, list[str]]:
        groups: list[str] = []
        # "0 1 2 3" and "12-34-56" are common ASR renderings of a code.
        pattern = re.compile(r"(?<!\d)(\d(?:[\s-]+\d){1,})(?!\d)")

        def repl(match: re.Match[str]) -> str:
            value = re.sub(r"[\s-]+", "", match.group(1))
            groups.append(value)
            return value

        return pattern.sub(repl, text), groups

    def normalize(self, text: str) -> NormalizationResult:
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        value, english_ambiguities, english_groups = self._replace_spoken_english(text)
        value, chinese_ambiguities, chinese_groups = self._replace_spoken_chinese(value)
        value, numeric_groups = self._replace_numeric_spacing(value)
        replacements: list[GlossaryReplacement] = []
        if self._compiled:
            def replace_term(match: re.Match[str]) -> str:
                original = match.group(0)
                # User supplied keys can have case or CJK differences.
                canonical = next(
                    (value for key, value in self._glossary.items()
                     if key.lower() == original.lower()),
                    original,
                )
                replacements.append(GlossaryReplacement(original, canonical, match.start(), match.end()))
                return canonical

            value = self._compiled.sub(replace_term, value)
        return NormalizationResult(
            value,
            tuple(replacements),
            tuple(english_ambiguities + chinese_ambiguities),
            tuple(english_groups + chinese_groups + numeric_groups),
        )

    normalize_text = normalize
    normalise = normalize
    correct = normalize

    def normalize_digits(self, text: str) -> NormalizationResult:
        return GlossaryNormalizer(include_defaults=False).normalize(text)

    def __call__(self, text: str) -> NormalizationResult:
        return self.normalize(text)


DomainGlossary = GlossaryNormalizer
DigitNormalizer = GlossaryNormalizer


def normalize_digits(text: str) -> NormalizationResult:
    """Normalize spoken and spaced digits without requiring a pipeline."""
    return GlossaryNormalizer(include_defaults=False).normalize(text)


def normalize_transcript(text: str, glossary: Mapping[str, str] | None = None) -> NormalizationResult:
    return GlossaryNormalizer(glossary).normalize(text)


# ---------------------------------------------------------------------------
# Translation and cues


@runtime_checkable
class Translator(Protocol):
    def translate(self, text: str, source_language: str, target_language: str) -> str:
        """Translate text from source to target language."""


class OfflineRuleTranslator:
    """Deterministic phrase and word fallback for zh/en/ja demos and tests."""

    _PHRASES: dict[tuple[str, str], dict[str, str]] = {
        ("zh", "en"): {
            "你好": "Hello", "您好": "Hello", "谢谢": "Thank you", "不客气": "You're welcome",
            "请稍等": "Please wait", "再见": "Goodbye", "早上好": "Good morning",
            "我会帮你": "I will help you", "订单号": "Order number", "电话号码": "Phone number",
            "确认一下": "Please confirm", "可以": "Okay", "好的": "Okay",
            "连接失败": "Connection failed", "人工客服": "human support",
        },
        ("en", "zh"): {
            "hello": "你好", "hi": "你好", "thank you": "谢谢", "you're welcome": "不客气",
            "please wait": "请稍等", "goodbye": "再见", "good morning": "早上好",
            "i will help you": "我会帮你", "order number": "订单号", "phone number": "电话号码",
            "please confirm": "请确认", "okay": "好的", "ok": "好的",
            "connection failed": "连接失败", "human support": "人工客服",
        },
        ("zh", "ja"): {"你好": "こんにちは", "您好": "こんにちは", "谢谢": "ありがとう", "请稍等": "少々お待ちください", "再见": "さようなら", "好的": "わかりました"},
        ("ja", "zh"): {"こんにちは": "你好", "ありがとう": "谢谢", "少々お待ちください": "请稍等", "さようなら": "再见", "わかりました": "好的"},
        ("en", "ja"): {"hello": "こんにちは", "thank you": "ありがとう", "please wait": "少々お待ちください", "goodbye": "さようなら"},
        ("ja", "en"): {"こんにちは": "Hello", "ありがとう": "Thank you", "少々お待ちください": "Please wait", "さようなら": "Goodbye"},
    }
    _WORDS: dict[tuple[str, str], dict[str, str]] = {
        ("zh", "en"): {"客户": "customer", "助手": "assistant", "订单": "order", "电话": "phone", "代码": "code", "确认": "confirm"},
        ("en", "zh"): {"customer": "客户", "assistant": "助手", "order": "订单", "phone": "电话", "code": "代码", "confirm": "确认"},
        ("zh", "ja"): {"客户": "顧客", "订单": "注文", "电话": "電話"},
        ("ja", "zh"): {"顧客": "客户", "注文": "订单", "電話": "电话"},
    }

    def translate(self, text: str, source_language: str, target_language: str) -> str:
        source = normalize_language(source_language)
        target = normalize_language(target_language)
        if source == "auto":
            source = detect_language(text)
        if target == "auto" or source == target:
            return text
        table = self._PHRASES.get((source, target), {})
        key = text.strip().lower() if source in {"en", "ja"} else text.strip()
        if key in table:
            return table[key]
        # Longest phrase replacement makes the fallback deterministic while
        # preserving unknown names, numbers, and punctuation.
        result = text
        for phrase, translated in sorted(table.items(), key=lambda pair: len(pair[0]), reverse=True):
            result = re.sub(re.escape(phrase), translated, result, flags=re.IGNORECASE if source in {"en", "ja"} else 0)
        for word, translated in sorted(self._WORDS.get((source, target), {}).items(), key=lambda pair: len(pair[0]), reverse=True):
            result = re.sub(re.escape(word), translated, result, flags=re.IGNORECASE if source in {"en", "ja"} else 0)
        return result

    __call__ = translate


RuleTranslator = OfflineRuleTranslator
DeterministicTranslator = OfflineRuleTranslator


def detect_language(text: str) -> str:
    if re.search(r"[\u3040-\u30ff]", text):
        return "ja"
    if re.search(r"[\u4e00-\u9fff]", text):
        return "zh"
    return "en"


@dataclass(frozen=True)
class SubtitleCue:
    cue_id: str
    start_ms: float
    end_ms: float
    speaker: str
    source_text: str
    translated_text: str
    source_language: str
    target_language: str
    is_final: bool = False
    needs_confirmation: bool = False
    ambiguities: tuple[DigitAmbiguity, ...] = ()
    replacements: tuple[GlossaryReplacement, ...] = ()

    @property
    def id(self) -> str:
        return self.cue_id

    @property
    def text(self) -> str:
        return self.source_text

    @property
    def translation(self) -> str:
        return self.translated_text

    @property
    def original_text(self) -> str:
        return self.source_text

    @property
    def source(self) -> str:
        return self.source_text

    @property
    def target(self) -> str:
        return self.translated_text

    @property
    def start(self) -> float:
        return self.start_ms

    @property
    def end(self) -> float:
        return self.end_ms

    @property
    def digit_ambiguities(self) -> tuple[DigitAmbiguity, ...]:
        return self.ambiguities

    @property
    def needs_readback(self) -> bool:
        """Whether a caller should confirm an ambiguous digit sequence."""
        return self.needs_confirmation

    @property
    def confirmation_prompt(self) -> str | None:
        if not self.needs_confirmation:
            return None
        values = ", ".join(item.token for item in self.ambiguities)
        return f"Please read back the digits {values}"

    @property
    def read_back_prompt(self) -> str | None:
        return self.confirmation_prompt

    @property
    def bilingual_text(self) -> str:
        return f"{self.source_text}\n{self.translated_text}" if self.translated_text else self.source_text

    @property
    def duration_ms(self) -> float:
        return self.end_ms - self.start_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "cue_id": self.cue_id, "id": self.cue_id,
            "start_ms": self.start_ms, "end_ms": self.end_ms,
            "start": self.start_ms, "end": self.end_ms,
            "startMs": self.start_ms, "endMs": self.end_ms,
            "speaker": self.speaker, "source_text": self.source_text,
            "original": self.source_text, "original_text": self.source_text,
            "text": self.source_text, "translated_text": self.translated_text,
            "translated": self.translated_text, "translation": self.translated_text,
            "source_language": self.source_language, "target_language": self.target_language,
            "is_final": self.is_final, "isFinal": self.is_final,
            "needs_confirmation": self.needs_confirmation,
            "needsConfirmation": self.needs_confirmation,
            "needs_readback": self.needs_readback,
            "ambiguities": [asdict(item) for item in self.ambiguities],
            "replacements": [asdict(item) for item in self.replacements],
            "confirmation_prompt": self.confirmation_prompt,
        }


class BilingualSubtitlePipeline:
    """Assemble ASR chunks, normalize text, translate, and emit synced cues."""

    def __init__(
        self,
        translator: Translator | None = None,
        normalizer: GlossaryNormalizer | None = None,
        *,
        source_language: str = "auto",
        target_language: str = "en",
        assembler: StreamingTranscriptAssembler | None = None,
    ) -> None:
        self.translator = translator or OfflineRuleTranslator()
        self.normalizer = normalizer or GlossaryNormalizer()
        self.source_language = normalize_language(source_language)
        self.target_language = normalize_language(target_language)
        self.assembler = assembler or StreamingTranscriptAssembler()
        self._cues: dict[str, SubtitleCue] = {}
        self._order: list[str] = []

    def _call_translator(self, text: str, source: str, target: str) -> str:
        method = getattr(self.translator, "translate", self.translator)
        try:
            value = method(text, source, target)
        except TypeError:
            # Some adapters use keyword names or a compact two-argument form.
            try:
                value = method(text=text, source_language=source, target_language=target)
            except TypeError:
                value = method(text, target)
        if not isinstance(value, str):
            raise TypeError("translator must return a string")
        return value

    def process(
        self, chunk: TranscriptChunk | Mapping[str, Any], *, target_language: str | None = None
    ) -> SubtitleCue | None:
        segment = self.assembler.ingest(chunk)
        if segment is None:
            return None
        normalized = self.normalizer.normalize(segment.text)
        source = self.source_language if self.source_language != "auto" else (
            segment.language if segment.language != "auto" else detect_language(normalized.text)
        )
        target = normalize_language(target_language or self.target_language)
        translated = self._call_translator(normalized.text, source, target)
        cue = SubtitleCue(
            cue_id=segment.segment_id, start_ms=segment.start_ms, end_ms=segment.end_ms,
            speaker=segment.speaker, source_text=normalized.text, translated_text=translated,
            source_language=source, target_language=target, is_final=segment.is_final,
            needs_confirmation=normalized.needs_confirmation,
            ambiguities=normalized.ambiguities, replacements=normalized.replacements,
        )
        self._cues[cue.cue_id] = cue
        if cue.cue_id not in self._order:
            self._order.append(cue.cue_id)
        return cue

    ingest = process
    push = process
    process_chunk = process
    translate_chunk = process
    handle_chunk = process

    def process_many(self, chunk: TranscriptChunk | Mapping[str, Any], targets: Sequence[str]) -> tuple[SubtitleCue, ...]:
        # One assembler update can feed several synchronized target languages.
        first = self.process(chunk, target_language=targets[0]) if targets else None
        if first is None:
            return ()
        result = [first]
        segment = self.assembler.get(first.cue_id)
        assert segment is not None
        normalized = self.normalizer.normalize(segment.text)
        for target in targets[1:]:
            source = first.source_language
            translated = self._call_translator(normalized.text, source, normalize_language(target))
            result.append(SubtitleCue(
                cue_id=segment.segment_id, start_ms=segment.start_ms, end_ms=segment.end_ms,
                speaker=segment.speaker, source_text=normalized.text, translated_text=translated,
                source_language=source, target_language=normalize_language(target), is_final=segment.is_final,
                needs_confirmation=normalized.needs_confirmation, ambiguities=normalized.ambiguities,
                replacements=normalized.replacements,
            ))
        return tuple(result)

    def get(self, cue_id: str) -> SubtitleCue | None:
        return self._cues.get(str(cue_id))

    @property
    def cues(self) -> tuple[SubtitleCue, ...]:
        return tuple(self._cues[key] for key in self._order)

    def snapshot(self) -> tuple[SubtitleCue, ...]:
        return self.cues

    def export_webvtt(self) -> str:
        return export_webvtt(self.cues)

    def export_srt(self) -> str:
        return export_srt(self.cues)

    def export_swiftui_jsonl(self) -> str:
        return export_swiftui_jsonl(self.cues)

    def export_jsonl(self) -> str:
        return self.export_swiftui_jsonl()

    def export(self, format: str) -> str:
        return export_cues(self.cues, format)


SubtitlePipeline = BilingualSubtitlePipeline
BilingualSubtitleEngine = BilingualSubtitlePipeline
LiveSubtitleEngine = BilingualSubtitlePipeline


# ---------------------------------------------------------------------------
# Export formats


def _millis(value: float | int) -> int:
    return max(0, int(round(float(value))))


def _timestamp(ms: float | int, *, webvtt: bool = True) -> str:
    total = _millis(ms)
    hours, remainder = divmod(total, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1_000)
    separator = "." if webvtt else ","
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{separator}{millis:03d}"


def _cue_list(cues: Iterable[SubtitleCue]) -> list[SubtitleCue]:
    return [cue if isinstance(cue, SubtitleCue) else _cue_from_dict(cue) for cue in cues]  # type: ignore[arg-type]


def export_webvtt(cues: Iterable[SubtitleCue], *, include_speaker: bool = True) -> str:
    output = ["WEBVTT", ""]
    for index, cue in enumerate(_cue_list(cues), 1):
        output.append(cue.cue_id or str(index))
        output.append(f"{_timestamp(cue.start_ms)} --> {_timestamp(cue.end_ms)}")
        prefix = f"{cue.speaker}: " if include_speaker and cue.speaker else ""
        output.append(prefix + cue.bilingual_text)
        output.append("")
    return "\n".join(output)


def export_srt(cues: Iterable[SubtitleCue], *, include_speaker: bool = True) -> str:
    output: list[str] = []
    for index, cue in enumerate(_cue_list(cues), 1):
        output.extend([
            str(index),
            f"{_timestamp(cue.start_ms, webvtt=False)} --> {_timestamp(cue.end_ms, webvtt=False)}",
            (f"{cue.speaker}: " if include_speaker and cue.speaker else "") + cue.bilingual_text,
            "",
        ])
    return "\n".join(output)


def export_swiftui_jsonl(cues: Iterable[SubtitleCue]) -> str:
    return "".join(json.dumps(cue.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n" for cue in cues)


class SubtitleExporter:
    webvtt = staticmethod(export_webvtt)
    vtt = staticmethod(export_webvtt)
    srt = staticmethod(export_srt)
    jsonl = staticmethod(export_swiftui_jsonl)
    swiftui_jsonl = staticmethod(export_swiftui_jsonl)


def export_cues(cues: Iterable[SubtitleCue], format: str) -> str:
    normalized = format.lower().lstrip(".")
    if normalized in {"vtt", "webvtt"}:
        return export_webvtt(cues)
    if normalized == "srt":
        return export_srt(cues)
    if normalized in {"jsonl", "swiftui", "swiftui-jsonl"}:
        return export_swiftui_jsonl(cues)
    raise ValueError("format must be vtt, srt, or jsonl")


# ---------------------------------------------------------------------------
# CLI


def _read_lines(path: str | None) -> list[str]:
    if path and path != "-":
        return Path(path).read_text(encoding="utf-8").splitlines()
    return sys.stdin.read().splitlines()


def _json_load_lines(path: str | None) -> list[dict[str, Any]]:
    result = []
    for line in _read_lines(path):
        if line.strip():
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("each input line must be a JSON object")
            result.append(value)
    return result


def _cli_stream(args: argparse.Namespace) -> int:
    normalizer = GlossaryNormalizer()
    if args.glossary:
        data = json.loads(Path(args.glossary).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("glossary file must contain an object")
        normalizer = GlossaryNormalizer(data)
    pipeline = BilingualSubtitlePipeline(normalizer=normalizer, source_language=args.source, target_language=args.target)
    for item in _json_load_lines(args.input):
        cue = pipeline.process(item)
        if cue is not None:
            print(json.dumps(cue.to_dict(), ensure_ascii=False, separators=(",", ":")))
    return 0


def _cue_from_dict(item: Mapping[str, Any]) -> SubtitleCue:
    ambiguities = tuple(DigitAmbiguity(**value) for value in item.get("ambiguities", ()))
    replacements = tuple(GlossaryReplacement(**value) for value in item.get("replacements", ()))
    return SubtitleCue(
        cue_id=str(item.get("cue_id", item.get("id", ""))),
        start_ms=float(item.get("start_ms", item.get("startMs", item.get("start", 0)))),
        end_ms=float(item.get("end_ms", item.get("endMs", item.get("end", 0)))),
        speaker=str(item.get("speaker", "")),
        source_text=str(item.get("source_text", item.get("original", item.get("text", "")))),
        translated_text=str(item.get("translated_text", item.get("translated", item.get("translation", "")))),
        source_language=normalize_language(item.get("source_language", "auto")),
        target_language=normalize_language(item.get("target_language", "en")),
        is_final=bool(item.get("is_final", item.get("isFinal", False))),
        needs_confirmation=bool(item.get(
            "needs_confirmation",
            item.get("needs_readback", item.get("needsConfirmation", False)),
        )),
        ambiguities=ambiguities,
        replacements=replacements,
    )


def _cli_export(args: argparse.Namespace) -> int:
    items = _json_load_lines(args.input)
    cues = [_cue_from_dict(item) for item in items]
    content = export_cues(cues, args.format)
    if args.output and args.output != "-":
        Path(args.output).write_text(content, encoding="utf-8")
        print(json.dumps({"format": args.format, "output": args.output, "count": len(cues)}, ensure_ascii=False))
    else:
        print(json.dumps({"format": args.format, "content": content, "count": len(cues)}, ensure_ascii=False))
    return 0


def _cli_glossary(args: argparse.Namespace) -> int:
    normalizer = GlossaryNormalizer()
    if args.glossary:
        data = json.loads(Path(args.glossary).read_text(encoding="utf-8"))
        normalizer = GlossaryNormalizer(data)
    if args.list_glossary:
        print(json.dumps({"glossary": normalizer.glossary}, ensure_ascii=False, sort_keys=True))
        return 0
    text = args.text if args.text is not None else args.text_option
    if text is None:
        raise ValueError("glossary requires text")
    print(json.dumps(normalizer.normalize(text).to_dict(), ensure_ascii=False, separators=(",", ":")))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Offline bilingual live subtitle engine")
    sub = parser.add_subparsers(dest="command", required=True)
    stream = sub.add_parser("stream", help="read ASR JSONL and emit cue JSONL")
    stream.add_argument("--input", "-i", default="-", help="JSONL file, or - for stdin")
    stream.add_argument("--source", default="auto")
    stream.add_argument("--target", default="en")
    stream.add_argument("--glossary")
    stream.set_defaults(func=_cli_stream)
    export = sub.add_parser("export", help="convert cue JSONL to VTT, SRT, or JSONL")
    export.add_argument("--input", "-i", default="-")
    export.add_argument("--format", "-f", required=True, choices=("vtt", "srt", "jsonl"))
    export.add_argument("--output", "-o", default="-")
    export.set_defaults(func=_cli_export)
    glossary = sub.add_parser("glossary", help="normalize one transcript string")
    glossary.add_argument("text", nargs="?")
    glossary.add_argument("--text", dest="text_option")
    glossary.add_argument("--glossary")
    glossary.add_argument(
        "--list-glossary",
        action="store_true",
        help="output the active variant-to-canonical glossary as JSON",
    )
    glossary.set_defaults(func=_cli_glossary)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except json.JSONDecodeError as exc:
        parser.error(f"JSON input error: {exc}")
    except (OSError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
