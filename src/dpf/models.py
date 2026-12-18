"""Pydantic v2 manifest schemas and YAML loaders for platform and data-product specs."""

from __future__ import annotations

import os
import re
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ProdEngine = Literal["snowflake", "bigquery", "postgres", "motherduck", "databricks"]
ProdAuth = Literal["auto", "password", "key_pair", "oidc"]
SecretProvider = Literal["env", "aws_secrets_manager", "gcp_secret_manager", "vault"]
SqlmeshStateBackend = Literal["auto", "postgres", "engine"]
EnforcementMode = Literal["warn", "ratchet", "error"]
_DPF_SPEC_RE = re.compile(r"^dpf(?:\s|$|[<>=!~@\[])", re.IGNORECASE)
_VERSION_OP_RE = re.compile(r"^(?:>=|<=|==|!=|~=|===|>|<)")
_CONSUME_REF_RE = re.compile(r"^([a-z][a-z0-9_]*)/([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*)$")
_PRODUCTS_DIR_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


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
    prod_environment: str = Field(default="prod", alias="prodEnvironment")
    prod_auth: ProdAuth = Field(default="auto", alias="prodAuth")
    secret_provider: SecretProvider = Field(default="env", alias="secretProvider")
    sqlmesh_state_backend: SqlmeshStateBackend = Field(
        default="auto", alias="sqlmeshStateBackend"
    )
    sqlmesh_state_schema: str | None = Field(default=None, alias="sqlmeshStateSchema")
    dpf_version: str | None = Field(default=None, alias="dpfVersion")
    products_dir: str = Field(default="products", alias="productsDir")

    @field_validator("sqlmesh_state_schema")
    @classmethod
    def _validate_sqlmesh_state_schema(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not _ENV_VAR_NAME_RE.match(cleaned):
            raise ValueError(
                f"defaults.sqlmeshStateSchema '{value}' must match ^[A-Za-z_][A-Za-z0-9_]*$"
            )
        return cleaned

    @model_validator(mode="after")
    def _validate_sqlmesh_state_backend(self) -> PlatformDefaults:
        if self.prod_engine == "databricks" and self.sqlmesh_state_backend == "engine":
            raise ValueError(
                "defaults.sqlmeshStateBackend='engine' is not supported with "
                "prodEngine='databricks'; use 'auto' or 'postgres'"
            )
        return self

    @field_validator("prod_environment")
    @classmethod
    def _validate_prod_environment(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(
            ch in ('"', "'", "\\") or ord(ch) < 32 or ord(ch) == 127 for ch in value
        ):
            raise ValueError(
                "defaults.prodEnvironment must be a non-empty single-line environment name"
            )
        return cleaned

    @field_validator("products_dir")
    @classmethod
    def _validate_products_dir(cls, value: str) -> str:
        if "\n" in value or "\r" in value or "\\" in value:
            raise ValueError(
                "defaults.productsDir must be a relative POSIX path without backslashes or newlines"
            )
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("defaults.productsDir must be a non-empty relative path")
        if cleaned in (".", "./"):
            return "."
        if cleaned.startswith("./"):
            cleaned = cleaned[2:]
        cleaned = cleaned.rstrip("/")
        if not cleaned or cleaned.startswith("/"):
            raise ValueError(
                "defaults.productsDir must be a relative path inside the repository"
            )
        segments = cleaned.split("/")
        if any(
            seg in ("", ".", "..") or not _PRODUCTS_DIR_SEGMENT_RE.match(seg)
            for seg in segments
        ):
            raise ValueError(
                "defaults.productsDir must be '.' or safe relative POSIX path segments "
                "(letters, digits, '.', '_', '-')"
            )
        return "/".join(segments)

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


class PolicyWaiver(_StrictModel):
    """Scoped, time-boxed exception waiving a policy rule until an expiry date."""

    rule: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    expires: date
    scope: str | None = None

    @field_validator("rule", "reason")
    @classmethod
    def _validate_non_empty_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Waiver 'rule' and 'reason' must be non-empty")
        return cleaned

    @field_validator("expires", mode="before")
    @classmethod
    def _validate_expires(cls, value: object) -> object:
        if isinstance(value, (datetime, bool, int, float)):
            raise ValueError("Waiver 'expires' must be an ISO date (YYYY-MM-DD)")
        return value

    @field_validator("scope")
    @classmethod
    def _validate_scope(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Waiver 'scope' cannot be blank when specified")
        return cleaned


class PlatformPolicies(_StrictModel):
    require_owner: bool = Field(default=True, alias="requireOwner")
    require_domain_tag: bool = Field(default=True, alias="requireDomainTag")
    enforce_managed_check_in_ci: bool = Field(default=True, alias="enforceManagedCheckInCI")
    require_mart_contracts: bool = Field(default=True, alias="requireMartContracts")
    manage_root_pyproject: bool = Field(default=True, alias="manageRootPyproject")
    manage_gitignore: bool = Field(default=True, alias="manageGitignore")
    generate_ci_workflow: bool = Field(default=True, alias="generateCiWorkflow")
    generate_product_workflows: bool = Field(default=True, alias="generateProductWorkflows")
    generate_codeowners: bool = Field(default=True, alias="generateCodeowners")
    generate_dagster: bool = Field(default=False, alias="generateDagster")
    generate_catalog: bool = Field(default=False, alias="generateCatalog")
    generate_contracts: bool = Field(default=False, alias="generateContracts")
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
    enforcement: dict[str, EnforcementMode] = Field(default_factory=dict)

    @field_validator("enforcement")
    @classmethod
    def _validate_enforcement(
        cls, value: dict[str, EnforcementMode]
    ) -> dict[str, EnforcementMode]:
        cleaned: dict[str, EnforcementMode] = {}
        for key, mode in value.items():
            rule_key = key.strip()
            if not rule_key:
                raise ValueError("policies.enforcement rule keys cannot be empty")
            cleaned[rule_key] = mode
        return cleaned


class PlatformConfig(_StrictModel):
    api_version: Literal["dpf.dev/v1alpha1"] = Field(
        default="dpf.dev/v1alpha1", alias="apiVersion"
    )
    kind: Literal["PlatformConfig"] = "PlatformConfig"
    metadata: PlatformMetadata
    defaults: PlatformDefaults = Field(default_factory=PlatformDefaults)
    providers: PlatformProviders = Field(default_factory=PlatformProviders)
    policies: PlatformPolicies = Field(default_factory=PlatformPolicies)
    waivers: list[PolicyWaiver] = Field(default_factory=list)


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

    @field_validator("endpoint_env")
    @classmethod
    def _validate_endpoint_env(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not _ENV_VAR_NAME_RE.match(cleaned):
            raise ValueError(
                f"Invalid endpointEnv '{value}': must match ^[A-Za-z_][A-Za-z0-9_]*$"
            )
        return cleaned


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
    waivers: list[PolicyWaiver] = Field(default_factory=list)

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

    @model_validator(mode="after")
    def _validate_waiver_scopes(self) -> DataProduct:
        for waiver in self.waivers:
            if waiver.scope is not None and waiver.scope != self.qualified_id:
                raise ValueError(
                    f"Product waiver scope '{waiver.scope}' does not match product "
                    f"'{self.qualified_id}'"
                )
        return self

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


_DISCOVERY_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".sqlmesh",
        ".cache",
        "target",
        "dbt_packages",
        "local_data",
        "logs",
    }
)


def resolve_products_dir(root: Path, products_dir: str | Path | None = None) -> Path:
    """Resolve the configured relative products root directory for a workspace."""
    if products_dir is not None:
        return Path(products_dir)
    if (root / "platform.yaml").is_file():
        return Path(load_platform_config(root).defaults.products_dir)
    return Path("products")


def resolve_products_root(root: Path, products_dir: str | Path | None = None) -> Path:
    """Return the products search root directory under `root`."""
    rel = resolve_products_dir(root, products_dir)
    return root if rel == Path(".") else root / rel


def discover_products(
    root: Path, *, products_dir: str | Path | None = None
) -> list[LoadedProduct]:
    """Discover and validate data-product.yaml manifests under the configured products root."""
    rel_products_dir = resolve_products_dir(root, products_dir)
    search_root = root if rel_products_dir == Path(".") else root / rel_products_dir
    if not search_root.is_dir():
        return []

    manifest_paths: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(search_root, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _DISCOVERY_IGNORED_DIRS and not (current_dir / d).is_symlink()
        )
        if "data-product.yaml" in filenames:
            candidate = current_dir / "data-product.yaml"
            if not candidate.is_symlink():
                manifest_paths.append(candidate)

    loaded: list[LoadedProduct] = []
    for manifest_path in sorted(manifest_paths):
        product_dir = manifest_path.parent
        manifest = DataProduct.model_validate(_load_yaml_dict(manifest_path))
        actual_rel = product_dir.relative_to(root)
        if manifest.managed:
            expected_rel = (
                Path(manifest.metadata.domain) / manifest.metadata.name
                if rel_products_dir == Path(".")
                else rel_products_dir / manifest.metadata.domain / manifest.metadata.name
            )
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
