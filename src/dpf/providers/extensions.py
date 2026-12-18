"""Horizontal Pass 2 extension providers (Dagster, Catalog, TFF, and Contract exporters)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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

        from dpf.explorer import build_catalog_payload, render_catalog_html_from_payload

        catalog_doc = build_catalog_payload(workspace_ir)
        products_payload = catalog_doc["products"]
        lineage_edges = catalog_doc["lineage"]
        catalog_md = render_template(
            "workspace/catalog.md.j2",
            platform_name=workspace_ir.platform.metadata.name,
            prod_engine=workspace_ir.platform.defaults.prod_engine,
            products=products_payload,
            lineage=lineage_edges,
        )
        catalog_html = render_catalog_html_from_payload(catalog_doc)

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
            FileSpec(
                relative_path=Path("catalog/index.html"),
                content=catalog_html,
                ownership=FileOwnership.MANAGED,
            ),
        ]


_TFF_SUPPORTED_ENGINES = frozenset({"sqlmesh", "dbt", "dataform"})


class TffWorkspaceProvider:
    """Horizontal governance provider generating tff fitness_functions.yaml per transform."""

    name = "tff"

    def resolve(self, workspace_ir: WorkspaceIR) -> list[FileSpec]:
        if not workspace_ir.platform.policies.fitness_functions.enabled:
            return []

        files: list[FileSpec] = []
        for product in workspace_ir.products:
            if not product.manifest.managed:
                continue
            transform = product.manifest.capabilities.transformation
            if transform is None or transform.provider not in _TFF_SUPPORTED_ENGINES:
                continue
            files.append(
                FileSpec(
                    relative_path=product.product_path / "transform" / "fitness_functions.yaml",
                    content=render_template(
                        "workspace/fitness_functions.yaml.j2",
                        provider=transform.provider,
                    ),
                    ownership=FileOwnership.MANAGED,
                )
            )
        return files


_SQL_JSON_TYPES: dict[str, dict[str, str]] = {
    "BIGINT": {"type": "integer"},
    "INT": {"type": "integer"},
    "INTEGER": {"type": "integer"},
    "SMALLINT": {"type": "integer"},
    "DOUBLE": {"type": "number"},
    "FLOAT": {"type": "number"},
    "DECIMAL": {"type": "number"},
    "NUMERIC": {"type": "number"},
    "REAL": {"type": "number"},
    "BOOLEAN": {"type": "boolean"},
    "BOOL": {"type": "boolean"},
    "DATE": {"type": "string", "format": "date"},
    "TIMESTAMP": {"type": "string", "format": "date-time"},
    "DATETIME": {"type": "string", "format": "date-time"},
}


def _sql_type_to_json_schema(sql_type: str) -> dict[str, str]:
    base = sql_type.strip().upper().split("(", 1)[0]
    return dict(_SQL_JSON_TYPES.get(base, {"type": "string"}))


class ContractExporterWorkspaceProvider:
    """Horizontal provider exporting BI-neutral YAML contracts, JSON Schemas, and OpenAPI."""

    name = "contracts"

    def resolve(self, workspace_ir: WorkspaceIR) -> list[FileSpec]:
        if not workspace_ir.platform.policies.generate_contracts:
            return []

        platform = workspace_ir.platform
        platform_name = platform.metadata.name
        files: list[FileSpec] = []
        marts_contract: list[dict[str, Any]] = []
        openapi_paths: dict[str, Any] = {
            "/marts": {
                "get": {
                    "summary": "List contracted data product marts",
                    "operationId": "listMarts",
                    "responses": {
                        "200": {
                            "description": "Available contracted marts",
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "marts": {
                                                "type": "array",
                                                "items": {"type": "string"},
                                            }
                                        },
                                    }
                                }
                            },
                        }
                    },
                }
            }
        }
        openapi_schemas: dict[str, Any] = {}

        for product in sorted(workspace_ir.products, key=lambda p: p.manifest.qualified_id):
            dp = product.manifest
            for mart in product.exposed_marts:
                mart_id = f"{mart.schema_name}.{mart.name}"
                schema_rel = f"contracts/schemas/{mart_id}.schema.json"
                not_null_set = set(mart.not_null)
                unique_set = set(mart.unique_key)
                required_cols = list(dict.fromkeys([*mart.unique_key, *mart.not_null]))

                properties: dict[str, Any] = {}
                columns_meta: list[dict[str, Any]] = []
                for col_name, sql_type in mart.columns.items():
                    json_prop = _sql_type_to_json_schema(sql_type)
                    properties[col_name] = json_prop
                    columns_meta.append(
                        {
                            "name": col_name,
                            "sqlType": sql_type,
                            "jsonType": json_prop["type"],
                            "nullable": (
                                col_name not in not_null_set and col_name not in unique_set
                            ),
                            "primaryKey": col_name in unique_set,
                        }
                    )

                schema_doc = {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "$id": f"https://dpf.dev/schemas/{platform_name}/{mart_id}.schema.json",
                    "title": mart_id,
                    "description": f"Contracted mart {mart.name} exposed by {dp.qualified_id}",
                    "type": "object",
                    "required": required_cols,
                    "properties": properties,
                    "additionalProperties": True,
                    "x-dpf": {
                        "product": dp.qualified_id,
                        "domain": dp.metadata.domain,
                        "owner": dp.metadata.owner,
                        "schema": mart.schema_name,
                        "table": mart.name,
                        "uniqueKey": list(mart.unique_key),
                        "notNull": list(mart.not_null),
                    },
                }
                files.append(
                    FileSpec(
                        relative_path=Path(schema_rel),
                        content=json.dumps(schema_doc, indent=2),
                        ownership=FileOwnership.MANAGED,
                    )
                )

                marts_contract.append(
                    {
                        "id": mart_id,
                        "product": dp.qualified_id,
                        "domain": dp.metadata.domain,
                        "owner": dp.metadata.owner,
                        "tags": list(dp.metadata.tags),
                        "schema": mart.schema_name,
                        "table": mart.name,
                        "uniqueKey": list(mart.unique_key),
                        "notNull": list(mart.not_null),
                        "columns": columns_meta,
                        "jsonSchema": schema_rel,
                        "upstream": list(dp.consumes),
                    }
                )

                openapi_schemas[mart_id] = {
                    "type": "object",
                    "required": required_cols,
                    "properties": properties,
                }
                openapi_paths[f"/marts/{mart_id}"] = {
                    "get": {
                        "summary": f"Read rows from {mart_id}",
                        "operationId": f"read_{mart.schema_name}_{mart.name}",
                        "parameters": [
                            {
                                "name": "limit",
                                "in": "query",
                                "required": False,
                                "schema": {"type": "integer", "minimum": 1},
                            }
                        ],
                        "responses": {
                            "200": {
                                "description": f"Rows from {mart_id}",
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "mart": {"type": "string"},
                                                "count": {"type": "integer"},
                                                "rows": {
                                                    "type": "array",
                                                    "items": {
                                                        "$ref": f"#/components/schemas/{mart_id}"
                                                    },
                                                },
                                            },
                                        }
                                    }
                                },
                            }
                        },
                    }
                }

        contracts_doc = {
            "contractVersion": "1.0.0",
            "platform": {
                "name": platform_name,
                "prodEngine": platform.defaults.prod_engine,
            },
            "marts": marts_contract,
        }
        openapi_doc = {
            "openapi": "3.1.0",
            "info": {
                "title": f"{platform_name} Data Product Contracts",
                "version": "1.0.0",
                "description": (
                    "BI-neutral OpenAPI contract specification for exposed data product marts."
                ),
            },
            "paths": openapi_paths,
            "components": {"schemas": openapi_schemas},
        }

        files.extend(
            [
                FileSpec(
                    relative_path=Path("contracts/contracts.yaml"),
                    content=yaml.safe_dump(contracts_doc, sort_keys=False),
                    ownership=FileOwnership.MANAGED,
                ),
                FileSpec(
                    relative_path=Path("contracts/openapi.yaml"),
                    content=yaml.safe_dump(openapi_doc, sort_keys=False),
                    ownership=FileOwnership.MANAGED,
                ),
            ]
        )
        return files
