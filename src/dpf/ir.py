"""Two-pass Intermediate Representation (IR) and provider protocols."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from dpf.models import DataProduct, MartContract, PlatformConfig


class FileOwnership(StrEnum):
    """Controls how the synthesizer manages a target file."""

    MANAGED = "managed"
    SCAFFOLD = "scaffold"


@dataclass(frozen=True)
class FileSpec:
    """Target file emitted by a product or workspace capability provider."""

    relative_path: Path
    content: str
    ownership: FileOwnership = FileOwnership.MANAGED


@dataclass(frozen=True)
class ExposedDataset:
    """Raw dataset emitted by ingestion for downstream contract wiring."""

    schema_name: str
    table_names: list[str]
    primary_key: str | list[str] | None = None
    table_columns: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class ExposedMart:
    """Contracted transformation mart exposed to export or horizontal consumers."""

    schema_name: str
    name: str
    unique_key: list[str] = field(default_factory=list)
    not_null: list[str] = field(default_factory=list)
    columns: dict[str, str] = field(default_factory=dict)
    product_path: str = ""


def mart_contract_columns(contract: MartContract) -> dict[str, str]:
    """Derive deterministic external-model column stubs from a mart contract."""
    cols: dict[str, str] = {}
    for col in [*contract.unique_key, *contract.not_null]:
        if col not in cols:
            cols[col] = "TEXT"
    if not cols:
        cols = {"id": "TEXT", "sample_value": "BIGINT"}
    return cols


def collect_serving_marts(product_ir: ProductIR) -> list[ExposedMart]:
    """Return deduplicated consumed + locally exposed marts for serving capabilities."""
    marts: list[ExposedMart] = []
    seen: set[tuple[str, str]] = set()
    for mart in [*product_ir.consumed_marts, *product_ir.exposed_marts]:
        key = (mart.schema_name, mart.name)
        if key not in seen:
            seen.add(key)
            marts.append(mart)
    return marts


def collect_staging_tables(product_ir: ProductIR) -> list[tuple[str, str]]:
    """Return deduplicated `(raw_schema, table_name)` pairs across exposed datasets."""
    tables: list[tuple[str, str]] = []
    seen: set[str] = set()
    for ds in product_ir.exposed_datasets:
        for table in ds.table_names:
            if table not in seen:
                seen.add(table)
                tables.append((ds.schema_name, table))
    return tables


def collect_local_duckdb_attachments(product_ir: ProductIR) -> list[dict[str, str]]:
    """Build deterministic local DuckDB ATTACH metadata for consumed upstream marts."""
    attachments: list[dict[str, str]] = []
    seen_schemas: set[str] = set()
    transform_dir = posixpath.join(product_ir.product_path.as_posix(), "transform")
    for mart in product_ir.consumed_marts:
        if not mart.product_path or mart.schema_name in seen_schemas:
            continue
        seen_schemas.add(mart.schema_name)
        upstream_db = posixpath.join(mart.product_path, "local_data", "warehouse.duckdb")
        rel_path = posixpath.relpath(upstream_db, transform_dir)
        attachments.append(
            {
                "alias": f"up_{mart.schema_name}",
                "schema": mart.schema_name,
                "env_var": f"DPF_UPSTREAM_{mart.schema_name.upper()}_DUCKDB",
                "rel_path": rel_path,
            }
        )
    return attachments


def build_mart_registry_entries(
    marts: list[ExposedMart],
    base: Path,
) -> list[tuple[str, str]]:
    """Build `(mart_id, repr(metadata))` pairs for BI/API generated mart registries."""
    entries: list[tuple[str, str]] = []
    base_posix = base.as_posix()
    for mart in marts:
        target_db = (
            f"{mart.product_path}/local_data/warehouse.duckdb"
            if mart.product_path
            else f"{base_posix}/local_data/warehouse.duckdb"
        )
        entries.append(
            (
                f"{mart.schema_name}.{mart.name}",
                repr(
                    {
                        "id": f"{mart.schema_name}.{mart.name}",
                        "schema": mart.schema_name,
                        "name": mart.name,
                        "columns": list(mart.columns.keys()),
                        "unique_key": mart.unique_key,
                        "not_null": mart.not_null,
                        "local_duckdb": target_db,
                        "local_duckdb_rel": posixpath.relpath(target_db, base_posix),
                    }
                ),
            )
        )
    return entries


@dataclass
class ProductIR:
    """Pass 1 intermediate representation for a single data product."""

    manifest: DataProduct
    product_path: Path
    raw_schemas: dict[str, dict[str, str]] = field(default_factory=dict)
    dependencies: list[str] = field(default_factory=list)
    custom_dependencies: list[str] = field(default_factory=list)
    prod_dependencies: list[str] = field(default_factory=list)
    exposed_datasets: list[ExposedDataset] = field(default_factory=list)
    exposed_marts: list[ExposedMart] = field(default_factory=list)
    consumed_marts: list[ExposedMart] = field(default_factory=list)
    files: list[FileSpec] = field(default_factory=list)

    @property
    def package_name(self) -> str:
        """Return workspace member Python package name."""
        return f"dpf-{self.manifest.metadata.domain}-{self.manifest.metadata.name}"


@dataclass
class WorkspaceIR:
    """Pass 2 intermediate representation across the entire monorepo."""

    platform: PlatformConfig
    products: list[ProductIR]
    unmanaged_files: set[Path] = field(default_factory=set)
    files: list[FileSpec] = field(default_factory=list)


class ProductCapabilityProvider(Protocol):
    """Pass 1 provider: resolves a single capability inside a data product."""

    name: str

    def resolve(self, platform: PlatformConfig, product_ir: ProductIR) -> list[FileSpec]:
        """Populate product_ir metadata/contracts and return files to synthesize."""


class WorkspaceCapabilityProvider(Protocol):
    """Pass 2 horizontal provider: synthesizes workspace-wide files from all ProductIRs."""

    name: str

    def resolve(self, workspace_ir: WorkspaceIR) -> list[FileSpec]:
        """Return workspace-level files derived from platform + all products."""
