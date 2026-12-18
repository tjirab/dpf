from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.diagnostics import (
    collect_doctor_report,
    collect_environment_info,
    collect_git_info,
    collect_product_info,
    collect_safe_env_vars,
    collect_workspace_info,
)
from dpf.runner import DoctorCheck
from dpf.ux import EXIT_RUNTIME_ERROR, EXIT_VALIDATION_ERROR


def _init_git_repo(repo: Path, *, commit: bool = True) -> None:
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    if commit:
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "initial"],
            cwd=repo,
            check=True,
            capture_output=True,
        )


def _mock_passing_doctor(monkeypatch: pytest.MonkeyPatch, venv_py: Path | None = None) -> None:
    def _fake_checks(root: Path, *, python_bin: str | None = None) -> list[DoctorCheck]:
        return [
            DoctorCheck(name="python", ok=True, detail="3.12.8"),
            DoctorCheck(name="uv", ok=True, detail="uv 0.5.0"),
            DoctorCheck(name="git", ok=True, detail="git version 2.45.0"),
            DoctorCheck(
                name="workspace .venv",
                ok=True,
                detail=str(venv_py or (root / ".venv" / "bin" / "python")),
            ),
        ]

    monkeypatch.setattr("dpf.diagnostics.collect_doctor_checks", _fake_checks)


def test_collect_safe_env_vars_and_environment_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DPF_ENV", "local")
    monkeypatch.setenv("DPF_API_TOKEN", "super-secret-token")
    monkeypatch.setenv("DPF_DB_PASSWORD", "hunter2")
    monkeypatch.setenv("OTHER_VAR", "ignored")

    default_vars = collect_safe_env_vars()
    assert default_vars["DPF_ENV"] == "local"
    assert default_vars["DPF_API_TOKEN"] == "<redacted>"
    assert default_vars["DPF_DB_PASSWORD"] == "<redacted>"
    assert "OTHER_VAR" not in default_vars

    explicit_vars = collect_safe_env_vars(
        {
            "DPF_LOG_LEVEL": "debug",
            "DPF_SECRET_KEY": "xyz",
            "DPF_CREDENTIAL_FILE": "/tmp/creds",
            "HOME": "/home/user",
        }
    )
    assert explicit_vars == {
        "DPF_CREDENTIAL_FILE": "<redacted>",
        "DPF_LOG_LEVEL": "debug",
        "DPF_SECRET_KEY": "<redacted>",
    }

    monkeypatch.setattr("dpf.diagnostics.detect_editable_install", lambda: "file:///repo/dpf")
    editable_env = collect_environment_info(tmp_path)
    assert editable_env["install_mode"] == "editable"
    assert editable_env["install_source"] == "file:///repo/dpf"
    assert editable_env["venv_exists"] is False

    monkeypatch.setattr("dpf.diagnostics.detect_editable_install", lambda: None)
    pkg_env = collect_environment_info(tmp_path)
    assert pkg_env["install_mode"] == "package"
    assert pkg_env["install_source"] == "installed"


def test_collect_git_info_states(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    non_git = tmp_path / "plain"
    non_git.mkdir()
    assert collect_git_info(non_git) == {"available": False}

    # Unborn HEAD
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    (unborn / "README.md").write_text("hi\n", encoding="utf-8")
    _init_git_repo(unborn, commit=False)
    unborn_info = collect_git_info(unborn)
    assert unborn_info["available"] is True
    assert unborn_info["commit"] == ""
    assert unborn_info["dirty"] is True
    assert unborn_info["dirty_files"] == 1

    # Clean committed repo then dirty
    committed = tmp_path / "committed"
    committed.mkdir()
    (committed / "README.md").write_text("hello\n", encoding="utf-8")
    _init_git_repo(committed, commit=True)
    clean_info = collect_git_info(committed)
    assert clean_info["available"] is True
    assert clean_info["commit"] != ""
    assert clean_info["dirty"] is False
    assert clean_info["dirty_files"] == 0

    (committed / "extra.txt").write_text("dirty\n", encoding="utf-8")
    dirty_info = collect_git_info(committed)
    assert dirty_info["dirty"] is True
    assert dirty_info["dirty_files"] == 1

    # Missing git binary
    monkeypatch.setattr("dpf.diagnostics.shutil.which", lambda name: None)
    assert collect_git_info(committed) == {"available": False}


def test_cli_status_workspace_platform_and_errors(tmp_path: Path) -> None:
    runner = CliRunner()
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()

    assert collect_workspace_info(empty_dir)["workspace"]["initialized"] is False

    # Initialized workspace with policies + managed + ejected products
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )
    assert (
        runner.invoke(main, ["product", "add", "sales/orders", "--path", str(repo)]).exit_code == 0
    )
    assert (
        runner.invoke(main, ["product", "eject", "sales/orders", "--path", str(repo)]).exit_code
        == 0
    )

    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["policies"]["allowedExportDestinations"] = ["filesystem", "s3"]
    plat["defaults"]["dpfVersion"] = ">=0.1.0"
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    ws_tbl = runner.invoke(main, ["status", "--platform", "--path", str(repo)])
    assert ws_tbl.exit_code == 0, ws_tbl.output
    assert "dpf status — acme" in ws_tbl.output
    assert "dpf status — platform (acme)" in ws_tbl.output
    assert "SQLMesh state backend" in ws_tbl.output
    assert "SQLMesh state schema" in ws_tbl.output
    assert "allowed_export_destinations=filesystem,s3" in ws_tbl.output
    assert "2 total (1 managed, 1 ejected)" in ws_tbl.output

    ws_json = runner.invoke(main, ["status", "--platform", "--json", "--path", str(repo)])
    assert ws_json.exit_code == 0
    ws_data = json.loads(ws_json.output)
    assert ws_data["ok"] is True
    assert ws_data["platform"] == "acme"
    assert ws_data["product_counts"] == {"total": 2, "managed": 1, "ejected": 1}
    assert "plugins" in ws_data
    ws_info = collect_workspace_info(repo)
    assert ws_info["workspace"]["name"] == "acme"
    assert ws_info["workspace"]["defaults"]["sqlmesh_state_backend"] == "auto"
    assert ws_info["workspace"]["defaults"]["sqlmesh_state_schema"] is None

    ws_txt = runner.invoke(main, ["status", "-o", "txt", "--path", str(repo)])
    assert ws_txt.exit_code == 0
    assert "billing/invoices\t" in ws_txt.output
    assert "ingest:dlt" in ws_txt.output

    from dpf.models import discover_products, load_platform_config
    from dpf.ux import build_status_rows

    direct_rows = build_status_rows(repo, load_platform_config(repo), discover_products(repo))
    assert len(direct_rows) == 2

    # Invalid platform.yaml errors across table, json, txt
    plat_path.write_text("not: [valid: yaml", encoding="utf-8")
    err_tbl = runner.invoke(main, ["status", "--path", str(repo)])
    assert err_tbl.exit_code == EXIT_RUNTIME_ERROR

    err_json = runner.invoke(main, ["status", "--json", "--path", str(repo)])
    assert err_json.exit_code == EXIT_RUNTIME_ERROR
    assert json.loads(err_json.output)["ok"] is False

    err_txt = runner.invoke(main, ["status", "-o", "txt", "--path", str(repo)])
    assert err_txt.exit_code == EXIT_RUNTIME_ERROR
    assert err_txt.output.startswith("ERROR\t")


def test_cli_status_product_mode_full_and_minimal(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "add",
                "analytics/summary",
                "--no-ingest",
                "--no-export",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )

    # Enrich analytics/summary with consumes + BI capability and resync
    summary_manifest = repo / "products" / "analytics" / "summary" / "data-product.yaml"
    summary_data = yaml.safe_load(summary_manifest.read_text(encoding="utf-8"))
    summary_data["consumes"] = ["billing/invoices.mart_invoices"]
    summary_data["capabilities"]["bi"] = {
        "provider": "streamlit",
        "title": "Analytics Summary",
        "port": 8502,
    }
    summary_manifest.write_text(yaml.safe_dump(summary_data, sort_keys=False), encoding="utf-8")
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0

    # Add local DuckDB, schemas/raw.yaml, and .dlt/secrets.toml for billing/invoices
    billing_dir = repo / "products" / "billing" / "invoices"
    (billing_dir / "local_data").mkdir(parents=True, exist_ok=True)
    (billing_dir / "local_data" / "warehouse.duckdb").write_bytes(b"duckdb-stub")
    (billing_dir / "schemas").mkdir(parents=True, exist_ok=True)
    (billing_dir / "schemas" / "raw.yaml").write_text(
        yaml.safe_dump({"schema": "raw_billing_invoices", "tables": {"invoices": {"id": "TEXT"}}}),
        encoding="utf-8",
    )
    (billing_dir / ".dlt" / "secrets.toml").write_text("api_key = 'secret'\n", encoding="utf-8")
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0

    # Product status table/json/txt on billing/invoices
    res_b_tbl = runner.invoke(main, ["status", "billing/invoices", "--path", str(repo)])
    assert res_b_tbl.exit_code == 0, res_b_tbl.output
    assert "dpf status — billing/invoices" in res_b_tbl.output
    assert "11 bytes" in res_b_tbl.output
    assert "captured" in res_b_tbl.output

    res_b_json = runner.invoke(main, ["status", "billing/invoices", "--json", "--path", str(repo)])
    assert res_b_json.exit_code == 0
    b_data = json.loads(res_b_json.output)
    assert b_data["ok"] is True
    assert b_data["product"] == "billing/invoices"
    assert b_data["local_state"]["duckdb_exists"] is True
    assert b_data["local_state"]["duckdb_size_bytes"] == 11
    assert b_data["local_state"]["raw_schema_captured"] is True
    assert b_data["local_state"]["secrets_file_present"] is True
    assert b_data["capabilities"]["bi"] is None

    res_b_txt = runner.invoke(
        main, ["status", "billing/invoices", "-o", "txt", "--path", str(repo)]
    )
    assert res_b_txt.exit_code == 0
    assert "product\tbilling/invoices" in res_b_txt.output
    assert "duckdb_exists\ttrue" in res_b_txt.output

    # Product status on analytics/summary (BI + consumes, no ingest/export, no local duckdb)
    res_s_tbl = runner.invoke(main, ["status", "analytics/summary", "--path", str(repo)])
    assert res_s_tbl.exit_code == 0, res_s_tbl.output
    assert "bi:streamlit (port 8502)" in res_s_tbl.output
    assert "billing/invoices.mart_invoices" in res_s_tbl.output

    s_info = collect_product_info(repo, "analytics/summary")
    assert s_info["capabilities"]["ingestion"] is None
    assert s_info["capabilities"]["export"] is None
    assert s_info["capabilities"]["bi"]["port"] == 8502
    assert s_info["consumed_marts"] == [
        {"schema_name": "billing_invoices", "name": "mart_invoices"}
    ]

    # Introduce drift + eject branch check
    pipe = billing_dir / "ingest" / "pipeline.py"
    pipe.write_text(pipe.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")
    drifted_info = collect_product_info(repo, "billing/invoices")
    assert drifted_info["files"]["drift_count"] == 1
    res_drifted_tbl = runner.invoke(main, ["status", "billing/invoices", "--path", str(repo)])
    assert res_drifted_tbl.exit_code == 0
    assert "drift=1" in res_drifted_tbl.output

    # Ejected product table render
    assert (
        runner.invoke(
            main, ["product", "eject", "analytics/summary", "--path", str(repo)]
        ).exit_code
        == 0
    )
    res_ej = runner.invoke(main, ["status", "analytics/summary", "--path", str(repo)])
    assert res_ej.exit_code == 0
    assert "ejected" in res_ej.output

    # Missing product
    missing = runner.invoke(main, ["status", "missing/product", "--json", "--path", str(repo)])
    assert missing.exit_code == EXIT_RUNTIME_ERROR
    assert json.loads(missing.output)["ok"] is False


def test_doctor_uninitialized_scopes_and_invalid_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    _mock_passing_doctor(monkeypatch)

    # Uninitialized workspace without product -> warn (exit 0)
    res_ok = runner.invoke(main, ["doctor", "--full", "--path", str(empty_dir)])
    assert res_ok.exit_code == 0, res_ok.output
    assert "Diagnostics passed" in res_ok.output
    assert "dpf doctor — environment" in res_ok.output
    assert "WARN" in res_ok.output

    res_json = runner.invoke(main, ["doctor", "--json", "--path", str(empty_dir)])
    assert res_json.exit_code == 0
    parsed = json.loads(res_json.output)
    assert parsed["ok"] is True
    assert "environment" not in parsed

    # --scope toolchain skips workspace checks
    res_tc = runner.invoke(
        main, ["doctor", "--scope", "toolchain", "--json", "--path", str(empty_dir)]
    )
    assert res_tc.exit_code == 0
    tc_data = json.loads(res_tc.output)
    assert all(c["category"] == "toolchain" for c in tc_data["checks"])

    # --scope product without PRODUCT fails cleanly
    res_scope_err = runner.invoke(
        main, ["doctor", "--scope", "product", "--json", "--path", str(empty_dir)]
    )
    assert res_scope_err.exit_code == EXIT_RUNTIME_ERROR
    assert json.loads(res_scope_err.output)["ok"] is False

    # Uninitialized workspace WITH product -> fail (exit 1)
    res_fail_prod = runner.invoke(main, ["doctor", "billing/invoices", "--path", str(empty_dir)])
    assert res_fail_prod.exit_code == EXIT_RUNTIME_ERROR
    assert "Diagnostics found 1 failure(s)" in res_fail_prod.output

    # Invalid platform.yaml
    (empty_dir / "platform.yaml").write_text("bad: true\n", encoding="utf-8")
    rep_bad_plat = collect_doctor_report(empty_dir)
    assert rep_bad_plat.ok is False
    assert rep_bad_plat.exit_code == EXIT_RUNTIME_ERROR
    assert any(c.name == "platform.yaml" and c.status == "fail" for c in rep_bad_plat.checks)

    # Valid platform.yaml + invalid data-product.yaml
    assert runner.invoke(main, ["init", "acme", "--path", str(tmp_path / "repo")]).exit_code == 0
    bad_prod = tmp_path / "repo" / "products" / "billing" / "bad"
    bad_prod.mkdir(parents=True)
    (bad_prod / "data-product.yaml").write_text("invalid: yaml\n", encoding="utf-8")
    rep_bad_dp = collect_doctor_report(tmp_path / "repo")
    assert rep_bad_dp.ok is False
    assert any(c.name == "manifests" and c.status == "fail" for c in rep_bad_dp.checks)


def test_doctor_healthy_failing_and_product_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )
    _init_git_repo(repo, commit=True)

    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_py = venv_bin / "python"
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
    prod_venv_bin = repo / "products" / "billing" / "invoices" / ".venv" / "bin"
    prod_venv_bin.mkdir(parents=True)
    (prod_venv_bin / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    sqlmesh_bin = prod_venv_bin / "sqlmesh"
    sqlmesh_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    _mock_passing_doctor(monkeypatch, venv_py=venv_py)
    monkeypatch.setenv("DPF_ENV", "local")
    monkeypatch.setenv("DPF_API_TOKEN", "top-secret-value")

    # Healthy workspace doctor with --full in table, workspace scope, and txt
    res_ws_tbl = runner.invoke(main, ["doctor", "--full", "--path", str(repo)])
    assert res_ws_tbl.exit_code == 0, res_ws_tbl.output
    assert "Diagnostics passed" in res_ws_tbl.output
    assert "DPF_API_TOKEN=<redacted>" in res_ws_tbl.output
    assert "top-secret-value" not in res_ws_tbl.output

    res_ws_txt = runner.invoke(
        main, ["doctor", "--scope", "workspace", "-o", "txt", "--path", str(repo)]
    )
    assert res_ws_txt.exit_code == 0
    assert "OK\tworkspace\tpolicies\t" in res_ws_txt.output
    assert "toolchain" not in res_ws_txt.output

    # Product doctor before DuckDB/raw.yaml/secrets exist -> warns but passes
    res_p_warn = runner.invoke(
        main,
        ["doctor", "billing/invoices", "--scope", "product", "--json", "--path", str(repo)],
    )
    assert res_p_warn.exit_code == 0, res_p_warn.output
    p_warn_data = json.loads(res_p_warn.output)
    assert p_warn_data["ok"] is True
    assert p_warn_data["scope"] == "product"
    assert p_warn_data["product"]["product"] == "billing/invoices"
    statuses = {c["name"]: c["status"] for c in p_warn_data["checks"]}
    assert statuses["local duckdb"] == "warn"
    assert statuses["raw schema"] == "warn"
    assert statuses["dlt secrets"] == "warn"
    assert statuses["transform binary"] == "ok"
    assert "policies" not in statuses

    # Populate DuckDB, raw.yaml, and secrets.toml -> all product checks OK and secret never leaked
    billing_dir = repo / "products" / "billing" / "invoices"
    (billing_dir / "local_data").mkdir(parents=True, exist_ok=True)
    (billing_dir / "local_data" / "warehouse.duckdb").write_bytes(b"db")
    (billing_dir / "schemas").mkdir(parents=True, exist_ok=True)
    (billing_dir / "schemas" / "raw.yaml").write_text(
        yaml.safe_dump({"schema": "raw_billing_invoices", "tables": {"invoices": {"id": "TEXT"}}}),
        encoding="utf-8",
    )
    (billing_dir / ".dlt" / "secrets.toml").write_text(
        "secret_password = 'never-leak-this'\n", encoding="utf-8"
    )
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    res_p_ok = runner.invoke(
        main, ["doctor", "billing/invoices", "--full", "--json", "--path", str(repo)]
    )
    assert res_p_ok.exit_code == 0
    assert "never-leak-this" not in res_p_ok.output
    p_ok_data = json.loads(res_p_ok.output)
    assert {"environment", "env_vars", "git"}.issubset(p_ok_data)
    p_ok_statuses = {c["name"]: c["status"] for c in p_ok_data["checks"]}
    assert p_ok_statuses["local duckdb"] == "ok"
    assert p_ok_statuses["raw schema"] == "ok"
    assert p_ok_statuses["dlt secrets"] == "ok"

    # Missing transform binary -> FAIL (exit 1)
    sqlmesh_bin.unlink()
    res_bin_fail = runner.invoke(
        main, ["doctor", "billing/invoices", "-o", "txt", "--path", str(repo)]
    )
    assert res_bin_fail.exit_code == EXIT_RUNTIME_ERROR
    assert "FAIL\tproduct\ttransform binary\t" in res_bin_fail.output

    # Missing product -> FAIL (exit 1)
    res_missing_p = runner.invoke(main, ["doctor", "missing/item", "--json", "--path", str(repo)])
    assert res_missing_p.exit_code == EXIT_RUNTIME_ERROR
    p_miss_data = json.loads(res_missing_p.output)
    assert "product" not in p_miss_data
    assert any(
        c["name"] == "product:missing/item" and c["status"] == "fail"
        for c in p_miss_data["checks"]
    )

    # Policy violation + drift + orphan in workspace doctor -> exit code 2
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["policies"]["allowedExportDestinations"] = ["s3"]
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    pipe = billing_dir / "ingest" / "pipeline.py"
    pipe.write_text(pipe.read_text(encoding="utf-8") + "\n# manual edit\n", encoding="utf-8")

    orphan = repo / "products" / "billing" / "invoices" / "stale_managed.py"
    orphan.write_text(
        "# DO NOT EDIT - Managed by dpf (sha256:" + "0" * 64 + ")\nprint('stale')\n",
        encoding="utf-8",
    )

    rep_dirty = collect_doctor_report(repo)
    assert rep_dirty.ok is False
    assert rep_dirty.exit_code == EXIT_VALIDATION_ERROR
    by_name = {c.name: c for c in rep_dirty.checks}
    assert by_name["policies"].status == "fail"
    assert by_name["managed drift"].status == "fail"
    assert by_name["orphaned files"].status == "warn"


def test_doctor_transform_only_product_and_status_platform_no_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(
            main,
            ["product", "add", "core/model", "--no-ingest", "--no-export", "--path", str(repo)],
        ).exit_code
        == 0
    )

    # Disable all boolean policies to cover "Policies: none" render branch
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["policies"] = {
        "requireOwner": False,
        "requireDomainTag": False,
        "enforceManagedCheckInCI": False,
        "requireMartContracts": False,
        "manageRootPyproject": False,
        "manageGitignore": False,
        "generateCiWorkflow": False,
        "generateProductWorkflows": False,
        "generateCodeowners": False,
        "generateDagster": False,
        "generateCatalog": False,
        "requireMergePrimaryKey": False,
    }
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0

    res_info = runner.invoke(main, ["status", "--platform", "--path", str(repo)])
    assert res_info.exit_code == 0, res_info.output
    assert "none" in res_info.output

    # Enable fitnessFunctions + new policy toggles and verify status --platform rendering
    plat["policies"].update(
        {
            "fitnessFunctions": {"enabled": True, "failUnder": 85},
            "allowCustomIngestion": False,
            "maxConsumesDepth": 2,
            "enforceConsumerSeparation": True,
        }
    )
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    res_info_ext = runner.invoke(main, ["status", "--platform", "--path", str(repo)])
    assert res_info_ext.exit_code == 0, res_info_ext.output
    assert "fitness_functions(fail_under=85)" in res_info_ext.output
    assert "allow_custom_ingestion=false" in res_info_ext.output
    assert "max_consumes_depth=2" in res_info_ext.output
    assert "enforce_consumer_separation" in res_info_ext.output

    # Also cover fitnessFunctions enabled without failUnder
    plat["policies"]["fitnessFunctions"] = {"enabled": True}
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    res_info_nofail = runner.invoke(main, ["status", "--platform", "--path", str(repo)])
    assert res_info_nofail.exit_code == 0, res_info_nofail.output
    assert "fitness_functions" in res_info_nofail.output
    assert "fail_under=" not in res_info_nofail.output

    # Test doctor with custom transform provider not in _TRANSFORM_BINARIES & no .venv
    _mock_passing_doctor(monkeypatch)
    rep = collect_doctor_report(repo, product_id="core/model")
    names = {c.name for c in rep.checks}
    assert "raw schema" not in names
    assert "dlt secrets" not in names
    assert "transform binary" not in names
