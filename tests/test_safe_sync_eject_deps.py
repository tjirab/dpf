from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from pydantic import ValidationError

from dpf.cli import main
from dpf.ir import FileOwnership, FileSpec, ProductIR, WorkspaceIR
from dpf.models import (
    DataProduct,
    LoadedProduct,
    PlatformConfig,
    PlatformMetadata,
    ProductCapabilities,
    ProductMetadata,
    TransformationCapability,
    normalize_unmanaged_file,
)
from dpf.providers.workspace import CoreWorkspaceProvider
from dpf.runner import eject_product_files, find_product, required_packages_for_product
from dpf.synthesizer import (
    SyncAction,
    SyncActionKind,
    SyncConflictError,
    apply_sync_plan,
    compute_sync_plan,
    find_orphaned_managed_files,
)
from dpf.ux import EXIT_VALIDATION_ERROR


def _init_repo_with_product(tmp_path: Path, product: str = "billing/invoices") -> Path:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert runner.invoke(main, ["product", "add", product, "--path", str(repo)]).exit_code == 0
    return repo


def test_sync_refuses_to_overwrite_local_edits_without_force(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = _init_repo_with_product(tmp_path)
    product_dir = repo / "products" / "billing" / "invoices"
    managed_ingest = product_dir / "ingest" / "pipeline.py"
    managed_export = product_dir / "export" / "pipeline.py"

    # Modify managed_ingest (checksum mismatch) and keep managed_export clean
    edited_ingest = managed_ingest.read_text(encoding="utf-8") + "\n# local team edit\n"
    managed_ingest.write_text(edited_ingest, encoding="utf-8")

    # Also trigger a clean pending update on another file (change prodEngine in platform.yaml)
    # to verify sync refusal is atomic and does not partially write clean updates.
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["defaults"]["prodEngine"] = "bigquery"
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    before_config = (product_dir / "transform" / "config.yaml").read_text(encoding="utf-8")

    # Table mode refuses with actionable diff and hint
    res_tbl = runner.invoke(main, ["sync", "--path", str(repo)])
    assert res_tbl.exit_code == EXIT_VALIDATION_ERROR
    assert "Sync aborted: 1 locally modified managed file(s)" in res_tbl.output
    assert "checksum mismatch" in res_tbl.output
    assert "dpf sync --force" in res_tbl.output
    normalized_output = " ".join(res_tbl.output.replace("│", " ").split())
    assert "products/billing/invoices/ingest/pipeline.py" in normalized_output
    assert "dpf product eject billing/invoices --file ingest/pipeline.py" in normalized_output
    assert "# local team edit" in res_tbl.output
    assert managed_ingest.read_text(encoding="utf-8") == edited_ingest
    assert (product_dir / "transform" / "config.yaml").read_text(encoding="utf-8") == before_config

    # JSON and TXT conflict outputs
    res_json = runner.invoke(main, ["sync", "--json", "--path", str(repo)])
    assert res_json.exit_code == EXIT_VALIDATION_ERROR
    payload = json.loads(res_json.output)
    assert payload["ok"] is False
    assert payload["dry_run"] is False
    assert payload["conflicts"][0]["path"] == "products/billing/invoices/ingest/pipeline.py"
    assert "checksum mismatch" in payload["conflicts"][0]["reason"]
    assert "# local team edit" in payload["conflicts"][0]["diff"]
    assert "--force" in payload["hint"]

    res_txt = runner.invoke(main, ["sync", "-o", "txt", "--path", str(repo)])
    assert res_txt.exit_code == EXIT_VALIDATION_ERROR
    assert "CONFLICT\tproducts/billing/invoices/ingest/pipeline.py" in res_txt.output

    # Dry-run previews changes and warns about blocking conflicts without failing
    res_dry_tbl = runner.invoke(main, ["sync", "--dry-run", "--path", str(repo)])
    assert res_dry_tbl.exit_code == 0
    assert "Local edits would block `dpf sync`" in res_dry_tbl.output

    res_dry_json = runner.invoke(main, ["sync", "--dry-run", "--json", "--path", str(repo)])
    assert res_dry_json.exit_code == 0
    dry_payload = json.loads(res_dry_json.output)
    assert dry_payload["conflicts"] == ["products/billing/invoices/ingest/pipeline.py"]

    # Headerless overwrite is also detected as a conflict
    managed_export.write_text("# custom headerless file\n", encoding="utf-8")
    res_hdr = runner.invoke(main, ["sync", "--json", "--path", str(repo)])
    assert res_hdr.exit_code == EXIT_VALIDATION_ERROR
    reasons = {c["path"]: c["reason"] for c in json.loads(res_hdr.output)["conflicts"]}
    assert "Missing dpf managed header" in reasons["products/billing/invoices/export/pipeline.py"]

    # Root-level managed file conflict uses non-product hint
    root_gitignore = repo / ".gitignore"
    root_gitignore.write_text("# custom gitignore\n", encoding="utf-8")
    res_root = runner.invoke(main, ["sync", "--json", "--path", str(repo)])
    assert res_root.exit_code == EXIT_VALIDATION_ERROR
    root_conflict_payload = json.loads(res_root.output)
    assert any(c["path"] == ".gitignore" for c in root_conflict_payload["conflicts"])

    # Root-only conflict uses the generic non-product hint
    assert runner.invoke(main, ["sync", "--force", "--path", str(repo)]).exit_code == 0
    root_gitignore.write_text("# root only edit\n", encoding="utf-8")
    res_root_only = runner.invoke(main, ["sync", "--json", "--path", str(repo)])
    assert res_root_only.exit_code == EXIT_VALIDATION_ERROR
    assert "dpf sync --dry-run --diff" in json.loads(res_root_only.output)["hint"]

    # --force overwrites all conflicts and leaves workspace clean
    res_force = runner.invoke(main, ["sync", "--force", "--path", str(repo)])
    assert res_force.exit_code == 0, res_force.output
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0


def test_apply_sync_plan_raises_sync_conflict_error_and_lifecycle_aborts(tmp_path: Path) -> None:
    # Direct unit test for apply_sync_plan + SyncConflictError
    spec = FileSpec(Path("foo.py"), "x = 1\n", FileOwnership.MANAGED)
    target = tmp_path / "foo.py"
    target.write_text("x = 2\n", encoding="utf-8")

    actions = compute_sync_plan(tmp_path, [spec])
    assert actions[0].conflict is True
    with pytest.raises(SyncConflictError, match="--force") as exc_info:
        apply_sync_plan(tmp_path, actions)
    assert len(exc_info.value.conflicts) == 1
    assert target.read_text(encoding="utf-8") == "x = 2\n"

    # Dry-run skips conflict error
    counts = apply_sync_plan(tmp_path, actions, dry_run=True)
    assert counts[SyncActionKind.UPDATE] == 1

    # Lifecycle command (e.g. `dpf product mart add`) refuses to clobber locally edited managed file
    runner = CliRunner()
    repo = _init_repo_with_product(tmp_path)
    managed_ingest = repo / "products" / "billing" / "invoices" / "ingest" / "pipeline.py"
    managed_ingest.write_text(
        managed_ingest.read_text(encoding="utf-8") + "\n# keep me\n",
        encoding="utf-8",
    )
    res_mart = runner.invoke(
        main,
        ["product", "mart", "add", "billing/invoices", "mart_extra", "--path", str(repo)],
    )
    assert res_mart.exit_code == EXIT_VALIDATION_ERROR
    assert "Sync aborted" in res_mart.output
    assert "# keep me" in managed_ingest.read_text(encoding="utf-8")


def test_per_file_eject_pass1_and_pass2_files_preserves_remaining_managed_checks(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    repo = _init_repo_with_product(tmp_path)
    product_dir = repo / "products" / "billing" / "invoices"
    manifest_path = product_dir / "data-product.yaml"

    # Insert a comment in data-product.yaml to verify round-trip preservation
    manifest_path.write_text(
        "# Billing invoices manifest\n" + manifest_path.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    ingest_pipeline = product_dir / "ingest" / "pipeline.py"
    product_pyproject = product_dir / "pyproject.toml"
    export_pipeline = product_dir / "export" / "pipeline.py"

    # Edit ingest/pipeline.py locally first; ejecting it with --file should keep the edits
    ingest_pipeline.write_text(
        ingest_pipeline.read_text(encoding="utf-8") + "\n# custom ingest hook\n",
        encoding="utf-8",
    )

    # Eject Pass 1 file (ingest/pipeline.py) and Pass 2 file (pyproject.toml via repo-relative path)
    res_eject = runner.invoke(
        main,
        [
            "product",
            "eject",
            "billing/invoices",
            "--file",
            "ingest/pipeline.py",
            "--file",
            "products/billing/invoices/pyproject.toml",
            "--file",
            "ingest/pipeline.py",  # duplicate normalized cleanly
            "--path",
            str(repo),
        ],
    )
    assert res_eject.exit_code == 0, res_eject.output
    assert "Ejected file(s)" in res_eject.output
    assert "ingest/pipeline.py" in res_eject.output
    assert "pyproject.toml" in res_eject.output

    # Managed headers stripped and custom edit preserved
    ingest_text = ingest_pipeline.read_text(encoding="utf-8")
    assert "DO NOT EDIT - Managed by dpf" not in ingest_text
    assert "# custom ingest hook" in ingest_text
    pyproject_text = product_pyproject.read_text(encoding="utf-8")
    assert "DO NOT EDIT - Managed by dpf" not in pyproject_text

    # Manifest retains comment, managed: true, and unmanagedFiles
    manifest_text = manifest_path.read_text(encoding="utf-8")
    assert "# Billing invoices manifest" in manifest_text
    manifest_data = yaml.safe_load(manifest_text)
    assert manifest_data.get("managed", True) is True
    assert manifest_data["unmanagedFiles"] == ["ingest/pipeline.py", "pyproject.toml"]

    # Re-running eject --file is idempotent (covers existing_unmanaged branch), even when
    # another managed file has local edits (must not fail or overwrite the other file)
    export_pipeline.write_text(
        export_pipeline.read_text(encoding="utf-8") + "\n# unrelated edit\n",
        encoding="utf-8",
    )
    res_re = runner.invoke(
        main,
        [
            "product",
            "eject",
            "billing/invoices",
            "--file",
            "ingest/pipeline.py",
            "-o",
            "txt",
            "--path",
            str(repo),
        ],
    )
    assert res_re.exit_code == 0, res_re.output
    assert "# unrelated edit" in export_pipeline.read_text(encoding="utf-8")
    assert runner.invoke(main, ["sync", "--force", "--path", str(repo)]).exit_code == 0

    # dpf check --strict and dpf sync --prune pass while unmanaged files are freely edited
    ingest_pipeline.write_text(ingest_text + "\n# even more edits\n", encoding="utf-8")
    product_pyproject.write_text(pyproject_text + "\n# custom uv note\n", encoding="utf-8")
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0
    res_sync = runner.invoke(main, ["sync", "--prune", "--path", str(repo)])
    assert res_sync.exit_code == 0, res_sync.output
    assert "0 created, 0 updated" in res_sync.output
    assert "# even more edits" in ingest_pipeline.read_text(encoding="utf-8")
    assert "# custom uv note" in product_pyproject.read_text(encoding="utf-8")

    # Remaining managed files are STILL validated by dpf check and guarded by dpf sync
    export_pipeline.write_text(
        export_pipeline.read_text(encoding="utf-8") + "\n# unauthorized edit\n",
        encoding="utf-8",
    )
    res_chk_fail = runner.invoke(main, ["check", "--json", "--path", str(repo)])
    assert res_chk_fail.exit_code == EXIT_VALIDATION_ERROR
    assert (
        json.loads(res_chk_fail.output)["drift_issues"][0]["path"]
        == "products/billing/invoices/export/pipeline.py"
    )

    res_sync_fail = runner.invoke(main, ["sync", "--path", str(repo)])
    assert res_sync_fail.exit_code == EXIT_VALIDATION_ERROR
    assert "export/pipeline.py" in res_sync_fail.output


def test_direct_unmanaged_files_in_yaml_are_not_treated_as_orphans(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = _init_repo_with_product(tmp_path)
    product_dir = repo / "products" / "billing" / "invoices"
    manifest_path = product_dir / "data-product.yaml"
    export_pipeline = product_dir / "export" / "pipeline.py"

    # Manually add export/pipeline.py to unmanagedFiles without stripping its managed header
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["unmanagedFiles"] = ["export/pipeline.py"]
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    # Must not appear as orphan in check --strict, debug, or sync --prune
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0
    res_prune = runner.invoke(main, ["sync", "--prune", "--json", "--path", str(repo)])
    assert res_prune.exit_code == 0
    assert json.loads(res_prune.output)["counts"]["delete"] == 0
    assert export_pipeline.is_file()

    # Direct unit test on find_orphaned_managed_files
    assert (
        find_orphaned_managed_files(
            repo,
            [],
            unmanaged_paths={Path("products/billing/invoices/export/pipeline.py")},
        )
        != []
    )
    # Confirm excluded path is absent from orphans list
    orphans = find_orphaned_managed_files(
        repo,
        [],
        unmanaged_paths={Path("products/billing/invoices/export/pipeline.py")},
    )
    assert all(
        o.relative_path != Path("products/billing/invoices/export/pipeline.py") for o in orphans
    )


def test_per_file_eject_validation_and_edge_cases(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = _init_repo_with_product(tmp_path)
    product_dir = repo / "products" / "billing" / "invoices"

    # Path normalization validation
    assert normalize_unmanaged_file("ingest\\pipeline.py") == "ingest/pipeline.py"
    for bad in ("", "   ", "/etc/passwd", "../secret.py", "."):
        with pytest.raises(ValueError):
            normalize_unmanaged_file(bad)

    # Empty files iterable rejected
    with pytest.raises(ValueError, match="Specify at least one"):
        eject_product_files(repo, "billing/invoices", [])

    # Non-managed / scaffold / nonexistent files rejected cleanly
    res_unknown = runner.invoke(
        main,
        [
            "product",
            "eject",
            "billing/invoices",
            "--file",
            "ingest/source.py",
            "--path",
            str(repo),
        ],
    )
    assert res_unknown.exit_code != 0
    assert "is not a managed file" in res_unknown.output

    res_traversal = runner.invoke(
        main,
        [
            "product",
            "eject",
            "billing/invoices",
            "--file",
            "../escape.py",
            "--json",
            "--path",
            str(repo),
        ],
    )
    assert res_traversal.exit_code != 0
    assert "Invalid unmanagedFiles path" in res_traversal.output

    # Missing or binary file on disk during eject_product_files is tolerated gracefully
    managed_export = product_dir / "export" / "pipeline.py"
    managed_export.unlink()
    opted, stripped = eject_product_files(repo, "billing/invoices", ["export/pipeline.py"])
    assert opted == ["export/pipeline.py"]
    assert stripped == []

    managed_ingest = product_dir / "ingest" / "pipeline.py"
    managed_ingest.write_bytes(b"\xff\xfe\x00\x01")
    opted_bin, stripped_bin = eject_product_files(repo, "billing/invoices", ["ingest/pipeline.py"])
    assert opted_bin == ["ingest/pipeline.py"]
    assert stripped_bin == []

    # Already fully ejected product rejects --file
    res_full_ej = runner.invoke(
        main, ["product", "eject", "billing/invoices", "--json", "--path", str(repo)]
    )
    assert res_full_ej.exit_code == 0
    assert json.loads(res_full_ej.output)["mode"] == "product"
    res_already = runner.invoke(
        main,
        [
            "product",
            "eject",
            "billing/invoices",
            "--file",
            "ingest/pipeline.py",
            "--path",
            str(repo),
        ],
    )
    assert res_already.exit_code != 0
    assert "already fully ejected" in res_already.output


def test_custom_product_dependencies_synthesized_and_validated(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = _init_repo_with_product(tmp_path)
    product_dir = repo / "products" / "billing" / "invoices"
    manifest_path = product_dir / "data-product.yaml"

    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["dependencies"] = [
        "httpx>=0.27.0",
        "polars[pyarrow]>=1.0.0",
        "duckdb>=1.3.2,<2.0",  # overlaps provider dep -> deduplicated
        "httpx>=0.27.0",  # duplicate -> deduplicated
        "pyyaml>=6.0; python_version >= '3.12'",  # env marker skipped in required_packages
    ]
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    res_sync = runner.invoke(main, ["sync", "--path", str(repo)])
    assert res_sync.exit_code == 0, res_sync.output
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0

    prod_toml_text = (product_dir / "pyproject.toml").read_text(encoding="utf-8")
    assert "# Custom product dependencies" in prod_toml_text
    prod_toml = tomllib.loads(prod_toml_text)
    prod_deps = prod_toml["project"]["dependencies"]
    assert "httpx>=0.27.0" in prod_deps
    assert "polars[pyarrow]>=1.0.0" in prod_deps
    assert prod_deps.count("duckdb>=1.3.2,<2.0") == 1
    assert prod_deps.count("httpx>=0.27.0") == 1

    root_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    root_deps = root_toml["project"]["dependencies"]
    assert "httpx>=0.27.0" in root_deps
    assert "polars[pyarrow]>=1.0.0" in root_deps
    assert root_deps.count("duckdb>=1.3.2,<2.0") == 1

    req = required_packages_for_product(find_product(repo, "billing/invoices"))
    assert "httpx" in req
    assert "polars" in req
    assert "pyyaml" not in req

    # Standalone CoreWorkspaceProvider call without resolve_workspace merges manifest.dependencies
    dp = DataProduct(
        metadata=ProductMetadata(name="orders", domain="sales", owner="@acme/sales", tags=["core"]),
        dependencies=["tenacity>=8.0.0"],
        capabilities=ProductCapabilities(transformation=TransformationCapability()),
    )
    pir = ProductIR(
        manifest=dp,
        product_path=Path("products/sales/orders"),
        dependencies=["sqlmesh>=0.140.0"],
    )
    wir = WorkspaceIR(
        platform=PlatformConfig(metadata=PlatformMetadata(name="acme")),
        products=[pir],
    )
    specs = {s.relative_path.as_posix(): s for s in CoreWorkspaceProvider().resolve(wir)}
    standalone_toml = tomllib.loads(specs["products/sales/orders/pyproject.toml"].content)
    assert standalone_toml["project"]["dependencies"] == [
        "sqlmesh>=0.140.0",
        "tenacity>=8.0.0",
    ]
    assert LoadedProduct(manifest=dp, path=Path("products/sales/orders")).manifest.dependencies == [
        "tenacity>=8.0.0"
    ]

    # Invalid dependency strings rejected by Pydantic validator
    for bad_dep in ("", "   ", 'foo"bar', "foo\nbar"):
        with pytest.raises(ValidationError):
            DataProduct(
                metadata=ProductMetadata(name="orders", domain="sales"),
                dependencies=[bad_dep],
                capabilities=ProductCapabilities(transformation=TransformationCapability()),
            )

    # SyncAction default fields sanity check
    action = SyncAction(Path("a.py"), FileOwnership.MANAGED, SyncActionKind.CREATE, "x\n")
    assert action.conflict is False
    assert action.conflict_reason == ""
