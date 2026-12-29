import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from beets.library import Item, Library

from accession.core import Worker
from accession.library import export_collections, reconcile_library
from accession.state import Config, Store
from beetsplug.accession import AccessionPlugin


@pytest.fixture
def store(tmp_path: Path) -> Store:
    result = Store(Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config"))
    result.initialize()
    return result


def output(store: Store, item_id: int, album_id: int | None = 10, name: str = "Album") -> dict[str, object]:
    path = store.config.library_dir / name / f"{item_id}.flac"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"audio")
    return {
        "beets_item_id": item_id,
        "beets_album_id": album_id,
        "path": str(path),
        "title": f"Track {item_id}",
        "artist": "Artist",
        "album": name,
        "albumartist": "Artist",
        "mb_albumid": "same-release-id",
    }


def imported_job(store: Store, user_id: str, records: list[dict[str, object]]) -> str:
    job = store.create("archive", "album.zip", user_id=user_id)
    job_id = str(job["id"])
    assert store.claim_next(job_id)
    store.record_reused(job_id, records)
    assert store.complete(job_id, "Imported")
    return job_id


def test_identity_is_stable_and_scoped_to_issuer(store: Store) -> None:
    alice = store.oidc_user("https://auth.test", "alice")
    assert store.oidc_user("https://auth.test", "alice") == alice
    assert store.oidc_user("https://other.test", "alice")["id"] != alice["id"]
    assert store.oidc_user("https://auth.test", "bob")["id"] != alice["id"]
    with pytest.raises(ValueError):
        store.oidc_user("https://auth.test", "")
    with pytest.raises(sqlite3.IntegrityError):
        store.create("archive", "album.zip", user_id="missing")


def test_shared_album_and_standalone_membership_without_duplicate_media(store: Store) -> None:
    alice = str(store.oidc_user("https://auth.test", "alice")["id"])
    bob = str(store.oidc_user("https://auth.test", "bob")["id"])
    records = [output(store, 1), output(store, 2), output(store, 3, None, "Single")]
    first = imported_job(store, alice, records)
    second = imported_job(store, bob, records)
    alice_entries, bob_entries = store.collection(alice), store.collection(bob)
    assert {entry["id"] for entry in alice_entries} == {entry["id"] for entry in bob_entries}
    assert len(alice_entries) == 2
    album = next(entry for entry in alice_entries if entry["kind"] == "album")
    assert len(album["tracks"]) == 2
    assert len(list(store.config.library_dir.rglob("*.flac"))) == 3
    assert store.get(first)["user_id"] == alice
    assert store.get(second)["user_id"] == bob
    assert [job["id"] for job in store.list(user_id=alice)] == [first]
    assert {item["entry_id"] for item in store.outputs(first)} == {item["entry_id"] for item in store.outputs(second)}
    with store.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM job_entries").fetchone()[0] == 4


def test_collection_removal_keeps_files_attribution_and_other_users(store: Store) -> None:
    alice = str(store.oidc_user("https://auth.test", "alice")["id"])
    bob = str(store.oidc_user("https://auth.test", "bob")["id"])
    records = [output(store, 1)]
    job_id = imported_job(store, alice, records)
    imported_job(store, bob, records)
    entry_id = str(store.collection(alice)[0]["id"])
    store.remove_from_collection(alice, entry_id)
    store.remove_from_collection(alice, entry_id)
    assert store.collection(alice) == []
    assert len(store.collection(bob)) == 1
    assert Path(str(records[0]["path"])).is_file()
    assert store.get(job_id)["user_id"] == alice
    assert store.outputs(job_id)[0]["entry_id"] == entry_id
    assert not store.complete(job_id, "Again")
    assert store.collection(alice) == []
    store.add_to_collection(alice, entry_id)
    store.add_to_collection(alice, entry_id)
    assert len(store.collection(alice)) == 1
    with pytest.raises(KeyError):
        store.add_to_collection(alice, "missing")


def test_partial_and_cancelled_jobs_do_not_publish_membership(store: Store) -> None:
    user_id = str(store.oidc_user("https://auth.test", "alice")["id"])
    job = store.create("archive", "album.zip", user_id=user_id)
    job_id = str(job["id"])
    assert store.claim_next(job_id)
    store.record_reused(job_id, [output(store, 1)])
    store.set_status(job_id, "needs_review", "Partial")
    assert store.collection(user_id) == []
    store.retry(job_id)
    assert store.claim_next(job_id)
    store.cancel(job_id)
    assert not store.complete(job_id, "Too late")
    assert store.collection(user_id) == []
    store.retry(job_id)
    assert store.claim_next(job_id)
    assert store.complete(job_id, "Done")
    assert len(store.collection(user_id)) == 1


def test_completion_and_membership_commit_atomically(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    user_id = str(store.oidc_user("https://auth.test", "alice")["id"])
    job_id = str(store.create("archive", "album.zip", user_id=user_id)["id"])
    assert store.claim_next(job_id)
    store.record_reused(job_id, [output(store, 1)])

    def fail(*_args):
        raise sqlite3.OperationalError("database write failed")

    monkeypatch.setattr(store, "_publish_entries", fail)
    with pytest.raises(sqlite3.OperationalError):
        store.complete(job_id, "Done")
    assert store.get(job_id)["status"] == "running"
    assert store.collection(user_id) == []


def test_album_identity_survives_path_changes_and_preserves_editions(store: Store) -> None:
    user_id = str(store.oidc_user("https://auth.test", "alice")["id"])
    original = output(store, 1)
    imported_job(store, user_id, [original])
    entry_id = store.collection(user_id)[0]["id"]
    moved = output(store, 1, name="Renamed")
    imported_job(store, user_id, [moved])
    entry = store.collection(user_id)[0]
    assert entry["id"] == entry_id
    assert entry["tracks"][0]["path"] == moved["path"]
    imported_job(store, user_id, [output(store, 2, 20, "Other edition")])
    assert len(store.collection(user_id)) == 2
    store.initialize()
    assert len(store.collection(user_id)) == 2


def test_purge_and_rollback_cannot_delete_published_media(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    user_id = str(store.oidc_user("https://auth.test", "alice")["id"])
    record = output(store, 1)
    job_id = imported_job(store, user_id, [record])
    store.remove_from_collection(user_id, str(store.collection(user_id)[0]["id"]))
    manifest = store.config.output_events_dir / f"{job_id}-1.jsonl"
    manifest.write_text(json.dumps(record) + "\n")

    def no_subprocess(*_args, **_kwargs):
        pytest.fail("protected media must not reach the destructive Beets command")

    monkeypatch.setattr("accession.core.subprocess.run", no_subprocess)
    worker = Worker(store.config, store)
    for action in (
        lambda: worker.purge(job_id),
        lambda: store.purge(job_id),
        lambda: worker._rollback_beets(job_id, 1),
    ):
        with pytest.raises(ValueError, match="collection media"):
            action()
    assert Path(str(record["path"])).is_file()
    assert store.get(job_id)["status"] == "complete"


def test_anonymous_jobs_remain_unattributed_and_migration_is_idempotent(store: Store) -> None:
    job_id = str(store.create("archive", "album.zip")["id"])
    assert store.claim_next(job_id)
    store.record_reused(job_id, [output(store, 1)])
    assert store.complete(job_id, "Done")
    store.initialize()
    assert store.get(job_id)["user_id"] is None
    assert store.outputs(job_id)[0]["entry_id"] is None
    store.ensure_purgeable(job_id)


def test_plugin_manifest_includes_beets_album_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "outputs.jsonl"
    monkeypatch.setenv("ACCESSION_OUTPUT_MANIFEST", str(manifest))
    item = SimpleNamespace(
        id=1,
        album_id=10,
        path=b"/library/album/song.flac",
        title="Song",
        artist="Artist",
        album="Album",
        albumartist="Artist",
        mb_trackid="",
        mb_albumid="",
        format="FLAC",
        try_write=lambda: True,
        store=lambda: None,
    )
    AccessionPlugin._write(item)
    assert json.loads(manifest.read_text())["beets_album_id"] == 10


@pytest.mark.parametrize("outcome", ["cancelled", "restart"])
def test_mixed_attempt_rolls_back_only_new_media(
    store: Store, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    alice = str(store.oidc_user("https://auth.test", "alice")["id"])
    bob = str(store.oidc_user("https://auth.test", "bob")["id"])
    shared = output(store, 1)
    imported_job(store, alice, [shared])
    job_id = str(store.create("archive", "mixed.zip", user_id=bob)["id"])
    assert store.claim_next(job_id)
    store.record_reused(job_id, [shared])
    new = output(store, 2)
    manifest = store.config.output_events_dir / f"{job_id}-1.jsonl"
    manifest.write_text(json.dumps(new) + "\n")
    store.record_outputs(job_id, manifest)

    def rollback_command(command, **_kwargs):
        records = [json.loads(line) for line in Path(command[-1]).read_text().splitlines()]
        assert [record["beets_item_id"] for record in records] == [2]
        Path(str(new["path"])).unlink()
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"removed": [2], "absent": [], "conflicts": []}), stderr="",
        )

    monkeypatch.setattr("accession.core.subprocess.run", rollback_command)
    worker = Worker(store.config, store)
    if outcome == "restart":
        monkeypatch.setattr("accession.core.threading.Thread.start", lambda _thread: None)
        worker.start()
        assert store.get(job_id)["status"] == "interrupted"
    else:
        store.cancel(job_id)
        worker._rollback_beets(job_id, 1)
    assert Path(str(shared["path"])).is_file()
    assert not Path(str(new["path"])).exists()
    assert [record["beets_item_id"] for record in store.outputs(job_id)] == [1]
    assert len(store.collection(alice)) == 1 and store.collection(bob) == []
    with pytest.raises(ValueError, match="collection media"):
        worker.purge(job_id)


def test_rollback_manifest_cannot_delete_shared_media_from_another_job(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = str(store.oidc_user("https://auth.test", "alice")["id"])
    shared = output(store, 1)
    imported_job(store, alice, [shared])
    job_id = str(store.create("archive", "mixed.zip", user_id=alice)["id"])
    assert store.claim_next(job_id)
    manifest = store.config.output_events_dir / f"{job_id}-1.jsonl"
    manifest.write_text(json.dumps(shared) + "\n")
    monkeypatch.setattr("accession.core.subprocess.run", lambda *_args, **_kwargs: pytest.fail("protected media"))
    with pytest.raises(ValueError, match="collection media"):
        Worker(store.config, store)._rollback_beets(job_id, 1)
    monkeypatch.setattr("accession.core.threading.Thread.start", lambda _thread: None)
    Worker(store.config, store).start()
    assert store.get(job_id)["status"] == "failed"
    assert "Recovery rollback failed" in store.get(job_id)["message"]
    assert Path(str(shared["path"])).is_file()


def test_library_tracks_use_canonical_disc_and_track_order(store: Store) -> None:
    user = str(store.oidc_user("https://auth.test", "alice")["id"])
    records = [output(store, number) for number in (1, 2, 10)]
    imported_job(store, user, records)
    entry_id = str(store.collection(user)[0]["id"])
    # Existing libraries need no reimport or Beets migration to expose their track order.
    with sqlite3.connect(store.config.beets_database) as connection:
        connection.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT, disc INTEGER, track INTEGER)")
        connection.executemany("INSERT INTO items VALUES (?, ?, ?, ?)", [
            (1, "Disc two", 2, 1), (2, "Second", 1, 2), (10, "First", 1, 1),
        ])
    before = store.config.beets_database.read_bytes()
    tracks = store.library_tracks(entry_id)
    assert [track["beets_item_id"] for track in tracks] == [10, 2, 1]
    assert [track["title"] for track in tracks] == ["First", "Second", "Disc two"]
    assert store.config.beets_database.read_bytes() == before
    store.config.beets_database.unlink()
    assert [track["beets_item_id"] for track in store.library_tracks(entry_id)] == [1, 2, 10]


def test_cover_paths_only_load_requested_entries(store: Store) -> None:
    user = str(store.oidc_user("https://auth.test", "alice")["id"])
    first, second = output(store, 1, 10), output(store, 2, 20, "Other")
    imported_job(store, user, [first, second])
    entry = next(entry for entry in store.collection(user) if entry["beets_id"] == 10)
    assert store.library_paths([]) == []
    assert store.library_paths([str(entry["id"])]) == [{"entry_id": entry["id"], "path": first["path"]}]


@pytest.mark.parametrize("content", ["not json", "{}", '{"beets_item_id": null}'])
def test_invalid_rollback_manifest_is_recoverable(
    store: Store, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    job_id = str(store.create("archive", "album.zip")["id"])
    assert store.claim_next(job_id)
    (store.config.output_events_dir / f"{job_id}-1.jsonl").write_text(content)
    monkeypatch.setattr("accession.core.subprocess.run", lambda *_args, **_kwargs: pytest.fail("invalid manifest"))
    monkeypatch.setattr("accession.core.threading.Thread.start", lambda _thread: None)
    Worker(store.config, store).start()
    assert store.get(job_id)["status"] == "failed"
    assert "Invalid Beets rollback manifest" in store.get(job_id)["message"]



def test_reconcile_updates_known_media_and_reports_without_deleting(store: Store) -> None:
    user = str(store.oidc_user("https://auth.test", "alice")["id"])
    records = [output(store, number) for number in range(1, 6)]
    database = Library(str(store.config.beets_database), directory=str(store.config.library_dir))
    items = [Item(path=os.fsencode(record["path"]), title=record["title"], artist="Artist", album="Album")
             for record in records]
    album = database.add_album(items)
    for item, record in zip(items, records, strict=True):
        record.update(beets_item_id=item.id, beets_album_id=album.id)
    job_id = imported_job(store, user, records)
    entry_id = store.collection(user)[0]["id"]
    moved = store.config.library_dir / "Moved" / "song.flac"
    moved.parent.mkdir()
    Path(records[0]["path"]).rename(moved)
    for record in records[1:3]:
        Path(record["path"]).unlink()
    outside = store.config.data_dir / "private.flac"
    outside.write_bytes(b"private")
    with sqlite3.connect(store.config.beets_database) as connection:
        connection.execute("UPDATE items SET path = ? WHERE id = ?", (b"Moved/song.flac", items[0].id))
        connection.execute("DELETE FROM items WHERE id = ?", (items[2].id,))
        connection.execute("UPDATE items SET album_id = 999 WHERE id = ?", (items[3].id,))
        connection.execute("UPDATE items SET path = ? WHERE id = ?", (os.fsencode(outside), items[4].id))
        connection.execute("UPDATE albums SET album = 'Renamed', albumartist = 'New Artist' WHERE id = ?", (album.id,))
    before = store.config.beets_database.read_bytes()
    report = reconcile_library(store)
    assert report == {
        "updated_entries": 1, "moved_tracks": 1,
        "missing_tracks": [items[1].id, items[2].id], "untracked_entries": [],
        "untracked_tracks": [items[2].id], "changed_grouping": [items[3].id], "invalid_paths": [items[4].id],
    }
    assert store.config.beets_database.read_bytes() == before
    entry = store.collection(user)[0]
    assert entry["id"] == entry_id and entry["title"] == "Renamed" and entry["artist"] == "New Artist"
    assert store.library_paths([entry_id])[0]["path"] == str(moved)
    assert len(entry["tracks"]) == 5 and store.get(job_id)["status"] == "complete"
    assert moved.is_file() and outside.read_bytes() == b"private"
    again = reconcile_library(store)
    assert again["moved_tracks"] == again["updated_entries"] == 0


def test_exports_are_scoped_snapshots_and_keep_master_files(store: Store) -> None:
    alice = str(store.oidc_user("https://auth.test", "alice")["id"])
    bob = str(store.oidc_user("https://auth.test", "bob")["id"])
    records = [output(store, 1), output(store, 2, 20, "Other")]
    imported_job(store, alice, [records[0]])
    imported_job(store, bob, records)
    first_id = store.collection(alice)[0]["id"]
    cover = Path(records[0]["path"]).with_name("cover.jpg")
    cover.write_bytes(b"cover")
    extra = cover.with_name("unowned.flac")
    extra.write_bytes(b"not in the catalog")
    report = export_collections(store)
    root = Path(report["directory"])
    assert report["users"] == 2 and report["links"] == 5
    assert (root / alice / first_id / "1.flac").read_bytes() == b"audio"
    assert (root / alice / first_id / "cover.jpg").read_bytes() == b"cover"
    assert len(list((root / alice).rglob("*.flac"))) == 1
    assert not any(path.name == "unowned.flac" for path in root.rglob("*"))
    assert not Path(os.readlink(root / alice / first_id / "1.flac")).is_absolute()
    assert export_collections(store) == report
    store.remove_from_collection(alice, first_id)
    export_collections(store)
    assert (root / alice).is_dir() and not list((root / alice).rglob("*.flac"))
    assert (root / bob / first_id / "1.flac").is_file()
    assert cover.read_bytes() == b"cover" and extra.is_file()
    Path(records[1]["path"]).unlink()
    report = export_collections(store)
    assert report["missing_tracks"] == [2]
    assert not list((root / bob).rglob("2.flac"))
    outside = store.config.data_dir / "private.flac"
    outside.write_bytes(b"private")
    Path(records[0]["path"]).unlink()
    Path(records[0]["path"]).symlink_to(outside)
    assert export_collections(store)["missing_tracks"] == [1, 2]
    assert not list(root.rglob("*.flac"))
    assert outside.read_bytes() == b"private"


@pytest.mark.parametrize("unexpected", ["unmanaged", "regular-file", "directory-symlink"])
def test_exports_refuse_unmanaged_files_and_directory_symlinks(store: Store, unexpected: str) -> None:
    user = str(store.oidc_user("https://auth.test", "alice")["id"])
    imported_job(store, user, [output(store, 1)])
    root = store.config.data_dir / "collections"
    sentinel = store.config.data_dir / "outside" / "keep.txt"
    sentinel.parent.mkdir()
    sentinel.write_text("keep")
    if unexpected == "unmanaged":
        root.symlink_to(sentinel.parent, target_is_directory=True)
    else:
        export_collections(store)
        if unexpected == "regular-file":
            (root / "keep.txt").write_text("keep")
        else:
            (root / "outside").symlink_to(sentinel.parent, target_is_directory=True)
    with pytest.raises(ValueError, match="unmanaged|unexpected"):
        export_collections(store)
    assert sentinel.read_text() == "keep"
    if unexpected == "regular-file":
        assert (root / "keep.txt").read_text() == "keep"


def test_maintenance_cli_handles_missing_beets_and_exports(
    store: Store, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from accession.__main__ import main

    monkeypatch.setattr("accession.__main__.Config", lambda: store.config)
    assert main(["reconcile-library"]) == 1
    assert "Beets database does not exist" in capsys.readouterr().err
    assert not store.config.beets_database.exists()
    assert main(["export-collections"]) == 0
    assert json.loads(capsys.readouterr().out)["users"] == 0
