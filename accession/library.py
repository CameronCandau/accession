from __future__ import annotations

import os
from pathlib import Path
from uuid import UUID, uuid4

from .state import Store


def cover_for(paths: list[Path], root: Path) -> Path | None:
    root = root.resolve()
    for directory in dict.fromkeys(path.parent for path in paths):
        for name in ("cover.jpg", "cover.jpeg", "cover.png"):
            cover = (directory / name).resolve()
            if cover.is_relative_to(root) and cover.is_file():
                return cover
    return None


def reconcile_library(store: Store) -> dict[str, object]:
    report: dict[str, object] = {
        "updated_entries": 0, "moved_tracks": 0, "missing_tracks": [],
        "untracked_entries": [], "untracked_tracks": [], "changed_grouping": [], "invalid_paths": [],
    }
    root = store.config.library_dir.resolve()
    with store.connect() as connection, store.beets() as beets:
        beets.execute("BEGIN")
        entries = connection.execute("SELECT * FROM library_entries").fetchall()
        for entry in entries:
            if entry["kind"] == "album":
                metadata = beets.execute(
                    "SELECT album AS title, albumartist AS artist FROM albums WHERE id = ?", (entry["beets_id"],),
                ).fetchone()
            else:
                metadata = beets.execute(
                    "SELECT title, artist FROM items WHERE id = ?", (entry["beets_id"],),
                ).fetchone()
            if metadata is None:
                report["untracked_entries"].append(entry["id"])
            elif (metadata["title"], metadata["artist"]) != (entry["title"], entry["artist"]):
                connection.execute(
                    "UPDATE library_entries SET title = ?, artist = ? WHERE id = ?",
                    (metadata["title"], metadata["artist"], entry["id"]),
                )
                report["updated_entries"] += 1
            for track in connection.execute("SELECT * FROM library_tracks WHERE entry_id = ?", (entry["id"],)):
                item_id = track["beets_item_id"]
                item = beets.execute("SELECT path, album_id FROM items WHERE id = ?", (item_id,)).fetchone()
                if item is None:
                    report["untracked_tracks"].append(item_id)
                    if not Path(track["path"]).is_file():
                        report["missing_tracks"].append(item_id)
                    continue
                expected_album = entry["beets_id"] if entry["kind"] == "album" else None
                if item["album_id"] != expected_album:
                    report["changed_grouping"].append(item_id)
                    continue
                path = Path(os.fsdecode(item["path"]))
                path = (root / path).resolve()
                if not path.is_relative_to(root):
                    report["invalid_paths"].append(item_id)
                    continue
                if not path.is_file():
                    report["missing_tracks"].append(item_id)
                if str(path) != track["path"]:
                    connection.execute(
                        "UPDATE library_tracks SET path = ? WHERE beets_item_id = ?", (str(path), item_id),
                    )
                    report["moved_tracks"] += 1
    return report


def export_collections(store: Store) -> dict[str, object]:
    # shortcut: exports are snapshots; add refresh scheduling when a player integration is chosen.
    root = store.config.data_dir.resolve() / "collections"
    marker = root / ".accession-export"
    if root.is_symlink() or (root.exists() and (
        not marker.is_file() or marker.is_symlink() or marker.read_text() != "accession-v1\n"
    )):
        raise ValueError("refusing to replace an unmanaged collection export directory")
    existing = list(root.rglob("*")) if root.exists() else []
    for path in existing:
        if path == marker:
            continue
        if (not path.is_symlink() and not path.is_dir()) or (path.is_symlink() and path.is_dir()):
            raise ValueError("collection exports contain unexpected files or directory symlinks")
    with store.connect() as connection:
        users = [str(UUID(row[0]).hex) for row in connection.execute("SELECT id FROM users")]
        rows = connection.execute(
            "SELECT user_id, entry_id, beets_item_id, path FROM collection_entries JOIN library_tracks USING (entry_id)"
        ).fetchall()
    desired: dict[Path, Path] = {}
    missing: list[int] = []
    library = store.config.library_dir.resolve()
    album_paths: dict[Path, list[Path]] = {}
    for row in rows:
        source = Path(row["path"]).resolve()
        if not source.is_relative_to(library) or not source.is_file():
            missing.append(row["beets_item_id"])
            continue
        directory = root / UUID(row["user_id"]).hex / UUID(row["entry_id"]).hex
        desired[directory / f"{row['beets_item_id']}{source.suffix.lower()}"] = source
        album_paths.setdefault(directory, []).append(source)
    for directory, paths in album_paths.items():
        if cover := cover_for(paths, library):
            desired[directory / cover.name] = cover
    root.mkdir(mode=0o700, exist_ok=True)
    if not marker.exists():
        marker.write_text("accession-v1\n")
    for user in users:
        (root / user).mkdir(mode=0o700, exist_ok=True)
    for destination, source in desired.items():
        for parent in destination.parents:
            if parent == root:
                break
            if parent.is_symlink():
                raise ValueError("refusing to write through an export directory symlink")
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if destination.is_symlink() and destination.resolve() == source:
            continue
        temporary = destination.with_name(f".{uuid4().hex}.tmp")
        try:
            temporary.symlink_to(os.path.relpath(source, destination.parent))
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    for path in existing:
        if path.is_symlink() and path not in desired:
            path.unlink()
    for path in sorted(existing, key=lambda path: len(path.parts), reverse=True):
        if not path.is_symlink() and path.is_dir() and path.parent != root:
            if not any(path.iterdir()):
                path.rmdir()
    return {"directory": str(root), "users": len(users), "links": len(desired), "missing_tracks": sorted(set(missing))}
