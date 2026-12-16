from __future__ import annotations

import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf import __version__
from dpf.cli import main
from dpf.models import PlatformDefaults


@pytest.mark.parametrize(
    ("raw_version", "expected"),
    [
        (f">={__version__}", f"dpf>={__version__}"),
        ("==0.1.0", "dpf==0.1.0"),
        ("0.1.0", "dpf==0.1.0"),
        ("dpf>=0.2.0,<0.3.0", "dpf>=0.2.0,<0.3.0"),
        ("dpf @ git+https://github.com/tjirab/dpf.git", "dpf @ git+https://github.com/tjirab/dpf.git"),
        ("git+https://github.com/tjirab/dpf.git", "dpf @ git+https://github.com/tjirab/dpf.git"),
        ("file:///tmp/dpf", "dpf @ file:///tmp/dpf"),
        (None, None),
        ("   ", None),
    ],
)
def test_platform_defaults_dpf_dependency_normalization(
    raw_version: str | None, expected: str | None
) -> None:
    defaults = PlatformDefaults(dpf_version=raw_version)
    assert defaults.dpf_dependency == expected


def test_platform_defaults_dpf_dependency_local_path_and_validation(tmp_path: Path) -> None:
    local_dir = tmp_path / "dpf-src"
    defaults = PlatformDefaults(dpf_version=str(local_dir))
    assert defaults.dpf_dependency == f"dpf @ {local_dir.resolve().as_uri()}"

    with pytest.raises(ValueError, match="single-line dependency specifier"):
        PlatformDefaults(dpf_version='dpf>=0.1.0"\n')


def test_synthesized_pyproject_and_ci_workflow_respect_dpf_version_config(tmp_path: Path) -> None:
    runner = CliRunner()
    default_repo = tmp_path / "default-monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(default_repo)]).exit_code == 0

    # Default omits dpf from [dependency-groups].dev (so uv sync does not require PyPI dpf)
    # and adds uv tool install fallback in CI
    default_toml = tomllib.loads((default_repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert not any(dep.startswith("dpf") for dep in default_toml["dependency-groups"]["dev"])
    default_plat = yaml.safe_load((default_repo / "platform.yaml").read_text(encoding="utf-8"))
    assert default_plat["defaults"]["dpfVersion"] is None

    default_workflow = yaml.safe_load(
        (default_repo / ".github" / "workflows" / "dpf-check.yml").read_text(encoding="utf-8")
    )
    default_check_runs = [s.get("run", "") for s in default_workflow["jobs"]["check"]["steps"]]
    default_affected_runs = [
        s.get("run", "") for s in default_workflow["jobs"]["test-affected"]["steps"]
    ]
    assert any("uv tool install dpf" in cmd for cmd in default_check_runs)
    assert any("uv tool install dpf" in cmd for cmd in default_affected_runs)
    assert runner.invoke(main, ["check", "--path", str(default_repo)]).exit_code == 0

    # Passing --dpf-version includes dpf in [dependency-groups].dev and omits uv tool install
    repo = tmp_path / "monorepo"
    assert (
        runner.invoke(
            main, ["init", "acme", "--dpf-version", f">={__version__}", "--path", str(repo)]
        ).exit_code
        == 0
    )

    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    dev_deps = pyproject["dependency-groups"]["dev"]
    assert f"dpf>={__version__}" in dev_deps

    workflow_text = (repo / ".github" / "workflows" / "dpf-check.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    assert "check" in workflow["jobs"]
    assert "test-affected" in workflow["jobs"]
    assert "uv tool install" not in workflow_text

    # Pinning dpfVersion in platform.yaml updates pyproject.toml via dpf sync
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["defaults"]["dpfVersion"] = "0.1.0"
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    pinned_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert "dpf==0.1.0" in pinned_toml["dependency-groups"]["dev"]
    assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0

    # Disabling dpfVersion (null) omits dpf from dev group and adds uv tool install in CI
    plat["defaults"]["dpfVersion"] = None
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    no_dpf_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert not any(dep.startswith("dpf") for dep in no_dpf_toml["dependency-groups"]["dev"])

    fallback_workflow_text = (repo / ".github" / "workflows" / "dpf-check.yml").read_text(
        encoding="utf-8"
    )
    fallback_workflow = yaml.safe_load(fallback_workflow_text)
    check_runs = [s.get("run", "") for s in fallback_workflow["jobs"]["check"]["steps"]]
    affected_runs = [
        s.get("run", "") for s in fallback_workflow["jobs"]["test-affected"]["steps"]
    ]
    assert any("uv tool install dpf" in cmd for cmd in check_runs)
    assert any("uv tool install dpf" in cmd for cmd in affected_runs)
    assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0


def test_ci_workflow_dpf_check_and_affected_in_fresh_synthesized_workspace(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "fresh-monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    # Point synthesized workspace's dev dependency at the local dpf repository for offline uv sync
    dpf_repo_uri = Path(__file__).resolve().parents[1].as_uri()
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["defaults"]["dpfVersion"] = dpf_repo_uri
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0

    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert f"dpf @ {dpf_repo_uri}" in pyproject["dependency-groups"]["dev"]

    # Initialize git repository with origin/main baseline so `dpf affected` exercises real git diff
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "ci@acme.com"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: initial platform"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    # Install workspace dependencies (including dpf) and run CI workflow commands via `uv run`
    clean_env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    sync_proc = subprocess.run(
        ["uv", "sync", "--offline"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    if sync_proc.returncode != 0:
        sync_proc = subprocess.run(
            ["uv", "sync"],
            cwd=repo,
            env=clean_env,
            capture_output=True,
            text=True,
        )
    assert sync_proc.returncode == 0, sync_proc.stderr

    check_proc = subprocess.run(
        ["uv", "run", "--frozen", "--offline", "dpf", "check"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert check_proc.returncode == 0, check_proc.stdout + check_proc.stderr
    assert "Check passed" in check_proc.stdout

    affected_empty = subprocess.run(
        ["uv", "run", "--frozen", "--offline", "dpf", "affected", "--json"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert affected_empty.returncode == 0, affected_empty.stderr
    assert json.loads(affected_empty.stdout) == {"ok": True, "products": []}

    # Add a data product inside the fresh workspace and verify check + affected on git diff
    add_proc = subprocess.run(
        [
            "uv",
            "run",
            "--no-sync",
            "dpf",
            "product",
            "add",
            "billing/invoices",
            "--owner",
            "@acme/billing",
        ],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert add_proc.returncode == 0, add_proc.stdout + add_proc.stderr

    check_with_product = subprocess.run(
        ["uv", "run", "--no-sync", "dpf", "check"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert check_with_product.returncode == 0, check_with_product.stdout + check_with_product.stderr

    subprocess.run(
        ["git", "add", "products/billing/invoices"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "feat: add billing/invoices"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    affected_product = subprocess.run(
        ["uv", "run", "--no-sync", "dpf", "affected", "--json"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert affected_product.returncode == 0, affected_product.stderr
    assert json.loads(affected_product.stdout) == {"ok": True, "products": ["billing/invoices"]}


def test_workspace_provider_toggles_and_custom_products_dir(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "custom-monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["defaults"]["productsDir"] = "data_products"
    plat["policies"]["enforceManagedCheckInCI"] = False
    plat["policies"]["fitnessFunctions"] = {"enabled": True, "failUnder": 80}
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    # dpf product add uses configured productsDir
    assert (
        runner.invoke(
            main,
            ["product", "add", "billing/invoices", "--owner", "@acme/billing", "--path", str(repo)],
        ).exit_code
        == 0
    )
    assert (repo / "data_products" / "billing" / "invoices" / "data-product.yaml").is_file()

    root_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert root_toml["project"]["dependencies"] == []
    assert "workspace" not in root_toml.get("tool", {}).get("uv", {})
    assert (repo / "data_products" / "billing" / "invoices" / "pyproject.toml").is_file()

    wf_text = (repo / ".github" / "workflows" / "dpf-check.yml").read_text(encoding="utf-8")
    assert "uv run dpf check" not in wf_text
    assert "data_products/${{ matrix.product }}/transform" in wf_text

    # Disabling horizontal providers omits root pyproject.toml, .gitignore, and workflows
    plat["policies"]["manageRootPyproject"] = False
    plat["policies"]["manageGitignore"] = False
    plat["policies"]["generateCiWorkflow"] = False
    plat["policies"]["generateProductWorkflows"] = False
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    assert runner.invoke(main, ["sync", "--prune", "--path", str(repo)]).exit_code == 0
    assert not (repo / "pyproject.toml").exists()
    assert not (repo / ".gitignore").exists()
    assert not (repo / ".github" / "workflows" / "dpf-check.yml").exists()
    assert not (repo / ".github" / "workflows" / "product-billing-invoices.yml").exists()
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0
