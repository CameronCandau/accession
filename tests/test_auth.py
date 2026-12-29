import asyncio
import base64
import hashlib
import json
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import Request
from itsdangerous import TimestampSigner
from joserfc import jwt
from joserfc.jwk import RSAKey

from accession.app import create_app
from accession.auth import SESSION_SECONDS
from accession.state import Config

ORIGIN = "https://accession.test"
ISSUER = "https://auth.test"


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        data_dir=tmp_path / "data",
        config_dir=tmp_path / "config",
        oidc_issuer=ISSUER,
        oidc_client_id="accession",
        oidc_client_secret="test-client-secret",
        session_secret="test-session-secret-for-fixtures-only",
        public_url=ORIGIN,
    )


def session_cookie(config: Config, user_id: str, expires_at: int | None = None) -> str:
    value = {"user_id": user_id, "expires_at": expires_at if expires_at is not None else int(time.time()) + 1000}
    return TimestampSigner(config.session_secret).sign(base64.b64encode(json.dumps(value).encode())).decode()


@pytest.mark.parametrize(
    "change",
    [
        {"oidc_client_id": ""},
        {"oidc_client_secret": ""},
        {"session_secret": ""},
        {"public_url": ""},
        {"oidc_issuer": ""},
        {"session_secret": "short"},
        {"oidc_issuer": "http://auth.test"},
        {"public_url": "http://accession.test"},
        {"public_url": ORIGIN + "/prefix"},
        {"public_url": "https://user:password@accession.test"},
        {"oidc_issuer": ISSUER + "?secret=value"},
    ],
)
def test_partial_or_unsafe_configuration_fails_closed(config: Config, change: dict) -> None:
    with pytest.raises(ValueError):
        create_app(replace(config, **change))


def test_authentication_ownership_attribution_and_csrf(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(config)
    store = app.state.store
    alice = str(store.oidc_user(ISSUER, "alice")["id"])
    bob = str(store.oidc_user(ISSUER, "bob")["id"])
    own = str(store.create("archive", "alice.zip", user_id=alice)["id"])
    other = str(store.create("archive", "bob.zip", user_id=bob)["id"])
    legacy = str(store.create("archive", "legacy.zip")["id"])
    monkeypatch.setattr(app.state.registry, "classify_url", lambda _value: "example")

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            assert (await client.get("/health")).status_code == 200
            assert (await client.get("/api/jobs")).status_code == 401
            assert (await client.get("/")).headers["location"] == "/auth/login"
            assert (await client.get("/jobs-fragment", headers={"HX-Request": "true"})).headers["hx-redirect"]
            assert (await client.post("/api/jobs/archive", files={"archive": ("a.zip", b"zip")})).status_code == 401
            client.cookies.set("__Host-accession", session_cookie(config, alice), domain="accession.test", path="/")
            assert (await client.get("/api/me")).json() == {"id": alice}
            assert (await client.get("/api/me")).headers["cache-control"] == "no-store"
            assert [job["id"] for job in (await client.get("/api/jobs")).json()["jobs"]] == [own]
            page = (await client.get("/")).text
            assert own in page and other not in page and legacy not in page
            assert "My Collection" in page and "Purge" not in page
            for job_id in (other, legacy):
                for path in (
                    f"/api/jobs/{job_id}",
                    f"/api/jobs/{job_id}/diagnosis",
                    f"/jobs/{job_id}",
                    f"/jobs/{job_id}/review",
                    f"/jobs/{job_id}/media",
                    f"/jobs/{job_id}/cover",
                ):
                    assert (await client.get(path)).status_code == 404, path
                for action in ("cancel", "retry", "restart", "purge", "match", "release", "review"):
                    response = await client.post(f"/api/jobs/{job_id}/{action}", headers={"Origin": ORIGIN})
                    assert response.status_code == 404, action
            for headers in (
                {},
                {"Origin": "https://evil.test"},
                {"Origin": "https://sibling.accession.test"},
                {"Origin": "null"},
                {"Referer": "https://evil.test/page"},
            ):
                assert (await client.post(f"/api/jobs/{own}/cancel", headers=headers)).status_code == 403
            assert (await client.post(f"/api/jobs/{own}/purge", headers={"Origin": ORIGIN})).status_code == 403
            response = await client.post(
                "/api/jobs/archive",
                headers={"Origin": ORIGIN},
                files={"archive": ("a.zip", b"zip")},
                data={"user_id": bob},
            )
            assert response.status_code == 303
            response = await client.post(
                "/api/jobs/url", headers={"Origin": ORIGIN}, data={"url": "https://source.test/album", "user_id": bob}
            )
            assert response.status_code == 303
            jobs = (await client.get("/api/jobs")).json()["jobs"]
            assert len(jobs) == 3 and all(job["user_id"] == alice for job in jobs)
            assert (await client.post(f"/api/jobs/{own}/cancel", headers={"Referer": ORIGIN + "/"})).status_code == 303
            assert (await client.post("/auth/logout", headers={"Origin": ORIGIN})).status_code == 303
            assert (await client.get("/api/jobs")).status_code == 401
            for cookie in (
                session_cookie(config, alice, 1),
                session_cookie(config, "missing"),
                session_cookie(config, alice) + "tampered",
            ):
                client.cookies.set("__Host-accession", cookie, domain="accession.test", path="/")
                assert (await client.get("/api/jobs")).status_code == 401

    asyncio.run(check())


def test_collection_routes_are_personal_and_do_not_delete_files(config: Config) -> None:
    app = create_app(config)
    store = app.state.store
    alice = str(store.oidc_user(ISSUER, "alice")["id"])
    bob = str(store.oidc_user(ISSUER, "bob")["id"])
    path = config.library_dir / "song.flac"
    path.write_bytes(b"audio")
    job_id = str(store.create("archive", "a.zip", user_id=alice)["id"])
    assert store.claim_next(job_id)
    store.record_reused(job_id, [{"beets_item_id": 1, "path": str(path), "title": "Song"}])
    assert store.complete(job_id, "Done")
    entry_id = str(store.collection(alice)[0]["id"])
    store.add_to_collection(bob, entry_id)

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
        ) as client:
            client.cookies.set("__Host-accession", session_cookie(config, alice), domain="accession.test", path="/")
            assert len((await client.get("/api/collection")).json()["entries"]) == 1
            assert "Song" in (await client.get("/collection")).text
            assert (await client.post(f"/api/collection/{entry_id}/remove")).status_code == 303
            assert (await client.get("/api/collection")).json() == {"entries": []}
            assert (await client.post(f"/api/collection/{entry_id}")).status_code == 303
            assert len((await client.get("/api/collection")).json()["entries"]) == 1
            assert (await client.post("/api/collection/missing")).status_code == 404

    asyncio.run(check())
    assert path.read_bytes() == b"audio"
    assert store.get(job_id)["user_id"] == alice
    assert len(store.collection(bob)) == 1


@pytest.fixture(scope="module")
def signing_key():
    return RSAKey.generate_key(2048, parameters={"kid": "test-provider"})


@pytest.mark.parametrize("failure", [None, "state", "nonce", "issuer", "audience", "expired", "signature", "no_token"])
def test_oidc_authorization_code_flow_validates_provider_tokens(config: Config, signing_key, failure) -> None:
    app = create_app(config)
    authorize_params = {}

    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": ISSUER + "/authorize",
                    "token_endpoint": ISSUER + "/token",
                    "jwks_uri": ISSUER + "/jwks",
                    "id_token_signing_alg_values_supported": ["RS256"],
                },
            )
        if request.url.path == "/jwks":
            return httpx.Response(200, json={"keys": [signing_key.as_dict(private=False)]})
        assert request.url.path == "/token"
        body = parse_qs(request.content.decode())
        assert body["code"] == ["test-code"]
        assert body["redirect_uri"] == [ORIGIN + "/auth/callback"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(body["code_verifier"][0].encode()).digest()).rstrip(b"=")
        assert challenge.decode() == authorize_params["code_challenge"][0]
        claims = {
            "iss": ISSUER,
            "sub": "alice",
            "aud": "accession",
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
            "nonce": authorize_params["nonce"][0],
        }
        if failure in {"nonce", "issuer", "audience"}:
            claims[{"nonce": "nonce", "issuer": "iss", "audience": "aud"}[failure]] = "wrong"
        if failure == "expired":
            claims["exp"] = int(time.time()) - 3600
        key = RSAKey.generate_key(2048, parameters={"kid": "test-provider"}) if failure == "signature" else signing_key
        token = jwt.encode({"alg": "RS256", "kid": "test-provider"}, claims, key)
        response = {"access_token": "provider-access-token", "token_type": "Bearer", "id_token": token}
        if failure == "no_token":
            response.pop("id_token")
        return httpx.Response(200, json=response)

    app.state.oidc.client_kwargs["transport"] = httpx.MockTransport(provider)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            response = await client.get("/auth/login")
            assert response.status_code == 302
            authorize_params.update(parse_qs(urlsplit(response.headers["location"]).query))
            assert authorize_params["scope"] == ["openid"]
            assert authorize_params["code_challenge_method"] == ["S256"]
            assert authorize_params["redirect_uri"] == [ORIGIN + "/auth/callback"]
            cookie = response.headers["set-cookie"]
            assert "__Host-accession=" in cookie and "httponly" in cookie.lower() and "secure" in cookie.lower()
            assert "samesite=lax" in cookie.lower()
            state = "wrong-state" if failure == "state" else authorize_params["state"][0]
            response = await client.get("/auth/callback", params={"code": "test-code", "state": state})
            if failure:
                assert response.status_code == 400
                assert (await client.get("/api/me")).status_code == 401
                with app.state.store.connect() as connection:
                    assert connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
            else:
                assert response.status_code == 303
                user_id = (await client.get("/api/me")).json()["id"]
                assert app.state.store.user(user_id)["subject"] == "alice"
                cookie = client.cookies.get("__Host-accession")
                payload = json.loads(base64.b64decode(TimestampSigner(config.session_secret).unsign(cookie)))
                assert set(payload) == {"user_id", "expires_at"}
                assert 0 < payload["expires_at"] - time.time() <= SESSION_SECONDS
                replay = await client.get("/auth/callback", params={"code": "test-code", "state": state})
                assert replay.status_code == 400

    asyncio.run(check())


@pytest.mark.parametrize("failure", ["issuer", "http_endpoint", "unavailable"])
def test_login_rejects_invalid_discovery_and_provider_failures(config: Config, failure: str) -> None:
    app = create_app(config)

    def provider(request: httpx.Request) -> httpx.Response:
        if failure == "unavailable":
            raise httpx.ConnectError("private upstream error", request=request)
        return httpx.Response(
            200,
            json={
                "issuer": "https://wrong.test" if failure == "issuer" else ISSUER,
                "authorization_endpoint": ISSUER + "/authorize",
                "token_endpoint": "http://auth.test/token" if failure == "http_endpoint" else ISSUER + "/token",
                "jwks_uri": ISSUER + "/jwks",
            },
        )

    app.state.oidc.client_kwargs["transport"] = httpx.MockTransport(provider)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            response = await client.get("/auth/login")
            assert response.status_code == 503
            assert response.json() == {"detail": "identity provider unavailable"}
            assert (await client.get("/api/me")).status_code == 401

    asyncio.run(check())


def test_unauthenticated_upload_is_rejected_before_multipart_parsing(config: Config, monkeypatch: pytest.MonkeyPatch):
    app = create_app(config)

    def forbidden_form(*_args, **_kwargs):
        pytest.fail("unauthenticated requests must not parse or spool multipart bodies")

    monkeypatch.setattr(Request, "form", forbidden_form)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            response = await client.post("/api/jobs/archive", files={"archive": ("a.zip", b"zip")})
            assert response.status_code == 401

    asyncio.run(check())


@pytest.mark.parametrize("as_album", [True, False])
def test_job_details_show_collection_status_once_per_entry(config: Config, as_album: bool) -> None:
    app = create_app(config)
    store = app.state.store
    alice = str(store.oidc_user(ISSUER, "alice")["id"])
    bob = str(store.oidc_user(ISSUER, "bob")["id"])
    records = []
    for number, title in enumerate(("One", "Two"), 1):
        path = config.library_dir / f"{number}.flac"
        path.write_bytes(b"audio")
        records.append(
            {
                "beets_item_id": number,
                "beets_album_id": 10 if as_album else None,
                "path": str(path),
                "artist": "Artist",
                "title": title,
                "albumartist": "Artist",
                "album": "Album",
            }
        )
    job_id = str(store.create("archive", "album.zip", user_id=alice)["id"])
    assert store.claim_next(job_id)
    store.record_reused(job_id, records)
    assert store.complete(job_id, "Done")
    entries = store.collection(alice)
    assert len(entries) == (1 if as_album else 2)
    for entry in entries:
        store.add_to_collection(bob, str(entry["id"]))
    entry_id = str(entries[0]["id"])

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
        ) as client:
            client.cookies.set("__Host-accession", session_cookie(config, alice), domain="accession.test", path="/")
            response = await client.get(f"/jobs/{job_id}")
            assert response.status_code == 200
            assert "Add to my collection" not in response.text
            assert response.text.count("In your collection") == len(entries)
            assert "Artist — One" in response.text and "Artist — Two" in response.text
            assert (await client.post(f"/api/collection/{entry_id}/remove")).status_code == 303
            response = await client.get(f"/jobs/{job_id}")
            assert response.text.count("Add to my collection") == 1
            assert response.text.count(f'action="/api/collection/{entry_id}"') == 1
            assert response.text.count("In your collection") == len(entries) - 1
            assert (await client.post(f"/api/collection/{entry_id}")).status_code == 303
            response = await client.get(f"/jobs/{job_id}")
            assert "Add to my collection" not in response.text
            assert response.text.count("In your collection") == len(entries)

    asyncio.run(check())
    assert len(store.collection(bob)) == len(entries)
    assert len(list(config.library_dir.glob("*.flac"))) == 2


def test_shared_library_adds_other_users_music_without_exposing_jobs(config: Config) -> None:
    app = create_app(config)
    store = app.state.store
    alice = str(store.oidc_user(ISSUER, "alice")["id"])
    bob = str(store.oidc_user(ISSUER, "bob")["id"])
    records = []
    for number, title in enumerate(("One", "Two", "Solo"), 1):
        path = config.library_dir / f"{number}.flac"
        path.write_bytes(b"audio")
        records.append(
            {
                "beets_item_id": number,
                "beets_album_id": 10 if number < 3 else None,
                "path": str(path),
                "artist": "Artist",
                "title": title,
                "albumartist": "Artist",
                "album": "Shared Album",
            }
        )
    job_id = str(store.create("archive", "private-upload.zip", user_id=alice)["id"])
    assert store.claim_next(job_id)
    store.record_reused(job_id, records)
    assert store.complete(job_id, "Done")
    (config.logs_dir / f"{job_id}-1.log").write_text("private transcript")
    album_id = str(next(entry for entry in store.collection(alice) if entry["kind"] == "album")["id"])

    cover = config.library_dir / "cover.jpg"
    cover.write_bytes(b"test cover")

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"Origin": ORIGIN}
        ) as client:
            assert (await client.get("/api/library")).status_code == 401
            client.cookies.set("__Host-accession", session_cookie(config, bob), domain="accession.test", path="/")
            response = await client.get("/api/library")
            assert response.status_code == 200
            entries = response.json()["entries"]
            assert len(entries) == 2
            assert {entry["title"]: entry["track_count"] for entry in entries} == {"Shared Album": 2, "Solo": 1}
            assert all(not entry["in_collection"] for entry in entries)
            assert all(
                set(entry) == {"id", "kind", "artist", "title", "track_count", "in_collection"} for entry in entries
            )
            page = await client.get("/library")
            assert "Shared Library" in page.text and "Shared Album" in page.text and "Solo" in page.text
            assert page.text.count('aria-label="Add to my collection"') == 2
            assert 'title="Add to collection"' in page.text
            assert '<svg viewBox="0 0 24 24" aria-hidden="true">' in page.text
            assert f'href="/library/{album_id}"' in page.text
            assert f'src="/library/{album_id}/cover"' in page.text
            detail = await client.get(f"/library/{album_id}")
            assert detail.status_code == 200
            assert "Import history" in detail.text and "One" in detail.text and "Two" in detail.text
            for private in (job_id, alice, "private-upload.zip", "private transcript", str(config.library_dir)):
                assert private not in detail.text
            image = await client.get(f"/library/{album_id}/cover")
            assert image.content == b"test cover" and image.headers["content-type"] == "image/jpeg"
            cover.unlink()
            assert (await client.get(f"/library/{album_id}/cover")).status_code == 404
            assert f'src="/library/{album_id}/cover"' not in (await client.get("/library")).text
            outside = config.data_dir / "private.jpg"
            outside.write_bytes(b"private")
            cover.symlink_to(outside)
            assert (await client.get(f"/library/{album_id}/cover")).status_code == 404
            cover.unlink()
            assert (await client.get("/library/missing")).status_code == 404
            assert (await client.get("/library/missing/cover")).status_code == 404
            for private in (job_id, alice, "private-upload.zip", "private transcript", str(config.library_dir)):
                assert private not in page.text and private not in response.text
            assert (await client.get(f"/jobs/{job_id}")).status_code == 404
            assert (await client.get("/api/jobs")).json() == {"jobs": []}
            assert "/library" in (await client.get("/")).text
            assert "/library" in (await client.get("/collection")).text
            assert (
                await client.post(f"/api/collection/{album_id}", data={"return_to": "https://evil.test"})
            ).status_code == 400
            assert store.collection(bob) == []
            for _ in range(2):
                added = await client.post(f"/api/collection/{album_id}", data={"return_to": "/library"})
                assert added.status_code == 303 and added.headers["location"] == "/library"
            assert len(store.collection(bob)) == 1
            collection_page = (await client.get("/collection")).text
            assert f'href="/library/{album_id}"' in collection_page
            assert 'aria-label="Remove from my collection"' in collection_page
            assert f'action="/api/collection/{album_id}/remove"' in collection_page
            client.cookies.set("__Host-accession", session_cookie(config, alice), domain="accession.test", path="/")
            assert f'href="/jobs/{job_id}"' in (await client.get(f"/library/{album_id}")).text
            client.cookies.set("__Host-accession", session_cookie(config, bob), domain="accession.test", path="/")
            page = (await client.get("/library")).text
            assert page.count('role="img" aria-label="In your collection"') == 1
            assert page.count("Add to my collection") == 1
            assert (await client.get("/api/jobs")).json() == {"jobs": []}
            assert (await client.post(f"/api/collection/{album_id}/remove")).status_code == 303
            removed = await client.get("/collection")
            assert "Removed from your collection." in removed.text and ">Undo</button>" in removed.text
            assert f'action="/api/collection/{album_id}"' in removed.text
            assert "Removed from your collection." not in (await client.get("/collection")).text
            assert (await client.post(f"/api/collection/{album_id}")).status_code == 303
            assert len(store.collection(bob)) == 1
            await client.post(f"/api/collection/{album_id}/remove")
            assert store.collection(bob) == [] and len(store.collection(alice)) == 2
            Path(records[0]["path"]).unlink()
            assert "1 unavailable track" in (await client.get(f"/library/{album_id}")).text
            assert "1 unavailable track" in (await client.get("/library")).text
            Path(records[0]["path"]).write_bytes(b"audio")
            store.remove_from_collection(alice, album_id)
            page = (await client.get("/library")).text
            assert "Shared Album" in page and page.count("Add to my collection") == 2

    asyncio.run(check())
    assert store.get(job_id)["user_id"] == alice
    assert len(store.outputs(job_id)) == 3
    assert len(list(config.library_dir.glob("*.flac"))) == 3


def test_shared_library_requires_oidc_and_handles_empty_catalog(config: Config) -> None:
    app = create_app(config)
    user_id = str(app.state.store.oidc_user(ISSUER, "alice")["id"])
    anonymous = create_app(
        replace(config, oidc_issuer="", oidc_client_id="", oidc_client_secret="", session_secret="", public_url="")
    )

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            client.cookies.set("__Host-accession", session_cookie(config, user_id), domain="accession.test", path="/")
            assert (await client.get("/api/library")).json() == {"entries": []}
            assert "No imported music yet" in (await client.get("/library")).text
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=anonymous), base_url=ORIGIN) as client:
            assert (await client.get("/library")).status_code == 403
            assert (await client.get("/api/library")).status_code == 403

    asyncio.run(check())


def test_all_pages_share_navigation_and_local_styles(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from html.parser import HTMLParser

    class CurrentPage(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = []

        def handle_starttag(self, tag, attrs):
            values = dict(attrs)
            if tag == "a" and values.get("aria-current") == "page":
                self.links.append(values["href"])

    app = create_app(config)
    store = app.state.store
    user_id = str(store.oidc_user(ISSUER, "alice")["id"])
    job_id = str(store.create("archive", "review.zip", user_id=user_id)["id"])
    assert store.claim_next(job_id)
    store.set_status(job_id, "needs_review", "Review metadata")
    retained = config.rejected_dir / f"{job_id}-1" / "downloads"
    retained.mkdir(parents=True)
    (retained / "song.mp3").write_bytes(b"audio")
    monkeypatch.setattr("accession.app.load_embedded_metadata", lambda *_args: {"artist": "Artist", "title": "Song"})
    monkeypatch.setattr("accession.app.load_candidates", lambda *_args: {"source": {}, "candidates": []})

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            client.cookies.set("__Host-accession", session_cookie(config, user_id), domain="accession.test", path="/")
            for path, current in (
                ("/", "/"),
                ("/library", "/library"),
                ("/collection", "/collection"),
                (f"/jobs/{job_id}", "/"),
                (f"/jobs/{job_id}/review", "/"),
            ):
                response = await client.get(path)
                assert response.status_code == 200
                assert 'href="/static/app.css"' in response.text
                assert 'src="/static/app.js"' in response.text
                assert 'href="#main-content"' in response.text
                assert 'aria-label="Main navigation"' in response.text
                assert 'action="/auth/logout"' in response.text
                parser = CurrentPage()
                parser.feed(response.text)
                assert parser.links == [current]
                assert 'href="https://' not in response.text
            css = await client.get("/static/app.css")
            assert css.status_code == 200 and "text/css" in css.headers["content-type"]
            assert (await client.get("/static/app.js")).status_code == 200

    asyncio.run(check())
