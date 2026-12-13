"""Horizontal Pass 2 extension providers (Dagster orchestrator bridge & static catalog)."""

from __future__ import annotations

from pathlib import Path

import yaml

from dpf.ir import FileOwnership, FileSpec, WorkspaceIR
from dpf.models import parse_consume_ref
from dpf.templates import render_template


class DagsterWorkspaceProvider:
    """Horizontal orchestrator bridge generating Dagster asset & schedule definitions."""

    name = "dagster"

    def resolve(self, workspace_ir: WorkspaceIR) -> list[FileSpec]:
        if not workspace_ir.platform.policies.generate_dagster:
            return []

        product_specs: list[str] = []
        for product in workspace_ir.products:
            dp = product.manifest
            if not dp.managed:
                continue
            caps = dp.capabilities
            depends_on: list[str] = []
            for ref in dp.consumes:
                upstream_id, _ = parse_consume_ref(ref)
                upstream_slug = upstream_id.replace("/", "_")
                if upstream_slug not in depends_on:
                    depends_on.append(upstream_slug)
            product_specs.append(
                repr(
                    {
                        "qualified_id": dp.qualified_id,
                        "slug": dp.slug,
                        "product_path": product.product_path.as_posix(),
                        "schedule": caps.ingestion.schedule if caps.ingestion else None,
                        "depends_on": depends_on,
                        "has_ingestion": caps.ingestion is not None,
                        "has_transformation": caps.transformation is not None,
                        "transformation_provider": (
                            caps.transformation.provider if caps.transformation else None
                        ),
                        "has_export": caps.export is not None,
                        "has_bi": caps.bi is not None,
                        "has_api": caps.api is not None,
                    }
                )
            )

        return [
            FileSpec(
                relative_path=Path("orchestration/dagster_definitions.py"),
                content=render_template(
                    "workspace/dagster_definitions.py.j2",
                    platform_name=workspace_ir.platform.metadata.name,
                    products=product_specs,
                ),
                ownership=FileOwnership.MANAGED,
            )
        ]


class CatalogWorkspaceProvider:
    """Horizontal governance provider generating static lineage and contract catalog docs."""

    name = "catalog"

    def resolve(self, workspace_ir: WorkspaceIR) -> list[FileSpec]:
        if not workspace_ir.platform.policies.generate_catalog:
            return []

        products_payload: list[dict[str, object]] = []
        lineage_edges: list[dict[str, str]] = []

        for product in workspace_ir.products:
            dp = product.manifest
            caps = dp.capabilities
            cap_names = [
                name
                for name, enabled in (
                    ("ingestion", caps.ingestion is not None),
                    ("transformation", caps.transformation is not None),
                    ("export", caps.export is not None),
                    ("bi", caps.bi is not None),
                    ("api", caps.api is not None),
                )
                if enabled
            ]
            marts = [
                {
                    "schema": m.schema_name,
                    "name": m.name,
                    "unique_key": m.unique_key,
                    "not_null": m.not_null,
                }
                for m in product.exposed_marts
            ]
            products_payload.append(
                {
                    "id": dp.qualified_id,
                    "owner": dp.metadata.owner,
                    "tags": list(dp.metadata.tags),
                    "managed": dp.managed,
                    "capabilities": cap_names,
                    "consumes": list(dp.consumes),
                    "marts": marts,
                }
            )
            for ref in dp.consumes:
                upstream_id, mart_name = parse_consume_ref(ref)
                lineage_edges.append(
                    {
                        "from": upstream_id,
                        "to": dp.qualified_id,
                        "mart": mart_name,
                    }
                )

        catalog_doc = {
            "platform": {
                "name": workspace_ir.platform.metadata.name,
                "prod_engine": workspace_ir.platform.defaults.prod_engine,
            },
            "products": products_payload,
            "lineage": lineage_edges,
        }
        catalog_md = render_template(
            "workspace/catalog.md.j2",
            platform_name=workspace_ir.platform.metadata.name,
            prod_engine=workspace_ir.platform.defaults.prod_engine,
            products=products_payload,
            lineage=lineage_edges,
        )

        return [
            FileSpec(
                relative_path=Path("catalog/catalog.yaml"),
                content=yaml.safe_dump(catalog_doc, sort_keys=False),
                ownership=FileOwnership.MANAGED,
            ),
            FileSpec(
                relative_path=Path("catalog/CATALOG.md"),
                content=catalog_md,
                ownership=FileOwnership.MANAGED,
            ),
        ]
