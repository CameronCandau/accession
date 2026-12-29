import json
import logging
import os
import sqlite3
import stat
import struct
import subprocess
import time
import warnings
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from accession.__main__ import ingest
from accession.beets_bridge import (
    album_candidate_dict,
    apply_review,
    candidate_dict,
    copy_cover,
    natural_path_key,
    rollback,
)
from accession.core import (
    BEETS_ALBUM_CONFIG,
    BEETS_EMBEDDED_CONFIG,
    Config,
    NeedsReviewError,
    RejectedError,
    Store,
    ToolError,
    Worker,
    install_cover,
    review_audio_files,
    safe_extract_zip,
    share_first_cover,
    split_tool_lines,
    stage_local_input,
    validate_cover,
    validate_media,
)
from accession.log import JsonFormatter
from accession.plugins import (
    PLUGIN_API_VERSION,
    ArchiveProvider,
    AuthStatus,
    LocalProvider,
    ProviderRegistry,
    SourcePlan,
    job_plan,
)
from accession.state import normalize_manual_metadata, normalize_review
from beetsplug.accession import AccessionPlugin


def config(tmp_path: Path, **overrides) -> Config:
    values = {
        "data_dir": tmp_path / "data",
        "config_dir": tmp_path / "config",
        "timeout_seconds": 5,
    }
    values.update(overrides)
    result = Config(**values)
    result.initialize()
    (result.config_dir / "beets" / "config.yaml").write_text("directory: /data/library\n")
    return result


def executable(path: Path, source: str) -> str:
    path.write_text(source)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


class FakeProvider:
    api_version = PLUGIN_API_VERSION
    id = "example"
    label = "Example"
    accepts_url = True

    def __init__(self, *, plan: SourcePlan | None = None, files=None) -> None:
        self.plan = plan or SourcePlan(album_grouping="none", default_review_mode="tracks")
        self.files = files if files is not None else {"song.flac": b"audio"}
        self.stage_calls = 0

    def default_plan(self, config: Config) -> SourcePlan:
        return self.plan

    def initialize(self, config: Config) -> None:
        pass

    def validate(self, config: Config) -> None:
        pass

    def supports_url(self, value: str) -> bool:
        return urlparse(value).hostname == "example.test"

    def auth_status(self, config: Config) -> AuthStatus:
        return AuthStatus(False, "Example is not configured")

    def stage(self, ctx, value: str) -> SourcePlan:
        self.stage_calls += 1
        files = self.files(ctx, value) if callable(self.files) else self.files
        for relative, data in files.items():
            target = ctx.output_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return self.plan


def registry_with(*providers) -> ProviderRegistry:
    return ProviderRegistry([ArchiveProvider(), LocalProvider(), *providers])


def fake_tools(tmp_path: Path, *, beet_fallback_only: bool) -> dict[str, str]:
    python = "#!/usr/bin/env python3\n"
    ffprobe = executable(tmp_path / "ffprobe", python + 'print(\'{"streams":[{"codec_type":"audio"}]}\')\n')
    condition = "if '-A' not in a: raise SystemExit(0)\n" if beet_fallback_only else ""
    beet = executable(
        tmp_path / "beet",
        python
        + "import os,pathlib,shutil,sys\na=sys.argv\n"
        + "print('BEET_ARGS ' + ' '.join(a[1:]))\n"
        + condition
        + "root=pathlib.Path(a[-1]); dest=pathlib.Path(os.environ['FAKE_LIBRARY'])\n"
        + "files=list(root.rglob('*.flac'))\n"
        + "[(dest.mkdir(parents=True,exist_ok=True), shutil.move(str(p), dest/p.name)) for p in files]\n",
    )
    return {"ffprobe_bin": ffprobe, "beet_bin": beet}


def test_natural_path_key_orders_unpadded_playlist_entries() -> None:
    paths = [Path(name) for name in ("11 - Eleven.opus", "2 - Two.opus", "10 - Ten.opus", "1 - One.opus")]

    assert [path.name for path in sorted(paths, key=natural_path_key)] == [
        "1 - One.opus",
        "2 - Two.opus",
        "10 - Ten.opus",
        "11 - Eleven.opus",
    ]

def test_beets_album_overlay_uses_supported_layered_config(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    environment = os.environ.copy()
    environment["BEETSDIR"] = str(cfg.config_dir / "beets")
    result = subprocess.run(
        ["beet", "-c", str(BEETS_ALBUM_CONFIG), "config"],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "singletons: no" in result.stdout

def test_copy_cover_follows_audio_to_beets_destination(tmp_path: Path) -> None:
    source = tmp_path / "staging" / "Tïtle.opus"
    source.parent.mkdir()
    source.with_name("cover.png").write_bytes(b"cover")
    destination = tmp_path / "library" / "Artist" / "Tïtle" / "Tïtle.opus"

    assert copy_cover(source, destination) == 0
    assert destination.with_name("cover.png").read_bytes() == b"cover"
    assert copy_cover(tmp_path / "missing" / "Song.opus", destination) == 0
    source.with_name("cover.png").unlink()
    source.with_name("cover.jpg").write_bytes(b"jpeg-cover")
    assert copy_cover(source, destination) == 0
    assert destination.with_name("cover.jpg").read_bytes() == b"jpeg-cover"

def test_album_review_shares_first_downloaded_cover(tmp_path: Path) -> None:
    first = tmp_path / "01" / "one.opus"
    second = tmp_path / "02" / "two.opus"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_bytes(b"one")
    second.write_bytes(b"two")
    first.with_name("cover.png").write_bytes(b"first-cover")
    second.with_name("cover.jpg").write_bytes(b"second-cover")

    share_first_cover([first, second])

    assert first.with_name("cover.png").read_bytes() == b"first-cover"
    assert second.with_name("cover.png").read_bytes() == b"first-cover"
    assert not second.with_name("cover.jpg").exists()

def test_review_metadata_is_validated() -> None:
    metadata = normalize_manual_metadata(
        {"artist": " Artist ", "title": "A = B", "album": "", "year": "2026", "track": "1"}
    )
    assert metadata == {"artist": "Artist", "title": "A = B", "year": "2026", "track": "1"}
    with pytest.raises(ValueError, match="artist and title"):
        normalize_manual_metadata({"artist": "Artist"})
    with pytest.raises(ValueError, match="year"):
        normalize_manual_metadata({"artist": "Artist", "title": "Title", "year": "nope"})
    assert normalize_manual_metadata({"artist": "Artist", "title": "Title", "year": "20110427"})["year"] == "2011"
    assert normalize_review(
        {
            "mode": "tracks",
            "shared": {"artist": "Artist", "year": "20110427"},
            "tracks": [{"path": "song.opus", "title": "Title", "track": "1"}],
        }
    )["shared"]["year"] == "2011"
    with pytest.raises(ValueError, match="year"):
        normalize_manual_metadata({"artist": "Artist", "title": "Title", "year": "20119999"})

@pytest.mark.parametrize(("year", "expected"), [("", 0), ("2017", 2017)])
def test_manual_album_import_sets_one_album_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, year: str, expected: int
) -> None:
    root = tmp_path / "album"
    root.mkdir()
    (root / "song.m4a").write_bytes(b"audio")
    metadata = tmp_path / "metadata.json"
    metadata.write_text(
        json.dumps(
            {
                "mode": "album",
                "shared": {"album": "Album", "year": year},
                "tracks": [{"path": "song.m4a", "artist": "Artist", "title": "Song", "track": "1"}],
            }
        )
    )
    item = SimpleNamespace(year=20170901, month=9, day=1, try_write=lambda: True)
    monkeypatch.setattr("beets.library.Item.from_path", lambda _path: item)

    assert apply_review(root, metadata) == 0
    assert (item.year, item.month, item.day) == (expected, 0, 0)

def test_imported_item_metadata_is_written_before_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "outputs.jsonl"
    monkeypatch.setenv("ACCESSION_OUTPUT_MANIFEST", str(manifest))
    stores: list[bool] = []
    item = SimpleNamespace(
        id=1,
        album_id=None,
        path=os.fsencode(tmp_path / "song.opus"),
        title="Title",
        artist="Artist",
        album="",
        albumartist="",
        mb_trackid="",
        mb_albumid="",
        format="Opus",
        try_write=lambda: True,
        store=lambda: stores.append(True),
    )

    AccessionPlugin._write(item)

    assert json.loads(manifest.read_text())["artist"] == "Artist"
    assert stores == [True]
    item.try_write = lambda: False
    with pytest.raises(RuntimeError, match="metadata could not be written"):
        AccessionPlugin._write(item)

def test_cover_validation_checks_content_not_only_extension(tmp_path: Path) -> None:
    probe = executable(
        tmp_path / "ffprobe",
        "#!/usr/bin/env python3\nprint('{\"streams\":[{\"codec_name\":\"mjpeg\",\"width\":1200,\"height\":1200}]}')\n",
    )
    cfg = config(tmp_path, ffprobe_bin=probe)
    jpeg = tmp_path / "cover.jpg"
    jpeg.write_bytes(b"image")
    validate_cover(cfg, jpeg)

    png = tmp_path / "cover.png"
    png.write_bytes(b"not-a-png")
    with pytest.raises(ValueError, match="valid JPEG or PNG"):
        validate_cover(cfg, png)

def test_invalid_replacement_cover_keeps_existing_cover(tmp_path: Path) -> None:
    probe = executable(tmp_path / "ffprobe", "#!/usr/bin/env python3\nprint('{\"streams\":[]}')\n")
    cfg = config(tmp_path, ffprobe_bin=probe)
    audio = tmp_path / "album" / "song.flac"
    audio.parent.mkdir()
    audio.write_bytes(b"audio")
    existing = audio.with_name("cover.png")
    existing.write_bytes(b"existing")
    replacement = tmp_path / "replacement.jpg"
    replacement.write_bytes(b"invalid")

    with pytest.raises(ValueError, match="valid JPEG or PNG"):
        install_cover(cfg, audio, replacement)

    assert existing.read_bytes() == b"existing"

def test_store_migrates_manual_job_fields(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    with sqlite3.connect(cfg.database) as connection:
        connection.execute(
            "CREATE TABLE jobs (id TEXT PRIMARY KEY, kind TEXT NOT NULL, input TEXT NOT NULL, "
            "status TEXT NOT NULL, message TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        connection.execute("CREATE TABLE job_actions (job_id TEXT PRIMARY KEY, action TEXT NOT NULL)")
        connection.execute(
            "CREATE TABLE job_outputs (job_id TEXT NOT NULL, beets_item_id INTEGER NOT NULL, "
            "path TEXT NOT NULL, title TEXT, artist TEXT, album TEXT, albumartist TEXT, "
            "mb_trackid TEXT, mb_albumid TEXT, media_format TEXT, size INTEGER, sha256 TEXT, "
            "created_at TEXT NOT NULL, PRIMARY KEY (job_id, beets_item_id))"
        )
        connection.execute(
            "INSERT INTO jobs VALUES ('legacy', 'example', 'https://example.test/item', 'queued', "
            "'Queued', 1, '2026-01-01', '2026-01-01')"
        )
        connection.execute("INSERT INTO job_actions VALUES ('legacy', 'manual_import')")
        connection.execute(
            "INSERT INTO job_outputs VALUES "
            "('legacy', 7, '/library/song.flac', 'Song', 'Artist', '', '', '', '', 'FLAC', "
            "5, 'hash', '2026-01-01')"
        )
    store = Store(cfg)
    store.initialize()

    legacy = store.get("legacy")
    assert legacy["status"] == "needs_review"
    assert legacy["review_action"] is None
    assert store.diagnosis("legacy")["events"][-1]["event"] == "legacy_review_reset"
    assert "size" not in store.outputs("legacy")[0]
    assert "sha256" not in store.outputs("legacy")[0]
    job = store.create("example", "https://example.test/track", manual=True)
    assert job["manual"] == 1
    assert job["review_payload"] is None

def test_store_connect_commits_and_closes_connection(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()

    with store.connect() as connection:
        connection.execute("CREATE TABLE probe (value INTEGER)")
        connection.execute("INSERT INTO probe VALUES (1)")

    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT value FROM probe")

    with pytest.raises(RuntimeError):
        with store.connect() as failing:
            failing.execute("DELETE FROM probe")
            raise RuntimeError("rollback")

    with pytest.raises(sqlite3.ProgrammingError):
        failing.execute("SELECT value FROM probe")

    with store.connect() as reopened:
        assert [row["value"] for row in reopened.execute("SELECT value FROM probe")] == [1]

def test_store_persists_and_interrupts_running_job(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    created = store.create("example", "https://example.test/album/1")
    claimed = store.claim_next()
    assert claimed and claimed["id"] == created["id"]
    store.interrupt_running()
    assert Store(cfg).get(str(created["id"]))["status"] == "interrupted"
    assert store.retry(str(created["id"]))["status"] == "queued"

def test_zip_rejects_traversal(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("../escape.flac", b"audio")
    with pytest.raises(RejectedError, match="unsafe archive path"):
        safe_extract_zip(cfg, archive, tmp_path / "out")

    windows_archive = tmp_path / "windows-bad.zip"
    with zipfile.ZipFile(windows_archive, "w") as output:
        output.writestr("..\\escape.flac", b"audio")
    with pytest.raises(RejectedError, match="unsafe archive path"):
        safe_extract_zip(cfg, windows_archive, tmp_path / "windows-out")

def test_zip_rejects_expansion_limit(tmp_path: Path) -> None:
    cfg = config(tmp_path, max_expanded_bytes=3)
    archive = tmp_path / "large.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("album/song.flac", b"four")
    with pytest.raises(RejectedError, match="expanded size"):
        safe_extract_zip(cfg, archive, tmp_path / "out")

def test_zip_accepts_msdos_attributes_and_drops_execute_bits(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    archive = tmp_path / "windows.zip"
    info = zipfile.ZipInfo("Artist/Track.flac")
    info.create_system = 0
    info.external_attr = 0x081A4000
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr(info, b"audio")

    safe_extract_zip(cfg, archive, tmp_path / "out")

    extracted = tmp_path / "out" / "Artist" / "Track.flac"
    assert extracted.read_bytes() == b"audio"
    assert extracted.stat().st_mode & 0o111 == 0

def test_zip_accepts_unix_executable_as_regular_file_but_rejects_symlink(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    executable_archive = tmp_path / "executable.zip"
    executable = zipfile.ZipInfo("song.flac")
    executable.create_system = 3
    executable.external_attr = (stat.S_IFREG | 0o755) << 16
    with zipfile.ZipFile(executable_archive, "w") as output:
        output.writestr(executable, b"audio")

    safe_extract_zip(cfg, executable_archive, tmp_path / "executable-out")
    assert (tmp_path / "executable-out" / "song.flac").stat().st_mode & 0o111 == 0

    symlink_archive = tmp_path / "symlink.zip"
    symlink = zipfile.ZipInfo("song.flac")
    symlink.create_system = 3
    symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(symlink_archive, "w") as output:
        output.writestr(symlink, b"elsewhere")
    with pytest.raises(RejectedError, match="symlink"):
        safe_extract_zip(cfg, symlink_archive, tmp_path / "symlink-out")

def test_zip_rejects_duplicate_paths_and_unsupported_compression(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    duplicate = tmp_path / "duplicate.zip"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(duplicate, "w") as output:
            output.writestr("song.flac", b"first")
            output.writestr("song.flac", b"second")
    with pytest.raises(RejectedError, match="duplicate archive path"):
        safe_extract_zip(cfg, duplicate, tmp_path / "duplicate-out")

    unsupported = tmp_path / "unsupported.zip"
    with zipfile.ZipFile(unsupported, "w", compression=zipfile.ZIP_BZIP2) as output:
        output.writestr("song.flac", b"audio")
    with pytest.raises(RejectedError, match="unsupported ZIP compression"):
        safe_extract_zip(cfg, unsupported, tmp_path / "unsupported-out")

def test_zip_rejects_encryption_flag_and_bad_crc(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    encrypted = tmp_path / "encrypted.zip"
    with zipfile.ZipFile(encrypted, "w") as output:
        output.writestr("song.flac", b"audio")
    raw = bytearray(encrypted.read_bytes())
    struct.pack_into("<H", raw, raw.index(b"PK\x03\x04") + 6, 1)
    struct.pack_into("<H", raw, raw.index(b"PK\x01\x02") + 8, 1)
    encrypted.write_bytes(raw)
    with pytest.raises(RejectedError, match="encrypted"):
        safe_extract_zip(cfg, encrypted, tmp_path / "encrypted-out")

    corrupt = tmp_path / "corrupt.zip"
    with zipfile.ZipFile(corrupt, "w") as output:
        output.writestr("song.flac", b"audio", compress_type=zipfile.ZIP_STORED)
    corrupt.write_bytes(corrupt.read_bytes().replace(b"audio", b"badio", 1))
    with pytest.raises(RejectedError, match="invalid ZIP archive"):
        safe_extract_zip(cfg, corrupt, tmp_path / "corrupt-out")

def test_zip_rejects_excessive_entry_count(tmp_path: Path) -> None:
    cfg = config(tmp_path, max_archive_files=1)
    archive = tmp_path / "many.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("one.flac", b"one")
        output.writestr("two.flac", b"two")
    with pytest.raises(RejectedError, match="too many entries"):
        safe_extract_zip(cfg, archive, tmp_path / "out")

def test_manual_playlist_imports_reviewed_tracks_as_singletons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    job = store.create("example", "https://example.test/playlist", manual=True)
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Review metadata before import")
    downloads = cfg.rejected_dir / f"{job['id']}-1" / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "01.flac").write_bytes(b"one")
    (downloads / "02.flac").write_bytes(b"two")
    store.import_review(
        str(job["id"]),
        {
            "mode": "tracks",
            "shared": {"artist": "Shared Artist"},
            "tracks": [
                {"path": "01.flac", "title": "One", "artist": "", "track": "1"},
                {"path": "02.flac", "title": "Two", "artist": "Guest", "track": "2"},
            ],
        },
    )
    selected = store.claim_next()
    assert selected
    commands: list[list[str]] = []
    worker = Worker(cfg, store, registry_with(FakeProvider()))
    monkeypatch.setattr("accession.core.validate_media", lambda *_args: None)
    monkeypatch.setattr(worker, "run_tool", lambda *_args: None)

    def run_beets(
        _job_id: str,
        _attempt: int,
        _stage: str,
        command: list[str],
        _log: Path,
        _environment: dict[str, str] | None = None,
    ) -> None:
        commands.append(command)
        destination = cfg.library_dir / "Singles"
        destination.mkdir(parents=True)
        staged = cfg.staging_dir / f"{job['id']}-2" / "downloads"
        for source in staged.glob("*.flac"):
            source.rename(destination / source.name)

    monkeypatch.setattr(worker, "_run_beets", run_beets)
    worker.process(selected)

    assert store.get(str(job["id"]))["status"] == "complete"
    assert "-s" in commands[0]
    assert "-A" in commands[0]

def test_reviewed_album_reuses_duplicates_instead_of_creating_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    upload = cfg.uploads_dir / "album.zip"
    upload.write_bytes(b"unused")
    job = store.create("archive", str(upload))
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Review the album")
    downloads = cfg.rejected_dir / f"{job['id']}-1" / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "01.flac").write_bytes(b"one")
    (downloads / "02.flac").write_bytes(b"two")
    store.import_review(
        str(job["id"]),
        {
            "mode": "album",
            "shared": {"artist": "Artist", "album": "Album"},
            "tracks": [
                {"path": "01.flac", "title": "One", "track": "1"},
                {"path": "02.flac", "title": "Two", "track": "2"},
            ],
        },
    )
    selected = store.claim_next()
    assert selected
    commands: list[list[str]] = []
    worker = Worker(cfg, store)
    monkeypatch.setattr("accession.core.validate_media", lambda *_args: None)
    monkeypatch.setattr(worker, "run_tool", lambda *_args: None)

    def run_beets(
        _job_id: str,
        _attempt: int,
        _stage: str,
        command: list[str],
        _log: Path,
        _environment: dict[str, str] | None = None,
    ) -> None:
        commands.append(command)
        destination = cfg.library_dir / "Album"
        destination.mkdir(parents=True)
        staged = cfg.staging_dir / f"{job['id']}-2" / "downloads"
        for source in staged.rglob("*.flac"):
            source.rename(destination / source.name)

    monkeypatch.setattr(worker, "_run_beets", run_beets)
    worker.process(selected)

    assert store.get(str(job["id"]))["status"] == "complete"
    assert commands[0][commands[0].index("-c") + 1] == str(BEETS_EMBEDDED_CONFIG)
    assert "--flat" in commands[0]
    assert "duplicate_action: skip" in BEETS_EMBEDDED_CONFIG.read_text()

def test_partial_import_review_uses_the_complete_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    files = {f"{number:02d}.flac": str(number).encode() for number in range(1, 4)}
    registry = registry_with(FakeProvider(files=files))
    job = store.create("example", "https://example.test/playlist")
    claimed = store.claim_next()
    assert claimed
    worker = Worker(cfg, store, registry)
    monkeypatch.setattr("accession.core.validate_media", lambda *_args: None)

    def partial_import(*_args) -> None:
        root = cfg.staging_dir / f"{job['id']}-1" / "downloads"
        destination = cfg.library_dir / "Partial"
        destination.mkdir(parents=True)
        for name in ("01.flac", "03.flac"):
            (root / name).rename(destination / name)

    monkeypatch.setattr(worker, "_run_beets", partial_import)
    monkeypatch.setattr("accession.core.existing_duplicates", lambda *_args: [])

    worker.process(claimed)

    result = store.get(str(job["id"]))
    assert result["status"] == "needs_review"
    assert [path.name for path in review_audio_files(cfg, result)] == ["01.flac", "02.flac", "03.flac"]

def test_reviewed_album_reuses_existing_tracks_without_running_beets_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    job = store.create("example", "https://example.test/album/413511287", manual=True)
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Review metadata before import")
    downloads = cfg.rejected_dir / f"{job['id']}-1" / "downloads"
    downloads.mkdir(parents=True)
    for number in (1, 2):
        (downloads / f"{number:02d}.flac").write_bytes(str(number).encode())
    store.import_review(
        str(job["id"]),
        {
            "mode": "album",
            "shared": {"artist": "Bazz Boyz", "album": "Time Is Ticking"},
            "tracks": [
                {"path": "01.flac", "artist": "Bazz Boyz", "title": "One", "track": "1"},
                {"path": "02.flac", "artist": "Bazz Boyz", "title": "Two", "track": "2"},
            ],
        },
    )
    selected = store.claim_next()
    assert selected
    existing = []
    for number in (1, 2):
        path = cfg.library_dir / f"existing-{number}.flac"
        path.write_bytes(str(number).encode())
        existing.append(
            {
                "source_path": f"{number:02d}.flac",
                "beets_item_id": 100 + number,
                "path": str(path),
                "title": "One" if number == 1 else "Two",
                "artist": "Bazz Boyz",
                "album": "Time Is Ticking",
                "albumartist": "Bazz Boyz",
                "mb_trackid": "",
                "mb_albumid": "",
                "format": "FLAC",
            }
        )
    worker = Worker(
        cfg,
        store,
        registry_with(FakeProvider(plan=SourcePlan(album_grouping="same_directory", embedded_metadata_fallback=True))),
    )
    monkeypatch.setattr("accession.core.validate_media", lambda *_args: None)
    monkeypatch.setattr(worker, "run_tool", lambda *_args: None)
    monkeypatch.setattr("accession.core.existing_duplicates", lambda *_args: existing)
    monkeypatch.setattr(worker, "_run_beets", lambda *_args: pytest.fail("Beets must not reimport duplicates"))

    worker.process(selected)

    result = store.get(str(job["id"]))
    assert result["status"] == "complete"
    assert result["output_count"] == 2
    assert "2 existing track(s) reused" in str(result["message"])

def test_selected_release_uses_beets_search_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    upload = cfg.uploads_dir / "album.zip"
    upload.write_bytes(b"unused")
    job = store.create("archive", str(upload))
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Choose a release")
    downloads = cfg.rejected_dir / f"{job['id']}-1" / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "01.flac").write_bytes(b"one")
    (downloads / "02.flac").write_bytes(b"two")
    release_id = "12345678-1234-4234-8234-123456789abc"
    store.select_release(str(job["id"]), release_id)
    selected = store.claim_next()
    assert selected
    commands: list[list[str]] = []
    worker = Worker(cfg, store)

    def run_beets(
        _job_id: str,
        _attempt: int,
        _stage: str,
        command: list[str],
        _log: Path,
        environment: dict[str, str] | None = None,
    ) -> None:
        commands.append(command)
        assert environment == {"ACCESSION_SELECTED_RELEASE": release_id}
        destination = cfg.library_dir / "Album"
        destination.mkdir()
        staged = cfg.staging_dir / f"{job['id']}-2" / "downloads"
        for source in staged.glob("*.flac"):
            source.rename(destination / source.name)

    monkeypatch.setattr(worker, "_run_beets", run_beets)
    worker.process(selected)

    assert store.get(str(job["id"]))["status"] == "complete"
    assert "--search-id" in commands[0]
    assert "--flat" in commands[0]
    assert commands[0][commands[0].index("--search-id") + 1] == release_id

def test_candidate_dict_exposes_beets_match_details() -> None:
    class Distance:
        generic_penalty_keys = ["title", "length"]

        def __float__(self) -> float:
            return 0.125

    match = SimpleNamespace(
        distance=Distance(),
        info=SimpleNamespace(
            id="recording-id",
            artist="Artist",
            name="Title",
            album="Album",
            year=2026,
            data_url="https://musicbrainz.org/recording/recording-id",
        ),
    )
    assert candidate_dict(match) == {
        "recording_id": "recording-id",
        "artist": "Artist",
        "title": "Title",
        "album": "Album",
        "year": 2026,
        "similarity": 87.5,
        "penalties": ["title", "length"],
        "url": "https://musicbrainz.org/recording/recording-id",
    }

def test_album_candidate_dict_exposes_release_details() -> None:
    class Distance:
        generic_penalty_keys = ["tracks"]

        def __float__(self) -> float:
            return 0.1

    match = SimpleNamespace(
        distance=Distance(),
        mapping={"one": 1, "two": 2},
        info=SimpleNamespace(
            id="release-id",
            artist="Artist",
            name="Album",
            year=2025,
            country="US",
            label="Label",
            tracks=[1, 2, 3],
        ),
    )
    assert album_candidate_dict(match) == {
        "release_id": "release-id",
        "artist": "Artist",
        "album": "Album",
        "year": 2025,
        "country": "US",
        "label": "Label",
        "tracks": 3,
        "matched_tracks": 2,
        "similarity": 90.0,
        "penalties": ["tracks"],
        "url": "https://musicbrainz.org/release/release-id",
    }

def test_local_input_is_copied_without_touching_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = executable(tmp_path / "tool", "#!/bin/sh\nexit 0\n")
    cfg = config(tmp_path, beet_bin=tool, ffprobe_bin=tool)
    source = tmp_path / "incoming"
    source.mkdir()
    (source / "song.flac").write_bytes(b"audio")
    (source / "song.flac").chmod(0o400)
    (source / "cover.jpg").write_bytes(b"cover")
    observed: dict[str, object] = {}

    def complete_job(self: Worker, job: dict[str, object]) -> None:
        managed = Path(str(job["input"]))
        observed["files"] = sorted(path.name for path in managed.iterdir())
        observed["mode"] = (managed / "song.flac").stat().st_mode & 0o777
        self.store.complete(str(job["id"]), "Imported")

    monkeypatch.setattr(Worker, "process", complete_job)
    result = ingest(str(source), cfg)

    assert result["kind"] == "local"
    assert result["source_name"] == str(source)
    assert observed["files"] == ["cover.jpg", "song.flac"]
    assert observed["mode"] == 0o600
    assert (source / "song.flac").read_bytes() == b"audio"
    assert (source / "song.flac").stat().st_mode & 0o777 == 0o400

def test_local_input_rejects_symlinks(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    source = tmp_path / "incoming"
    source.mkdir()
    (source / "song.flac").write_bytes(b"audio")
    (source / "link.flac").symlink_to(source / "song.flac")
    with pytest.raises(ValueError, match="symlink"):
        stage_local_input(cfg, source, tmp_path / "staged")

def test_store_records_imported_output_provenance(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    job = store.create("example", "https://example.test/item")
    imported = cfg.library_dir / "Artist" / "Song.flac"
    imported.parent.mkdir()
    imported.write_bytes(b"audio")
    manifest = cfg.output_events_dir / "event.jsonl"
    manifest.write_text(
        json.dumps(
            {
                "beets_item_id": 7,
                "path": str(imported),
                "title": "Song",
                "artist": "Artist",
                "album": "Album",
                "albumartist": "Artist",
                "mb_trackid": "track-id",
                "mb_albumid": "album-id",
                "format": "FLAC",
            }
        )
        + "\n"
    )

    store.record_outputs(str(job["id"]), manifest)
    output = store.outputs(str(job["id"]))[0]
    assert output["path"] == str(imported)
    assert "size" not in output
    assert "sha256" not in output
    assert store.get(str(job["id"]))["output_count"] == 1

def test_attempt_rollback_forgets_compensated_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    job = store.create("example", "https://example.test/item")
    assert store.claim_next()
    imported = cfg.library_dir / "Artist" / "Song.flac"
    imported.parent.mkdir(parents=True)
    imported.write_bytes(b"audio")
    manifest = cfg.output_events_dir / f"{job['id']}-1.jsonl"
    manifest.write_text(
        json.dumps(
            {
                "beets_item_id": 7,
                "path": str(imported),
                "title": "Song",
                "artist": "Artist",
                "album": "",
                "albumartist": "",
                "mb_trackid": "",
                "mb_albumid": "",
                "format": "FLAC",
            }
        )
        + "\n"
    )
    store.record_outputs(str(job["id"]), manifest)
    monkeypatch.setattr(
        "accession.core.subprocess.run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout='{"removed": [7], "absent": [], "conflicts": []}', stderr=""
        ),
    )

    Worker(cfg, store)._rollback_beets(str(job["id"]), 1)

    assert store.outputs(str(job["id"])) == []
    assert store.diagnosis(str(job["id"]))["events"][-1]["event"] == "attempt_rolled_back"

def test_attempt_rollback_refuses_moved_beets_item(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    job = store.create("example", "https://example.test/item")
    imported = cfg.library_dir / "Artist" / "Song.flac"
    imported.parent.mkdir(parents=True)
    imported.write_bytes(b"audio")
    manifest = cfg.output_events_dir / f"{job['id']}-1.jsonl"
    manifest.write_text(
        json.dumps(
            {
                "beets_item_id": 7,
                "path": str(imported),
                "title": "Song",
                "artist": "Artist",
                "format": "FLAC",
            }
        )
        + "\n"
    )
    store.record_outputs(str(job["id"]), manifest)
    moved = cfg.library_dir / "Elsewhere" / "Song.flac"
    monkeypatch.setattr(
        "accession.core.subprocess.run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "removed": [],
                    "absent": [],
                    "conflicts": [
                        {"beets_item_id": 7, "expected": str(imported), "actual": str(moved)}
                    ],
                }
            ),
            stderr="",
        ),
    )

    with pytest.raises(RuntimeError, match="moved from"):
        Worker(cfg, store)._rollback_beets(str(job["id"]), 1)

    assert store.outputs(str(job["id"]))[0]["beets_item_id"] == 7
    assert imported.is_file()

def test_beets_rollback_preflights_all_items_before_deleting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from beets import config as beets_config

    library = tmp_path / "library"
    library.mkdir()
    removable = library / "removable.flac"
    expected_moved = library / "moved.flac"
    actual_moved = library / "renamed.flac"
    removed: list[int] = []
    items = {
        1: SimpleNamespace(filepath=actual_moved, remove=lambda **_kwargs: removed.append(1)),
        2: SimpleNamespace(filepath=removable, remove=lambda **_kwargs: removed.append(2)),
    }

    class FakeLibrary:
        def __init__(self, *_args, **_kwargs):
            pass

        def get_item(self, item_id):
            return items[item_id]

    beets_config["library"].set(str(tmp_path / "beets.db"))
    beets_config["directory"].set(str(library))
    monkeypatch.setattr("beets.library.Library", FakeLibrary)
    manifest = tmp_path / "outputs.jsonl"
    manifest.write_text(
        json.dumps({"beets_item_id": 1, "path": str(expected_moved)})
        + "\n"
        + json.dumps({"beets_item_id": 2, "path": str(removable)})
        + "\n"
    )

    assert rollback(manifest) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["conflicts"][0]["beets_item_id"] == 1
    assert removed == []

def test_beets_rollback_removes_orphaned_cover_and_empty_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from beets import config as beets_config

    library = tmp_path / "library"
    album = library / "Artist" / "Album"
    album.mkdir(parents=True)
    audio = album / "song.flac"
    audio.write_bytes(b"audio")
    (album / "cover.jpg").write_bytes(b"cover")
    item = SimpleNamespace(filepath=audio, remove=lambda **_kwargs: audio.unlink())

    class FakeLibrary:
        def __init__(self, *_args, **_kwargs):
            pass

        def get_item(self, _item_id):
            return item

    beets_config["library"].set(str(tmp_path / "beets.db"))
    beets_config["directory"].set(str(library))
    monkeypatch.setattr("beets.library.Library", FakeLibrary)
    manifest = tmp_path / "outputs.jsonl"
    manifest.write_text(json.dumps({"beets_item_id": 1, "path": str(audio)}) + "\n")

    assert rollback(manifest) == 0

    assert library.is_dir()
    assert not (library / "Artist").exists()

def test_beets_plugin_forces_operator_selected_release(monkeypatch: pytest.MonkeyPatch) -> None:
    selected = SimpleNamespace(info=SimpleNamespace(id="selected"))
    task = SimpleNamespace(candidates=[SimpleNamespace(info=SimpleNamespace(id="other")), selected])
    task.set_choice = lambda choice: setattr(task, "choice", choice)
    monkeypatch.setenv("ACCESSION_SELECTED_RELEASE", "selected")

    AccessionPlugin().import_task_choice(None, task)

    assert task.choice is selected

def test_cancelled_queued_job_can_be_retried(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    job = store.create("example", "https://example.test/item")
    store.cancel(str(job["id"]))
    assert store.retry(str(job["id"]))["status"] == "queued"

def test_retry_preserves_review_action_and_restart_clears_it(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    job = store.create("example", "https://example.test/item")
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Review")
    retained = cfg.rejected_dir / f"{job['id']}-1" / "downloads"
    retained.mkdir(parents=True)
    (retained / "song.flac").write_bytes(b"audio")
    store.import_review(
        str(job["id"]),
        {
            "mode": "tracks",
            "shared": {"artist": "Artist"},
            "tracks": [{"path": "song.flac", "title": "Title", "track": "1"}],
        },
    )
    store.set_status(str(job["id"]), "needs_review", "Retry")

    resumed = store.retry(str(job["id"]))
    assert resumed["review_action"] == "review_import"
    store.set_status(str(job["id"]), "needs_review", "Start over")
    restarted = store.restart(str(job["id"]))
    assert restarted["review_action"] is None
    assert not (cfg.rejected_dir / f"{job['id']}-1").exists()

def test_cancel_during_spawn_stops_tool_and_cannot_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    store.create("example", "https://example.test/item", job_id="job")
    assert store.claim_next("job")
    tool = executable(tmp_path / "slow-tool", "#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n")
    worker = Worker(cfg, store)
    real_popen = subprocess.Popen

    def cancelling_popen(*args, **kwargs):
        worker.cancel("job")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr("accession.core.subprocess.Popen", cancelling_popen)
    with pytest.raises(ToolError):
        worker.run_tool("job", 1, "test", "fake", [tool], cfg.logs_dir / "job-1.log")

    assert store.get("job")["status"] == "cancelled"
    assert not store.complete("job", "Imported")

def test_store_purge_removes_private_job_data_but_not_untracked_library_files(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    upload = cfg.uploads_dir / "job.zip"
    upload.write_bytes(b"zip")
    store.create("archive", str(upload), job_id="job")
    store.set_status("job", "rejected", "Rejected")
    rejected = cfg.rejected_dir / "job-1"
    rejected.mkdir()
    (rejected / "source.flac").write_bytes(b"source")
    (cfg.logs_dir / "job-1.log").write_text("private")
    library_file = cfg.library_dir / "song.flac"
    library_file.write_bytes(b"library")

    store.purge("job")

    with pytest.raises(KeyError):
        store.get("job")
    assert not upload.exists()
    assert not rejected.exists()
    assert not (cfg.logs_dir / "job-1.log").exists()
    assert library_file.read_bytes() == b"library"

def test_json_formatter_emits_stable_fields() -> None:
    record = logging.LogRecord("test", logging.WARNING, "", 0, "hello %s", ("world",), None)
    record.event = "test_event"
    record.job_id = "abc"
    payload = json.loads(JsonFormatter().format(record))
    assert payload["level"] == "warning"
    assert payload["service"] == "accession"
    assert payload["event"] == "test_event"
    assert payload["message"] == "hello world"
    assert payload["job_id"] == "abc"

def test_tool_output_is_transcribed_and_emitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    store.create("example", "https://example.test/item", job_id="job")
    assert store.claim_next("job")
    tool = executable(
        tmp_path / "output-tool",
        "#!/usr/bin/env python3\nimport os\nos.write(1, b'first\\rsecond\\n' + b'x' * 8001 + b'\\npartial')\n",
    )
    emitted: list[tuple[str, str, dict[str, object]]] = []

    def capture_event(_logger: object, _level: int, name: str, message: str, **fields: object) -> None:
        emitted.append((name, message, fields))

    monkeypatch.setattr("accession.core.event", capture_event)
    transcript = cfg.logs_dir / "job-1.log"
    Worker(cfg, store).run_tool("job", 1, "test", "fake", [tool], transcript)

    assert [name for name, _, _ in emitted][0] == "tool_started"
    assert [name for name, _, _ in emitted][-1] == "tool_finished"
    output = [(message, fields) for name, message, fields in emitted if name == "tool_output"]
    assert [message for message, _ in output[:2]] == ["first", "second"]
    assert [fields["chunk"] for _, fields in output[2:4]] == [1, 2]
    assert output[-1][0] == "partial"
    assert b"first\rsecond\n" + b"x" * 8001 + b"\npartial" in transcript.read_bytes()

def test_tool_timeout_is_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config(tmp_path, timeout_seconds=0)
    store = Store(cfg)
    store.initialize()
    store.create("example", "https://example.test/item", job_id="job")
    assert store.claim_next("job")
    tool = executable(tmp_path / "slow-tool", "#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n")
    names: list[str] = []

    def capture_event(_logger: object, _level: int, name: str, _message: str, **_fields: object) -> None:
        names.append(name)

    monkeypatch.setattr("accession.core.event", capture_event)
    with pytest.raises(ToolError, match="timed out"):
        Worker(cfg, store).run_tool("job", 1, "test", "fake", [tool], cfg.logs_dir / "job-1.log")

    assert names == ["tool_started", "tool_timeout"]

def test_split_tool_lines_handles_crlf_and_partial_lines() -> None:
    lines, remaining = split_tool_lines(b"one\r\ntwo\rthree\npartial")
    assert lines == [b"one", b"two", b"three"]
    assert remaining == b"partial"
    assert split_tool_lines(remaining, final=True) == ([b"partial"], b"")

def test_attempt_log_retention(tmp_path: Path) -> None:
    cfg = config(tmp_path, log_retention_days=30)
    old = cfg.logs_dir / "old.log"
    recent = cfg.logs_dir / "recent.log"
    unrelated = cfg.logs_dir / "keep.txt"
    for path in (old, recent, unrelated):
        path.write_text("log")
    old_time = time.time() - 31 * 86400
    os.utime(old, (old_time, old_time))

    assert cfg.prune_logs() == 1
    assert not old.exists()
    assert recent.exists()
    assert unrelated.exists()

def test_provider_registry_classifies_urls_and_validates_entries() -> None:
    registry = registry_with(FakeProvider())
    assert registry.classify_url("https://example.test/item") == "example"
    with pytest.raises(ValueError, match="valid HTTP or HTTPS"):
        registry.classify_url("not-a-url")
    with pytest.raises(ValueError, match="not supported"):
        registry.classify_url("http://127.0.0.1/private")
    with pytest.raises(ValueError, match="not supported"):
        registry.classify_url("https://other.test/item")
    assert registry.auth_statuses(config(Path("/tmp"))) == [
        {
            "provider": "example",
            "label": "Example",
            "authenticated": False,
            "message": "Example is not configured",
        }
    ]

    class WrongVersion(FakeProvider):
        api_version = PLUGIN_API_VERSION + 1

    with pytest.raises(RuntimeError, match="API version"):
        registry_with(WrongVersion())
    with pytest.raises(RuntimeError, match="duplicate source provider"):
        registry_with(FakeProvider(), FakeProvider())


def test_provider_plan_is_persisted_and_preferred_over_defaults(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    original = FakeProvider(
        plan=SourcePlan(album_grouping="same_directory", default_review_mode="tracks"),
        files={"song.flac": b"audio"},
    )
    registry = registry_with(original)
    job = store.create("example", "https://example.test/item")
    claimed = store.claim_next()
    assert claimed
    worker = Worker(cfg, store, registry)
    monkeypatch_validate = pytest.MonkeyPatch()
    monkeypatch_validate.setattr("accession.core.validate_media", lambda *_args: None)
    try:
        worker.process(claimed)
    finally:
        monkeypatch_validate.undo()
    saved = store.get(str(job["id"]))
    assert saved["status"] == "needs_review"
    assert json.loads(str(saved["source_plan"]))["album_grouping"] == "same_directory"

    replacement = FakeProvider(plan=SourcePlan(album_grouping="all", default_review_mode="album"))
    assert job_plan(cfg, saved, registry_with(replacement)).default_review_mode == "tracks"
    assert job_plan(cfg, saved, registry_with(replacement)).album_grouping == "same_directory"


def test_worker_fails_job_when_provider_is_not_installed(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    job = store.create("missing", "https://example.test/item")
    claimed = store.claim_next()
    assert claimed
    Worker(cfg, store, registry_with()).process(claimed)
    result = store.get(str(job["id"]))
    assert result["status"] == "failed"
    assert "source provider is not installed: missing" in str(result["message"])


def test_provider_can_run_a_staged_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=False))
    store = Store(cfg)
    store.initialize()
    tool = executable(
        tmp_path / "stage-tool",
        "#!/usr/bin/env python3\nimport pathlib,sys\nout=pathlib.Path(sys.argv[1])\n"
        "p=out/'Artist'/'Song.flac'; p.parent.mkdir(parents=True); p.write_bytes(b'audio')\n",
    )

    class ToolProvider(FakeProvider):
        def stage(self, ctx, value: str) -> SourcePlan:
            ctx.run_tool("fetch", "example", [tool, str(ctx.output_dir)])
            return self.plan

    registry = registry_with(ToolProvider())
    job = store.create("example", "https://example.test/item")
    claimed = store.claim_next()
    assert claimed
    library = tmp_path / "library"
    monkeypatch.setenv("FAKE_LIBRARY", str(library))
    Worker(cfg, store, registry).process(claimed)
    assert store.get(str(job["id"]))["status"] == "complete"
    assert (library / "Song.flac").is_file()
    assert "stage=fetch tool=example finished status=0" in next(cfg.logs_dir.glob("*.log")).read_text()


def test_provider_metadata_fallback_imports_embedded_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    library = tmp_path / "fake-library"
    monkeypatch.setenv("FAKE_LIBRARY", str(library))
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    provider = FakeProvider(
        plan=SourcePlan(album_grouping="same_directory", embedded_metadata_fallback=True),
        files={"Artist/Album/01 Song.flac": b"audio"},
    )
    registry = registry_with(provider)
    job = store.create("example", "https://example.test/album/1")
    claimed = store.claim_next()
    assert claimed
    Worker(cfg, store, registry).process(claimed)
    assert store.get(str(job["id"]))["status"] == "complete"
    assert (library / "01 Song.flac").is_file()
    log = next(cfg.logs_dir.glob("*.log")).read_text()
    assert "BEET_ARGS -vv import -q" in log
    assert "BEET_ARGS -vv import -A -q" in log


def test_provider_album_grouping_and_fallback_use_same_directory_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    files = {"Artist/Album/01.flac": b"one", "Artist/Album/02.flac": b"two"}
    registry = registry_with(
        FakeProvider(
            plan=SourcePlan(album_grouping="same_directory", embedded_metadata_fallback=True),
            files=files,
        )
    )
    job = store.create("example", "https://example.test/album/417")
    claimed = store.claim_next()
    assert claimed
    worker = Worker(cfg, store, registry)
    monkeypatch.setattr("accession.core.validate_media", lambda *_args: None)
    commands: list[tuple[str, list[str]]] = []

    def run_beets(
        _job_id: str,
        _attempt: int,
        stage: str,
        command: list[str],
        _log: Path,
        _environment: dict[str, str] | None = None,
    ) -> None:
        commands.append((stage, command))
        if stage == "beets_metadata_fallback":
            destination = cfg.library_dir / "Artist" / "Album"
            destination.mkdir(parents=True)
            for source in (cfg.staging_dir / f"{job['id']}-1" / "downloads").rglob("*.flac"):
                source.rename(destination / source.name)

    monkeypatch.setattr(worker, "_run_beets", run_beets)
    worker.process(claimed)

    assert store.get(str(job["id"]))["status"] == "complete"
    assert [stage for stage, _command in commands] == ["beets_album_match", "beets_metadata_fallback"]
    for _stage, command in commands:
        assert command[command.index("-c") + 1] == str(BEETS_ALBUM_CONFIG)
    assert "-A" in commands[1][1]


def test_provider_without_fallback_retains_unmatched_media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_LIBRARY", str(tmp_path / "fake-library"))
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    registry = registry_with(FakeProvider(files={"Artist/Song.flac": b"audio"}))
    job = store.create("example", "https://example.test/item")
    claimed = store.claim_next()
    assert claimed
    Worker(cfg, store, registry).process(claimed)
    result = store.get(str(job["id"]))
    assert result["status"] == "needs_review"
    assert list(cfg.rejected_dir.rglob("*.flac"))
    assert "BEET_ARGS -vv import -q" in next(cfg.logs_dir.glob("*.log")).read_text()


def test_manual_provider_job_waits_for_metadata_then_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_LIBRARY", str(tmp_path / "fake-library"))
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    provider = FakeProvider(files={"Uploader/Song.flac": b"audio"})
    registry = registry_with(provider)
    job = store.create("example", "https://example.test/track", manual=True)
    first = store.claim_next()
    assert first
    Worker(cfg, store, registry).process(first)

    assert store.get(str(job["id"]))["status"] == "needs_review"
    assert not any("BEET_ARGS" in path.read_text() for path in cfg.logs_dir.glob("*.log"))
    store.import_review(
        str(job["id"]),
        {
            "mode": "tracks",
            "shared": {"artist": "Manual Artist", "album": "Rare Album", "year": "2026"},
            "tracks": [{"path": "Uploader/Song.flac", "title": "Manual Title", "track": "1"}],
        },
    )
    selected = store.claim_next()
    assert selected
    commands: list[list[str]] = []
    worker = Worker(cfg, store, registry)
    monkeypatch.setattr(worker, "run_tool", lambda *_args: None)

    def run_beets(
        _job_id: str,
        _attempt: int,
        _stage: str,
        command: list[str],
        _log: Path,
        _environment: dict[str, str] | None = None,
    ) -> None:
        commands.append(command)
        destination = cfg.library_dir / "Manual Artist" / "Manual Title"
        destination.mkdir(parents=True)
        staged = cfg.staging_dir / f"{job['id']}-2" / "downloads"
        for source in staged.rglob("*.flac"):
            source.rename(destination / source.name)

    monkeypatch.setattr(worker, "_run_beets", run_beets)
    worker.process(selected)

    assert store.get(str(job["id"]))["status"] == "complete"
    assert "-A" in commands[0]
    assert commands[0][commands[0].index("-c") + 1] == str(BEETS_EMBEDDED_CONFIG)
    assert "--search-id" not in commands[0]


def test_review_requested_multi_file_job_pauses_before_beets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    files = {"01.flac": b"one", "02.flac": b"two"}
    registry = registry_with(FakeProvider(files=files))
    job = store.create("example", "https://example.test/playlist", manual=True)
    claimed = store.claim_next()
    assert claimed
    Worker(cfg, store, registry).process(claimed)

    result = store.get(str(job["id"]))
    assert result["status"] == "needs_review"
    assert len(list(cfg.rejected_dir.rglob("*.flac"))) == 2


def test_selected_match_does_not_call_provider_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_LIBRARY", str(tmp_path / "fake-library"))
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    provider = FakeProvider(files={"song.flac": b"audio"})
    registry = registry_with(provider)
    job = store.create("example", "https://example.test/item", manual=True)
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Review metadata before import")
    downloads = cfg.rejected_dir / f"{job['id']}-1" / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "song.flac").write_bytes(b"audio")

    recording_id = "12345678-1234-4234-8234-123456789abc"
    store.select_match(str(job["id"]), recording_id)
    selected = store.claim_next()
    assert selected and selected["recording_id"] == recording_id
    commands: list[list[str]] = []
    worker = Worker(cfg, store, registry)
    monkeypatch.setattr("accession.core.validate_media", lambda *_args: None)

    def run_tool(
        _job_id: str,
        _attempt: int,
        _stage: str,
        _tool: str,
        command: list[str],
        _log: Path,
        _environment: dict[str, str] | None = None,
    ) -> None:
        commands.append(command)
        destination = tmp_path / "fake-library"
        destination.mkdir(exist_ok=True)
        source = next((cfg.staging_dir / f"{job['id']}-2" / "downloads").rglob("*.flac"))
        source.rename(destination / source.name)

    monkeypatch.setattr(worker, "run_tool", run_tool)
    worker.process(selected)

    assert store.get(str(job["id"]))["status"] == "complete"
    assert provider.stage_calls == 0
    assert any("accession.beets_bridge" in command for command in commands)
    assert not (cfg.rejected_dir / f"{job['id']}-1").exists()


def test_provider_album_completes_when_one_track_already_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    files = {f"{number:02d}.flac": str(number).encode() for number in range(1, 14)}
    registry = registry_with(
        FakeProvider(
            plan=SourcePlan(album_grouping="same_directory", embedded_metadata_fallback=True),
            files=files,
        )
    )
    job = store.create("example", "https://example.test/album/413511287")
    claimed = store.claim_next()
    assert claimed
    worker = Worker(cfg, store, registry)
    monkeypatch.setattr("accession.core.validate_media", lambda *_args: None)

    calls = 0

    def run_beets(*_args) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return
        root = cfg.staging_dir / f"{job['id']}-1" / "downloads"
        destination = cfg.library_dir / "Artist" / "Album"
        destination.mkdir(parents=True)
        for source in root.glob("*.flac"):
            if source.name != "02.flac":
                source.rename(destination / source.name)

    existing = cfg.library_dir / "Artist" / "Album (Edit)" / "track.flac"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"2")
    monkeypatch.setattr(worker, "_run_beets", run_beets)
    monkeypatch.setattr(
        "accession.core.existing_duplicates",
        lambda *_args: [
            {
                "source_path": "02.flac",
                "beets_item_id": 175,
                "path": str(existing),
                "title": "Track (Edit)",
                "artist": "Artist",
                "album": "Album",
                "albumartist": "Artist",
                "mb_trackid": "",
                "mb_albumid": "",
                "format": "FLAC",
            }
        ],
    )

    worker.process(claimed)

    result = store.get(str(job["id"]))
    assert result["status"] == "complete"
    assert result["output_count"] == 1
    assert store.outputs(str(job["id"]))[0]["beets_item_id"] == 175
    assert len(list(cfg.library_dir.rglob("*.flac"))) == 13
    assert store.diagnosis(str(job["id"]))["warnings"] == []


def test_worker_purge_rolls_back_every_import_attempt_before_forgetting_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path)
    store = Store(cfg)
    store.initialize()
    job = store.create("example", "https://example.test/album/1")
    assert store.claim_next()
    store.set_status(str(job["id"]), "failed", "try again")
    assert store.retry(str(job["id"]))
    assert store.claim_next()
    store.set_status(str(job["id"]), "complete", "done")
    worker = Worker(cfg, store, registry_with(FakeProvider()))
    attempts: list[int] = []
    monkeypatch.setattr(worker, "_rollback_beets", lambda _job_id, attempt: attempts.append(attempt))

    worker.purge(str(job["id"]))

    assert attempts == [1, 2]
    with pytest.raises(KeyError):
        store.get(str(job["id"]))


def test_one_shot_ingest_copies_zip_and_claims_its_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = executable(tmp_path / "tool", "#!/bin/sh\nexit 0\n")
    cfg = config(tmp_path, beet_bin=tool, ffprobe_bin=tool)
    archive = tmp_path / "album.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("song.flac", b"audio")

    def complete_job(self: Worker, job: dict[str, object]) -> None:
        self.store.complete(str(job["id"]), "Imported")

    monkeypatch.setattr(Worker, "process", complete_job)
    result = ingest(str(archive), cfg, registry=registry_with())

    assert result["status"] == "complete"
    assert result["kind"] == "archive"
    assert str(result["input"]).startswith(str(cfg.uploads_dir))


def test_one_shot_manual_provider_import_resumes_with_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "fake-library"
    monkeypatch.setenv("FAKE_LIBRARY", str(library))
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    registry = registry_with(FakeProvider(files={"Uploader/Song.flac": b"audio"}))
    run_tool = Worker.run_tool

    def skip_review_metadata(self, job_id, attempt, stage, tool, command, log_file, environment=None):
        if stage != "apply_review_metadata":
            return run_tool(self, job_id, attempt, stage, tool, command, log_file, environment)

    monkeypatch.setattr(Worker, "run_tool", skip_review_metadata)

    result = ingest(
        "https://example.test/track",
        cfg,
        metadata={"artist": "Manual Artist", "title": "Manual Title"},
        registry=registry,
    )

    assert result["status"] == "complete"
    assert result["attempts"] == 2
    assert (library / "Song.flac").is_file()
    logs = "\n".join(path.read_text() for path in cfg.logs_dir.glob("*.log"))
    assert str(BEETS_EMBEDDED_CONFIG) in logs
    assert " -s " in logs


def test_validate_media_enforces_staged_size_and_count_limits(tmp_path: Path) -> None:
    cfg = config(tmp_path, max_archive_files=1)
    root = tmp_path / "staged"
    root.mkdir()
    (root / "one.flac").write_bytes(b"one")
    (root / "two.flac").write_bytes(b"two")
    with pytest.raises(RejectedError, match="too many files"):
        validate_media(cfg, root)

    small = config(tmp_path / "small", max_expanded_bytes=3)
    root2 = tmp_path / "staged2"
    root2.mkdir()
    (root2 / "song.flac").write_bytes(b"four")
    with pytest.raises(RejectedError, match="exceeds size limit"):
        validate_media(small, root2)


@pytest.mark.parametrize(("error", "expected"), [
    (NeedsReviewError("Review required"), "needs_review"),
    (RejectedError("Rejected input"), "rejected"),
    (RuntimeError("Import failed"), "failed"),
])
@pytest.mark.parametrize("protected_manifest", [False, True])
def test_mixed_import_failure_preserves_shared_media_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception, expected: str, protected_manifest: bool
) -> None:
    cfg = config(tmp_path, **fake_tools(tmp_path, beet_fallback_only=True))
    store = Store(cfg)
    store.initialize()
    user = str(store.oidc_user("https://auth.test", "alice")["id"])
    shared = {"beets_item_id": 1, "path": str(cfg.library_dir / "existing.flac"), "title": "Existing"}
    Path(shared["path"]).write_bytes(b"shared")
    first = str(store.create("archive", "first.zip", user_id=user)["id"])
    assert store.claim_next(first)
    store.record_reused(first, [shared])
    assert store.complete(first, "Imported")
    job_id = str(store.create("example", "https://example.test/album", user_id=user)["id"])
    claimed = store.claim_next(job_id)
    assert claimed
    new = {"beets_item_id": 2, "path": str(cfg.library_dir / "new.flac"), "title": "New"}
    worker = Worker(cfg, store, registry_with(FakeProvider()))
    monkeypatch.setattr("accession.core.validate_media", lambda *_args: None)
    monkeypatch.setattr(worker, "run_tool", lambda *_args: None)

    def fail_import(*_args):
        store.record_reused(job_id, [shared])
        Path(new["path"]).write_bytes(b"new")
        manifest = cfg.output_events_dir / f"{job_id}-1.jsonl"
        records = [new, shared] if protected_manifest else [new]
        manifest.write_text("".join(json.dumps(record) + "\n" for record in records))
        store.record_outputs(job_id, manifest)
        raise error

    def rollback_command(command, **_kwargs):
        assert not protected_manifest
        assert json.loads(Path(command[-1]).read_text())["beets_item_id"] == 2
        Path(new["path"]).unlink()
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"removed": [2], "absent": [], "conflicts": []}), stderr="",
        )

    monkeypatch.setattr(worker, "_run_beets", fail_import)
    monkeypatch.setattr("accession.core.subprocess.run", rollback_command)
    worker.process(claimed)
    assert store.get(job_id)["status"] == ("failed" if protected_manifest else expected)
    assert Path(shared["path"]).read_bytes() == b"shared"
    assert Path(new["path"]).exists() == protected_manifest
    assert len(store.collection(user)) == 1
    assert [record["beets_item_id"] for record in store.outputs(job_id)] == ([1, 2] if protected_manifest else [1])
    assert (cfg.rejected_dir / f"{job_id}-1").is_dir()
