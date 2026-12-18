"""dbt-core provider for the transformation capability."""

from __future__ import annotations

from typing import Any

from dpf.ir import (
    ExposedMart,
    FileOwnership,
    FileSpec,
    ProductIR,
    collect_local_duckdb_attachments,
    collect_staging_tables,
    mart_contract_columns,
)
from dpf.models import MartContract, PlatformConfig
from dpf.templates import render_template

_DBT_DEPS = ["dbt-core>=1.8.0", "dbt-duckdb>=1.8.0", "duckdb>=1.3.2,<2.0"]


def _build_dbt_sources(product_ir: ProductIR) -> list[dict[str, Any]]:
    """Build dbt sources.yml structure from ingested datasets and consumed marts."""
    by_schema: dict[str, dict[str, Any]] = {}

    for ds in product_ir.exposed_datasets:
        entry = by_schema.setdefault(
            ds.schema_name,
            {"name": ds.schema_name, "schema_name": ds.schema_name, "tables": []},
        )
        for table in ds.table_names:
            entry["tables"].append(
                {"name": table, "columns": ds.table_columns.get(table) or {}}
            )

    for mart in product_ir.consumed_marts:
        entry = by_schema.setdefault(
            mart.schema_name,
            {"name": mart.schema_name, "schema_name": mart.schema_name, "tables": []},
        )
        entry["tables"].append({"name": mart.name, "columns": mart.columns})

    return list(by_schema.values())


def _build_dbt_mart_columns(contract: MartContract) -> list[dict[str, Any]]:
    """Convert MartContract uniqueKey/notNull declarations into dbt column tests."""
    ordered_cols: list[str] = []
    for col in [*contract.unique_key, *contract.not_null]:
        if col not in ordered_cols:
            ordered_cols.append(col)

    single_unique = contract.unique_key[0] if len(contract.unique_key) == 1 else None
    not_null_set = set(contract.not_null)

    columns: list[dict[str, Any]] = []
    for col in ordered_cols:
        tests: list[str] = []
        if single_unique == col:
            tests.append("unique")
        if col in not_null_set:
            tests.append("not_null")
        columns.append({"name": col, "tests": tests})
    return columns


class DbtTransformationProvider:
    """Resolves `capabilities.transformation` using dbt-core, dbt-duckdb, and contract tests."""

    name = "dbt"

    def resolve(self, platform: PlatformConfig, product_ir: ProductIR) -> list[FileSpec]:
        transform = product_ir.manifest.capabilities.transformation
        if transform is None or transform.provider != self.name:
            return []

        dp = product_ir.manifest
        base = product_ir.product_path
        schema_name = dp.slug
        prod_engine = platform.defaults.prod_engine

        for dep in _DBT_DEPS:
            if dep not in product_ir.dependencies:
                product_ir.dependencies.append(dep)
        if prod_engine != "motherduck":
            prod_dep = f"dbt-{prod_engine}>=1.8.0"
            if prod_dep not in product_ir.prod_dependencies:
                product_ir.prod_dependencies.append(prod_dep)

        sources = _build_dbt_sources(product_ir)
        attached_upstreams = collect_local_duckdb_attachments(product_ir)
        files: list[FileSpec] = [
            FileSpec(
                relative_path=base / "transform" / "dbt_project.yml",
                content=render_template("dbt/dbt_project.yml.j2", slug=schema_name),
                ownership=FileOwnership.MANAGED,
            ),
            FileSpec(
                relative_path=base / "transform" / "profiles.yml",
                content=render_template(
                    "dbt/profiles.yml.j2",
                    slug=schema_name,
                    prod_engine=prod_engine,
                    prod_auth=platform.defaults.prod_auth,
                    attached_upstreams=attached_upstreams,
                ),
                ownership=FileOwnership.MANAGED,
            ),
            FileSpec(
                relative_path=base / "transform" / "models" / "sources.yml",
                content=render_template("dbt/sources.yml.j2", sources=sources),
                ownership=FileOwnership.MANAGED,
            ),
        ]

        source_expr = "(SELECT 'row_1' AS id, 100 AS sample_value) AS _seed"
        input_expr: str | None = None
        select_columns = ["id", "sample_value"]
        test_row: dict[str, str | int] = {"id": "row_1", "sample_value": 100}

        staging_tables = collect_staging_tables(product_ir)
        if staging_tables:
            first_table = staging_tables[0][1]
            for raw_schema, table_name in staging_tables:
                files.append(
                    FileSpec(
                        relative_path=base
                        / "transform"
                        / "models"
                        / "staging"
                        / f"stg_{table_name}.sql",
                        content=render_template(
                            "dbt/staging_model.sql.j2",
                            raw_schema=raw_schema,
                            primary_table=table_name,
                        ),
                        ownership=FileOwnership.SCAFFOLD,
                    )
                )
            source_expr = f"{{{{ ref('stg_{first_table}') }}}}"
            input_expr = f"ref('stg_{first_table}')"
        elif product_ir.consumed_marts:
            upstream_mart = product_ir.consumed_marts[0]
            source_expr = (
                f"{{{{ source('{upstream_mart.schema_name}', '{upstream_mart.name}') }}}}"
            )
            input_expr = f"source('{upstream_mart.schema_name}', '{upstream_mart.name}')"
            if upstream_mart.columns:
                select_columns = list(upstream_mart.columns.keys())
                test_row = {
                    col: (100 if dtype == "BIGINT" else f"sample_{col}")
                    for col, dtype in upstream_mart.columns.items()
                }

        schema_marts: list[dict[str, Any]] = []
        unit_tests: list[dict[str, Any]] = []

        for mart in transform.marts:
            product_ir.exposed_marts.append(
                ExposedMart(
                    schema_name=schema_name,
                    name=mart.name,
                    unique_key=list(mart.contract.unique_key),
                    not_null=list(mart.contract.not_null),
                    columns=mart_contract_columns(mart.contract),
                    product_path=base.as_posix(),
                )
            )
            schema_marts.append(
                {
                    "name": mart.name,
                    "columns": _build_dbt_mart_columns(mart.contract),
                }
            )
            files.append(
                FileSpec(
                    relative_path=base / "transform" / "models" / "marts" / f"{mart.name}.sql",
                    content=render_template(
                        "dbt/mart_model.sql.j2",
                        select_columns=select_columns,
                        source_expr=source_expr,
                    ),
                    ownership=FileOwnership.SCAFFOLD,
                )
            )
            if len(mart.contract.unique_key) > 1:
                files.append(
                    FileSpec(
                        relative_path=base
                        / "transform"
                        / "tests"
                        / f"assert_{mart.name}_unique_key.sql",
                        content=render_template(
                            "dbt/assert_unique_key.sql.j2",
                            mart_name=mart.name,
                            columns=mart.contract.unique_key,
                        ),
                        ownership=FileOwnership.MANAGED,
                    )
                )
            if input_expr is not None:
                unit_tests.append(
                    {
                        "mart_name": mart.name,
                        "input_expr": input_expr,
                        "row": test_row,
                    }
                )

        files.append(
            FileSpec(
                relative_path=base / "transform" / "models" / "marts" / "schema.yml",
                content=render_template("dbt/schema.yml.j2", marts=schema_marts),
                ownership=FileOwnership.MANAGED,
            )
        )
        if unit_tests:
            files.append(
                FileSpec(
                    relative_path=base / "transform" / "models" / "marts" / "unit_tests.yml",
                    content=render_template("dbt/unit_tests.yml.j2", unit_tests=unit_tests),
                    ownership=FileOwnership.SCAFFOLD,
                )
            )

        return files
