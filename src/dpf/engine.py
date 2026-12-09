"""Two-pass compilation engine resolving ProductIRs and WorkspaceIR."""

from __future__ import annotations

from pathlib import Path

from dpf.ir import (
    FileSpec,
    ProductCapabilityProvider,
    ProductIR,
    WorkspaceCapabilityProvider,
    WorkspaceIR,
)
from dpf.models import LoadedProduct, PlatformConfig, load_captured_raw_schemas
from dpf.plugins import load_product_providers, load_workspace_providers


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

    product_irs: list[ProductIR] = []
    all_files: list[FileSpec] = []

    # Pass 1: resolve each managed data product and populate its ProductIR
    for loaded in products:
        raw_schemas = load_captured_raw_schemas(root / loaded.path) if root is not None else {}
        pir = ProductIR(
            manifest=loaded.manifest,
            product_path=loaded.path,
            raw_schemas=raw_schemas,
        )
        if loaded.manifest.managed:
            for provider in p_providers:
                emitted = provider.resolve(platform, pir)
                pir.files.extend(emitted)
                all_files.extend(emitted)
        product_irs.append(pir)

    # Pass 2: resolve horizontal workspace providers across all ProductIRs
    wir = WorkspaceIR(platform=platform, products=product_irs)
    for w_provider in w_providers:
        emitted = w_provider.resolve(wir)
        wir.files.extend(emitted)
        all_files.extend(emitted)

    return wir, all_files
