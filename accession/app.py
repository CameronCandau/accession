from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .auth import configure_auth
from .core import (
    MAX_COVER_BYTES,
    Worker,
    install_cover,
    review_audio,
    review_audio_files,
    review_root,
    tool_environment,
)
from .library import cover_for
from .log import configure_logging, event
from .plugins import ProviderRegistry, job_plan, load_registry
from .state import Config, Store, normalize_year

ROOT = Path(__file__).parent
templates = Jinja2Templates(directory=ROOT / "templates")
LOG_TAIL_BYTES = 64 * 1024


def read_log_tail(path: Path) -> str:
    with path.open("rb") as source:
        source.seek(0, os.SEEK_END)
        size = source.tell()
        source.seek(max(0, size - LOG_TAIL_BYTES))
        content = source.read()
    if size > LOG_TAIL_BYTES:
        _, separator, tail = content.partition(b"\n")
        content = b"[earlier output omitted]\n" + (tail if separator else content)
    return content.decode(errors="replace")


def parse_candidate_results(output: str) -> dict[str, object]:
    return parse_results(output, "recording_id")


def parse_results(output: str, identifier: str) -> dict[str, object]:
    try:
        result = json.loads(output)
    except json.JSONDecodeError as error:
        raise RuntimeError("Beets candidate search returned invalid output") from error
    if not isinstance(result, dict) or not isinstance(result.get("source"), dict):
        raise RuntimeError("Beets candidate search returned an invalid source")
    candidates = result.get("candidates")
    if not isinstance(candidates, list) or any(
        not isinstance(candidate, dict) or not candidate.get(identifier) for candidate in candidates
    ):
        raise RuntimeError("Beets candidate search returned invalid candidates")
    return result


def load_candidates(config: Config, path: Path, artist: str | None, title: str | None) -> dict[str, object]:
    command = [sys.executable, "-m", "accession.beets_bridge", "candidates", str(path)]
    if artist:
        command += ["--artist", artist]
    if title:
        command += ["--title", title]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=min(config.timeout_seconds, 60),
        env=tool_environment(config),
        check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Beets candidate search failed")
    return parse_candidate_results(result.stdout)


def load_album_candidates(
    config: Config, paths: list[Path], artist: str | None, album: str | None
) -> dict[str, object]:
    command = [
        sys.executable,
        "-m",
        "accession.beets_bridge",
        "album-candidates",
        os.path.commonpath(paths),
    ]
    if artist:
        command += ["--artist", artist]
    if album:
        command += ["--album", album]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=min(config.timeout_seconds, 60),
        env=tool_environment(config),
        check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Beets album candidate search failed")
    return parse_results(result.stdout, "release_id")


def load_embedded_metadata(config: Config, path: Path) -> dict[str, object]:
    result = subprocess.run(
        [sys.executable, "-m", "accession.beets_bridge", "metadata", str(path)],
        capture_output=True,
        text=True,
        timeout=min(config.timeout_seconds, 60),
        env=tool_environment(config),
        check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Beets metadata read failed")
    try:
        metadata = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError("Beets metadata read returned invalid output") from error
    if not isinstance(metadata, dict):
        raise RuntimeError("Beets metadata read returned invalid metadata")
    return metadata


def load_embedded_metadata_list(config: Config, root: Path) -> list[dict[str, object]]:
    result = subprocess.run(
        [sys.executable, "-m", "accession.beets_bridge", "metadata-list", str(root)],
        capture_output=True,
        text=True,
        timeout=min(config.timeout_seconds, 60),
        env=tool_environment(config),
        check=False,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Beets metadata read failed")
    try:
        metadata = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError("Beets metadata read returned invalid output") from error
    if not isinstance(metadata, list) or any(not isinstance(track, dict) for track in metadata):
        raise RuntimeError("Beets metadata read returned invalid metadata")
    return metadata


def recording_uuid(value: str) -> str:
    return str(UUID(value.strip().rstrip("/").rsplit("/", 1)[-1]))


def create_app(config: Config | None = None, registry: ProviderRegistry | None = None) -> FastAPI:
    configure_logging()
    config = config or Config()
    registry = registry or load_registry()
    store = Store(config)
    store.initialize()
    registry.initialize(config)
    worker = Worker(config, store, registry)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        config.validate()
        registry.validate(config)
        worker.start()
        event(logging.getLogger("accession"), logging.INFO, "service_started", "Service started")
        try:
            yield
        finally:
            event(logging.getLogger("accession"), logging.INFO, "service_stopping", "Service stopping")
            worker.stop()

    app = FastAPI(title="accession", version="0.1.1", lifespan=lifespan)
    configure_auth(app, config, store)
    app.state.config = config
    app.state.store = store
    app.state.worker = worker
    app.state.registry = registry
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    def jobs_for_view(request: Request) -> list[dict[str, object]]:
        jobs = store.list(user_id=request.state.user_id)
        outputs_by_job = store.outputs_by_job([str(job["id"]) for job in jobs if job["output_count"]])
        for job in jobs:
            job["source_label"] = registry.source_label(str(job["kind"]))
            outputs = outputs_by_job.get(str(job["id"]), [])
            if outputs:
                artists = list(
                    dict.fromkeys(
                        str(output["albumartist"] or output["artist"] or "Unknown artist")
                        for output in outputs
                    )
                )
                albums = list(dict.fromkeys(str(output["album"]) for output in outputs if output["album"]))
                if len(outputs) == 1:
                    title = outputs[0]["title"] or Path(str(outputs[0]["path"])).stem
                    job["item_summary"] = f"{artists[0]} — {title}"
                    job["item_detail"] = albums[0] if albums else "1 track"
                elif len(albums) == 1:
                    artist = artists[0] if len(artists) == 1 else "Various artists"
                    job["item_summary"] = f"{artist} — {albums[0]}"
                    job["item_detail"] = f"{len(outputs)} tracks"
                else:
                    job["item_summary"] = artists[0] if len(artists) == 1 else "Various artists"
                    job["item_detail"] = f"{len(outputs)} tracks"
                    if albums:
                        job["item_detail"] += f" across {len(albums)} albums"
            try:
                review_audio_files(config, job)
                job["reviewable"] = True
            except ValueError:
                job["reviewable"] = False
        return jobs

    def with_covers(entries: list[dict[str, object]]) -> list[dict[str, object]]:
        paths: dict[str, list[Path]] = {}
        for track in store.library_paths([str(entry["id"]) for entry in entries]):
            paths.setdefault(track["entry_id"], []).append(Path(track["path"]))
        return [
            {**entry, "has_cover": cover_for(paths.get(entry["id"], []), config.library_dir) is not None,
             "missing_tracks": sum(
                 not path.resolve().is_relative_to(config.library_dir.resolve()) or not path.is_file()
                 for path in paths.get(entry["id"], [])
             )}
            for entry in entries
        ]

    @app.get("/health")
    def health() -> dict[str, object]:
        return {"ok": True, "auth": registry.auth_statuses(config)}

    @app.get("/health/ready")
    def ready() -> JSONResponse:
        try:
            config.validate()
            registry.validate(config)
            with store.connect() as connection:
                connection.execute("SELECT 1").fetchone()
            if worker.thread is None or not worker.thread.is_alive():
                raise RuntimeError("worker is not running")
        except (OSError, RuntimeError, sqlite3.Error) as error:
            return JSONResponse({"ok": False, "error": str(error)}, status_code=503)
        return JSONResponse({"ok": True})

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "jobs": jobs_for_view(request),
                "can_purge": not bool(config.oidc_issuer),
                "auth": registry.auth_statuses(config),
                "url_providers": [
                    {"id": provider.id, "label": provider.label} for provider in registry.url_providers()
                ],
            },
        )

    @app.get("/jobs-fragment", response_class=HTMLResponse)
    def jobs_fragment(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "jobs.html",
            {"jobs": jobs_for_view(request), "can_purge": not bool(config.oidc_issuer)},
        )

    @app.get("/jobs/{job_id}/review", response_class=HTMLResponse)
    def review_job(
        request: Request,
        job_id: str,
        artist: str | None = None,
        title: str | None = None,
        album: str | None = None,
    ) -> HTMLResponse:
        try:
            job = store.get(job_id)
            paths = review_audio_files(config, job)
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        source: dict[str, object] = {}
        candidates: list[dict[str, object]] = []
        metadata_error = None
        candidate_error = None
        manual_tracks: list[dict[str, object]] = []
        if len(paths) == 1:
            root = review_root(config, job)
            try:
                source = load_embedded_metadata(config, paths[0])
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                metadata_error = str(error)
            search_artist = artist if artist is not None else str(source.get("artist", ""))
            search_title = title if title is not None else str(source.get("title", ""))
            try:
                result = load_candidates(config, paths[0], search_artist, search_title)
                candidates = result["candidates"]  # type: ignore[assignment]
                if not source:
                    source = result["source"]  # type: ignore[assignment]
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                candidate_error = str(error)
            manual_tracks = [
                {
                    "path": str(paths[0].relative_to(root)),
                    "title": source.get("title") or paths[0].stem,
                    "artist": source.get("artist", ""),
                    "track": source.get("track") or 1,
                }
            ]
        else:
            root = review_root(config, job)
            try:
                manual_tracks = load_embedded_metadata_list(config, root)
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                metadata_error = str(error)
                manual_tracks = [
                    {"path": str(path.relative_to(root)), "title": path.stem, "artist": "", "track": index}
                    for index, path in enumerate(paths, 1)
                ]
            for field in ("artist", "album", "albumartist", "year", "genre"):
                values = {str(track.get(field, "")) for track in manual_tracks if track.get(field, "") != ""}
                if len(values) == 1 and all(track.get(field, "") != "" for track in manual_tracks):
                    source[field] = values.pop()
            search_artist = artist if artist is not None else str(source.get("artist", ""))
            search_title = ""
            try:
                result = load_album_candidates(config, paths, search_artist, album or str(source.get("album", "")))
                candidates = result["candidates"]  # type: ignore[assignment]
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                candidate_error = str(error)
        if not candidate_error:
            event(
                logging.getLogger("accession"),
                logging.INFO,
                "review_candidates",
                "Loaded Beets candidates",
                job_id=job_id,
                attempt=job["attempts"],
                source=job["kind"],
                count=len(candidates),
            )
        manual_metadata = dict(source)
        for field, value in (("artist", artist), ("title", title), ("album", album)):
            if value is not None:
                manual_metadata[field] = value
        if "year" in manual_metadata:
            manual_metadata["year"] = normalize_year(manual_metadata["year"])
        cover = cover_for(paths, config.data_dir)
        plan = job_plan(config, job, registry)
        return templates.TemplateResponse(
            request,
            "review.html",
            {
                "job": job,
                "default_review_mode": plan.default_review_mode,
                "artist": search_artist,
                "title": search_title,
                "album": album if album is not None else source.get("album", ""),
                "candidates": candidates,
                "album_review": len(paths) > 1,
                "manual_metadata": manual_metadata,
                "manual_tracks": manual_tracks,
                "cover_name": cover.name if cover else None,
                "metadata_error": metadata_error,
                "candidate_error": candidate_error,
            },
        )

    @app.get("/jobs/{job_id}/media")
    def review_media(job_id: str) -> FileResponse:
        try:
            path = review_audio(config, store.get(job_id))
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        media_type = {
            ".aac": "audio/aac",
            ".flac": "audio/flac",
            ".m4a": "audio/mp4",
            ".mp3": "audio/mpeg",
            ".ogg": "audio/ogg",
            ".opus": "audio/ogg",
            ".wav": "audio/wav",
        }.get(path.suffix.lower(), "application/octet-stream")
        return FileResponse(path, media_type=media_type)

    @app.get("/jobs/{job_id}/cover")
    def review_cover(job_id: str) -> FileResponse:
        try:
            path = cover_for(review_audio_files(config, store.get(job_id)), config.data_dir)
            if path is None:
                raise HTTPException(404, "cover not found")
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return FileResponse(path)

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_details(request: Request, job_id: str) -> HTMLResponse:
        try:
            job = store.get(job_id)
            outputs = store.outputs(job_id)
            diagnosis = store.diagnosis(job_id)
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        attempts = []
        for attempt in range(1, int(job["attempts"]) + 1):
            path = config.logs_dir / f"{job_id}-{attempt}.log"
            attempts.append({"number": attempt, "log": read_log_tail(path) if path.is_file() else ""})
        try:
            retained = [str(path.relative_to(config.data_dir)) for path in review_audio_files(config, job)]
        except ValueError:
            retained = []
        return templates.TemplateResponse(
            request,
            "details.html",
            {
                "job": job,
                "attempts": attempts,
                "entries": (
                    with_covers(store.entries_for_job(job_id, request.state.user_id))
                    if request.state.user_id else []
                ),
                "outputs": outputs,
                "retained": retained,
                "cover_name": cover_for([config.data_dir / path for path in retained], config.data_dir),
                "events": diagnosis["events"],
                "warnings": diagnosis["warnings"],
            },
        )

    @app.get("/api/jobs")
    def list_jobs(request: Request, limit: int = 50) -> dict[str, object]:
        return {"jobs": store.list(limit, user_id=request.state.user_id)}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, object]:
        try:
            job = store.get(job_id)
            job["outputs"] = store.outputs(job_id)
            return job
        except KeyError as error:
            raise HTTPException(404, "job not found") from error

    @app.get("/api/jobs/{job_id}/diagnosis")
    def diagnose_job(job_id: str) -> dict[str, object]:
        try:
            return store.diagnosis(job_id)
        except KeyError as error:
            raise HTTPException(404, "job not found") from error

    @app.post("/api/jobs/url")
    def submit_url(
        request: Request, url: str = Form(...), review: bool = Form(False), manual: bool = Form(False)
    ) -> RedirectResponse:
        try:
            kind = registry.classify_url(url)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        store.create(kind, url.strip(), manual=review or manual, user_id=request.state.user_id)
        return RedirectResponse("/", status_code=303)

    @app.post("/api/jobs/archive")
    async def submit_archive(request: Request, archive: UploadFile, review: bool = Form(False)) -> RedirectResponse:
        filename = Path(archive.filename or "").name
        if Path(filename).suffix.lower() != ".zip":
            raise HTTPException(400, "a ZIP archive is required")
        job_id = uuid4().hex
        destination = config.uploads_dir / f"{job_id}.zip"
        written = 0
        try:
            with destination.open("wb") as output:
                while chunk := await archive.read(1024 * 1024):
                    written += len(chunk)
                    if written > config.max_archive_bytes:
                        raise HTTPException(413, "archive exceeds maximum upload size")
                    output.write(chunk)
            store.create(
                "archive", str(destination), job_id=job_id, source_name=filename, manual=review,
                user_id=request.state.user_id,
            )
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return RedirectResponse("/", status_code=303)

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel(job_id: str) -> RedirectResponse:
        try:
            worker.cancel(job_id)
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return RedirectResponse("/", status_code=303)

    @app.post("/api/jobs/{job_id}/retry")
    def retry(job_id: str) -> RedirectResponse:
        try:
            store.retry(job_id)
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return RedirectResponse("/", status_code=303)

    @app.post("/api/jobs/{job_id}/restart")
    def restart(job_id: str) -> RedirectResponse:
        try:
            store.restart(job_id)
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return RedirectResponse("/", status_code=303)

    @app.post("/api/jobs/{job_id}/purge")
    def purge(job_id: str) -> RedirectResponse:
        if config.oidc_issuer:
            raise HTTPException(403, "media deletion is an operator action; remove collection membership instead")
        try:
            worker.purge(job_id)
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
            raise HTTPException(409, str(error)) from error
        return RedirectResponse("/", status_code=303)

    @app.post("/api/jobs/{job_id}/match")
    def select_match(job_id: str, recording_id: str = Form(...)) -> RedirectResponse:
        try:
            job = store.get(job_id)
            review_audio(config, job)
            store.select_match(job_id, recording_uuid(recording_id))
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except (ValueError, AttributeError) as error:
            raise HTTPException(409, str(error)) from error
        return RedirectResponse("/", status_code=303)

    @app.post("/api/jobs/{job_id}/release")
    def select_release(job_id: str, release_id: str = Form(...)) -> RedirectResponse:
        try:
            job = store.get(job_id)
            if len(review_audio_files(config, job)) < 2:
                raise ValueError("release review requires multiple audio files")
            store.select_release(job_id, recording_uuid(release_id))
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except (ValueError, AttributeError) as error:
            raise HTTPException(409, str(error)) from error
        return RedirectResponse("/", status_code=303)

    @app.post("/api/jobs/{job_id}/review")
    async def import_review(job_id: str, request: Request) -> RedirectResponse:
        try:
            job = store.get(job_id)
            paths = review_audio_files(config, job)
            root = review_root(config, job)
            form = await request.form(max_fields=max(1000, config.max_archive_files * 4 + 20))
            submitted_paths = [str(value) for value in form.getlist("track_path")]
            titles = [str(value) for value in form.getlist("track_title")]
            artists = [str(value) for value in form.getlist("track_artist")]
            expected_paths = [str(path.relative_to(root)) for path in paths]
            if (
                len(set(submitted_paths)) != len(submitted_paths)
                or set(submitted_paths) != set(expected_paths)
                or not len(titles) == len(artists) == len(expected_paths)
            ):
                raise ValueError("submitted tracks do not match retained audio")
            metadata = {
                "mode": str(form.get("mode", "")),
                "shared": {
                    field: str(form.get(field, ""))
                    for field in ("artist", "album", "albumartist", "year", "genre")
                },
                "tracks": [
                    {"path": path, "title": title, "artist": artist, "track": str(number)}
                    for number, (path, title, artist) in enumerate(zip(submitted_paths, titles, artists), 1)
                ],
            }
            cover = form.get("cover")
            if cover and getattr(cover, "filename", ""):
                suffix = Path(str(cover.filename)).suffix.lower()
                if suffix not in {".jpg", ".jpeg", ".png"}:
                    raise ValueError("cover must be a JPEG or PNG")
                suffix = ".jpg" if suffix == ".jpeg" else suffix
                temporary = paths[0].with_name(f".cover-upload{suffix}")
                written = 0
                try:
                    with temporary.open("wb") as output:
                        while chunk := await cover.read(1024 * 1024):
                            written += len(chunk)
                            if written > MAX_COVER_BYTES:
                                raise ValueError("cover image exceeds 10 MiB")
                            output.write(chunk)
                    for path in paths:
                        install_cover(config, path, temporary)
                finally:
                    temporary.unlink(missing_ok=True)
            store.import_review(job_id, metadata)
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            raise HTTPException(409, str(error)) from error
        return RedirectResponse("/", status_code=303)

    def collection_user(request: Request) -> str:
        if request.state.user_id is None:
            raise HTTPException(403, "collections require OIDC sign-in")
        return request.state.user_id

    @app.get("/library", response_class=HTMLResponse)
    def library_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request, "collection.html",
            {"entries": with_covers(store.catalog(collection_user(request))), "shared": True}
        )

    @app.get("/library/{entry_id}", response_class=HTMLResponse)
    def library_entry(request: Request, entry_id: str) -> HTMLResponse:
        try:
            entry = store.library_entry(entry_id, collection_user(request))
        except KeyError as error:
            raise HTTPException(404, "library entry not found") from error
        return templates.TemplateResponse(request, "entry.html", {"entry": with_covers([entry])[0]})

    @app.get("/library/{entry_id}/cover")
    def library_cover(request: Request, entry_id: str) -> FileResponse:
        collection_user(request)
        cover = cover_for([Path(track["path"]) for track in store.library_paths([entry_id])], config.library_dir)
        if cover is None:
            raise HTTPException(404, "cover not found")
        return FileResponse(cover)

    @app.get("/api/library")
    def library(request: Request) -> dict[str, object]:
        return {"entries": store.catalog(collection_user(request))}

    @app.get("/collection", response_class=HTMLResponse)
    def collection_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request, "collection.html", {
                "entries": with_covers(store.collection(collection_user(request))),
                "removed_entry": request.session.pop("removed_entry", None),
            }
        )

    @app.get("/api/collection")
    def collection(request: Request) -> dict[str, object]:
        return {"entries": store.collection(collection_user(request))}

    @app.post("/api/collection/{entry_id}")
    def add_collection_entry(
        request: Request, entry_id: str, return_to: str = Form("/collection")
    ) -> RedirectResponse:
        if return_to not in {"/collection", "/library", f"/library/{entry_id}"}:
            raise HTTPException(400, "invalid collection return page")
        try:
            store.add_to_collection(collection_user(request), entry_id)
        except KeyError as error:
            raise HTTPException(404, "library entry not found") from error
        return RedirectResponse(return_to, status_code=303)

    @app.post("/api/collection/{entry_id}/remove")
    def remove_collection_entry(request: Request, entry_id: str) -> RedirectResponse:
        if store.remove_from_collection(collection_user(request), entry_id):
            request.session["removed_entry"] = entry_id
        return RedirectResponse("/collection", status_code=303)

    return app
