"""Manifest v2 packages and signed backend review attestations."""

from __future__ import annotations

import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from scripts.build_pages import build_pages
from tests.test_package import PNG_1X1
from workshop_registry.models import WorkshopManifestV2, catalog_permissions
from workshop_registry.package import PackageInspectionError, inspect_package

GENERATED_AT = "2026-11-04T00:00:00Z"
WHEEL_URL = "https://files.pythonhosted.org/packages/aa/demo-1.0.0-py3-none-any.whl"
LOCK = (
    'lock-version = "1.0"\n'
    "[[packages]]\n"
    'name = "demo"\n'
    'version = "1.0.0"\n'
    "[[packages.wheels]]\n"
    f'url = "{WHEEL_URL}"\n'
    f'hashes = {{ sha256 = "{"c" * 64}" }}\n'
)
MAIN = b"x = 1\n"


def backend_manifest() -> dict:
    return {
        "manifestVersion": 2,
        "id": "fixture.backend",
        "version": "1.0.0",
        "name": {"zh-CN": "后端模块", "en-US": "Backend module"},
        "description": {"zh-CN": "测试", "en-US": "Test"},
        "publisher": "Lumina Layer Studio",
        "workshopApi": {"min": "1.1.0", "maxExclusive": "2.0.0"},
        "luminaVersion": {"min": "2.0.0"},
        "entrypoints": {"ui": "ui/index.html"},
        "permissions": [],
        "backend": {
            "entry": "backend/main.py",
            "python": "3.12",
            "lock": "backend/pylock.toml",
            "platforms": ["windows-x86_64", "linux-x86_64"],
            "capabilities": [{"name": "network", "reason": "Fetch samples."}],
        },
    }


def write_package(tmp_path: Path, manifest: dict, files: dict[str, bytes]) -> Path:
    path = tmp_path / f"{manifest['id']}-{manifest['version']}.lumina-workshop"
    entries = {
        "manifest.json": json.dumps(manifest).encode("utf-8"),
        "ui/index.html": b"<!doctype html><html><head></head><body></body></html>",
        "assets/icon.png": PNG_1X1,
        "README.md": b"# readme\n",
        "LICENSE": b"MIT\n",
        **files,
    }
    with ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


def test_v2_backend_package_is_inspected_like_the_host(tmp_path: Path) -> None:
    files = {"backend/main.py": MAIN, "backend/pylock.toml": LOCK.encode()}
    inspected = inspect_package(write_package(tmp_path, backend_manifest(), files))
    assert isinstance(inspected.manifest, WorkshopManifestV2)


@pytest.mark.parametrize(
    "files",
    [
        {
            "backend/main.py": MAIN,
            "backend/pylock.toml": LOCK.encode(),
            "backend/native.pyd": b"MZ",
        },
        {
            "backend/main.py": MAIN,
            "backend/pylock.toml": LOCK.replace("https://", "http://").encode(),
        },
        {"backend/main.py": MAIN},
    ],
)
def test_backend_packages_reject_native_code_insecure_locks_and_missing_files(
    tmp_path: Path, files: dict[str, bytes]
) -> None:
    with pytest.raises(PackageInspectionError):
        inspect_package(write_package(tmp_path, backend_manifest(), files))


def test_download_candidates_and_localized_manifest_fields(tmp_path: Path) -> None:
    manifest = backend_manifest()
    manifest["workshopApi"]["min"] = "1.2.0"
    localized = {"zh-CN": "保存文档", "en-US": "Save the document."}
    manifest["permissions"] = [
        {
            "name": "project.storage",
            "reason": "Save the document.",
            "reasonI18n": localized,
        }
    ]
    manifest["backend"]["capabilities"][0]["reasonI18n"] = localized
    manifest["backend"]["downloadSources"] = {
        "python": ["https://cdn.example/python/releases/download"],
        "wheels": {"c" * 64: ["https://cdn.example/demo-1.0.0-py3-none-any.whl"]},
    }
    manifest["backend"]["artifacts"] = [{
        "id": "labels", "fileName": "labels.json", "url": "https://example.com/labels.json",
        "mirrors": ["https://cdn.example/labels.json"],
        "sha256": "a" * 64, "bytes": 12, "license": "CC0-1.0",
    }]
    files = {"backend/main.py": MAIN, "backend/pylock.toml": LOCK.encode()}
    inspected = inspect_package(write_package(tmp_path, manifest, files))
    projected = [
        p.model_dump(by_alias=True, mode="json")
        for p in catalog_permissions(inspected.manifest.permissions)
    ]
    assert projected == [
        {"name": "project.storage", "reason": "Save the document."}
    ]

    manifest["workshopApi"]["min"] = "1.1.0"
    with pytest.raises(ValidationError):
        WorkshopManifestV2.model_validate(manifest)
    manifest["workshopApi"]["min"] = "1.2.0"

    manifest["backend"]["downloadSources"]["wheels"]["d" * 64] = [
        "https://cdn.example/other-1.0.0-py3-none-any.whl"
    ]
    with pytest.raises(PackageInspectionError, match="wheel"):
        inspect_package(write_package(tmp_path, manifest, files))
    manifest["backend"]["artifacts"][0]["mirrors"] = ["http://cdn.example/labels.json"]
    with pytest.raises(ValidationError):
        WorkshopManifestV2.model_validate(manifest)


def test_explicit_new_null_fields_still_require_the_new_api() -> None:
    manifest = backend_manifest()
    manifest["backend"]["downloadSources"] = None
    with pytest.raises(ValidationError, match=r">= 1.2.0"):
        WorkshopManifestV2.model_validate(manifest)


def test_windows_artifact_disallows_reserved_file_names() -> None:
    manifest = backend_manifest()
    manifest["workshopApi"]["min"] = "1.2.0"
    manifest["backend"]["artifacts"] = [{
        "id": "labels", "fileName": "aux.json", "url": "https://example.com/labels.json",
        "sha256": "a" * 64, "bytes": 12, "license": "CC0-1.0",
    }]
    with pytest.raises(ValidationError, match="reserved on Windows"):
        WorkshopManifestV2.model_validate(manifest)
    manifest["backend"]["platforms"] = ["linux-x86_64"]
    validated = WorkshopManifestV2.model_validate(manifest)
    assert validated.backend.artifacts[0].file_name == "aux.json"


def test_backend_manifest_requires_backend_api() -> None:
    manifest = backend_manifest()
    manifest["workshopApi"] = {"min": "1.0.0", "maxExclusive": "2.0.0"}
    with pytest.raises(ValidationError):
        WorkshopManifestV2.model_validate(manifest)


def test_backend_manifest_accepts_project_snapshots_like_v1() -> None:
    manifest = backend_manifest()
    manifest["projectSnapshots"] = {"protocol": 1, "schemas": ["editor/v1"]}
    with pytest.raises(ValidationError, match=r"project\.storage"):
        WorkshopManifestV2.model_validate(manifest)
    manifest["permissions"] = [
        {"name": "project.storage", "reason": "Keep the editor state."}
    ]
    snapshots = WorkshopManifestV2.model_validate(manifest).project_snapshots
    assert snapshots is not None and snapshots.schemas == ("editor/v1",)


def test_pages_publish_reviews_as_a_signed_pair(tmp_path: Path) -> None:
    for name in ("index.json", "index.sig", "reviews.json", "reviews.sig"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    output = tmp_path / "pages"
    build_pages(
        index=tmp_path / "index.json",
        signature=tmp_path / "index.sig",
        reviews=tmp_path / "reviews.json",
        reviews_signature=tmp_path / "reviews.sig",
        output=output,
    )
    assert sorted(path.name for path in output.iterdir()) == [
        "index.html",
        "registry-v1.json",
        "registry-v1.sig",
        "reviews-v1.json",
        "reviews-v1.sig",
    ]
    with pytest.raises(ValueError):
        build_pages(
            index=tmp_path / "index.json",
            signature=tmp_path / "index.sig",
            reviews=tmp_path / "reviews.json",
            output=output,
        )
