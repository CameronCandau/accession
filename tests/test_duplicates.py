import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path

import pytest
from beets import config as beets_config
from beets.library import Item, Library

from accession.beets_bridge import duplicates
from accession.core import Worker
from accession.state import Config, Store


@pytest.fixture
def library(tmp_path: Path):
    config = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    config.initialize()
    beets_config["library"].set(str(config.beets_database))
    beets_config["directory"].set(str(config.library_dir))
    beets_config["import"]["duplicate_keys"]["item"].set(["artist", "title"])
    return config, Library(str(config.beets_database), directory=str(config.library_dir))


def track(path: Path, title: str) -> Item:
    return Item(
        path=os.fsencode(path), artist="Artist", title=title, album="Album", albumartist="Artist", format="FLAC"
    )


def resolve(root: Path):
    output = io.StringIO()
    with redirect_stdout(output):
        assert duplicates(root) == 0
    return json.loads(output.getvalue())


@pytest.mark.parametrize("as_album", [True, False])
def test_duplicate_lookup_includes_album_tracks_and_skips_missing_files(library, monkeypatch, as_album):
    config, database = library
    # The first metadata match may be stale; keep looking for a readable copy.
    database.add(track(config.library_dir / "missing.flac", "One"))
    imported = []
    for number, title in enumerate(("One", "Two"), 1):
        path = config.library_dir / f"{number}.flac"
        path.write_bytes(b"existing audio")
        imported.append(track(path, title))
    album = database.add_album(imported) if as_album else None
    if not as_album:
        for item in imported:
            database.add(item)
    incoming = config.staging_dir / "incoming"
    incoming.mkdir()
    titles = {"1.flac": "One", "2.flac": "Two", "3.flac": "Different"}
    for name in titles:
        (incoming / name).write_bytes(b"uploaded audio")
    monkeypatch.setattr(Item, "from_path", lambda path: track(path, titles[path.name]))

    resolved = resolve(incoming)

    assert [row["source_path"] for row in resolved] == ["1.flac", "2.flac"]
    assert {row["beets_item_id"] for row in resolved} == {item.id for item in imported}
    assert {row["beets_album_id"] for row in resolved} == {album.id if album else None}
    assert all(Path(row["path"]).is_file() for row in resolved)
    assert len(list(incoming.glob("*.flac"))) == 3


def test_existing_album_completes_new_users_job_without_reimporting(library, monkeypatch):
    config, database = library
    store = Store(config)
    store.initialize()
    users = [str(store.oidc_user("https://auth.test", subject)["id"]) for subject in ("alice", "bob")]
    items = []
    for number, title in enumerate(("One", "Two"), 1):
        path = config.library_dir / f"{number}.flac"
        path.write_bytes(b"existing audio")
        items.append(track(path, title))
    album = database.add_album(items)
    monkeypatch.setattr(Item, "from_path", lambda path: track(path, "One" if path.stem == "1" else "Two"))
    monkeypatch.setattr("accession.core.existing_duplicates", lambda _config, root: resolve(root))
    monkeypatch.setattr("accession.core.validate_media", lambda *_args: None)
    worker = Worker(config, store)
    monkeypatch.setattr(worker, "run_tool", lambda *_args, **_kwargs: None)

    def no_import(*_args, **_kwargs):
        pytest.fail("existing album tracks must resolve without running another Beets import")

    monkeypatch.setattr(worker, "_run_beets", no_import)
    for user_id in users:
        job_id = str(store.create("archive", "uploaded.zip", user_id=user_id, manual=True)["id"])
        assert store.claim_next(job_id)
        store.set_status(job_id, "needs_review", "Review metadata before import")
        incoming = config.rejected_dir / f"{job_id}-1" / "downloads"
        incoming.mkdir(parents=True)
        for number in (1, 2):
            (incoming / f"{number}.flac").write_bytes(b"uploaded audio")
        store.import_review(
            job_id,
            {
                "mode": "album",
                "shared": {"artist": "Artist", "album": "Album"},
                "tracks": [
                    {"path": "1.flac", "title": "One", "track": "1"},
                    {"path": "2.flac", "title": "Two", "track": "2"},
                ],
            },
        )
        worker.process(store.claim_next(job_id))
        result = store.get(job_id)
        assert result["status"] == "complete"
        assert result["output_count"] == 2
        assert result["user_id"] == user_id
        assert "2 existing track(s) reused" in result["message"]
    entries = [store.collection(user_id) for user_id in users]
    assert len(entries[0]) == len(entries[1]) == 1
    assert entries[0][0]["id"] == entries[1][0]["id"]
    assert entries[0][0]["beets_id"] == album.id
    assert len(list(database.items())) == 2
    assert len(list(config.library_dir.glob("*.flac"))) == 2
