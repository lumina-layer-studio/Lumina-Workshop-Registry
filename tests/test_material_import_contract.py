"""Keep the Registry aligned with the host's API 1.2 material import permission."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from scripts.build_registry import build_registry_outputs
from tests.test_backend_contract import LOCK, MAIN, backend_manifest, write_package
from tests.test_package import valid_manifest
from workshop_registry.models import RegistryIndex, UnifiedRegistryIndex
from workshop_registry.package import PackageInspectionError, inspect_package
from workshop_registry.signing import sign_index, verify_detached_signature

IMPORT_PERMISSION = {
    "name": "material.import",
    "reason": "Import the material selected by the user.",
}


def material_manifest(version: int, minimum: str) -> dict:
    manifest = valid_manifest() if version == 1 else backend_manifest()
    manifest["workshopApi"]["min"] = minimum
    manifest["permissions"] = [dict(IMPORT_PERMISSION)]
    return manifest


@pytest.mark.parametrize("manifest_version", [1, 2])
def test_material_import_package_roundtrips_a_signed_catalog(
    tmp_path: Path, valid_source: dict, manifest_version: int
) -> None:
    manifest = material_manifest(manifest_version, "1.2.0")
    files = (
        {"backend/main.py": MAIN, "backend/pylock.toml": LOCK.encode()}
        if manifest_version == 2
        else {}
    )
    path = write_package(tmp_path, manifest, files)
    package = inspect_package(path)
    repository = valid_source["repository"]
    asset_name = f"{manifest['id']}-1.0.0.lumina-workshop"
    download_url = f"{repository}/releases/download/v1.0.0/{asset_name}"

    modules_dir = tmp_path / "modules"
    modules_dir.mkdir()
    (modules_dir / f"{manifest['id']}.json").write_text(
        json.dumps(
            {
                "id": manifest["id"],
                "repository": repository,
                "publisher": manifest["publisher"],
            }
        ),
        encoding="utf-8",
    )

    unified_bytes, v1_bytes, _reviews = build_registry_outputs(
        modules_dir,
        generated_at="2026-11-26T00:00:00Z",
        icons_dir=tmp_path / "icons",
        repo_releases_fetcher=lambda _repo: [
            {
                "tag_name": "v1.0.0",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": asset_name,
                        "size": path.stat().st_size,
                        "browser_download_url": download_url,
                    }
                ],
            }
        ],
        asset_inspector=lambda _url, _id, _ver: (
            SimpleNamespace(size=path.stat().st_size, sha256=package.archive_sha256),
            package,
        ),
    )

    unified = UnifiedRegistryIndex.model_validate_json(unified_bytes)
    assert unified.modules[0].versions[0].permissions[0].name == "material.import"

    index = RegistryIndex.model_validate_json(v1_bytes)
    version = index.modules[0].versions[0]
    assert version.workshop_api.minimum == "1.2.0"
    assert json.loads(v1_bytes)["modules"][0]["versions"][0]["permissions"] == [
        IMPORT_PERMISSION
    ]
    private = Ed25519PrivateKey.generate()
    signature = sign_index(v1_bytes, private, key_id="test-material-import")
    assert (
        verify_detached_signature(
            v1_bytes, signature, {"test-material-import": private.public_key()}
        )
        == "test-material-import"
    )


@pytest.mark.parametrize("manifest_version", [1, 2])
def test_material_import_package_rejects_older_api(
    tmp_path: Path, manifest_version: int
) -> None:
    manifest = material_manifest(manifest_version, "1.1.0")
    files = (
        {"backend/main.py": MAIN, "backend/pylock.toml": LOCK.encode()}
        if manifest_version == 2
        else {}
    )
    with pytest.raises(PackageInspectionError, match=r"material.import.*1.2.0"):
        inspect_package(write_package(tmp_path, manifest, files))


@pytest.mark.parametrize("minimum", ["1.1.0", "1.2.0"])
def test_material_import_catalog_enforces_api_gate(
    valid_index: dict, minimum: str
) -> None:
    version = valid_index["modules"][0]["versions"][0]
    version["workshopApi"]["min"] = minimum
    version["permissions"] = [dict(IMPORT_PERMISSION)]
    if minimum == "1.1.0":
        with pytest.raises(ValidationError, match=r"material.import.*1.2.0"):
            RegistryIndex.model_validate(valid_index)
    else:
        parsed = RegistryIndex.model_validate(valid_index)
        assert (
            parsed.model_dump(by_alias=True, mode="json")["schemaVersion"] == 1
        )


@pytest.mark.parametrize("manifest_version", [1, 2])
def test_existing_permissions_keep_their_original_api_minimum(
    tmp_path: Path, manifest_version: int
) -> None:
    manifest = valid_manifest() if manifest_version == 1 else backend_manifest()
    manifest["permissions"] = [
        {"name": name, "reason": "Existing permission."}
        for name in (
            "image.pick",
            "project.storage",
            "color-library.read",
            "handoff.image",
        )
    ]
    files = (
        {"backend/main.py": MAIN, "backend/pylock.toml": LOCK.encode()}
        if manifest_version == 2
        else {}
    )
    package = inspect_package(write_package(tmp_path, manifest, files))
    assert package.manifest.workshop_api.minimum == (
        "1.0.0" if manifest_version == 1 else "1.1.0"
    )
