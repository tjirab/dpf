"""Plugin discovery via importlib.metadata entry_points."""

from __future__ import annotations

import importlib
from collections.abc import Iterable
from dataclasses import dataclass
from importlib import metadata
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dpf.ir import ProductCapabilityProvider, WorkspaceCapabilityProvider
    from dpf.policy import PolicyRule

INGESTION_GROUP = "dpf.providers.ingestion"
TRANSFORMATION_GROUP = "dpf.providers.transformation"
EXPORT_GROUP = "dpf.providers.export"
BI_GROUP = "dpf.providers.bi"
API_GROUP = "dpf.providers.api"
WORKSPACE_GROUP = "dpf.workspace.providers"
POLICY_GROUP = "dpf.policies"

PRODUCT_GROUPS = (INGESTION_GROUP, TRANSFORMATION_GROUP, EXPORT_GROUP, BI_GROUP, API_GROUP)

_BUILTIN_PRODUCT_SPECS: dict[str, tuple[tuple[str, str, str], ...]] = {
    INGESTION_GROUP: (("dlt", "dpf.providers.dlt", "DltIngestionProvider"),),
    TRANSFORMATION_GROUP: (
        ("sqlmesh", "dpf.providers.sqlmesh", "SqlmeshTransformationProvider"),
        ("dbt", "dpf.providers.dbt", "DbtTransformationProvider"),
    ),
    EXPORT_GROUP: (("dlt", "dpf.providers.dlt", "DltExportProvider"),),
    BI_GROUP: (("streamlit", "dpf.providers.bi", "StreamlitBiProvider"),),
    API_GROUP: (("fastapi", "dpf.providers.api", "FastApiProvider"),),
}

_BUILTIN_WORKSPACE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("core_workspace", "dpf.providers.workspace", "CoreWorkspaceProvider"),
    ("github_actions", "dpf.providers.workspace", "GitHubActionsWorkspaceProvider"),
    ("codeowners", "dpf.providers.workspace", "CodeownersWorkspaceProvider"),
    ("dagster", "dpf.providers.extensions", "DagsterWorkspaceProvider"),
    ("catalog", "dpf.providers.extensions", "CatalogWorkspaceProvider"),
    ("tff", "dpf.providers.extensions", "TffWorkspaceProvider"),
    ("contracts", "dpf.providers.extensions", "ContractExporterWorkspaceProvider"),
)

_BUILTIN_POLICY_SPECS: tuple[tuple[str, str, str], ...] = (
    ("capability_fitness", "dpf.policy", "CapabilityFitnessPolicyRule"),
    ("mesh_fitness", "dpf.policy", "MeshFitnessPolicyRule"),
)


@dataclass(frozen=True)
class DiscoveredPlugin:
    """Metadata describing a built-in or external provider plugin."""

    group: str
    name: str
    source: str


def _instantiate_provider(module_path: str, class_name: str) -> Any:
    return getattr(importlib.import_module(module_path), class_name)()


def _builtin_product_providers() -> dict[str, list[ProductCapabilityProvider]]:
    return {
        group: [_instantiate_provider(mod, cls) for _, mod, cls in specs]
        for group, specs in _BUILTIN_PRODUCT_SPECS.items()
    }


def _builtin_workspace_providers() -> list[WorkspaceCapabilityProvider]:
    return [_instantiate_provider(mod, cls) for _, mod, cls in _BUILTIN_WORKSPACE_SPECS]


def _builtin_policy_rules() -> list[PolicyRule]:
    return [_instantiate_provider(mod, cls) for _, mod, cls in _BUILTIN_POLICY_SPECS]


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


def load_policy_rules() -> list[PolicyRule]:
    """Load ordered workspace policy/fitness rules (builtins + entry_points)."""
    by_name: dict[str, PolicyRule] = {r.name: r for r in _builtin_policy_rules()}
    for plugin, _ in _load_group_plugins(POLICY_GROUP):
        rule: PolicyRule = plugin  # type: ignore[assignment]
        by_name[rule.name] = rule
    return list(by_name.values())


def _list_group_sources(group: str, builtin_names: Iterable[str]) -> dict[str, str]:
    sources: dict[str, str] = {name: "builtin" for name in builtin_names}
    for ep in metadata.entry_points(group=group):
        dist_name = ep.dist.name if ep.dist else "external"
        ep_name = getattr(ep, "name", None)
        if dist_name == "dpf" and ep_name in sources:
            sources[ep_name] = f"entry_point:{dist_name}"
            continue
        cls_or_factory = ep.load()
        instance = cls_or_factory() if callable(cls_or_factory) else cls_or_factory
        sources[getattr(instance, "name", "unknown")] = f"entry_point:{dist_name}"
    return sources


def list_registered_providers() -> list[DiscoveredPlugin]:
    """List all active product and horizontal workspace providers."""
    items: list[DiscoveredPlugin] = []
    for group in PRODUCT_GROUPS:
        sources = _list_group_sources(
            group, (name for name, _, _ in _BUILTIN_PRODUCT_SPECS[group])
        )
        items.extend(
            DiscoveredPlugin(group=group, name=name, source=src)
            for name, src in sources.items()
        )

    ws_sources = _list_group_sources(
        WORKSPACE_GROUP, (name for name, _, _ in _BUILTIN_WORKSPACE_SPECS)
    )
    items.extend(
        DiscoveredPlugin(group=WORKSPACE_GROUP, name=name, source=src)
        for name, src in ws_sources.items()
    )

    policy_sources = _list_group_sources(
        POLICY_GROUP, (name for name, _, _ in _BUILTIN_POLICY_SPECS)
    )
    items.extend(
        DiscoveredPlugin(group=POLICY_GROUP, name=name, source=src)
        for name, src in policy_sources.items()
    )
    return items
