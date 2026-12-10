"""Golden Path v1 dlt providers for ingestion and export capabilities."""

from __future__ import annotations

from dpf.ir import ExposedDataset, FileOwnership, FileSpec, ProductIR
from dpf.models import PlatformConfig
from dpf.templates import render_template

_DLT_DEPS = ["dlt[duckdb,parquet]>=1.4.0", "duckdb>=1.3.2,<2.0"]


def _add_unique_deps(product_ir: ProductIR, deps: list[str]) -> None:
    for dep in deps:
        if dep not in product_ir.dependencies:
            product_ir.dependencies.append(dep)


class DltIngestionProvider:
    """Resolves `capabilities.ingestion` using dlt."""

    name = "dlt"

    def resolve(self, platform: PlatformConfig, product_ir: ProductIR) -> list[FileSpec]:
        ingestion = product_ir.manifest.capabilities.ingestion
        if ingestion is None or ingestion.provider != self.name:
            return []

        dp = product_ir.manifest
        base = product_ir.product_path
        dataset_name = f"raw_{dp.slug}"
        prod_engine = platform.defaults.prod_engine

        product_ir.exposed_datasets.append(
            ExposedDataset(
                schema_name=dataset_name,
                table_names=list(ingestion.source.resources),
                primary_key=ingestion.source.primary_key,
                table_columns=product_ir.raw_schemas,
            )
        )
        _add_unique_deps(product_ir, _DLT_DEPS)

        files = [
            FileSpec(
                relative_path=base / ".dlt" / "config.toml",
                content=render_template("dlt/config.toml.j2"),
                ownership=FileOwnership.MANAGED,
            ),
            FileSpec(
                relative_path=base / ".dlt" / "secrets.toml.example",
                content=render_template("dlt/secrets.toml.example.j2", prod_engine=prod_engine),
                ownership=FileOwnership.MANAGED,
            ),
            FileSpec(
                relative_path=base / "ingest" / "pipeline.py",
                content=render_template(
                    "dlt/ingest_pipeline.py.j2",
                    dataset_name=dataset_name,
                    prod_engine=prod_engine,
                    pipeline_name=f"{dp.slug}_ingest",
                    qualified_id=dp.qualified_id,
                    source_type=ingestion.source.type,
                    source_name=ingestion.source.name,
                    resources=ingestion.source.resources,
                ),
                ownership=FileOwnership.MANAGED,
            ),
        ]
        if ingestion.source.type == "custom":
            files.append(
                FileSpec(
                    relative_path=base / "ingest" / "source.py",
                    content=render_template(
                        "dlt/ingest_source.py.j2",
                        resources=ingestion.source.resources,
                        write_disposition=ingestion.source.write_disposition,
                        primary_key=ingestion.source.primary_key,
                    ),
                    ownership=FileOwnership.SCAFFOLD,
                )
            )
        return files


class DltExportProvider:
    """Resolves `capabilities.export` using dlt reading contracted transformation marts."""

    name = "dlt"

    def resolve(self, platform: PlatformConfig, product_ir: ProductIR) -> list[FileSpec]:
        export = product_ir.manifest.capabilities.export
        if export is None or export.provider != self.name:
            return []

        dp = product_ir.manifest
        base = product_ir.product_path
        _add_unique_deps(product_ir, _DLT_DEPS)

        return [
            FileSpec(
                relative_path=base / "export" / "pipeline.py",
                content=render_template(
                    "dlt/export_pipeline.py.j2",
                    targets=export.targets,
                    schema_name=dp.slug,
                    slug=dp.slug,
                    qualified_id=dp.qualified_id,
                    prod_engine=platform.defaults.prod_engine,
                ),
                ownership=FileOwnership.MANAGED,
            ),
        ]
