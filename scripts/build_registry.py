"""Build unified registry.json, icons/, and legacy v1 compat projections."""

from __future__ import annotations

import argparse
import json
import logging
import os
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from workshop_registry.canonical import canonical_json_bytes
from workshop_registry.models import (
    LocalizedText,
    ModuleSource,
    RegistryIndex,
    ReviewIndex,
    UnifiedRegistryIndex,
    WorkshopManifestV2,
    WorkshopManifestV3,
    catalog_permissions,
    normalize_localized_text,
    semver_sort_key,
    validate_semver,
)
from workshop_registry.release import (
    ReleaseInspectionError,
    download_and_inspect_release_asset,
    fetch_icon_bytes,
    list_repo_releases,
    parse_repo_owner_name,
)

logger = logging.getLogger(__name__)

DEFAULT_PAGES_BASE_URL = (
    "https://lumina-layer-studio.github.io/Lumina-Workshop-Registry"
)


class RegistryBuildError(ValueError):
    """Registry input cannot produce a valid index."""


RepoReleasesFetcher = Callable[[str], list[dict[str, Any]]]
AssetInspector = Callable[[str, str, str], tuple[Any, Any]]
IconFetcher = Callable[[str], bytes | None]


def load_sources(directory: Path) -> tuple[ModuleSource, ...]:
    """Load minimal module source records and reject duplicate IDs."""

    modules: list[ModuleSource] = []
    seen_ids: set[str] = set()
    for path in sorted(directory.glob("*.json")):
        source = ModuleSource.model_validate_json(
            path.read_text(encoding="utf-8")
        )
        if path.name != f"{source.id}.json":
            raise RegistryBuildError(
                f"source filename must equal {source.id}.json"
            )
        if source.id in seen_ids:
            raise RegistryBuildError(f"duplicate module id: {source.id}")
        seen_ids.add(source.id)
        modules.append(source)
    return tuple(sorted(modules, key=lambda module: module.id))


def _normalize_generated_at(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RegistryBuildError("generatedAt must be an ISO timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise RegistryBuildError("generatedAt must include a timezone")
    return parsed.isoformat().replace("+00:00", "Z")


def _write_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _fetch_json_if_available(url: str) -> dict[str, Any] | None:
    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.get(
                url,
                headers={"User-Agent": "Lumina-Workshop-Registry/1"},
                follow_redirects=True,
            )
        if response.status_code != 200:
            return None
        data = response.json()
        return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


def _resolve_cached_icon(
    *,
    module_id: str,
    version: str,
    prev_icon_url: str | None,
    previous_icons_dir: Path | None,
    icon_fetcher: IconFetcher,
) -> bytes | None:
    if previous_icons_dir is not None:
        local_path = previous_icons_dir / module_id / f"{version}.png"
        if local_path.is_file():
            data = local_path.read_bytes()
            if data.startswith(b"\x89PNG\r\n\x1a\n"):
                return data
    if prev_icon_url and f"/icons/{module_id}/{version}.png" in prev_icon_url:
        return icon_fetcher(prev_icon_url)
    return None


def _version_from_package(
    *,
    module_id: str,
    repository: str,
    tag: str,
    download_url: str,
    downloaded_size: int,
    downloaded_sha256: str,
    package: Any,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    manifest = package.manifest
    if isinstance(manifest, WorkshopManifestV3):
        unified: dict[str, Any] = {
            "version": manifest.version,
            "manifestVersion": 3,
            "downloadUrl": download_url,
            "assetBytes": downloaded_size,
            "sha256": downloaded_sha256,
            "nativeApi": manifest.native_api.model_dump(
                by_alias=True, mode="json"
            ),
            "requiredCapabilities": list(manifest.required_capabilities),
        }
        if manifest.lumina_version is not None:
            unified["luminaVersion"] = manifest.lumina_version.model_dump(
                by_alias=True, mode="json"
            )
        if manifest.hardware_match is not None:
            unified["hardwareMatch"] = manifest.hardware_match.model_dump(
                by_alias=True, mode="json"
            )
        if manifest.platforms is not None:
            unified["platforms"] = list(manifest.platforms)
        return unified, None

    perms = [
        item.model_dump(by_alias=True, mode="json")
        for item in catalog_permissions(manifest.permissions)
    ]
    workshop_api = manifest.workshop_api.model_dump(by_alias=True, mode="json")
    lumina_version = manifest.lumina_version.model_dump(
        by_alias=True, mode="json"
    )
    unified = {
        "version": manifest.version,
        "manifestVersion": manifest.manifest_version,
        "downloadUrl": download_url,
        "assetBytes": downloaded_size,
        "sha256": downloaded_sha256,
        "workshopApi": workshop_api,
        "luminaVersion": lumina_version,
        "permissions": perms,
    }
    if isinstance(manifest, WorkshopManifestV2):
        unified["backendCapabilities"] = [
            {"name": cap.name, "reason": cap.reason}
            for cap in manifest.backend.capabilities
        ]

    asset_name = f"{module_id}-{manifest.version}.lumina-workshop"
    v1_compat = {
        "version": manifest.version,
        "releaseTag": tag,
        "assetName": asset_name,
        "downloadUrl": f"{repository}/releases/download/{tag}/{asset_name}",
        "assetBytes": downloaded_size,
        "sha256": downloaded_sha256,
        "manifestSha256": package.manifest_sha256,
        "workshopApi": workshop_api,
        "luminaVersion": lumina_version,
        "permissions": perms,
        "state": "active",
        "revocation": None,
    }
    return unified, v1_compat


def _fallback_display(
    source: ModuleSource,
) -> tuple[str, dict[str, str], dict[str, str]]:
    owner, _repo = parse_repo_owner_name(source.repository)
    publisher = source.publisher or owner
    name_obj = normalize_localized_text(source.name, source.id)
    assert isinstance(name_obj, LocalizedText)
    desc_obj = normalize_localized_text(source.summary, name_obj)
    assert isinstance(desc_obj, LocalizedText)
    return (
        publisher,
        name_obj.model_dump(by_alias=True, mode="json"),
        desc_obj.model_dump(by_alias=True, mode="json"),
    )


def _extract_display_from_package(
    source: ModuleSource,
    package: Any,
) -> tuple[str, dict[str, str], dict[str, str]]:
    owner, _repo = parse_repo_owner_name(source.repository)
    manifest = package.manifest
    publisher = getattr(manifest, "publisher", None) or source.publisher or owner
    name_obj = normalize_localized_text(manifest.name, source.name or source.id)
    assert isinstance(name_obj, LocalizedText)
    raw_desc = getattr(manifest, "description", None) or getattr(
        manifest, "summary", None
    )
    desc_obj = normalize_localized_text(raw_desc, source.summary or name_obj)
    assert isinstance(desc_obj, LocalizedText)
    return (
        publisher,
        name_obj.model_dump(by_alias=True, mode="json"),
        desc_obj.model_dump(by_alias=True, mode="json"),
    )


def build_registry_outputs(
    source_directory: Path,
    *,
    generated_at: str | None = None,
    icons_dir: Path | None = None,
    pages_base_url: str = DEFAULT_PAGES_BASE_URL,
    previous_registry: dict[str, Any] | None = None,
    previous_v1_registry: dict[str, Any] | None = None,
    previous_icons_dir: Path | None = None,
    offline: bool = False,
    repo_releases_fetcher: RepoReleasesFetcher | None = None,
    asset_inspector: AssetInspector | None = None,
    icon_fetcher: IconFetcher | None = None,
) -> tuple[bytes, bytes, bytes]:
    """Build unified registry.json, v1 compat registry-v1.json, and reviews-v1.json."""

    sources = load_sources(source_directory)
    base_url = pages_base_url.rstrip("/")

    prev_modules_by_id: dict[str, dict[str, Any]] = {}
    if previous_registry and isinstance(previous_registry.get("modules"), list):
        for mod in previous_registry["modules"]:
            if isinstance(mod, dict) and isinstance(mod.get("moduleId"), str):
                prev_modules_by_id[mod["moduleId"]] = mod

    prev_v1_by_id: dict[str, dict[str, Any]] = {}
    if previous_v1_registry and isinstance(
        previous_v1_registry.get("modules"), list
    ):
        for mod in previous_v1_registry["modules"]:
            if isinstance(mod, dict) and isinstance(mod.get("moduleId"), str):
                prev_v1_by_id[mod["moduleId"]] = mod

    with httpx.Client(timeout=30.0) as client:
        fetch_releases = repo_releases_fetcher or (
            lambda repo: list_repo_releases(repo, client=client)
        )
        inspect_asset = asset_inspector or (
            lambda url, mod_id, ver: download_and_inspect_release_asset(
                url,
                expected_module_id=mod_id,
                expected_version=ver,
                client=client,
            )
        )
        fetch_icon = icon_fetcher or (
            lambda url: fetch_icon_bytes(url, client=client)
        )

        releases_by_repo: dict[str, list[dict[str, Any]] | None] = {}
        if not offline:
            for source in sources:
                if source.repository in releases_by_repo:
                    continue
                try:
                    releases_by_repo[source.repository] = fetch_releases(
                        source.repository
                    )
                except (ReleaseInspectionError, httpx.HTTPError) as exc:
                    logger.warning(
                        "Failed to fetch releases for %s: %s",
                        source.repository,
                        exc,
                    )
                    releases_by_repo[source.repository] = None

        unified_modules: list[dict[str, Any]] = []
        v1_modules: list[dict[str, Any]] = []

        for source in sources:
            prev_mod = prev_modules_by_id.get(source.id)
            prev_v1_mod = prev_v1_by_id.get(source.id)

            if offline or releases_by_repo.get(source.repository) is None:
                if prev_mod is not None:
                    mod_copy = dict(prev_mod)
                    mod_copy["official"] = source.official
                    prev_icon_url = mod_copy.get("iconUrl")
                    versions = mod_copy.get("versions") or []
                    if (
                        isinstance(prev_icon_url, str)
                        and f"/icons/{source.id}/" in prev_icon_url
                        and versions
                    ):
                        latest_ver = versions[-1]["version"]
                        cached_png = _resolve_cached_icon(
                            module_id=source.id,
                            version=latest_ver,
                            prev_icon_url=prev_icon_url,
                            previous_icons_dir=previous_icons_dir,
                            icon_fetcher=fetch_icon,
                        )
                        if cached_png is not None and icons_dir is not None:
                            _write_atomic(
                                icons_dir / source.id / f"{latest_ver}.png",
                                cached_png,
                            )
                            mod_copy["iconUrl"] = (
                                f"{base_url}/icons/{source.id}/{latest_ver}.png"
                            )
                        elif cached_png is None:
                            mod_copy.pop("iconUrl", None)
                    unified_modules.append(mod_copy)
                    if prev_v1_mod is not None:
                        v1_copy = dict(prev_v1_mod)
                        v1_copy["official"] = source.official
                        v1_modules.append(v1_copy)
                else:
                    pub, name_val, desc_val = _fallback_display(source)
                    unified_modules.append(
                        {
                            "moduleId": source.id,
                            "repository": source.repository,
                            "official": source.official,
                            "publisher": pub,
                            "name": name_val,
                            "description": desc_val,
                            "versions": [],
                        }
                    )
                continue

            repo_releases = releases_by_repo[source.repository] or []
            matched: list[
                tuple[str, str, str, int | None, str | None]
            ] = []
            for rel in repo_releases:
                if rel.get("draft") is not False or rel.get("prerelease") is not False:
                    continue
                tag = rel.get("tag_name")
                if not isinstance(tag, str) or not tag.startswith("v"):
                    continue
                try:
                    ver = validate_semver(tag[1:])
                except ValueError:
                    continue
                assets = rel.get("assets")
                if not isinstance(assets, list):
                    continue
                expected_asset_name = f"{source.id}-{ver}.lumina-workshop"
                pkg_asset = next(
                    (
                        a
                        for a in assets
                        if isinstance(a, dict)
                        and a.get("name") == expected_asset_name
                        and isinstance(a.get("browser_download_url"), str)
                    ),
                    None,
                )
                if pkg_asset is None:
                    continue
                icon_asset = next(
                    (
                        a
                        for a in assets
                        if isinstance(a, dict)
                        and a.get("name") == "icon.png"
                        and isinstance(a.get("browser_download_url"), str)
                    ),
                    None,
                )
                matched.append(
                    (
                        ver,
                        tag,
                        pkg_asset["browser_download_url"],
                        pkg_asset.get("size"),
                        icon_asset["browser_download_url"]
                        if icon_asset is not None
                        else None,
                    )
                )

            matched.sort(key=lambda item: semver_sort_key(item[0]))

            prev_vers_by_ver: dict[str, dict[str, Any]] = {}
            if prev_mod and isinstance(prev_mod.get("versions"), list):
                for item in prev_mod["versions"]:
                    if isinstance(item, dict) and isinstance(
                        item.get("version"), str
                    ):
                        prev_vers_by_ver[item["version"]] = item

            prev_v1_vers_by_ver: dict[str, dict[str, Any]] = {}
            if prev_v1_mod and isinstance(prev_v1_mod.get("versions"), list):
                for item in prev_v1_mod["versions"]:
                    if isinstance(item, dict) and isinstance(
                        item.get("version"), str
                    ):
                        prev_v1_vers_by_ver[item["version"]] = item

            mod_unified_versions: list[dict[str, Any]] = []
            mod_v1_versions: list[dict[str, Any]] = []
            latest_package: Any = None
            latest_release_icon_url: str | None = None
            latest_version_str: str | None = None

            for index, (ver, tag, dl_url, asset_size, rel_icon_url) in enumerate(
                matched
            ):
                is_latest = index == len(matched) - 1
                prev_u = prev_vers_by_ver.get(ver)
                prev_v1 = prev_v1_vers_by_ver.get(ver)
                can_reuse = (
                    prev_u is not None
                    and asset_size is not None
                    and prev_u.get("assetBytes") == asset_size
                    and (prev_u.get("manifestVersion") == 3 or prev_v1 is not None)
                )

                cached_icon_bytes: bytes | None = None
                if can_reuse and is_latest:
                    prev_icon_url = prev_mod.get("iconUrl") if prev_mod else None
                    if (
                        isinstance(prev_icon_url, str)
                        and f"/icons/{source.id}/{ver}.png" in prev_icon_url
                    ):
                        cached_icon_bytes = _resolve_cached_icon(
                            module_id=source.id,
                            version=ver,
                            prev_icon_url=prev_icon_url,
                            previous_icons_dir=previous_icons_dir,
                            icon_fetcher=fetch_icon,
                        )
                        if cached_icon_bytes is None:
                            can_reuse = False

                if can_reuse and prev_u is not None:
                    mod_unified_versions.append(dict(prev_u))
                    if prev_v1 is not None:
                        mod_v1_versions.append(dict(prev_v1))
                    latest_version_str = ver
                    latest_release_icon_url = rel_icon_url
                    if (
                        is_latest
                        and cached_icon_bytes is not None
                        and icons_dir is not None
                    ):
                        _write_atomic(
                            icons_dir / source.id / f"{ver}.png",
                            cached_icon_bytes,
                        )
                    continue

                try:
                    downloaded, package = inspect_asset(dl_url, source.id, ver)
                except ReleaseInspectionError as exc:
                    logger.warning(
                        "Skipping %s@%s due to inspection error: %s",
                        source.id,
                        ver,
                        exc,
                    )
                    continue

                unified_ver, v1_ver = _version_from_package(
                    module_id=source.id,
                    repository=source.repository,
                    tag=tag,
                    download_url=dl_url,
                    downloaded_size=downloaded.size,
                    downloaded_sha256=downloaded.sha256,
                    package=package,
                )
                mod_unified_versions.append(unified_ver)
                if v1_ver is not None:
                    mod_v1_versions.append(v1_ver)
                if is_latest or latest_version_str is None or semver_sort_key(
                    ver
                ) > semver_sort_key(latest_version_str):
                    latest_package = package
                    latest_version_str = ver
                    latest_release_icon_url = rel_icon_url

            if not mod_unified_versions:
                pub, name_val, desc_val = _fallback_display(source)
                unified_modules.append(
                    {
                        "moduleId": source.id,
                        "repository": source.repository,
                        "official": source.official,
                        "publisher": pub,
                        "name": name_val,
                        "description": desc_val,
                        "versions": [],
                    }
                )
                continue

            if latest_package is not None:
                pub, name_val, desc_val = _extract_display_from_package(
                    source, latest_package
                )
                icon_url: str | None = None
                if latest_package.icon_png is not None:
                    if icons_dir is not None and latest_version_str is not None:
                        _write_atomic(
                            icons_dir
                            / source.id
                            / f"{latest_version_str}.png",
                            latest_package.icon_png,
                        )
                    icon_url = (
                        f"{base_url}/icons/{source.id}/{latest_version_str}.png"
                    )
                elif latest_release_icon_url is not None:
                    icon_url = latest_release_icon_url
            else:
                assert prev_mod is not None
                pub = prev_mod["publisher"]
                name_val = prev_mod["name"]
                desc_val = prev_mod["description"]
                icon_url = None
                if latest_version_str is not None and icons_dir is not None:
                    icon_file = icons_dir / source.id / f"{latest_version_str}.png"
                    if not icon_file.is_file():
                        carried = _resolve_cached_icon(
                            module_id=source.id,
                            version=latest_version_str,
                            prev_icon_url=prev_mod.get("iconUrl"),
                            previous_icons_dir=previous_icons_dir,
                            icon_fetcher=fetch_icon,
                        )
                        if carried is not None:
                            _write_atomic(icon_file, carried)
                    if icon_file.is_file():
                        icon_url = (
                            f"{base_url}/icons/{source.id}/{latest_version_str}.png"
                        )
                if icon_url is None and latest_release_icon_url is not None:
                    icon_url = latest_release_icon_url

            module_entry: dict[str, Any] = {
                "moduleId": source.id,
                "repository": source.repository,
                "official": source.official,
                "publisher": pub,
                "name": name_val,
                "description": desc_val,
                "versions": mod_unified_versions,
            }
            if icon_url is not None:
                module_entry["iconUrl"] = icon_url
            unified_modules.append(module_entry)

            if mod_v1_versions:
                v1_modules.append(
                    {
                        "moduleId": source.id,
                        "repository": source.repository,
                        "official": source.official,
                        "publisher": pub,
                        "name": name_val,
                        "description": desc_val,
                        "versions": mod_v1_versions,
                    }
                )

    if generated_at is not None:
        normalized_generated_at = _normalize_generated_at(generated_at)
    elif (
        previous_registry is not None
        and previous_registry.get("modules") == unified_modules
        and isinstance(previous_registry.get("generatedAt"), str)
    ):
        normalized_generated_at = _normalize_generated_at(
            previous_registry["generatedAt"]
        )
    else:
        normalized_generated_at = (
            datetime.now(UTC).isoformat().replace("+00:00", "Z")
        )

    unified_index = UnifiedRegistryIndex.model_validate(
        {
            "generatedAt": normalized_generated_at,
            "modules": unified_modules,
        }
    )
    v1_index = RegistryIndex.model_validate(
        {
            "schemaVersion": 1,
            "generatedAt": normalized_generated_at,
            "modules": v1_modules,
        }
    )
    reviews_index = ReviewIndex.model_validate(
        {
            "schemaVersion": 1,
            "generatedAt": normalized_generated_at,
            "reviews": [],
        }
    )
    return (
        canonical_json_bytes(
            unified_index.model_dump(
                by_alias=True, mode="json", exclude_none=True
            )
        ),
        canonical_json_bytes(
            v1_index.model_dump(by_alias=True, mode="json")
        ),
        canonical_json_bytes(
            reviews_index.model_dump(by_alias=True, mode="json")
        ),
    )


def main() -> int:
    """Build and atomically write registry.json, icons, and v1 compat outputs."""

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--modules", type=Path, default=Path("modules"))
    parser.add_argument("--generated-at")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--icons-dir", type=Path)
    parser.add_argument("--v1-output", type=Path)
    parser.add_argument("--reviews-output", type=Path)
    parser.add_argument("--pages-base-url", default=DEFAULT_PAGES_BASE_URL)
    parser.add_argument("--previous-registry", type=Path)
    parser.add_argument("--previous-v1-registry", type=Path)
    parser.add_argument("--previous-icons-dir", type=Path)
    parser.add_argument("--previous-pages-url")
    parser.add_argument("--offline", action="store_true")
    arguments = parser.parse_args()

    icons_dir = arguments.icons_dir or (arguments.output.parent / "icons")
    prev_reg: dict[str, Any] | None = None
    if arguments.previous_registry and arguments.previous_registry.is_file():
        prev_reg = json.loads(
            arguments.previous_registry.read_text(encoding="utf-8")
        )
    elif arguments.previous_pages_url:
        prev_reg = _fetch_json_if_available(
            f"{arguments.previous_pages_url.rstrip('/')}/registry.json"
        )

    prev_v1: dict[str, Any] | None = None
    if (
        arguments.previous_v1_registry
        and arguments.previous_v1_registry.is_file()
    ):
        prev_v1 = json.loads(
            arguments.previous_v1_registry.read_text(encoding="utf-8")
        )
    elif arguments.previous_pages_url:
        prev_v1 = _fetch_json_if_available(
            f"{arguments.previous_pages_url.rstrip('/')}/registry-v1.json"
        )

    unified_bytes, v1_bytes, reviews_bytes = build_registry_outputs(
        arguments.modules,
        generated_at=arguments.generated_at,
        icons_dir=icons_dir,
        pages_base_url=arguments.pages_base_url,
        previous_registry=prev_reg,
        previous_v1_registry=prev_v1,
        previous_icons_dir=arguments.previous_icons_dir,
        offline=arguments.offline,
    )
    _write_atomic(arguments.output, unified_bytes)
    if arguments.v1_output is not None:
        _write_atomic(arguments.v1_output, v1_bytes)
    if arguments.reviews_output is not None:
        _write_atomic(arguments.reviews_output, reviews_bytes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
