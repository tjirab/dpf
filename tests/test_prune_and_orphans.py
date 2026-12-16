from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.synthesizer import find_orphaned_managed_files
from dpf.ux import EXIT_VALIDATION_ERROR


def test_drop_capability_warns_in_check_and_prunes_without_touching_user_code(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

    product_dir = repo / "products" / "billing" / "invoices"
    user_source = product_dir / "ingest" / "source.py"
    user_mart = product_dir / "transform" / "models" / "marts" / "mart_invoices.sql"
    user_notes = product_dir / "notes.md"
    user_source.write_text("# user ingestion code\n", encoding="utf-8")
    user_mart.write_text("SELECT 1 AS id;\n", encoding="utf-8")
    user_notes.write_text("# DO NOT EDIT - custom user note without sha header\n", encoding="utf-8")

    # Ignored directories, symlinks, short files, and binary files must be ignored safely
    ignored_venv_file = repo / ".venv" / "lib" / "stale.py"
    ignored_venv_file.parent.mkdir(parents=True)
    ignored_venv_file.write_text(
        "# DO NOT EDIT - Managed by dpf (sha256:" + "0" * 64 + ")\npass\n",
        encoding="utf-8",
    )
    ignored_pipelines = product_dir / ".dlt" / "pipelines" / "stale.py"
    ignored_pipelines.parent.mkdir(parents=True)
    ignored_pipelines.write_text(
        "# DO NOT EDIT - Managed by dpf (sha256:" + "0" * 64 + ")\npass\n",
        encoding="utf-8",
    )
    (repo / "binary.bin").write_bytes(b"\xff\xfe\x00\x01")
    (repo / "tiny.txt").write_text("hi\n", encoding="utf-8")

    symlink_dir = repo / "linked_dir"
    symlink_dir.symlink_to(repo / ".venv")
    symlink_file = repo / "linked_file.py"
    symlink_file.symlink_to(ignored_venv_file)

    # Drop export capability from data-product.yaml
    manifest_path = product_dir / "data-product.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["capabilities"].pop("export")
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    export_pipeline = product_dir / "export" / "pipeline.py"
    assert export_pipeline.is_file()

    # Run dpf sync without --prune first so desired managed files are up to date,
    # while orphaned managed files remain on disk
    res_sync_no_prune = runner.invoke(main, ["sync", "--path", str(repo)])
    assert res_sync_no_prune.exit_code == 0, res_sync_no_prune.output
    assert export_pipeline.is_file()
    assert "Orphaned managed files" in res_sync_no_prune.output

    # Default dpf check warns on orphaned managed file without failing
    res_check = runner.invoke(main, ["check", "--path", str(repo)])
    assert res_check.exit_code == 0, res_check.output
    assert "Orphaned managed files" in res_check.output
    assert "products/billing/invoices/export/pipeline.py" in res_check.output
    assert "Check passed" in res_check.output

    # --strict turns orphaned managed files into a validation error
    res_strict = runner.invoke(main, ["check", "--strict", "--path", str(repo)])
    assert res_strict.exit_code == EXIT_VALIDATION_ERROR
    assert "Orphaned managed files" in res_strict.output

    # JSON & TXT formats report orphaned files accurately
    res_json = runner.invoke(main, ["check", "--json", "--path", str(repo)])
    assert res_json.exit_code == 0
    payload = json.loads(res_json.output)
    assert payload["ok"] is True
    assert payload["orphaned_files"] == [
        {
            "path": "products/billing/invoices/export/pipeline.py",
            "reason": "Orphaned managed file (run `dpf sync --prune` to remove)",
        }
    ]

    res_strict_json = runner.invoke(main, ["check", "--strict", "--json", "--path", str(repo)])
    assert res_strict_json.exit_code == EXIT_VALIDATION_ERROR
    assert json.loads(res_strict_json.output)["ok"] is False

    res_txt = runner.invoke(main, ["check", "-o", "txt", "--path", str(repo)])
    assert res_txt.exit_code == 0
    assert res_txt.output.startswith("OK\tproducts=1")
    assert "ORPHAN\tproducts/billing/invoices/export/pipeline.py" in res_txt.output

    res_strict_txt = runner.invoke(main, ["check", "--strict", "-o", "txt", "--path", str(repo)])
    assert res_strict_txt.exit_code == EXIT_VALIDATION_ERROR
    assert "ORPHAN\tproducts/billing/invoices/export/pipeline.py" in res_strict_txt.output

    res_sync_json = runner.invoke(main, ["sync", "--json", "--path", str(repo)])
    assert res_sync_json.exit_code == 0
    assert json.loads(res_sync_json.output)["orphaned_files"] == [
        "products/billing/invoices/export/pipeline.py"
    ]

    res_sync_txt = runner.invoke(main, ["sync", "-o", "txt", "--path", str(repo)])
    assert res_sync_txt.exit_code == 0
    assert "ORPHAN\tmanaged\tproducts/billing/invoices/export/pipeline.py" in res_sync_txt.output

    # dpf sync --prune --dry-run --diff previews deletion without deleting
    res_dry_prune = runner.invoke(
        main, ["sync", "--prune", "--dry-run", "--diff", "--path", str(repo)]
    )
    assert res_dry_prune.exit_code == 0, res_dry_prune.output
    assert "1 deleted" in res_dry_prune.output
    assert "--- a/products/billing/invoices/export/pipeline.py" in res_dry_prune.output
    assert export_pipeline.is_file()

    # dpf sync --prune removes orphaned managed file and empty export dir, keeps user code
    res_prune = runner.invoke(main, ["sync", "--prune", "--diff", "--path", str(repo)])
    assert res_prune.exit_code == 0, res_prune.output
    assert "1 deleted" in res_prune.output
    assert "--- a/products/billing/invoices/export/pipeline.py" in res_prune.output
    assert not export_pipeline.exists()
    assert not (product_dir / "export").exists()

    assert user_source.read_text(encoding="utf-8") == "# user ingestion code\n"
    assert user_mart.read_text(encoding="utf-8") == "SELECT 1 AS id;\n"
    assert user_notes.exists()
    assert ignored_venv_file.is_file()
    assert ignored_pipelines.is_file()

    res_clean = runner.invoke(main, ["check", "--strict", "--path", str(repo)])
    assert res_clean.exit_code == 0, res_clean.output
    assert "Orphaned managed files" not in res_clean.output


def test_remove_product_and_disable_codeowners_prunes_workflows_and_codeowners(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )
    assert (
        runner.invoke(main, ["product", "add", "sales/orders", "--path", str(repo)]).exit_code == 0
    )

    billing_wf = repo / ".github" / "workflows" / "product-billing-invoices.yml"
    sales_wf = repo / ".github" / "workflows" / "product-sales-orders.yml"
    codeowners = repo / ".github" / "CODEOWNERS"
    assert billing_wf.is_file()
    assert sales_wf.is_file()
    assert codeowners.is_file()

    # Delete billing/invoices product directory and sync without --prune
    shutil.rmtree(repo / "products" / "billing" / "invoices")
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0

    res_check = runner.invoke(main, ["check", "--json", "--path", str(repo)])
    assert res_check.exit_code == 0
    orphans = [o["path"] for o in json.loads(res_check.output)["orphaned_files"]]
    assert orphans == [".github/workflows/product-billing-invoices.yml"]

    # Prune deletes stale per-product workflow while keeping sales/orders intact
    res_prune = runner.invoke(main, ["sync", "--prune", "--json", "--path", str(repo)])
    assert res_prune.exit_code == 0
    prune_data = json.loads(res_prune.output)
    assert prune_data["prune"] is True
    assert prune_data["counts"]["delete"] == 1
    assert any(
        a["path"] == ".github/workflows/product-billing-invoices.yml" and a["action"] == "delete"
        for a in prune_data["actions"]
    )
    assert not billing_wf.exists()
    assert sales_wf.is_file()

    # Disable CODEOWNERS generation and verify CODEOWNERS is pruned
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["policies"]["generateCodeowners"] = False
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    res_prune_co = runner.invoke(main, ["sync", "--prune", "-o", "txt", "--path", str(repo)])
    assert res_prune_co.exit_code == 0
    assert "delete\tmanaged\t.github/CODEOWNERS" in res_prune_co.output
    assert "deleted=1" in res_prune_co.output
    assert not codeowners.exists()
    assert (repo / ".github" / "workflows" / "dpf-check.yml").is_file()
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0


def test_manually_edited_and_sql_orphaned_managed_files(tmp_path: Path) -> None:
    assert find_orphaned_managed_files(tmp_path / "does-not-exist", []) == []

    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    sql_body = "SELECT 1;\n"
    sql_digest = hashlib.sha256(sql_body.encode("utf-8")).hexdigest()
    orphan_sql = repo / "stale" / "query.sql"
    orphan_sql.parent.mkdir(parents=True)
    orphan_sql.write_text(
        f"-- DO NOT EDIT - Managed by dpf (sha256:{sql_digest})\n{sql_body}",
        encoding="utf-8",
    )

    edited_orphan = repo / "stale" / "edited.py"
    edited_orphan.write_text(
        f"# DO NOT EDIT - Managed by dpf (sha256:{'a' * 64})\nprint('edited')\n",
        encoding="utf-8",
    )

    corrupted_orphan = repo / "stale" / "corrupt.py"
    corrupted_orphan.write_bytes(
        f"# DO NOT EDIT - Managed by dpf (sha256:{'b' * 64})\n".encode() + b"\xff\xfe"
    )

    orphans = find_orphaned_managed_files(repo, [])
    by_path = {o.relative_path.as_posix(): o.reason for o in orphans}
    assert by_path["stale/query.sql"] == "Orphaned managed file (run `dpf sync --prune` to remove)"
    assert (
        by_path["stale/edited.py"]
        == "Orphaned managed file with manual edits (run `dpf sync --prune` to remove)"
    )
    assert (
        by_path["stale/corrupt.py"]
        == "Orphaned managed file with manual edits (run `dpf sync --prune` to remove)"
    )

    res = runner.invoke(main, ["sync", "--prune", "--path", str(repo)])
    assert res.exit_code == 0, res.output
    assert "3 deleted" in res.output
    assert not (repo / "stale").exists()


def test_eject_strips_workflow_header_and_prune_preserves_ejected_product(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

    res_eject = runner.invoke(main, ["product", "eject", "billing/invoices", "--path", str(repo)])
    assert res_eject.exit_code == 0, res_eject.output

    workflow_file = repo / ".github" / "workflows" / "product-billing-invoices.yml"
    assert workflow_file.is_file()
    assert "DO NOT EDIT - Managed by dpf" not in workflow_file.read_text(encoding="utf-8")

    # Strict check reports no orphans after eject
    res_check = runner.invoke(main, ["check", "--strict", "--path", str(repo)])
    assert res_check.exit_code == 0, res_check.output

    # sync --prune preserves all ejected files and workflow
    res_prune = runner.invoke(main, ["sync", "--prune", "--json", "--path", str(repo)])
    assert res_prune.exit_code == 0
    assert json.loads(res_prune.output)["counts"]["delete"] == 0
    assert workflow_file.is_file()
    assert (repo / "products" / "billing" / "invoices" / "ingest" / "pipeline.py").is_file()
