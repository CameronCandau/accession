from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

from .beets_bridge import natural_path_key
from .log import event

TERMINAL_STATUSES = {"complete", "failed", "rejected", "needs_review", "cancelled", "interrupted"}
MANUAL_METADATA_FIELDS = ("artist", "title", "album", "albumartist", "year", "genre", "track")
logger = logging.getLogger("accession")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def normalize_year(value: object) -> str:
    year = "" if value is None else str(value).strip()
    if len(year) == 8 and year.isdigit():
        try:
            datetime.strptime(year, "%Y%m%d")
        except ValueError:
            pass
        else:
            return year[:4]
    return year


def normalize_manual_metadata(values: dict[str, object]) -> dict[str, str]:
    metadata: dict[str, str] = {}
    for field in MANUAL_METADATA_FIELDS:
        raw = values.get(field, "")
        value = normalize_year(raw) if field == "year" else "" if raw is None else str(raw).strip()
        if any(ord(character) < 32 for character in value):
            raise ValueError(f"{field} contains unsupported control characters")
        if len(value) > 500:
            raise ValueError(f"{field} is too long")
        if value:
            metadata[field] = value
    if not metadata.get("artist") or not metadata.get("title"):
        raise ValueError("artist and title are required")
    for field in ("year", "track"):
        if field in metadata and (not metadata[field].isdigit() or not 1 <= int(metadata[field]) <= 9999):
            raise ValueError(f"{field} must be a number from 1 to 9999")
    return metadata


def normalize_review(values: dict[str, object]) -> dict[str, object]:
    mode = values.get("mode")
    shared = values.get("shared")
    tracks = values.get("tracks")
    if mode not in {"album", "tracks"} or not isinstance(shared, dict) or not isinstance(tracks, list) or not tracks:
        raise ValueError("invalid reviewed metadata")

    common: dict[str, str] = {}
    for field in ("artist", "album", "albumartist", "year", "genre"):
        value = normalize_year(shared.get(field, "")) if field == "year" else str(shared.get(field, "")).strip()
        if any(ord(character) < 32 for character in value) or len(value) > 500:
            raise ValueError(f"{field} is invalid")
        if value:
            common[field] = value
    if mode == "album" and not common.get("album"):
        raise ValueError("album is required for an album import")
    if "year" in common and (not common["year"].isdigit() or not 1 <= int(common["year"]) <= 9999):
        raise ValueError("year must be a number from 1 to 9999")

    normalized_tracks: list[dict[str, str]] = []
    seen: set[str] = set()
    for track in tracks:
        if not isinstance(track, dict):
            raise ValueError("invalid track metadata")
        path = str(track.get("path", ""))
        if not path or path in seen:
            raise ValueError("track paths must be present and unique")
        seen.add(path)
        metadata = normalize_manual_metadata(
            {
                "artist": track.get("artist") or common.get("artist"),
                "title": track.get("title"),
                "track": track.get("track"),
            }
        )
        normalized_tracks.append({"path": path, **metadata})
    return {"mode": mode, "shared": common, "tracks": normalized_tracks}


@dataclass(frozen=True)
class Config:
    data_dir: Path = Path(os.getenv("ACCESSION_DATA", "data"))
    config_dir: Path = Path(
        os.getenv("ACCESSION_CONFIG", str(Path(os.getenv("ACCESSION_DATA", "data")) / "config"))
    )
    beet_bin: str = os.getenv("BEET_BIN", "beet")
    ffprobe_bin: str = os.getenv("FFPROBE_BIN", "ffprobe")
    timeout_seconds: int = int(os.getenv("ACCESSION_TIMEOUT_SECONDS", "3600"))
    max_archive_bytes: int = int(os.getenv("ACCESSION_MAX_ARCHIVE_BYTES", str(3 * 1024**3)))
    max_expanded_bytes: int = int(os.getenv("ACCESSION_MAX_EXPANDED_BYTES", str(10 * 1024**3)))
    max_archive_files: int = int(os.getenv("ACCESSION_MAX_ARCHIVE_FILES", "5000"))
    log_retention_days: int = int(os.getenv("ACCESSION_LOG_RETENTION_DAYS", "30"))

    oidc_issuer: str = os.getenv("ACCESSION_OIDC_ISSUER", "")
    oidc_client_id: str = os.getenv("ACCESSION_OIDC_CLIENT_ID", "")
    oidc_client_secret: str = dataclass_field(default=os.getenv("ACCESSION_OIDC_CLIENT_SECRET", ""), repr=False)
    session_secret: str = dataclass_field(default=os.getenv("ACCESSION_SESSION_SECRET", ""), repr=False)
    public_url: str = os.getenv("ACCESSION_PUBLIC_URL", "")

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    @property
    def database(self) -> Path:
        return self.state_dir / "jobs.sqlite3"

    @property
    def beets_database(self) -> Path:
        return self.state_dir / "beets.db"

    @property
    def library_dir(self) -> Path:
        return self.data_dir / "library"

    @property
    def staging_dir(self) -> Path:
        return self.data_dir / "staging"

    @property
    def rejected_dir(self) -> Path:
        return self.data_dir / "rejected"

    @property
    def uploads_dir(self) -> Path:
        return self.state_dir / "uploads"

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "logs"

    @property
    def output_events_dir(self) -> Path:
        return self.state_dir / "output-events"

    def initialize(self) -> None:
        for path in (
            self.state_dir,
            self.library_dir,
            self.staging_dir,
            self.rejected_dir,
            self.uploads_dir,
            self.logs_dir,
            self.output_events_dir,
            self.config_dir / "beets",
        ):
            path.mkdir(parents=True, exist_ok=True)
        defaults = files("accession.defaults")
        destination = self.config_dir / "beets" / "config.yaml"
        if not destination.exists():
            content = defaults.joinpath("beets.yaml").read_text()
            content = content.replace('"/data/library"', json.dumps(str(self.library_dir.resolve())))
            content = content.replace('"/data/state/beets.db"', json.dumps(str(self.beets_database.resolve())))
            content = content.replace(
                '"/app/beetsplug"', json.dumps(str(Path(__file__).parent.parent / "beetsplug"))
            )
            destination.write_text(content)
        else:
            content = destination.read_text()
            before = content
            content = content.replace("plugins: hook anteroom\n", "plugins: hook accession\n")
            content = content.replace("python -m anteroom.beets_bridge", "python -m accession.beets_bridge")
            if "plugins: hook\n" in content and "accession" not in content:
                plugin_path = json.dumps(str(Path(__file__).parent.parent / "beetsplug"))
                content = content.replace("plugins: hook\n", "plugins: hook accession\n")
                if "pluginpath:" not in content:
                    content = f"pluginpath: [{plugin_path}]\n" + content
            if content != before:
                destination.write_text(content)

    def validate(self) -> None:
        beets_config = self.config_dir / "beets" / "config.yaml"
        if not beets_config.is_file():
            raise RuntimeError(f"missing Beets configuration: {beets_config}")
        missing = [
            name
            for name in (self.beet_bin, self.ffprobe_bin)
            if shutil.which(name) is None
        ]
        if missing:
            raise RuntimeError(f"required executable not found: {', '.join(missing)}")
        unwritable = [
            str(path)
            for path in (
                self.state_dir,
                self.library_dir,
                self.staging_dir,
                self.rejected_dir,
                self.uploads_dir,
                self.logs_dir,
            )
            if not os.access(path, os.W_OK) or shutil.disk_usage(path).free < 1024 * 1024
        ]
        if unwritable:
            raise RuntimeError(f"required path is not writable or is full: {', '.join(unwritable)}")

    def prune_logs(self) -> int:
        cutoff = time.time() - max(1, self.log_retention_days) * 86400
        removed = 0
        for path in self.logs_dir.glob("*.log"):
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        if removed:
            event(logger, logging.INFO, "logs_pruned", "Pruned expired attempt logs", count=removed)
        return removed


class Store:
    def __init__(self, config: Config):
        self.config = config

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.config.database, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        self.config.initialize()
        self.config.prune_logs()
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    input TEXT NOT NULL,
                    status TEXT NOT NULL,
                    message TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    source_name TEXT,
                    manual INTEGER NOT NULL DEFAULT 0,
                    source_plan TEXT
                )
                """
            )
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(jobs)")}
            if "source_name" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN source_name TEXT")
                connection.execute("UPDATE jobs SET source_name = input WHERE source_name IS NULL")
            if "manual" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN manual INTEGER NOT NULL DEFAULT 0")
            if "source_plan" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN source_plan TEXT")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS job_matches (
                    job_id TEXT PRIMARY KEY,
                    match_id TEXT NOT NULL,
                    match_kind TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS job_actions (
                    job_id TEXT PRIMARY KEY,
                    action TEXT NOT NULL,
                    payload TEXT
                )
                """
            )
            action_columns = {row["name"] for row in connection.execute("PRAGMA table_info(job_actions)")}
            if "payload" not in action_columns:
                connection.execute("ALTER TABLE job_actions ADD COLUMN payload TEXT")
            if "version" in action_columns:
                connection.execute(
                    "CREATE TABLE job_actions_new ("
                    "job_id TEXT PRIMARY KEY, action TEXT NOT NULL, payload TEXT)"
                )
                connection.execute(
                    "INSERT INTO job_actions_new (job_id, action, payload) "
                    "SELECT job_id, action, payload FROM job_actions"
                )
                connection.execute("DROP TABLE job_actions")
                connection.execute("ALTER TABLE job_actions_new RENAME TO job_actions")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS job_outputs (
                    job_id TEXT NOT NULL,
                    beets_item_id INTEGER NOT NULL,
                    path TEXT NOT NULL,
                    title TEXT,
                    artist TEXT,
                    album TEXT,
                    albumartist TEXT,
                    mb_trackid TEXT,
                    mb_albumid TEXT,
                    media_format TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (job_id, beets_item_id)
                )
                """
            )
            output_columns = {row["name"] for row in connection.execute("PRAGMA table_info(job_outputs)")}
            if {"sha256", "size"} & output_columns:
                connection.execute(
                    "CREATE TABLE job_outputs_new ("
                    "job_id TEXT NOT NULL, beets_item_id INTEGER NOT NULL, path TEXT NOT NULL, "
                    "title TEXT, artist TEXT, album TEXT, albumartist TEXT, mb_trackid TEXT, "
                    "mb_albumid TEXT, media_format TEXT, created_at TEXT NOT NULL, "
                    "PRIMARY KEY (job_id, beets_item_id))"
                )
                connection.execute(
                    "INSERT INTO job_outputs_new "
                    "(job_id, beets_item_id, path, title, artist, album, albumartist, mb_trackid, "
                    "mb_albumid, media_format, created_at) "
                    "SELECT job_id, beets_item_id, path, title, artist, album, albumartist, mb_trackid, "
                    "mb_albumid, media_format, created_at FROM job_outputs"
                )
                connection.execute("DROP TABLE job_outputs")
                connection.execute("ALTER TABLE job_outputs_new RENAME TO job_outputs")
            if "beets_album_id" not in output_columns:
                connection.execute("ALTER TABLE job_outputs ADD COLUMN beets_album_id INTEGER")
            for statement in (
                "CREATE TABLE IF NOT EXISTS users ("
                "id TEXT PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL, created_at TEXT NOT NULL, "
                "UNIQUE (issuer, subject))",
                "CREATE TABLE IF NOT EXISTS library_entries ("
                "id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('album', 'track')), "
                "beets_id INTEGER NOT NULL, title TEXT, artist TEXT, created_at TEXT NOT NULL, "
                "UNIQUE (kind, beets_id))",
                "CREATE TABLE IF NOT EXISTS library_tracks ("
                "beets_item_id INTEGER PRIMARY KEY, entry_id TEXT NOT NULL REFERENCES library_entries(id), "
                "path TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS job_entries ("
                "job_id TEXT NOT NULL REFERENCES jobs(id), entry_id TEXT NOT NULL REFERENCES library_entries(id), "
                "PRIMARY KEY (job_id, entry_id))",
                "CREATE TABLE IF NOT EXISTS collection_entries ("
                "user_id TEXT NOT NULL REFERENCES users(id), entry_id TEXT NOT NULL REFERENCES library_entries(id), "
                "created_at TEXT NOT NULL, PRIMARY KEY (user_id, entry_id))",
            ):
                connection.execute(statement)
            connection.execute("CREATE INDEX IF NOT EXISTS library_tracks_entry_id ON library_tracks(entry_id)")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS job_outputs_item_created ON job_outputs(beets_item_id, created_at DESC)"
            )
            if "user_id" not in columns:
                connection.execute("ALTER TABLE jobs ADD COLUMN user_id TEXT REFERENCES users(id)")
            connection.execute("CREATE INDEX IF NOT EXISTS jobs_user_id ON jobs(user_id, created_at)")
            connection.execute("DROP TABLE IF EXISTS job_selections")
            connection.execute("DROP TABLE IF EXISTS job_assets")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS job_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    attempt INTEGER,
                    event TEXT NOT NULL,
                    from_status TEXT,
                    to_status TEXT,
                    reason_code TEXT,
                    details TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            legacy_actions = connection.execute(
                "SELECT jobs.id, jobs.attempts, jobs.status FROM jobs "
                "JOIN job_actions ON job_actions.job_id = jobs.id "
                "WHERE job_actions.action != 'review_import' "
                "AND jobs.status IN ('queued', 'running', 'needs_review', 'rejected', 'failed', 'interrupted')"
            ).fetchall()
            for job in legacy_actions:
                connection.execute(
                    "UPDATE jobs SET status = 'needs_review', message = 'Review again after upgrade', "
                    "updated_at = ? WHERE id = ?",
                    (now(), job["id"]),
                )
                connection.execute("DELETE FROM job_actions WHERE job_id = ?", (job["id"],))
                connection.execute(
                    "INSERT INTO job_events "
                    "(job_id, attempt, event, from_status, to_status, reason_code, details, created_at) "
                    "VALUES (?, ?, 'legacy_review_reset', ?, 'needs_review', 'review_required_after_upgrade', NULL, ?)",
                    (job["id"], job["attempts"], job["status"], now()),
                )

    def oidc_user(self, issuer: str, subject: str) -> dict[str, object]:
        if not issuer or not subject:
            raise ValueError("OIDC issuer and subject are required")
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO users VALUES (?, ?, ?, ?) ON CONFLICT(issuer, subject) DO NOTHING",
                (uuid.uuid4().hex, issuer, subject, now()),
            )
            row = connection.execute(
                "SELECT * FROM users WHERE issuer = ? AND subject = ?", (issuer, subject)
            ).fetchone()
        return dict(row)

    def user(self, user_id: str) -> dict[str, object]:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise KeyError(user_id)
        return dict(row)

    def _publish_entries(self, connection: sqlite3.Connection, job_id: str, user_id: str) -> None:
        for output in connection.execute("SELECT * FROM job_outputs WHERE job_id = ?", (job_id,)).fetchall():
            album_id = output["beets_album_id"]
            kind = "album" if album_id else "track"
            beets_id = album_id or output["beets_item_id"]
            connection.execute(
                "INSERT INTO library_entries VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(kind, beets_id) DO UPDATE SET title = excluded.title, artist = excluded.artist",
                (uuid.uuid4().hex, kind, beets_id,
                 output["album"] if album_id else output["title"],
                 (output["albumartist"] or output["artist"]) if album_id else output["artist"], now()),
            )
            entry_id = connection.execute(
                "SELECT id FROM library_entries WHERE kind = ? AND beets_id = ?", (kind, beets_id)
            ).fetchone()["id"]
            connection.execute(
                "INSERT INTO library_tracks VALUES (?, ?, ?) ON CONFLICT(beets_item_id) "
                "DO UPDATE SET entry_id = excluded.entry_id, path = excluded.path",
                (output["beets_item_id"], entry_id, output["path"]),
            )
            connection.execute("INSERT OR IGNORE INTO job_entries VALUES (?, ?)", (job_id, entry_id))
            connection.execute(
                "INSERT OR IGNORE INTO collection_entries VALUES (?, ?, ?)", (user_id, entry_id, now())
            )

    def entries_for_job(self, job_id: str, user_id: str) -> list[dict[str, object]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT library_entries.*, collection_entries.entry_id IS NOT NULL AS in_collection "
                "FROM job_entries JOIN library_entries ON library_entries.id = job_entries.entry_id "
                "LEFT JOIN collection_entries ON collection_entries.entry_id = library_entries.id "
                "AND collection_entries.user_id = ? WHERE job_entries.job_id = ? "
                "ORDER BY library_entries.artist, library_entries.title, library_entries.id",
                (user_id, job_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def catalog(self, user_id: str) -> list[dict[str, object]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT library_entries.id, library_entries.kind, library_entries.artist, library_entries.title, "
                "COUNT(library_tracks.beets_item_id) AS track_count, "
                "collection_entries.entry_id IS NOT NULL AS in_collection FROM library_entries "
                "LEFT JOIN library_tracks ON library_tracks.entry_id = library_entries.id "
                "LEFT JOIN collection_entries ON collection_entries.entry_id = library_entries.id "
                "AND collection_entries.user_id = ? GROUP BY library_entries.id "
                "ORDER BY library_entries.artist COLLATE NOCASE, "
                "library_entries.title COLLATE NOCASE, library_entries.id",
                (user_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def collection(self, user_id: str) -> list[dict[str, object]]:
        with self.connect() as connection:
            entries = connection.execute(
                "SELECT library_entries.*, collection_entries.created_at AS added_at FROM collection_entries "
                "JOIN library_entries ON library_entries.id = collection_entries.entry_id "
                "WHERE user_id = ? ORDER BY added_at DESC, library_entries.id", (user_id,)
            ).fetchall()
            tracks = connection.execute(
                "SELECT library_tracks.* FROM library_tracks JOIN collection_entries USING (entry_id) "
                "WHERE user_id = ? ORDER BY path", (user_id,)
            ).fetchall()
        by_entry: dict[str, list[dict[str, object]]] = {}
        for track in tracks:
            by_entry.setdefault(track["entry_id"], []).append(dict(track))
        return [{**dict(entry), "tracks": by_entry.get(entry["id"], [])} for entry in entries]

    def library_paths(self, entry_ids: list[str]) -> list[dict[str, object]]:
        if not entry_ids:
            return []
        placeholders = ", ".join("?" for _ in entry_ids)
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT entry_id, path FROM library_tracks WHERE entry_id IN ({placeholders})", entry_ids,
            ).fetchall()
        return [dict(row) for row in rows]

    @contextmanager
    def beets(self) -> Iterator[sqlite3.Connection]:
        if not self.config.beets_database.is_file():
            raise RuntimeError("Beets database does not exist")
        connection = sqlite3.connect(self.config.beets_database.resolve().as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()

    def library_tracks(self, entry_id: str) -> list[dict[str, object]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT library_tracks.*, "
                "(SELECT title FROM job_outputs WHERE beets_item_id = library_tracks.beets_item_id "
                "ORDER BY created_at DESC LIMIT 1) AS title "
                "FROM library_tracks WHERE entry_id = ?", (entry_id,),
            ).fetchall()
        tracks = [dict(row) for row in rows]
        if tracks and self.config.beets_database.is_file():
            # Read canonical metadata without opening Beets, which may migrate its database.
            with self.beets() as connection:
                placeholders = ", ".join("?" for _ in tracks)
                metadata = {row["id"]: dict(row) for row in connection.execute(
                    f"SELECT id, title, disc, track FROM items WHERE id IN ({placeholders})",
                    [track["beets_item_id"] for track in tracks],
                )}
            tracks = [{**track, **metadata.get(track["beets_item_id"], {})} for track in tracks]
        return sorted(tracks, key=lambda track: (
            track.get("disc") or 1, track.get("track") or 0, natural_path_key(Path(track["path"])),
        ))

    def library_entry(self, entry_id: str, user_id: str) -> dict[str, object]:
        with self.connect() as connection:
            entry = connection.execute(
                "SELECT library_entries.*, collection_entries.entry_id IS NOT NULL AS in_collection "
                "FROM library_entries LEFT JOIN collection_entries "
                "ON collection_entries.entry_id = library_entries.id AND collection_entries.user_id = ? "
                "WHERE library_entries.id = ?", (user_id, entry_id),
            ).fetchone()
            if entry is None:
                raise KeyError(entry_id)
            history = connection.execute(
                "SELECT jobs.created_at, jobs.status, "
                "CASE WHEN jobs.user_id = ? THEN jobs.id END AS job_id "
                "FROM job_entries JOIN jobs ON jobs.id = job_entries.job_id "
                "WHERE job_entries.entry_id = ? ORDER BY jobs.created_at DESC, jobs.id",
                (user_id, entry_id),
            ).fetchall()
        return {**dict(entry), "tracks": self.library_tracks(entry_id), "history": [dict(row) for row in history]}

    def add_to_collection(self, user_id: str, entry_id: str) -> None:
        with self.connect() as connection:
            if connection.execute("SELECT 1 FROM library_entries WHERE id = ?", (entry_id,)).fetchone() is None:
                raise KeyError(entry_id)
            connection.execute(
                "INSERT OR IGNORE INTO collection_entries VALUES (?, ?, ?)", (user_id, entry_id, now())
            )

    def remove_from_collection(self, user_id: str, entry_id: str) -> bool:
        with self.connect() as connection:
            removed = connection.execute(
                "DELETE FROM collection_entries WHERE user_id = ? AND entry_id = ?", (user_id, entry_id)
            )
        return removed.rowcount > 0

    def add_event(
        self,
        job_id: str,
        event_name: str,
        *,
        attempt: int | None = None,
        from_status: str | None = None,
        to_status: str | None = None,
        reason_code: str | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO job_events "
                "(job_id, attempt, event, from_status, to_status, reason_code, details, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    attempt,
                    event_name,
                    from_status,
                    to_status,
                    reason_code,
                    json.dumps(details, ensure_ascii=False) if details else None,
                    now(),
                ),
            )

    def create(
        self,
        kind: str,
        value: str,
        job_id: str | None = None,
        source_name: str | None = None,
        manual: bool = False,
        source_plan: dict[str, object] | None = None,
        user_id: str | None = None,
    ) -> dict[str, object]:
        job_id = job_id or uuid.uuid4().hex
        timestamp = now()
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO jobs "
                "(id, kind, input, status, message, attempts, created_at, updated_at, source_name, manual, "
                "source_plan, user_id) VALUES (?, ?, ?, 'queued', 'Queued', 0, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    kind,
                    value,
                    timestamp,
                    timestamp,
                    source_name or value,
                    int(manual),
                    json.dumps(source_plan, ensure_ascii=False) if source_plan is not None else None,
                    user_id,
                ),
            )
        job = self.get(job_id)
        self.add_event(job_id, "job_queued", to_status="queued", details={"source": kind})
        event(logger, logging.INFO, "job_queued", "Job queued", job_id=job_id, source=kind)
        return job

    def set_source_plan(self, job_id: str, plan: dict[str, object]) -> None:
        with self.connect() as connection:
            connection.execute(
                "UPDATE jobs SET source_plan = ?, updated_at = ? WHERE id = ?",
                (json.dumps(plan, ensure_ascii=False), now(), job_id),
            )

    def get(self, job_id: str) -> dict[str, object]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT jobs.*, CASE WHEN job_matches.match_kind = 'recording' THEN job_matches.match_id END "
                "AS recording_id, CASE WHEN job_matches.match_kind = 'release' THEN job_matches.match_id END "
                "AS release_id, job_actions.action AS review_action, job_actions.payload AS review_payload, "
                "(SELECT COUNT(*) FROM job_outputs WHERE job_outputs.job_id = jobs.id) AS output_count FROM jobs "
                "LEFT JOIN job_matches ON job_matches.job_id = jobs.id "
                "LEFT JOIN job_actions ON job_actions.job_id = jobs.id WHERE jobs.id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            raise KeyError(job_id)
        return dict(row)

    def list(self, limit: int = 50, user_id: str | None = None) -> list[dict[str, object]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT jobs.*, CASE WHEN job_matches.match_kind = 'recording' THEN job_matches.match_id END "
                "AS recording_id, CASE WHEN job_matches.match_kind = 'release' THEN job_matches.match_id END "
                "AS release_id, job_actions.action AS review_action, job_actions.payload AS review_payload, "
                "(SELECT COUNT(*) FROM job_outputs WHERE job_outputs.job_id = jobs.id) AS output_count FROM jobs "
                "LEFT JOIN job_matches ON job_matches.job_id = jobs.id "
                "LEFT JOIN job_actions ON job_actions.job_id = jobs.id "
                "WHERE (? IS NULL OR jobs.user_id = ?) ORDER BY created_at DESC LIMIT ?",
                (user_id, user_id, max(1, min(limit, 200))),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_status(self, job_id: str, status: str, message: str, reason_code: str | None = None) -> None:
        current = self.get(job_id)
        with self.connect() as connection:
            connection.execute(
                "UPDATE jobs SET status = ?, message = ?, updated_at = ? WHERE id = ?",
                (status, message, now(), job_id),
            )
        if current["status"] != status:
            self.add_event(
                job_id,
                "job_transition",
                attempt=int(current["attempts"]),
                from_status=str(current["status"]),
                to_status=status,
                reason_code=reason_code,
                details={"message": message},
            )

    def claim_next(self, job_id: str | None = None) -> dict[str, object] | None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if job_id is None:
                row = connection.execute(
                    "SELECT * FROM jobs WHERE status = 'queued' ORDER BY created_at LIMIT 1"
                ).fetchone()
            else:
                row = connection.execute("SELECT * FROM jobs WHERE id = ? AND status = 'queued'", (job_id,)).fetchone()
            if row is None:
                return None
            attempts = int(row["attempts"]) + 1
            connection.execute(
                "UPDATE jobs SET status = 'running', message = 'Starting', attempts = ?, updated_at = ? WHERE id = ?",
                (attempts, now(), row["id"]),
            )
        self.add_event(
            str(row["id"]),
            "attempt_started",
            attempt=attempts,
            from_status="queued",
            to_status="running",
        )
        return self.get(str(row["id"]))

    def interrupt_running(self) -> None:
        with self.connect() as connection:
            rows = connection.execute("SELECT id, attempts, kind FROM jobs WHERE status = 'running'").fetchall()
            connection.execute(
                "UPDATE jobs SET status = 'interrupted', "
                "message = 'Interrupted by application restart', updated_at = ? "
                "WHERE status = 'running'",
                (now(),),
            )
        for row in rows:
            event(
                logger,
                logging.WARNING,
                "job_interrupted",
                "Job interrupted by application restart",
                job_id=row["id"],
                attempt=row["attempts"],
                source=row["kind"],
            )

    def running(self) -> list[dict[str, object]]:
        with self.connect() as connection:
            rows = connection.execute("SELECT id FROM jobs WHERE status = 'running'").fetchall()
        return [self.get(str(row["id"])) for row in rows]

    def retry(self, job_id: str) -> dict[str, object]:
        job = self.get(job_id)
        if job["status"] not in TERMINAL_STATUSES - {"complete"}:
            raise ValueError("only stopped jobs can be retried")
        with self.connect() as connection:
            connection.execute(
                "UPDATE jobs SET status = 'queued', message = 'Queued for retry', updated_at = ? WHERE id = ?",
                (now(), job_id),
            )
        job = self.get(job_id)
        event(logger, logging.INFO, "job_retried", "Job queued for retry", job_id=job_id, source=job["kind"])
        return job

    def restart(self, job_id: str) -> dict[str, object]:
        job = self.get(job_id)
        if job["status"] not in TERMINAL_STATUSES - {"complete"}:
            raise ValueError("only stopped jobs can be started over")
        shutil.rmtree(self.config.rejected_dir / f"{job_id}-{job['attempts']}", ignore_errors=True)
        with self.connect() as connection:
            connection.execute("DELETE FROM job_matches WHERE job_id = ?", (job_id,))
            connection.execute("DELETE FROM job_actions WHERE job_id = ?", (job_id,))
            connection.execute(
                "UPDATE jobs SET status = 'queued', message = 'Starting over', updated_at = ? WHERE id = ?",
                (now(), job_id),
            )
        self.add_event(
            job_id,
            "job_restarted",
            attempt=int(job["attempts"]),
            from_status=str(job["status"]),
            to_status="queued",
        )
        return self.get(job_id)

    def select_match(self, job_id: str, recording_id: str) -> dict[str, object]:
        job = self.get(job_id)
        if job["status"] not in {"rejected", "needs_review"}:
            raise ValueError("only rejected jobs can be reviewed")
        with self.connect() as connection:
            connection.execute("DELETE FROM job_actions WHERE job_id = ?", (job_id,))
            connection.execute(
                "INSERT INTO job_matches VALUES (?, ?, 'recording') "
                "ON CONFLICT(job_id) DO UPDATE SET match_id = excluded.match_id, match_kind = excluded.match_kind",
                (job_id, recording_id),
            )
            connection.execute(
                "UPDATE jobs SET status = 'queued', message = 'Selected match queued', updated_at = ? WHERE id = ?",
                (now(), job_id),
            )
        job = self.get(job_id)
        event(
            logger,
            logging.INFO,
            "review_selected",
            "Selected match queued",
            job_id=job_id,
            attempt=job["attempts"],
            source=job["kind"],
            recording_id=recording_id,
        )
        return job

    def select_release(self, job_id: str, release_id: str) -> dict[str, object]:
        job = self.get(job_id)
        if job["status"] not in {"rejected", "needs_review"}:
            raise ValueError("only rejected jobs can be reviewed")
        with self.connect() as connection:
            connection.execute("DELETE FROM job_actions WHERE job_id = ?", (job_id,))
            connection.execute(
                "INSERT INTO job_matches VALUES (?, ?, 'release') "
                "ON CONFLICT(job_id) DO UPDATE SET match_id = excluded.match_id, match_kind = excluded.match_kind",
                (job_id, release_id),
            )
            connection.execute(
                "UPDATE jobs SET status = 'queued', message = 'Selected release queued', updated_at = ? WHERE id = ?",
                (now(), job_id),
            )
        return self.get(job_id)

    def import_review(self, job_id: str, values: dict[str, object]) -> dict[str, object]:
        job = self.get(job_id)
        if job["status"] not in {"rejected", "needs_review"}:
            raise ValueError("only jobs awaiting review can submit metadata")
        metadata = normalize_review(values)
        with self.connect() as connection:
            connection.execute("DELETE FROM job_matches WHERE job_id = ?", (job_id,))
            connection.execute(
                "INSERT INTO job_actions (job_id, action, payload) VALUES (?, 'review_import', ?) "
                "ON CONFLICT(job_id) DO UPDATE SET action = excluded.action, payload = excluded.payload",
                (job_id, json.dumps(metadata, ensure_ascii=False)),
            )
            connection.execute(
                "UPDATE jobs SET status = 'queued', message = 'Reviewed metadata queued', updated_at = ? WHERE id = ?",
                (now(), job_id),
            )
        result = self.get(job_id)
        self.add_event(
            job_id,
            "review_action_submitted",
            attempt=int(result["attempts"]),
            to_status="queued",
            details={"action": "review_import", "mode": metadata["mode"]},
        )
        return result

    def cancel(self, job_id: str) -> dict[str, object]:
        with self.connect() as connection:
            result = connection.execute(
                "UPDATE jobs SET status = 'cancelled', message = 'Cancelled', updated_at = ? "
                "WHERE id = ? AND status IN ('queued', 'running')",
                (now(), job_id),
            )
        if not result.rowcount:
            self.get(job_id)
            raise ValueError("only queued or running jobs can be cancelled")
        job = self.get(job_id)
        event(
            logger,
            logging.WARNING,
            "job_cancelled",
            "Job cancelled",
            job_id=job_id,
            attempt=job["attempts"],
            source=job["kind"],
        )
        return job

    def complete(self, job_id: str, message: str) -> bool:
        with self.connect() as connection:
            result = connection.execute(
                "UPDATE jobs SET status = 'complete', message = ?, updated_at = ? WHERE id = ? AND status = 'running'",
                (message, now(), job_id),
            )
            if result.rowcount:
                job = connection.execute("SELECT user_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
                if job["user_id"] is not None:
                    self._publish_entries(connection, job_id, job["user_id"])
        completed = bool(result.rowcount)
        if completed:
            job = self.get(job_id)
            self.add_event(
                job_id,
                "attempt_finished",
                attempt=int(job["attempts"]),
                from_status="running",
                to_status="complete",
                details={"message": message, "outputs": int(job["output_count"])},
            )
        return completed

    def record_reused(self, job_id: str, values: list[dict[str, object]]) -> None:
        manifest = self.config.output_events_dir / f"{job_id}-reused.jsonl"
        manifest.write_text("".join(json.dumps(value, ensure_ascii=False) + "\n" for value in values))
        self.record_outputs(job_id, manifest)
        job = self.get(job_id)
        self.add_event(
            job_id,
            "tracks_reused",
            attempt=int(job["attempts"]),
            reason_code="duplicate_existing_item",
            details={"count": len(values), "beets_item_ids": [value["beets_item_id"] for value in values]},
        )

    def forget_outputs(self, job_id: str, item_ids: list[int]) -> None:
        if not item_ids:
            return
        with self.connect() as connection:
            connection.executemany(
                "DELETE FROM job_outputs WHERE job_id = ? AND beets_item_id = ?",
                [(job_id, item_id) for item_id in item_ids],
            )

    def record_outputs(self, job_id: str, manifest: Path) -> None:
        if not manifest.is_file():
            return
        library = self.config.library_dir.resolve()
        records: list[tuple[object, ...]] = []
        for line in manifest.read_text().splitlines():
            value = json.loads(line)
            path = Path(value["path"]).resolve()
            try:
                path.relative_to(library)
            except ValueError as error:
                raise RuntimeError(f"Beets reported output outside the library: {path}") from error
            if not path.is_file():
                raise RuntimeError(f"Beets reported missing output: {path}")
            records.append(
                (
                    job_id,
                    int(value["beets_item_id"]),
                    str(path),
                    value.get("title"),
                    value.get("artist"),
                    value.get("album"),
                    value.get("albumartist"),
                    value.get("mb_trackid"),
                    value.get("mb_albumid"),
                    value.get("format"),
                    now(),
                    value.get("beets_album_id"),
                )
            )
        with self.connect() as connection:
            connection.executemany(
                "INSERT INTO job_outputs "
                "(job_id, beets_item_id, path, title, artist, album, albumartist, mb_trackid, mb_albumid, "
                "media_format, created_at, beets_album_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(job_id, beets_item_id) DO UPDATE SET path = excluded.path, "
                "title = excluded.title, artist = excluded.artist, album = excluded.album, "
                "albumartist = excluded.albumartist, mb_trackid = excluded.mb_trackid, "
                "mb_albumid = excluded.mb_albumid, media_format = excluded.media_format, "
                "beets_album_id = excluded.beets_album_id",
                records,
            )

    def outputs(self, job_id: str) -> list[dict[str, object]]:
        self.get(job_id)
        return self.outputs_by_job([job_id])[job_id]

    def outputs_by_job(self, job_ids: list[str]) -> dict[str, list[dict[str, object]]]:
        result: dict[str, list[dict[str, object]]] = {job_id: [] for job_id in job_ids}
        if not job_ids:
            return result
        placeholders = ", ".join("?" for _ in job_ids)
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT job_outputs.*, library_tracks.entry_id FROM job_outputs "
                f"LEFT JOIN library_tracks USING (beets_item_id) WHERE job_id IN ({placeholders}) "
                "ORDER BY job_id, album, path",
                job_ids,
            ).fetchall()
        for row in rows:
            value = dict(row)
            result[str(row["job_id"])].append(value)
        return result

    def diagnosis(self, job_id: str) -> dict[str, object]:
        job = self.get(job_id)
        with self.connect() as connection:
            events = [
                {**dict(row), "details": json.loads(row["details"]) if row["details"] else None}
                for row in connection.execute(
                    "SELECT attempt, event, from_status, to_status, reason_code, details, created_at "
                    "FROM job_events WHERE job_id = ? ORDER BY id",
                    (job_id,),
                )
            ]
        warnings: list[dict[str, str]] = []
        if job["status"] != "complete" and int(job["output_count"]):
            warnings.append({"code": "partial_commit", "message": "The job has outputs but is not complete."})
        duplicate_retries = sum(event["reason_code"] == "duplicate_existing_item" for event in events)
        if duplicate_retries > 1:
            warnings.append(
                {"code": "retry_without_policy_change", "message": "The same duplicate decision repeated."}
            )
        return {
            "job": job,
            "outputs": self.outputs(job_id),
            "events": events,
            "warnings": warnings,
        }

    def ensure_purgeable(self, job_id: str, *, item_ids: list[int] | None = None) -> None:
        if item_ids is None:
            media_query = "SELECT 1 FROM job_outputs JOIN library_tracks USING (beets_item_id) WHERE job_id = ?"
            parameters: list[object] = [job_id, job_id]
        else:
            placeholders = ", ".join("?" for _ in item_ids) or "NULL"
            media_query = f"SELECT 1 FROM library_tracks WHERE beets_item_id IN ({placeholders})"
            parameters = [job_id, *item_ids]
        with self.connect() as connection:
            published = connection.execute(
                "SELECT 1 FROM job_entries WHERE job_id = ? UNION ALL " + media_query + " LIMIT 1", parameters,
            ).fetchone()
        if published:
            raise ValueError("job resolves to collection media; remove collection membership instead of purging")

    def purge(self, job_id: str) -> None:
        self.ensure_purgeable(job_id)
        job = self.get(job_id)
        if job["status"] not in TERMINAL_STATUSES:
            raise ValueError("only stopped jobs can be purged")

        def remove(path: Path) -> None:
            if path.is_symlink() or path.is_file():
                path.unlink(missing_ok=True)
            elif path.is_dir():
                shutil.rmtree(path)

        for root in (self.config.staging_dir, self.config.rejected_dir):
            for path in root.glob(f"{job_id}-*"):
                remove(path)
        for path in self.config.logs_dir.glob(f"{job_id}-*.log"):
            remove(path)
        for path in self.config.output_events_dir.glob(f"{job_id}-*.jsonl"):
            remove(path)
        upload = Path(str(job["input"])).resolve()
        try:
            upload.relative_to(self.config.uploads_dir.resolve())
        except ValueError:
            pass
        else:
            remove(upload)

        with self.connect() as connection:
            connection.execute("DELETE FROM job_matches WHERE job_id = ?", (job_id,))
            connection.execute("DELETE FROM job_actions WHERE job_id = ?", (job_id,))
            connection.execute("DELETE FROM job_outputs WHERE job_id = ?", (job_id,))
            connection.execute("DELETE FROM job_events WHERE job_id = ?", (job_id,))
            connection.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
