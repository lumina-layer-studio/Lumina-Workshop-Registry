"""Fail-closed inspection for installable Creative Workshop packages."""

from __future__ import annotations

import hashlib
import json
import re
import stat
import tomllib
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit
from zipfile import (
    ZIP_DEFLATED,
    ZIP_STORED,
    BadZipFile,
    LargeZipFile,
    ZipFile,
    ZipInfo,
)

from pydantic import ValidationError

from .models import (
    AnyWorkshopManifest,
    BackendDeclaration,
    InspectedPackage,
    WorkshopManifest,
    WorkshopManifestV2,
    WorkshopManifestV3,
)

MAX_PACKAGE_BYTES = 100 * 1024 * 1024
MAX_UNPACKED_BYTES = 300 * 1024 * 1024
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_FILE_COUNT = 2_000
MAX_COMPRESSION_RATIO = 100.0
MAX_MANIFEST_BYTES = 256 * 1024
MAX_ICON_BYTES = 512 * 1024
# Manifest v2 backend sources; identical limits to Lumina's host inspector.
BACKEND_PREFIX = "backend/"
BACKEND_SOURCE_SUFFIXES = frozenset(
    {".py", ".toml", ".json", ".txt", ".md", ".cfg", ".ini", ".csv"}
)
MAX_BACKEND_FILES = 1_000
MAX_BACKEND_FILE_BYTES = 2 * 1024 * 1024
MAX_BACKEND_TOTAL_BYTES = 32 * 1024 * 1024
MAX_BACKEND_LOCK_PACKAGES = 1_000
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class PackageInspectionError(ValueError):
    """A Workshop archive failed the static trust-boundary inspection."""


_READ_CHUNK_BYTES = 1024 * 1024
_ALLOWED_COMPRESSION_METHODS = frozenset({ZIP_STORED, ZIP_DEFLATED})
_RESERVED_DEVICE_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{index}" for index in range(1, 10)),
        *(f"lpt{index}" for index in range(1, 10)),
    }
)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_READ_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _is_symlink(info: ZipInfo) -> bool:
    if info.create_system != 3:
        return False
    mode = (info.external_attr >> 16) & 0xFFFF
    return stat.S_ISLNK(mode)


def _has_unsupported_file_type(info: ZipInfo) -> bool:
    if info.create_system != 3:
        return False
    mode = (info.external_attr >> 16) & 0xFFFF
    file_type = stat.S_IFMT(mode)
    return file_type not in {0, stat.S_IFREG}


def _validate_member_path(info: ZipInfo, seen: set[str]) -> str:
    # Validate the raw stored name like the Lumina host: on Windows
    # ``ZipInfo.filename`` rewrites ``\`` to ``/`` and would hide it.
    name = info.orig_filename
    if (
        not name
        or "\x00" in name
        or "\\" in name
        or name.startswith("/")
        or name.endswith("/")
        or unicodedata.normalize("NFC", name) != name
    ):
        raise PackageInspectionError(f"unsafe archive path: {name!r}")

    raw_parts = name.split("/")
    path = PurePosixPath(name)
    if (
        path.is_absolute()
        or any(part in {"", ".", ".."} for part in raw_parts)
        or len(path.parts) != len(raw_parts)
    ):
        raise PackageInspectionError(f"unsafe archive path: {name!r}")

    for part in raw_parts:
        if ":" in part or part.endswith((" ", ".")):
            raise PackageInspectionError(f"unsafe archive path: {name!r}")
        device_name = part.split(".", 1)[0].casefold()
        if device_name in _RESERVED_DEVICE_NAMES:
            raise PackageInspectionError(
                f"unsafe archive path uses a device name: {name!r}"
            )

    collision_key = name.casefold()
    if collision_key in seen:
        raise PackageInspectionError(
            f"case-insensitive duplicate archive path: {name!r}"
        )
    seen.add(collision_key)

    if _is_symlink(info):
        raise PackageInspectionError(
            f"symbolic link archive member is not allowed: {name!r}"
        )
    if _has_unsupported_file_type(info):
        raise PackageInspectionError(
            f"unsupported archive member type: {name!r}"
        )
    if info.flag_bits & 0x1:
        raise PackageInspectionError(
            f"encrypted archive member is not allowed: {name!r}"
        )
    if info.compress_type not in _ALLOWED_COMPRESSION_METHODS:
        raise PackageInspectionError(
            f"unsupported archive compression method: {name!r}"
        )
    return name


def _validate_declared_limits(
    members: list[ZipInfo],
    *,
    max_ratio: float,
) -> int:
    if len(members) > MAX_FILE_COUNT:
        raise PackageInspectionError(
            f"archive file count exceeds {MAX_FILE_COUNT}"
        )
    if max_ratio <= 0:
        raise PackageInspectionError("compression ratio limit must be positive")

    unpacked_bytes = 0
    compressed_payload_bytes = 0
    for info in members:
        if info.file_size < 0 or info.compress_size < 0:
            raise PackageInspectionError("archive contains a negative file size")
        if info.file_size > MAX_FILE_BYTES:
            raise PackageInspectionError(
                f"declared file size exceeds limit: {info.filename!r}"
            )
        unpacked_bytes += info.file_size
        compressed_payload_bytes += info.compress_size
        if unpacked_bytes > MAX_UNPACKED_BYTES:
            raise PackageInspectionError(
                "declared unpacked size exceeds package limit"
            )
        if info.file_size and (
            info.file_size / max(info.compress_size, 1) > max_ratio
        ):
            raise PackageInspectionError(
                f"archive compression ratio exceeds limit: {info.filename!r}"
            )

    if unpacked_bytes and (
        unpacked_bytes / max(compressed_payload_bytes, 1) > max_ratio
    ):
        raise PackageInspectionError(
            "aggregate archive compression ratio exceeds limit"
        )
    return unpacked_bytes


def _parse_manifest(value: bytes) -> AnyWorkshopManifest:
    text = _decode_utf8("manifest.json", value)
    try:
        raw = json.loads(
            text,
            object_pairs_hook=_json_object_without_duplicates,
        )
    except PackageInspectionError:
        raise
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise PackageInspectionError("invalid manifest JSON") from exc
    if not isinstance(raw, dict):
        raise PackageInspectionError("invalid manifest: root must be an object")
    manifest_version = raw.get("manifestVersion")
    try:
        if manifest_version == 3:
            return WorkshopManifestV3.model_validate(raw)
        if manifest_version == 2:
            return WorkshopManifestV2.model_validate(raw)
        return WorkshopManifest.model_validate(raw)
    except ValidationError as exc:
        raise PackageInspectionError(f"invalid manifest: {exc}") from exc


def _extract_icon_png(
    package: ZipFile,
    members_by_name: dict[str, ZipInfo],
) -> bytes | None:
    info = members_by_name.get("assets/icon.png")
    if info is None or info.file_size <= 0 or info.file_size > MAX_ICON_BYTES:
        return None
    data = _read_member(package, info)
    if not data.startswith(_PNG_SIGNATURE):
        return None
    return data


def _inspect_open_zip(
    package: ZipFile,
    *,
    archive_path: Path,
    compressed_bytes: int,
    archive_sha256: str,
    max_ratio: float,
) -> InspectedPackage:
    members = package.infolist()
    seen: set[str] = set()
    members_by_name: dict[str, ZipInfo] = {}
    for info in members:
        name = _validate_member_path(info, seen)
        members_by_name[name] = info

    unpacked_bytes = _validate_declared_limits(
        members,
        max_ratio=max_ratio,
    )
    if "manifest.json" not in members_by_name:
        raise PackageInspectionError("missing required file: manifest.json")
    if members_by_name["manifest.json"].file_size > MAX_MANIFEST_BYTES:
        raise PackageInspectionError("manifest.json size exceeds limit")

    manifest_bytes = _read_member(package, members_by_name["manifest.json"])
    manifest = _parse_manifest(manifest_bytes)

    entry_html: str | None = None
    if isinstance(manifest, (WorkshopManifest, WorkshopManifestV2)):
        entry_html = manifest.entrypoints.ui
        if entry_html not in members_by_name:
            raise PackageInspectionError(
                f"missing required file: {entry_html}"
            )
    if isinstance(manifest, WorkshopManifestV2):
        backend_names = sorted(
            name for name in members_by_name if name.startswith(BACKEND_PREFIX)
        )
        _validate_backend_files(
            package, members_by_name, backend_names, manifest.backend
        )

    icon_png = _extract_icon_png(package, members_by_name)

    return InspectedPackage(
        archive_path=archive_path,
        manifest=manifest,
        entry_html=entry_html,
        compressed_bytes=compressed_bytes,
        unpacked_bytes=unpacked_bytes,
        archive_sha256=archive_sha256,
        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        member_names=tuple(sorted(members_by_name)),
        icon_png=icon_png,
    )


def _read_member(package: ZipFile, info: ZipInfo) -> bytes:
    try:
        with package.open(info, "r") as stream:
            value = stream.read(info.file_size + 1)
            if stream.read(1):
                raise PackageInspectionError(
                    f"actual file size exceeds declaration: {info.filename!r}"
                )
    except PackageInspectionError:
        raise
    except (BadZipFile, OSError, RuntimeError, EOFError) as exc:
        raise PackageInspectionError(
            f"archive member could not be read: {info.filename!r}"
        ) from exc

    if len(value) != info.file_size:
        raise PackageInspectionError(
            f"actual file size does not match declaration: {info.filename!r}"
        )
    return value


def _decode_utf8(name: str, value: bytes) -> str:
    try:
        text = value.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise PackageInspectionError(f"{name} must be valid UTF-8") from exc
    if "\x00" in text:
        raise PackageInspectionError(f"{name} must not contain NUL bytes")
    return text


def _json_object_without_duplicates(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise PackageInspectionError(
                f"invalid manifest: duplicate JSON field {key!r}"
            )
        value[key] = item
    return value


def _validate_backend_lock(value: bytes) -> set[str]:
    """Wheels-only PEP 751 lock with HTTPS URLs and SHA-256 per wheel."""

    try:
        document = tomllib.loads(value.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise PackageInspectionError("invalid backend lock: not valid TOML") from exc
    lock_version = document.get("lock-version")
    packages = document.get("packages", [])
    if not isinstance(lock_version, str) or lock_version.split(".", 1)[0] != "1":
        raise PackageInspectionError("invalid backend lock: lock-version must be 1.x")
    if not isinstance(packages, list) or len(packages) > MAX_BACKEND_LOCK_PACKAGES:
        raise PackageInspectionError(
            "invalid backend lock: packages must be a bounded array"
        )
    digests: set[str] = set()
    for package in packages:
        if not isinstance(package, dict) or any(
            key in package for key in ("sdist", "vcs", "directory", "archive")
        ):
            raise PackageInspectionError("invalid backend lock: prebuilt wheels only")
        wheels = package.get("wheels")
        if (
            not isinstance(package.get("name"), str)
            or not isinstance(package.get("version"), str)
            or not isinstance(wheels, list)
            or not wheels
        ):
            raise PackageInspectionError(
                "invalid backend lock: package entry is incomplete"
            )
        for wheel in wheels:
            url = wheel.get("url") if isinstance(wheel, dict) else None
            hashes = wheel.get("hashes") if isinstance(wheel, dict) else None
            parsed = urlsplit(url) if isinstance(url, str) else None
            if (
                parsed is None
                or parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or "path" in wheel
                or not isinstance(hashes, dict)
                or not isinstance(hashes.get("sha256"), str)
                or _SHA256.fullmatch(hashes["sha256"]) is None
            ):
                raise PackageInspectionError(
                    "invalid backend lock: wheels need HTTPS URLs and SHA-256"
                )
            digests.add(hashes["sha256"])
    return digests


def _validate_backend_files(
    package: ZipFile,
    members_by_name: dict[str, ZipInfo],
    backend_names: list[str],
    declaration: BackendDeclaration,
) -> None:
    if len(backend_names) > MAX_BACKEND_FILES:
        raise PackageInspectionError(f"backend file count exceeds {MAX_BACKEND_FILES}")
    total = 0
    for name in backend_names:
        info = members_by_name[name]
        parts = name.split("/")
        if "__pycache__" in parts or any(part.startswith(".") for part in parts):
            raise PackageInspectionError(
                f"backend cache or hidden file is not allowed: {name!r}"
            )
        if Path(name).suffix.casefold() not in BACKEND_SOURCE_SUFFIXES:
            raise PackageInspectionError(
                f"backend files must be text sources, not native code: {name!r}"
            )
        if info.file_size > MAX_BACKEND_FILE_BYTES:
            raise PackageInspectionError(f"backend file size exceeds limit: {name!r}")
        total += info.file_size
        if total > MAX_BACKEND_TOTAL_BYTES:
            raise PackageInspectionError("backend source size exceeds limit")
        _decode_utf8(name, _read_member(package, info))
    present = set(backend_names)
    for required in declaration.referenced_files():
        if required not in present:
            raise PackageInspectionError(
                f"backend declaration references a missing file: {required!r}"
            )
    digests: set[str] = set()
    for lock in (declaration.lock, *(variant.lock for variant in declaration.variants)):
        digests.update(
            _validate_backend_lock(_read_member(package, members_by_name[lock]))
        )
    sources = declaration.download_sources
    if sources is not None and set(sources.wheels or ()) - digests:
        raise PackageInspectionError(
            "a wheel mirror references a SHA-256 missing from the backend locks"
        )


def inspect_package(
    archive_path: str | Path,
    *,
    max_ratio: float = MAX_COMPRESSION_RATIO,
) -> InspectedPackage:
    """Inspect one Workshop package without executing module code.

    在不执行模块代码的前提下检查一个创意工坊安装包。
    """

    path = Path(archive_path).expanduser().resolve()
    if path.suffix != ".lumina-workshop":
        raise PackageInspectionError(
            "Workshop packages must use the .lumina-workshop extension"
        )
    try:
        compressed_bytes = path.stat().st_size
    except OSError as exc:
        raise PackageInspectionError("Workshop package is not readable") from exc
    if not path.is_file():
        raise PackageInspectionError("Workshop package is not a regular file")
    if compressed_bytes > MAX_PACKAGE_BYTES:
        raise PackageInspectionError("compressed package size exceeds limit")

    try:
        archive_sha256 = _hash_file(path)
        with ZipFile(path, "r", allowZip64=True) as package:
            inspected = _inspect_open_zip(
                package,
                archive_path=path,
                compressed_bytes=compressed_bytes,
                archive_sha256=archive_sha256,
                max_ratio=max_ratio,
            )
    except PackageInspectionError:
        raise
    except (BadZipFile, LargeZipFile, OSError, RuntimeError) as exc:
        raise PackageInspectionError("invalid Workshop ZIP package") from exc

    if _hash_file(path) != archive_sha256:
        raise PackageInspectionError("package changed during inspection")
    return inspected

