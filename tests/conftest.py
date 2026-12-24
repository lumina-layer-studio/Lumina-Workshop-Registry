from __future__ import annotations

import pytest


@pytest.fixture
def valid_source() -> dict:
    return {
        "id": "lumina.bead-pattern",
        "repository": (
            "https://github.com/lumina-layer-studio/"
            "Lumina-Fuse-Bead-Studio"
        ),
        "official": True,
        "publisher": "Lumina Studio",
    }


@pytest.fixture
def valid_index() -> dict:
    repo = "https://github.com/lumina-layer-studio/Lumina-Fuse-Bead-Studio"
    return {
        "schemaVersion": 1,
        "generatedAt": "2026-07-30T00:00:00Z",
        "modules": [
            {
                "moduleId": "lumina.bead-pattern",
                "repository": repo,
                "official": True,
                "publisher": "Lumina Studio",
                "name": {
                    "zh-CN": "拼豆工作台",
                    "en-US": "Fuse Bead Studio",
                },
                "description": {
                    "zh-CN": "把清晰图纸变成可编辑拼豆矩阵。",
                    "en-US": "Turn clear charts into editable bead matrices.",
                },
                "versions": [
                    {
                        "version": "1.0.0",
                        "releaseTag": "v1.0.0",
                        "assetName": "lumina.bead-pattern-1.0.0.lumina-workshop",
                        "downloadUrl": (
                            f"{repo}/releases/download/v1.0.0/"
                            "lumina.bead-pattern-1.0.0.lumina-workshop"
                        ),
                        "assetBytes": 12345,
                        "sha256": "a" * 64,
                        "manifestSha256": "b" * 64,
                        "workshopApi": {
                            "min": "1.0.0",
                            "maxExclusive": "2.0.0",
                        },
                        "luminaVersion": {"min": "2.0.0"},
                        "permissions": [
                            {
                                "name": "image.pick",
                                "reason": "选择并读取拼豆图纸或截图",
                            },
                        ],
                        "state": "active",
                        "revocation": None,
                    },
                ],
            }
        ],
    }
