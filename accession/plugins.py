from __future__ import annotations

import importlib.metadata
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable
from urllib.parse import urlparse

from .state import Config

PLUGIN_API_VERSION = 1
ENTRY_POINT_GROUP = "accession.sources"
PROVIDER_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


@dataclass(frozen=True)
class SourcePlan:
    """Declarative hints supplied by a source provider for import handling."""

    album_grouping: str = "all"
    embedded_metadata_fallback: bool = False
    default_review_mode: str = "album"

    def __post_init__(self) -> None:
        if self.album_grouping not in {"all", "same_directory", "none"}:
            raise ValueError("album_grouping must be 'all', 'same_directory', or 'none'")
        if not isinstance(self.embedded_metadata_fallback, bool):
            raise ValueError("embedded_metadata_fallback must be a boolean")
        if self.default_review_mode not in {"album", "tracks"}:
            raise ValueError("default_review_mode must be 'album' or 'tracks'")

    def to_dict(self) -> dict[str, object]:
        return {
            "album_grouping": self.album_grouping,
            "embedded_metadata_fallback": self.embedded_metadata_fallback,
            "default_review_mode": self.default_review_mode,
        }

    @classmethod
    def from_dict(cls, values: object) -> SourcePlan:
        if not isinstance(values, dict):
            raise ValueError("source plan must be an object")
        return cls(
            album_grouping=str(values.get("album_grouping", "all")),
            embedded_metadata_fallback=values.get("embedded_metadata_fallback", False),  # type: ignore[arg-type]
            default_review_mode=str(values.get("default_review_mode", "album")),
        )


@dataclass(frozen=True)
class AuthStatus:
    authenticated: bool
    message: str = ""


@dataclass(frozen=True)
class StageContext:
    """Core services exposed to a provider while staging source files."""

    config: Config
    job_id: str
    attempt: int
    source: str
    output_dir: Path
    log_file: Path
    _run_tool: Callable[
        [str, int, str, str, list[str], Path, dict[str, str] | None],
        None,
    ]

    def run_tool(
        self,
        stage: str,
        tool: str,
        command: list[str],
        extra_environment: dict[str, str] | None = None,
    ) -> None:
        self._run_tool(
            self.job_id,
            self.attempt,
            stage,
            tool,
            [str(part) for part in command],
            self.log_file,
            extra_environment,
        )


@runtime_checkable
class SourceProvider(Protocol):
    api_version: int
    id: str
    label: str
    accepts_url: bool

    def default_plan(self, config: Config) -> SourcePlan: ...

    def initialize(self, config: Config) -> None: ...

    def validate(self, config: Config) -> None: ...

    def auth_status(self, config: Config) -> AuthStatus | None: ...

    def supports_url(self, value: str) -> bool: ...

    def stage(self, ctx: StageContext, value: str) -> SourcePlan | None: ...


class ProviderRegistry:
    def __init__(self, providers: list[SourceProvider] | None = None) -> None:
        self._providers: dict[str, SourceProvider] = {}
        for provider in providers or []:
            self.register(provider)

    def register(self, provider: SourceProvider) -> None:
        version = getattr(provider, "api_version", None)
        provider_id = getattr(provider, "id", None)
        label = getattr(provider, "label", None)
        if version != PLUGIN_API_VERSION:
            raise RuntimeError(
                f"source provider {provider_id or '<unknown>'} requires plugin API version {version!r}, "
                f"expected {PLUGIN_API_VERSION}"
            )
        if not isinstance(provider_id, str) or not PROVIDER_ID_PATTERN.match(provider_id):
            raise RuntimeError(f"invalid source provider id: {provider_id!r}")
        if not isinstance(label, str) or not label.strip():
            raise RuntimeError(f"source provider {provider_id} must define a label")
        if not isinstance(getattr(provider, "accepts_url", None), bool):
            raise RuntimeError(f"source provider {provider_id} must define accepts_url")
        for method in ("default_plan", "stage"):
            if not callable(getattr(provider, method, None)):
                raise RuntimeError(f"source provider {provider_id} must implement {method}()")
        if provider.accepts_url and not callable(getattr(provider, "supports_url", None)):
            raise RuntimeError(f"URL source provider {provider_id} must implement supports_url()")
        if provider_id in self._providers:
            raise RuntimeError(f"duplicate source provider id: {provider_id}")
        self._providers[provider_id] = provider

    def get(self, provider_id: str) -> SourceProvider | None:
        return self._providers.get(provider_id)

    def require(self, provider_id: str) -> SourceProvider:
        provider = self.get(provider_id)
        if provider is None:
            raise RuntimeError(f"source provider is not installed: {provider_id}")
        return provider

    @property
    def providers(self) -> tuple[SourceProvider, ...]:
        return tuple(self._providers.values())

    def url_providers(self) -> list[SourceProvider]:
        return [provider for provider in self.providers if provider.accepts_url]

    def source_label(self, provider_id: str) -> str:
        provider = self.get(provider_id)
        return provider.label if provider is not None else provider_id

    def classify_url(self, value: str) -> str:
        candidate = value.strip()
        parsed = urlparse(candidate)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("a valid HTTP or HTTPS URL is required")
        for provider in self.url_providers():
            supports = getattr(provider, "supports_url", None)
            if callable(supports) and supports(candidate):
                return provider.id
        raise ValueError("URL is not supported by any installed source provider")

    def auth_statuses(self, config: Config) -> list[dict[str, object]]:
        statuses: list[dict[str, object]] = []
        for provider in self.providers:
            method = getattr(provider, "auth_status", None)
            status = method(config) if callable(method) else None
            if status is None:
                continue
            if not isinstance(status, AuthStatus):
                raise RuntimeError(f"source provider {provider.id} returned an invalid auth status")
            statuses.append(
                {
                    "provider": provider.id,
                    "label": provider.label,
                    "authenticated": status.authenticated,
                    "message": status.message,
                }
            )
        return statuses

    def initialize(self, config: Config) -> None:
        for provider in self.providers:
            method = getattr(provider, "initialize", None)
            if callable(method):
                method(config)

    def validate(self, config: Config) -> None:
        for provider in self.providers:
            method = getattr(provider, "validate", None)
            if callable(method):
                method(config)


class ArchiveProvider:
    api_version = PLUGIN_API_VERSION
    id = "archive"
    label = "ZIP archive"
    accepts_url = False

    def default_plan(self, config: Config) -> SourcePlan:
        return SourcePlan(album_grouping="all", default_review_mode="album")

    def stage(self, ctx: StageContext, value: str) -> SourcePlan:
        from .core import safe_extract_zip

        safe_extract_zip(ctx.config, Path(value), ctx.output_dir)
        return self.default_plan(ctx.config)


class LocalProvider:
    api_version = PLUGIN_API_VERSION
    id = "local"
    label = "Local files"
    accepts_url = False

    def default_plan(self, config: Config) -> SourcePlan:
        return SourcePlan(album_grouping="all", default_review_mode="album")

    def stage(self, ctx: StageContext, value: str) -> SourcePlan:
        import shutil

        shutil.copytree(Path(value), ctx.output_dir, dirs_exist_ok=True)
        return self.default_plan(ctx.config)


def load_registry() -> ProviderRegistry:
    registry = ProviderRegistry([ArchiveProvider(), LocalProvider()])
    entry_points = importlib.metadata.entry_points()
    if hasattr(entry_points, "select"):
        selected = entry_points.select(group=ENTRY_POINT_GROUP)
    else:
        selected = entry_points.get(ENTRY_POINT_GROUP, [])
    for entry_point in selected:
        try:
            loaded = entry_point.load()
            provider = loaded() if isinstance(loaded, type) else loaded
            registry.register(provider)
        except Exception as error:
            raise RuntimeError(f"could not load source plugin {entry_point.name}: {error}") from error
    return registry


def job_plan(config: Config, job: dict[str, object], registry: ProviderRegistry) -> SourcePlan:
    raw = job.get("source_plan")
    if isinstance(raw, str) and raw.strip():
        try:
            return SourcePlan.from_dict(json.loads(raw))
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    provider = registry.get(str(job.get("kind", "")))
    if provider is not None:
        return provider.default_plan(config)
    return SourcePlan()
