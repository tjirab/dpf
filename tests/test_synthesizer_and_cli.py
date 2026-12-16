from __future__ import annotations

import ast
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from click.testing import CliRunner

from dpf.cli import main

if TYPE_CHECKING:
    from conftest import DpfCli


def test_cli_init_add_sync_check_idempotency_and_drift(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"

    # 1. dpf init
    res = runner.invoke(
        main, ["init", "acme-platform", "--path", str(repo), "--prod-engine", "bigquery"]
    )
    assert res.exit_code == 0, res.output
    assert (repo / "platform.yaml").is_file()
    assert (repo / "pyproject.toml").is_file()
    assert (repo / ".github" / "workflows" / "dpf-check.yml").is_file()

    # 2. dpf product add
    res = runner.invoke(
        main,
        [
            "product",
            "add",
            "billing/invoices",
            "--path",
            str(repo),
            "--owner",
            "team-billing@acme.com",
        ],
    )
    assert res.exit_code == 0, res.output

    product_dir = repo / "products" / "billing" / "invoices"
    assert (product_dir / "data-product.yaml").is_file()
    assert (product_dir / "ingest" / "pipeline.py").is_file()
    assert (product_dir / "ingest" / "source.py").is_file()
    assert (product_dir / "transform" / "config.yaml").is_file()
    assert (product_dir / "transform" / "external_models.yaml").is_file()
    assert (product_dir / "export" / "pipeline.py").is_file()

    # Validate syntax of all generated Python, TOML, and YAML files
    for py_file in repo.rglob("*.py"):
        ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    for toml_file in repo.rglob("*.toml"):
        tomllib.loads(toml_file.read_text(encoding="utf-8"))
    for yml_file in list(repo.rglob("*.yaml")) + list(repo.rglob("*.yml")):
        if yml_file.name == "config.yaml" and yml_file.parent.name == "transform":
            # Contains SQLMesh Jinja tags; verify conditional bigquery block exists
            assert "type: bigquery" in yml_file.read_text(encoding="utf-8")
        else:
            yaml.safe_load(yml_file.read_text(encoding="utf-8"))

    # 3. dpf check passes initially
    res = runner.invoke(main, ["check", "--path", str(repo)])
    assert res.exit_code == 0, res.output

    # 4. dpf sync is strictly idempotent on second run
    res = runner.invoke(main, ["sync", "--path", str(repo)])
    assert res.exit_code == 0, res.output
    assert "0 created, 0 updated" in res.output

    # 5. User-owned scaffold file is preserved across dpf sync
    user_source = product_dir / "ingest" / "source.py"
    user_source.write_text("# custom user code\n", encoding="utf-8")
    res = runner.invoke(main, ["sync", "--path", str(repo)])
    assert res.exit_code == 0, res.output
    assert user_source.read_text(encoding="utf-8") == "# custom user code\n"

    # 6. Hand-editing a managed file is caught by dpf check, dry-run detects it,
    #    default sync refuses to overwrite, and sync --force repairs it
    managed_ingest = product_dir / "ingest" / "pipeline.py"
    original_managed = managed_ingest.read_text(encoding="utf-8")
    edited_managed = original_managed + "\n# manual edit\n"
    managed_ingest.write_text(edited_managed, encoding="utf-8")
    res = runner.invoke(main, ["check", "--path", str(repo)])
    assert res.exit_code != 0
    assert "checksum mismatch" in res.output

    res = runner.invoke(main, ["sync", "--dry-run", "--path", str(repo)])
    assert res.exit_code == 0
    assert "0 created, 1 updated" in res.output

    res = runner.invoke(main, ["sync", "--path", str(repo)])
    assert res.exit_code == 2
    assert "Sync aborted" in res.output
    assert "--force" in res.output
    assert managed_ingest.read_text(encoding="utf-8") == edited_managed

    res = runner.invoke(main, ["sync", "--force", "--path", str(repo)])
    assert res.exit_code == 0
    assert "0 created, 1 updated" in res.output

    res = runner.invoke(main, ["check", "--path", str(repo)])
    assert res.exit_code == 0, res.output

    # 7. Updating platform.yaml propagates across products via dpf sync
    plat = yaml.safe_load((repo / "platform.yaml").read_text(encoding="utf-8"))
    plat["defaults"]["prodEngine"] = "motherduck"
    (repo / "platform.yaml").write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    res = runner.invoke(main, ["sync", "--path", str(repo)])
    assert res.exit_code == 0, res.output
    assert "type: motherduck" in (product_dir / "transform" / "config.yaml").read_text(
        encoding="utf-8"
    )
    res = runner.invoke(main, ["check", "--path", str(repo)])
    assert res.exit_code == 0, res.output


def test_conftest_fixtures_smoke(dpf_product_repo: tuple[DpfCli, Path]) -> None:
    cli, product_dir = dpf_product_repo
    check = cli.run_json("check")
    assert check["ok"] is True

    cli.edit_yaml("platform.yaml", lambda p: p["defaults"].__setitem__("prodEngine", "postgres"))
    cli.run("sync")
    assert "type: postgres" in (product_dir / "transform" / "config.yaml").read_text(
        encoding="utf-8"
    )
