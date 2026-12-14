"""Two-pass compilation engine resolving ProductIRs and WorkspaceIR."""

from __future__ import annotations

from pathlib import Path

from dpf.ir import (
    ExposedDataset,
    ExposedMart,
    FileSpec,
    ProductCapabilityProvider,
    ProductIR,
    WorkspaceCapabilityProvider,
    WorkspaceIR,
    mart_contract_columns,
)
from dpf.models import (
    LoadedProduct,
    PlatformConfig,
    load_captured_raw_schemas,
    parse_consume_ref,
)
from dpf.plugins import load_product_providers, load_workspace_providers


def _order_products_by_consumes(products: list[LoadedProduct]) -> list[LoadedProduct]:
    """Order products topologically so upstream producers resolve before consumers."""
    by_id = {p.manifest.qualified_id: p for p in products}
    visited: set[str] = set()
    visiting: set[str] = set()
    ordered: list[LoadedProduct] = []

    def _visit(item: LoadedProduct) -> None:
        qid = item.manifest.qualified_id
        if qid in visited or qid in visiting:
            return
        visiting.add(qid)
        for ref in item.manifest.consumes:
            upstream_id, _ = parse_consume_ref(ref)
            upstream = by_id.get(upstream_id)
            if upstream is not None:
                _visit(upstream)
        visiting.remove(qid)
        visited.add(qid)
        ordered.append(item)

    for product in products:
        _visit(product)
    return ordered


def _resolve_consumed_marts(
    product: LoadedProduct,
    pir_by_id: dict[str, ProductIR],
) -> list[ExposedMart]:
    """Collect ExposedMart metadata for each consumes reference on a product."""
    consumed: list[ExposedMart] = []
    seen: set[tuple[str, str]] = set()
    for ref in product.manifest.consumes:
        upstream_id, mart_name = parse_consume_ref(ref)
        upstream_pir = pir_by_id.get(upstream_id)
        if upstream_pir is None:
            continue

        matched = next(
            (m for m in upstream_pir.exposed_marts if m.name == mart_name),
            None,
        )
        if matched is None and upstream_pir.manifest.capabilities.transformation is not None:
            mart_spec = next(
                (
                    m
                    for m in upstream_pir.manifest.capabilities.transformation.marts
                    if m.name == mart_name
                ),
                None,
            )
            if mart_spec is not None:
                matched = ExposedMart(
                    schema_name=upstream_pir.manifest.slug,
                    name=mart_spec.name,
                    unique_key=list(mart_spec.contract.unique_key),
                    not_null=list(mart_spec.contract.not_null),
                    columns=mart_contract_columns(mart_spec.contract),
                    product_path=upstream_pir.product_path.as_posix(),
                )

        if matched is not None and (matched.schema_name, matched.name) not in seen:
            seen.add((matched.schema_name, matched.name))
            consumed.append(matched)
    return consumed


def _populate_unmanaged_metadata(pir: ProductIR) -> None:
    """Populate exposed datasets and marts from manifest for unmanaged/adopted products."""
    dp = pir.manifest
    caps = dp.capabilities
    if caps.ingestion is not None:
        dataset_name = f"raw_{dp.slug}"
        for src in caps.ingestion.all_sources:
            pir.exposed_datasets.append(
                ExposedDataset(
                    schema_name=dataset_name,
                    table_names=list(src.resources),
                    primary_key=src.primary_key,
                    table_columns=pir.raw_schemas,
                )
            )
    if caps.transformation is not None:
        for mart in caps.transformation.marts:
            pir.exposed_marts.append(
                ExposedMart(
                    schema_name=dp.slug,
                    name=mart.name,
                    unique_key=list(mart.contract.unique_key),
                    not_null=list(mart.contract.not_null),
                    columns=mart_contract_columns(mart.contract),
                    product_path=pir.product_path.as_posix(),
                )
            )


def default_product_providers() -> list[ProductCapabilityProvider]:
    """Return ordered Pass 1 capability providers (ingest -> transform -> export)."""
    return load_product_providers()


def default_workspace_providers() -> list[WorkspaceCapabilityProvider]:
    """Return ordered Pass 2 horizontal workspace providers."""
    return load_workspace_providers()


def resolve_workspace(
    platform: PlatformConfig,
    products: list[LoadedProduct],
    *,
    root: Path | None = None,
    product_providers: list[ProductCapabilityProvider] | None = None,
    workspace_providers: list[WorkspaceCapabilityProvider] | None = None,
) -> tuple[WorkspaceIR, list[FileSpec]]:
    """Run two-pass resolution over platform + products and return (WorkspaceIR, FileSpecs)."""
    p_providers = (
        product_providers if product_providers is not None else default_product_providers()
    )
    w_providers = (
        workspace_providers if workspace_providers is not None else default_workspace_providers()
    )

    product_irs_by_id: dict[str, ProductIR] = {}
    all_files: list[FileSpec] = []
    all_unmanaged_paths: set[Path] = set()

    # Pass 1: resolve upstream products before downstream consumers and populate ProductIRs
    for loaded in _order_products_by_consumes(products):
        raw_schemas = load_captured_raw_schemas(root / loaded.path) if root is not None else {}
        pir = ProductIR(
            manifest=loaded.manifest,
            product_path=loaded.path,
            raw_schemas=raw_schemas,
            consumed_marts=_resolve_consumed_marts(loaded, product_irs_by_id),
        )
        if loaded.manifest.managed:
            unmanaged_paths = {loaded.path / rel for rel in loaded.manifest.unmanaged_files}
            all_unmanaged_paths.update(unmanaged_paths)
            for provider in p_providers:
                emitted = [
                    spec
                    for spec in provider.resolve(platform, pir)
                    if spec.relative_path not in unmanaged_paths
                ]
                pir.files.extend(emitted)
                all_files.extend(emitted)
            for dep in loaded.manifest.dependencies:
                if dep not in pir.dependencies:
                    pir.dependencies.append(dep)
                    pir.custom_dependencies.append(dep)
        else:
            _populate_unmanaged_metadata(pir)
        product_irs_by_id[loaded.manifest.qualified_id] = pir

    product_irs = [product_irs_by_id[p.manifest.qualified_id] for p in products]

    # Pass 2: resolve horizontal workspace providers across all ProductIRs
    wir = WorkspaceIR(
        platform=platform,
        products=product_irs,
        unmanaged_files=all_unmanaged_paths,
    )
    for w_provider in w_providers:
        emitted = [
            spec
            for spec in w_provider.resolve(wir)
            if spec.relative_path not in all_unmanaged_paths
        ]
        wir.files.extend(emitted)
        all_files.extend(emitted)

    return wir, all_files
