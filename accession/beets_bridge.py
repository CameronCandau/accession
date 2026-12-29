from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

AUDIO_EXTENSIONS = {".aac", ".alac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav"}


def natural_path_key(path: Path) -> list[tuple[int, int | str]]:
    return [
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"(\d+)", str(path))
    ]


def setup_beets():
    from beets import config, plugins

    config.read()
    plugins.load_plugins()


def proposal(path: Path, artist: str | None = None, title: str | None = None, recording_id: str | None = None):
    from beets.autotag import Source, tag_item
    from beets.library import Item

    item = Item.from_path(path)
    source = Source.from_item(item)
    result = tag_item(
        source,
        search_artist=artist,
        search_name=title,
        search_ids=[recording_id] if recording_id else None,
    )
    return source, result


def candidate_dict(match) -> dict[str, object]:
    recording_id = match.info.id
    return {
        "recording_id": recording_id,
        "artist": match.info.artist,
        "title": match.info.name,
        "album": getattr(match.info, "album", None),
        "year": getattr(match.info, "year", None),
        "similarity": round((1 - float(match.distance)) * 100, 1),
        "penalties": match.distance.generic_penalty_keys,
        "url": f"https://musicbrainz.org/recording/{recording_id}" if recording_id else None,
    }


def album_candidate_dict(match) -> dict[str, object]:
    release_id = match.info.id
    return {
        "release_id": release_id,
        "artist": match.info.artist,
        "album": match.info.name,
        "year": getattr(match.info, "year", None),
        "country": getattr(match.info, "country", None),
        "label": getattr(match.info, "label", None),
        "tracks": len(match.info.tracks),
        "matched_tracks": len(match.mapping),
        "similarity": round((1 - float(match.distance)) * 100, 1),
        "penalties": match.distance.generic_penalty_keys,
        "url": f"https://musicbrainz.org/release/{release_id}" if release_id else None,
    }


def candidates(path: Path, artist: str | None, title: str | None) -> int:
    source, result = proposal(path, artist, title)
    print(
        json.dumps(
            {
                "source": {"artist": source.artist, "title": source.name},
                "recommendation": result.recommendation.name,
                "candidates": [candidate_dict(match) for match in result.candidates],
            },
            ensure_ascii=False,
        )
    )
    return 0


def metadata(path: Path) -> int:
    from beets.library import Item

    item = Item.from_path(path)
    print(
        json.dumps(
            {
                field: getattr(item, field, "") or ""
                for field in ("artist", "title", "album", "albumartist", "year", "genre", "track")
            },
            ensure_ascii=False,
        )
    )
    return 0


def metadata_list(root: Path) -> int:
    from beets.library import Item

    tracks = []
    paths = (path for path in root.rglob("*") if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS)
    for path in sorted(paths, key=natural_path_key):
        item = Item.from_path(path)
        tracks.append(
            {
                "path": str(path.relative_to(root)),
                "title": item.title or path.stem,
                **{
                    field: getattr(item, field, "") or ""
                    for field in ("artist", "album", "albumartist", "year", "genre", "track")
                },
            }
        )
    print(json.dumps(tracks, ensure_ascii=False))
    return 0


def duplicates(root: Path) -> int:
    from beets import config
    from beets.library import Item, LibModel, Library

    library = Library(config["library"].as_filename(), directory=config["directory"].as_filename())
    keys = config["import"]["duplicate_keys"]["item"].as_str_seq()
    results = []
    paths = (path for path in root.rglob("*") if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS)
    for path in sorted(paths, key=natural_path_key):
        candidate = Item.from_path(path)
        # Item.duplicates_query excludes album tracks; intake can reuse both albums and singletons.
        query = LibModel.duplicates_query(candidate, keys)
        existing = next((item for item in library.items(query) if item.filepath.is_file()), None)
        if existing is not None:
            results.append(
                {
                    "source_path": str(path.relative_to(root)),
                    "beets_item_id": existing.id,
                    "beets_album_id": existing.album_id,
                    "path": str(existing.filepath),
                    "title": existing.title,
                    "artist": existing.artist,
                    "album": existing.album,
                    "albumartist": existing.albumartist,
                    "mb_trackid": existing.mb_trackid,
                    "mb_albumid": existing.mb_albumid,
                    "format": existing.format,
                }
            )
    print(json.dumps(results, ensure_ascii=False))
    return 0


def rollback(manifest: Path) -> int:
    from beets import config
    from beets.library import Library

    if not manifest.is_file():
        print(json.dumps({"removed": [], "absent": [], "conflicts": []}))
        return 0
    library = Library(config["library"].as_filename(), directory=config["directory"].as_filename())
    library_root = Path(config["directory"].as_filename()).resolve()
    result: dict[str, list[object]] = {"removed": [], "absent": [], "conflicts": []}
    removals = []
    cover_dirs: set[Path] = set()
    prune_dirs: set[Path] = set()
    for line in reversed(manifest.read_text().splitlines()):
        value = json.loads(line)
        item_id = int(value["beets_item_id"])
        expected = Path(value["path"]).resolve()
        item = library.get_item(item_id)
        actual = item.filepath.resolve() if item is not None else None
        if library_root not in expected.parents or (actual is not None and actual != expected):
            result["conflicts"].append(
                {"beets_item_id": item_id, "expected": str(expected), "actual": str(actual or "missing")}
            )
            continue
        cover_dirs.add(expected.parent)
        directory = expected.parent
        while directory != library_root:
            prune_dirs.add(directory)
            directory = directory.parent
        if item is None:
            result["absent"].append(item_id)
            continue
        removals.append((item_id, item))
    if result["conflicts"]:
        print(json.dumps(result))
        return 0
    for item_id, item in removals:
        item.remove(delete=True)
        result["removed"].append(item_id)
    for directory in cover_dirs:
        if directory.is_dir() and not any(
            path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS for path in directory.rglob("*")
        ):
            for name in ("cover.jpg", "cover.jpeg", "cover.png"):
                (directory / name).unlink(missing_ok=True)
    for directory in sorted(prune_dirs, key=lambda path: len(path.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    print(json.dumps(result))
    return 0


def apply_review(root: Path, metadata_path: Path) -> int:
    from beets.library import Item

    from .state import normalize_review

    try:
        values = normalize_review(json.loads(metadata_path.read_text()))
        tracks = values["tracks"]
        expected = {
            str(path.relative_to(root))
            for path in root.rglob("*")
            if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS
        }
        if {track["path"] for track in tracks} != expected:
            raise ValueError
        for track in tracks:
            item = Item.from_path(root / track["path"])
            for field, value in values["shared"].items():
                setattr(item, field, value)
            if values["mode"] == "album":
                item.year = int(values["shared"].get("year", 0))
                item.month = 0
                item.day = 0
            for field in ("artist", "title", "track"):
                if value := track.get(field):
                    setattr(item, field, value)
            if not item.try_write():
                raise RuntimeError(f"metadata could not be written to {track['path']}")
    except (OSError, RuntimeError, TypeError, ValueError, json.JSONDecodeError) as error:
        print(str(error) or "invalid reviewed metadata", file=sys.stderr)
        return 1
    return 0


def album_candidates(root: Path, artist: str | None, album: str | None) -> int:
    from beets.autotag import Source, tag_album
    from beets.library import Item

    paths = sorted(path for path in root.rglob("*") if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS)
    source = Source.from_items([Item.from_path(path) for path in paths])
    result = tag_album(source, search_artist=artist, search_name=album)
    print(
        json.dumps(
            {
                "source": {"artist": source.artist, "album": source.name},
                "recommendation": result.recommendation.name,
                "candidates": [album_candidate_dict(match) for match in result.candidates],
            },
            ensure_ascii=False,
        )
    )
    return 0


def apply(path: Path, recording_id: str) -> int:
    _, result = proposal(path, recording_id=recording_id)
    match = next((match for match in result.candidates if match.info.id == recording_id), None)
    if match is None:
        print("selected MusicBrainz recording was not found", file=sys.stderr)
        return 4
    match.apply_metadata()
    if not match.item.try_write():
        print("selected metadata could not be written", file=sys.stderr)
        return 1
    print(f"Applied {match.info.artist} - {match.info.name} ({recording_id})")
    return 0


def copy_cover(source: Path, destination: Path) -> int:
    for name in ("cover.jpg", "cover.jpeg", "cover.png"):
        cover = source.with_name(name)
        if cover.is_file():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cover, destination.with_name(name))
            break
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    search = commands.add_parser("candidates")
    search.add_argument("path", type=Path)
    search.add_argument("--artist")
    search.add_argument("--title")
    embedded = commands.add_parser("metadata")
    embedded.add_argument("path", type=Path)
    embedded_list = commands.add_parser("metadata-list")
    embedded_list.add_argument("root", type=Path)
    duplicate_list = commands.add_parser("duplicates")
    duplicate_list.add_argument("root", type=Path)
    rollback_import = commands.add_parser("rollback")
    rollback_import.add_argument("manifest", type=Path)
    album_search = commands.add_parser("album-candidates")
    album_search.add_argument("root", type=Path)
    album_search.add_argument("--artist")
    album_search.add_argument("--album")
    selected = commands.add_parser("apply")
    selected.add_argument("path", type=Path)
    selected.add_argument("recording_id")
    review = commands.add_parser("apply-review")
    review.add_argument("root", type=Path)
    review.add_argument("metadata", type=Path)
    cover = commands.add_parser("copy-cover")
    cover.add_argument("source", type=Path)
    cover.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.command == "copy-cover":
        return copy_cover(args.source, args.destination)
    setup_beets()
    if args.command == "candidates":
        return candidates(args.path, args.artist, args.title)
    if args.command == "metadata":
        return metadata(args.path)
    if args.command == "metadata-list":
        return metadata_list(args.root)
    if args.command == "duplicates":
        return duplicates(args.root)
    if args.command == "rollback":
        return rollback(args.manifest)
    if args.command == "album-candidates":
        return album_candidates(args.root, args.artist, args.album)
    if args.command == "apply-review":
        return apply_review(args.root, args.metadata)
    return apply(args.path, args.recording_id)


if __name__ == "__main__":
    raise SystemExit(main())
