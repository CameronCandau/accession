from __future__ import annotations

import json
import os

from beets.plugins import BeetsPlugin


class AccessionPlugin(BeetsPlugin):
    def __init__(self) -> None:
        super().__init__()
        self.register_listener("item_imported", self.item_imported)
        self.register_listener("album_imported", self.album_imported)
        self.register_listener("import_task_choice", self.import_task_choice)

    def import_task_choice(self, session, task) -> None:
        selected = os.getenv("ACCESSION_SELECTED_RELEASE")
        if not selected:
            return
        match = next((candidate for candidate in task.candidates or [] if candidate.info.id == selected), None)
        if match is not None:
            task.set_choice(match)

    def item_imported(self, lib, item) -> None:
        self._write(item)

    def album_imported(self, lib, album) -> None:
        for item in album.items():
            self._write(item)

    @staticmethod
    def _write(item) -> None:
        manifest = os.getenv("ACCESSION_OUTPUT_MANIFEST")
        if not manifest:
            return
        if not item.try_write():
            raise RuntimeError(f"metadata could not be written to {os.fsdecode(item.path)}")
        item.store()
        record = {
            "beets_item_id": item.id,
            "beets_album_id": item.album_id,
            "path": os.fsdecode(item.path),
            "title": item.title,
            "artist": item.artist,
            "album": item.album,
            "albumartist": item.albumartist,
            "mb_trackid": item.mb_trackid,
            "mb_albumid": item.mb_albumid,
            "format": item.format,
        }
        payload = (json.dumps(record) + "\n").encode()
        descriptor = os.open(manifest, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(descriptor, payload)
        finally:
            os.close(descriptor)
