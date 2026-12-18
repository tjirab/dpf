"""Golden Path v1 SQLMesh provider for transformation capability."""

from __future__ import annotations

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


def sqlmesh_prod_dependencies(
    prod_engine: str, *, state_backend: str = "auto"
) -> list[str]:
    """Return deduplicated SQLMesh prod optional dependencies for warehouse and state backend."""
    deps: list[str] = []
    if prod_engine != "motherduck":
        deps.append(f"sqlmesh[{prod_engine}]>=0.140.0")
    if state_backend == "postgres" or prod_engine == "databricks":
        pg_dep = "sqlmesh[postgres]>=0.140.0"
        if pg_dep not in deps:
            deps.append(pg_dep)
    return deps


def _build_sqlmesh_audits(contract: MartContract) -> list[str]:
    audits: list[str] = []
    if len(contract.unique_key) == 1:
        audits.append(f"unique_values(columns := ({contract.unique_key[0]}))")
    elif len(contract.unique_key) > 1:
        cols = ", ".join(contract.unique_key)
        audits.append(f"unique_combination_of_columns(columns := ({cols}))")

    if contract.not_null:
        cols = ", ".join(contract.not_null)
        audits.append(f"not_null(columns := ({cols}))")
    return audits


class SqlmeshTransformationProvider:
    """Resolves `capabilities.transformation` using SQLMesh and contract glue."""

    name = "sqlmesh"

    def resolve(self, platform: PlatformConfig, product_ir: ProductIR) -> list[FileSpec]:
        transform = product_ir.manifest.capabilities.transformation
        if transform is None or transform.provider != self.name:
            return []

        dp = product_ir.manifest
        base = product_ir.product_path
        schema_name = dp.slug
        prod_engine = platform.defaults.prod_engine

        for dep in ["sqlmesh>=0.140.0", "duckdb>=1.3.2,<2.0"]:
            if dep not in product_ir.dependencies:
                product_ir.dependencies.append(dep)
        for prod_dep in sqlmesh_prod_dependencies(
            prod_engine, state_backend=platform.defaults.sqlmesh_state_backend
        ):
            if prod_dep not in product_ir.prod_dependencies:
                product_ir.prod_dependencies.append(prod_dep)

        attached_upstreams = collect_local_duckdb_attachments(product_ir)
        files: list[FileSpec] = [
            FileSpec(
                relative_path=base / "transform" / "config.yaml",
                content=render_template(
                    "sqlmesh/config.yaml.j2",
                    prod_engine=prod_engine,
                    prod_auth=platform.defaults.prod_auth,
                    sqlmesh_state_backend=platform.defaults.sqlmesh_state_backend,
                    sqlmesh_state_schema=platform.defaults.sqlmesh_state_schema,
                    dialect=transform.dialect,
                    attached_upstreams=attached_upstreams,
                ),
                ownership=FileOwnership.MANAGED,
            ),
            FileSpec(
                relative_path=base / "transform" / "external_models.yaml",
                content=render_template(
                    "sqlmesh/external_models.yaml.j2",
                    datasets=product_ir.exposed_datasets,
                    consumed_marts=product_ir.consumed_marts,
                ),
                ownership=FileOwnership.MANAGED,
            ),
        ]

        source_relation = f"{schema_name}.stg_{dp.metadata.name}"
        select_columns = ["id", "sample_value"]
        test_row: dict[str, str | int] = {"id": "row_1", "sample_value": 100}

        staging_tables = collect_staging_tables(product_ir)
        if staging_tables:
            first_table = staging_tables[0][1]
            source_relation = f"{schema_name}.stg_{first_table}"
            for raw_schema, table_name in staging_tables:
                stg_path = base / "transform" / "models" / "staging" / f"stg_{table_name}.sql"
                files.append(
                    FileSpec(
                        relative_path=stg_path,
                        content=render_template(
                            "sqlmesh/staging_model.sql.j2",
                            schema_name=schema_name,
                            model_name=f"stg_{table_name}",
                            raw_schema=raw_schema,
                            primary_table=table_name,
                        ),
                        ownership=FileOwnership.SCAFFOLD,
                    )
                )
        elif product_ir.consumed_marts:
            upstream_mart = product_ir.consumed_marts[0]
            source_relation = f"{upstream_mart.schema_name}.{upstream_mart.name}"
            if upstream_mart.columns:
                select_columns = list(upstream_mart.columns.keys())
                test_row = {
                    col: (100 if dtype == "BIGINT" else f"sample_{col}")
                    for col, dtype in upstream_mart.columns.items()
                }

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
            audits = _build_sqlmesh_audits(mart.contract)
            files.extend(
                [
                    FileSpec(
                        relative_path=base / "transform" / "models" / "marts" / f"{mart.name}.sql",
                        content=render_template(
                            "sqlmesh/mart_model.sql.j2",
                            schema_name=schema_name,
                            mart_name=mart.name,
                            source_relation=source_relation,
                            select_columns=select_columns,
                            audits=audits,
                        ),
                        ownership=FileOwnership.SCAFFOLD,
                    ),
                    FileSpec(
                        relative_path=base / "transform" / "tests" / f"test_{mart.name}.yaml",
                        content=render_template(
                            "sqlmesh/mart_test.yaml.j2",
                            schema_name=schema_name,
                            mart_name=mart.name,
                            source_relation=source_relation,
                            test_row=test_row,
                        ),
                        ownership=FileOwnership.SCAFFOLD,
                    ),
                ]
            )

        return files
