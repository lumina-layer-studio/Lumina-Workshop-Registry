"""Construct the non-executable GitHub Pages publication directory."""

from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path

PAGE_FILENAMES = frozenset(
    {
        "index.html",
        "registry.json",
        "icons",
        "registry-v1.json",
        "registry-v1.sig",
        "reviews-v1.json",
        "reviews-v1.sig",
    }
)

_ICON_PATH_RE = re.compile(r"/icons/([a-z0-9.-]+)/([^/]+\.png)$")

INDEX_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Lumina Workshop Registry</title></head>
<body>
<h1>Lumina Workshop Registry</h1>
<p>This site publishes the machine-readable Lumina Workshop module catalogue.</p>
<ul>
{registry}<li><a href="registry-v1.json">registry-v1.json</a></li>
<li><a href="registry-v1.sig">registry-v1.sig</a></li>
{reviews}</ul>
</body>
</html>
"""
REVIEWS_HTML = (
    '<li><a href="reviews-v1.json">reviews-v1.json</a> '
    "(signed backend code reviews)</li>\n"
    '<li><a href="reviews-v1.sig">reviews-v1.sig</a></li>\n'
)


def _referenced_icon_paths(registry_path: Path) -> list[tuple[str, str]]:
    data = json.loads(registry_path.read_text(encoding="utf-8"))
    refs: list[tuple[str, str]] = []
    for mod in data.get("modules", []):
        if not isinstance(mod, dict):
            continue
        icon_url = mod.get("iconUrl")
        if not isinstance(icon_url, str):
            continue
        match = _ICON_PATH_RE.search(icon_url)
        if match:
            refs.append((match.group(1), match.group(2)))
    return refs


def build_pages(
    *,
    index: Path,
    signature: Path,
    output: Path,
    registry: Path | None = None,
    icons_dir: Path | None = None,
    reviews: Path | None = None,
    reviews_signature: Path | None = None,
) -> None:
    """Create the public Pages directory with registry.json, icons/, and v1 files."""

    if (reviews is None) != (reviews_signature is None):
        raise ValueError("reviews and reviews signature must be published together")

    if output.is_symlink() or output.is_junction():
        raise ValueError("Pages output must not be a symlink or junction")
    if output.exists():
        if not output.is_dir():
            raise ValueError("Pages output must be a directory")
        existing = tuple(output.iterdir())
        unknown = sorted(
            path.name for path in existing if path.name not in PAGE_FILENAMES
        )
        if unknown:
            raise ValueError(
                "Pages output contains unknown content: "
                + ", ".join(unknown)
            )
        for path in existing:
            if path.is_symlink() or path.is_junction():
                raise ValueError("generated Pages entries must not be links")
            if path.name == "icons" and path.is_dir():
                shutil.rmtree(path)
            elif path.is_file():
                path.unlink()
            else:
                raise ValueError("generated Pages entries must be regular files")
    else:
        output.mkdir(parents=True)

    if registry is not None:
        shutil.copyfile(registry, output / "registry.json")
        if icons_dir is not None and icons_dir.is_dir():
            for module_id, filename in _referenced_icon_paths(registry):
                src = icons_dir / module_id / filename
                if src.is_file() and not src.is_symlink():
                    dest = output / "icons" / module_id / filename
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dest)

    shutil.copyfile(index, output / "registry-v1.json")
    shutil.copyfile(signature, output / "registry-v1.sig")
    if reviews is not None and reviews_signature is not None:
        shutil.copyfile(reviews, output / "reviews-v1.json")
        shutil.copyfile(reviews_signature, output / "reviews-v1.sig")

    registry_html = (
        '<li><a href="registry.json">registry.json</a></li>\n'
        if registry is not None
        else ""
    )
    (output / "index.html").write_text(
        INDEX_HTML.replace("{registry}", registry_html).replace(
            "{reviews}", REVIEWS_HTML if reviews is not None else ""
        ),
        encoding="utf-8",
        newline="\n",
    )


def main() -> int:
    """Build one bounded Pages directory."""

    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", type=Path)
    parser.add_argument("--icons-dir", type=Path)
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--signature", type=Path, required=True)
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--reviews-signature", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    build_pages(
        index=arguments.index,
        signature=arguments.signature,
        output=arguments.output,
        registry=arguments.registry,
        icons_dir=arguments.icons_dir,
        reviews=arguments.reviews,
        reviews_signature=arguments.reviews_signature,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
