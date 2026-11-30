"""Static checks on the GitHub workflows. The Shorewood-Analytics org runs only
GitHub-created and organization-owned actions, so a third-party action such as
astral-sh/setup-uv fails every run at startup. uv comes from the local
composite action instead, which pins and verifies an exact version."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
UV_ACTION = ROOT / ".github" / "actions" / "uv" / "action.yml"
LOCAL_UV = "./.github/actions/uv"
UV_WORKFLOWS = ["ci.yml", "auto-release.yml", "release.yml"]
# GitHub-created actions, plus actions in this repository.
ALLOWED_OWNERS = ("actions/", "github/", "./")

USES = re.compile(r"^\s*(?:-\s+)?uses:\s*['\"]?([^\s'\"#]+)", re.MULTILINE)


def _uses(path: Path) -> list[str]:
    return USES.findall(path.read_text())


def _all_workflows() -> list[Path]:
    return sorted(WORKFLOWS.glob("*.y*ml"))


def test_workflows_exist():
    names = {p.name for p in _all_workflows()}
    assert set(UV_WORKFLOWS) <= names


@pytest.mark.parametrize("path", _all_workflows(), ids=lambda p: p.name)
def test_only_allowed_actions(path):
    bad = [u for u in _uses(path) if not u.startswith(ALLOWED_OWNERS)]
    assert not bad, f"{path.name} uses actions the org blocks: {bad}"


@pytest.mark.parametrize("path", _all_workflows(), ids=lambda p: p.name)
def test_no_setup_uv(path):
    assert "astral-sh/setup-uv" not in path.read_text()


@pytest.mark.parametrize("name", UV_WORKFLOWS)
def test_uv_comes_from_local_action_after_checkout(name):
    uses = _uses(WORKFLOWS / name)
    assert LOCAL_UV in uses, f"{name} must install uv with {LOCAL_UV}"
    # A local action only exists once the repository is checked out.
    first_checkout = next(i for i, u in enumerate(uses) if u.startswith("actions/checkout@"))
    assert uses.index(LOCAL_UV) > first_checkout


def test_uv_action_pins_and_verifies_exact_version():
    text = UV_ACTION.read_text()
    assert re.search(r"^\s*using:\s*composite\s*$", text, re.MULTILINE)
    assert not _uses(UV_ACTION), "the uv action must not call other actions"
    default = re.search(r"^\s*default:\s*['\"]?([^'\"\s]+)", text, re.MULTILINE)
    assert default and re.fullmatch(r"\d+\.\d+\.\d+", default.group(1)), "pin an exact X.Y.Z"
    assert 'pipx install --force "uv==$UV_VERSION"' in text
    assert "set -euo pipefail" in text
    # The version check must run before uv is put on PATH for later steps.
    check = text.index('!= "$UV_VERSION"')
    assert check < text.index("exit 1") < text.index("GITHUB_PATH")
