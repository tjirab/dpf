"""Golden Path v1 dlt providers for ingestion and export capabilities."""

from __future__ import annotations

import re
from collections.abc import Iterable

from dpf.ir import ExposedDataset, FileOwnership, FileSpec, ProductIR
from dpf.models import PlatformConfig
from dpf.templates import render_template

_DLT_DEPS = ["dlt[duckdb,parquet]>=1.4.0", "duckdb>=1.3.2,<2.0"]
_DLT_PROD_ENGINE_EXTRAS: dict[str, str] = {
    "snowflake": "dlt[snowflake]>=1.4.0",
    "bigquery": "dlt[bigquery]>=1.4.0",
    "postgres": "dlt[postgres]>=1.4.0",
    "databricks": "dlt[databricks]>=1.4.0",
}
_DLT_EXPORT_DEST_EXTRAS: dict[str, str] = {
    "postgres": "dlt[postgres]>=1.4.0",
    "s3": "dlt[s3]>=1.4.0",
    "gcs": "dlt[gs]>=1.4.0",
}
_SECRET_PROVIDER_DEPS: dict[str, str] = {
    "aws_secrets_manager": "boto3>=1.34.0",
    "gcp_secret_manager": "google-cloud-secret-manager>=2.20.0",
    "vault": "hvac>=2.1.0",
}


def secret_provider_dependencies(secret_provider: str) -> list[str]:
    """Return optional client dependency required by the configured secret provider."""
    dep = _SECRET_PROVIDER_DEPS.get(secret_provider)
    return [dep] if dep is not None else []


def dlt_prod_dependencies(
    prod_engine: str,
    export_destinations: Iterable[str] = (),
    secret_provider: str = "env",
) -> list[str]:
    """Return deduplicated dlt prod optional dependencies for engine, export, and secrets."""
    deps: list[str] = []
    engine_extra = _DLT_PROD_ENGINE_EXTRAS.get(prod_engine)
    if engine_extra is not None:
        deps.append(engine_extra)
    for dest in export_destinations:
        dest_extra = _DLT_EXPORT_DEST_EXTRAS.get(dest)
        if dest_extra is not None and dest_extra not in deps:
            deps.append(dest_extra)
    for secret_dep in secret_provider_dependencies(secret_provider):
        if secret_dep not in deps:
            deps.append(secret_dep)
    return deps


def _append_unique(target: list[str], deps: Iterable[str]) -> None:
    for dep in deps:
        if dep not in target:
            target.append(dep)


def _build_export_targets_context(product_ir: ProductIR) -> list[dict[str, str]]:
    export = product_ir.manifest.capabilities.export
    if export is None:
        return []
    return [
        {
            "name": t.name,
            "from_mart": t.from_mart,
            "destination": t.destination,
            "dlt_destination": (
                "filesystem" if t.destination in ("s3", "gcs") else t.destination
            ),
            "format": t.format,
            "slug": re.sub(r"[^a-zA-Z0-9_]", "_", t.name),
            "endpoint_env": t.endpoint_env or "DPF_EXPORT_WEBHOOK_URL",
        }
        for t in export.targets
    ]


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
        prod_auth = platform.defaults.prod_auth
        secret_provider = platform.defaults.secret_provider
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
        _append_unique(product_ir.dependencies, _DLT_DEPS)
        _append_unique(
            product_ir.prod_dependencies,
            dlt_prod_dependencies(prod_engine, secret_provider=secret_provider),
        )

        custom_sources = [s for s in all_sources if s.type == "custom"]
        verified_sources = [
            {"name": s.name, "resources": list(s.resources)}
            for s in all_sources
            if s.type == "verified"
        ]
        export_targets = _build_export_targets_context(product_ir)

        files = [
            FileSpec(
                relative_path=base / ".dlt" / "config.toml",
                content=render_template("dlt/config.toml.j2"),
                ownership=FileOwnership.MANAGED,
            ),
            FileSpec(
                relative_path=base / ".dlt" / "secrets.toml.example",
                content=render_template(
                    "dlt/secrets.toml.example.j2",
                    prod_engine=prod_engine,
                    prod_auth=prod_auth,
                    secret_provider=secret_provider,
                    export_targets=export_targets,
                ),
                ownership=FileOwnership.MANAGED,
            ),
            FileSpec(
                relative_path=base / "ingest" / "pipeline.py",
                content=render_template(
                    "dlt/ingest_pipeline.py.j2",
                    dataset_name=dataset_name,
                    prod_engine=prod_engine,
                    secret_provider=secret_provider,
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
        prod_engine = platform.defaults.prod_engine
        prod_auth = platform.defaults.prod_auth
        secret_provider = platform.defaults.secret_provider
        _append_unique(product_ir.dependencies, _DLT_DEPS)
        _append_unique(
            product_ir.prod_dependencies,
            dlt_prod_dependencies(
                prod_engine,
                [t.destination for t in export.targets],
                secret_provider=secret_provider,
            ),
        )

        targets_ctx = _build_export_targets_context(product_ir)
        sink_targets = [t for t in targets_ctx if t["destination"] in ("webhook", "custom")]

        existing_paths = {spec.relative_path for spec in product_ir.files}
        files: list[FileSpec] = []
        config_path = base / ".dlt" / "config.toml"
        if config_path not in existing_paths:
            files.append(
                FileSpec(
                    relative_path=config_path,
                    content=render_template("dlt/config.toml.j2"),
                    ownership=FileOwnership.MANAGED,
                )
            )
        secrets_path = base / ".dlt" / "secrets.toml.example"
        if secrets_path not in existing_paths:
            files.append(
                FileSpec(
                    relative_path=secrets_path,
                    content=render_template(
                        "dlt/secrets.toml.example.j2",
                        prod_engine=prod_engine,
                        prod_auth=prod_auth,
                        secret_provider=secret_provider,
                        export_targets=targets_ctx,
                    ),
                    ownership=FileOwnership.MANAGED,
                )
            )
        files.append(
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
                    prod_engine=prod_engine,
                    prod_auth=prod_auth,
                    secret_provider=secret_provider,
                ),
                ownership=FileOwnership.MANAGED,
            ),
        )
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
