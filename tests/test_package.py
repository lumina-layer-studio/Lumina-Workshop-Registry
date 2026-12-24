from __future__ import annotations

import base64
import io
import json
import stat
import struct
import zlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import pytest
from PIL import Image

from workshop_registry import package as package_module
from workshop_registry.package import (
    PackageInspectionError,
    inspect_package,
)

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def valid_manifest() -> dict[str, object]:
    return {
        "manifestVersion": 1,
        "id": "fixture.hello",
        "version": "1.0.0",
        "name": {
            "zh-CN": "测试模块",
            "en-US": "Fixture module",
        },
        "description": {
            "zh-CN": "用于安装包测试",
            "en-US": "Used for package tests",
        },
        "publisher": "Lumina Layer Studio",
        "workshopApi": {
            "min": "1.0.0",
            "maxExclusive": "2.0.0",
        },
        "luminaVersion": {
            "min": "1.0.0",
        },
        "entrypoints": {
            "ui": "ui/index.html",
        },
        "permissions": [
            {
                "name": "project.storage",
                "reason": "Save editable fixture projects.",
            }
        ],
    }


def required_files() -> dict[str, bytes]:
    return {
        "ui/index.html": (
            b"<!doctype html><html><head></head><body>fixture</body></html>"
        ),
        "assets/icon.png": PNG_1X1,
        "README.md": b"# Fixture\n",
        "LICENSE": b"MIT\n",
    }


def write_raw_zip(
    tmp_path: Path,
    entries: list[tuple[str | ZipInfo, bytes]],
    *,
    compression: int = ZIP_DEFLATED,
    name: str = "module.lumina-workshop",
) -> Path:
    archive = tmp_path / name
    with ZipFile(archive, "w", compression=compression) as package:
        for entry_name, value in entries:
            package.writestr(entry_name, value)
    return archive


def write_workshop_zip(
    tmp_path: Path,
    *,
    manifest: dict[str, object] | None = None,
    files: dict[str, bytes] | None = None,
    compression: int = ZIP_DEFLATED,
    name: str = "module.lumina-workshop",
) -> Path:
    package_files = required_files()
    if files is not None:
        package_files.update(files)
    entries: list[tuple[str | ZipInfo, bytes]] = [
        (
            "manifest.json",
            json.dumps(
                manifest if manifest is not None else valid_manifest(),
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8"),
        )
    ]
    entries.extend(package_files.items())
    return write_raw_zip(
        tmp_path,
        entries,
        compression=compression,
        name=name,
    )


def make_apng() -> bytes:
    output = io.BytesIO()
    first = Image.new("RGBA", (2, 2), (255, 0, 0, 255))
    second = Image.new("RGBA", (2, 2), (0, 0, 255, 255))
    first.save(
        output,
        format="PNG",
        save_all=True,
        append_images=[second],
        duration=100,
        loop=0,
    )
    return output.getvalue()


def make_png_header(width: int, height: int) -> bytes:
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)

    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(kind)
        checksum = zlib.crc32(data, checksum)
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", checksum & 0xFFFFFFFF)
        )

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr_data) + chunk(b"IEND", b"")


def test_valid_package_is_inspected_without_execution(tmp_path: Path) -> None:
    archive = write_workshop_zip(tmp_path)

    inspected = inspect_package(archive)

    assert inspected.manifest.id == "fixture.hello"
    assert inspected.manifest.version == "1.0.0"
    assert inspected.entry_html == "ui/index.html"
    assert inspected.compressed_bytes == archive.stat().st_size
    assert inspected.unpacked_bytes > 0
    assert len(inspected.archive_sha256) == 64
    assert len(inspected.manifest_sha256) == 64


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("../escape.txt", "unsafe archive path"),
        ("/absolute.txt", "unsafe archive path"),
        ("folder\\escape.txt", "unsafe archive path"),
        ("UI/index.html", "case-insensitive duplicate"),
    ],
)
def test_archive_paths_fail_closed(
    tmp_path: Path,
    name: str,
    message: str,
) -> None:
    entry = ZipInfo(name)
    # ZipInfo normalizes backslashes on Windows before writing the archive.
    entry.filename = name
    archive = write_raw_zip(
        tmp_path,
        [("ui/index.html", b"ok"), (entry, b"x")],
    )

    with pytest.raises(PackageInspectionError, match=message):
        inspect_package(archive)


def test_symlink_member_is_rejected(tmp_path: Path) -> None:
    link = ZipInfo("assets/link")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    archive = write_raw_zip(tmp_path, [(link, b"../../outside")])

    with pytest.raises(PackageInspectionError, match="symbolic link"):
        inspect_package(archive)


def test_more_than_2000_members_is_rejected(tmp_path: Path) -> None:
    archive = write_raw_zip(
        tmp_path,
        [(f"extra/{index}.txt", b"x") for index in range(2001)],
        compression=ZIP_STORED,
    )

    with pytest.raises(PackageInspectionError, match="file count"):
        inspect_package(archive)


def test_declared_single_file_limit_is_checked_before_reading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = write_workshop_zip(tmp_path, compression=ZIP_STORED)
    monkeypatch.setattr(package_module, "MAX_FILE_BYTES", 32)

    with pytest.raises(PackageInspectionError, match="file size"):
        inspect_package(archive)


def test_declared_aggregate_limit_is_checked_before_reading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = write_workshop_zip(tmp_path, compression=ZIP_STORED)
    monkeypatch.setattr(package_module, "MAX_FILE_BYTES", 1024 * 1024)
    monkeypatch.setattr(package_module, "MAX_UNPACKED_BYTES", 128)

    with pytest.raises(PackageInspectionError, match="unpacked size"):
        inspect_package(archive)


def test_zip_bomb_ratio_is_rejected(tmp_path: Path) -> None:
    archive = write_raw_zip(
        tmp_path,
        [("ui/index.html", b"0" * (2 * 1024 * 1024))],
    )

    with pytest.raises(PackageInspectionError, match="compression ratio"):
        inspect_package(archive, max_ratio=2)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda manifest: manifest.update({"unexpected": True}),
            "manifest",
        ),
        (
            lambda manifest: manifest.update({"version": "1.0"}),
            "SemVer",
        ),
        (
            lambda manifest: manifest["permissions"][0].update(
                {"name": "network.fetch"}
            ),
            "permission",
        ),
        (
            lambda manifest: manifest["permissions"][0].update({"reason": "  "}),
            "reason",
        ),
    ],
)
def test_manifest_is_strictly_validated(
    tmp_path: Path,
    mutate,
    message: str,
) -> None:
    manifest = valid_manifest()
    mutate(manifest)
    archive = write_workshop_zip(tmp_path, manifest=manifest)

    with pytest.raises(PackageInspectionError, match=message):
        inspect_package(archive)


def test_missing_manifest_or_ui_entry_is_rejected(tmp_path: Path) -> None:
    archive_no_manifest = write_raw_zip(
        tmp_path,
        [("ui/index.html", b"<html></html>")],
        name="no-manifest.lumina-workshop",
    )
    with pytest.raises(PackageInspectionError, match="missing required file"):
        inspect_package(archive_no_manifest)

    archive_no_ui = write_raw_zip(
        tmp_path,
        [("manifest.json", json.dumps(valid_manifest()).encode("utf-8"))],
        name="no-ui.lumina-workshop",
    )
    with pytest.raises(PackageInspectionError, match="missing required file"):
        inspect_package(archive_no_ui)


def test_multifile_package_and_icon_extraction(tmp_path: Path) -> None:
    archive = write_workshop_zip(
        tmp_path,
        files={
            "ui/app.js": b"console.log(1);",
            "assets/logo.svg": b"<svg></svg>",
        },
    )
    inspected = inspect_package(archive)
    assert inspected.icon_png == PNG_1X1
    assert "ui/app.js" in inspected.member_names


def test_v3_native_package_without_ui_or_icon(tmp_path: Path) -> None:
    manifest = {
        "manifestVersion": 3,
        "id": "example.usb-meter",
        "version": "0.1.0",
        "name": "Demo USB",
        "nativeApi": {"min": "1.0.0", "maxExclusive": "2.0.0"},
        "requiredCapabilities": ["serial", "materials"],
        "hardwareMatch": {"device_models": ["demo.meter"]},
        "platforms": ["darwin", "win32"],
        "entry": "dist/index.js",
    }
    archive = write_raw_zip(
        tmp_path,
        [
            ("manifest.json", json.dumps(manifest).encode("utf-8")),
            ("dist/index.js", b"export default {};"),
        ],
    )
    inspected = inspect_package(archive)
    assert inspected.manifest.manifest_version == 3
    assert inspected.entry_html is None
    assert inspected.icon_png is None


def test_invalid_or_oversized_icon_is_omitted_without_failing(
    tmp_path: Path,
) -> None:
    non_png = write_workshop_zip(
        tmp_path,
        files={"assets/icon.png": b"not a png"},
        name="non-png.lumina-workshop",
    )
    assert inspect_package(non_png).icon_png is None

    oversized = write_workshop_zip(
        tmp_path,
        files={
            "assets/icon.png": (
                b"\x89PNG\r\n\x1a\n" + b"0" * (package_module.MAX_ICON_BYTES + 1)
            )
        },
        compression=ZIP_STORED,
        name="oversized.lumina-workshop",
    )
    assert inspect_package(oversized).icon_png is None
