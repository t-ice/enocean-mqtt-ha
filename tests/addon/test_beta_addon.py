"""The "(Beta)" add-on and the release guard (tools/check-release.sh, tools/sync-beta-addon.sh)."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
STABLE = yaml.safe_load((ROOT / "addon/config.yaml").read_text())
BETA = yaml.safe_load((ROOT / "addon-beta/config.yaml").read_text())
OWN_KEYS = {"name", "description", "slug", "version", "stage", "boot", "options", "schema"}


def test_beta_is_a_separate_experimental_addon():
    assert BETA["slug"] == "enocean_mqtt_ha_beta" != STABLE["slug"]
    assert BETA["name"].endswith("(Beta)")
    assert BETA["stage"] == "experimental"
    assert BETA["boot"] == "manual"  # must not start next to the stable add-on after a reboot
    assert re.fullmatch(r"\d+\.\d+\.\d+-beta\.\d+", BETA["version"])


def test_stable_addon_never_carries_a_beta_version():
    assert re.fullmatch(r"\d+\.\d+\.\d+", STABLE["version"])


def test_beta_differs_from_stable_only_where_intended():
    assert {k: v for k, v in BETA.items() if k not in OWN_KEYS} == {
        k: v for k, v in STABLE.items() if k not in OWN_KEYS
    }
    # On master the beta may already know options the stable add-on does not have yet.
    assert STABLE["schema"].items() <= BETA["schema"].items()
    assert STABLE["options"].items() <= BETA["options"].items()


def test_beta_apparmor_profile_is_named_after_its_slug():
    profile = (ROOT / "addon-beta/apparmor.txt").read_text()
    assert f"profile {BETA['slug']} flags=" in profile
    assert f"peer={BETA['slug']}," in profile


def test_beta_changelog_covers_the_current_version():
    assert f"## {BETA['version']} " in (ROOT / "addon-beta/CHANGELOG.md").read_text()


@pytest.fixture
def repo(tmp_path):
    """A copy of the add-on folders and tools with stable 1.1.1 and beta 1.2.0-beta.3."""
    for folder in ("addon", "addon-beta", "tools"):
        shutil.copytree(ROOT / folder, tmp_path / folder)
    config = tmp_path / "addon/config.yaml"
    config.write_text(re.sub(r"(?m)^version: .*", 'version: "1.1.1"', config.read_text()))
    assert _run(tmp_path, "sync-beta-addon.sh", "1.2.0-beta.3").returncode == 0
    return tmp_path


def _run(repo, script, *args):
    return subprocess.run(
        ["bash", str(repo / "tools" / script), *args], capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize(
    ("tag", "prerelease", "output"),
    [
        ("v1.1.1", "false", "version=1.1.1\nlatest=true\n"),
        ("v1.2.0-beta.3", "true", "version=1.2.0-beta.3\nlatest=false\n"),
    ],
)
def test_release_guard_accepts(repo, tag, prerelease, output):
    result = _run(repo, "check-release.sh", tag, prerelease)
    assert (result.returncode, result.stdout) == (0, output)


@pytest.mark.parametrize(
    ("tag", "prerelease"),
    [
        ("v1.2.0-beta.3", "false"),  # would become "Latest" on GitHub
        ("v1.1.1", "true"),
        ("v1.2.0-beta.4", "true"),
        ("v1.2.0", "false"),
        ("v1.2.0-rc.1", "true"),
    ],
)
def test_release_guard_rejects(repo, tag, prerelease):
    result = _run(repo, "check-release.sh", tag, prerelease)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "::error::" in result.stderr


@pytest.mark.parametrize("version", ["", "1.2.0", "1.2.0-beta.0", "v1.2.0-beta.1"])
def test_sync_rejects_anything_but_a_beta_version(repo, version):
    assert _run(repo, "sync-beta-addon.sh", version).returncode == 2


def test_sync_carries_new_options_over_and_keeps_handwritten_files(repo):
    config = repo / "addon/config.yaml"
    config.write_text(config.read_text().replace("\nschema:\n", '\nschema:\n  new_opt: "bool?"\n'))
    docs = (repo / "addon-beta/DOCS.md").read_text()
    assert _run(repo, "sync-beta-addon.sh", "1.2.0-beta.4").returncode == 0
    beta = yaml.safe_load((repo / "addon-beta/config.yaml").read_text())
    assert beta["version"] == "1.2.0-beta.4"
    assert beta["schema"]["new_opt"] == "bool?"
    assert (repo / "addon-beta/DOCS.md").read_text() == docs
