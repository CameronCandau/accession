import asyncio
import json
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from accession.app import LOG_TAIL_BYTES, create_app, parse_candidate_results, read_log_tail, templates
from accession.core import Config
from accession.plugins import PLUGIN_API_VERSION, AuthStatus, ProviderRegistry, SourcePlan


class ExampleProvider:
    api_version = PLUGIN_API_VERSION
    id = "example"
    label = "Example"
    accepts_url = True

    def default_plan(self, config):
        return SourcePlan(album_grouping="none", default_review_mode="tracks")

    def initialize(self, config):
        pass

    def validate(self, config):
        pass

    def supports_url(self, value):
        return urlparse(value).hostname == "example.test"

    def auth_status(self, config):
        return AuthStatus(False, "Example is not configured")

    def stage(self, ctx, value):
        raise AssertionError("stage should not run in route tests")


def example_registry() -> ProviderRegistry:
    from accession.plugins import ArchiveProvider, LocalProvider

    return ProviderRegistry([ArchiveProvider(), LocalProvider(), ExampleProvider()])


def test_health_and_validation(tmp_path: Path) -> None:
    app = create_app(Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config"))

    async def check() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/health")).json() == {"ok": True, "auth": []}
            assert (await client.get("/")).status_code == 200
            response = await client.post("/api/jobs/url", data={"url": "http://127.0.0.1/private"})
            assert response.status_code == 400
            response = await client.post("/api/jobs/url", data={"url": "https://example.test/item"})
            assert response.status_code == 400
            response = await client.post("/api/jobs/archive", files={"archive": ("bad.txt", b"nope", "text/plain")})
            assert response.status_code == 400

    asyncio.run(check())

    configured = create_app(
        Config(data_dir=tmp_path / "data2", config_dir=tmp_path / "config2"),
        registry=example_registry(),
    )

    async def check_configured() -> None:
        transport = httpx.ASGITransport(app=configured)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            health = (await client.get("/health")).json()
            assert health == {
                "ok": True,
                "auth": [
                    {
                        "provider": "example",
                        "label": "Example",
                        "authenticated": False,
                        "message": "Example is not configured",
                    }
                ],
            }
            page = (await client.get("/")).text
            assert "Example is not configured" in page
            assert "https://..." in page
            response = await client.post(
                "/api/jobs/url",
                data={"url": "https://example.test/item", "manual": "true"},
                follow_redirects=False,
            )
            assert response.status_code == 303

    asyncio.run(check_configured())
    assert configured.state.store.list()[0]["manual"] == 1


def test_candidate_output_validation() -> None:
    with pytest.raises(RuntimeError, match="invalid output"):
        parse_candidate_results("not json")
    with pytest.raises(RuntimeError, match="invalid source"):
        parse_candidate_results('{"source": [], "candidates": []}')
    with pytest.raises(RuntimeError, match="invalid candidates"):
        parse_candidate_results('{"source": {}, "candidates": [{}]}')


def test_main_page_styles_job_statuses_and_actions() -> None:
    jobs = [
        {
            "id": status,
            "kind": "example",
            "manual": False,
            "source_name": status,
            "status": status,
            "attempts": 1,
            "message": status,
            "output_count": 1 if status == "complete" else 0,
            "reviewable": status == "needs_review",
        }
        for status in ("needs_review", "failed", "running", "complete")
    ]
    jobs_html = templates.env.get_template("jobs.html").render(jobs=jobs)
    index_html = templates.env.get_template("index.html").render(
        jobs=[], auth=[], url_providers=[{"id": "example", "label": "Example"}]
    )

    assert 'class="job-attention"' in jobs_html
    assert 'class="job-failed"' in jobs_html
    assert 'class="status status-attention">needs review</span>' in jobs_html
    assert 'class="status status-failed">failed</span>' in jobs_html
    assert 'class="status status-running">running</span>' in jobs_html
    assert 'class="status status-complete">complete</span>' in jobs_html
    assert 'class="button attention"' in jobs_html
    assert 'class="danger"' in jobs_html
    assert 'action="/api/jobs/url"' in index_html
    assert 'action="/api/jobs/archive"' in index_html
    assert 'href="/#new-import"' in index_html


def test_home_identifies_imported_album_and_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    app = create_app(cfg)
    store = app.state.store
    store.create("example", "https://example.test/album/1", job_id="album-job")
    assert store.claim_next()
    manifest = cfg.output_events_dir / "album-job-1.jsonl"
    records = []
    for item_id, title in enumerate(("One", "Two"), 1):
        path = cfg.library_dir / "Artist" / "Album" / f"{item_id:02d} {title}.flac"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(title.encode())
        records.append(
            {
                "beets_item_id": item_id,
                "path": str(path),
                "title": title,
                "artist": "Artist",
                "album": "Album",
                "albumartist": "Artist",
                "mb_trackid": "",
                "mb_albumid": "",
                "format": "FLAC",
            }
        )
    manifest.write_text("".join(json.dumps(record) + "\n" for record in records))
    store.record_outputs("album-job", manifest)
    assert store.complete("album-job", "Imported")
    monkeypatch.setattr(store, "outputs", lambda *_args: pytest.fail("home performed an output query per job"))

    async def check() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/")
            assert "Artist — Album" in response.text
            assert "2 tracks" in response.text
            assert "album-job" in response.text

    asyncio.run(check())


def test_log_tail_is_bounded(tmp_path: Path) -> None:
    log = tmp_path / "attempt.log"
    log.write_bytes(b"old\n" + b"x" * LOG_TAIL_BYTES)
    tail = read_log_tail(log)
    assert tail.startswith("[earlier output omitted]\n")
    assert "old" not in tail


def test_readiness_tracks_startup_validation_and_worker(tmp_path: Path) -> None:
    tool = tmp_path / "tool"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o700)
    cfg = Config(
        data_dir=tmp_path / "data",
        config_dir=tmp_path / "config",
        beet_bin=str(tool),
        ffprobe_bin=str(tool),
    )
    cfg.initialize()
    (cfg.config_dir / "beets" / "config.yaml").write_text("directory: /data/library\n")
    app = create_app(cfg)

    async def check() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/health/ready")).status_code == 503
            async with app.router.lifespan_context(app):
                assert (await client.get("/health/ready")).json() == {"ok": True}

    asyncio.run(check())


def test_initialization_installs_defaults_without_overwriting_changes(tmp_path: Path) -> None:
    cfg = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    cfg.initialize()
    beets_config = cfg.config_dir / "beets" / "config.yaml"
    assert f'library: "{cfg.beets_database.resolve()}"' in beets_config.read_text()
    beets_config.write_text("plugins: hook\n")
    cfg.initialize()
    assert "plugins: hook accession" in beets_config.read_text()
    assert "pluginpath:" in beets_config.read_text()
    beets_config.write_text(
        "pluginpath: [\"/app/beetsplug\"]\n"
        "plugins: hook anteroom\n"
        "hook:\n"
        "  hooks:\n"
        "    - event: before_item_moved\n"
        "      command: 'python -m anteroom.beets_bridge copy-cover \"{source}\" \"{destination}\"'\n"
    )
    cfg.initialize()
    migrated = beets_config.read_text()
    assert "plugins: hook accession" in migrated
    assert "python -m accession.beets_bridge" in migrated
    assert "anteroom" not in migrated
    beets_config.write_text("custom: true\n")
    cfg.initialize()
    assert beets_config.read_text() == "custom: true\n"


def test_review_search_and_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    app = create_app(cfg)
    store = app.state.store
    job = store.create("example", "https://example.test/item")
    claimed = store.claim_next()
    assert claimed
    store.set_status(str(job["id"]), "needs_review", "Choose a match")
    audio = cfg.rejected_dir / f"{job['id']}-1" / "downloads" / "song.opus"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"audio")
    recording_id = "12345678-1234-4234-8234-123456789abc"

    monkeypatch.setattr(
        "accession.app.load_candidates",
        lambda *_args: {
            "source": {"artist": "Old Artist", "title": "Old Title"},
            "recommendation": "none",
            "candidates": [
                {
                    "recording_id": recording_id,
                    "artist": "New Artist",
                    "title": "New Title",
                    "album": "Album",
                    "year": 2026,
                    "similarity": 92.5,
                    "penalties": ["title"],
                    "url": f"https://musicbrainz.org/recording/{recording_id}",
                }
            ],
        },
    )

    async def check() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"/jobs/{job['id']}/review")
            assert response.status_code == 200
            assert "New Artist" in response.text
            assert "92.5% similarity" in response.text
            response = await client.post(
                f"/api/jobs/{job['id']}/match",
                data={"recording_id": f"https://musicbrainz.org/recording/{recording_id}"},
                follow_redirects=False,
            )
            assert response.status_code == 303

    asyncio.run(check())
    selected = store.get(str(job["id"]))
    assert selected["status"] == "queued"
    assert selected["recording_id"] == recording_id


def test_review_previews_media_and_accepts_manual_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    app = create_app(cfg)
    store = app.state.store
    job = store.create("example", "https://example.test/item")
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Choose a match")
    downloads = cfg.rejected_dir / f"{job['id']}-1" / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "song.opus").write_bytes(b"audio")
    (downloads / "cover.png").write_bytes(b"cover")
    monkeypatch.setattr(
        "accession.app.load_embedded_metadata",
        lambda *_args: {"artist": "Embedded Artist", "title": "Embedded Title"},
    )
    monkeypatch.setattr(
        "accession.app.load_candidates",
        lambda *_args: {"source": {}, "candidates": []},
    )

    async def check() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"/jobs/{job['id']}/review")
            assert response.status_code == 200
            assert "Embedded Artist" in response.text
            assert f'/jobs/{job["id"]}/media' in response.text
            assert f'/jobs/{job["id"]}/cover' in response.text
            assert (await client.get(f"/jobs/{job['id']}/media")).content == b"audio"
            assert (await client.get(f"/jobs/{job['id']}/cover")).content == b"cover"
            response = await client.post(
                f"/api/jobs/{job['id']}/review",
                data={
                    "mode": "tracks",
                    "artist": "Manual Artist",
                    "track_path": "song.opus",
                    "track_title": "Manual Title",
                    "track_artist": "",
                },
                follow_redirects=False,
            )
            assert response.status_code == 303

    asyncio.run(check())
    queued = store.get(str(job["id"]))
    assert queued["status"] == "queued"
    assert queued["review_action"] == "review_import"


def test_job_details_shows_retained_media_and_attempt_log(tmp_path: Path) -> None:
    cfg = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    app = create_app(cfg)
    store = app.state.store
    job = store.create("example", "https://example.test/item")
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Choose a match")
    audio = cfg.rejected_dir / f"{job['id']}-1" / "downloads" / "song.opus"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"audio")
    log = cfg.logs_dir / f"{job['id']}-1.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("staged song\n")

    async def check() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"/jobs/{job['id']}")
            assert response.status_code == 200
            assert "Attempt 1" in response.text
            assert "staged song" in response.text
            assert f"rejected/{job['id']}-1/downloads/song.opus" in response.text

    asyncio.run(check())


def test_purge_endpoint_removes_stopped_job(tmp_path: Path) -> None:
    cfg = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    app = create_app(cfg)
    store = app.state.store
    job = store.create("example", "https://example.test/private")
    store.set_status(str(job["id"]), "failed", "Failed")

    async def check() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(f"/api/jobs/{job['id']}/purge", follow_redirects=False)
            assert response.status_code == 303

    asyncio.run(check())
    with pytest.raises(KeyError):
        store.get(str(job["id"]))


def test_review_errors_are_recoverable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    app = create_app(cfg)
    store = app.state.store
    job = store.create("example", "https://example.test/item")
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Choose a match")
    audio = cfg.rejected_dir / f"{job['id']}-1" / "downloads" / "song.opus"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"audio")
    def fail_candidates(*_args):
        raise RuntimeError("offline")

    monkeypatch.setattr("accession.app.load_candidates", fail_candidates)

    async def check() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"/jobs/{job['id']}/review")
            assert response.status_code == 200
            assert "Candidate search failed" in response.text
            assert "offline" in response.text

            response = await client.post(
                f"/api/jobs/{job['id']}/match",
                data={"recording_id": "not-a-recording-id"},
                follow_redirects=False,
            )
            assert response.status_code == 409

    asyncio.run(check())
    assert store.get(str(job["id"]))["status"] == "needs_review"


def test_album_review_searches_and_selects_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    app = create_app(cfg)
    store = app.state.store
    job = store.create("archive", str(cfg.uploads_dir / "album.zip"))
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Choose a release")
    downloads = cfg.rejected_dir / f"{job['id']}-1" / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "01.flac").write_bytes(b"one")
    (downloads / "02.flac").write_bytes(b"two")
    (downloads / "cover.jpg").write_bytes(b"album cover")
    release_id = "12345678-1234-4234-8234-123456789abc"
    monkeypatch.setattr(
        "accession.app.load_album_candidates",
        lambda *_args: {
            "source": {"artist": "Old Artist", "album": "Old Album"},
            "candidates": [
                {
                    "release_id": release_id,
                    "artist": "New Artist",
                    "album": "New Album",
                    "year": 2026,
                    "country": "US",
                    "tracks": 2,
                    "matched_tracks": 2,
                    "similarity": 98.0,
                    "penalties": [],
                    "url": f"https://musicbrainz.org/release/{release_id}",
                }
            ],
        },
    )

    async def check() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"/jobs/{job['id']}/review")
            assert response.status_code == 200
            assert f'src="/jobs/{job["id"]}/cover"' in response.text
            assert (await client.get(f"/jobs/{job['id']}/cover")).content == b"album cover"
            assert f'src="/jobs/{job["id"]}/cover"' in (await client.get(f"/jobs/{job['id']}")).text
            assert "New Album" in response.text
            assert "2/2 tracks" in response.text
            response = await client.post(
                f"/api/jobs/{job['id']}/release",
                data={"release_id": f"https://musicbrainz.org/release/{release_id}"},
                follow_redirects=False,
            )
            assert response.status_code == 303

    asyncio.run(check())
    selected = store.get(str(job["id"]))
    assert selected["status"] == "queued"
    assert selected["release_id"] == release_id


def test_playlist_review_accepts_shared_metadata_and_track_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    app = create_app(cfg)
    store = app.state.store
    job = store.create(
        "example",
        "https://example.test/playlist",
        manual=True,
        source_plan={"album_grouping": "none", "default_review_mode": "tracks"},
    )
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Review metadata before import")
    downloads = cfg.rejected_dir / f"{job['id']}-1" / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "01.opus").write_bytes(b"one")
    (downloads / "02.opus").write_bytes(b"two")
    monkeypatch.setattr(
        "accession.app.load_embedded_metadata_list",
        lambda *_args: [
            {"path": "01.opus", "artist": "Shared Artist", "title": "One", "year": 20110427, "track": 1},
            {"path": "02.opus", "artist": "Shared Artist", "title": "Two", "year": 20110427, "track": 2},
        ],
    )
    monkeypatch.setattr(
        "accession.app.load_album_candidates",
        lambda *_args: {"source": {}, "candidates": []},
    )

    async def check() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"/jobs/{job['id']}/review")
            assert response.status_code == 200
            assert "Independent tracks" in response.text
            assert "Shared Artist" in response.text
            assert "drag-handle" in response.text
            assert 'name="track_number"' not in response.text
            assert "01.opus" in response.text
            assert 'id="split-titles"' in response.text
            assert "Extract artists from titles" in response.text
            assert 'id="artist-side"' in response.text
            assert "Track artist (default)" in response.text
            assert 'id="split-status"' in response.text
            assert 'name="year" type="number" min="1" max="9999" value="2011"' in response.text
            assert "Advanced: use a MusicBrainz release ID" in response.text
            response = await client.post(
                f"/api/jobs/{job['id']}/review",
                data={
                    "mode": "tracks",
                    "artist": "Shared Artist",
                    "year": "20110427",
                    "track_path": ["02.opus", "01.opus"],
                    "track_title": ["Two", "One"],
                    "track_artist": ["Guest Artist", ""],
                },
                follow_redirects=False,
            )
            assert response.status_code == 303

    asyncio.run(check())
    queued = store.get(str(job["id"]))
    assert queued["review_action"] == "review_import"
    payload = json.loads(str(queued["review_payload"]))
    assert payload["mode"] == "tracks"
    assert [track["path"] for track in payload["tracks"]] == ["02.opus", "01.opus"]
    assert [track["track"] for track in payload["tracks"]] == ["1", "2"]
    assert payload["tracks"][0]["artist"] == "Guest Artist"
    assert payload["shared"]["year"] == "2011"


def test_manual_review_edits_metadata_and_replaces_cover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Config(data_dir=tmp_path / "data", config_dir=tmp_path / "config")
    app = create_app(cfg)
    store = app.state.store
    job = store.create("example", "https://example.test/track", manual=True)
    assert store.claim_next()
    store.set_status(str(job["id"]), "needs_review", "Review metadata before import")
    downloads = cfg.rejected_dir / f"{job['id']}-1" / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "song.opus").write_bytes(b"audio")
    (downloads / "cover.png").write_bytes(b"old-cover")
    monkeypatch.setattr(
        "accession.app.load_embedded_metadata",
        lambda *_args: {"artist": "Embedded Artist", "title": "Embedded Title"},
    )
    monkeypatch.setattr("accession.core.validate_cover", lambda *_args: None)

    async def check() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"/jobs/{job['id']}/review")
            assert response.status_code == 200
            assert "Import with reviewed metadata" in response.text
            assert "Embedded Artist" in response.text
            response = await client.post(
                f"/api/jobs/{job['id']}/review",
                data={
                    "mode": "tracks",
                    "artist": "Manual Artist",
                    "album": "Rare Album",
                    "year": "2026",
                    "track_path": "song.opus",
                    "track_title": "Manual Title",
                    "track_artist": "",
                },
                files={"cover": ("my-cover.jpg", b"new-cover", "image/jpeg")},
                follow_redirects=False,
            )
            assert response.status_code == 303

    asyncio.run(check())
    queued = store.get(str(job["id"]))
    assert queued["status"] == "queued"
    assert queued["review_action"] == "review_import"
    assert '"artist": "Manual Artist"' in str(queued["review_payload"])
    assert (downloads / "cover.jpg").read_bytes() == b"new-cover"
    assert not (downloads / "cover.png").exists()
