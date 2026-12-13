"""Golden Path v1 dlt providers for ingestion and export capabilities."""

from __future__ import annotations

import re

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
        all_sources = ingestion.all_sources

        for src in all_sources:
            product_ir.exposed_datasets.append(
                ExposedDataset(
                    schema_name=dataset_name,
                    table_names=list(src.resources),
                    primary_key=src.primary_key,
                    table_columns=product_ir.raw_schemas,
                )
            )
        _add_unique_deps(product_ir, _DLT_DEPS)

        custom_sources = [s for s in all_sources if s.type == "custom"]
        verified_sources = [
            {"name": s.name, "resources": list(s.resources)}
            for s in all_sources
            if s.type == "verified"
        ]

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
                    has_custom=bool(custom_sources),
                    verified_sources=verified_sources,
                ),
                ownership=FileOwnership.MANAGED,
            ),
        ]
        if custom_sources:
            custom_resource_names = [res for src in custom_sources for res in src.resources]
            files.append(
                FileSpec(
                    relative_path=base / "ingest" / "resources" / "__init__.py",
                    content='"""Custom dlt resource modules."""\n',
                    ownership=FileOwnership.MANAGED,
                )
            )
            for src in custom_sources:
                for res in src.resources:
                    files.append(
                        FileSpec(
                            relative_path=base / "ingest" / "resources" / f"{res}.py",
                            content=render_template(
                                "dlt/ingest_resource.py.j2",
                                resource_name=res,
                                write_disposition=src.write_disposition,
                                primary_key=src.primary_key,
                            ),
                            ownership=FileOwnership.SCAFFOLD,
                        )
                    )
            files.append(
                FileSpec(
                    relative_path=base / "ingest" / "registry.py",
                    content=render_template(
                        "dlt/ingest_registry.py.j2",
                        resources=custom_resource_names,
                    ),
                    ownership=FileOwnership.MANAGED,
                )
            )
            files.append(
                FileSpec(
                    relative_path=base / "ingest" / "source.py",
                    content=render_template("dlt/ingest_source.py.j2"),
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

        targets_ctx = [
            {
                "name": t.name,
                "from_mart": t.from_mart,
                "destination": t.destination,
                "format": t.format,
                "slug": re.sub(r"[^a-zA-Z0-9_]", "_", t.name),
                "endpoint_env": t.endpoint_env or "DPF_EXPORT_WEBHOOK_URL",
            }
            for t in export.targets
        ]
        sink_targets = [t for t in targets_ctx if t["destination"] in ("webhook", "custom")]

        files = [
            FileSpec(
                relative_path=base / "export" / "pipeline.py",
                content=render_template(
                    "dlt/export_pipeline.py.j2",
                    targets=targets_ctx,
                    sink_targets=sink_targets,
                    has_sinks=bool(sink_targets),
                    schema_name=dp.slug,
                    slug=dp.slug,
                    qualified_id=dp.qualified_id,
                    prod_engine=platform.defaults.prod_engine,
                ),
                ownership=FileOwnership.MANAGED,
            ),
        ]
        if sink_targets:
            files.append(
                FileSpec(
                    relative_path=base / "export" / "sink.py",
                    content=render_template(
                        "dlt/export_sink.py.j2",
                        sink_targets=sink_targets,
                    ),
                    ownership=FileOwnership.SCAFFOLD,
                )
            )
        return files
