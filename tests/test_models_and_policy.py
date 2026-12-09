from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from dpf.models import (
    DataProduct,
    LoadedProduct,
    PlatformConfig,
    PlatformMetadata,
    discover_products,
    load_platform_config,
)
from dpf.policy import validate_workspace


def _make_product(
    domain: str = "billing",
    name: str = "invoices",
    *,
    owner: str = "team-billing@acme.com",
    tags: list[str] | None = None,
    marts: list[dict] | None = None,
    export_mart: str = "mart_invoices",
) -> DataProduct:
    return DataProduct.model_validate(
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": name,
                "domain": domain,
                "owner": owner,
                "tags": ["finance"] if tags is None else tags,
            },
            "capabilities": {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": "stripe", "resources": ["invoices"]},
                },
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": (
                        [{"name": "mart_invoices", "contract": {"uniqueKey": ["id"]}}]
                        if marts is None
                        else marts
                    ),
                },
                "export": {
                    "provider": "dlt",
                    "targets": [{"name": "bucket", "fromMart": export_mart}],
                },
            },
        }
    )


def test_discover_products_rejects_mismatched_directory(tmp_path: Path) -> None:
    (tmp_path / "platform.yaml").write_text(
        yaml.safe_dump({"metadata": {"name": "acme"}}), encoding="utf-8"
    )
    wrong_dir = tmp_path / "products" / "sales" / "invoices"
    wrong_dir.mkdir(parents=True)
    (wrong_dir / "data-product.yaml").write_text(
        yaml.safe_dump(_make_product(domain="billing", name="invoices").model_dump(by_alias=True)),
        encoding="utf-8",
    )

    platform = load_platform_config(tmp_path)
    assert platform.metadata.name == "acme"
    with pytest.raises(ValueError, match="does not match metadata"):
        discover_products(tmp_path)


def test_policy_violations_caught() -> None:
    platform = PlatformConfig(metadata=PlatformMetadata(name="acme"))
    bad = _make_product(
        owner="",
        tags=[],
        marts=[{"name": "mart_invoices", "contract": {"uniqueKey": [], "notNull": []}}],
        export_mart="missing_mart",
    )
    violations = validate_workspace(
        platform, [LoadedProduct(manifest=bad, path=Path("products/billing/invoices"))]
    )
    messages = [v.message for v in violations]
    assert any("metadata.owner is required" in m for m in messages)
    assert any("metadata.tags" in m for m in messages)
    assert any("must declare uniqueKey or notNull" in m for m in messages)
    assert any("unknown mart 'missing_mart'" in m for m in messages)


def test_provider_allowlist_violation() -> None:
    platform = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "providers": {"ingestion": {"allowed": ["dlt"], "default": "dlt"}},
        }
    )
    bad = DataProduct.model_validate(
        {
            "metadata": {"name": "orders", "domain": "sales", "owner": "a@b.c", "tags": ["core"]},
            "capabilities": {
                "ingestion": {
                    "provider": "airbyte",
                    "source": {"name": "pg", "resources": ["orders"]},
                }
            },
        }
    )
    violations = validate_workspace(
        platform, [LoadedProduct(manifest=bad, path=Path("products/sales/orders"))]
    )
    assert any("not in allowed list" in v.message for v in violations)
