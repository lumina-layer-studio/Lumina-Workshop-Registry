from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
ALLOWED_ACTIONS = {
    (
        "actions/checkout@"
        "11d5960a326750d5838078e36cf38b85af677262"
    ),
    (
        "actions/setup-python@"
        "a26af69be951a213d495a4c3e4e4022e16d87065"
    ),
    (
        "actions/configure-pages@"
        "983d7736d9b0ae728b81ab479565c72886d7745b"
    ),
    (
        "actions/upload-pages-artifact@"
        "7b1f4a764d45c48632c6b24a0339c27f5614fb0b"
    ),
    (
        "actions/deploy-pages@"
        "d6db90164ac5ed86f2b6aed7e0febac5b3c0c03e"
    ),
}


def workflow(name: str) -> tuple[str, dict]:
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    parsed = yaml.safe_load(text.replace("\non:", "\n'on':", 1))
    return text, parsed


def used_actions(value: object) -> set[str]:
    output: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "uses" and isinstance(item, str):
                output.add(item)
            output.update(used_actions(item))
    elif isinstance(value, list):
        for item in value:
            output.update(used_actions(item))
    return output


def test_scan_releases_workflow_is_removed() -> None:
    assert not (WORKFLOWS / "scan-releases.yml").exists()


@pytest.mark.parametrize(
    "filename",
    [
        "pull-request.yml",
        "publish-pages.yml",
    ],
)
def test_every_third_party_action_is_exactly_allowlisted(
    filename: str,
) -> None:
    _text, parsed = workflow(filename)
    assert used_actions(parsed) <= ALLOWED_ACTIONS
    assert all(
        re.fullmatch(r"[^@]+@[0-9a-f]{40}", action)
        for action in used_actions(parsed)
    )


def test_pull_request_validation_is_read_only_and_complete() -> None:
    text, parsed = workflow("pull-request.yml")
    assert parsed["on"] == {"pull_request": None}
    assert parsed["permissions"] == {"contents": "read"}
    assert "REGISTRY_ED25519_PRIVATE_KEY" not in text
    assert "pip install --require-hashes -r requirements.lock" in text
    assert "ruff check src scripts tests" in text
    assert "pytest tests -v" in text
    assert "scripts/validate_sources.py" in text
    assert "scripts/build_registry.py" in text
    assert "--offline" in text


def test_publish_runs_on_main_schedule_and_dispatch() -> None:
    text, parsed = workflow("publish-pages.yml")
    assert parsed["on"] == {
        "push": {"branches": ["main"]},
        "schedule": [{"cron": "17 * * * *"}],
        "workflow_dispatch": None,
    }
    job = parsed["jobs"]["publish"]
    assert job["environment"]["name"] == "registry-production"
    assert job["permissions"] == {
        "contents": "read",
        "pages": "write",
        "id-token": "write",
    }
    assert text.count("REGISTRY_ED25519_PRIVATE_KEY") == 2
    assert "scripts/sign_registry.py" in text
    assert text.count("scripts/verify_registry.py") >= 2
    assert "pages/registry.json" in text
    assert "pages/registry-v1.json" in text
    assert "pages/registry-v1.sig" in text
    assert "pages/reviews-v1.json" in text
    assert "pages/reviews-v1.sig" in text
    assert text.count("scripts/sign_registry.py") == 2
    assert "pages/index.html" in text
    assert "actions/upload-pages-artifact@" in text
    assert "actions/deploy-pages@" in text


def test_live_release_build_receives_github_token() -> None:
    _text, parsed = workflow("publish-pages.yml")
    job = parsed["jobs"]["publish"]
    for step in job["steps"]:
        command = step.get("run", "")
        if "scripts/build_registry.py" in command:
            assert step.get("env", {}).get("GITHUB_TOKEN") == "${{ github.token }}"
