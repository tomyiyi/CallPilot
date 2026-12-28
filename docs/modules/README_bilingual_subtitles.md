# Bilingual live subtitles

`bilingual_subtitles.py` is a Python 3.10+ standard-library engine for a voice-call copilot. It accepts incremental ASR updates, corrects domain vocabulary, normalizes spoken digits, translates through a small deterministic adapter, and emits synchronized bilingual cues.

## Features

- `StreamingTranscriptAssembler` replaces partial updates by stable segment ID, retains caller/assistant labels and millisecond timestamps, and suppresses duplicate or late updates after a final chunk.
- `GlossaryNormalizer` corrects product/API names and accepts additional variant-to-canonical mappings. It converts Chinese digit characters, English spoken digits, and spaced numeric codes to digit strings. Homophones such as `oh`, `to`, `两`, and `幺` produce an ambiguity record so a copilot can ask for read-back confirmation.
- The built-in glossary includes CallPilot, Gemini Live, Qwen-Omni, HFP, mSBC, AirPods, and SF Express variants, including 顺丰. `glossary --list-glossary` prints the active glossary as JSON.
- `Translator` is a small protocol. Pass any object with `translate(text, source_language, target_language) -> str`. `OfflineRuleTranslator` provides deterministic phrase and word rules for Chinese, English, and Japanese without network access.
- `BilingualSubtitlePipeline` combines the components and emits `SubtitleCue` objects with matching source and translated time ranges.
- Export helpers produce WebVTT, SRT, and SwiftUI-friendly JSON Lines.
- The CLI reads and writes JSON or JSONL and has `stream`, `export`, and `glossary` commands.

## Python API

```python
from bilingual_subtitles import (
    BilingualSubtitlePipeline,
    GlossaryNormalizer,
    export_webvtt,
)

pipeline = BilingualSubtitlePipeline(
    normalizer=GlossaryNormalizer({"acme cloud": "AcmeCloud"}),
    source_language="auto",
    target_language="en",
)

cue = pipeline.process({
    "id": "segment-7",
    "speaker": "caller",
    "start_ms": 1200,
    "end_ms": 2200,
    "text": "请打开 open eye，订单号 one two oh three",
    "is_final": True,
})

assert cue is not None
print(cue.source_text)          # 请打开 OpenAI，订单号 1203
print(cue.translated_text)      # deterministic offline translation
print(cue.needs_confirmation)   # True because `oh` is ambiguous
print(export_webvtt(pipeline.cues))
```

`process` returns `None` when the input is an exact duplicate or arrives after a final update. Partial chunks use the same ID as their later final chunk and replace the previous cue in place. `process_many(chunk, ["en", "ja"])` creates synchronized cues for multiple targets.

A custom adapter is deliberately simple:

```python
class MyTranslator:
    def translate(self, text, source_language, target_language):
        return remote_service(text, source_language, target_language)

pipeline = BilingualSubtitlePipeline(translator=MyTranslator())
```

## CLI

Read ASR JSONL from standard input or `--input`:

```sh
printf '%s\n' '{"id":"1","speaker":"caller","start_ms":0,"end_ms":800,"text":"你好","is_final":true}' \
  | python3 bilingual_subtitles.py stream --target en
```

Each changed segment is printed as one JSON cue object. Normalize one string:

```sh
python3 bilingual_subtitles.py glossary 'open eye oh two'
python3 bilingual_subtitles.py glossary --text '电话一三八零零一二三四'
python3 bilingual_subtitles.py glossary --list-glossary
```

Every `stream` JSONL line contains `speaker`, `source_text`, `translated_text`,
`is_final`, and `needs_readback` alongside cue timing and language fields. The
snake-case keys can be decoded directly by Swift `Codable` or `JSONDecoder`.

Convert cue JSONL to an in-memory JSON response:

```sh
python3 bilingual_subtitles.py export --format vtt --input cues.jsonl
python3 bilingual_subtitles.py export --format srt --input cues.jsonl --output call.srt
python3 bilingual_subtitles.py export --format jsonl --input cues.jsonl
```

With `--output`, the selected file is written and the command prints a JSON status object. Without it, the command prints JSON containing the exported `content`.

## Tests

`test_bilingual_subtitles.py` contains pytest tests covering partial/final assembly, sequence ordering, deduplication, glossary replacement, voice-copilot terms, English and Chinese spoken digits, ambiguity flags, all supported offline phrase directions, custom translators, synchronized cues, Swift `JSONDecoder` decoding, three exporters, and all CLI commands.

Run:

```sh
python3 -m pytest -q test_bilingual_subtitles.py
```

The implementation itself has no third-party runtime dependency.
