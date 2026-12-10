from __future__ import annotations

import importlib.metadata
import io
import json
import subprocess
import tomllib
import urllib.error
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.upgrade import (
    GITHUB_GIT_URL,
    UpgradeError,
    _fetch_json,
    detect_editable_install,
    perform_upgrade,
    resolve_upgrade_target,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_release_please_configuration_is_valid_and_in_sync() -> None:
    root = _repo_root()
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]

    manifest = json.loads((root / ".release-please-manifest.json").read_text(encoding="utf-8"))
    assert manifest["."] == version

    config = json.loads((root / "release-please-config.json").read_text(encoding="utf-8"))
    pkg = config["packages"]["."]
    assert pkg["release-type"] == "python"
    assert pkg["package-name"] == "dpf"
    extra_paths = {item["path"]: item for item in pkg["extra-files"]}
    assert "src/dpf/__init__.py" in extra_paths
    assert "uv.lock" in extra_paths
    assert extra_paths["uv.lock"]["type"] == "toml"

    init_text = (root / "src" / "dpf" / "__init__.py").read_text(encoding="utf-8")
    assert f'__version__ = "{version}"  # x-release-please-version' in init_text

    workflow = yaml.safe_load(
        (root / ".github" / "workflows" / "release-please.yml").read_text(encoding="utf-8")
    )
    assert "release-please" in workflow["jobs"]
    assert "publish-github-release" in workflow["jobs"]


def test_fetch_json_parses_response(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeResp(io.BytesIO):
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    monkeypatch.setattr(
        "dpf.upgrade.urllib.request.urlopen",
        lambda req, timeout=10.0: _FakeResp(b'{"tag_name": "v0.2.0"}'),
    )
    assert _fetch_json("https://example.test/releases/latest") == {"tag_name": "v0.2.0"}


def test_resolve_upgrade_target_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="Cannot combine"):
        resolve_upgrade_target(version="v0.2.0", edge=True)

    edge_target = resolve_upgrade_target(edge=True)
    assert edge_target.ref == "main"
    assert edge_target.package_spec == GITHUB_GIT_URL

    semver_target = resolve_upgrade_target(version="0.2.0")
    assert semver_target.ref == "v0.2.0"
    assert semver_target.version_label == "0.2.0"
    assert semver_target.package_spec == f"{GITHUB_GIT_URL}@v0.2.0"

    raw_ref_target = resolve_upgrade_target(version="v0.3.0")
    assert raw_ref_target.ref == "v0.3.0"
    assert raw_ref_target.version_label == "0.3.0"

    with pytest.raises(ValueError, match="must not be empty"):
        resolve_upgrade_target(version="   ")

    monkeypatch.setattr(
        "dpf.upgrade._fetch_json",
        lambda url, timeout_s=10.0: {"tag_name": "v0.4.0"},
    )
    rel_target = resolve_upgrade_target()
    assert rel_target.source == "release"
    assert rel_target.ref == "v0.4.0"
    assert rel_target.version_label == "0.4.0"


def test_resolve_upgrade_target_fallbacks_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_404_then_tag(url: str, timeout_s: float = 10.0) -> object:
        if "releases/latest" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        return [{"name": "v0.1.5"}]

    monkeypatch.setattr("dpf.upgrade._fetch_json", _raise_404_then_tag)
    tag_target = resolve_upgrade_target()
    assert tag_target.source == "tag"
    assert tag_target.ref == "v0.1.5"

    def _raise_404_then_empty(url: str, timeout_s: float = 10.0) -> object:
        if "releases/latest" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        return []

    monkeypatch.setattr("dpf.upgrade._fetch_json", _raise_404_then_empty)
    fallback_target = resolve_upgrade_target()
    assert fallback_target.source == "main-fallback"
    assert fallback_target.ref == "main"

    def _raise_500(url: str, timeout_s: float = 10.0) -> object:
        raise urllib.error.HTTPError(url, 500, "Server Error", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr("dpf.upgrade._fetch_json", _raise_500)
    with pytest.raises(UpgradeError, match="500"):
        resolve_upgrade_target()

    def _raise_url_err(url: str, timeout_s: float = 10.0) -> object:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr("dpf.upgrade._fetch_json", _raise_url_err)
    with pytest.raises(UpgradeError, match="Failed to query latest GitHub release"):
        resolve_upgrade_target()

    def _raise_404_then_tag_err(url: str, timeout_s: float = 10.0) -> object:
        if "releases/latest" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        raise urllib.error.URLError("tags failed")

    monkeypatch.setattr("dpf.upgrade._fetch_json", _raise_404_then_tag_err)
    with pytest.raises(UpgradeError, match="Failed to query GitHub tags"):
        resolve_upgrade_target()


def test_detect_editable_install(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeDist:
        def __init__(self, payload: str | None) -> None:
            self._payload = payload

        def read_text(self, name: str) -> str | None:
            return self._payload

    monkeypatch.setattr(
        "dpf.upgrade.importlib.metadata.distribution",
        lambda name: _FakeDist(json.dumps({"url": "file:///repo", "dir_info": {"editable": True}})),
    )
    assert detect_editable_install() == "file:///repo"

    monkeypatch.setattr(
        "dpf.upgrade.importlib.metadata.distribution",
        lambda name: _FakeDist(
            json.dumps({"url": "file:///repo", "dir_info": {"editable": False}})
        ),
    )
    assert detect_editable_install() is None

    monkeypatch.setattr(
        "dpf.upgrade.importlib.metadata.distribution",
        lambda name: _FakeDist("{bad-json"),
    )
    assert detect_editable_install() is None

    monkeypatch.setattr(
        "dpf.upgrade.importlib.metadata.distribution",
        lambda name: _FakeDist(None),
    )
    assert detect_editable_install() is None

    def _not_found(name: str) -> object:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr("dpf.upgrade.importlib.metadata.distribution", _not_found)
    assert detect_editable_install() is None


def test_perform_upgrade_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "dpf.upgrade._fetch_json",
        lambda url, timeout_s=10.0: {"tag_name": "v0.2.0"},
    )

    check_res = perform_upgrade(current_version="0.1.0", check_only=True)
    assert check_res.upgraded is False
    assert check_res.already_up_to_date is False
    assert check_res.target.ref == "v0.2.0"

    up_to_date = perform_upgrade(current_version="0.2.0")
    assert up_to_date.upgraded is False
    assert up_to_date.already_up_to_date is True

    dry_res = perform_upgrade(current_version="0.1.0", dry_run=True)
    assert dry_res.upgraded is False
    assert dry_res.command == [
        "uv",
        "tool",
        "install",
        "--force",
        "--upgrade",
        f"{GITHUB_GIT_URL}@v0.2.0",
    ]

    monkeypatch.setattr("dpf.upgrade.detect_editable_install", lambda: "file:///local/dpf")
    with pytest.raises(UpgradeError, match="editable local checkout"):
        perform_upgrade(current_version="0.1.0")

    monkeypatch.setattr("dpf.upgrade.detect_editable_install", lambda: None)
    monkeypatch.setattr("dpf.upgrade.shutil.which", lambda name: None)
    with pytest.raises(UpgradeError, match="executable not found"):
        perform_upgrade(current_version="0.1.0")

    monkeypatch.setattr("dpf.upgrade.shutil.which", lambda name: "/usr/local/bin/uv")
    monkeypatch.setattr(
        "dpf.upgrade.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom"),
    )
    with pytest.raises(UpgradeError, match="boom"):
        perform_upgrade(current_version="0.1.0")

    monkeypatch.setattr(
        "dpf.upgrade.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0, stdout="Installed 1 executable", stderr=""
        ),
    )
    ok_res = perform_upgrade(current_version="0.1.0")
    assert ok_res.upgraded is True
    assert "Installed 1 executable" in ok_res.output


def test_cli_upgrade_outputs_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    monkeypatch.setattr(
        "dpf.upgrade._fetch_json",
        lambda url, timeout_s=10.0: {"tag_name": "v9.9.9"},
    )
    monkeypatch.setattr("dpf.upgrade.detect_editable_install", lambda: None)
    monkeypatch.setattr("dpf.upgrade.shutil.which", lambda name: "/usr/local/bin/uv")
    monkeypatch.setattr(
        "dpf.upgrade.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr=""),
    )

    dry = runner.invoke(main, ["upgrade", "--dry-run"])
    assert dry.exit_code == 0
    assert "dry-run" in dry.output
    assert "v9.9.9" in dry.output

    check_res = runner.invoke(main, ["upgrade", "--check"])
    assert check_res.exit_code == 0
    assert "Update available:" in check_res.output

    json_res = runner.invoke(main, ["upgrade", "--json"])
    assert json_res.exit_code == 0
    payload = json.loads(json_res.output)
    assert payload["status"] == "upgraded"
    assert payload["target_ref"] == "v9.9.9"

    txt_res = runner.invoke(main, ["upgrade", "--output", "txt"])
    assert txt_res.exit_code == 0
    assert txt_res.output.startswith("upgraded\t")

    up = runner.invoke(main, ["upgrade"])
    assert up.exit_code == 0
    assert "Upgraded dpf" in up.output

    # Up to date case
    monkeypatch.setattr(
        "dpf.cli.perform_upgrade",
        lambda **kw: perform_upgrade(current_version="9.9.9", **kw),
    )
    same = runner.invoke(main, ["upgrade"])
    assert same.exit_code == 0
    assert "already up to date" in same.output

    # Error handling across output formats
    bad_flags = runner.invoke(main, ["upgrade", "--edge", "--version", "0.2.0"])
    assert bad_flags.exit_code != 0

    def _raise_upgrade_err(**kw: object) -> object:
        raise UpgradeError("network down", hint="try --edge")

    monkeypatch.setattr("dpf.cli.perform_upgrade", _raise_upgrade_err)
    err_table = runner.invoke(main, ["upgrade"])
    assert err_table.exit_code == 1
    assert "Upgrade failed" in err_table.output

    err_json = runner.invoke(main, ["upgrade", "--json"])
    assert err_json.exit_code == 1
    assert json.loads(err_json.output)["error"] == "network down"

    err_txt = runner.invoke(main, ["upgrade", "--output", "txt"])
    assert err_txt.exit_code == 1
    assert err_txt.output.startswith("ERROR\tnetwork down")
