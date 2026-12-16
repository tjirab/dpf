from __future__ import annotations

import ast
import json
import tomllib
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.runner import capture_raw_schemas, find_product, run_product_dev


def test_captured_raw_schema_wires_into_external_models_and_check_passes(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

    raw_schema_file = repo / "products" / "billing" / "invoices" / "schemas" / "raw.yaml"
    raw_schema_file.parent.mkdir(parents=True, exist_ok=True)
    raw_schema_file.write_text(
        yaml.safe_dump(
            {
                "schema": "raw_billing_invoices",
                "tables": {
                    "invoices": {
                        "id": "TEXT",
                        "amount_cents": "BIGINT",
                        "issued_at": "TIMESTAMPTZ",
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    res = runner.invoke(main, ["sync", "--path", str(repo)])
    assert res.exit_code == 0, res.output

    ext_models = (
        repo / "products" / "billing" / "invoices" / "transform" / "external_models.yaml"
    ).read_text(encoding="utf-8")
    assert "amount_cents: BIGINT" in ext_models
    assert "issued_at: TIMESTAMPTZ" in ext_models

    assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0


def test_verified_source_synthesizes_valid_python_without_custom_source(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    product_dir = repo / "products" / "crm" / "contacts"
    product_dir.mkdir(parents=True)
    (product_dir / "data-product.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "dpf.dev/v1alpha1",
                "kind": "DataProduct",
                "metadata": {
                    "name": "contacts",
                    "domain": "crm",
                    "owner": "crm@acme.com",
                    "tags": ["growth"],
                },
                "capabilities": {
                    "ingestion": {
                        "provider": "dlt",
                        "source": {
                            "type": "verified",
                            "name": "hubspot",
                            "resources": ["contacts", "companies"],
                        },
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    res = runner.invoke(main, ["sync", "--path", str(repo)])
    assert res.exit_code == 0, res.output
    pipeline_py = product_dir / "ingest" / "pipeline.py"
    assert pipeline_py.is_file()
    assert not (product_dir / "ingest" / "source.py").exists()

    code = pipeline_py.read_text(encoding="utf-8")
    ast.parse(code, filename=str(pipeline_py))
    assert 'importlib.import_module("hubspot")' in code


def test_eject_strips_headers_and_allows_custom_edits(tmp_path: Path) -> None:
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

    res = runner.invoke(main, ["product", "eject", "billing/invoices", "--path", str(repo)])
    assert res.exit_code == 0, res.output

    ejected_pipeline = repo / "products" / "billing" / "invoices" / "ingest" / "pipeline.py"
    assert "DO NOT EDIT - Managed by dpf" not in ejected_pipeline.read_text(encoding="utf-8")

    # Hand-editing the ejected product no longer triggers drift errors
    ejected_pipeline.write_text(
        ejected_pipeline.read_text(encoding="utf-8") + "\n# custom logic\n",
        encoding="utf-8",
    )
    check_res = runner.invoke(main, ["check", "--path", str(repo)])
    assert check_res.exit_code == 0, check_res.output

    # Remaining managed product is still checked and its isolated pyproject.toml is preserved
    sales_toml = (repo / "products" / "sales" / "orders" / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    assert "dpf-sales-orders" in sales_toml
    root_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert root_toml["project"]["dependencies"] == []


def test_run_product_dev_and_capture_schema_orchestration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

    db_path = repo / "products" / "billing" / "invoices" / "local_data" / "warehouse.duckdb"
    calls: list[list[str]] = []

    class _DummyProc:
        def __init__(self, stdout: str = "") -> None:
            self.stdout = stdout

    def fake_run(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        if len(cmd) >= 2 and cmd[1] == "-c":
            return _DummyProc(
                stdout=json.dumps({"invoices": {"id": "VARCHAR", "total": "DOUBLE"}})
            )
        if str(cmd[1]).endswith("ingest/pipeline.py"):
            db_path.parent.mkdir(parents=True, exist_ok=True)
            db_path.write_text("stub", encoding="utf-8")
        return _DummyProc()

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_run)

    run_product_dev(repo, "billing/invoices", python_bin="/usr/bin/python3")

    assert any(c[1].endswith("ingest/pipeline.py") for c in calls)
    assert any(c[1] == "-c" for c in calls)
    assert any(c[0].endswith("sqlmesh") and "test" in c for c in calls)
    assert any(c[0].endswith("sqlmesh") and "plan" in c for c in calls)
    assert any(c[1].endswith("export/pipeline.py") for c in calls)

    ext_models = (
        repo / "products" / "billing" / "invoices" / "transform" / "external_models.yaml"
    ).read_text(encoding="utf-8")
    assert "total: DOUBLE" in ext_models

    # Also verify direct capture_raw_schemas helper
    item = find_product(repo, "billing/invoices")
    captured_path = capture_raw_schemas(repo, item, db_path, python_bin="/usr/bin/python3")
    assert captured_path.is_file()
    assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0
