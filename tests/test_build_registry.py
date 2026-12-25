from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts.build_registry import (
    RegistryBuildError,
    build_registry_outputs,
)
from tests.test_backend_contract import LOCK, MAIN, backend_manifest, write_package
from tests.test_package import PNG_1X1, valid_manifest, write_raw_zip
from workshop_registry.models import (
    RegistryIndex,
    ReviewIndex,
    UnifiedRegistryIndex,
)
from workshop_registry.package import inspect_package
from workshop_registry.release import ReleaseInspectionError
from workshop_registry.signing import sign_index, verify_detached_signature

ROOT = Path(__file__).resolve().parents[1]


def write_source(directory: Path, value: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{value['id']}.json"
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _make_v3_zip(
    tmp_path: Path,
    *,
    module_id: str,
    version: str = "0.1.0",
    name: str | dict = "Demo USB",
    summary: str | dict | None = "USB meter plugin",
    with_icon: bool = False,
) -> Path:
    manifest: dict = {
        "manifestVersion": 3,
        "id": module_id,
        "version": version,
        "name": name,
        "nativeApi": {"min": "1.0.0", "maxExclusive": "2.0.0"},
        "luminaVersion": {"min": "2.1.0"},
        "requiredCapabilities": ["serial", "materials"],
        "hardwareMatch": {"device_models": ["demo.meter"]},
        "platforms": ["darwin", "win32"],
    }
    if summary is not None:
        manifest["summary"] = summary
    entries: list[tuple[str, bytes]] = [
        ("manifest.json", json.dumps(manifest).encode("utf-8")),
        ("dist/index.js", b"export default {};"),
    ]
    if with_icon:
        entries.append(("assets/icon.png", PNG_1X1))
    return write_raw_zip(
        tmp_path, entries, name=f"{module_id}-{version}.lumina-workshop"
    )


def test_source_filename_and_duplicate_id_checks(tmp_path: Path) -> None:
    modules_dir = tmp_path / "modules"
    modules_dir.mkdir()
    (modules_dir / "wrong.name.json").write_text(
        json.dumps(
            {
                "id": "actual.id",
                "repository": "https://github.com/example/repo",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RegistryBuildError, match="source filename must equal"):
        build_registry_outputs(modules_dir, offline=True)


def test_unified_build_v1_v2_v3_same_repo_icons_and_v1_compat(
    tmp_path: Path,
) -> None:
    modules_dir = tmp_path / "modules"
    shared_repo = "https://github.com/example/shared-workshop"
    write_source(
        modules_dir,
        {
            "id": "alpha.v1",
            "repository": shared_repo,
            "official": False,
        },
    )
    write_source(
        modules_dir,
        {
            "id": "beta.v2",
            "repository": shared_repo,
            "official": True,
        },
    )
    write_source(
        modules_dir,
        {
            "id": "gamma.v3",
            "repository": "https://github.com/example/native-usb",
        },
    )

    m1 = valid_manifest()
    m1["id"] = "alpha.v1"
    m1["version"] = "1.0.0"
    (tmp_path / "z1").mkdir()
    p1 = write_package(tmp_path / "z1", m1, {})
    pkg1 = inspect_package(p1)

    m2 = backend_manifest()
    m2["id"] = "beta.v2"
    m2["version"] = "2.0.0"
    (tmp_path / "z2").mkdir()
    p2 = write_package(
        tmp_path / "z2",
        m2,
        {"backend/main.py": MAIN, "backend/pylock.toml": LOCK.encode()},
    )
    pkg2 = inspect_package(p2)

    (tmp_path / "z3").mkdir()
    p3 = _make_v3_zip(tmp_path / "z3", module_id="gamma.v3", version="0.1.0")
    pkg3 = inspect_package(p3)

    # alpha.v1 has ZIP icon, beta.v2 has Release icon.png, gamma.v3 has neither.
    pkg2_no_icon = pkg2.model_copy(update={"icon_png": None})

    releases_map = {
        shared_repo: [
            {
                "tag_name": "v1.0.0",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "alpha.v1-1.0.0.lumina-workshop",
                        "size": p1.stat().st_size,
                        "browser_download_url": (
                            f"{shared_repo}/releases/download/v1.0.0/"
                            "alpha.v1-1.0.0.lumina-workshop"
                        ),
                    }
                ],
            },
            {
                "tag_name": "v2.0.0",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "beta.v2-2.0.0.lumina-workshop",
                        "size": p2.stat().st_size,
                        "browser_download_url": (
                            f"{shared_repo}/releases/download/v2.0.0/"
                            "beta.v2-2.0.0.lumina-workshop"
                        ),
                    },
                    {
                        "name": "icon.png",
                        "size": len(PNG_1X1),
                        "browser_download_url": (
                            f"{shared_repo}/releases/download/v2.0.0/icon.png"
                        ),
                    },
                ],
            },
            {
                "tag_name": "v9.9.9-beta.1",
                "draft": False,
                "prerelease": True,
                "assets": [],
            },
        ],
        "https://github.com/example/native-usb": [
            {
                "tag_name": "v0.1.0",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "gamma.v3-0.1.0.lumina-workshop",
                        "size": p3.stat().st_size,
                        "browser_download_url": (
                            "https://github.com/example/native-usb/releases/download/"
                            "v0.1.0/gamma.v3-0.1.0.lumina-workshop"
                        ),
                    }
                ],
            }
        ],
    }

    pkgs = {
        ("alpha.v1", "1.0.0"): (
            SimpleNamespace(size=p1.stat().st_size, sha256=pkg1.archive_sha256),
            pkg1,
        ),
        ("beta.v2", "2.0.0"): (
            SimpleNamespace(size=p2.stat().st_size, sha256=pkg2.archive_sha256),
            pkg2_no_icon,
        ),
        ("gamma.v3", "0.1.0"): (
            SimpleNamespace(size=p3.stat().st_size, sha256=pkg3.archive_sha256),
            pkg3,
        ),
    }

    icons_dir = tmp_path / "dist" / "icons"
    unified_bytes, v1_bytes, reviews_bytes = build_registry_outputs(
        modules_dir,
        generated_at="2026-12-24T00:00:00Z",
        icons_dir=icons_dir,
        pages_base_url="https://example.github.io/Registry",
        repo_releases_fetcher=lambda repo: releases_map[repo],
        asset_inspector=lambda _url, mod_id, ver: pkgs[(mod_id, ver)],
    )

    unified = UnifiedRegistryIndex.model_validate_json(unified_bytes)
    assert [m.module_id for m in unified.modules] == [
        "alpha.v1",
        "beta.v2",
        "gamma.v3",
    ]
    alpha, beta, gamma = unified.modules
    assert alpha.icon_url == "https://example.github.io/Registry/icons/alpha.v1/1.0.0.png"
    assert (icons_dir / "alpha.v1" / "1.0.0.png").read_bytes() == PNG_1X1
    assert beta.official is True
    assert beta.icon_url == f"{shared_repo}/releases/download/v2.0.0/icon.png"
    assert len(beta.versions[0].backend_capabilities) == 1
    assert beta.versions[0].backend_capabilities[0].name == "network"
    assert gamma.icon_url is None
    assert gamma.publisher == "example"
    assert gamma.name.model_dump(by_alias=True) == {
        "zh-CN": "Demo USB",
        "en-US": "Demo USB",
    }
    v3_ver = gamma.versions[0]
    assert v3_ver.manifest_version == 3
    assert v3_ver.platforms == ("darwin", "win32")
    assert v3_ver.hardware_match.device_models == ("demo.meter",)
    assert v3_ver.required_capabilities == ("serial", "materials")

    # Legacy compat checks: strictly excludes v3 and iconUrl
    v1_dict = json.loads(v1_bytes)
    assert "gamma.v3" not in [m["moduleId"] for m in v1_dict["modules"]]
    assert b"iconUrl" not in v1_bytes
    assert b"manifestVersion" not in v1_bytes
    RegistryIndex.model_validate_json(v1_bytes)
    ReviewIndex.model_validate_json(reviews_bytes)

    v1_schema = json.loads(
        (ROOT / "schemas" / "registry-v1.schema.json").read_text(encoding="utf-8")
    )
    reviews_schema = json.loads(
        (ROOT / "schemas" / "reviews-v1.schema.json").read_text(encoding="utf-8")
    )
    jsonschema.validate(v1_dict, v1_schema)
    jsonschema.validate(json.loads(reviews_bytes), reviews_schema)

    # Ed25519 sign & verify
    priv = Ed25519PrivateKey.generate()
    sig = sign_index(v1_bytes, priv, key_id="test-key")
    assert (
        verify_detached_signature(
            v1_bytes, sig, {"test-key": priv.public_key()}
        )
        == "test-key"
    )


def test_incremental_icon_preservation_and_fallback_reextract(
    tmp_path: Path,
) -> None:
    modules_dir = tmp_path / "modules"
    repo = "https://github.com/example/probe"
    write_source(modules_dir, {"id": "kolvum.probe", "repository": repo})

    m1 = valid_manifest()
    m1["id"] = "kolvum.probe"
    m1["version"] = "1.0.1"
    (tmp_path / "z").mkdir()
    p1 = write_package(tmp_path / "z", m1, {})
    pkg1 = inspect_package(p1)
    dl_url = f"{repo}/releases/download/v1.0.1/kolvum.probe-1.0.1.lumina-workshop"
    releases = [
        {
            "tag_name": "v1.0.1",
            "draft": False,
            "prerelease": False,
            "assets": [
                {
                    "name": "kolvum.probe-1.0.1.lumina-workshop",
                    "size": p1.stat().st_size,
                    "browser_download_url": dl_url,
                }
            ],
        }
    ]

    # Initial build
    icons_1 = tmp_path / "icons_1"
    u1, v1_1, _ = build_registry_outputs(
        modules_dir,
        generated_at="2026-12-24T00:00:00Z",
        icons_dir=icons_1,
        pages_base_url="https://example.github.io/Reg",
        repo_releases_fetcher=lambda _r: releases,
        asset_inspector=lambda _u, _i, _v: (
            SimpleNamespace(size=p1.stat().st_size, sha256=pkg1.archive_sha256),
            pkg1,
        ),
    )

    # Incremental build with previous_icons_dir: asset_inspector should NOT be called
    icons_2 = tmp_path / "icons_2"
    u2, _, _ = build_registry_outputs(
        modules_dir,
        icons_dir=icons_2,
        pages_base_url="https://example.github.io/Reg",
        previous_registry=json.loads(u1),
        previous_v1_registry=json.loads(v1_1),
        previous_icons_dir=icons_1,
        repo_releases_fetcher=lambda _r: releases,
        asset_inspector=lambda _u, _i, _v: (_ for _ in ()).throw(
            AssertionError("should not re-download")
        ),
    )
    assert json.loads(u2)["generatedAt"] == "2026-12-24T00:00:00Z"
    assert (icons_2 / "kolvum.probe" / "1.0.1.png").read_bytes() == PNG_1X1

    # Incremental build when cached icon is missing: falls back to asset_inspector
    icons_3 = tmp_path / "icons_3"
    u3, _, _ = build_registry_outputs(
        modules_dir,
        generated_at="2026-12-24T01:00:00Z",
        icons_dir=icons_3,
        pages_base_url="https://example.github.io/Reg",
        previous_registry=json.loads(u1),
        previous_v1_registry=json.loads(v1_1),
        previous_icons_dir=tmp_path / "empty_icons",
        icon_fetcher=lambda _url: None,
        repo_releases_fetcher=lambda _r: releases,
        asset_inspector=lambda _u, _i, _v: (
            SimpleNamespace(size=p1.stat().st_size, sha256=pkg1.archive_sha256),
            pkg1,
        ),
    )
    assert (icons_3 / "kolvum.probe" / "1.0.1.png").read_bytes() == PNG_1X1
    assert json.loads(u3)["modules"][0]["iconUrl"].endswith("/1.0.1.png")


def test_single_repo_failure_preserves_cache_and_warns(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    modules_dir = tmp_path / "modules"
    write_source(
        modules_dir,
        {"id": "good.mod", "repository": "https://github.com/example/good"},
    )
    write_source(
        modules_dir,
        {"id": "flaky.mod", "repository": "https://github.com/example/flaky"},
    )

    prev_reg = {
        "generatedAt": "2026-12-23T00:00:00Z",
        "modules": [
            {
                "moduleId": "flaky.mod",
                "repository": "https://github.com/example/flaky",
                "official": False,
                "publisher": "example",
                "name": {"zh-CN": "Flaky", "en-US": "Flaky"},
                "description": {"zh-CN": "Desc", "en-US": "Desc"},
                "iconUrl": "https://example.github.io/Reg/icons/flaky.mod/1.0.0.png",
                "versions": [
                    {
                        "version": "1.0.0",
                        "manifestVersion": 3,
                        "downloadUrl": (
                            "https://github.com/example/flaky/releases/download/"
                            "v1.0.0/flaky.mod-1.0.0.lumina-workshop"
                        ),
                        "assetBytes": 100,
                        "sha256": "a" * 64,
                        "nativeApi": {"min": "1.0.0", "maxExclusive": "2.0.0"},
                        "requiredCapabilities": [],
                    }
                ],
            }
        ],
    }

    prev_icons = tmp_path / "prev_icons"
    (prev_icons / "flaky.mod").mkdir(parents=True)
    (prev_icons / "flaky.mod" / "1.0.0.png").write_bytes(PNG_1X1)

    def fetcher(repo: str) -> list[dict]:
        if "flaky" in repo:
            raise ReleaseInspectionError("rate limited")
        return []

    with caplog.at_level(logging.WARNING):
        icons_out = tmp_path / "icons_out"
        unified_bytes, _, _ = build_registry_outputs(
            modules_dir,
            generated_at="2026-12-24T00:00:00Z",
            icons_dir=icons_out,
            pages_base_url="https://example.github.io/Reg",
            previous_registry=prev_reg,
            previous_icons_dir=prev_icons,
            repo_releases_fetcher=fetcher,
        )

    assert "rate limited" in caplog.text
    unified = json.loads(unified_bytes)
    by_id = {m["moduleId"]: m for m in unified["modules"]}
    assert len(by_id["flaky.mod"]["versions"]) == 1
    assert (icons_out / "flaky.mod" / "1.0.0.png").read_bytes() == PNG_1X1
    assert by_id["good.mod"]["versions"] == []
