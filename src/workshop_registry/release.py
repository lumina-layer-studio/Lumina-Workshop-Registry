"""Bounded inspection of immutable public GitHub Release assets."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from .models import InspectedPackage, validate_semver
from .package import MAX_ICON_BYTES, PackageInspectionError, inspect_package

MAX_RELEASE_ASSET_BYTES = 100 * 1024 * 1024
MAX_RELEASE_METADATA_BYTES = 2 * 1024 * 1024
CONNECT_TIMEOUT_SECONDS = 15.0
READ_TIMEOUT_SECONDS = 60.0
TOTAL_DEADLINE_SECONDS = 10 * 60.0
MAX_REDIRECTS = 5
ALLOWED_ASSET_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)


class ReleaseInspectionError(ValueError):
    """A public GitHub Release failed immutable-asset inspection."""


@dataclass(frozen=True, slots=True)
class DownloadedReleaseAsset:
    path: Path
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class InspectedRelease:
    repository: str
    tag: str
    asset_name: str
    download_url: str
    asset_bytes: int
    sha256: str
    manifest_sha256: str
    package: InspectedPackage


def _timeout() -> httpx.Timeout:
    return httpx.Timeout(
        connect=CONNECT_TIMEOUT_SECONDS,
        read=READ_TIMEOUT_SECONDS,
        write=READ_TIMEOUT_SECONDS,
        pool=CONNECT_TIMEOUT_SECONDS,
    )


def _validate_repository(repository: str) -> tuple[str, str]:
    parsed = urlsplit(repository)
    parts = tuple(part for part in parsed.path.split("/") if part)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or repository.endswith("/")
        or len(parts) != 2
        or parts[1].endswith(".git")
    ):
        raise ReleaseInspectionError(
            "repository must be an exact public GitHub HTTPS URL"
        )
    return parts[0], parts[1]


def _validate_asset_url(url: str, *, redirected: bool) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in ALLOWED_ASSET_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or (not redirected and bool(parsed.query))
    ):
        raise ReleaseInspectionError(
            "release asset redirect host or URL is not allowed"
        )
    return url


def _response_chunks(response: httpx.Response) -> Iterator[bytes]:
    try:
        yield from response.iter_bytes()
    except httpx.TimeoutException as exc:
        raise ReleaseInspectionError(
            "release asset download timed out"
        ) from exc
    except httpx.HTTPError as exc:
        raise ReleaseInspectionError(
            "release asset download failed"
        ) from exc


def _download_with_client(
    url: str,
    destination: Path,
    client: httpx.Client,
) -> DownloadedReleaseAsset:
    if destination.exists():
        raise ReleaseInspectionError("download destination must not exist")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(
        f".{destination.name}.part-{uuid.uuid4().hex}"
    )
    current_url = _validate_asset_url(url, redirected=False)
    deadline = time.monotonic() + TOTAL_DEADLINE_SECONDS
    digest = hashlib.sha256()
    received = 0

    try:
        for redirect_count in range(MAX_REDIRECTS + 1):
            if time.monotonic() > deadline:
                raise ReleaseInspectionError(
                    "release asset download timed out"
                )
            try:
                request = client.build_request(
                    "GET",
                    current_url,
                    headers={
                        "Accept": "application/octet-stream",
                        "User-Agent": "Lumina-Workshop-Registry/1",
                    },
                )
                request.headers.pop("Authorization", None)
                response_context = client.send(
                    request,
                    stream=True,
                    follow_redirects=False,
                )
            except httpx.TimeoutException as exc:
                raise ReleaseInspectionError(
                    "release asset download timed out"
                ) from exc
            except httpx.HTTPError as exc:
                raise ReleaseInspectionError(
                    "release asset download failed"
                ) from exc

            with closing(response_context) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    if redirect_count >= MAX_REDIRECTS:
                        raise ReleaseInspectionError(
                            "release asset redirected too many times"
                        )
                    location = response.headers.get("Location")
                    if not location:
                        raise ReleaseInspectionError(
                            "release asset redirect is missing Location"
                        )
                    current_url = _validate_asset_url(
                        urljoin(current_url, location),
                        redirected=True,
                    )
                    continue
                if response.status_code != 200:
                    raise ReleaseInspectionError(
                        "release asset request failed with status "
                        f"{response.status_code}"
                    )
                content_length = response.headers.get("Content-Length")
                if content_length:
                    try:
                        declared = int(content_length)
                    except ValueError as exc:
                        raise ReleaseInspectionError(
                            "release asset has invalid Content-Length"
                        ) from exc
                    if declared < 0 or declared > MAX_RELEASE_ASSET_BYTES:
                        raise ReleaseInspectionError(
                            "release asset exceeds size limit"
                        )

                with temporary.open("xb") as output:
                    for chunk in _response_chunks(response):
                        if time.monotonic() > deadline:
                            raise ReleaseInspectionError(
                                "release asset download timed out"
                            )
                        received += len(chunk)
                        if received > MAX_RELEASE_ASSET_BYTES:
                            raise ReleaseInspectionError(
                                "release asset exceeds size limit"
                            )
                        digest.update(chunk)
                        output.write(chunk)
                os.replace(temporary, destination)
                return DownloadedReleaseAsset(
                    path=destination,
                    size=received,
                    sha256=digest.hexdigest(),
                )
        raise ReleaseInspectionError(
            "release asset redirected too many times"
        )
    except Exception:
        temporary.unlink(missing_ok=True)
        destination.unlink(missing_ok=True)
        raise


def download_release_asset(
    url: str,
    destination: str | Path,
    *,
    client: httpx.Client | None = None,
) -> DownloadedReleaseAsset:
    """Download one public release asset with strict bounds and cleanup."""

    path = Path(destination)
    if client is not None:
        return _download_with_client(url, path, client)
    try:
        with httpx.Client(timeout=_timeout()) as owned_client:
            return _download_with_client(url, path, owned_client)
    except httpx.TimeoutException as exc:
        path.unlink(missing_ok=True)
        raise ReleaseInspectionError(
            "release asset download timed out"
        ) from exc


def _files_equal(first: Path, second: Path) -> bool:
    with first.open("rb") as left, second.open("rb") as right:
        while True:
            left_chunk = left.read(1024 * 1024)
            right_chunk = right.read(1024 * 1024)
            if left_chunk != right_chunk:
                return False
            if not left_chunk:
                return True


def _validate_api_url(url: str) -> str:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "api.github.com"
        or parsed.fragment
    ):
        raise ReleaseInspectionError(
            "metadata redirect must remain inside the HTTPS GitHub API"
        )
    return url


def fetch_github_api_json(
    client: httpx.Client,
    url: str,
) -> object:
    """Read bounded API JSON while following GitHub repository redirects.

    Optional GITHUB_TOKEN authenticates only validated GitHub API requests.

    读取有大小限制的 API JSON 并仅跟随 GitHub 仓库迁移跳转。
    可选 GITHUB_TOKEN 只用于已验证的 GitHub API 请求。
    """

    current_url = _validate_api_url(url)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "Lumina-Workshop-Registry/1",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        for redirect_count in range(MAX_REDIRECTS + 1):
            request = client.build_request(
                "GET",
                current_url,
                headers=headers,
            )
            with closing(
                client.send(request, stream=True, follow_redirects=False)
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    if redirect_count >= MAX_REDIRECTS:
                        raise ReleaseInspectionError(
                            "GitHub API metadata redirected too many times"
                        )
                    location = response.headers.get("Location")
                    if not location:
                        raise ReleaseInspectionError(
                            "GitHub API metadata redirect is missing Location"
                        )
                    current_url = _validate_api_url(
                        urljoin(current_url, location)
                    )
                    continue
                if response.status_code != 200:
                    raise ReleaseInspectionError(
                        "GitHub Release metadata request failed with status "
                        f"{response.status_code}"
                    )
                chunks: list[bytes] = []
                received = 0
                for chunk in response.iter_bytes():
                    received += len(chunk)
                    if received > MAX_RELEASE_METADATA_BYTES:
                        raise ReleaseInspectionError(
                            "GitHub Release metadata exceeds size limit"
                        )
                    chunks.append(chunk)
                break
    except httpx.TimeoutException as exc:
        raise ReleaseInspectionError(
            "GitHub Release metadata request timed out"
        ) from exc
    except httpx.HTTPError as exc:
        raise ReleaseInspectionError(
            "GitHub Release metadata request failed"
        ) from exc
    try:
        return json.loads(b"".join(chunks))
    except ValueError as exc:
        raise ReleaseInspectionError(
            "GitHub Release metadata is not valid JSON"
        ) from exc


def _api_object(client: httpx.Client, url: str) -> dict:
    value = fetch_github_api_json(client, url)
    if not isinstance(value, dict):
        raise ReleaseInspectionError(
            "GitHub Release metadata root must be an object"
        )
    return value


def _canonical_repository_url(
    client: httpx.Client,
    repository: str,
) -> str:
    owner, name = _validate_repository(repository)
    metadata = _api_object(
        client, f"https://api.github.com/repos/{owner}/{name}"
    )
    repository_id = metadata.get("id")
    full_name = metadata.get("full_name")
    canonical_url = metadata.get("html_url")
    if (
        not isinstance(repository_id, int)
        or isinstance(repository_id, bool)
        or repository_id <= 0
        or not isinstance(full_name, str)
        or not isinstance(canonical_url, str)
        or canonical_url != f"https://github.com/{full_name}"
    ):
        raise ReleaseInspectionError(
            "release asset URL does not match release identity"
        )
    _validate_repository(canonical_url)
    return canonical_url


def inspect_release(
    *,
    repository: str,
    tag: str,
    expected_module_id: str,
    expected_permission_names: tuple[str, ...] | None = None,
    client: httpx.Client | None = None,
) -> InspectedRelease:
    """Download twice and statically inspect one exact public release."""

    owner, repository_name = _validate_repository(repository)
    if not tag.startswith("v"):
        raise ReleaseInspectionError("release tag must equal v<version>")
    try:
        version = validate_semver(tag[1:])
    except ValueError as exc:
        raise ReleaseInspectionError(
            "release tag must equal v<version>"
        ) from exc
    expected_asset_name = (
        f"{expected_module_id}-{version}.lumina-workshop"
    )
    download_url = (
        f"{repository}/releases/download/{tag}/{expected_asset_name}"
    )

    def perform(active_client: httpx.Client) -> InspectedRelease:
        metadata = _api_object(
            active_client,
            f"https://api.github.com/repos/{owner}/{repository_name}"
            f"/releases/tags/{tag}",
        )
        if metadata.get("tag_name") != tag:
            raise ReleaseInspectionError(
                "GitHub Release tag does not match requested tag"
            )
        if metadata.get("draft") is not False:
            raise ReleaseInspectionError("draft releases are not allowed")
        if metadata.get("prerelease") is not False:
            raise ReleaseInspectionError(
                "prerelease releases are not allowed"
            )
        assets = metadata.get("assets")
        if not isinstance(assets, list):
            raise ReleaseInspectionError(
                "GitHub Release assets must be an array"
            )
        matches = [
            asset
            for asset in assets
            if isinstance(asset, dict)
            and asset.get("name") == expected_asset_name
        ]
        if len(matches) != 1:
            raise ReleaseInspectionError(
                "release must contain exactly one expected module asset"
            )
        if matches[0].get("browser_download_url") != download_url:
            canonical_repository = _canonical_repository_url(
                active_client, repository
            )
            canonical_asset = (
                f"{canonical_repository}/releases/download/"
                f"{tag}/{expected_asset_name}"
            )
            if matches[0].get("browser_download_url") != canonical_asset:
                raise ReleaseInspectionError(
                    "release asset URL does not match release identity"
                )

        with tempfile.TemporaryDirectory(
            prefix="lumina-registry-release-"
        ) as temporary_directory:
            directory = Path(temporary_directory)
            first = download_release_asset(
                download_url,
                directory / f"first-{expected_asset_name}",
                client=active_client,
            )
            second = download_release_asset(
                download_url,
                directory / f"second-{expected_asset_name}",
                client=active_client,
            )
            if (
                first.size != second.size
                or first.sha256 != second.sha256
                or not _files_equal(first.path, second.path)
            ):
                raise ReleaseInspectionError(
                    "release asset bytes are not stable across two fetches"
                )
            inspection_path = directory / expected_asset_name
            os.replace(first.path, inspection_path)
            try:
                package = inspect_package(inspection_path)
            except PackageInspectionError as exc:
                raise ReleaseInspectionError(
                    f"release package failed static inspection: {exc}"
                ) from exc
            if package.manifest.id != expected_module_id:
                raise ReleaseInspectionError(
                    "release package module ID does not match"
                )
            if package.manifest.version != version:
                raise ReleaseInspectionError(
                    "release package version does not match tag"
                )
            permission_names = tuple(
                permission.name
                for permission in package.manifest.permissions
            )
            if (
                expected_permission_names is not None
                and permission_names != expected_permission_names
            ):
                raise ReleaseInspectionError(
                    "release package permissions do not match review"
                )
            return InspectedRelease(
                repository=repository,
                tag=tag,
                asset_name=expected_asset_name,
                download_url=download_url,
                asset_bytes=first.size,
                sha256=first.sha256,
                manifest_sha256=package.manifest_sha256,
                package=package,
            )

    if client is not None:
        return perform(client)
    with httpx.Client(timeout=_timeout()) as owned_client:
        return perform(owned_client)


def parse_repo_owner_name(repository: str) -> tuple[str, str]:
    """Return (owner, repo) for a validated GitHub repository URL."""

    return _validate_repository(repository)


def list_repo_releases(
    repository: str,
    *,
    client: httpx.Client | None = None,
    max_pages: int = 10,
) -> list[dict]:
    """Fetch public GitHub releases for a repository (paginated)."""

    owner, repo = _validate_repository(repository)

    def perform(active_client: httpx.Client) -> list[dict]:
        releases: list[dict] = []
        for page in range(1, max_pages + 1):
            url = (
                f"https://api.github.com/repos/{owner}/{repo}/releases"
                f"?per_page=100&page={page}"
            )
            payload = fetch_github_api_json(active_client, url)
            if not isinstance(payload, list):
                raise ReleaseInspectionError(
                    "GitHub Releases list must be an array"
                )
            page_items = [item for item in payload if isinstance(item, dict)]
            releases.extend(page_items)
            if len(payload) < 100:
                break
        return releases

    if client is not None:
        return perform(client)
    with httpx.Client(timeout=_timeout()) as owned_client:
        return perform(owned_client)


def download_and_inspect_release_asset(
    url: str,
    *,
    expected_module_id: str,
    expected_version: str,
    client: httpx.Client | None = None,
) -> tuple[DownloadedReleaseAsset, InspectedPackage]:
    """Download one release asset once and inspect its package."""

    expected_name = f"{expected_module_id}-{expected_version}.lumina-workshop"

    def perform(
        active_client: httpx.Client,
    ) -> tuple[DownloadedReleaseAsset, InspectedPackage]:
        with tempfile.TemporaryDirectory(
            prefix="lumina-registry-asset-"
        ) as temporary_directory:
            destination = Path(temporary_directory) / expected_name
            downloaded = download_release_asset(
                url, destination, client=active_client
            )
            try:
                package = inspect_package(downloaded.path)
            except PackageInspectionError as exc:
                raise ReleaseInspectionError(
                    f"release package failed inspection: {exc}"
                ) from exc
            if package.manifest.id != expected_module_id:
                raise ReleaseInspectionError(
                    "release package module ID does not match"
                )
            if package.manifest.version != expected_version:
                raise ReleaseInspectionError(
                    "release package version does not match tag"
                )
            return downloaded, package

    if client is not None:
        return perform(client)
    with httpx.Client(timeout=_timeout()) as owned_client:
        return perform(owned_client)


def fetch_icon_bytes(
    url: str,
    *,
    client: httpx.Client | None = None,
) -> bytes | None:
    """Fetch a cached PNG icon over HTTPS; return None on any error."""

    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None

    def perform(active_client: httpx.Client) -> bytes | None:
        try:
            response = active_client.get(
                url,
                headers={"User-Agent": "Lumina-Workshop-Registry/1"},
                follow_redirects=True,
            )
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        data = response.content
        if (
            len(data) == 0
            or len(data) > MAX_ICON_BYTES
            or not data.startswith(b"\x89PNG\r\n\x1a\n")
        ):
            return None
        return data

    if client is not None:
        return perform(client)
    with httpx.Client(timeout=_timeout()) as owned_client:
        return perform(owned_client)
