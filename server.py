import asyncio
import json
import logging
import math
import os
import re
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated, Any, Literal
from uuid import uuid4

from filelock import FileLock, Timeout as LockTimeout
from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field

from audio import (
    AudioProcessingError,
    audio_tools_available,
    build_audio,
    probe_duration,
    split_narration,
    utf16_length,
)
from browser import AirvozError, AirvozRestricted, open_form


LOGGER = logging.getLogger(__name__)
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_LIMIT = 3000
ACTIVE = {"queued", "running"}
PERMISSION_REQUIRED = (
    "Unattended synthesis is disabled. Confirm that Airvoz permits your workflow before enabling it in the server environment."
)
AudioFormat = Literal["mp3", "wav"]
ToolResult = dict[str, Any]
Speed = Annotated[int, Field(ge=-50, le=100)]
Pitch = Annotated[int, Field(ge=-50, le=50)]
Volume = Annotated[int, Field(ge=10, le=100)]


def normalize_locale(locale: str) -> str:
    locale = locale.strip()
    aliases = {"hi": "hi-IN", "hindi": "hi-IN", "ur": "ur-PK", "urdu": "ur-PK", "en": "en-US"}
    locale = aliases.get(locale.lower(), locale)
    if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})+", locale):
        raise ValueError("Use an Airvoz locale code such as hi-IN, ur-PK or fr-FR.")
    language, *subtags = locale.split("-")
    normalized = [language.lower()]
    for tag in subtags:
        if len(tag) == 4 and tag.isalpha():
            normalized.append(tag.title())
        else:
            normalized.append(tag.upper() if len(tag) == 2 else tag.lower())
    return "-".join(normalized)


def write_json(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def export_audio(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        shutil.copyfile(source, temporary)
        if os.name == "nt":
            temporary.rename(destination)
        else:
            os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


class GenerationService:
    def __init__(self) -> None:
        self.data_dir = Path(os.environ.get("AIRVOZ_DATA_DIR", str(PROJECT_DIR / "airvoz-data"))).resolve()
        self.output_dir = Path(os.environ.get("AIRVOZ_OUTPUT_DIR", str(self.data_dir / "exports"))).resolve()
        self.jobs_dir = self.data_dir / "jobs"
        self.restriction_path = self.data_dir / "restriction.json"
        self.authorized = os.environ.get("AIRVOZ_AUTOMATION_AUTHORIZED") == "1"
        self.interval = float(os.environ.get("AIRVOZ_MIN_INTERVAL_SECONDS", "5"))
        if not math.isfinite(self.interval) or self.interval < 1:
            raise ValueError("AIRVOZ_MIN_INTERVAL_SECONDS must be a finite number of at least 1.")
        self.browser_lock = asyncio.Lock()
        self.tasks: set[asyncio.Task] = set()
        self.last_submission = float("-inf")
        self.restriction: str | None = None

    def recover(self) -> None:
        self.jobs_dir.mkdir(exist_ok=True)
        if self.restriction_path.exists():
            self.restriction = json.loads(self.restriction_path.read_text(encoding="utf-8"))["reason"]
        for path in self.jobs_dir.glob("*/status.json"):
            job = json.loads(path.read_text(encoding="utf-8"))
            if job["status"] in ACTIVE:
                self.update(job, status="interrupted", error="The server exited before this job completed.")

    def update(self, job: dict, **changes: object) -> None:
        job.update(changes, updated_at=datetime.now(timezone.utc).isoformat())
        write_json(self.jobs_dir / job["generation_id"] / "status.json", job)

    def get_job(self, generation_id: str) -> dict:
        if not re.fullmatch(r"[0-9a-f]{32}", generation_id):
            raise ValueError("Invalid generation ID.")
        path = self.jobs_dir / generation_id / "status.json"
        if not path.is_file():
            raise ValueError("Unknown generation ID.")
        return json.loads(path.read_text(encoding="utf-8"))

    def record_restriction(self, error: AirvozRestricted) -> None:
        self.restriction = str(error)
        write_json(self.restriction_path, {"reason": self.restriction})

    def require_access(self) -> None:
        if self.restriction:
            raise AirvozRestricted(f"Airvoz access is paused. {self.restriction}")

    def queue(
        self, text: str, locale: str, voice_id: str | None, speed: int, pitch: int,
        volume: int, audio_format: AudioFormat, long_script: bool,
    ) -> dict:
        if not self.authorized:
            raise ValueError(PERMISSION_REQUIRED)
        self.require_access()
        if not text.strip():
            raise ValueError("Enter narration text.")
        if not long_script and utf16_length(text) > DEFAULT_LIMIT:
            raise ValueError("Airvoz allows up to 3,000 UTF-16 code units. Use generate_long_narration for longer text.")
        if not audio_tools_available():
            raise ValueError("FFmpeg and ffprobe must be available to verify and export audio.")
        locale = normalize_locale(locale)
        generation_id = uuid4().hex
        job_dir = self.jobs_dir / generation_id
        job_dir.mkdir()
        job = {
            "generation_id": generation_id,
            "status": "queued",
            "locale": locale,
            "voice_id": voice_id,
            "audio_format": audio_format,
            "chunks_total": None,
            "chunks_completed": 0,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.update(job)
        task = asyncio.create_task(self.generate(job, job_dir, text, speed, pitch, volume, long_script))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return job.copy()

    async def generate(
        self, job: dict, job_dir: Path, text: str, speed: int, pitch: int,
        volume: int, long_script: bool,
    ) -> None:
        try:
            with TemporaryDirectory(prefix="audio-", dir=job_dir) as staging_dir:
                staging = Path(staging_dir)
                parts = []
                async with self.browser_lock:
                    self.require_access()
                    self.update(job, status="running")
                    try:
                        async with open_form(job["locale"]) as form:
                            limit = min(DEFAULT_LIMIT, await form.character_limit())
                            if not long_script and utf16_length(text) > limit:
                                raise ValueError(f"The current form accepts {limit} UTF-16 code units. Use generate_long_narration.")
                            chunks = split_narration(text, limit) if long_script else [text]
                            voice_id = await form.select_voice(job["voice_id"])
                            await form.setup(speed, pitch, volume)
                            self.update(job, voice_id=voice_id, chunks_total=len(chunks))
                            loop = asyncio.get_running_loop()
                            for number, chunk in enumerate(chunks, 1):
                                await asyncio.sleep(max(0, self.last_submission + self.interval - loop.time()))
                                path = staging / f"part-{number:05d}.mp3"
                                try:
                                    await form.synthesize(chunk, path)
                                finally:
                                    self.last_submission = loop.time()
                                parts.append(path)
                                self.update(job, chunks_completed=number)
                    except AirvozRestricted as error:
                        self.record_restriction(error)
                        raise

                formats: list[AudioFormat] = ["mp3"]
                if job["audio_format"] == "wav":
                    formats.append("wav")
                durations = {}
                for audio_format in formats:
                    build = asyncio.create_task(asyncio.to_thread(build_audio, parts, staging / f"narration.{audio_format}"))
                    try:
                        durations[audio_format] = await asyncio.shield(build)
                    except asyncio.CancelledError:
                        await asyncio.gather(build, return_exceptions=True)
                        raise
                for audio_format in formats:
                    (staging / f"narration.{audio_format}").replace(job_dir / f"narration.{audio_format}")
                self.update(job, status="completed", audio_formats=formats, duration_seconds=durations[job["audio_format"]])
        except asyncio.CancelledError:
            self.update(job, status="interrupted", error="The server stopped before this job completed.")
            raise
        except AirvozRestricted as error:
            self.update(job, status="blocked", error=str(error))
        except (AirvozError, AudioProcessingError, ValueError) as error:
            self.update(job, status="failed", error=str(error))
        except Exception as error:
            LOGGER.error("Airvoz generation %s failed locally (%s)", job["generation_id"], type(error).__name__)
            self.update(job, status="failed", error="Unexpected local generation error. Check the server log.")

    def audio_source(self, generation_id: str, audio_format: AudioFormat | None) -> tuple[Path, AudioFormat]:
        job = self.get_job(generation_id)
        if job["status"] != "completed":
            raise ValueError(f"Audio is unavailable while the generation status is {job['status']}.")
        selected_format = audio_format or job["audio_format"]
        if selected_format not in job["audio_formats"]:
            raise ValueError(f"This job has no {selected_format.upper()} file. Request WAV during generation to produce both formats.")
        source = self.jobs_dir / generation_id / f"narration.{selected_format}"
        if not source.is_file():
            raise ValueError("The generated file is missing from local storage.")
        return source, selected_format


@asynccontextmanager
async def lifespan(_server: FastMCP):
    service = GenerationService()
    service.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(service.data_dir / "server.lock", timeout=0):
            service.recover()
            try:
                yield service
            finally:
                tasks = tuple(service.tasks)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except LockTimeout as error:
        raise RuntimeError("An Airvoz MCP server is already using AIRVOZ_DATA_DIR.") from error


mcp = FastMCP("Airvoz Text to Speech", lifespan=lifespan)


def service_for(ctx: Context) -> GenerationService:
    return ctx.request_context.lifespan_context


@mcp.tool()
async def list_voices(ctx: Context, locale: str | None = None) -> ToolResult:
    """List live Airvoz voices and their IDs, gender and descriptions. Defaults to Hindi and Pakistani Urdu."""
    service = service_for(ctx)
    locales = [normalize_locale(locale)] if locale is not None else ["hi-IN", "ur-PK"]
    catalog = {}
    async with service.browser_lock:
        service.require_access()
        try:
            for code in locales:
                async with open_form(code) as form:
                    catalog[code] = await form.voices()
        except AirvozRestricted as error:
            service.record_restriction(error)
            raise
    return {"voices": catalog}


@mcp.tool()
async def generate_voice(
    ctx: Context, text: str, locale: str = "hi-IN", voice_id: str | None = None,
    speed: Speed = 0, pitch: Pitch = 0, volume: Volume = 100, audio_format: AudioFormat = "mp3",
) -> ToolResult:
    """Queue one Airvoz request and return its generation ID. Speed and pitch are percent changes. Volume is a percent."""
    return service_for(ctx).queue(text, locale, voice_id, speed, pitch, volume, audio_format, long_script=False)


@mcp.tool()
async def generate_long_narration(
    ctx: Context, text: str, locale: str = "hi-IN", voice_id: str | None = None,
    speed: Speed = 0, pitch: Pitch = 0, volume: Volume = 100, audio_format: AudioFormat = "mp3",
) -> ToolResult:
    """Queue a longer script in sequential, character-limited sections and assemble them into one narration."""
    return service_for(ctx).queue(text, locale, voice_id, speed, pitch, volume, audio_format, long_script=True)


@mcp.tool()
async def get_generation_status(ctx: Context, generation_id: str) -> ToolResult:
    """Return job status, selected voice, chunk counts, and the duration after completion."""
    return service_for(ctx).get_job(generation_id)


@mcp.tool()
async def download_audio(
    ctx: Context, generation_id: str, filename: str | None = None,
    directory: str | None = None, audio_format: AudioFormat | None = None,
) -> ToolResult:
    """Export completed audio into the configured output directory or a subdirectory. Existing files are preserved."""
    service = service_for(ctx)
    source, selected_format = service.audio_source(generation_id, audio_format)
    filename = filename or f"{generation_id}.{selected_format}"
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', filename) or Path(filename).suffix.lower() != f".{selected_format}":
        raise ValueError(f"Provide a plain filename ending in .{selected_format}.")
    target_dir = (service.output_dir / (directory or ".")).resolve()
    if not target_dir.is_relative_to(service.output_dir):
        raise ValueError("Export directory must be inside AIRVOZ_OUTPUT_DIR.")
    destination = target_dir / filename
    try:
        await asyncio.to_thread(export_audio, source, destination)
    except FileExistsError as error:
        raise ValueError(f"An export already exists at {destination}.") from error
    return {"generation_id": generation_id, "path": str(destination), "audio_format": selected_format}


@mcp.tool()
async def get_audio_duration(ctx: Context, generation_id: str, audio_format: AudioFormat | None = None) -> ToolResult:
    """Inspect the generated file and return its duration in seconds."""
    source, selected_format = service_for(ctx).audio_source(generation_id, audio_format)
    return {
        "generation_id": generation_id,
        "audio_format": selected_format,
        "duration_seconds": await asyncio.to_thread(probe_duration, source),
    }


@mcp.tool()
async def health_check(ctx: Context) -> ToolResult:
    """Check MCP, local audio tools and the live Airvoz form without submitting narration."""
    service = service_for(ctx)
    result = {
        "mcp": "ok",
        "airvoz": "unknown",
        "audio_tools_available": audio_tools_available(),
        "automation_authorized": service.authorized,
    }
    if service.restriction:
        return {**result, "airvoz": "blocked", "detail": service.restriction}
    if service.browser_lock.locked():
        return {**result, "airvoz": "busy"}
    async with service.browser_lock:
        try:
            async with open_form("hi-IN") as form:
                return {**result, "airvoz": "reachable", "form_character_limit": await form.character_limit()}
        except AirvozRestricted as error:
            service.record_restriction(error)
            return {**result, "airvoz": "blocked", "detail": str(error)}
        except AirvozError as error:
            return {**result, "airvoz": "unavailable", "detail": str(error)}


if __name__ == "__main__":
    mcp.run(transport="stdio")
