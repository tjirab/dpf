"""Pydantic v2 manifest schemas and YAML loaders for platform and data-product specs."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ProdEngine = Literal["snowflake", "bigquery", "postgres", "motherduck"]
_DPF_SPEC_RE = re.compile(r"^dpf(?:\s|$|[<>=!~@\[])", re.IGNORECASE)
_VERSION_OP_RE = re.compile(r"^(?:>=|<=|==|!=|~=|===|>|<)")
_CONSUME_REF_RE = re.compile(r"^([a-z][a-z0-9_]*)/([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*)$")


def parse_consume_ref(ref: str) -> tuple[str, str]:
    """Parse '<domain>/<name>.<mart>' into ('<domain>/<name>', '<mart>')."""
    match = _CONSUME_REF_RE.match(ref.strip())
    if not match:
        raise ValueError(
            f"Invalid consumes reference '{ref}': expected '<domain>/<name>.<mart>' "
            "(lowercase snake_case)"
        )
    domain, name, mart = match.groups()
    return f"{domain}/{name}", mart


def normalize_unmanaged_file(path_str: str) -> str:
    """Validate and normalize a product-relative unmanaged file path."""
    cleaned = path_str.strip().replace("\\", "/")
    if not cleaned:
        raise ValueError("unmanagedFiles entries cannot be empty")
    parsed = PurePosixPath(cleaned)
    if parsed.is_absolute() or ".." in parsed.parts or parsed.as_posix() in ("", "."):
        raise ValueError(
            f"Invalid unmanagedFiles path '{path_str}': "
            "must be a relative path inside the product directory"
        )
    return parsed.as_posix()


class _StrictModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class PlatformMetadata(_StrictModel):
    name: str = Field(min_length=1)


class PlatformDefaults(_StrictModel):
    python: str = "3.12"
    package_manager: Literal["uv"] = Field(default="uv", alias="packageManager")
    local_engine: Literal["duckdb"] = Field(default="duckdb", alias="localEngine")
    prod_engine: ProdEngine = Field(default="snowflake", alias="prodEngine")
    dpf_version: str | None = Field(default=None, alias="dpfVersion")

    @field_validator("dpf_version")
    @classmethod
    def _validate_dpf_version(cls, value: str | None) -> str | None:
        if value is not None and ('"' in value or "\n" in value or "\r" in value):
            raise ValueError("defaults.dpfVersion must be a single-line dependency specifier")
        return value

    @property
    def dpf_dependency(self) -> str | None:
        """Return PEP 508 dependency spec for dpf in dev dependencies, or None if disabled."""
        if self.dpf_version is None:
            return None
        spec = self.dpf_version.strip()
        if not spec:
            return None
        if _DPF_SPEC_RE.match(spec):
            return spec
        if _VERSION_OP_RE.match(spec):
            return f"dpf{spec}"
        if spec.startswith(("git+", "http://", "https://", "file://")):
            return f"dpf @ {spec}"
        if spec.startswith(("/", "./", "../")):
            return f"dpf @ {Path(spec).resolve().as_uri()}"
        return f"dpf=={spec}"


class ProviderPolicy(_StrictModel):
    allowed: list[str] = Field(min_length=1)
    default: str = Field(min_length=1)


class PlatformProviders(_StrictModel):
    ingestion: ProviderPolicy = Field(
        default_factory=lambda: ProviderPolicy(allowed=["dlt"], default="dlt")
    )
    transformation: ProviderPolicy = Field(
        default_factory=lambda: ProviderPolicy(allowed=["sqlmesh"], default="sqlmesh")
    )
    export: ProviderPolicy = Field(
        default_factory=lambda: ProviderPolicy(allowed=["dlt"], default="dlt")
    )
    bi: ProviderPolicy = Field(
        default_factory=lambda: ProviderPolicy(allowed=["streamlit"], default="streamlit")
    )
    api: ProviderPolicy = Field(
        default_factory=lambda: ProviderPolicy(allowed=["fastapi"], default="fastapi")
    )


class FitnessFunctionsPolicy(_StrictModel):
    """Configuration for Transformation Fitness Functions (tff) synthesis and CI gating."""

    enabled: bool = False
    fail_under: int | None = Field(default=None, alias="failUnder", ge=0, le=100)


class PlatformPolicies(_StrictModel):
    require_owner: bool = Field(default=True, alias="requireOwner")
    require_domain_tag: bool = Field(default=True, alias="requireDomainTag")
    enforce_managed_check_in_ci: bool = Field(default=True, alias="enforceManagedCheckInCI")
    require_mart_contracts: bool = Field(default=True, alias="requireMartContracts")
    generate_codeowners: bool = Field(default=True, alias="generateCodeowners")
    generate_dagster: bool = Field(default=False, alias="generateDagster")
    generate_catalog: bool = Field(default=False, alias="generateCatalog")
    fitness_functions: FitnessFunctionsPolicy = Field(
        default_factory=FitnessFunctionsPolicy, alias="fitnessFunctions"
    )
    require_merge_primary_key: bool = Field(default=True, alias="requireMergePrimaryKey")
    allow_custom_ingestion: bool = Field(default=True, alias="allowCustomIngestion")
    max_consumes_depth: int | None = Field(default=None, alias="maxConsumesDepth", ge=1)
    enforce_consumer_separation: bool = Field(
        default=False, alias="enforceConsumerSeparation"
    )
    allowed_export_destinations: list[str] | None = Field(
        default=None, alias="allowedExportDestinations"
    )


class PlatformConfig(_StrictModel):
    api_version: Literal["dpf.dev/v1alpha1"] = Field(
        default="dpf.dev/v1alpha1", alias="apiVersion"
    )
    kind: Literal["PlatformConfig"] = "PlatformConfig"
    metadata: PlatformMetadata
    defaults: PlatformDefaults = Field(default_factory=PlatformDefaults)
    providers: PlatformProviders = Field(default_factory=PlatformProviders)
    policies: PlatformPolicies = Field(default_factory=PlatformPolicies)


class ProductMetadata(_StrictModel):
    name: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9_]*$")
    domain: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9_]*$")
    owner: str = ""
    tags: list[str] = Field(default_factory=list)


class IngestionSource(_StrictModel):
    type: Literal["verified", "custom"] = "custom"
    name: str = Field(min_length=1)
    resources: list[str] = Field(min_length=1)
    write_disposition: Literal["merge", "append", "replace"] = Field(
        default="merge", alias="writeDisposition"
    )
    primary_key: str | list[str] | None = Field(default="id", alias="primaryKey")


class IngestionCapability(_StrictModel):
    provider: str = "dlt"
    source: IngestionSource | None = None
    sources: list[IngestionSource] = Field(default_factory=list)
    schedule: str | None = None

    @model_validator(mode="after")
    def _validate_sources(self) -> IngestionCapability:
        if self.source is not None and self.sources:
            raise ValueError("Ingestion capability cannot specify both 'source' and 'sources'")
        if self.source is None and not self.sources:
            raise ValueError(
                "Ingestion capability requires either 'source' or non-empty 'sources'"
            )
        seen: set[str] = set()
        for src in self.all_sources:
            for resource in src.resources:
                if resource in seen:
                    raise ValueError(f"Duplicate ingestion resource '{resource}' across sources")
                seen.add(resource)
        return self

    @property
    def all_sources(self) -> list[IngestionSource]:
        """Return configured ingestion sources normalized as a non-empty list."""
        return [self.source] if self.source is not None else list(self.sources)

    @property
    def all_resources(self) -> list[str]:
        """Return flattened resource table names across all configured sources."""
        return [res for src in self.all_sources for res in src.resources]


class MartContract(_StrictModel):
    unique_key: list[str] = Field(default_factory=list, alias="uniqueKey")
    not_null: list[str] = Field(default_factory=list, alias="notNull")


class MartSpec(_StrictModel):
    name: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9_]*$")
    contract: MartContract = Field(default_factory=MartContract)


class TransformationCapability(_StrictModel):
    provider: str = "sqlmesh"
    dialect: str = "duckdb"
    marts: list[MartSpec] = Field(default_factory=list)


class ExportTarget(_StrictModel):
    name: str = Field(min_length=1)
    from_mart: str = Field(min_length=1, alias="fromMart")
    destination: Literal[
        "filesystem", "duckdb", "postgres", "s3", "gcs", "webhook", "custom"
    ] = "filesystem"
    format: Literal["parquet", "jsonl", "table"] = "parquet"
    endpoint_env: str | None = Field(default=None, alias="endpointEnv")


class ExportCapability(_StrictModel):
    provider: str = "dlt"
    targets: list[ExportTarget] = Field(min_length=1)


class BiCapability(_StrictModel):
    provider: str = "streamlit"
    title: str | None = None
    port: int = Field(default=8501, ge=1, le=65535)


class ApiCapability(_StrictModel):
    provider: str = "fastapi"
    title: str | None = None
    port: int = Field(default=8000, ge=1, le=65535)


class ProductCapabilities(_StrictModel):
    ingestion: IngestionCapability | None = None
    transformation: TransformationCapability | None = None
    export: ExportCapability | None = None
    bi: BiCapability | None = None
    api: ApiCapability | None = None


class DataProduct(_StrictModel):
    api_version: Literal["dpf.dev/v1alpha1"] = Field(
        default="dpf.dev/v1alpha1", alias="apiVersion"
    )
    kind: Literal["DataProduct"] = "DataProduct"
    managed: bool = True
    unmanaged_files: list[str] = Field(default_factory=list, alias="unmanagedFiles")
    metadata: ProductMetadata
    consumes: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    capabilities: ProductCapabilities

    @field_validator("unmanaged_files")
    @classmethod
    def _validate_unmanaged_files(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for entry in value:
            norm = normalize_unmanaged_file(entry)
            if norm not in normalized:
                normalized.append(norm)
        return normalized

    @field_validator("dependencies")
    @classmethod
    def _validate_dependencies(cls, value: list[str]) -> list[str]:
        cleaned_deps: list[str] = []
        for entry in value:
            dep = entry.strip()
            if not dep:
                raise ValueError("dependencies entries cannot be empty")
            if '"' in dep or "\n" in dep or "\r" in dep:
                raise ValueError(
                    f"Invalid dependency '{entry}': "
                    "must be a single-line PEP 508 specifier without quotes"
                )
            if dep not in cleaned_deps:
                cleaned_deps.append(dep)
        return cleaned_deps

    @field_validator("consumes")
    @classmethod
    def _validate_consumes_refs(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for ref in value:
            upstream_id, mart = parse_consume_ref(ref)
            normalized.append(f"{upstream_id}.{mart}")
        return normalized

    @field_validator("capabilities")
    @classmethod
    def _require_at_least_one_capability(cls, value: ProductCapabilities) -> ProductCapabilities:
        if not any([value.ingestion, value.transformation, value.export, value.bi, value.api]):
            raise ValueError("DataProduct must declare at least one capability")
        return value

    @property
    def qualified_id(self) -> str:
        """Return canonical '<domain>/<name>' identifier."""
        return f"{self.metadata.domain}/{self.metadata.name}"

    @property
    def slug(self) -> str:
        """Return underscore-joined identifier '<domain>_<name>'."""
        return f"{self.metadata.domain}_{self.metadata.name}"


class LoadedProduct(_StrictModel):
    """DataProduct paired with its source directory relative to monorepo root."""

    manifest: DataProduct
    path: Path


def _load_yaml_dict(file_path: Path) -> dict:
    raw = yaml.safe_load(file_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {file_path}")
    return raw


def load_platform_config(root: Path) -> PlatformConfig:
    """Load and validate platform.yaml from the monorepo root."""
    platform_file = root / "platform.yaml"
    if not platform_file.is_file():
        raise FileNotFoundError(f"platform.yaml not found at {platform_file}")
    return PlatformConfig.model_validate(_load_yaml_dict(platform_file))


def discover_products(root: Path) -> list[LoadedProduct]:
    """Discover and validate all products/*/*/data-product.yaml manifests."""
    products_dir = root / "products"
    if not products_dir.is_dir():
        return []

    loaded: list[LoadedProduct] = []
    for manifest_path in sorted(products_dir.glob("*/*/data-product.yaml")):
        product_dir = manifest_path.parent
        manifest = DataProduct.model_validate(_load_yaml_dict(manifest_path))
        expected_rel = Path("products") / manifest.metadata.domain / manifest.metadata.name
        actual_rel = product_dir.relative_to(root)
        if actual_rel != expected_rel:
            raise ValueError(
                f"Product directory '{actual_rel}' does not match metadata '{expected_rel}'"
            )
        loaded.append(LoadedProduct(manifest=manifest, path=actual_rel))
    return loaded


def load_captured_raw_schemas(product_dir: Path) -> dict[str, dict[str, str]]:
    """Load optional schemas/raw.yaml captured from DuckDB, returning {table: {col: type}}."""
    raw_file = product_dir / "schemas" / "raw.yaml"
    if not raw_file.is_file():
        return {}
    data = yaml.safe_load(raw_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}
    tables = data.get("tables", {})
    if not isinstance(tables, dict):
        return {}
    return {
        str(table): {str(col): str(dtype) for col, dtype in cols.items()}
        for table, cols in tables.items()
        if isinstance(cols, dict)
    }
