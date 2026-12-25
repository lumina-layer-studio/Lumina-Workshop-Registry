from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError

from workshop_registry.models import (
    ModuleSource,
    RegistryIndex,
    ReviewIndex,
    UnifiedRegistryIndex,
    WorkshopManifestV3,
    normalize_localized_text,
)

ROOT = Path(__file__).resolve().parents[1]


def test_source_accepts_minimal_two_fields() -> None:
    source = ModuleSource.model_validate(
        {
            "id": "kolvum.probe",
            "repository": "https://github.com/MESFET5198/kolvum-probe-workshop",
        }
    )
    assert source.id == "kolvum.probe"
    assert source.official is False
    assert source.name is None
    assert source.summary is None
    assert source.publisher is None


def test_source_rejects_unknown_fields(valid_source: dict) -> None:
    valid_source["unexpected"] = True
    with pytest.raises(ValidationError):
        ModuleSource.model_validate(valid_source)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", "Invalid.ID"),
        ("id", "ab"),
        ("repository", "http://github.com/example/module"),
        ("repository", "https://gitlab.com/example/module"),
        ("repository", "https://github.com/example/module.git"),
        ("repository", "https://github.com/example/module/"),
        ("repository", "https://user:pass@github.com/example/module"),
        ("repository", "https://github.com/example/module?tab=readme"),
        ("repository", "https://github.com/example/module#top"),
    ],
)
def test_source_rejects_invalid_identity(
    valid_source: dict,
    field: str,
    value: object,
) -> None:
    valid_source[field] = value
    with pytest.raises(ValidationError):
        ModuleSource.model_validate(valid_source)


def test_manifest_v3_parses_optional_fields_and_ignores_extra() -> None:
    manifest = WorkshopManifestV3.model_validate(
        {
            "manifestVersion": 3,
            "id": "example.usb-meter",
            "version": "0.1.0",
            "name": "Demo USB",
            "summary": "USB meter plugin",
            "publisher": "example",
            "nativeApi": {"min": "1.0.0", "maxExclusive": "2.0.0"},
            "luminaVersion": {"min": "2.1.0"},
            "requiredCapabilities": ["serial", "materials", "ui"],
            "hardwareMatch": {"device_models": ["demo.meter"]},
            "platforms": ["darwin", "win32"],
            "entry": "dist/index.js",
            "contributions": {"panels": []},
        }
    )
    assert manifest.manifest_version == 3
    assert manifest.lumina_version is not None
    assert manifest.lumina_version.minimum == "2.1.0"
    assert manifest.platforms == ("darwin", "win32")
    assert manifest.hardware_match is not None
    assert manifest.hardware_match.device_models == ("demo.meter",)
    assert manifest.required_capabilities == ("serial", "materials", "ui")
    name = normalize_localized_text(manifest.name)
    assert name is not None
    assert name.model_dump(by_alias=True) == {
        "zh-CN": "Demo USB",
        "en-US": "Demo USB",
    }


def test_registry_rejects_duplicate_module_versions(
    valid_index: dict,
) -> None:
    valid_index["modules"].append(deepcopy(valid_index["modules"][0]))
    with pytest.raises(ValidationError, match="duplicate module"):
        RegistryIndex.model_validate(valid_index)


def test_registry_requires_exact_download_url(valid_index: dict) -> None:
    valid_index["modules"][0]["versions"][0]["downloadUrl"] = (
        "https://github.com/attacker/repo/releases/download/"
        "v1.0.0/lumina.bead-pattern-1.0.0.lumina-workshop"
    )
    with pytest.raises(ValidationError, match="downloadUrl"):
        RegistryIndex.model_validate(valid_index)


@pytest.mark.parametrize(
    ("model", "filename"),
    [
        (ModuleSource, "module-source-v1.schema.json"),
        (UnifiedRegistryIndex, "registry.schema.json"),
        (RegistryIndex, "registry-v1.schema.json"),
        (ReviewIndex, "reviews-v1.schema.json"),
    ],
)
def test_checked_json_schemas_match_models(model, filename: str) -> None:
    expected = (
        json.dumps(
            model.model_json_schema(by_alias=True),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    actual = (ROOT / "schemas" / filename).read_text(encoding="utf-8")
    assert actual == expected
