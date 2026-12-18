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


def test_synthesizer_json_managed_headers_drift_and_orphans(tmp_path: Path) -> None:
    import json

    from dpf.ir import FileOwnership, FileSpec
    from dpf.synthesizer import (
        SyncActionKind,
        apply_sync_plan,
        check_managed_drift,
        compute_sync_plan,
        find_orphaned_managed_files,
        render_file_content,
        strip_managed_header,
    )

    # Empty JSON object round-trip
    empty_spec = FileSpec(Path("contracts/empty.schema.json"), "{}", FileOwnership.MANAGED)
    rendered_empty = render_file_content(empty_spec)
    assert json.loads(rendered_empty)["$comment"].startswith("DO NOT EDIT - Managed by dpf")
    assert strip_managed_header(rendered_empty) == ("{}\n", 1)

    # Non-empty JSON object round-trip, drift, conflict, and orphan detection
    body = json.dumps({"type": "object", "properties": {"id": {"type": "string"}}}, indent=2)
    spec = FileSpec(Path("contracts/schemas/a.schema.json"), body, FileOwnership.MANAGED)
    rendered = render_file_content(spec)
    parsed = json.loads(rendered)
    assert parsed["type"] == "object"
    assert strip_managed_header(rendered) == (body + "\n", 1)
    assert strip_managed_header('{"plain": true}\n') == ('{"plain": true}\n', 0)

    apply_sync_plan(tmp_path, compute_sync_plan(tmp_path, [spec]))
    assert check_managed_drift(tmp_path, [spec]) == []

    # Manual JSON edit triggers checksum mismatch in both check and sync plan
    target = tmp_path / "contracts" / "schemas" / "a.schema.json"
    edited = rendered.replace('"string"', '"integer"')
    target.write_text(edited, encoding="utf-8")
    issues = check_managed_drift(tmp_path, [spec])
    assert len(issues) == 1 and "checksum mismatch" in issues[0].reason
    plan = compute_sync_plan(tmp_path, [spec])
    assert plan[0].kind == SyncActionKind.UPDATE and plan[0].conflict is True

    # Removing spec makes the JSON file detectable as an orphan and prunable
    apply_sync_plan(tmp_path, compute_sync_plan(tmp_path, [spec], force=True))
    orphans = find_orphaned_managed_files(tmp_path, [])
    assert len(orphans) == 1
    assert orphans[0].relative_path == Path("contracts/schemas/a.schema.json")
    assert "Orphaned managed file (" in orphans[0].reason

    # Missing header in JSON file fails drift check cleanly
    target.write_text('{"no_comment": true}\n', encoding="utf-8")
    missing_hdr = check_managed_drift(tmp_path, [spec])
    assert len(missing_hdr) == 1 and "Missing dpf managed header" in missing_hdr[0].reason
