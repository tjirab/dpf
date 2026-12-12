# Data Product Factory (`dpf`) Architecture

## 1. Overview & Design Philosophy

Data Product Factory (`dpf`) is a **compile-time monorepo synthesizer and lifecycle manager** for data platforms built on `dlt`, `SQLMesh`, `DuckDB`, `uv`, and GitHub Actions.

Rather than wrapping underlying tools in a custom runtime abstraction, `dpf` follows a **Projen-style synthesis model**:

- **Compile, don't wrap:** `dpf` reads declarative YAML manifests (`platform.yaml` and `products/<domain>/<name>/data-product.yaml`) and compiles them into native `dlt` Python pipelines, `SQLMesh` configs/models/audits, `uv` workspace manifests, and GitHub Actions workflows.
- **Zero runtime lock-in:** Once synthesized, data products execute directly with standard `python`, `dlt`, and `sqlmesh` CLIs. Any product can opt out permanently via `dpf eject <domain>/<name>`.
- **Two-persona separation:**
  - **Platform engineering** owns `platform.yaml` (target production engine, approved providers, governance policies, CI enforcement).
  - **Domain teams** own `products/<domain>/<name>/data-product.yaml`, custom ingestion extractors, SQL transformations, and unit tests.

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
        Runner["runner.py<br/>dpf dev / capture-schema / doctor / eject"]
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
| `src/dpf/providers/workspace.py` | `CoreWorkspaceProvider`, `GitHubActionsWorkspaceProvider`, and `CodeownersWorkspaceProvider` (Pass 2). |
| `src/dpf/templates/` | Jinja2 templates rendered with `StrictUndefined` via `render_template`. |
| `src/dpf/synthesizer.py` | Idempotent sync planner, SHA-256 managed header rendering, drift verification, orphan detection, and `--prune` deletion. |
| `src/dpf/runner.py` | Local DuckDB dev pipeline (`dpf dev`), schema introspection (`capture_raw_schemas`), toolchain checks (`dpf doctor`), and `eject_product`. |
| `src/dpf/diagnostics.py` | Workspace/product inspection (`dpf info`) and categorized environment/workspace/product diagnostics (`dpf debug`). |
| `src/dpf/affected.py` | Git-diff impact analysis (`compute_affected_products`) for PR CI matrices. |
| `src/dpf/cli.py` | Click CLI commands (`init`, `add`, `sync`, `check`, `status`, `doctor`, `info`, `debug`, `dev`, `capture-schema`, `eject`, `affected`, `plugins`, `upgrade`, `completion`). |
| `src/dpf/ux.py` | Rich terminal tables/panels/diffs, interactive prompts, `table`/`json`/`txt` output formatting, and standardized exit codes. |

---

## 3. Manifest Schemas & Monorepo Layout

All manifests use `apiVersion: dpf.dev/v1alpha1` and are validated with Pydantic v2 `_StrictModel` (`extra="forbid"`, `populate_by_name=True`).

### `platform.yaml` (`PlatformConfig`)

Located at the monorepo root, `platform.yaml` defines platform-wide defaults, provider allow-lists, and policies:

- **`metadata.name`**: Workspace package name.
- **`defaults`**:
  - `python` (default `"3.12"`), `packageManager` (`"uv"`), `localEngine` (`"duckdb"`).
  - `prodEngine`: `"snowflake" | "bigquery" | "postgres" | "motherduck"`.
  - `dpfVersion`: Optional PEP 508 specifier, version, VCS/file URL, or local path included in root `[dependency-groups].dev` (defaults to `null`, omitting `dpf` from dev deps and installing the CLI in CI via `uv tool install`).
- **`providers`**: `allowed` list and `default` provider name for `ingestion`, `transformation`, and `export`.
- **`policies`**:
  - `requireOwner`, `requireDomainTag`, `enforceManagedCheckInCI`, `requireMartContracts`, `generateCodeowners`, and optional `allowedExportDestinations`.

### `products/<domain>/<name>/data-product.yaml` (`DataProduct`)

Discovered automatically by `discover_products(root)` via `products/*/*/data-product.yaml`. Both `metadata.domain` and `metadata.name` must match `^[a-z][a-z0-9_]*$` and match the directory path `products/<domain>/<name>`.

- **`managed`** (bool, default `true`): Controls whether Pass 1 synthesizes managed files for the product and whether `dpf check` tracks its files.
- **`metadata`**: `name`, `domain`, `owner`, `tags`.
- **`capabilities`** (at least one required):
  - `ingestion`: `provider` (`"dlt"`), `source` (`type: "verified" | "custom"`, `name`, `resources`, `writeDisposition: "merge" | "append" | "replace"`, `primaryKey`), optional `schedule` cron string.
  - `transformation`: `provider` (`"sqlmesh"`), `dialect`, `marts` (each with `name` and `contract: { uniqueKey, notNull }`).
  - `export`: `provider` (`"dlt"`), `targets` (each with `name`, `fromMart`, `destination: "filesystem" | "duckdb" | "postgres" | "s3" | "gcs"`, `format: "parquet" | "jsonl" | "table"`).

### Generated Monorepo Tree

```text
<monorepo-root>/
├── platform.yaml                              # Platform-owned spec
├── pyproject.toml                             # [MANAGED] uv workspace root + shared deps
├── .gitignore                                 # [MANAGED] Python, DuckDB, .dlt secrets/state, SQLMesh state
├── .github/
│   ├── CODEOWNERS                             # [MANAGED] Optional, from product owners
│   └── workflows/
│       ├── dpf-check.yml                      # [MANAGED] PR/main check + affected dpf dev matrix
│       └── product-<domain>-<name>.yml        # [MANAGED] Per-product cron & push workflow
└── products/
    └── <domain>/<name>/
        ├── data-product.yaml                  # Domain-owned spec
        ├── pyproject.toml                     # [MANAGED] uv workspace member package
        ├── schemas/
        │   └── raw.yaml                       # Captured DuckDB schema snapshot (from dpf dev / capture-schema)
        ├── .dlt/
        │   ├── config.toml                    # [MANAGED]
        │   └── secrets.toml.example           # [MANAGED] Tailored to prodEngine
        ├── ingest/
        │   ├── pipeline.py                    # [MANAGED] Entrypoint switching local DuckDB vs prodEngine
        │   └── source.py                      # [SCAFFOLD] Custom @dlt.resource extractor (if type == custom)
        ├── transform/
        │   ├── config.yaml                    # [MANAGED] SQLMesh local DuckDB + conditional prod gateway
        │   ├── external_models.yaml           # [MANAGED] Wired from ProductIR.exposed_datasets
        │   ├── models/
        │   │   ├── staging/stg_<name>.sql     # [SCAFFOLD] Initial staging SQL model
        │   │   └── marts/<mart>.sql           # [SCAFFOLD] Mart SQL model with contract audits
        │   └── tests/test_<mart>.yaml         # [SCAFFOLD] Starter SQLMesh unit test
        └── export/
            └── pipeline.py                    # [MANAGED] Reads DuckDB marts and exports via dlt
```

---

## 4. Two-Pass Compilation Engine (`ProductIR` -> `WorkspaceIR`)

`dpf` separates **per-product resolution** from **cross-monorepo horizontal synthesis** via two passes in `resolve_workspace()` (`src/dpf/engine.py`):

```mermaid
flowchart LR
    subgraph Pass1["Pass 1: Per-Product Resolution (ProductCapabilityProvider)"]
        direction TB
        Ing["DltIngestionProvider<br/>emits .dlt/*, ingest/*<br/>populates exposed_datasets + deps"]
        Trans["SqlmeshTransformationProvider<br/>reads exposed_datasets<br/>emits transform/*<br/>populates exposed_marts + deps"]
        Exp["DltExportProvider<br/>emits export/pipeline.py<br/>appends deps"]
        Ing --> Trans --> Exp
    end

    subgraph Pass2["Pass 2: Horizontal Resolution (WorkspaceCapabilityProvider)"]
        direction TB
        Core["CoreWorkspaceProvider<br/>root pyproject.toml,<br/>member pyproject.toml, .gitignore"]
        GHA["GitHubActionsWorkspaceProvider<br/>dpf-check.yml +<br/>product-&lt;domain&gt;-&lt;name&gt;.yml"]
        Owners["CodeownersWorkspaceProvider<br/>.github/CODEOWNERS"]
    end

    Manifests["LoadedProduct[] + raw_schemas"] --> Pass1
    Pass1 -- "ProductIR[] -> WorkspaceIR" --> Pass2
    Pass2 --> Specs["list[FileSpec]"]
```

### Pass 1: Product Capability Providers

For each discovered `LoadedProduct`, `resolve_workspace()` loads optional `schemas/raw.yaml` into `ProductIR.raw_schemas` and, if `manifest.managed` is `True`, runs the ordered `ProductCapabilityProvider`s (`ingestion` -> `transformation` -> `export`):

1. **`DltIngestionProvider` (`dlt`)**:
   - Registers an `ExposedDataset` on `ProductIR` with `schema_name="raw_<domain>_<name>"`, `table_names=source.resources`, `primary_key`, and `table_columns=product_ir.raw_schemas`.
   - Adds `dlt[duckdb,parquet]>=1.4.0` and `duckdb>=1.3.2,<2.0` to `product_ir.dependencies`.
   - Emits managed `.dlt/config.toml`, `.dlt/secrets.toml.example`, and `ingest/pipeline.py`, plus scaffolded `ingest/source.py` when `source.type == "custom"`.
2. **`SqlmeshTransformationProvider` (`sqlmesh`)**:
   - Adds `sqlmesh>=0.140.0` and `duckdb>=1.3.2,<2.0` to `product_ir.dependencies`.
   - Reads `product_ir.exposed_datasets` to render `transform/external_models.yaml`. If `schemas/raw.yaml` has been captured, exact column names and normalized SQL types are emitted; otherwise placeholder columns (`id: TEXT`, `sample_value: BIGINT`) are used until schema capture runs.
   - Emits managed `transform/config.yaml` with a `local` DuckDB gateway and a conditional `prod` gateway (`{% if env_var('DPF_ENV', 'local') == 'prod' %}`) tailored to `platform.defaults.prodEngine`.
   - Converts each mart's `MartContract` into SQLMesh audits (`unique_values` / `unique_combination_of_columns` and `not_null`), registers `ExposedMart` on `ProductIR`, and scaffolds staging SQL, mart SQL, and YAML unit tests.
3. **`DltExportProvider` (`dlt`)**:
   - Adds `dlt` / `duckdb` dependencies and emits managed `export/pipeline.py`, which queries `<domain>_<name>.<fromMart>` from DuckDB and loads it via `dlt` (`filesystem` / `duckdb` locally, or `DPF_EXPORT_DESTINATION` / `target.destination` when `DPF_ENV != "local"`).

> **Ejected products (`managed: false`)**: Pass 1 skips running `ProductCapabilityProvider`s, so no managed product files are emitted for that product. Its `ProductIR` is still included in `WorkspaceIR` so Pass 2 keeps it in the root `uv` workspace member list (and `CODEOWNERS` if an owner is present), while `GitHubActionsWorkspaceProvider` skips generating a per-product workflow for it.

### Pass 2: Horizontal Workspace Providers

`WorkspaceIR(platform, products)` aggregates all `ProductIR`s and passes them to each `WorkspaceCapabilityProvider`:

- **`CoreWorkspaceProvider`**: Aggregates `product.package_name` (`dpf-<domain>-<name>`) and deduplicated `product.dependencies` across all products into the root `pyproject.toml` (`[tool.uv.workspace] members = ["products/*/*"]`, `[tool.uv.sources]`), emits `pyproject.toml` for each managed product (adding `[project.optional-dependencies] prod` for `sqlmesh[<prod_engine>]` when transformation is enabled and `prod_engine != "motherduck"`), and emits `.gitignore`.
- **`GitHubActionsWorkspaceProvider`**: Emits `.github/workflows/dpf-check.yml` and one `.github/workflows/product-<domain>-<name>.yml` per managed product.
- **`CodeownersWorkspaceProvider`**: Emits `.github/CODEOWNERS` mapping `/products/<domain>/<name>/` to `metadata.owner` when `policies.generateCodeowners` is enabled.

---

## 5. Plugin Extensibility (`entry_points`)

`src/dpf/plugins.py` loads built-in providers and merges external plugins discovered via Python `importlib.metadata.entry_points`:

| Entry-Point Group | Pass | Protocol | Built-in Plugins |
| :--- | :--- | :--- | :--- |
| `dpf.providers.ingestion` | Pass 1 | `ProductCapabilityProvider` | `dlt` (`DltIngestionProvider`) |
| `dpf.providers.transformation` | Pass 1 | `ProductCapabilityProvider` | `sqlmesh` (`SqlmeshTransformationProvider`) |
| `dpf.providers.export` | Pass 1 | `ProductCapabilityProvider` | `dlt` (`DltExportProvider`) |
| `dpf.workspace.providers` | Pass 2 | `WorkspaceCapabilityProvider` | `core_workspace`, `github_actions`, `codeowners` |

Providers are indexed by `provider.name` within each group:
- Registering an entry point with a **new `name`** adds an additional capability or horizontal workspace provider (which can then be allow-listed in `platform.yaml` for Pass 1, or automatically executed in Pass 2).
- Registering an entry point with an **existing `name`** (such as `"dlt"` or `"core_workspace"`) overrides the built-in implementation.

Registered providers and their source (`builtin` vs. `entry_point:<dist>`) can be inspected with `dpf plugins`.

---

## 6. File Ownership, Synthesis, Drift Detection & Pruning

Every `FileSpec` emitted during synthesis specifies a `FileOwnership` (`src/dpf/ir.py`):

| Ownership | Creation (`dpf sync`) | Subsequent `dpf sync` | Checked by `dpf check` |
| :--- | :--- | :--- | :--- |
| `MANAGED` | Created with SHA-256 header | Updated if rendered content differs | Yes (existence, header, SHA-256, manifest parity) |
| `SCAFFOLD` | Created without header if missing | Skipped (`UNCHANGED`) once on disk | No (owned by domain developers) |

### SHA-256 Managed Header & Drift Detection

`render_file_content()` (`src/dpf/synthesizer.py`) normalizes the body with a single trailing newline, computes its SHA-256 hex digest, and prepends:

```text
# DO NOT EDIT - Managed by dpf (sha256:<64-hex-chars>)
```

(or `-- DO NOT EDIT - Managed by dpf (sha256:<64-hex-chars>)` for `.sql` files).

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
- **Provider allow-lists:** Ensures `ingestion.provider`, `transformation.provider`, and `export.provider` appear in `platform.providers.<capability>.allowed`.
- **Transformation contracts:** When `policies.requireMartContracts` is enabled, requires at least one mart and requires every mart contract to declare `uniqueKey` or `notNull`.
- **Export contract wiring:** Verifies every `export.targets[].fromMart` exists in `capabilities.transformation.marts` (when transformation is configured) and checks `target.destination` against `policies.allowedExportDestinations` if configured.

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

- **`dpf capture-schema <domain>/<name>`**: Runs schema capture and workspace sync standalone.
- **`dpf doctor`**: Checks Python `>= 3.12`, `uv`, `git`, workspace `.venv`, and installed `dlt`, `sqlmesh`, and `duckdb` packages.
- **`dpf eject <domain>/<name>`**: Strips `# DO NOT EDIT - Managed by dpf ...` / `-- DO NOT EDIT ...` headers from all files under `products/<domain>/<name>/` and `.github/workflows/product-<domain>-<name>.yml`, sets `managed: false` in `data-product.yaml`, and re-syncs the workspace.

---

## 9. CI Integration & Affected-Product Detection

`src/dpf/affected.py` powers incremental PR verification via `dpf affected`:

1. Collects changed file paths via `git diff --name-only <base_ref>...HEAD` (default `origin/main`, falling back to `git diff --name-only HEAD`) or explicit `--changed-file` flags.
2. If any global trigger file changed (`platform.yaml`, `pyproject.toml`, `uv.lock`), **all** discovered products are marked affected.
3. Otherwise, any product whose directory prefix (`products/<domain>/<name>/`) matches a changed file is included in the sorted output list.

The synthesized `.github/workflows/dpf-check.yml` workflow ties governance and testing together in two jobs:
- **`check`**: Runs `uv sync --frozen`, `uv run dpf check`, `uv run dpf affected --json` (exporting the matrix JSON), `uv run ruff check .`, and `uv run pytest -v` (if `tests/` exists).
- **`test-affected`**: Fans out a matrix job over the affected products returned by `dpf affected --json` and runs `uv run dpf dev "<product>"` on each.

---

## 10. CLI Output Modes & Exit Codes

Commands supporting `-o/--output [table|json|txt]` and `--json` (`sync`, `check`, `status`, `doctor`, `info`, `debug`, `affected`, `plugins`, `upgrade`) share standardized formatting and exit codes (`src/dpf/ux.py`):

- **`0` (`EXIT_OK`)**: Command succeeded with no policy, drift, or runtime errors.
- **`1` (`EXIT_RUNTIME_ERROR`)**: Missing config/product, invalid YAML/path, `dpf dev` step failure, or failed `dpf doctor` / `dpf debug` check.
- **`2` (`EXIT_VALIDATION_ERROR`)**: Policy violation, managed-file drift, or orphaned managed files under `dpf check --strict`.
