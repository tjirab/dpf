from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.engine import resolve_workspace
from dpf.ir import ExposedMart, ProductIR, collect_local_duckdb_attachments
from dpf.models import DataProduct, LoadedProduct, PlatformConfig
from dpf.runner import resolve_upstream_products, run_product_dev


def _write_manifest(root: Path, domain: str, name: str, payload: dict) -> None:
    product_dir = root / "products" / domain / name
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "data-product.yaml").write_text(
        yaml.safe_dump(payload, sort_keys=False),
        encoding="utf-8",
    )


def test_local_duckdb_attach_and_catalogs_for_dbt_and_sqlmesh(tmp_path: Path) -> None:
    platform = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "providers": {"transformation": {"allowed": ["sqlmesh", "dbt"], "default": "sqlmesh"}},
        }
    )

    upstream = DataProduct.model_validate(
        {
            "metadata": {
                "name": "invoices",
                "domain": "billing",
                "owner": "b@acme.com",
                "tags": ["core"],
            },
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [
                        {"name": "mart_a", "contract": {"uniqueKey": ["id"]}},
                        {"name": "mart_b", "contract": {"uniqueKey": ["id"]}},
                    ],
                }
            },
        }
    )
    dbt_consumer = DataProduct.model_validate(
        {
            "metadata": {
                "name": "rev",
                "domain": "fin",
                "owner": "f@acme.com",
                "tags": ["core"],
            },
            "consumes": ["billing/invoices.mart_a", "billing/invoices.mart_b"],
            "capabilities": {
                "transformation": {
                    "provider": "dbt",
                    "marts": [{"name": "mart_rev", "contract": {"uniqueKey": ["id"]}}],
                }
            },
        }
    )
    sqlmesh_consumer = DataProduct.model_validate(
        {
            "metadata": {
                "name": "kpis",
                "domain": "exec",
                "owner": "e@acme.com",
                "tags": ["bi"],
            },
            "consumes": ["billing/invoices.mart_a"],
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_kpis", "contract": {"uniqueKey": ["id"]}}],
                }
            },
        }
    )

    # Helper skips empty product_path and deduplicates by schema
    pir_helper = ProductIR(
        manifest=dbt_consumer,
        product_path=Path("products/fin/rev"),
        consumed_marts=[
            ExposedMart(schema_name="no_path", name="mart_x", product_path=""),
            ExposedMart(
                schema_name="billing_invoices",
                name="mart_a",
                product_path="products/billing/invoices",
            ),
            ExposedMart(
                schema_name="billing_invoices",
                name="mart_b",
                product_path="products/billing/invoices",
            ),
        ],
    )
    attachments = collect_local_duckdb_attachments(pir_helper)
    assert len(attachments) == 1
    assert attachments[0]["alias"] == "up_billing_invoices"
    assert attachments[0]["env_var"] == "DPF_UPSTREAM_BILLING_INVOICES_DUCKDB"
    assert attachments[0]["rel_path"] == "../../../billing/invoices/local_data/warehouse.duckdb"

    _, specs = resolve_workspace(
        platform,
        [
            LoadedProduct(manifest=upstream, path=Path("products/billing/invoices")),
            LoadedProduct(manifest=dbt_consumer, path=Path("products/fin/rev")),
            LoadedProduct(manifest=sqlmesh_consumer, path=Path("products/exec/kpis")),
        ],
    )
    by_path = {s.relative_path.as_posix(): s.content for s in specs}

    # Upstream without consumes keeps database: and omits attach:
    up_cfg = by_path["products/billing/invoices/transform/config.yaml"]
    assert "database:" in up_cfg
    assert "catalogs:" not in up_cfg

    # dbt consumer emits attach: only once under local:
    dbt_profiles = by_path["products/fin/rev/transform/profiles.yml"]
    assert dbt_profiles.count("attach:") == 1
    assert "alias: up_billing_invoices" in dbt_profiles
    assert "read_only: true" in dbt_profiles
    assert "../../../billing/invoices/local_data/warehouse.duckdb" in dbt_profiles

    # SQLMesh consumer emits catalogs:
    sm_cfg = by_path["products/exec/kpis/transform/config.yaml"]
    assert "catalogs:" in sm_cfg
    assert "up_billing_invoices:" in sm_cfg
    assert "../../../billing/invoices/local_data/warehouse.duckdb" in sm_cfg


def test_resolve_upstream_products_chains_diamonds_missing_and_cycles() -> None:
    def _prod(domain: str, name: str, consumes: list[str]) -> LoadedProduct:
        dp = DataProduct.model_validate(
            {
                "metadata": {"name": name, "domain": domain, "owner": "a@b.c", "tags": ["t"]},
                "consumes": consumes,
                "capabilities": {
                    "transformation": {
                        "marts": [{"name": f"mart_{name}", "contract": {"uniqueKey": ["id"]}}]
                    }
                },
            }
        )
        return LoadedProduct(manifest=dp, path=Path("products") / domain / name)

    # Diamond + missing + cycle edge
    products = [
        _prod("a", "root", []),
        _prod("b", "left", ["a/root.mart_root"]),
        _prod("c", "right", ["a/root.mart_root", "missing/x.mart_x"]),
        _prod("d", "leaf", ["b/left.mart_left", "c/right.mart_right"]),
        _prod("e", "cyc1", ["e/cyc2.mart_cyc2"]),
        _prod("e", "cyc2", ["e/cyc1.mart_cyc1"]),
    ]
    order = resolve_upstream_products(products, "d/leaf")
    assert order[0] == "a/root"
    assert set(order) == {"a/root", "b/left", "c/right"}
    assert resolve_upstream_products(products, "e/cyc1") == ["e/cyc2"]


def test_dev_with_upstream_runs_topological_order_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    _write_manifest(
        repo,
        "billing",
        "invoices",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {"name": "invoices", "domain": "billing", "owner": "a@b", "tags": ["t"]},
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_invoices", "contract": {"uniqueKey": ["id"]}}],
                }
            },
        },
    )
    _write_manifest(
        repo,
        "analytics",
        "revenue",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {"name": "revenue", "domain": "analytics", "owner": "a@b", "tags": ["t"]},
            "consumes": ["billing/invoices.mart_invoices"],
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_revenue", "contract": {"uniqueKey": ["id"]}}],
                }
            },
        },
    )
    _write_manifest(
        repo,
        "exec",
        "kpis",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {"name": "kpis", "domain": "exec", "owner": "a@b", "tags": ["t"]},
            "consumes": ["analytics/revenue.mart_revenue"],
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_kpis", "contract": {"uniqueKey": ["id"]}}],
                },
                "export": {
                    "provider": "dlt",
                    "targets": [{"name": "out", "fromMart": "mart_kpis"}],
                },
            },
        },
    )
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0

    for rel_prod in ("billing/invoices", "analytics/revenue", "exec/kpis"):
        venv_py = repo / "products" / rel_prod / ".venv" / "bin" / "python"
        venv_py.parent.mkdir(parents=True, exist_ok=True)
        venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

    commands: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if len(cmd) >= 3 and cmd[1] == "-c" and "importlib.metadata" in cmd[2]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
        commands.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_run)

    res = run_product_dev(repo, "exec/kpis", with_upstream=True)
    step_names = [s.name for s in res.steps]
    assert step_names == [
        "[billing/invoices] SQLMesh tests",
        "[billing/invoices] SQLMesh plan & audits",
        "[analytics/revenue] SQLMesh tests",
        "[analytics/revenue] SQLMesh plan & audits",
        "SQLMesh tests",
        "SQLMesh plan & audits",
        "Export (dlt)",
    ]

    cli_res = runner.invoke(main, ["dev", "exec/kpis", "--with-upstream", "--path", str(repo)])
    assert cli_res.exit_code == 0, cli_res.output
    assert "[billing/invoices] SQLMesh tests" in cli_res.output
    assert "[analytics/revenue] SQLMesh plan & audits" in cli_res.output
