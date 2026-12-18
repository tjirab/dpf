# Workspace & Extension Providers (Pass 2)

Pass 2 providers implement `WorkspaceCapabilityProvider` (`dpf.ir`) and receive `WorkspaceIR(platform, products)` after all Pass 1 `ProductIR` instances have been resolved.

---

## Core Workspace Providers (`dpf.providers.workspace`)

### `CoreWorkspaceProvider` (`core_workspace`)

- When `platform.policies.manageRootPyproject` is `true`, synthesizes the root `pyproject.toml` with dev/tooling dependencies (`pytest`, `ruff`, and optional `dpfVersion` in `[dependency-groups].dev`) and aggregates managed product `prod` extras into `[dependency-groups].prod` (`uv sync --group prod`) while keeping `[project].dependencies = []` so product runtime environments remain isolated.
- Synthesizes an isolated `pyproject.toml` (`dpf-<domain>-<name>`) for each managed product with its provider + custom dependencies and provider-declared `[project.optional-dependencies] prod` extras tailored to `platform.defaults.prodEngine`, `defaults.sqlmeshStateBackend`, and export destinations (e.g. `dlt[snowflake]`, `dlt[s3]`, `sqlmesh[snowflake]`, `sqlmesh[postgres]`, `dbt-snowflake`).
- When `platform.policies.manageGitignore` is `true`, synthesizes `.gitignore` covering `.venv`, `local_data`, `.sqlmesh`, `.dlt` secrets/state, and build caches.

### `GitHubActionsWorkspaceProvider` (`github_actions`)

- When `platform.policies.generateCiWorkflow` is `true`, emits `.github/workflows/dpf-check.yml` for PRs and pushes to `main` (runs `dpf check` when `policies.enforceManagedCheckInCI` is `true`, plus `dpf affected --json` matrix running `dpf dev` per impacted product).
- When `platform.policies.generateProductWorkflows` is `true`, emits `.github/workflows/product-<domain>-<name>.yml` for each managed product targeting `defaults.prodEnvironment` with `DPF_ENV=prod`, `[project.optional-dependencies].prod` extras, engine/export `vars` & `secrets`, and `sqlmesh plan` (on push) vs. `sqlmesh run` (on `capabilities.ingestion.schedule` if present).

### `CodeownersWorkspaceProvider` (`codeowners`)

- When `platform.policies.generateCodeowners` is `true`, emits `.github/CODEOWNERS` mapping product directories (or `*` for root `.`) to `metadata.owner` (including ejected and adopted products that declare an owner).

---

## Extension Workspace Providers (`dpf.providers.extensions`)

### `DagsterWorkspaceProvider` (`dagster`)

Enabled by setting `policies.generateDagster: true` in `platform.yaml`:

- Emits `[MANAGED]` `orchestration/dagster_definitions.py`.
- Generates `@asset` definitions and cron `ScheduleDefinition` entries for every managed product, wiring `deps` from `consumes`.

### `CatalogWorkspaceProvider` (`catalog`)

Enabled by setting `policies.generateCatalog: true` in `platform.yaml`:

- Emits `[MANAGED]` `catalog/catalog.yaml` (machine-readable platform, products, datasets, marts, export targets, and lineage edges).
- Emits `[MANAGED]` `catalog/CATALOG.md` (human-readable Markdown inventory + Mermaid lineage graph).
- Emits `[MANAGED]` `catalog/index.html` (self-contained interactive HTML & SVG catalog explorer, also generated/served on demand via `dpf explore`).

### `ContractExporterWorkspaceProvider` (`contracts`)

Enabled by setting `policies.generateContracts: true` in `platform.yaml`:

- Emits `[MANAGED]` `contracts/contracts.yaml` (BI-neutral semantic & data contract catalog across all exposed marts for Looker, Hex, Power BI, Tableau, and governance tools).
- Emits `[MANAGED]` `contracts/schemas/<schema>.<mart>.schema.json` (valid JSON Schema Draft 2020-12 definitions per mart with `$comment` SHA-256 drift headers).
- Emits `[MANAGED]` `contracts/openapi.yaml` (OpenAPI 3.1.0 specification covering `/marts` and per-mart read endpoints).
