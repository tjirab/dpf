# Data Product Factory (`dpf`) Architecture

## 1. Overview & Design Philosophy

Data Product Factory (`dpf`) is a **compile-time monorepo synthesizer and lifecycle manager** for data platforms built on `dlt`, `SQLMesh`, `dbt-core`, `DuckDB`, `Streamlit`, `FastAPI`, `uv`, and GitHub Actions.

Rather than wrapping underlying tools in a custom runtime abstraction, `dpf` follows a **Projen-style synthesis model**:

- **Compile, don't wrap:** `dpf` reads declarative YAML manifests (`platform.yaml` and `products/<domain>/<name>/data-product.yaml`) and compiles them into native `dlt` Python pipelines, `SQLMesh` or `dbt-core` configs/models/tests, `Streamlit` apps, `FastAPI` services, `uv` workspace manifests, and GitHub Actions workflows.
- **Zero runtime lock-in:** Once synthesized, data products execute directly with standard `python`, `dlt`, `sqlmesh`, `dbt`, `streamlit`, and `uvicorn` CLIs. Any product can opt out permanently via `dpf product eject <domain>/<name>`.
- **Two-persona separation:**
  - **Platform engineering** owns `platform.yaml` (target production engine, approved providers, governance policies, CI enforcement).
  - **Domain teams** own `products/<domain>/<name>/data-product.yaml`, custom ingestion extractors, SQL transformations, BI apps, and unit tests.

> For product vision, non-goals, and the sequenced roadmap, see [product.md](product.md). For the threat model, security invariants, and hardening backlog, see [SECURITY.md](https://github.com/tjirab/dpf/blob/main/SECURITY.md). For step-by-step **Platform Engineer** and **Domain Engineer** workflows, the complete `[MANAGED]` vs `[SCAFFOLD]` ownership matrix, and a capability-by-capability glue walkthrough, see [workflows.md](workflows.md).

---

## 2. High-Level System Architecture

```mermaid
flowchart TB
    subgraph Inputs["Declarative Inputs & State"]
        PlatformYAML["platform.yaml<br/>(PlatformConfig)"]
        ProductYAML["products/&lt;domain&gt;/&lt;name&gt;/data-product.yaml<br/>(DataProduct)"]
        RawYAML["schemas/raw.yaml<br/>(Optional DuckDB Snapshot)"]
    end

    subgraph Core["dpf Compiler & Governance Core"]
        Models["models.py<br/>Load & Pydantic v2 Validate"]
        Policy["policy.py<br/>validate_workspace()"]
        Plugins["plugins.py<br/>Builtins + entry_points"]
        Engine["engine.py + ir.py<br/>Two-Pass Resolution<br/>(ProductIR -> WorkspaceIR)"]
        Synth["synthesizer.py<br/>Plan, Render, SHA-256 Drift & Prune"]
    end

    subgraph Outputs["Synthesized Monorepo Artifacts"]
        ProductFiles["Per-Product Files<br/>pyproject.toml, .dlt/*, ingest/*,<br/>transform/*, export/*"]
        WorkspaceFiles["Workspace & CI Files<br/>pyproject.toml, .gitignore,<br/>.github/workflows/*, .github/CODEOWNERS"]
    end

    subgraph Lifecycle["Local Dev & CI Lifecycle"]
        Runner["runner.py<br/>dpf dev / doctor / eject"]
        Affected["affected.py<br/>dpf affected (git diff)"]
    end

    PlatformYAML --> Models
    ProductYAML --> Models
    RawYAML --> Engine

    Models --> Policy
    Models --> Engine
    Plugins --> Engine
    Engine --> Synth

    Synth --> ProductFiles
    Synth --> WorkspaceFiles

    ProductFiles --> Runner
    PlatformYAML --> Affected
    ProductFiles --> Affected
```

### Module Map

| Module | Responsibility |
| :--- | :--- |
| `src/dpf/models.py` | Strict Pydantic v2 schemas (`PlatformConfig`, `DataProduct`), YAML loaders, product discovery, and `schemas/raw.yaml` loading. |
| `src/dpf/policy.py` | Cross-product and cross-capability governance checks (`validate_workspace`). |
| `src/dpf/ir.py` | Intermediate representation dataclasses (`ProductIR`, `WorkspaceIR`, `ExposedDataset`, `ExposedMart`, `FileSpec`, `FileOwnership`) and provider protocols. |
| `src/dpf/plugins.py` | Built-in provider registry and dynamic `importlib.metadata.entry_points` discovery. |
| `src/dpf/engine.py` | Two-pass compilation orchestrator (`resolve_workspace`). |
| `src/dpf/providers/dlt.py` | `DltIngestionProvider` and `DltExportProvider` (Pass 1). |
| `src/dpf/providers/sqlmesh.py` | `SqlmeshTransformationProvider` (Pass 1). |
| `src/dpf/providers/dbt.py` | `DbtTransformationProvider` (Pass 1). |
| `src/dpf/providers/bi.py` | `StreamlitBiProvider` (Pass 1). |
| `src/dpf/providers/api.py` | `FastApiProvider` (Pass 1). |
| `src/dpf/providers/workspace.py` | `CoreWorkspaceProvider`, `GitHubActionsWorkspaceProvider`, and `CodeownersWorkspaceProvider` (Pass 2). |
| `src/dpf/providers/extensions.py` | `DagsterWorkspaceProvider`, `CatalogWorkspaceProvider`, `TffWorkspaceProvider`, and `ContractExporterWorkspaceProvider` (Pass 2). |
| `src/dpf/explorer.py` | Deterministic interactive catalog builder, `dpf lineage` graph queries, and `dpf explore` HTML/HTTP server (`127.0.0.1`). |
| `src/dpf/templates/` | Jinja2 templates rendered with `StrictUndefined` via `render_template`, including shared runtime partials (`_partials/marts_runtime.py.j2`, `_partials/secret_hooks.py.j2`). |
| `src/dpf/synthesizer.py` | Idempotent sync planner, SHA-256 managed header rendering, drift verification, orphan detection, and `--prune` deletion. |
| `src/dpf/lifecycle.py` | Product and workspace lifecycle mutation helpers (`add`, `update`, `remove`, capability/mart/source/consume/export-target operations). |
| `src/dpf/adopt.py` | In-place brownfield inspection and `managed: false` `data-product.yaml` scaffolding (`dpf product adopt`). |
| `src/dpf/upgrade.py` | Self-upgrade helper installing or updating the local `dpf` CLI via `uv tool install` (`dpf upgrade`). |
| `src/dpf/runner.py` | Local DuckDB dev pipeline (`dpf dev`), schema introspection (`capture_raw_schemas`), toolchain checks (`collect_doctor_checks`), and `eject_product`. |
| `src/dpf/diagnostics.py` | Workspace/product status inspection (`dpf status`) and categorized environment/workspace/product diagnostics (`dpf doctor`). |
| `src/dpf/affected.py` | Git-diff impact analysis (`compute_affected_products`) for PR CI matrices. |
| `src/dpf/cli/` | Modular Click CLI package (`__init__.py`, `shared.py`, `core.py`, `product.py`, `dev.py`, `inspect.py`) exposing 13 grouped top-level commands. |
| `src/dpf/ux.py` | Rich terminal tables/panels/diffs, interactive prompts, `table`/`json`/`txt` output formatting, and standardized exit codes. |

---

## 3. Manifest Schemas & Monorepo Layout

All manifests use `apiVersion: dpf.dev/v1alpha1` and are validated with Pydantic v2 `_StrictModel` (`extra="forbid"`, `populate_by_name=True`).

### `platform.yaml` (`PlatformConfig`)

Located at the monorepo root, `platform.yaml` defines platform-wide defaults, provider allow-lists, and policies:

- **`metadata.name`**: Workspace package name.
- **`defaults`**:
  - `python` (default `"3.12"`), `packageManager` (`"uv"`), `localEngine` (`"duckdb"`), `productsDir` (default `"products"`).
  - `prodEngine`: `"snowflake" | "bigquery" | "postgres" | "motherduck" | "databricks"`.
  - `prodEnvironment`: GitHub Actions deployment environment name for production workflows (default `"prod"`).
  - `prodAuth`: `"auto" | "password" | "key_pair" | "oidc"`.
  - `secretProvider`: `"env" | "aws_secrets_manager" | "gcp_secret_manager" | "vault"` (overridable at runtime via `DPF_SECRET_PROVIDER` or `DPF_SECRET_HOOK`).
  - `sqlmeshStateBackend`: `"auto" | "postgres" | "engine"` (`"engine"` is unsupported with `databricks`), plus optional `sqlmeshStateSchema`.
  - `dpfVersion`: Optional PEP 508 specifier, version, VCS/file URL, or local path included in root `[dependency-groups].dev` (defaults to `null`, omitting `dpf` from dev deps and installing the CLI in CI via `uv tool install`).
- **`providers`**: `allowed` list and `default` provider name for `ingestion`, `transformation`, `export`, `bi`, and `api`.
- **`policies`**:
  - `requireOwner`, `requireDomainTag`, `enforceManagedCheckInCI`, `requireMartContracts`, `manageRootPyproject`, `manageGitignore`, `generateCiWorkflow`, `generateProductWorkflows`, `generateCodeowners`, `generateDagster`, `generateCatalog`, `generateContracts`, `fitnessFunctions` (`enabled`, optional `failUnder`), `requireMergePrimaryKey`, `allowCustomIngestion`, `maxConsumesDepth`, `enforceConsumerSeparation`, optional `allowedExportDestinations`, and `enforcement` (per-rule `"warn" | "ratchet" | "error"` map).
- **`waivers`** (optional `list[PolicyWaiver]`): Platform-wide time-boxed policy exceptions (`rule`, `reason`, ISO `expires` date, optional `scope`).

### `products/<domain>/<name>/data-product.yaml` (`DataProduct`)

Discovered automatically by `discover_products(root)` via `products/*/*/data-product.yaml`. Both `metadata.domain` and `metadata.name` must match `^[a-z][a-z0-9_]*$` and match the directory path `products/<domain>/<name>`.

- **`managed`** (bool, default `true`): Controls whether Pass 1 synthesizes managed files for the product and whether `dpf check` tracks its files. Existing dbt or SQLMesh projects adopted via `dpf product adopt` start with `managed: false`.
- **`unmanagedFiles`** (optional `list[str]`): Product-relative paths opted out of managed synthesis and drift checks (populated via `dpf product eject --file <relpath>`).
- **`metadata`**: `name`, `domain`, `owner`, `tags`.
- **`consumes`** (optional `list[str]`): Cross-product mart references in `<domain>/<name>.<mart>` format.
- **`dependencies`** (optional `list[str]`): Additional PEP 508 Python dependencies merged into the product's isolated `pyproject.toml`.
- **`waivers`** (optional `list[PolicyWaiver]`): Product-scoped time-boxed policy exceptions (must omit `scope` or match `<domain>/<name>`).
- **`capabilities`** (at least one required):
  - `ingestion`: `provider` (`"dlt"`), either `source` or `sources` list (each with `type: "verified" | "custom"`, `name`, `resources`, `writeDisposition: "merge" | "append" | "replace"`, `primaryKey`), optional `schedule` cron string.
  - `transformation`: `provider` (`"sqlmesh" | "dbt"`), `dialect`, `marts` (each with `name` and `contract: { uniqueKey, notNull }`).
  - `export`: `provider` (`"dlt"`), `targets` (each with `name`, `fromMart`, `destination: "filesystem" | "duckdb" | "postgres" | "s3" | "gcs" | "webhook" | "custom"`, `format: "parquet" | "jsonl" | "table"`, optional `endpointEnv`).
  - `bi`: `provider` (`"streamlit"`), optional `title`, `port` (default `8501`).
  - `api`: `provider` (`"fastapi"`), optional `title`, `port` (default `8000`).

### Generated Monorepo Tree

```text
<monorepo-root>/
├── platform.yaml                              # Platform-owned spec
├── pyproject.toml                             # [MANAGED] Root dev/tooling project (dpf, pytest, ruff)
├── .gitignore                                 # [MANAGED] Python, DuckDB, .dlt secrets/state, SQLMesh state
├── .github/
│   ├── CODEOWNERS                             # [MANAGED] Optional, from product owners
│   └── workflows/
│       ├── dpf-check.yml                      # [MANAGED] PR/main check + affected dpf dev matrix
│       └── product-<domain>-<name>.yml        # [MANAGED] Per-product cron & push workflow
├── orchestration/
│   └── dagster_definitions.py                 # [MANAGED] Optional Dagster assets & schedules
├── catalog/
│   ├── catalog.yaml                           # [MANAGED] Optional static catalog metadata
│   ├── CATALOG.md                             # [MANAGED] Optional catalog + Mermaid lineage
│   └── index.html                             # [MANAGED] Optional interactive SVG lineage & contract explorer
├── contracts/                                 # [MANAGED] Optional BI-neutral contracts (generateContracts: true)
│   ├── contracts.yaml
│   ├── openapi.json
│   └── schemas/<schema>.<mart>.schema.json
└── products/
    └── <domain>/<name>/
        ├── data-product.yaml                  # Domain-owned spec
        ├── pyproject.toml                     # [MANAGED] Isolated per-product uv project
        ├── schemas/
        │   └── raw.yaml                       # Captured DuckDB schema snapshot (from dpf dev)
        ├── .dlt/
        │   ├── config.toml                    # [MANAGED]
        │   └── secrets.toml.example           # [MANAGED] Tailored to prodEngine
        ├── ingest/
        │   ├── pipeline.py                    # [MANAGED] Entrypoint switching local DuckDB vs prodEngine
        │   ├── registry.py                    # [MANAGED] Auto-wires custom resources (when custom sources exist)
        │   ├── source.py                      # [SCAFFOLD] Re-exports build_resources from ingest.registry
        │   └── resources/<resource>.py        # [SCAFFOLD] Per-resource @dlt.resource extractor
        ├── transform/                         # Either SQLMesh or dbt-core layout:
        │   ├── config.yaml / dbt_project.yml  # [MANAGED]
        │   ├── external_models.yaml           # [MANAGED] SQLMesh inputs (datasets + consumed_marts)
        │   ├── profiles.yml                   # [MANAGED] dbt local DuckDB (with read-only ATTACH) + prod targets
        │   ├── models/
        │   │   ├── sources.yml                # [MANAGED] dbt sources (datasets + consumed_marts)
        │   │   ├── staging/stg_<resource>.sql # [SCAFFOLD] Per-resource staging SQL model
        │   │   └── marts/
        │   │       ├── <mart>.sql             # [SCAFFOLD] Mart SQL model
        │   │       ├── schema.yml             # [MANAGED] dbt contract tests
        │   │       └── unit_tests.yml         # [SCAFFOLD] dbt unit tests
        │   └── tests/                         # [SCAFFOLD] SQLMesh YAML tests or [MANAGED] dbt composite key test
        ├── export/
        │   ├── pipeline.py                    # [MANAGED] Reads DuckDB/prod marts and exports via dlt
        │   └── sink.py                        # [SCAFFOLD] @dlt.destination rETL sinks (when destination is webhook/custom)
        ├── bi/
        │   ├── dpf_marts.py                   # [MANAGED] Mart metadata registry + load_mart() helper
        │   └── app.py                         # [SCAFFOLD] Streamlit dashboard importing bi/dpf_marts.py
        └── api/
            ├── dpf_marts.py                   # [MANAGED] Mart metadata registry + load_mart() helper
            └── main.py                        # [SCAFFOLD] FastAPI app (/health, /marts, /marts/{mart_id})
```

---

## 4. Two-Pass Compilation Engine (`ProductIR` -> `WorkspaceIR`)

An **Intermediate Representation (IR)** is the compiler's internal data model (`src/dpf/ir.py`) sitting between declarative YAML manifests (`platform.yaml`, `data-product.yaml`, `schemas/raw.yaml`) and synthesized tool-native files. Using an IR decouples providers from each other's file formats: upstream capabilities attach structured contracts (`ExposedDataset`, `ExposedMart`, `consumed_marts`, `dependencies`) to `ProductIR`, and downstream or horizontal providers read those contracts instead of parsing another tool's generated files.

`dpf` separates **per-product resolution** from **cross-monorepo horizontal synthesis** via two passes in `resolve_workspace()` (`src/dpf/engine.py`):

```mermaid
flowchart LR
    subgraph Pass1["Pass 1: Per-Product Resolution (ProductCapabilityProvider)"]
        direction TB
        Ing["DltIngestionProvider<br/>emits .dlt/*, ingest/*<br/>populates exposed_datasets + deps"]
        Trans["Sqlmesh / Dbt Provider<br/>reads exposed_datasets + consumed_marts<br/>emits transform/*<br/>populates exposed_marts + deps"]
        Exp["DltExportProvider<br/>emits export/* + deps"]
        Bi["StreamlitBiProvider<br/>reads exposed_marts + consumed_marts<br/>emits bi/* + deps"]
        Api["FastApiProvider<br/>reads exposed_marts + consumed_marts<br/>emits api/* + deps"]
        Ing --> Trans --> Exp --> Bi --> Api
    end

    subgraph Pass2["Pass 2: Horizontal Resolution (WorkspaceCapabilityProvider)"]
        direction TB
        Core["CoreWorkspaceProvider<br/>root pyproject.toml,<br/>product pyproject.toml, .gitignore"]
        GHA["GitHubActionsWorkspaceProvider<br/>dpf-check.yml +<br/>product-&lt;domain&gt;-&lt;name&gt;.yml"]
        Owners["CodeownersWorkspaceProvider<br/>.github/CODEOWNERS"]
        Ext["Dagster, Catalog, TFF &amp;<br/>Contracts Providers<br/>dagster, catalog, tff, contracts"]
    end

    Manifests["LoadedProduct[] + raw_schemas"] --> Pass1
    Pass1 -- "ProductIR[] -> WorkspaceIR" --> Pass2
    Pass2 --> Specs["list[FileSpec]"]
```

### Pass 1: Product Capability Providers

Products are first topologically ordered by `consumes` (`_order_products_by_consumes`) so upstream `ProductIR.exposed_marts` are resolved before downstream products collect `ProductIR.consumed_marts`. For each `LoadedProduct`, `resolve_workspace()` loads optional `schemas/raw.yaml` into `ProductIR.raw_schemas` and, if `manifest.managed` is `True`, runs the ordered `ProductCapabilityProvider`s (`ingestion` -> `transformation` -> `export` -> `bi` -> `api`):

1. **`DltIngestionProvider` (`dlt`)**:
   - Registers an `ExposedDataset` on `ProductIR` for each source in `ingestion.all_sources` with `schema_name="raw_<domain>_<name>"`, `table_names=src.resources`, `primary_key`, and `table_columns=product_ir.raw_schemas`.
   - Adds `dlt[duckdb,parquet]>=1.4.0` and `duckdb>=1.3.2,<2.0` to `product_ir.dependencies`.
   - Emits managed `.dlt/config.toml`, `.dlt/secrets.toml.example`, and `ingest/pipeline.py` (combining custom + verified sources), plus per-resource scaffolded `ingest/resources/<res>.py`, managed `ingest/registry.py`, and scaffolded `ingest/source.py` when custom sources are present.
2. **`SqlmeshTransformationProvider` (`sqlmesh`) / `DbtTransformationProvider` (`dbt`)**:
   - Adds `sqlmesh` (or `dbt-core` + `dbt-duckdb`) and `duckdb` dependencies to `product_ir.dependencies`.
   - Reads `product_ir.exposed_datasets` and `product_ir.consumed_marts` to render `transform/external_models.yaml` (SQLMesh) or `transform/models/sources.yml` (dbt). When `schemas/raw.yaml` has been captured, exact column names and normalized SQL types are emitted; otherwise placeholder columns (`id: TEXT`, `sample_value: BIGINT`) are used for SQLMesh external models until schema capture runs.
   - Emits managed engine configuration (`transform/config.yaml` for SQLMesh with local `catalogs:` for consumed upstreams; `dbt_project.yml` + `profiles.yml` for dbt with local read-only `attach:` entries) switching between local DuckDB and `platform.defaults.prodEngine` via `DPF_ENV`.
   - Translates each mart's `MartContract` into SQLMesh audits (`unique_values` / `unique_combination_of_columns` and `not_null`) or dbt `schema.yml` tests + composite key assertions, registers `ExposedMart` on `ProductIR`, and scaffolds per-resource `stg_<resource>.sql`, mart SQL, and unit tests.
3. **`DltExportProvider` (`dlt`)**:
   - Adds `dlt` / `duckdb` dependencies and emits managed `export/pipeline.py`, which queries `<domain>_<name>.<fromMart>` from DuckDB (or `postgres`, `motherduck`, `snowflake`, `bigquery` in prod) and loads it via `dlt` (`filesystem` / `duckdb` locally, or `DPF_EXPORT_DESTINATION` / `target.destination` / `@dlt.destination` sink in `export/sink.py` for `webhook` & `custom` targets).
4. **`StreamlitBiProvider` (`streamlit`)**:
   - Adds `streamlit` / `duckdb` dependencies, reads `product_ir.consumed_marts` + `product_ir.exposed_marts`, and emits managed `bi/dpf_marts.py` (`MARTS` metadata registry + `load_mart()`) alongside scaffolded `bi/app.py`.
5. **`FastApiProvider` (`fastapi`)**:
   - Adds `fastapi` / `uvicorn` / `duckdb` dependencies, reads `product_ir.consumed_marts` + `product_ir.exposed_marts`, and emits managed `api/dpf_marts.py` alongside scaffolded `api/main.py` exposing `/health`, `/marts`, and `/marts/{mart_id}`.

> **Ejected products (`managed: false`)**: Pass 1 skips running `ProductCapabilityProvider`s, so no managed product files are emitted for that product. Its `ProductIR` (plus declared mart metadata for downstream `consumes`) is still included in `WorkspaceIR` so Pass 2 keeps it in `CODEOWNERS` and `catalog`, while `GitHubActionsWorkspaceProvider` and `DagsterWorkspaceProvider` skip generating orchestration artifacts for it.

### Pass 2: Horizontal Workspace Providers

`WorkspaceIR(platform, products)` aggregates all `ProductIR`s and passes them to each `WorkspaceCapabilityProvider`:

- **`CoreWorkspaceProvider`**: Emits a lightweight root `pyproject.toml` (dev/tooling dependencies including optional `dpfVersion`, `pytest`, `ruff`, plus workspace `prod` dependency group), emits an isolated `pyproject.toml` (`dpf-<domain>-<name>`) for each managed product (with its provider + custom `dependencies` and `[project.optional-dependencies] prod` tailored to `prod_engine` and `secret_provider`), and emits `.gitignore`.
- **`GitHubActionsWorkspaceProvider`**: Emits `.github/workflows/dpf-check.yml` and one `.github/workflows/product-<domain>-<name>.yml` per managed product.
- **`CodeownersWorkspaceProvider`**: Emits `.github/CODEOWNERS` mapping `/products/<domain>/<name>/` to `metadata.owner` when `policies.generateCodeowners` is enabled.
- **`DagsterWorkspaceProvider`**: Emits `orchestration/dagster_definitions.py` with `@asset` dependencies wired from `consumes` and schedules from `ingestion.schedule` when `policies.generateDagster` is enabled.
- **`CatalogWorkspaceProvider`**: Emits `catalog/catalog.yaml`, `catalog/CATALOG.md` (with a Mermaid lineage graph), and `catalog/index.html` (deterministic self-contained interactive SVG explorer) when `policies.generateCatalog` is enabled.
- **`TffWorkspaceProvider`**: Emits managed `transform/fitness_functions.yaml` per managed transformation product (`sqlmesh`, `dbt`, `dataform`) and wires `tjirab/tff@v1` checks into `.github/workflows/dpf-check.yml` when `policies.fitnessFunctions.enabled` is true.
- **`ContractExporterWorkspaceProvider`**: Emits BI-neutral YAML mart contracts, JSON Schemas, and an OpenAPI document under `contracts/` when `policies.generateContracts` is enabled.

> **Shared production runtime partials**: Ingestion, export, BI, and API templates reuse `_partials/secret_hooks.py.j2` (hydrating credentials from `env`, `aws_secrets_manager`, `gcp_secret_manager`, `vault`, or `DPF_SECRET_HOOK`) and `_partials/marts_runtime.py.j2` (connecting to local DuckDB or the configured `prodEngine`). SQLMesh production configs support `state_connection` backed by `postgres` or the engine itself via `defaults.sqlmeshStateBackend`.

---

## 5. Plugin Extensibility (`entry_points`)

`src/dpf/plugins.py` loads built-in providers and merges external plugins discovered via Python `importlib.metadata.entry_points`:

| Entry-Point Group | Pass | Protocol | Built-in Plugins |
| :--- | :--- | :--- | :--- |
| `dpf.providers.ingestion` | Pass 1 | `ProductCapabilityProvider` | `dlt` (`DltIngestionProvider`) |
| `dpf.providers.transformation` | Pass 1 | `ProductCapabilityProvider` | `sqlmesh` (`SqlmeshTransformationProvider`), `dbt` (`DbtTransformationProvider`) |
| `dpf.providers.export` | Pass 1 | `ProductCapabilityProvider` | `dlt` (`DltExportProvider`) |
| `dpf.providers.bi` | Pass 1 | `ProductCapabilityProvider` | `streamlit` (`StreamlitBiProvider`) |
| `dpf.providers.api` | Pass 1 | `ProductCapabilityProvider` | `fastapi` (`FastApiProvider`) |
| `dpf.workspace.providers` | Pass 2 | `WorkspaceCapabilityProvider` | `core_workspace`, `github_actions`, `codeowners`, `dagster`, `catalog`, `tff`, `contracts` |
| `dpf.policies` | Validation | `PolicyRule` | `capability_fitness`, `mesh_fitness` |

Providers are indexed by `provider.name` within each group:
- Registering an entry point with a **new `name`** adds an additional capability or horizontal workspace provider (which can then be allow-listed in `platform.yaml` for Pass 1, or automatically executed in Pass 2).
- Registering an entry point with an **existing `name`** (such as `"dlt"` or `"core_workspace"`) deterministically overrides the built-in implementation.

Registered providers and their source (`builtin` vs. `entry_point:<dist>`) can be inspected with `dpf plugins`.

> **Frozen built-in provider boundary**: Core built-in providers are frozen at the set listed above (`dlt`, `sqlmesh`, `dbt`, `streamlit`, `fastapi`, 5 `prodEngine` targets, and 7 horizontal workspace providers). New warehouses, orchestrators, catalogs, BI tools, and CI systems belong in external `entry_points` plugins rather than built-in core.

---

## 6. File Ownership, Synthesis, Drift Detection & Pruning

Every `FileSpec` emitted during synthesis specifies a `FileOwnership` (`src/dpf/ir.py`) — see [workflows.md](workflows.md#file-ownership-model-managed-vs-scaffold-vs-user-authored) for the full per-file ownership table:

| Ownership | Creation (`dpf sync`) | Subsequent `dpf sync` | Checked by `dpf check` |
| :--- | :--- | :--- | :--- |
| `MANAGED` | Created with SHA-256 header | Updated if rendered content differs | Yes (existence, header, SHA-256, manifest parity) |
| `SCAFFOLD` | Created without header if missing | Skipped (`UNCHANGED`) once on disk | No (owned by domain developers) |

### SHA-256 Managed Header & Drift Detection

`render_file_content()` (`src/dpf/synthesizer.py`) normalizes the body with a single trailing newline, computes its SHA-256 hex digest, and prepends:

```text
# DO NOT EDIT - Managed by dpf (sha256:<64-hex-chars>)
```

(or `-- DO NOT EDIT - Managed by dpf (sha256:<64-hex-chars>)` for `.sql` files and `<!-- DO NOT EDIT - Managed by dpf (sha256:<64-hex-chars>) -->` for `.html` files).

During `dpf check`, `check_managed_drift()` verifies every `MANAGED` `FileSpec` against disk and reports distinct failure reasons:
1. **Missing file** on disk.
2. **Missing managed header** (overwritten or header deleted).
3. **Checksum mismatch** (the body on disk was manually edited without updating/matching the recorded SHA-256).
4. **Out of sync with manifest** (valid header/body pair, but `platform.yaml`, `data-product.yaml`, or `schemas/raw.yaml` changed without running `dpf sync`).

### Orphan Detection & Pruning

When capabilities, marts, or products are removed or renamed, previously generated managed files can become stale. `find_orphaned_managed_files()` walks the workspace (skipping ignored directories such as `.git`, `.venv`, `local_data`, `.sqlmesh`, `.dlt/pipelines`, and symlinks) and identifies any file on disk carrying the `dpf` managed header that is no longer present in the compiled `FileSpec` list:

- `dpf sync` warns about orphaned managed files; `dpf sync --prune` deletes them and removes any empty parent directories left behind.
- `dpf check` surfaces orphaned files; `dpf check --strict` treats them as validation errors (exit code `2`).

---

## 7. Policy & Contract Governance

Before synthesis or drift checking, `validate_workspace()` (`src/dpf/policy.py`) validates all discovered `LoadedProduct` manifests against `PlatformConfig`:

- **Uniqueness:** Rejects duplicate `<domain>/<name>` product IDs.
- **Metadata policies:** Enforces `policies.requireOwner` and `policies.requireDomainTag`.
- **Provider allow-lists:** Ensures `ingestion.provider`, `transformation.provider`, `export.provider`, `bi.provider`, and `api.provider` appear in `platform.providers.<capability>.allowed`.
- **Transformation contracts:** When `policies.requireMartContracts` is enabled, requires at least one mart and requires every mart contract to declare `uniqueKey` or `notNull`.
- **Export, BI & API wiring:** Verifies every `export.targets[].fromMart` exists in `capabilities.transformation.marts` (when transformation is configured), checks `target.destination` against `policies.allowedExportDestinations` if configured, and requires `capabilities.bi` / `capabilities.api` products to declare `consumes` or local `transformation.marts`.
- **Cross-product `consumes` integrity:** Verifies consumed products and marts exist, rejects self-consumption, and detects circular `consumes` dependency graphs.
- **Pluggable capability & mesh fitness rules (`dpf.policies`):** Evaluates built-in `CapabilityFitnessPolicyRule` (`requireMergePrimaryKey`, `allowCustomIngestion`, `enforceConsumerSeparation`) and `MeshFitnessPolicyRule` (`maxConsumesDepth`), plus any external `dpf.policies` plugins.
- **Tiered enforcement & expiring waivers:** `policies.enforcement` configures rule severity as `warn`, `ratchet`, or `error`. Time-boxed `waivers` (platform-wide in `platform.yaml` or scoped in `data-product.yaml`) suppress specific rules with a mandatory `reason` and ISO `expires` date until expiration.

---

## 8. Local Development Loop & Schema Capture

`dpf dev <domain>/<name>` (`src/dpf/runner.py`) executes the full local DuckDB loop in a single command, using `products/<domain>/<name>/local_data/warehouse.duckdb` (`DPF_ENV=local`):

```mermaid
sequenceDiagram
    participant CLI as dpf dev
    participant Ingest as dlt (ingest/pipeline.py)
    participant DuckDB as local_data/warehouse.duckdb
    participant Capture as capture_raw_schemas + dpf sync
    participant SQLMesh as sqlmesh test & plan
    participant Export as dlt (export/pipeline.py)

    CLI->>Ingest: 1. Run ingest/pipeline.py (DPF_ENV=local)
    Ingest->>DuckDB: Load raw_<domain>_<name>.* tables
    CLI->>Capture: 2. Introspect DuckDB information_schema.columns
    Capture->>DuckDB: Read column names & types (excl. _dlt%)
    Capture->>Capture: Write schemas/raw.yaml & re-sync external_models.yaml
    CLI->>SQLMesh: 3. sqlmesh -p transform test
    CLI->>SQLMesh: 4. sqlmesh -p transform plan --no-prompts --auto-apply
    SQLMesh->>DuckDB: Build staging & mart models + run contract audits
    CLI->>Export: 5. Run export/pipeline.py
    Export->>DuckDB: SELECT * FROM <domain>_<name>.<fromMart>
    Export->>Export: Write Parquet/JSONL/DuckDB to local_data/
```

### Schema Capture & Type Normalization

`capture_raw_schemas()` queries DuckDB's `information_schema.columns` for schema `raw_<domain>_<name>` (ignoring dlt internal `_dlt%` tables), normalizes DuckDB types to SQLMesh external model types (e.g., `VARCHAR` -> `TEXT`, `INTEGER` -> `INT`, `TIMESTAMP WITH TIME ZONE` -> `TIMESTAMPTZ`), writes `schemas/raw.yaml`, and re-runs `resolve_workspace()` + `apply_sync_plan()`. This keeps SQLMesh `transform/external_models.yaml` aligned with real ingested columns without manual YAML maintenance.

### Additional Lifecycle Operations

- **`dpf dev <domain>/<name> --capture-schema-only`**: Runs schema capture (`schemas/raw.yaml`) and workspace sync standalone without running ingest/transform/export.
- **`dpf doctor [<domain>/<name>]`**: Checks Python `>= 3.12`, `uv`, `git`, workspace `.venv`, installed packages, workspace health, and optional product runtime state (`--scope`, `--full`).
- **`dpf product eject <domain>/<name> [--file <relpath>]`**: Strips `# DO NOT EDIT - Managed by dpf ...` / `-- DO NOT EDIT ...` headers from all files under `products/<domain>/<name>/` and `.github/workflows/product-<domain>-<name>.yml`, sets `managed: false` in `data-product.yaml`, and re-syncs the workspace (or opts out individual files via `--file`).

---

## 9. CI Integration & Affected-Product Detection

`src/dpf/affected.py` powers incremental PR verification via `dpf affected`:

1. Collects changed file paths via `git diff --name-only <base_ref>...HEAD` (default `origin/main`, falling back to `git diff --name-only HEAD`) or explicit `--changed-file` flags.
2. If `platform.yaml` changed, **all** discovered products are marked affected.
3. If root `pyproject.toml` or `uv.lock` changed, only products sharing the root environment (without an isolated per-product `pyproject.toml`) are marked affected.
4. Otherwise, any product whose directory prefix (`products/<domain>/<name>/`) matches a changed file is marked affected, and impact propagates transitively downstream across `consumes` edges.

The synthesized `.github/workflows/dpf-check.yml` workflow ties governance and testing together in two jobs:
- **`check`**: Runs `uv sync --frozen`, `uv run dpf check`, `uv run dpf affected --json` (exporting the matrix JSON), `uv run ruff check .`, and `uv run pytest -v` (if `tests/` exists).
- **`test-affected`**: Fans out a matrix job over the affected products returned by `dpf affected --json` and runs `uv run dpf dev "<product>"` on each.

Per-product production workflows (`.github/workflows/product-<domain>-<name>.yml`) run only on `schedule`, `workflow_dispatch`, and `push` to `main` (never `pull_request`), scope execution to `environment: <prodEnvironment>`, install isolated product dependencies with `--extra prod`, hydrate secrets via the configured `secretProvider` / `DPF_SECRET_HOOK`, and for scheduled SQLMesh products split `push`/`mode=plan` (`sqlmesh test` + `plan --no-prompts --auto-apply`) from `schedule`/`mode=run` (`sqlmesh run`).

---

## 10. CLI Output Modes & Exit Codes

Commands supporting `-o/--output [table|json|txt]` and `--json` (`init`, `sync`, `check`, `affected`, `status`, `doctor`, `lineage`, `plugins`, `upgrade`, and all `dpf product` subcommands) share standardized formatting and exit codes (`src/dpf/ux.py`, `src/dpf/cli/shared.py`):

- **`0` (`EXIT_OK`)**: Command succeeded with no policy, drift, or runtime errors.
- **`1` (`EXIT_RUNTIME_ERROR`)**: Missing config/product, invalid YAML/path, `dpf dev` step failure, or toolchain/runtime failure in `dpf doctor`.
- **`2` (`EXIT_VALIDATION_ERROR`)**: Policy violation, managed-file drift, orphaned managed files under `dpf check --strict`, or pure policy/drift failures in `dpf doctor`.

---

## 11. Locked Design Decisions & CLI Contract

To prevent future features and refactors from drifting back toward overlapping commands, inconsistent flags, or leaky JSON shapes, the following decisions are locked and enforced in CI by `tests/test_cli_design_invariants.py` (do not alter them without explicit user/maintainer approval):

1. **Streamlined 13-command top-level surface across 6 help sections (no deprecated aliases)**:
   - `Core`: `init`, `sync`, `check`, `affected`
   - `Product Lifecycle`: `product`
   - `Local Dev`: `dev`
   - `Inspect & Diagnose`: `status`, `doctor`
   - `Catalog & Lineage`: `lineage`, `explore`
   - `CLI Maintenance`: `plugins`, `upgrade`, `completion`
2. **All product lifecycle mutations live strictly under `dpf product`**:
   - Subcommands: `add`, `adopt`, `update`, `remove`, `eject`, `capability (add|remove)`, `mart (add|remove)`, `consume (add|remove)`, `source (add|remove|add-resource|remove-resource)`, `export-target (add|remove)`.
   - `dpf product update` mutates only metadata (`--owner`, `--add-tag`, `--remove-tag`) and existing capability settings (`--schedule`, `--bi-title`, `--bi-port`, `--api-title`, `--api-port`) — never capability addition/removal or `consumes`.
3. **Non-overlapping inspection & diagnostic scopes**:
   - `dpf check` is the deterministic CI/contract validation gate (`2` on validation/drift failure).
   - `dpf doctor [PRODUCT]` handles local toolchain, workspace, and product runtime diagnostics (`--scope [all|toolchain|workspace|product]`, `--full`/`--verbose`, uniform `{category, name, status, detail, hint}` checks).
   - `dpf status [PRODUCT]` reports workspace fleet summary (`--platform`/`--verbose` for defaults, providers, policies, plugins) and single-product detailed metadata/state.
4. **Uniform option, prompt, and JSON contracts**:
   - Every workspace command uses `@with_path_option`; every CLI option has `help=`; pipeline booleans use paired `--flag/--no-flag` forms (no `--skip-*` or `--sync-deps`).
   - Non-`table` output (`json`, `txt`) suppresses interactive prompts and emits structured errors via `emit_cli_error` (`{"ok": false, "error": ...}` or `ERROR\t...`) without raw tracebacks or Rich panels.
   - All JSON responses are object envelopes containing `"ok": bool` and `"product"` as the canonical single-product identifier key.

---

## 12. Modularity & Refactoring Direction

Several core modules have grown large enough that continuing to add unrelated logic directly inside them hurts readability and reviewability:

| Module | Role | Refactoring Policy |
| :--- | :--- | :--- |
| `src/dpf/cli/product.py` | `dpf product` command group (~1.6k LOC) | **Soft freeze** — extract cohesive submodules when modifying |
| `src/dpf/ux.py` | Rich rendering, prompts, output envelopes (~1.4k LOC) | **Soft freeze** — extract cohesive submodules when modifying |
| `src/dpf/lifecycle.py` | Product/workspace mutation logic (~1.2k LOC) | **Soft freeze** — extract cohesive submodules when modifying |
| `src/dpf/runner.py` | Local `dpf dev`, schema capture, eject (~870 LOC) | Keep new helpers focused and cohesive |
| `src/dpf/diagnostics.py` | `dpf status` and `dpf doctor` (~850 LOC) | Keep new helpers focused and cohesive |
| `src/dpf/policy.py` | Workspace validation, tiers, waivers (~820 LOC) | Keep new rules pluggable or in focused helpers |

Under the **Soft Freeze + Opportunistic Extraction** rule, contributors and agents should not add new feature domains directly to `cli/product.py`, `ux.py`, or `lifecycle.py`. Extract cohesive submodules opportunistically when touching them while preserving lazy CLI imports (`tests/test_lazy_imports.py`) and locked CLI contracts (`tests/test_cli_design_invariants.py`).
