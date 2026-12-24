from __future__ import annotations

import sys
from pathlib import Path

import pytest

from scripts.build_pages import build_pages


def write_inputs(directory: Path) -> tuple[Path, Path]:
    index = directory / "registry.json"
    signature = directory / "registry.sig"
    index.write_text('{"schemaVersion":1}\n', encoding="utf-8")
    signature.write_text('{"signature":"test"}\n', encoding="utf-8")
    return index, signature


def test_build_pages_replaces_only_known_generated_files(
    tmp_path: Path,
) -> None:
    index, signature = write_inputs(tmp_path)
    output = tmp_path / "pages"
    output.mkdir()
    (output / "index.html").write_text("stale", encoding="utf-8")
    (output / "registry-v1.json").write_text("stale", encoding="utf-8")
    (output / "registry-v1.sig").write_text("stale", encoding="utf-8")

    build_pages(index=index, signature=signature, output=output)

    assert sorted(path.name for path in output.iterdir()) == [
        "index.html",
        "registry-v1.json",
        "registry-v1.sig",
    ]
    assert (output / "registry-v1.json").read_bytes() == index.read_bytes()
    assert (output / "registry-v1.sig").read_bytes() == signature.read_bytes()


def test_build_pages_refuses_unknown_existing_content(
    tmp_path: Path,
) -> None:
    index, signature = write_inputs(tmp_path)
    output = tmp_path / "pages"
    output.mkdir()
    important = output / "keep-me.txt"
    important.write_text("user data", encoding="utf-8")

    with pytest.raises(ValueError, match="unknown content"):
        build_pages(index=index, signature=signature, output=output)

    assert important.read_text(encoding="utf-8") == "user data"


def test_build_pages_refuses_linked_output(tmp_path: Path) -> None:
    index, signature = write_inputs(tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    original = target / "index.html"
    original.write_text("keep", encoding="utf-8")
    output = tmp_path / "pages"
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(output))
    else:
        output.symlink_to(target, target_is_directory=True)

    with pytest.raises(ValueError, match="symlink or junction"):
        build_pages(index=index, signature=signature, output=output)

    assert list(target.iterdir()) == [original]
    assert original.read_text(encoding="utf-8") == "keep"


def test_build_pages_includes_unified_registry_and_referenced_icons(
    tmp_path: Path,
) -> None:
    index, signature = write_inputs(tmp_path)
    unified = tmp_path / "unified-registry.json"
    unified.write_text(
        '{"generatedAt":"2026-12-24T00:00:00Z","modules":['
        '{"moduleId":"kolvum.probe","iconUrl":'
        '"https://example.github.io/Reg/icons/kolvum.probe/1.0.1.png"}'
        "]}\n",
        encoding="utf-8",
    )
    icons_dir = tmp_path / "icons"
    (icons_dir / "kolvum.probe").mkdir(parents=True)
    (icons_dir / "kolvum.probe" / "1.0.1.png").write_bytes(b"\x89PNG\r\n\x1a\n1")
    (icons_dir / "kolvum.probe" / "1.0.0.png").write_bytes(b"\x89PNG\r\n\x1a\n0")

    output = tmp_path / "pages"
    build_pages(
        registry=unified,
        icons_dir=icons_dir,
        index=index,
        signature=signature,
        output=output,
    )
    assert (output / "registry.json").read_bytes() == unified.read_bytes()
    assert (output / "icons" / "kolvum.probe" / "1.0.1.png").is_file()
    assert not (output / "icons" / "kolvum.probe" / "1.0.0.png").exists()
