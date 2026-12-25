"""Strict source and generated-index models for the Workshop Registry."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

SEMVER_PATTERN = re.compile(
    r"^(0|[1-9]\d*)\."
    r"(0|[1-9]\d*)\."
    r"(0|[1-9]\d*)"
    r"(?:-"
    r"(?:0|[1-9]\d*|[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|[A-Za-z-][0-9A-Za-z-]*))*"
    r")?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
MODULE_ID_PATTERN = re.compile(
    r"^[a-z0-9]+(?:[.-][a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?)*$"
)
ALLOWED_PERMISSION_NAMES = frozenset(
    {
        "image.pick",
        "project.storage",
        "color-library.read",
        "handoff.image",
        "material.import",
    }
)
# Manifest v2 backend declarations; must stay identical to Lumina's host.
BACKEND_API_VERSION = "1.1.0"
DOWNLOAD_SOURCES_API_VERSION = "1.2.0"
MATERIAL_IMPORT_API_VERSION = "1.2.0"
BACKEND_PYTHON_VERSIONS = frozenset({"3.12"})
BACKEND_PLATFORMS = frozenset({"windows-x86_64", "linux-x86_64", "macos-arm64"})
BACKEND_CAPABILITY_NAMES = frozenset({"network", "subprocess", "external-files"})
_BACKEND_ID = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_MODEL_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SAFE_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BACKEND_PATH = re.compile(
    r"^backend/(?:[A-Za-z0-9_][A-Za-z0-9._-]{0,127}/){0,8}"
    r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$"
)
_PYLOCK_NAME = re.compile(r"^pylock(?:\.[A-Za-z0-9_-]+)?\.toml$")


def validate_semver(value: str) -> str:
    """Return an exact SemVer value."""

    if SEMVER_PATTERN.fullmatch(value) is None:
        raise ValueError("value must be valid SemVer")
    return value


def semver_sort_key(
    value: str,
) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    """Return a SemVer precedence key that ignores build metadata."""

    validate_semver(value)
    without_build = value.split("+", 1)[0]
    core, separator, prerelease = without_build.partition("-")
    major, minor, patch = (int(part) for part in core.split("."))
    if not separator:
        return major, minor, patch, 1, ()
    identifiers: list[tuple[int, int | str]] = []
    for identifier in prerelease.split("."):
        if identifier.isdigit():
            identifiers.append((0, int(identifier)))
        else:
            identifiers.append((1, identifier))
    return major, minor, patch, 0, tuple(identifiers)


def compare_semver(left: str, right: str) -> int:
    """Compare two valid SemVer values by precedence."""

    left_key = semver_sort_key(left)
    right_key = semver_sort_key(right)
    return (left_key > right_key) - (left_key < right_key)


class StrictFrozenModel(BaseModel):
    """Immutable model with a closed schema and JSON aliases."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=False,
    )


class LocalizedText(StrictFrozenModel):
    zh_cn: str = Field(alias="zh-CN", min_length=1, max_length=200)
    en_us: str = Field(alias="en-US", min_length=1, max_length=200)

    @field_validator("zh_cn", "en_us")
    @classmethod
    def text_must_not_be_blank(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("localized text must not be blank")
        return normalized


class ApiRange(StrictFrozenModel):
    minimum: str = Field(alias="min")
    max_exclusive: str = Field(alias="maxExclusive")

    @field_validator("minimum", "max_exclusive")
    @classmethod
    def versions_are_semver(cls, value: str) -> str:
        return validate_semver(value)

    @model_validator(mode="after")
    def maximum_is_after_minimum(self) -> ApiRange:
        if compare_semver(self.max_exclusive, self.minimum) <= 0:
            raise ValueError("Workshop API maxExclusive must exceed min")
        return self


class LuminaRange(StrictFrozenModel):
    minimum: str = Field(alias="min")

    @field_validator("minimum")
    @classmethod
    def version_is_semver(cls, value: str) -> str:
        return validate_semver(value)


class Permission(StrictFrozenModel):
    name: str
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("name")
    @classmethod
    def permission_is_known(cls, value: str) -> str:
        if value not in ALLOWED_PERMISSION_NAMES:
            raise ValueError(f"unknown permission: {value}")
        return value

    @field_validator("reason")
    @classmethod
    def reason_is_not_blank(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("permission reason must not be blank")
        return normalized


class ManifestPermission(Permission):
    # Registry v1 records retain the plain default reason.
    reason_i18n: LocalizedText | None = Field(default=None, alias="reasonI18n")


def catalog_permissions(permissions: Iterable[Permission]) -> tuple[Permission, ...]:
    """Project manifest permissions into the unchanged signed v1 format."""
    return tuple(Permission(name=item.name, reason=item.reason) for item in permissions)


def _validate_permission_api(permissions: Iterable[Permission], minimum: str) -> None:
    if any(item.name == "material.import" for item in permissions) and compare_semver(
        minimum, MATERIAL_IMPORT_API_VERSION
    ) < 0:
        raise ValueError("material.import requires workshopApi.min >= 1.2.0")


class Entrypoints(StrictFrozenModel):
    ui: str

    @field_validator("ui")
    @classmethod
    def entry_is_fixed(cls, value: str) -> str:
        if value != "ui/index.html":
            raise ValueError("UI entrypoint must be ui/index.html")
        return value


def _backend_path(value: str, suffix: str) -> str:
    if (
        _BACKEND_PATH.fullmatch(value) is None
        or ".." in value.split("/")
        or not value.endswith(suffix)
    ):
        raise ValueError(f"backend path must be backend/...{suffix}")
    return value


def _backend_lock(value: str) -> str:
    _backend_path(value, ".toml")
    if _PYLOCK_NAME.fullmatch(value.rsplit("/", 1)[-1]) is None:
        raise ValueError(
            "backend lock must be named pylock.toml or pylock.<name>.toml"
        )
    return value


def _known_platforms(values: tuple[str, ...]) -> bool:
    return set(values) <= BACKEND_PLATFORMS and len(set(values)) == len(values)


def _https_download_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
        or parsed.password is not None or parsed.fragment
    ):
        raise ValueError("URL must be credential-free HTTPS")
    return value


def _unique_urls(values: tuple[str, ...]) -> tuple[str, ...]:
    if len(values) != len(set(values)):
        raise ValueError("download URLs must be unique")
    return values


def _python_mirror(value: str) -> str:
    if urlsplit(value).query:
        raise ValueError("Python mirror prefixes cannot include a query string")
    return value.rstrip("/")


DownloadURL = Annotated[
    str, Field(max_length=2048), AfterValidator(_https_download_url)
]
DownloadMirrors = Annotated[
    tuple[DownloadURL, ...],
    Field(min_length=1, max_length=8),
    AfterValidator(_unique_urls),
]
PythonMirror = Annotated[DownloadURL, AfterValidator(_python_mirror)]
FileDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class BackendDownloadSources(StrictFrozenModel):
    python: tuple[PythonMirror, ...] | None = Field(
        default=None, min_length=1, max_length=8
    )
    wheels: dict[FileDigest, DownloadMirrors] | None = Field(
        default=None, min_length=1, max_length=1024
    )

    @field_validator("python")
    @classmethod
    def python_mirrors_are_unique(
        cls, values: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        return _unique_urls(values) if values is not None else None


class BackendCapability(StrictFrozenModel):
    name: str
    reason: str = Field(min_length=1, max_length=500)
    reason_i18n: LocalizedText | None = Field(default=None, alias="reasonI18n")

    @field_validator("name")
    @classmethod
    def capability_is_known(cls, value: str) -> str:
        if value not in BACKEND_CAPABILITY_NAMES:
            raise ValueError(f"unknown backend capability: {value}")
        return value


class BackendModelFile(StrictFrozenModel):
    id: str
    file_name: str = Field(alias="fileName")
    url: DownloadURL
    mirrors: DownloadMirrors | None = None
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(alias="bytes", gt=0, le=16 * 1024 * 1024 * 1024)
    license: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def fields_are_safe(self) -> BackendModelFile:
        if (
            _MODEL_ID.fullmatch(self.id) is None
            or _SAFE_FILE_NAME.fullmatch(self.file_name) is None
            or self.file_name.endswith(".")
        ):
            raise ValueError("backend download file declaration is invalid")
        if self.url in (self.mirrors or ()):
            raise ValueError("a download mirror cannot repeat the primary URL")
        return self


class BackendVariant(StrictFrozenModel):
    id: str
    name: LocalizedText
    description: LocalizedText
    lock: str
    platforms: tuple[str, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def variant_is_valid(self) -> BackendVariant:
        _backend_lock(self.lock)
        if _BACKEND_ID.fullmatch(self.id) is None or self.id == "cpu":
            raise ValueError("variant id is invalid or reserved")
        if not _known_platforms(self.platforms):
            raise ValueError("variant platforms are invalid")
        return self


class BackendDeclaration(StrictFrozenModel):
    entry: str
    python: str
    lock: str
    platforms: tuple[str, ...] = Field(min_length=1, max_length=8)
    capabilities: tuple[BackendCapability, ...] = Field(default=(), max_length=8)
    models: tuple[BackendModelFile, ...] = Field(default=(), max_length=32)
    artifacts: tuple[BackendModelFile, ...] | None = Field(
        default=None, min_length=1, max_length=32
    )
    download_sources: BackendDownloadSources | None = Field(
        default=None, alias="downloadSources"
    )
    variants: tuple[BackendVariant, ...] = Field(default=(), max_length=4)
    idle_timeout_seconds: int | None = Field(
        default=None,
        alias="idleTimeoutSeconds",
        ge=30,
        le=3600,
    )

    @model_validator(mode="after")
    def declaration_is_consistent(self) -> BackendDeclaration:
        _backend_path(self.entry, ".py")
        _backend_lock(self.lock)
        if self.python not in BACKEND_PYTHON_VERSIONS:
            raise ValueError("backend Python version is not supported")
        if not _known_platforms(self.platforms):
            raise ValueError("backend platforms are invalid")
        for label, values in (
            ("capabilities", [item.name for item in self.capabilities]),
            ("download file ids", [item.id for item in self.download_files]),
            (
                "download file names",
                [item.file_name.casefold() for item in self.download_files],
            ),
            ("variant ids", [item.id for item in self.variants]),
            ("locks", [self.lock, *(item.lock for item in self.variants)]),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"backend {label} must be unique")
        if "windows-x86_64" in self.platforms and any(
            PureWindowsPath(item.file_name).is_reserved()
            for item in self.download_files
        ):
            raise ValueError("download file name is reserved on Windows")
        for variant in self.variants:
            if not set(variant.platforms) <= set(self.platforms):
                raise ValueError("variant platforms must be backend platforms")
        return self

    @property
    def download_files(self) -> tuple[BackendModelFile, ...]:
        return (*self.models, *(self.artifacts or ()))

    def referenced_files(self) -> tuple[str, ...]:
        locks = {self.lock, *(item.lock for item in self.variants)}
        return tuple(sorted({self.entry, *locks}))


class WorkshopProjectSnapshots(StrictFrozenModel):
    protocol: Literal[1]
    schemas: tuple[str, ...] = Field(min_length=1, max_length=32)

    @field_validator("schemas")
    @classmethod
    def schemas_are_bounded(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value) or any(
            not item or len(item) > 128 for item in value
        ):
            raise ValueError("invalid project snapshot schemas")
        return value


class WorkshopManifest(StrictFrozenModel):
    manifest_version: Literal[1] = Field(alias="manifestVersion")
    id: str = Field(min_length=3, max_length=128)
    version: str
    name: LocalizedText
    description: LocalizedText
    publisher: str = Field(min_length=1, max_length=200)
    workshop_api: ApiRange = Field(alias="workshopApi")
    lumina_version: LuminaRange = Field(alias="luminaVersion")
    entrypoints: Entrypoints
    permissions: tuple[ManifestPermission, ...] = Field(max_length=32)
    project_snapshots: WorkshopProjectSnapshots | None = Field(
        default=None, alias="projectSnapshots"
    )

    @field_validator("id")
    @classmethod
    def module_id_is_safe(cls, value: str) -> str:
        return _validate_module_id(value)

    @field_validator("version")
    @classmethod
    def version_is_semver(cls, value: str) -> str:
        return validate_semver(value)

    @field_validator("publisher")
    @classmethod
    def publisher_is_not_blank(cls, value: str) -> str:
        return _validate_publisher(value)

    @model_validator(mode="after")
    def permissions_are_unique(self) -> WorkshopManifest:
        _validate_permission_api(self.permissions, self.workshop_api.minimum)
        permission_names = [
            permission.name for permission in self.permissions
        ]
        if len(permission_names) != len(set(permission_names)):
            raise ValueError("manifest contains duplicate permissions")
        if self.project_snapshots and "project.storage" not in permission_names:
            raise ValueError("project snapshots require project.storage permission")
        if (
            any("reason_i18n" in item.model_fields_set for item in self.permissions)
            and compare_semver(
                self.workshop_api.minimum, DOWNLOAD_SOURCES_API_VERSION
            ) < 0
        ):
            raise ValueError(
                "localized permission reasons require workshopApi.min >= 1.2.0"
            )
        return self


class WorkshopManifestV2(StrictFrozenModel):
    """Manifest with a host-managed backend (Workshop API >= 1.1.0)."""

    manifest_version: Literal[2] = Field(alias="manifestVersion")
    id: str = Field(min_length=3, max_length=128)
    version: str
    name: LocalizedText
    description: LocalizedText
    publisher: str = Field(min_length=1, max_length=200)
    workshop_api: ApiRange = Field(alias="workshopApi")
    lumina_version: LuminaRange = Field(alias="luminaVersion")
    entrypoints: Entrypoints
    permissions: tuple[ManifestPermission, ...] = Field(max_length=32)
    # The host accepts project snapshots on v1 and v2 manifests alike.
    project_snapshots: WorkshopProjectSnapshots | None = Field(
        default=None, alias="projectSnapshots"
    )
    backend: BackendDeclaration

    @model_validator(mode="after")
    def backend_requires_backend_api(self) -> WorkshopManifestV2:
        _validate_module_id(self.id)
        validate_semver(self.version)
        _validate_publisher(self.publisher)
        _validate_permission_api(self.permissions, self.workshop_api.minimum)
        names = [permission.name for permission in self.permissions]
        if len(names) != len(set(names)):
            raise ValueError("manifest contains duplicate permissions")
        if self.project_snapshots and "project.storage" not in names:
            raise ValueError("project snapshots require project.storage permission")
        backend = self.backend
        has_new_fields = (
            bool({"download_sources", "artifacts"} & backend.model_fields_set)
            or any("mirrors" in item.model_fields_set for item in backend.models)
            or any(
                "reason_i18n" in item.model_fields_set
                for item in (*self.permissions, *backend.capabilities)
            )
        )
        minimum = (
            DOWNLOAD_SOURCES_API_VERSION if has_new_fields else BACKEND_API_VERSION
        )
        if compare_semver(self.workshop_api.minimum, minimum) < 0:
            raise ValueError(f"backend modules require workshopApi.min >= {minimum}")
        return self


native_platforms = ("darwin", "win32", "linux", "web")
NativePlatform = Literal["darwin", "win32", "linux", "web"]


class HardwareMatch(StrictFrozenModel):
    device_models: tuple[str, ...] = Field(min_length=1, max_length=64)

    @field_validator("device_models")
    @classmethod
    def device_models_are_lowercase(
        cls, values: tuple[str, ...]
    ) -> tuple[str, ...]:
        normalized: list[str] = []
        for item in values:
            cleaned = item.strip()
            if not cleaned or cleaned != cleaned.lower():
                raise ValueError(
                    "device_models entries must be non-empty lowercase strings"
                )
            normalized.append(cleaned)
        if len(normalized) != len(set(normalized)):
            raise ValueError("device_models must be unique")
        return tuple(normalized)


def normalize_localized_text(
    value: str | LocalizedText | None,
    fallback: str | LocalizedText | None = None,
) -> LocalizedText | None:
    """Normalize a single string or bilingual object into LocalizedText."""

    if isinstance(value, LocalizedText):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return LocalizedText.model_validate(
                {"zh-CN": stripped, "en-US": stripped}
            )
    if fallback is not None:
        return normalize_localized_text(fallback)
    return None


class WorkshopManifestV3(BaseModel):
    """Native module manifest (manifestVersion: 3)."""

    model_config = ConfigDict(
        extra="ignore",
        frozen=True,
        populate_by_name=False,
    )

    manifest_version: Literal[3] = Field(alias="manifestVersion")
    id: str = Field(min_length=3, max_length=128)
    version: str
    name: str | LocalizedText
    summary: str | LocalizedText | None = None
    description: str | LocalizedText | None = None
    publisher: str | None = Field(default=None, min_length=1, max_length=200)
    native_api: ApiRange = Field(alias="nativeApi")
    lumina_version: LuminaRange | None = Field(
        default=None, alias="luminaVersion"
    )
    required_capabilities: tuple[str, ...] = Field(
        default=(), alias="requiredCapabilities", max_length=32
    )
    hardware_match: HardwareMatch | None = Field(
        default=None, alias="hardwareMatch"
    )
    platforms: tuple[NativePlatform, ...] | None = Field(
        default=None, min_length=1, max_length=4
    )

    @field_validator("id")
    @classmethod
    def module_id_is_safe(cls, value: str) -> str:
        return _validate_module_id(value)

    @field_validator("version")
    @classmethod
    def version_is_semver(cls, value: str) -> str:
        return validate_semver(value)

    @field_validator("publisher")
    @classmethod
    def publisher_is_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_publisher(value)

    @field_validator("name")
    @classmethod
    def name_is_not_blank(
        cls, value: str | LocalizedText
    ) -> str | LocalizedText:
        if isinstance(value, str) and not value.strip():
            raise ValueError("name must not be blank")
        return value

    @field_validator("required_capabilities")
    @classmethod
    def capabilities_are_unique(
        cls, values: tuple[str, ...]
    ) -> tuple[str, ...]:
        cleaned = tuple(item.strip() for item in values)
        if any(not item for item in cleaned):
            raise ValueError("requiredCapabilities must not contain blanks")
        if len(cleaned) != len(set(cleaned)):
            raise ValueError("requiredCapabilities must be unique")
        return cleaned

    @field_validator("platforms")
    @classmethod
    def platforms_are_unique(
        cls, values: tuple[NativePlatform, ...] | None
    ) -> tuple[NativePlatform, ...] | None:
        if values is None:
            return None
        if len(values) != len(set(values)):
            raise ValueError("platforms must be unique")
        return values


AnyWorkshopManifest = WorkshopManifest | WorkshopManifestV2 | WorkshopManifestV3


class InspectedPackage(StrictFrozenModel):
    archive_path: Path
    manifest: WorkshopManifest | WorkshopManifestV2 | WorkshopManifestV3
    entry_html: str | None = None
    compressed_bytes: int = Field(ge=0)
    unpacked_bytes: int = Field(ge=0)
    archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    member_names: tuple[str, ...]
    icon_png: bytes | None = None


class Revocation(StrictFrozenModel):
    reason_code: str = Field(
        alias="reasonCode",
        pattern=r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$",
        min_length=2,
        max_length=80,
    )
    severity: Literal["low", "medium", "high", "critical"]
    message: LocalizedText


class VersionBase(StrictFrozenModel):
    version: str
    release_tag: str = Field(alias="releaseTag", min_length=2, max_length=160)
    asset_name: str = Field(alias="assetName", min_length=1, max_length=240)
    asset_bytes: int = Field(
        alias="assetBytes",
        gt=0,
        le=100 * 1024 * 1024,
    )
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    manifest_sha256: str = Field(
        alias="manifestSha256",
        pattern=r"^[0-9a-f]{64}$",
    )
    workshop_api: ApiRange = Field(alias="workshopApi")
    lumina_version: LuminaRange = Field(alias="luminaVersion")
    permissions: tuple[Permission, ...] = Field(max_length=32)
    state: Literal["active", "deprecated", "blocked"]
    revocation: Revocation | None

    @field_validator("version")
    @classmethod
    def version_is_semver(cls, value: str) -> str:
        return validate_semver(value)

    @model_validator(mode="after")
    def identity_and_revocation_are_consistent(self) -> VersionBase:
        _validate_permission_api(self.permissions, self.workshop_api.minimum)
        if self.release_tag != f"v{self.version}":
            raise ValueError("releaseTag must equal v<version>")
        if self.state == "blocked" and self.revocation is None:
            raise ValueError("blocked version requires revocation")
        if self.state != "blocked" and self.revocation is not None:
            raise ValueError("only blocked versions may carry revocation")
        permission_names = [
            permission.name for permission in self.permissions
        ]
        if len(permission_names) != len(set(permission_names)):
            raise ValueError("version has duplicate permissions")
        return self


class BackendReview(StrictFrozenModel):
    """A maintainer's review of one exact version's backend code.

    It binds to the version record's ``sha256``/``manifestSha256`` and is
    published only in the separately signed ``reviews-v1.json``.
    """

    scope: Literal["backend-code"]
    reviewer: str = Field(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
    reviewed_at: str = Field(alias="reviewedAt", pattern=r"^\d{4}-\d{2}-\d{2}$")


class SourceVersion(VersionBase):
    """One reviewed immutable release record."""

    backend_review: BackendReview | None = Field(default=None, alias="backendReview")


class ReviewAttestation(StrictFrozenModel):
    module_id: str = Field(alias="moduleId", min_length=3, max_length=128)
    version: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    manifest_sha256: str = Field(alias="manifestSha256", pattern=r"^[0-9a-f]{64}$")
    scope: Literal["backend-code"]
    reviewed_at: str = Field(alias="reviewedAt", pattern=r"^\d{4}-\d{2}-\d{2}$")

    @model_validator(mode="after")
    def identity_is_valid(self) -> ReviewAttestation:
        _validate_module_id(self.module_id)
        validate_semver(self.version)
        return self


class ReviewIndex(StrictFrozenModel):
    """Signed list of reviewed backend versions (``reviews-v1.json``)."""

    schema_version: Literal[1] = Field(alias="schemaVersion")
    generated_at: datetime = Field(alias="generatedAt")
    reviews: tuple[ReviewAttestation, ...] = Field(max_length=20_000)

    @model_validator(mode="after")
    def reviews_are_unique(self) -> ReviewIndex:
        keys = [(item.module_id, item.version) for item in self.reviews]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate review attestation")
        return self


def _validate_repository(value: str) -> str:
    parsed = urlsplit(value)
    parts = tuple(part for part in parsed.path.split("/") if part)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or value.endswith("/")
        or len(parts) != 2
        or parts[1].endswith(".git")
    ):
        raise ValueError(
            "repository must be an exact HTTPS GitHub repository URL"
        )
    return value


def _validate_module_id(value: str) -> str:
    if MODULE_ID_PATTERN.fullmatch(value) is None:
        raise ValueError("moduleId must be lowercase reverse-domain style")
    return value


def _validate_publisher(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError("publisher must not be blank")
    return normalized


def _validate_versions(
    module_id: str,
    versions: tuple[VersionBase, ...],
) -> None:
    previous: str | None = None
    for version in versions:
        if (
            previous is not None
            and compare_semver(version.version, previous) <= 0
        ):
            raise ValueError(
                "duplicate module version or versions not increasing"
            )
        previous = version.version
        expected_asset = f"{module_id}-{version.version}.lumina-workshop"
        if version.asset_name != expected_asset:
            raise ValueError("assetName must match moduleId and version")


class ModuleSource(StrictFrozenModel):
    """Minimal module registration record in modules/<id>.json."""

    id: str = Field(min_length=3, max_length=128)
    repository: str = Field(min_length=1, max_length=500)
    official: bool = False
    name: str | LocalizedText | None = None
    summary: str | LocalizedText | None = None
    publisher: str | None = Field(default=None, min_length=1, max_length=200)

    _module_id_is_safe = field_validator("id")(_validate_module_id)
    _repository_is_github_https = field_validator("repository")(
        _validate_repository
    )

    @field_validator("publisher")
    @classmethod
    def publisher_is_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_publisher(value)

    @field_validator("name", "summary")
    @classmethod
    def text_is_not_blank(
        cls, value: str | LocalizedText | None
    ) -> str | LocalizedText | None:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("text field must not be blank")
            return stripped
        return value


class UnifiedBackendCapability(StrictFrozenModel):
    name: str
    reason: str = Field(min_length=1, max_length=500)


class UnifiedRegistryVersionV12(StrictFrozenModel):
    version: str
    manifest_version: Literal[1, 2] = Field(alias="manifestVersion")
    download_url: DownloadURL = Field(alias="downloadUrl")
    asset_bytes: int = Field(alias="assetBytes", gt=0, le=100 * 1024 * 1024)
    sha256: FileDigest
    workshop_api: ApiRange = Field(alias="workshopApi")
    lumina_version: LuminaRange = Field(alias="luminaVersion")
    permissions: tuple[Permission, ...] = Field(max_length=32)
    backend_capabilities: tuple[UnifiedBackendCapability, ...] | None = Field(
        default=None, alias="backendCapabilities", max_length=8
    )

    @field_validator("version")
    @classmethod
    def version_is_semver(cls, value: str) -> str:
        return validate_semver(value)

    @model_validator(mode="after")
    def validate_v12_contract(self) -> UnifiedRegistryVersionV12:
        _validate_permission_api(self.permissions, self.workshop_api.minimum)
        if self.manifest_version == 1 and self.backend_capabilities is not None:
            raise ValueError("v1 version must not include backendCapabilities")
        if self.manifest_version == 2 and self.backend_capabilities is None:
            raise ValueError("v2 version must include backendCapabilities")
        return self


class UnifiedRegistryVersionV3(StrictFrozenModel):
    version: str
    manifest_version: Literal[3] = Field(alias="manifestVersion")
    download_url: DownloadURL = Field(alias="downloadUrl")
    asset_bytes: int = Field(alias="assetBytes", gt=0, le=100 * 1024 * 1024)
    sha256: FileDigest
    native_api: ApiRange = Field(alias="nativeApi")
    lumina_version: LuminaRange | None = Field(
        default=None, alias="luminaVersion"
    )
    required_capabilities: tuple[str, ...] = Field(
        default=(), alias="requiredCapabilities", max_length=32
    )
    hardware_match: HardwareMatch | None = Field(
        default=None, alias="hardwareMatch"
    )
    platforms: tuple[NativePlatform, ...] | None = Field(
        default=None, min_length=1, max_length=4
    )

    @field_validator("version")
    @classmethod
    def version_is_semver(cls, value: str) -> str:
        return validate_semver(value)


UnifiedRegistryVersion = UnifiedRegistryVersionV12 | UnifiedRegistryVersionV3


class UnifiedRegistryModule(StrictFrozenModel):
    module_id: str = Field(alias="moduleId", min_length=3, max_length=128)
    repository: str = Field(min_length=1, max_length=500)
    official: bool
    publisher: str = Field(min_length=1, max_length=200)
    name: LocalizedText
    description: LocalizedText
    icon_url: DownloadURL | None = Field(default=None, alias="iconUrl")
    versions: tuple[UnifiedRegistryVersion, ...] = Field(max_length=100)

    _module_id_is_safe = field_validator("module_id")(_validate_module_id)
    _repository_is_github_https = field_validator("repository")(
        _validate_repository
    )
    _publisher_is_not_blank = field_validator("publisher")(
        _validate_publisher
    )

    @model_validator(mode="after")
    def versions_are_increasing(self) -> UnifiedRegistryModule:
        previous: str | None = None
        for version in self.versions:
            if (
                previous is not None
                and compare_semver(version.version, previous) <= 0
            ):
                raise ValueError(
                    "duplicate module version or versions not increasing"
                )
            previous = version.version
        return self


class UnifiedRegistryIndex(StrictFrozenModel):
    generated_at: datetime = Field(alias="generatedAt")
    modules: tuple[UnifiedRegistryModule, ...] = Field(max_length=5_000)

    @field_validator("generated_at")
    @classmethod
    def generated_at_has_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("generatedAt must include a timezone")
        return value

    @model_validator(mode="after")
    def module_ids_are_unique(self) -> UnifiedRegistryIndex:
        module_ids = [module.module_id for module in self.modules]
        if len(module_ids) != len(set(module_ids)):
            raise ValueError("duplicate module id in Registry")
        return self


class RegistryVersion(VersionBase):
    download_url: str = Field(alias="downloadUrl", min_length=1, max_length=2048)

    @field_validator("download_url")
    @classmethod
    def download_is_an_exact_github_https_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "github.com"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("downloadUrl must be an HTTPS GitHub URL")
        return value


class RegistryModule(StrictFrozenModel):
    module_id: str = Field(alias="moduleId", min_length=3, max_length=128)
    repository: str = Field(min_length=1, max_length=500)
    official: bool
    publisher: str = Field(min_length=1, max_length=200)
    name: LocalizedText
    description: LocalizedText
    versions: tuple[RegistryVersion, ...] = Field(
        min_length=1,
        max_length=100,
    )

    _module_id_is_safe = field_validator("module_id")(_validate_module_id)
    _repository_is_github_https = field_validator("repository")(
        _validate_repository
    )
    _publisher_is_not_blank = field_validator("publisher")(
        _validate_publisher
    )

    @model_validator(mode="after")
    def versions_match_module_identity(self) -> RegistryModule:
        _validate_versions(self.module_id, self.versions)
        for version in self.versions:
            expected_download = (
                f"{self.repository}/releases/download/"
                f"{version.release_tag}/{version.asset_name}"
            )
            if version.download_url != expected_download:
                raise ValueError(
                    "downloadUrl must match repository release identity"
                )
        return self


class RegistryIndex(StrictFrozenModel):
    schema_version: Literal[1] = Field(alias="schemaVersion")
    generated_at: datetime = Field(alias="generatedAt")
    modules: tuple[RegistryModule, ...] = Field(max_length=5_000)

    @field_validator("generated_at")
    @classmethod
    def generated_at_has_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("generatedAt must include a timezone")
        return value

    @model_validator(mode="after")
    def module_ids_are_unique(self) -> RegistryIndex:
        module_ids = [module.module_id for module in self.modules]
        if len(module_ids) != len(set(module_ids)):
            raise ValueError("duplicate module id in Registry")
        return self
