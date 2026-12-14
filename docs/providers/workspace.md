# Workspace & Extension Providers (Pass 2)

Pass 2 providers implement `WorkspaceCapabilityProvider` (`dpf.ir`) and receive `WorkspaceIR(platform, products)` after all Pass 1 `ProductIR` instances have been resolved.

---

## Core Workspace Providers (`dpf.providers.workspace`)

### `CoreWorkspaceProvider` (`core_workspace`)

- Synthesizes the root `pyproject.toml` with `[tool.uv.workspace] members = ["products/*/*"]`, `[tool.uv.sources]`, aggregated product `dependencies`, and optional `dpfVersion` in `[dependency-groups].dev`.
- Synthesizes each managed product's `pyproject.toml` (`dpf-<domain>-<name>`) and `[project.optional-dependencies] prod` extras tailored to `platform.defaults.prodEngine` (e.g. `dlt[snowflake]`, `sqlmesh[snowflake]`, `dbt-snowflake` when `prodEngine != "motherduck"`).
- Synthesizes `.gitignore` covering `.venv`, `local_data`, `.sqlmesh`, `.dlt` secrets/state, and build caches.

### `GitHubActionsWorkspaceProvider` (`github_actions`)

- Emits `.github/workflows/dpf-check.yml` for PRs and pushes to `main` (runs `dpf check` + `dpf affected --json` matrix running `dpf dev` per impacted product).
- Emits `.github/workflows/product-<domain>-<name>.yml` for each managed product (scheduled via `capabilities.ingestion.schedule` if present).

### `CodeownersWorkspaceProvider` (`codeowners`)

- When `platform.policies.generateCodeowners` is `true`, emits `.github/CODEOWNERS` mapping `/products/<domain>/<name>/` to `metadata.owner` (including ejected products that still declare an owner).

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
