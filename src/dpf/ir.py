"""Two-pass Intermediate Representation (IR) and provider protocols."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from dpf.models import DataProduct, PlatformConfig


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


@dataclass
class ProductIR:
    """Pass 1 intermediate representation for a single data product."""

    manifest: DataProduct
    product_path: Path
    raw_schemas: dict[str, dict[str, str]] = field(default_factory=dict)
    dependencies: list[str] = field(default_factory=list)
    exposed_datasets: list[ExposedDataset] = field(default_factory=list)
    exposed_marts: list[ExposedMart] = field(default_factory=list)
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
