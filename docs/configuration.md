# Manifest Configuration

All manifests use `apiVersion: dpf.dev/v1alpha1` and are validated with strict Pydantic v2 models (`extra="forbid"`, `populate_by_name=True` in [`dpf.models`](api/models.md)). Unknown keys fail validation immediately.

---

## `platform.yaml` (`PlatformConfig`)

Located at the monorepo root and owned by the platform engineering team.

```yaml
apiVersion: dpf.dev/v1alpha1
kind: PlatformConfig
metadata:
  name: acme-platform
defaults:
  python: "3.12"
  packageManager: uv
  localEngine: duckdb
  prodEngine: snowflake
  prodEnvironment: prod
  prodAuth: auto
  secretProvider: env
  sqlmeshStateBackend: auto
  sqlmeshStateSchema: null
  dpfVersion: null
  productsDir: products
providers:
  ingestion:
    allowed: [dlt]
    default: dlt
  transformation:
    allowed: [sqlmesh, dbt]
    default: sqlmesh
  export:
    allowed: [dlt]
    default: dlt
  bi:
    allowed: [streamlit]
    default: streamlit
  api:
    allowed: [fastapi]
    default: fastapi
policies:
  requireOwner: true
  requireDomainTag: true
  enforceManagedCheckInCI: true
  requireMartContracts: true
  manageRootPyproject: true
  manageGitignore: true
  generateCiWorkflow: true
  generateProductWorkflows: true
  generateCodeowners: true
  generateDagster: false
  generateCatalog: false
  generateContracts: false
  allowedExportDestinations: null
```

### Field Reference

| Section | Field | Type / Values | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `metadata` | `name` | `str` (non-empty) | — | Root `uv` workspace package name. |
| `defaults` | `python` | `str` | `"3.12"` | Minimum Python version (`requires-python`) for workspace packages. |
| `defaults` | `packageManager` | `"uv"` | `"uv"` | Workspace package manager. |
| `defaults` | `localEngine` | `"duckdb"` | `"duckdb"` | Local development warehouse engine. |
| `defaults` | `prodEngine` | `"snowflake" \| "bigquery" \| "postgres" \| "motherduck" \| "databricks"` | `"snowflake"` | Production warehouse target compiled into `ingest`, `transform`, `export`, `bi`, and `api` templates. |
| `defaults` | `prodEnvironment` | `str` | `"prod"` | GitHub Actions deployment `environment` targeted by synthesized `.github/workflows/product-<domain>-<name>.yml` workflows. |
| `defaults` | `prodAuth` | `"auto" \| "password" \| "key_pair" \| "oidc"` | `"auto"` | Production warehouse authentication mode (enables key-pair/OIDC templates and runtime auth selection). |
| `defaults` | `secretProvider` | `"env" \| "aws_secrets_manager" \| "gcp_secret_manager" \| "vault"` | `"env"` | Secret-provider hook backend hydrated before prod warehouse reads/writes (`DPF_SECRET_PROVIDER` / `DPF_SECRET_HOOK`). |
| `defaults` | `sqlmeshStateBackend` | `"auto" \| "postgres" \| "engine"` | `"auto"` | Production SQLMesh `state_connection` fallback strategy (`auto`: external Postgres via `DPF_SQLMESH_STATE_URL` / `DPF_SQLMESH_STATE_HOST`, falling back to `postgres` on `databricks` or the warehouse connection on other engines; `postgres`: always use Postgres state fallback and include `sqlmesh[postgres]` in `prod` extras; `engine`: always use the warehouse connection, disallowed on `databricks`). |
| `defaults` | `sqlmeshStateSchema` | `str \| null` | `null` | Optional SQLMesh `state_schema` name emitted on the `prod` gateway (overridable at runtime via `DPF_SQLMESH_STATE_SCHEMA`). |
| `defaults` | `dpfVersion` | `str \| null` | `null` | Optional PEP 508 specifier, version, VCS/file URL, or path added to root `[dependency-groups].dev`. When `null`, CI installs `dpf` via `uv tool install`. |
| `defaults` | `productsDir` | `str` | `"products"` | Relative directory root scanned for `data-product.yaml` manifests (use `"."` for brownfield repos where projects live at the repo root or custom subdirectories). |
| `providers` | `<capability>.allowed` | `list[str]` (min 1) | builtin provider | Allow-listed provider names for `ingestion`, `transformation`, `export`, `bi`, and `api`. |
| `providers` | `<capability>.default` | `str` | builtin provider | Default provider used by `dpf product add`. |
| `policies` | `requireOwner` | `bool` | `true` | Require non-empty `metadata.owner` on every product. |
| `policies` | `requireDomainTag` | `bool` | `true` | Require at least one `metadata.tags` entry on every product. |
| `policies` | `enforceManagedCheckInCI` | `bool` | `true` | Include the `dpf check` validation step inside synthesized `.github/workflows/dpf-check.yml`. |
| `policies` | `requireMartContracts` | `bool` | `true` | Require at least one mart and require every mart contract to declare `uniqueKey` or `notNull`. |
| `policies` | `manageRootPyproject` | `bool` | `true` | Synthesize the root dev/tooling `pyproject.toml` via `CoreWorkspaceProvider`. Set `false` in brownfield repositories with existing packaging. |
| `policies` | `manageGitignore` | `bool` | `true` | Synthesize the root `.gitignore` via `CoreWorkspaceProvider`. Set `false` to preserve an existing `.gitignore`. |
| `policies` | `generateCiWorkflow` | `bool` | `true` | Emit `.github/workflows/dpf-check.yml` via `GitHubActionsWorkspaceProvider`. |
| `policies` | `generateProductWorkflows` | `bool` | `true` | Emit per-product `.github/workflows/product-<domain>-<name>.yml` files for managed products. |
| `policies` | `generateCodeowners` | `bool` | `true` | Emit `.github/CODEOWNERS` mapping product paths to `metadata.owner`. |
| `policies` | `generateDagster` | `bool` | `false` | Emit `orchestration/dagster_definitions.py` via `DagsterWorkspaceProvider`. |
| `policies` | `generateCatalog` | `bool` | `false` | Emit `catalog/catalog.yaml`, `catalog/CATALOG.md`, and `catalog/index.html` via `CatalogWorkspaceProvider`. |
| `policies` | `generateContracts` | `bool` | `false` | Emit `contracts/contracts.yaml`, `contracts/openapi.yaml`, and `contracts/schemas/*.schema.json` via `ContractExporterWorkspaceProvider`. |
| `policies` | `allowedExportDestinations` | `list[str] \| null` | `null` | Optional allow-list restricting `export.targets[].destination`. |
| `policies` | `enforcement` | `dict[str, "warn" \| "ratchet" \| "error"]` | `{}` | Per-rule enforcement tier (`warn`: report only, `ratchet`: grandfather `.dpf-baseline.json` entries and fail on new violations, `error`: always fail CI). |
| `waivers` | `waivers` | `list[PolicyWaiver]` | `[]` | Platform-level time-boxed policy waivers (`rule`, `reason`, `expires`, optional `scope`). |

### Tiered Enforcement & Expiring Waivers

Configure per-rule enforcement in `platform.yaml` under `policies.enforcement`:

```yaml
policies:
  enforcement:
    require_owner: warn
    require_mart_contracts: ratchet
    allow_custom_ingestion: error
waivers:
  - rule: require_domain_tag
    scope: billing/invoices # omit or use "*" for workspace-wide
    reason: "Legacy product awaiting domain classification"
    expires: 2026-12-31
```

- **Built-in `rule_id` values**: `duplicate_product`, `require_owner`, `require_domain_tag`, `provider_allowlist`, `bi_requires_mart`, `api_requires_mart`, `require_mart_contracts`, `export_mart_exists`, `allowed_export_destinations`, `consumes_self`, `consumes_target_exists`, `consumes_mart_exists`, `consumes_cycle`, `require_merge_primary_key`, `allow_custom_ingestion`, `enforce_consumer_separation`, `max_consumes_depth` (and external `dpf.policies` plugin names). Both `snake_case` and `camelCase` keys are accepted.
- **`ratchet` mode & `.dpf-baseline.json`**: Run `dpf check --update-baseline` to record active `ratchet`-mode violations in `.dpf-baseline.json` at the monorepo root. Baselined violations render as warnings and exit `0`; any newly introduced violation fails with exit code `2`.
- **Expiring waivers**: Waivers may be declared on `platform.yaml` or on an individual `data-product.yaml`. Once `expires` (`YYYY-MM-DD`) is in the past, the waiver stops suppressing the underlying rule and emits a blocking `expired_waiver` error.

---

## `products/<domain>/<name>/data-product.yaml` (`DataProduct`)

Discovered automatically under `defaults.productsDir` (default `products/`). Managed products (`managed: true`) must match `<productsDir>/<domain>/<name>/` with lowercase `snake_case` identifiers (`^[a-z][a-z0-9_]*$`). Unmanaged or adopted products (`managed: false`) may reside at any path inside `defaults.productsDir`.

```yaml
apiVersion: dpf.dev/v1alpha1
kind: DataProduct
managed: true
unmanagedFiles:
  - transform/config.yaml
metadata:
  name: invoices
  domain: billing
  owner: "@acme/billing-data"
  tags: [billing, tier-1]
consumes:
  - core/customers.dim_customers
dependencies:
  - "httpx>=0.27.0"
capabilities:
  ingestion:
    provider: dlt
    schedule: "0 * * * *"
    sources:
      - type: custom
        name: billing_api
        resources: [invoices, line_items]
        writeDisposition: merge
        primaryKey: id
  transformation:
    provider: sqlmesh
    dialect: duckdb
    marts:
      - name: mart_invoices
        contract:
          uniqueKey: [invoice_id]
          notNull: [invoice_id, customer_id]
  export:
    provider: dlt
    targets:
      - name: invoices_parquet
        fromMart: mart_invoices
        destination: filesystem
        format: parquet
  bi:
    provider: streamlit
    title: Billing Invoices
    port: 8501
  api:
    provider: fastapi
    title: Billing Invoices API
    port: 8000
```

### Rules & Validation Summary

- **At least one capability** must be configured (`ingestion`, `transformation`, `export`, `bi`, or `api`).
- **`unmanagedFiles`**: Optional list of product-relative paths (e.g. `pyproject.toml`, `ingest/pipeline.py`) opted out of `dpf sync` and `dpf check` without ejecting the entire product (`managed: false`). Absolute paths and `..` traversal are rejected. Populate automatically with `dpf product eject <domain>/<name> --file <relpath>`.
- **`dependencies`**: Optional list of single-line PEP 508 dependency specifiers added only to that product's isolated `products/<domain>/<name>/pyproject.toml`.
- **`ingestion`**: Declare either `source` (single `IngestionSource`) or `sources` (non-empty `list[IngestionSource]`), never both. Resource names across sources in the same product must be unique.
- **`consumes`**: Entries must match `<domain>/<name>.<mart>` (lowercase `snake_case`). `validate_workspace()` rejects unknown upstream products, unknown upstream marts, self-references, and dependency cycles.
- **`export`**: When `transformation` is configured, `export.targets[].fromMart` must reference a mart declared in `transformation.marts`.
- **`bi` / `api`**: Must declare at least one entry in `consumes` or local `transformation.marts`.
- **`waivers`**: Optional list of scoped, time-boxed exceptions (`rule`, `reason`, `expires` as `YYYY-MM-DD`, optional `scope` matching `<domain>/<name>`). Expired waivers automatically revert to violations and fail `dpf check` with an `expired_waiver` error.
