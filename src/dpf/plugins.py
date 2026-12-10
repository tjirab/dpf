"""Plugin discovery via importlib.metadata entry_points."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import metadata

from dpf.ir import ProductCapabilityProvider, WorkspaceCapabilityProvider
from dpf.providers.bi import StreamlitBiProvider
from dpf.providers.dbt import DbtTransformationProvider
from dpf.providers.dlt import DltExportProvider, DltIngestionProvider
from dpf.providers.extensions import CatalogWorkspaceProvider, DagsterWorkspaceProvider
from dpf.providers.sqlmesh import SqlmeshTransformationProvider
from dpf.providers.workspace import (
    CodeownersWorkspaceProvider,
    CoreWorkspaceProvider,
    GitHubActionsWorkspaceProvider,
)

INGESTION_GROUP = "dpf.providers.ingestion"
TRANSFORMATION_GROUP = "dpf.providers.transformation"
EXPORT_GROUP = "dpf.providers.export"
BI_GROUP = "dpf.providers.bi"
WORKSPACE_GROUP = "dpf.workspace.providers"

PRODUCT_GROUPS = (INGESTION_GROUP, TRANSFORMATION_GROUP, EXPORT_GROUP, BI_GROUP)


@dataclass(frozen=True)
class DiscoveredPlugin:
    """Metadata describing a built-in or external provider plugin."""

    group: str
    name: str
    source: str


def _builtin_product_providers() -> dict[str, list[ProductCapabilityProvider]]:
    return {
        INGESTION_GROUP: [DltIngestionProvider()],
        TRANSFORMATION_GROUP: [
            SqlmeshTransformationProvider(),
            DbtTransformationProvider(),
        ],
        EXPORT_GROUP: [DltExportProvider()],
        BI_GROUP: [StreamlitBiProvider()],
    }


def _builtin_workspace_providers() -> list[WorkspaceCapabilityProvider]:
    return [
        CoreWorkspaceProvider(),
        GitHubActionsWorkspaceProvider(),
        CodeownersWorkspaceProvider(),
        DagsterWorkspaceProvider(),
        CatalogWorkspaceProvider(),
    ]


def _load_group_plugins(group: str) -> list[tuple[object, str]]:
    loaded: list[tuple[object, str]] = []
    for ep in metadata.entry_points(group=group):
        cls_or_factory = ep.load()
        instance = cls_or_factory() if callable(cls_or_factory) else cls_or_factory
        dist_name = ep.dist.name if ep.dist else "external"
        loaded.append((instance, f"entry_point:{dist_name}"))
    return loaded


def load_product_providers() -> list[ProductCapabilityProvider]:
    """Load ordered Pass 1 product providers (builtins + entry_points)."""
    builtins = _builtin_product_providers()
    resolved: list[ProductCapabilityProvider] = []
    for group in PRODUCT_GROUPS:
        by_name: dict[str, ProductCapabilityProvider] = {p.name: p for p in builtins[group]}
        for plugin, _ in _load_group_plugins(group):
            provider: ProductCapabilityProvider = plugin  # type: ignore[assignment]
            by_name[provider.name] = provider
        resolved.extend(by_name.values())
    return resolved


def load_workspace_providers() -> list[WorkspaceCapabilityProvider]:
    """Load ordered Pass 2 horizontal workspace providers (builtins + entry_points)."""
    by_name: dict[str, WorkspaceCapabilityProvider] = {
        p.name: p for p in _builtin_workspace_providers()
    }
    for plugin, _ in _load_group_plugins(WORKSPACE_GROUP):
        provider: WorkspaceCapabilityProvider = plugin  # type: ignore[assignment]
        by_name[provider.name] = provider
    return list(by_name.values())


def list_registered_providers() -> list[DiscoveredPlugin]:
    """List all active product and horizontal workspace providers."""
    items: list[DiscoveredPlugin] = []
    builtins = _builtin_product_providers()
    for group in PRODUCT_GROUPS:
        sources: dict[str, str] = {p.name: "builtin" for p in builtins[group]}
        for plugin, src in _load_group_plugins(group):
            sources[getattr(plugin, "name", "unknown")] = src
        items.extend(
            DiscoveredPlugin(group=group, name=name, source=src)
            for name, src in sources.items()
        )

    ws_sources: dict[str, str] = {p.name: "builtin" for p in _builtin_workspace_providers()}
    for plugin, src in _load_group_plugins(WORKSPACE_GROUP):
        ws_sources[getattr(plugin, "name", "unknown")] = src
    items.extend(
        DiscoveredPlugin(group=WORKSPACE_GROUP, name=name, source=src)
        for name, src in ws_sources.items()
    )
    return items
