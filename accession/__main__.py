from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path
from uuid import uuid4

import uvicorn

from .core import Worker, install_cover, review_audio, review_root, stage_local_input
from .library import export_collections, reconcile_library
from .log import configure_logging
from .plugins import ProviderRegistry, load_registry
from .state import Config, Store, normalize_manual_metadata


def ingest(
    source: str,
    config: Config | None = None,
    metadata: dict[str, object] | None = None,
    cover: Path | None = None,
    registry: ProviderRegistry | None = None,
) -> dict[str, object]:
    config = config or Config()
    registry = registry or load_registry()
    store = Store(config)
    store.initialize()
    registry.initialize(config)
    config.validate()
    registry.validate(config)
    if metadata is not None:
        metadata = normalize_manual_metadata(metadata)
    if cover is not None and not cover.is_file():
        raise ValueError("cover must be an existing JPEG or PNG file")

    try:
        kind = registry.classify_url(source)
        job = store.create(kind, source.strip(), manual=metadata is not None)
    except ValueError:
        local = Path(source).expanduser()
        if not local.exists():
            raise ValueError("source must be a supported URL or an existing file or directory") from None
        job_id = uuid4().hex
        if local.is_file() and local.suffix.lower() == ".zip":
            destination = config.uploads_dir / f"{job_id}.zip"
            kind = "archive"
        else:
            destination = config.uploads_dir / job_id
            kind = "local"
        try:
            if kind == "archive":
                shutil.copy2(local, destination)
            else:
                stage_local_input(config, local, destination)
            job = store.create(
                kind,
                str(destination),
                job_id=job_id,
                source_name=str(local),
                manual=metadata is not None,
            )
        except Exception:
            if destination.is_dir():
                shutil.rmtree(destination)
            else:
                destination.unlink(missing_ok=True)
            raise

    claimed = store.claim_next(str(job["id"]))
    if claimed is None:
        raise RuntimeError("new job could not be claimed")
    Worker(config, store, registry).process(claimed)
    result = store.get(str(job["id"]))
    if metadata is not None and result["status"] == "needs_review":
        audio = review_audio(config, result)
        if cover is not None:
            install_cover(config, audio, cover)
        store.import_review(
            str(job["id"]),
            {
                "mode": "tracks",
                "shared": {
                    field: metadata.get(field, "")
                    for field in ("artist", "album", "albumartist", "year", "genre")
                },
                "tracks": [
                    {
                        "path": str(audio.relative_to(review_root(config, result))),
                        "artist": metadata.get("artist", ""),
                        "title": metadata.get("title", ""),
                        "track": metadata.get("track", "1"),
                    }
                ],
            },
        )
        claimed = store.claim_next(str(job["id"]))
        if claimed is None:
            raise RuntimeError("manual job could not be claimed")
        Worker(config, store, registry).process(claimed)
    result = store.get(str(job["id"]))
    result["outputs"] = store.outputs(str(job["id"]))
    return result


def serve() -> None:
    configure_logging()
    uvicorn.run(
        "accession.app:create_app",
        factory=True,
        host=os.getenv("ACCESSION_HOST", "0.0.0.0"),
        port=8080,
        workers=1,
        access_log=False,
        log_config=None,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="accession")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("serve", help="serve the trusted-network web UI")
    one_shot = commands.add_parser("ingest", help="ingest one URL, ZIP, audio file, or directory and exit")
    one_shot.add_argument("source")
    one_shot.add_argument("--artist")
    one_shot.add_argument("--title")
    one_shot.add_argument("--album")
    one_shot.add_argument("--album-artist", dest="albumartist")
    one_shot.add_argument("--year")
    one_shot.add_argument("--genre")
    one_shot.add_argument("--track")
    one_shot.add_argument("--cover", type=Path)
    commands.add_parser("reconcile-library", help="refresh known catalog paths and metadata from Beets")
    commands.add_parser("export-collections", help="refresh per-user symlink snapshots under data/collections")
    diagnosis = commands.add_parser("diagnose", help="show a structured diagnosis for a job")
    diagnosis.add_argument("job_id")
    args = parser.parse_args(argv)

    if args.command in {None, "serve"}:
        serve()
        return 0

    configure_logging(stream=sys.stderr)
    if args.command in {"reconcile-library", "export-collections"}:
        store = Store(Config())
        store.initialize()
        try:
            result = reconcile_library(store) if args.command == "reconcile-library" else export_collections(store)
            print(json.dumps(result, ensure_ascii=False))
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            print(json.dumps({"status": "failed", "message": str(error)}), file=sys.stderr)
            return 1
        return 0
    if args.command == "diagnose":
        config = Config()
        store = Store(config)
        store.initialize()
        try:
            print(json.dumps(store.diagnosis(args.job_id), ensure_ascii=False, default=str))
        except KeyError:
            print(json.dumps({"status": "failed", "message": "job not found"}), file=sys.stderr)
            return 1
        return 0
    try:
        values = {
            field: getattr(args, field)
            for field in ("artist", "title", "album", "albumartist", "year", "genre", "track")
        }
        metadata = values if any(value is not None for value in values.values()) or args.cover else None
        result = ingest(args.source, metadata=metadata, cover=args.cover)
    except (OSError, RuntimeError, ValueError) as error:
        print(json.dumps({"status": "failed", "message": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, default=str))
    if result["status"] == "complete":
        return 0
    if result["status"] in {"rejected", "needs_review"}:
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
