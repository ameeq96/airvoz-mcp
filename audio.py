from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import regex


_GRAPHEME = regex.compile(r"\X")
_LINE_BREAK = r"(?:\r\n|\r(?!\n)|\n)"
_PARAGRAPH_END = re.compile(rf"{_LINE_BREAK}(?:[^\S\r\n]*{_LINE_BREAK})+")
_SENTENCE_END = re.compile(r"(?:[.!?]+(?=[\s\"'’”»)]|$)|[।॥۔؟…]+)[\"'’”»)]*")
_WORD_END = re.compile(r"\s+")


def utf16_length(text: str) -> int:
    """Count characters the same way as a browser's JavaScript string length."""
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def split_narration(text: str, limit: int) -> list[str]:
    """Split at natural boundaries and omit any entirely whitespace-only segment."""
    if limit < 1:
        raise ValueError("The per-request character limit must be positive.")
    if not text.strip():
        raise ValueError("The narration must contain text.")
    if utf16_length(text) <= limit:
        return [text]

    offsets = [0]
    units = [0]
    for grapheme in _GRAPHEME.finditer(text):
        offsets.append(grapheme.end())
        units.append(units[-1] + utf16_length(grapheme.group()))

    index_by_offset = {offset: index for index, offset in enumerate(offsets)}
    boundaries = [
        [
            index_by_offset[match.end()]
            for match in pattern.finditer(text)
            if match.end() in index_by_offset
        ]
        for pattern in (_PARAGRAPH_END, _SENTENCE_END, _WORD_END)
    ]

    chunks = []
    start = 0
    last = len(offsets) - 1
    while start < last:
        maximum = bisect_right(units, units[start] + limit) - 1
        if maximum == start:
            raise ValueError("A single Unicode grapheme exceeds the character limit.")
        end = maximum
        if maximum < last:
            preferred = bisect_left(units, units[start] + limit // 2)
            for candidates in boundaries:
                position = bisect_right(candidates, maximum) - 1
                if position >= 0 and candidates[position] >= max(start + 1, preferred):
                    end = candidates[position]
                    break
            else:
                position = bisect_right(boundaries[-1], maximum) - 1
                if position >= 0 and boundaries[-1][position] > start:
                    end = boundaries[-1][position]
        chunk = text[offsets[start]:offsets[end]]
        if chunk.strip():
            chunks.append(chunk)
        start = end

    return chunks


class AudioProcessingError(RuntimeError):
    pass


@dataclass(frozen=True)
class AudioInfo:
    container: str
    codec: str
    sample_rate: int
    channels: int
    time_base: str

    def stream_parameters(self) -> tuple[str, int, int, str]:
        return self.codec, self.sample_rate, self.channels, self.time_base


def _find_tool(name: str) -> str | None:
    executable = shutil.which(os.environ.get(f"AIRVOZ_{name.upper()}") or name)
    return str(Path(executable).resolve()) if executable else None


def audio_tools_available() -> bool:
    return bool(_find_tool("ffmpeg") and _find_tool("ffprobe"))


def _run(name: str, args: list[str], cwd: Path | None = None) -> str:
    executable = _find_tool(name)
    if not executable:
        raise AudioProcessingError(f"{name} was not found on PATH or in AIRVOZ_{name.upper()}.")
    try:
        result = subprocess.run(
            [executable, *args], cwd=cwd, check=True, capture_output=True,
            encoding="utf-8", errors="replace", timeout=600,
        )
    except subprocess.TimeoutExpired as exc:
        raise AudioProcessingError(f"{name} timed out while processing the audio.") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() if exc.stderr else f"exit status {exc.returncode}"
        raise AudioProcessingError(f"{name} could not process the audio. {detail[:500]}") from exc
    except OSError as exc:
        raise AudioProcessingError(f"Could not start {name}. {exc}") from exc
    return result.stdout


def _probe(path: Path) -> AudioInfo:
    output = _run("ffprobe", [
        "-v", "error", "-protocol_whitelist", "file", "-select_streams", "a:0",
        "-show_entries", "format=format_name:stream=codec_name,sample_rate,channels,time_base",
        "-of", "json", str(path.resolve()),
    ])
    try:
        data = json.loads(output)
        stream = data["streams"][0]
        container = data["format"]
        info = AudioInfo(
            container=container["format_name"], codec=stream["codec_name"],
            sample_rate=int(stream["sample_rate"]), channels=int(stream["channels"]),
            time_base=stream["time_base"],
        )
    except (ValueError, IndexError, KeyError, TypeError) as exc:
        raise AudioProcessingError("The file has no readable audio track.") from exc
    if info.sample_rate <= 0 or info.channels <= 0:
        raise AudioProcessingError("The audio track has invalid stream parameters.")
    return info


def probe_duration(path: Path) -> float:
    """Decode the saved audio and measure its playable duration in seconds."""
    progress = _ffmpeg([
        "-nostats", "-progress", "pipe:1", "-protocol_whitelist", "file", "-i", str(path.resolve()),
        "-map", "0:a:0", "-af", "asetpts=N/SR/TB", "-f", "null", "-",
    ])
    for line in reversed(progress.splitlines()):
        key, _, value = line.partition("=")
        if key == "out_time_us" and value.isdecimal() and int(value) > 0:
            return int(value) / 1_000_000
    raise AudioProcessingError("The audio has no positive decoded duration.")


def _ffmpeg(args: list[str], cwd: Path | None = None) -> str:
    return _run("ffmpeg", ["-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", *args], cwd)


def _stage_part(source: Path, staged: Path) -> None:
    try:
        os.link(source, staged)
    except OSError:
        shutil.copyfile(source, staged)


def build_audio(parts: list[Path], output_path: Path) -> float:
    """Save native MP3 or PCM WAV and return the validated output duration."""
    if not parts:
        raise ValueError("At least one audio segment is required.")
    output_format = output_path.suffix.lower()
    if output_format not in {".mp3", ".wav"}:
        raise ValueError("The audio output path must end in .mp3 or .wav.")

    media = [_probe(part) for part in parts]
    if any(info.container != "mp3" or info.codec != "mp3" for info in media):
        raise AudioProcessingError("Airvoz returned a segment that is not MP3 audio.")

    with TemporaryDirectory(prefix="airvoz-audio-", dir=output_path.parent) as temp:
        staging = Path(temp)
        rendered = staging / f"output{output_format}"
        if len(parts) == 1 and output_format == ".mp3":
            shutil.copyfile(parts[0], rendered)
        else:
            stream_copy = (
                output_format == ".mp3" and len({item.stream_parameters() for item in media}) == 1
            )
            sample_rate = max(item.sample_rate for item in media)
            channels = max(item.channels for item in media)
            segments = []
            for i, part in enumerate(parts):
                source = staging / f"source-{i}.mp3"
                _stage_part(part, source)
                if stream_copy:
                    segments.append(source)
                    continue

                decoded = staging / f"decoded-{i}.wav"
                _ffmpeg([
                    "-protocol_whitelist", "file", "-i", source.name, "-map", "0:a:0",
                    "-ar", str(sample_rate), "-ac", str(channels), "-c:a", "pcm_s24le",
                    decoded.name,
                ], staging)
                segments.append(decoded)

            manifest = staging / "segments.ffconcat"
            manifest.write_text(
                "ffconcat version 1.0\n" + "".join(f"file '{item.name}'\n" for item in segments),
                encoding="ascii",
            )
            codec_args = ["-c:a", "copy"]
            if output_format == ".mp3" and not stream_copy:
                codec_args = ["-c:a", "libmp3lame", "-q:a", "0"]
            _ffmpeg([
                "-protocol_whitelist", "file", "-f", "concat", "-safe", "1", "-i", manifest.name,
                "-map", "0:a:0", *codec_args, rendered.name,
            ], staging)

        if _probe(rendered).container != output_format[1:]:
            raise AudioProcessingError("The output container does not match the requested format.")
        duration = probe_duration(rendered)
        rendered.replace(output_path)

    return duration
