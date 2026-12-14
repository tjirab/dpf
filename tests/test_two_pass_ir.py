from __future__ import annotations

from pathlib import Path

from dpf.engine import resolve_workspace
from dpf.ir import WorkspaceIR
from dpf.models import DataProduct, LoadedProduct, PlatformConfig, PlatformMetadata


def test_two_pass_ir_wires_ingestion_to_sqlmesh_and_composite_audits() -> None:
    platform = PlatformConfig(metadata=PlatformMetadata(name="acme"))
    dp = DataProduct.model_validate(
        {
            "metadata": {
                "name": "invoices",
                "domain": "billing",
                "owner": "billing@acme.com",
                "tags": ["tier-1"],
            },
            "capabilities": {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": "stripe", "resources": ["invoices", "customers"]},
                    "schedule": "0 * * * *",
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
                "export": {
                    "provider": "dlt",
                    "targets": [{"name": "finance-bucket", "fromMart": "mart_monthly_revenue"}],
                },
            },
        }
    )

    wir, specs = resolve_workspace(
        platform,
        [LoadedProduct(manifest=dp, path=Path("products/billing/invoices"))],
    )
    assert len(wir.products) == 1
    pir = wir.products[0]
    assert pir.exposed_datasets[0].schema_name == "raw_billing_invoices"
    assert pir.exposed_datasets[0].table_names == ["invoices", "customers"]
    assert pir.exposed_marts[0].name == "mart_monthly_revenue"

    by_path = {s.relative_path.as_posix(): s for s in specs}
    ext_models = by_path["products/billing/invoices/transform/external_models.yaml"].content
    assert "raw_billing_invoices.invoices" in ext_models
    assert "raw_billing_invoices.customers" in ext_models

    mart_sql = by_path[
        "products/billing/invoices/transform/models/marts/mart_monthly_revenue.sql"
    ].content
    assert "unique_combination_of_columns(columns := (month, currency))" in mart_sql
    assert "not_null(columns := (month, gross_revenue))" in mart_sql

    workflow = by_path[".github/workflows/product-billing-invoices.yml"].content
    assert 'cron: "0 * * * *"' in workflow


def test_custom_horizontal_workspace_provider_extension() -> None:
    class CodeownersWorkspaceProvider:
        name = "codeowners"

        def resolve(self, workspace_ir: WorkspaceIR):
            from dpf.ir import FileOwnership, FileSpec

            lines = [
                f"/{p.product_path.as_posix()}/ {p.manifest.metadata.owner}"
                for p in workspace_ir.products
            ]
            return [FileSpec(Path("CODEOWNERS"), "\n".join(lines), FileOwnership.MANAGED)]

    platform = PlatformConfig(metadata=PlatformMetadata(name="acme"))
    dp = DataProduct.model_validate(
        {
            "metadata": {
                "name": "orders",
                "domain": "sales",
                "owner": "@team-sales",
                "tags": ["core"],
            },
            "capabilities": {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": "orders", "resources": ["orders"]},
                }
            },
        }
    )

    _, specs = resolve_workspace(
        platform,
        [LoadedProduct(manifest=dp, path=Path("products/sales/orders"))],
        workspace_providers=[CodeownersWorkspaceProvider()],
    )
    assert any(
        s.relative_path == Path("CODEOWNERS") and "@team-sales" in s.content for s in specs
    )


def test_unmanaged_product_populates_ir_metadata_without_synthesizing_files() -> None:
    from dpf.providers.workspace import CodeownersWorkspaceProvider as BuiltinCodeowners

    platform = PlatformConfig(metadata=PlatformMetadata(name="acme"))
    dp = DataProduct.model_validate(
        {
            "managed": False,
            "metadata": {
                "name": "legacy_orders",
                "domain": "sales",
                "owner": "@team-sales",
                "tags": ["adopted"],
            },
            "capabilities": {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": "pg", "resources": ["orders"]},
                },
                "transformation": {
                    "provider": "dbt",
                    "marts": [
                        {
                            "name": "mart_orders",
                            "contract": {"uniqueKey": ["id"], "notNull": ["id"]},
                        }
                    ],
                },
            },
        }
    )

    ownerless = DataProduct.model_validate(
        {
            "managed": False,
            "metadata": {"name": "no_owner", "domain": "sales", "owner": "", "tags": ["adopted"]},
            "capabilities": {
                "transformation": {
                    "provider": "dbt",
                    "marts": [{"name": "mart_no_owner", "contract": {"uniqueKey": ["id"]}}],
                }
            },
        }
    )

    wir, specs = resolve_workspace(
        platform,
        [
            LoadedProduct(manifest=dp, path=Path(".")),
            LoadedProduct(manifest=ownerless, path=Path("sales/no_owner")),
        ],
        workspace_providers=[BuiltinCodeowners()],
    )
    pir = wir.products[0]
    assert pir.files == []
    assert pir.exposed_datasets[0].schema_name == "raw_sales_legacy_orders"
    assert pir.exposed_datasets[0].table_names == ["orders"]
    assert pir.exposed_marts[0].name == "mart_orders"
    assert pir.exposed_marts[0].product_path == "."
    assert any(
        s.relative_path == Path(".github/CODEOWNERS") and s.content == "* @team-sales"
        for s in specs
    )
