# Accession

Durable music intake queue that stages, validates, and imports media into a Beets-managed library. Built-in sources accept ZIP archives and local files or directories. Additional source types can be installed as plugins through a small provider API.

Two modes are supported:

- `serve`: web UI with optional OIDC sign-in, durable SQLite queue, and one serial worker. This is the container default.
- `ingest SOURCE`: synchronous one-shot import with JSON output and no web server.

Without OIDC configuration, anyone with network access can submit, review, cancel, and purge jobs. Bind this mode only to localhost or a trusted LAN/VPN. Enable OIDC behind an HTTPS reverse proxy for per-user jobs and collections.

## ZIP and local inputs

The web UI accepts ZIP uploads. The `ingest` command accepts a ZIP archive, an audio file, or a directory:

```sh
uv run python -m accession ingest ./incoming/album
uv run python -m accession ingest ./incoming/album.zip
```

Mounted inputs are copied into managed staging; originals are not modified. ZIP extraction rejects traversal, links, executables, encryption, unsupported compression, duplicate paths, and configured size/count limits. Local inputs reject links, executables, special files, and configured size/count limits.

## Source plugins

Source plugins extend the application with URL-based or otherwise custom inputs. A plugin is a Python distribution that registers a provider in the `accession.sources` entry point group:

```toml
[project.entry-points."accession.sources"]
example = "example_plugin:ExampleProvider"
```

Providers implement the protocol in `accession.plugins`:

```python
from accession.plugins import PLUGIN_API_VERSION, AuthStatus, SourcePlan, StageContext
from accession.state import Config


class ExampleProvider:
    api_version = PLUGIN_API_VERSION
    id = "example"
    label = "Example"
    accepts_url = True

    def default_plan(self, config: Config) -> SourcePlan:
        return SourcePlan(album_grouping="none", default_review_mode="tracks")

    def initialize(self, config: Config) -> None:
        """Create plugin-owned configuration under config.config_dir."""

    def validate(self, config: Config) -> None:
        """Raise RuntimeError when required plugin executables/configuration are missing."""

    def auth_status(self, config: Config) -> AuthStatus | None:
        return AuthStatus(authenticated=True)

    def supports_url(self, value: str) -> bool:
        return value.startswith("https://example.test/")

    def stage(self, ctx: StageContext, value: str) -> SourcePlan | None:
        ctx.run_tool("fetch", "example", ["example-tool", "--output", str(ctx.output_dir), value])
        return self.default_plan(ctx.config)
```

Key points:

- `PLUGIN_API_VERSION` is currently `1`. Providers with a different `api_version` are rejected at startup.
- `id` must match `^[a-z0-9][a-z0-9_-]*$`, must be unique, and is stored as the job `kind`.
- `accepts_url` controls whether the provider is offered in the web UI URL form and `/health`.
- `default_plan()` returns a `SourcePlan` describing how the core should handle staged media:
  - `album_grouping`: `all`, `same_directory`, or `none`
  - `embedded_metadata_fallback`: try Beets embedded-metadata import when matching fails
  - `default_review_mode`: `album` or `tracks`
- The returned plan from `stage()` is persisted with the job and reused by review retries and retained-media imports.
- `StageContext.run_tool()` runs an argv command through the core's logging, timeout, cancellation, and output-event machinery. Plugins own their executables, credentials, cookies, and configuration files.
- `initialize()` and `validate()` run at application startup and before `ingest`.
- Built-in providers are `archive` (ZIP archive) and `local` (local files).

## Container

Build once:

```sh
mkdir -p data
podman build --format=docker --signature-policy=policy.json -t localhost/accession:dev .
```

Run the web service:

```sh
podman run --rm --name accession \
  --userns=keep-id:uid=1000,gid=1000 \
  --read-only --tmpfs /tmp:rw,noexec,nosuid,nodev,size=1g \
  --cap-drop=all --security-opt=no-new-privileges \
  --pids-limit=256 --memory=2g \
  -p 127.0.0.1:8080:8080 \
  -v "$PWD/data:/data:Z" \
  localhost/accession:dev
```

Open <http://127.0.0.1:8080>. Publish the port on a trusted interface only when required.

Run a one-shot archive, file, or directory import:

```sh
podman run --rm \
  --userns=keep-id:uid=1000,gid=1000 \
  -v "$PWD/data:/data:Z" \
  -v "$PWD/incoming:/input:ro,Z" \
  localhost/accession:dev ingest /input/album
```

Supply manual metadata and an optional cover in the same one-shot operation:

```sh
podman run --rm \
  --userns=keep-id:uid=1000,gid=1000 \
  -v "$PWD/data:/data:Z" -v "$PWD/incoming:/input:ro,Z" \
  localhost/accession:dev ingest /input/song.flac \
  --artist 'Artist' --title 'Title' --album 'Album' --cover /input/cover.jpg
```

`--artist` and `--title` are required for one-shot manual imports. `--album-artist`, `--year`, `--genre`, and `--track` are optional.

For Docker, build with `docker build -f Containerfile -t localhost/accession:dev .`; in the run examples replace `podman` with `docker`, replace `--userns=keep-id:uid=1000,gid=1000` with `--user "$(id -u):$(id -g)"`, and omit `:Z` on hosts without SELinux.

Do not run `serve` and `ingest` concurrently against the same data directory.

## Released container images

Pushing a tag matching `v*` (whose version matches `project.version`) runs `.github/workflows/ci.yml`, builds `linux/amd64` and `linux/arm64` images, publishes them to GitHub Container Registry, and creates a GitHub release.

Pull an exact release:

```sh
podman pull ghcr.io/cameroncandau/accession:0.1.1
```

Use the same image name in the `podman run` examples above instead of building locally. `latest` and `MAJOR.MINOR` tags are also published for convenience, but pin an exact version or digest for reproducible deployments. Public images can be pulled without authenticating to GitHub.

Pushes to the dedicated `dev` branch run tests and publish AMD64 development images to GHCR. Every build receives a `dev-<full-commit-SHA>` tag; successful builds from `dev` also update the moving `:dev` tag. A staging instance configured for Podman registry auto-updates can follow `ghcr.io/cameroncandau/accession:dev` without a configuration change for each commit. These builds do not change release tags or create releases. New branch runs cancel older runs of the same branch.

To test another trusted repository branch, manually run **CI and container release** on that branch. It publishes only the commit-specific development tag; only builds of `dev` move `:dev`. The workflow summary reports the image digest for identifying a tested revision or explicitly deploying it. The workflow must exist on the default branch before GitHub exposes its manual-run control. Automatic image updates restart the staging container and can interrupt active imports; use a disposable development library.

## Local development and execution

Requires Nix with flakes on x86-64 or ARM64 Linux, or Python 3.13 with `uv`:

```sh
nix develop
uv sync --frozen
```

Run any supported mode:

```sh
uv run python -m accession serve
uv run python -m accession ingest ./incoming/album
uv run python -m accession ingest ./incoming/album.zip
uv run uvicorn accession.app:create_app --factory --reload  # development reload
```

For local HTTPS with code reload, the Nix development shell provides:

```sh
nix develop
TRUST_STORES=nss mkcert -install  # once: trust the local CA in browser profiles; restart the browser
accession-dev
```

Open `https://localhost:8443`. Uvicorn serves HTTPS directly; no proxy, container build, public hostname, or GitHub push is needed. The command creates and renews a localhost certificate, binds only to loopback, and defaults to separate data/configuration under ignored `.dev/`. It never installs a CA into your trust stores automatically. `mkcert -install` normally supports system trust too; the browser-only `TRUST_STORES=nss` form avoids modifying NixOS's managed system CA bundle. Firefox/Chromium browser profiles must already exist, and a browser restart may be needed. The development shell includes the required NSS tools.

Without OIDC settings, the local UI works without sign-in. To test OIDC, register a separate confidential web client with redirect URI `https://localhost:8443/auth/callback`, then privately export `ACCESSION_OIDC_ISSUER`, `ACCESSION_OIDC_CLIENT_ID`, and `ACCESSION_OIDC_CLIENT_SECRET` before running `accession-dev`. The helper sets the local public URL and, unless supplied, generates a persistent session secret in `.dev/session-secret`. Python changes reload the server; templates are read from the checkout. Reloading interrupts active imports, so finish an import before editing code during ingestion tests. Keep `.dev/`, client credentials, and your mkcert CA private; never put the CA private key in an image.

The ordinary CLI commands above still default to `./data`; `accession-dev` defaults to `.dev/data`. Development checks are:

```sh
ruff check .
uv run pytest
nix flake check
```

## Expected behavior

Every job stages media, rejects unsafe content, verifies audio with FFmpeg, and asks Beets to match, tag, move, and catalog it.

- Unmatched local/archive media is retained under `data/rejected/` unless the provider's plan enables embedded-metadata fallback.
- Retained tracks, albums, and playlists use one review form for staged tags, manual edits, covers, MusicBrainz matches, album imports, and independent-track imports. Multi-track reviews preserve playlist order, allow drag or button reordering, and can extract artists from either side of bulk titles.
- Duplicate tracks are reused from the Beets library. Reviewed imports never create another copy merely because metadata was accepted.
- ZIP and local jobs submitted with **Pause for metadata review before import** stop after validation and before Beets. Review can then use a MusicBrainz match, embedded tags, or edited metadata; it works for both single tracks and multi-track inputs.
- Each job has a details page with retained and imported paths plus a bounded tail of every attempt log.
- Imported outputs retain their Beets item ID, final path, metadata, and MusicBrainz IDs. View them in the UI or `GET /api/jobs/JOB_ID`.
- `diagnose JOB_ID` and `GET /api/jobs/JOB_ID/diagnosis` return the durable attempt timeline, reused duplicates, outputs, and consistency warnings.
- Restarted running jobs become `interrupted` and require an explicit retry.

One-shot exit codes are `0` for complete, `2` for retained media needing review, and `1` for failure. It prints the final job and recorded outputs as JSON.

## OIDC and personal collections

OIDC is optional and provider-agnostic. Configure all five settings below together; partial configuration fails startup:

| Variable | Meaning |
| --- | --- |
| `ACCESSION_OIDC_ISSUER` | Exact HTTPS issuer from the identity provider, including any issuer path |
| `ACCESSION_OIDC_CLIENT_ID` | Confidential web application's client ID |
| `ACCESSION_OIDC_CLIENT_SECRET` | Client secret, supplied privately at runtime |
| `ACCESSION_SESSION_SECRET` | Persistent random secret of at least 32 characters, supplied privately at runtime |
| `ACCESSION_PUBLIC_URL` | External HTTPS origin, for example `https://accession.example.org`, without a path |

Register `ACCESSION_PUBLIC_URL/auth/callback` as the exact redirect URI. The client uses discovery, authorization code flow with PKCE S256, and the `openid` scope. Restrict application access at the identity provider: every identity allowed to authenticate to this client can submit imports. Accession does not implement invitations or administrator roles.

Sessions use a Secure, HttpOnly, host-only cookie and expire twelve hours after sign-in. Tokens are not retained after login. Sign out clears the local browser session; it does not sign out of the identity provider or revoke a copied session cookie. Rotate the session secret to invalidate all sessions. The proxy must preserve `Origin` and `Referer`; authenticated mutation requests require the configured origin in `Origin`, or a same-origin `Referer` when `Origin` is absent. Non-browser clients must send the session cookie and `Origin` header too. Health checks and static assets remain accessible without login.

An internal user ID is linked to the exact issuer and subject, never an email address. Signed-in users can see and act on only their own jobs, including retained media and diagnostics. Existing jobs and local CLI imports remain unattributed and are not assigned to the first user who signs in. They are hidden in OIDC mode. Disabling OIDC restores trusted-network access to every job, so do not disable it while exposing the service to untrusted clients.

Successful attributed jobs atomically add their resolved albums or standalone tracks to the requester's collection. Reusing an existing track records the new requester's job without copying the file. Albums use Beets album IDs and standalone tracks use Beets item IDs to resolve to stable Accession entry IDs; MusicBrainz IDs and filesystem paths do not determine collection identity. Partial, canceled, and failed jobs do not add membership until successfully completed. Existing anonymous imports enter the catalog when an attributed job successfully reuses them; there is no automatic historical attribution or bulk library import.

`/library` is a shared catalog of imported albums and standalone tracks. Signed-in users can browse it and add another user's music to their own collection without another download. The catalog exposes music metadata, track counts, and the viewer's membership, without source URLs, uploader identities, filesystem paths, logs, or retained uploads. Job details remain private to their owner. `/collection` lists personal membership. A job's details page can add its resolved entries back after removal. The API supports:

- `GET /api/me`: current internal user ID.
- `GET /api/library`: shared catalog metadata, track counts, and your membership status.
- `GET /api/collection`: collection entries and their known track paths.
- `POST /api/collection/ENTRY_ID`: add an existing catalog entry to your collection, idempotently. Adding an entry does not grant access to the original requester's jobs.
- `POST /api/collection/ENTRY_ID/remove`: remove only your membership, idempotently.

Removing membership preserves the shared files, other users' membership, and request attribution. A later successful request adds membership again. Web purge is disabled in OIDC mode. Purge and rollback also refuse to delete media already registered in the collection catalog, even if membership has since been removed; canonical media deletion requires deliberate operator maintenance.

Beets manifests include album IDs for both imports and reused tracks. Accession updates catalog metadata and paths when a later successful job observes the same Beets objects. After editing the library outside Accession, run maintenance with imports stopped, using the service's environment and filesystem paths:

```sh
accession reconcile-library
accession export-collections
```

`reconcile-library` reads Beets without opening it for migration, updates known catalog paths and album/track metadata, and reports missing files, missing Beets objects, changed album assignments, and paths outside the master library. It preserves collection membership, job history, and catalog entries; it does not delete files or reassign tracks to different albums. Preserve the Beets database: reused IDs after a database rebuild cannot reliably identify the original music. The UI flags unavailable files, including before reconciliation.

`export-collections` writes per-user snapshots under `ACCESSION_DATA/collections/USER_ID/ENTRY_ID/`, with individual track and cover symlinks into the master library. It includes only collection tracks, skips and reports unavailable files, and removes obsolete export links without deleting master files. Rerun it after membership or library changes; exports do not refresh automatically. Keep the generated directory dedicated to Accession: unexpected regular files and directory symlinks make the command refuse an update. Relative links remain valid when the data tree is mounted elsewhere with both `collections` and `library` beneath the same parent.

The master library stays under `data/library`. Exports remain private by default and require explicit read/traverse access for the chosen player service. Mount the data read-only in a player, configure each user to see only their own export directory, and verify its access controls. Symlinks are library views, not filesystem isolation. Accession does not configure player authorization, playlists, or metadata tags. Removing an entry offers Undo and never deletes the shared files.

## Configuration and health

The first run creates configuration under `data/config`. Provider plugins may add their own files there during `initialize()`.

`GET /health` returns `{"ok": true, "auth": [...]}` with one entry for each provider that reports an `AuthStatus`. The web UI displays a warning for each unauthenticated provider. `GET /health/ready` reflects startup validation and worker readiness.

Optional environment settings:

| Variable | Default |
| --- | --- |
| `ACCESSION_DATA` | `data` locally, `/data` in the container |
| `ACCESSION_CONFIG` | `$ACCESSION_DATA/config` |
| `ACCESSION_HOST` | `0.0.0.0` |
| `ACCESSION_TIMEOUT_SECONDS` | `3600` |
| `ACCESSION_MAX_ARCHIVE_BYTES` | 3 GiB |
| `ACCESSION_MAX_EXPANDED_BYTES` | 10 GiB |
| `ACCESSION_MAX_ARCHIVE_FILES` | `5000` |
| `ACCESSION_LOG_RETENTION_DAYS` | `30` |

`BEET_BIN` and `FFPROBE_BIN` may override tool executable names. Plugin executables are configured by the plugin itself.
If a custom Beets plugin list is used, it must retain `accession` for output provenance.

## Data and maintenance

```text
data/
├── config/                 # Beets and provider configuration
├── library/                # final Beets-managed media
├── rejected/               # retained review/failure input
├── staging/                # active work
└── state/                  # SQLite databases, uploads, logs, provenance events
```

Use Beets directly for library maintenance:

```sh
podman exec -it accession beet ls
podman exec -it accession beet remove QUERY

BEETSDIR="$PWD/data/config/beets" uv run beet ls
BEETSDIR="$PWD/data/config/beets" uv run beet remove QUERY
```

Use `beet remove -d QUERY` only when the matching catalog entries and media files should both be deleted.

A player such as Navidrome should mount `data/library` read-only and maintain its own database. Backups are external to this application; preserve `data/library`, `data/state`, and configuration in `data/config`.

Logs go to stdout and `data/state/logs/`. Source URLs and media titles may appear in them and should be treated as private.

## Scope and verification

This is a single-node application with one worker. It has optional OIDC identities and personal collection membership, but no distributed storage, task broker, backup scheduler, or concurrent-writer coordination. Automated tests use fake tools and providers; real source plugins and container behavior still require operator smoke tests with real credentials, configuration, and network access.
