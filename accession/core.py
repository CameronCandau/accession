from __future__ import annotations

import json
import logging
import os
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from .log import event
from .plugins import ProviderRegistry, SourcePlan, StageContext, job_plan, load_registry
from .state import (
    TERMINAL_STATUSES,
    Config,
    Store,
    normalize_review,
    now,
)

AUDIO_EXTENSIONS = {".aac", ".alac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav"}
REJECTED_EXTENSIONS = {".bat", ".cmd", ".com", ".exe", ".js", ".msi", ".ps1", ".py", ".sh"}
TOOL_LOG_CHUNK_CHARS = 8000
MAX_COVER_BYTES = 10 * 1024 * 1024
MAX_COVER_PIXELS = 40_000_000
BEETS_ALBUM_CONFIG = Path(__file__).with_name("beets-album.yaml")
BEETS_EMBEDDED_CONFIG = Path(__file__).with_name("beets-embedded.yaml")
logger = logging.getLogger("accession")


def tool_environment(config: Config) -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(
        {
            "BEETSDIR": str(config.config_dir / "beets"),
            "HOME": str(config.config_dir),
            "XDG_CONFIG_HOME": str(config.config_dir),
        }
    )
    return environment


class RejectedError(RuntimeError):
    pass


class ToolError(RuntimeError):
    def __init__(self, message: str, exit_code: int | None = None):
        super().__init__(message)
        self.exit_code = exit_code


class NeedsReviewError(RejectedError):
    pass


def classify_url(value: str, registry: ProviderRegistry | None = None) -> str:
    return (registry or load_registry()).classify_url(value)


def validate_cover(config: Config, path: Path) -> None:
    if path.stat().st_size > MAX_COVER_BYTES:
        raise ValueError("cover image exceeds 10 MiB")
    result = subprocess.run(
        [
            config.ffprobe_bin,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    try:
        stream = json.loads(result.stdout)["streams"][0] if result.returncode == 0 else {}
        width, height = int(stream["width"]), int(stream["height"])
    except (IndexError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        stream, width, height = {}, 0, 0
    expected_codec = "png" if path.suffix.lower() == ".png" else "mjpeg"
    if stream.get("codec_name") != expected_codec or width < 1 or height < 1 or width * height > MAX_COVER_PIXELS:
        raise ValueError("cover must be a valid JPEG or PNG no larger than 40 megapixels")


def install_cover(config: Config, audio: Path, source: Path) -> None:
    suffix = source.suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png"}:
        raise ValueError("cover must be a JPEG or PNG")
    suffix = ".jpg" if suffix == ".jpeg" else suffix
    temporary = audio.with_name(f".cover-copy{suffix}")
    try:
        shutil.copy2(source, temporary)
        validate_cover(config, temporary)
        destination = audio.with_name(f"cover{suffix}")
        temporary.replace(destination)
        for name in ("cover.jpg", "cover.jpeg", "cover.png"):
            candidate = audio.with_name(name)
            if candidate != destination:
                candidate.unlink(missing_ok=True)
    finally:
        temporary.unlink(missing_ok=True)


def share_first_cover(paths: list[Path]) -> None:
    source = next(
        (
            path.with_name(name)
            for path in paths
            for name in ("cover.jpg", "cover.jpeg", "cover.png")
            if path.with_name(name).is_file()
        ),
        None,
    )
    if source is None:
        return
    suffix = ".jpg" if source.suffix.lower() == ".jpeg" else source.suffix.lower()
    for path in paths:
        destination = path.with_name(f"cover{suffix}")
        if destination != source:
            shutil.copy2(source, destination)
        for name in ("cover.jpg", "cover.jpeg", "cover.png"):
            candidate = path.with_name(name)
            if candidate != destination:
                candidate.unlink(missing_ok=True)


def safe_extract_zip(config: Config, archive_path: Path, output_dir: Path) -> None:
    if archive_path.stat().st_size > config.max_archive_bytes:
        raise RejectedError("archive exceeds maximum upload size")
    try:
        with zipfile.ZipFile(archive_path) as archive:
            infos = archive.infolist()
            if len(infos) > config.max_archive_files:
                raise RejectedError("archive contains too many entries")

            total_size = 0
            targets: set[PurePosixPath] = set()
            members: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
            for info in infos:
                name = info.filename.replace("\\", "/")
                path = PurePosixPath(name)
                if "\0" in info.orig_filename or not path.parts or path.is_absolute() or ".." in path.parts:
                    raise RejectedError(f"unsafe archive path: {info.orig_filename}")
                if path in targets:
                    raise RejectedError(f"duplicate archive path: {path}")
                targets.add(path)

                mode = info.external_attr >> 16 if info.create_system == 3 else 0
                if stat.S_ISLNK(mode):
                    raise RejectedError(f"archive symlink rejected: {info.filename}")
                if name.endswith("/"):
                    continue
                if info.flag_bits & 1:
                    raise RejectedError("encrypted archives are not supported")
                if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                    raise RejectedError(f"unsupported ZIP compression: {info.filename}")
                if path.suffix.lower() in REJECTED_EXTENSIONS:
                    raise RejectedError(f"archive executable rejected: {info.filename}")

                total_size += info.file_size
                if info.file_size > config.max_expanded_bytes or total_size > config.max_expanded_bytes:
                    raise RejectedError("archive expanded size limit exceeded")
                members.append((info, path))

            output_dir.mkdir(parents=True, exist_ok=True)
            total_written = 0
            for info, relative in members:
                target = output_dir.joinpath(*relative.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(info) as source, target.open("xb") as destination:
                    while chunk := source.read(1024 * 1024):
                        written += len(chunk)
                        total_written += len(chunk)
                        if written > info.file_size or total_written > config.max_expanded_bytes:
                            raise RejectedError("archive expanded size limit exceeded")
                        destination.write(chunk)
                if written != info.file_size:
                    raise RejectedError(f"archive member size mismatch: {info.filename}")
    except RejectedError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError) as error:
        raise RejectedError(f"invalid ZIP archive: {error}") from error


def stage_local_input(config: Config, source: Path, destination: Path) -> None:
    if source.is_symlink() or not source.exists() or not (source.is_file() or source.is_dir()):
        raise ValueError("local source must be an existing regular file or directory")
    paths = [source] if source.is_file() else list(source.rglob("*"))
    files = [path for path in paths if path.is_file()]
    if len(files) > config.max_archive_files:
        raise ValueError("local source contains too many files")
    total = 0
    for path in paths:
        if path.is_symlink():
            raise ValueError(f"local source symlink rejected: {path}")
        if path.exists() and not (path.is_file() or path.is_dir()):
            raise ValueError(f"unsupported local source entry: {path}")
        if path.is_file():
            total += path.stat().st_size
            if path.suffix.lower() in REJECTED_EXTENSIONS or path.stat().st_mode & 0o111:
                raise ValueError(f"local source executable rejected: {path}")
    if total > config.max_expanded_bytes:
        raise ValueError("local source size limit exceeded")
    if not any(path.suffix.lower() in AUDIO_EXTENSIONS for path in files):
        raise ValueError("local source contains no supported audio files")
    destination.mkdir(parents=True)
    if source.is_file():
        shutil.copy2(source, destination / source.name)
    else:
        shutil.copytree(source, destination, dirs_exist_ok=True)
    for path in [destination, *destination.rglob("*")]:
        path.chmod(0o700 if path.is_dir() else 0o600)


def audio_files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS]


def review_audio(config: Config, job: dict[str, object]) -> Path:
    if job["status"] not in {"rejected", "needs_review"} or int(job["attempts"]) < 1:
        raise ValueError("job is not available for review")
    files = audio_files(review_root(config, job))
    if len(files) != 1:
        raise ValueError("manual review requires exactly one audio file")
    return files[0]


def review_audio_files(config: Config, job: dict[str, object]) -> list[Path]:
    if job["status"] not in {"rejected", "needs_review"} or int(job["attempts"]) < 1:
        raise ValueError("job is not available for review")
    files = audio_files(review_root(config, job))
    if not files:
        raise ValueError("job has no audio available for review")
    return sorted(files)


def review_root(config: Config, job: dict[str, object]) -> Path:
    retained = config.rejected_dir / f"{job['id']}-{job['attempts']}"
    snapshot = retained / "snapshot"
    return snapshot if snapshot.is_dir() else retained / "downloads"


def existing_duplicates(config: Config, root: Path) -> list[dict[str, object]]:
    result = subprocess.run(
        [sys.executable, "-m", "accession.beets_bridge", "duplicates", str(root)],
        capture_output=True,
        text=True,
        env=tool_environment(config),
        timeout=120,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Beets duplicate lookup failed")
    try:
        values = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError("Beets duplicate lookup returned invalid output") from error
    if not isinstance(values, list) or any(not isinstance(value, dict) for value in values):
        raise RuntimeError("Beets duplicate lookup returned invalid records")
    return values


def validate_media(config: Config, root: Path) -> None:
    found = audio_files(root)
    if not found:
        raise RejectedError("no supported audio files found")
    resolved_root = root.resolve()
    file_count = 0
    total_size = 0
    for path in root.rglob("*"):
        resolved = path.resolve()
        if resolved_root not in (resolved, *resolved.parents):
            raise RejectedError(f"path escapes staging directory: {path}")
        if path.is_symlink():
            raise RejectedError(f"symlink rejected: {path}")
        if not path.is_file():
            continue
        file_count += 1
        total_size += path.stat().st_size
        if file_count > config.max_archive_files:
            raise RejectedError("staged input contains too many files")
        if total_size > config.max_expanded_bytes:
            raise RejectedError("staged input exceeds size limit")
        mode = path.stat().st_mode
        if path.suffix.lower() in REJECTED_EXTENSIONS or mode & 0o111:
            raise RejectedError(f"executable rejected: {path}")
    for path in found:
        result = subprocess.run(
            [config.ffprobe_bin, "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        try:
            streams = json.loads(result.stdout).get("streams", []) if result.returncode == 0 else []
        except json.JSONDecodeError:
            streams = []
        if not any(stream.get("codec_type") == "audio" for stream in streams):
            raise RejectedError(f"invalid audio file: {path.relative_to(root)}")


def split_tool_lines(buffer: bytes, final: bool = False) -> tuple[list[bytes], bytes]:
    lines: list[bytes] = []
    while True:
        positions = [position for separator in (b"\n", b"\r") if (position := buffer.find(separator)) >= 0]
        if not positions:
            break
        position = min(positions)
        lines.append(buffer[:position])
        consumed = 2 if buffer[position : position + 2] == b"\r\n" else 1
        buffer = buffer[position + consumed :]
    if final and buffer:
        lines.append(buffer)
        buffer = b""
    return lines, buffer


class Worker:
    def __init__(self, config: Config, store: Store, registry: ProviderRegistry | None = None):
        self.config = config
        self.store = store
        self.registry = registry or load_registry()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self.active_job: str | None = None
        self.active_process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        for job in self.store.running():
            try:
                self._rollback_beets(str(job["id"]), int(job["attempts"]))
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                self.store.set_status(str(job["id"]), "failed", f"Recovery rollback failed: {error}", "rollback_failed")
                logger.exception(
                    "Interrupted import rollback failed",
                    extra={"event": "rollback_failed", "job_id": job["id"], "attempt": job["attempts"]},
                )
        self.store.interrupt_running()
        self.thread = threading.Thread(target=self.run, name="media-worker", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        with self.lock:
            process = self.active_process
        if process and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
        if self.thread:
            self.thread.join(timeout=5)

    def cancel(self, job_id: str) -> None:
        self.store.cancel(job_id)
        with self.lock:
            process = self.active_process if self.active_job == job_id else None
        if process and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)

    def run(self) -> None:
        while not self.stop_event.is_set():
            job = self.store.claim_next()
            if job is None:
                self.stop_event.wait(0.5)
                continue
            self.process(job)

    @staticmethod
    def _transcript_boundary(log: BinaryIO, stage: str, tool: str, state: str) -> None:
        marker = f"\n--- {now()} stage={stage} tool={tool} {state} ---\n".encode()
        log.write(marker)
        log.flush()

    @staticmethod
    def _log_tool_line(job_id: str, attempt: int, stage: str, tool: str, line_number: int, raw: bytes) -> None:
        message = raw.decode("utf-8", errors="replace")
        if not message:
            return
        chunks = [
            message[index : index + TOOL_LOG_CHUNK_CHARS] for index in range(0, len(message), TOOL_LOG_CHUNK_CHARS)
        ]
        for index, chunk in enumerate(chunks, start=1):
            event(
                logger,
                logging.INFO,
                "tool_output",
                chunk,
                job_id=job_id,
                attempt=attempt,
                stage=stage,
                tool=tool,
                line=line_number,
                chunk=index,
                chunks=len(chunks),
            )

    def run_tool(
        self,
        job_id: str,
        attempt: int,
        stage: str,
        tool: str,
        command: list[str],
        log_file: Path,
        extra_environment: dict[str, str] | None = None,
    ) -> None:
        environment = tool_environment(self.config)
        environment.update(extra_environment or {})
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("ab") as log:
            self._transcript_boundary(log, stage, tool, "started")
            event(
                logger,
                logging.INFO,
                "tool_started",
                "External tool started",
                job_id=job_id,
                attempt=attempt,
                stage=stage,
                tool=tool,
            )
            with self.lock:
                self.active_job = job_id
                self.active_process = None
            try:
                if self.store.get(job_id)["status"] == "cancelled":
                    raise ToolError("cancelled")
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env=environment,
                    start_new_session=True,
                    bufsize=0,
                )
            except OSError:
                with self.lock:
                    self.active_job = None
                    self.active_process = None
                logger.exception(
                    "External tool could not be started",
                    extra={
                        "event": "tool_failed",
                        "job_id": job_id,
                        "attempt": attempt,
                        "stage": stage,
                        "tool": tool,
                    },
                )
                raise
            except Exception:
                with self.lock:
                    self.active_job = None
                    self.active_process = None
                raise
            with self.lock:
                self.active_process = process
            if self.store.get(job_id)["status"] == "cancelled":
                os.killpg(process.pid, signal.SIGTERM)
            started = time.monotonic()
            timed_out = False
            buffer = b""
            line_number = 0
            selector = selectors.DefaultSelector()
            assert process.stdout is not None
            selector.register(process.stdout, selectors.EVENT_READ)
            pipe_open = True
            try:
                while process.poll() is None or pipe_open:
                    for key, _ in selector.select(timeout=0.2):
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            pipe_open = False
                            continue
                        log.write(chunk)
                        log.flush()
                        lines, buffer = split_tool_lines(buffer + chunk)
                        for line in lines:
                            line_number += 1
                            self._log_tool_line(job_id, attempt, stage, tool, line_number, line)

                    if (
                        not timed_out
                        and process.poll() is None
                        and time.monotonic() - started > self.config.timeout_seconds
                    ):
                        timed_out = True
                        os.killpg(process.pid, signal.SIGTERM)
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            os.killpg(process.pid, signal.SIGKILL)
                            process.wait()
            finally:
                selector.close()
                process.stdout.close()
                with self.lock:
                    self.active_job = None
                    self.active_process = None

            lines, _ = split_tool_lines(buffer, final=True)
            for line in lines:
                line_number += 1
                self._log_tool_line(job_id, attempt, stage, tool, line_number, line)

            duration_ms = round((time.monotonic() - started) * 1000)
            self._transcript_boundary(log, stage, tool, f"finished status={process.returncode}")
            if timed_out:
                event(
                    logger,
                    logging.ERROR,
                    "tool_timeout",
                    f"External tool timed out after {self.config.timeout_seconds} seconds",
                    job_id=job_id,
                    attempt=attempt,
                    stage=stage,
                    tool=tool,
                    duration_ms=duration_ms,
                    exit_code=process.returncode,
                )
                raise ToolError(f"command timed out after {self.config.timeout_seconds} seconds")

            level = logging.ERROR if process.returncode else logging.INFO
            event(
                logger,
                level,
                "tool_finished",
                "External tool finished",
                job_id=job_id,
                attempt=attempt,
                stage=stage,
                tool=tool,
                duration_ms=duration_ms,
                exit_code=process.returncode,
            )
            if process.returncode:
                raise ToolError(f"command exited with status {process.returncode}", process.returncode)

    def _check_cancelled(self, job_id: str) -> None:
        if self.store.get(job_id)["status"] == "cancelled":
            raise ToolError("cancelled")

    def _run_beets(
        self,
        job_id: str,
        attempt: int,
        stage: str,
        command: list[str],
        log_file: Path,
        extra_environment: dict[str, str] | None = None,
    ) -> None:
        manifest = self.config.output_events_dir / f"{job_id}-{attempt}.jsonl"
        try:
            self.run_tool(
                job_id,
                attempt,
                stage,
                "beets",
                command,
                log_file,
                {"ACCESSION_OUTPUT_MANIFEST": str(manifest), **(extra_environment or {})},
            )
        finally:
            self.store.record_outputs(job_id, manifest)

    def _rollback_beets(self, job_id: str, attempt: int) -> None:
        manifest = self.config.output_events_dir / f"{job_id}-{attempt}.jsonl"
        if not manifest.is_file():
            return
        try:
            item_ids = [int(json.loads(line)["beets_item_id"]) for line in manifest.read_text().splitlines()]
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError("Invalid Beets rollback manifest") from error
        self.store.ensure_purgeable(job_id, item_ids=item_ids)
        result = subprocess.run(
            [sys.executable, "-m", "accession.beets_bridge", "rollback", str(manifest)],
            capture_output=True,
            text=True,
            env=tool_environment(self.config),
            timeout=120,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Beets rollback failed")
        try:
            rollback = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError("Beets rollback returned invalid output") from error
        if (
            not isinstance(rollback, dict)
            or any(not isinstance(rollback.get(key), list) for key in ("removed", "absent", "conflicts"))
            or any(not isinstance(item_id, int) for key in ("removed", "absent") for item_id in rollback[key])
            or any(not isinstance(conflict, dict) for conflict in rollback["conflicts"])
        ):
            raise RuntimeError("Beets rollback returned invalid records")
        if rollback["conflicts"]:
            conflict = rollback["conflicts"][0]
            raise RuntimeError(
                f"Beets item {conflict.get('beets_item_id')} moved from "
                f"{conflict.get('expected')} to {conflict.get('actual')}"
            )
        item_ids = rollback["removed"] + rollback["absent"]
        self.store.forget_outputs(job_id, item_ids)
        if item_ids:
            self.store.add_event(
                job_id,
                "attempt_rolled_back",
                attempt=attempt,
                details={"beets_item_ids": item_ids},
            )

    def purge(self, job_id: str) -> None:
        self.store.ensure_purgeable(job_id)
        job = self.store.get(job_id)
        if job["status"] not in TERMINAL_STATUSES:
            raise ValueError("only stopped jobs can be purged")
        for attempt in range(1, int(job["attempts"]) + 1):
            self._rollback_beets(job_id, attempt)
        self.store.purge(job_id)

    def process(self, job: dict[str, object]) -> None:
        job_id = str(job["id"])
        attempt = int(job["attempts"])
        staging = self.config.staging_dir / f"{job_id}-{attempt}"
        rejected = self.config.rejected_dir / f"{job_id}-{attempt}"
        downloads = staging / "downloads"
        log_file = self.config.logs_dir / f"{job_id}-{attempt}.log"
        recording_id = job.get("recording_id")
        release_id = job.get("release_id")
        review_action = job.get("review_action")
        manual = bool(job.get("manual"))
        reuse_rejected = bool(recording_id or release_id or review_action)
        reused_count = 0
        if reuse_rejected:
            previous = self.config.rejected_dir / f"{job_id}-{attempt - 1}"
            if not previous.is_dir():
                self.store.set_status(job_id, "failed", "Rejected media is missing")
                return
            shutil.move(str(previous), staging)
            snapshot = staging / "snapshot"
            if snapshot.is_dir():
                shutil.rmtree(downloads, ignore_errors=True)
                shutil.copytree(snapshot, downloads)
        else:
            staging.mkdir(parents=True, exist_ok=False)
            downloads.mkdir()
        event(
            logger,
            logging.INFO,
            "job_started",
            "Job started",
            job_id=job_id,
            attempt=attempt,
            source=job["kind"],
        )
        try:
            kind = str(job["kind"])
            provider = self.registry.get(kind)
            plan = job_plan(self.config, job, self.registry)
            if recording_id:
                files = audio_files(downloads)
                if len(files) != 1:
                    raise NeedsReviewError("Selected import requires exactly one audio file")
                self.store.set_status(job_id, "running", "Applying selected MusicBrainz match")
                try:
                    self.run_tool(
                        job_id,
                        attempt,
                        "selected_match",
                        "beets",
                        [
                            sys.executable,
                            "-m",
                            "accession.beets_bridge",
                            "apply",
                            str(files[0]),
                            str(recording_id),
                        ],
                        log_file,
                    )
                except ToolError as error:
                    if error.exit_code == 4:
                        raise NeedsReviewError("Selected MusicBrainz recording was not found") from error
                    raise
                event(
                    logger,
                    logging.INFO,
                    "selected_match_applied",
                    "Selected match metadata applied",
                    job_id=job_id,
                    attempt=attempt,
                    source=kind,
                    recording_id=recording_id,
                )
            elif not reuse_rejected:
                if provider is None:
                    raise RuntimeError(f"source provider is not installed: {kind}")
                self.store.set_status(job_id, "running", f"Preparing source: {provider.label}")
                event(
                    logger,
                    logging.INFO,
                    "job_stage",
                    f"Preparing source: {provider.label}",
                    job_id=job_id,
                    attempt=attempt,
                    source=kind,
                    stage="stage",
                )
                context = StageContext(
                    config=self.config,
                    job_id=job_id,
                    attempt=attempt,
                    source=kind,
                    output_dir=downloads,
                    log_file=log_file,
                    _run_tool=self.run_tool,
                )
                staged_plan = provider.stage(context, str(job["input"]))
                if staged_plan is not None:
                    if not isinstance(staged_plan, SourcePlan):
                        raise RuntimeError(f"source provider {kind} returned an invalid source plan")
                    plan = staged_plan
                else:
                    plan = provider.default_plan(self.config)
                self.store.set_source_plan(job_id, plan.to_dict())
            self._check_cancelled(job_id)

            self.store.set_status(job_id, "running", "Validating audio")
            event(
                logger,
                logging.INFO,
                "job_stage",
                "Validating audio",
                job_id=job_id,
                attempt=attempt,
                source=kind,
                stage="validate",
            )
            validate_media(self.config, downloads)
            self._check_cancelled(job_id)
            snapshot = staging / "snapshot"
            if not snapshot.exists():
                shutil.copytree(downloads, snapshot)
            if manual and not (review_action or recording_id or release_id):
                raise NeedsReviewError("Review metadata before import")
            self.store.set_status(job_id, "running", "Importing with Beets")
            files = audio_files(downloads)
            if plan.album_grouping == "all":
                album_import = len(files) > 1
            elif plan.album_grouping == "same_directory":
                album_import = len(files) > 1 and len({path.parent for path in files}) == 1
            else:
                album_import = False
            if release_id:
                share_first_cover(sorted(audio_files(downloads)))
                command = [
                    self.config.beet_bin,
                    "-vv",
                    "-c",
                    str(BEETS_ALBUM_CONFIG),
                    "import",
                    "-q",
                    "--flat",
                    "--search-id",
                    str(release_id),
                    str(downloads),
                ]
                stage = "beets_selected_release"
            elif review_action == "review_import":
                try:
                    payload = json.loads(str(job.get("review_payload") or ""))
                    if not isinstance(payload, dict):
                        raise ValueError
                    metadata = normalize_review(payload)
                    submitted = {str(track["path"]) for track in metadata["tracks"]}  # type: ignore[index]
                    retained = {str(path.relative_to(downloads)) for path in audio_files(downloads)}
                    if submitted != retained:
                        raise ValueError
                except (json.JSONDecodeError, TypeError, ValueError) as error:
                    raise RejectedError("reviewed metadata is invalid") from error
                metadata_file = staging / "review-metadata.json"
                metadata_file.write_text(json.dumps(metadata, ensure_ascii=False))
                metadata_file.chmod(0o600)
                if metadata["mode"] == "album":
                    share_first_cover([downloads / str(track["path"]) for track in metadata["tracks"]])
                self.run_tool(
                    job_id,
                    attempt,
                    "apply_review_metadata",
                    "beets",
                    [
                        sys.executable,
                        "-m",
                        "accession.beets_bridge",
                        "apply-review",
                        str(downloads),
                        str(metadata_file),
                    ],
                    log_file,
                )
                command = [
                    self.config.beet_bin,
                    "-vv",
                    "-c",
                    str(BEETS_EMBEDDED_CONFIG),
                    "import",
                ]
                if metadata["mode"] == "tracks":
                    command.append("-s")
                else:
                    command.append("--flat")
                command += ["-A", "-q", str(downloads)]
                stage = "beets_review_import"
            elif album_import:
                command = [
                    self.config.beet_bin,
                    "-vv",
                    "-c",
                    str(BEETS_ALBUM_CONFIG),
                    "import",
                    "-q",
                    str(downloads),
                ]
                stage = "beets_album_match"
            elif recording_id:
                command = [self.config.beet_bin, "-vv", "import", "-A", "-q", str(downloads)]
                stage = "beets_selected_import"
            else:
                command = [self.config.beet_bin, "-vv", "import", "-q", str(downloads)]
                stage = "beets_match"
            if recording_id and album_import:
                command = [
                    self.config.beet_bin,
                    "-vv",
                    "-c",
                    str(BEETS_ALBUM_CONFIG),
                    "import",
                    "-A",
                    "-q",
                    str(downloads),
                ]
            selected_environment = (
                {"ACCESSION_SELECTED_RELEASE": str(release_id)} if release_id else None
            )
            if review_action:
                try:
                    duplicates = existing_duplicates(self.config, downloads)
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    logger.exception(
                        "Duplicate preflight failed",
                        extra={
                            "event": "duplicate_classification_failed",
                            "job_id": job_id,
                            "attempt": attempt,
                            "source": kind,
                        },
                    )
                else:
                    if duplicates:
                        reused_count = len(duplicates)
                        self.store.record_reused(job_id, duplicates)
                        duplicate_paths = {str(value["source_path"]) for value in duplicates}
                        for path in audio_files(downloads):
                            if str(path.relative_to(downloads)) in duplicate_paths:
                                path.unlink()
            if audio_files(downloads):
                self._run_beets(job_id, attempt, stage, command, log_file, selected_environment)
            self._check_cancelled(job_id)

            remaining = audio_files(downloads)
            if remaining and plan.embedded_metadata_fallback and not (review_action or recording_id or release_id):
                self.store.set_status(job_id, "running", "Importing with embedded source metadata")
                fallback_command = [self.config.beet_bin, "-vv"]
                if album_import:
                    fallback_command += ["-c", str(BEETS_ALBUM_CONFIG)]
                fallback_command += ["import", "-A", "-q", str(downloads)]
                self._run_beets(
                    job_id,
                    attempt,
                    "beets_metadata_fallback",
                    fallback_command,
                    log_file,
                )
                remaining = audio_files(downloads)
                self._check_cancelled(job_id)
            if remaining:
                try:
                    duplicates = existing_duplicates(self.config, downloads)
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    logger.exception(
                        "Duplicate classification failed",
                        extra={
                            "event": "duplicate_classification_failed",
                            "job_id": job_id,
                            "attempt": attempt,
                            "source": kind,
                        },
                    )
                else:
                    if duplicates:
                        reused_count = len(duplicates)
                        self.store.record_reused(job_id, duplicates)
                        duplicate_paths = {str(value["source_path"]) for value in duplicates}
                        for path in remaining:
                            if str(path.relative_to(downloads)) in duplicate_paths:
                                path.unlink()
                        remaining = audio_files(downloads)
            if remaining:
                if len(remaining) > 1:
                    raise NeedsReviewError(f"Beets left {len(remaining)} track(s); review the album")
                if len(remaining) == 1:
                    raise NeedsReviewError("Beets needs a manual match for 1 file")

            if reused_count:
                message = f"Imported with {reused_count} existing track(s) reused"
            elif review_action == "review_import":
                message = "Imported with manual metadata"
            else:
                message = "Imported into library"
            if not self.store.complete(job_id, message):
                raise ToolError("cancelled")
            try:
                shutil.rmtree(staging)
                source = Path(str(job["input"])).resolve()
                try:
                    source.relative_to(self.config.uploads_dir.resolve())
                except ValueError:
                    pass
                else:
                    if source.is_dir():
                        shutil.rmtree(source)
                    else:
                        source.unlink(missing_ok=True)
            except OSError:
                logger.exception(
                    "Completed job cleanup failed",
                    extra={"event": "job_cleanup_failed", "job_id": job_id, "attempt": attempt, "source": kind},
                )
            event(
                logger,
                logging.INFO,
                "job_completed",
                "Job imported into library",
                job_id=job_id,
                attempt=attempt,
                source=kind,
            )
        except NeedsReviewError as error:
            try:
                self._rollback_beets(job_id, attempt)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as rollback_error:
                self._preserve(staging, rejected)
                self.store.set_status(
                    job_id, "failed", f"Import rollback failed: {rollback_error}", "rollback_failed"
                )
                logger.exception(
                    "Review import rollback failed",
                    extra={"event": "rollback_failed", "job_id": job_id, "attempt": attempt, "source": job["kind"]},
                )
                return
            if (staging / "snapshot").is_dir():
                shutil.rmtree(downloads, ignore_errors=True)
            self._preserve(staging, rejected)
            if self.store.get(job_id)["status"] != "cancelled":
                self.store.set_status(job_id, "needs_review", str(error), "no_match")
                event(
                    logger,
                    logging.WARNING,
                    "job_needs_review",
                    str(error),
                    job_id=job_id,
                    attempt=attempt,
                    source=job["kind"],
                )
        except RejectedError as error:
            try:
                self._rollback_beets(job_id, attempt)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as rollback_error:
                self._preserve(staging, rejected)
                self.store.set_status(
                    job_id, "failed", f"Import rollback failed: {rollback_error}", "rollback_failed"
                )
                logger.exception(
                    "Rejected import rollback failed",
                    extra={"event": "rollback_failed", "job_id": job_id, "attempt": attempt, "source": job["kind"]},
                )
                return
            if (staging / "snapshot").is_dir():
                shutil.rmtree(downloads, ignore_errors=True)
            self._preserve(staging, rejected)
            if self.store.get(job_id)["status"] != "cancelled":
                self.store.set_status(job_id, "rejected", str(error), "rejected_input")
                event(
                    logger,
                    logging.WARNING,
                    "job_rejected",
                    str(error),
                    job_id=job_id,
                    attempt=attempt,
                    source=job["kind"],
                )
        except Exception as error:
            try:
                self._rollback_beets(job_id, attempt)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                logger.exception(
                    "Failed import rollback failed",
                    extra={"event": "rollback_failed", "job_id": job_id, "attempt": attempt, "source": job["kind"]},
                )
            self._preserve(staging, rejected)
            if self.store.get(job_id)["status"] != "cancelled":
                self.store.set_status(job_id, "failed", str(error), "worker_failed")
                logger.exception(
                    "Job failed",
                    extra={
                        "event": "job_failed",
                        "job_id": job_id,
                        "attempt": attempt,
                        "source": job["kind"],
                    },
                )
        finally:
            self.config.prune_logs()

    @staticmethod
    def _preserve(staging: Path, rejected: Path) -> None:
        if staging.exists():
            rejected.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staging), rejected)
