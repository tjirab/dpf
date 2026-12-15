from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.affected import compute_affected_products
from dpf.cli import main
from dpf.engine import resolve_workspace
from dpf.ir import mart_contract_columns
from dpf.models import (
    DataProduct,
    LoadedProduct,
    MartContract,
    PlatformConfig,
    PlatformMetadata,
    PlatformPolicies,
    parse_consume_ref,
)
from dpf.policy import validate_workspace


def _write_manifest(root: Path, domain: str, name: str, payload: dict) -> Path:
    product_dir = root / "products" / domain / name
    product_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = product_dir / "data-product.yaml"
    manifest_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return manifest_path


def test_parse_consume_ref_and_manifest_validation() -> None:
    assert parse_consume_ref(" billing/invoices.mart_revenue ") == (
        "billing/invoices",
        "mart_revenue",
    )
    with pytest.raises(ValueError, match="Invalid consumes reference"):
        parse_consume_ref("billing/invoices")

    with pytest.raises(ValueError, match="Invalid consumes reference"):
        DataProduct.model_validate(
            {
                "metadata": {
                    "name": "kpi",
                    "domain": "analytics",
                    "owner": "a@b.com",
                    "tags": ["c"],
                },
                "consumes": ["Bad/Ref.mart"],
                "capabilities": {"transformation": {"marts": [{"name": "mart_kpi"}]}},
            }
        )


def test_policy_validates_consumes_existence_self_ref_and_cycles() -> None:
    platform = PlatformConfig(
        metadata=PlatformMetadata(name="acme"),
        policies=PlatformPolicies(require_mart_contracts=False),
    )

    def _dp(
        domain: str, name: str, consumes: list[str], marts: list[str] | None = None
    ) -> LoadedProduct:
        caps: dict = (
            {"transformation": {"provider": "sqlmesh", "marts": [{"name": m} for m in marts]}}
            if marts is not None
            else {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": name, "resources": [name]},
                }
            }
        )
        manifest = DataProduct.model_validate(
            {
                "metadata": {"name": name, "domain": domain, "owner": "a@b.com", "tags": ["core"]},
                "consumes": consumes,
                "capabilities": caps,
            }
        )
        return LoadedProduct(manifest=manifest, path=Path("products") / domain / name)

    # Self-consume, missing product, missing mart (ingestion-only upstream), and cycle
    items = [
        _dp(
            "a",
            "one",
            ["a/one.mart_one", "missing/prod.mart_x", "c/three.mart_none"],
            ["mart_one"],
        ),
        _dp("b", "two", ["d/four.mart_four", "d/four.mart_missing"], ["mart_two"]),
        _dp("c", "three", [], None),
        _dp("d", "four", ["b/two.mart_two"], ["mart_four"]),
        _dp("e", "five", ["d/four.mart_four", "d/four.mart_four"], ["mart_five"]),
    ]
    violations = validate_workspace(platform, items)
    messages = [(v.scope, v.message) for v in violations]

    assert ("a/one", "Product cannot consume itself ('a/one.mart_one')") in messages
    assert (
        "a/one",
        "Consumed product 'missing/prod' in 'missing/prod.mart_x' does not exist",
    ) in messages
    assert ("a/one", "Consumed mart 'c/three.mart_none' not found in 'c/three'") in messages
    assert ("b/two", "Consumed mart 'd/four.mart_missing' not found in 'd/four'") in messages
    assert any(
        scope in {"b/two", "d/four"} and "Circular consumes dependency detected" in msg
        for scope, msg in messages
    )


def test_two_pass_ir_wires_consumed_marts_in_topological_order_and_cli_check(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    # Consumer sorts alphabetically BEFORE producer ("analytics" < "billing")
    _write_manifest(
        repo,
        "analytics",
        "revenue",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": "revenue",
                "domain": "analytics",
                "owner": "analytics@acme.com",
                "tags": ["bi"],
            },
            "consumes": [
                "billing/invoices.mart_monthly_revenue",
                "billing/invoices.mart_monthly_revenue",
                "legacy/orders.mart_orders",
            ],
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [
                        {
                            "name": "mart_revenue_summary",
                            "contract": {"uniqueKey": ["month"], "notNull": ["month"]},
                        }
                    ],
                }
            },
        },
    )
    _write_manifest(
        repo,
        "billing",
        "invoices",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": "invoices",
                "domain": "billing",
                "owner": "billing@acme.com",
                "tags": ["core"],
            },
            "capabilities": {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": "stripe", "resources": ["invoices"]},
                },
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [
                        {
                            "name": "mart_monthly_revenue",
                            "contract": {
                                "uniqueKey": ["month", "currency"],
                                "notNull": ["month", "gross_revenue"],
                            },
                        }
                    ],
                },
            },
        },
    )
    # Unmanaged (ejected) upstream product still provides mart metadata to consumers
    _write_manifest(
        repo,
        "legacy",
        "orders",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "managed": False,
            "metadata": {
                "name": "orders",
                "domain": "legacy",
                "owner": "legacy@acme.com",
                "tags": ["legacy"],
            },
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [
                        {
                            "name": "mart_orders",
                            "contract": {"uniqueKey": ["order_id"], "notNull": ["order_id"]},
                        }
                    ],
                }
            },
        },
    )

    sync_res = runner.invoke(main, ["sync", "--path", str(repo)])
    assert sync_res.exit_code == 0, sync_res.output
    check_res = runner.invoke(main, ["check", "--path", str(repo)])
    assert check_res.exit_code == 0, check_res.output

    ext_path = (
        repo / "products" / "analytics" / "revenue" / "transform" / "external_models.yaml"
    )
    ext_models = yaml.safe_load(ext_path.read_text(encoding="utf-8"))
    ext_by_name = {item["name"]: item["columns"] for item in ext_models}
    assert ext_by_name["billing_invoices.mart_monthly_revenue"] == {
        "month": "TEXT",
        "currency": "TEXT",
        "gross_revenue": "TEXT",
    }
    assert ext_by_name["legacy_orders.mart_orders"] == {"order_id": "TEXT"}

    mart_sql = (
        repo
        / "products"
        / "analytics"
        / "revenue"
        / "transform"
        / "models"
        / "marts"
        / "mart_revenue_summary.sql"
    ).read_text(encoding="utf-8")
    assert "FROM billing_invoices.mart_monthly_revenue" in mart_sql
    assert "month," in mart_sql

    mart_test = yaml.safe_load(
        (
            repo
            / "products"
            / "analytics"
            / "revenue"
            / "transform"
            / "tests"
            / "test_mart_revenue_summary.yaml"
        ).read_text(encoding="utf-8")
    )
    assert (
        "billing_invoices.mart_monthly_revenue"
        in mart_test["test_mart_revenue_summary"]["inputs"]
    )


def test_resolve_workspace_handles_missing_upstream_and_empty_contract() -> None:
    assert mart_contract_columns(MartContract()) == {"id": "TEXT", "sample_value": "BIGINT"}

    platform = PlatformConfig(metadata=PlatformMetadata(name="acme"))
    dp_a = DataProduct.model_validate(
        {
            "metadata": {"name": "a", "domain": "d", "owner": "o@x", "tags": ["t"]},
            "consumes": ["d/b.mart_b", "missing/x.mart_x"],
            "capabilities": {"transformation": {"marts": [{"name": "mart_a"}]}},
        }
    )
    dp_b = DataProduct.model_validate(
        {
            "metadata": {"name": "b", "domain": "d", "owner": "o@x", "tags": ["t"]},
            "consumes": ["d/a.mart_a"],
            "capabilities": {"transformation": {"marts": [{"name": "mart_b"}]}},
        }
    )
    wir, _ = resolve_workspace(
        platform,
        [
            LoadedProduct(manifest=dp_a, path=Path("products/d/a")),
            LoadedProduct(manifest=dp_b, path=Path("products/d/b")),
        ],
    )
    assert len(wir.products) == 2


def test_affected_propagates_transitively_across_consumes(tmp_path: Path) -> None:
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
            "metadata": {
                "name": "invoices",
                "domain": "billing",
                "owner": "a@b.com",
                "tags": ["t"],
            },
            "capabilities": {
                "transformation": {
                    "marts": [{"name": "mart_invoices", "contract": {"uniqueKey": ["id"]}}]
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
            "metadata": {
                "name": "revenue",
                "domain": "analytics",
                "owner": "a@b.com",
                "tags": ["t"],
            },
            "consumes": ["billing/invoices.mart_invoices"],
            "capabilities": {
                "transformation": {
                    "marts": [{"name": "mart_revenue", "contract": {"uniqueKey": ["id"]}}]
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
            "metadata": {"name": "kpis", "domain": "exec", "owner": "a@b.com", "tags": ["t"]},
            "consumes": ["analytics/revenue.mart_revenue"],
            "capabilities": {
                "transformation": {
                    "marts": [{"name": "mart_kpis", "contract": {"uniqueKey": ["id"]}}]
                }
            },
        },
    )

    assert compute_affected_products(
        repo,
        changed_files=["products/billing/invoices/transform/models/marts/mart_invoices.sql"],
    ) == ["analytics/revenue", "billing/invoices", "exec/kpis"]

    assert compute_affected_products(
        repo,
        changed_files=["products/analytics/revenue/data-product.yaml"],
    ) == ["analytics/revenue", "exec/kpis"]

    res = runner.invoke(
        main,
        [
            "affected",
            "--path",
            str(repo),
            "--changed-file",
            "products/exec/kpis/data-product.yaml",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.output) == {"ok": True, "products": ["exec/kpis"]}
