import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from accession.core import Worker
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
