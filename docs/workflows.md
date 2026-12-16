# `dpf` Workflows, Ownership & Capability Glue

This guide explains how Data Product Factory (`dpf`) connects capabilities together without wrapping tools at runtime, who owns each generated file (`[MANAGED]` vs `[SCAFFOLD]`), and how **Platform Engineers** and **Domain Engineers** work day-to-day in a `dpf` monorepo.

---

## 1. Core Concepts: IR & File Ownership

### What is "IR" (Intermediate Representation)?

In compiler design, an **Intermediate Representation (IR)** is an internal data structure that sits between your input source and the generated output.

In `dpf`, the compiler (`src/dpf/engine.py`) does **not** render templates straight from raw YAML. Instead, `dpf sync` runs a two-pass compilation over an in-memory IR defined in `src/dpf/ir.py`:

```text
Declarative Inputs                In-Memory Compiler IR              Synthesized Files
──────────────────                ─────────────────────              ─────────────────
platform.yaml                ─┐
products/*/*/data-product.yaml├─► Pass 1: ProductIR (per product) ─► .dlt/*, ingest/*,
schemas/raw.yaml (optional)  ─┘   Pass 2: WorkspaceIR (monorepo)  ─► transform/*, export/*, bi/*,
                                                                     pyproject.toml, CI, catalog/*
```

- **`ProductIR`** holds everything known about **one** data product during Pass 1:
  - Its parsed manifest (`DataProduct`) and optional captured DuckDB snapshot (`raw_schemas`).
  - **Contracts passed between capabilities**:
    - `exposed_datasets` (`ExposedDataset`): raw schema (`raw_<domain>_<name>`), table names, primary key, and captured column types emitted by ingestion.
    - `exposed_marts` (`ExposedMart`): contracted mart schema (`<domain>_<name>`), mart name, `unique_key`, `not_null`, derived column stubs, and `product_path` emitted by transformation.
    - `consumed_marts` (`ExposedMart`): upstream marts resolved from `consumes: ["<domain>/<name>.<mart>"]`.
  - Accumulated Python `dependencies` and emitted `FileSpec` objects.
- **`WorkspaceIR`** aggregates `PlatformConfig` and **all** `ProductIR` objects during Pass 2 so horizontal providers can synthesize repo-wide files (`pyproject.toml`, `.gitignore`, GitHub Actions workflows, `CODEOWNERS`, Dagster definitions, and the static + interactive HTML catalog).

**Why use an IR?** It decouples capability providers from each other's file formats:
- `SqlmeshTransformationProvider` and `DbtTransformationProvider` don't inspect `ingest/pipeline.py` or `dlt` templates—they simply read `product_ir.exposed_datasets` and `product_ir.consumed_marts`.
- `StreamlitBiProvider` doesn't parse SQL models—it reads `product_ir.exposed_marts` and `product_ir.consumed_marts`.
- If you swap `sqlmesh` for `dbt` (or plug in a custom provider via `entry_points`), downstream `export`, `bi`, `dagster`, and `catalog` providers keep working unchanged.

---

### File Ownership Model (`[MANAGED]` vs `[SCAFFOLD]` vs User-Authored)

Every file synthesized by `dpf` has a `FileOwnership` (`src/dpf/ir.py`) that defines who owns it after creation:

| Category | Header on Disk | First `dpf sync` | Subsequent `dpf sync` | Checked by `dpf check` | Owner |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`[MANAGED]`** | `# DO NOT EDIT - Managed by dpf (sha256:...)` (`--` for `.sql`, `<!-- ... -->` for `.html`) | Created with SHA-256 header | **Overwritten** if rendered output changed | **Yes** (missing, header removed, checksum mismatch, or out of sync with manifest) | **`dpf` (automated)** |
| **`[SCAFFOLD]`** | None | Created only if missing | **Skipped** (`UNCHANGED`) once on disk | **No** (free to edit) | **Domain Engineer** |
| **User-Authored & State** | None | Not synthesized by `dpf sync` | Untouched (`platform.yaml`, `data-product.yaml`, `schemas/raw.yaml`) | Validated as inputs (`platform.yaml`, `data-product.yaml`) | **Platform / Domain Team** (`schemas/raw.yaml` auto-updated by `dpf dev`) |

- **Drift protection (`[MANAGED]`)**: If someone manually edits a `[MANAGED]` file, `dpf check` fails with exit code `2` (checksum mismatch). Run `dpf sync` to restore it, or `dpf product eject <domain>/<name>` to permanently strip managed headers and opt the product out (`managed: false`).
- **Orphan cleanup (`[MANAGED]`)**: If you disable a capability or rename a mart, stale `[MANAGED]` files left on disk are flagged as orphans by `dpf sync` / `dpf check` (and fail `dpf check --strict`). Run `dpf sync --prune` to delete them cleanly.

#### Complete Ownership Reference

| Path (relative to repo or product root) | Ownership | Producer | Purpose |
| :--- | :--- | :--- | :--- |
| `platform.yaml` | User (Platform) | `dpf init` / Platform team | Platform defaults, provider allow-lists, policies |
| `pyproject.toml` (root) | `[MANAGED]` | `CoreWorkspaceProvider` | Root dev/tooling project (`dpf`, `pytest`, `ruff`) |
| `.gitignore` | `[MANAGED]` | `CoreWorkspaceProvider` | Ignores `.venv`, `local_data`, `.sqlmesh`, `.dlt/pipelines`, secrets |
| `.github/workflows/dpf-check.yml` | `[MANAGED]` | `GitHubActionsWorkspaceProvider` | PR/main `dpf check`, `dpf affected` matrix, lint/tests |
| `.github/workflows/product-<domain>-<name>.yml` | `[MANAGED]` | `GitHubActionsWorkspaceProvider` | Per-product cron/push pipeline workflow |
| `.github/CODEOWNERS` | `[MANAGED]` | `CodeownersWorkspaceProvider` | Maps `/products/<domain>/<name>/` to `metadata.owner` |
| `orchestration/dagster_definitions.py` | `[MANAGED]` | `DagsterWorkspaceProvider` | Dagster `@asset` graph + schedules (when `generateDagster: true`) |
| `catalog/catalog.yaml`, `catalog/CATALOG.md`, `catalog/index.html` | `[MANAGED]` | `CatalogWorkspaceProvider` | Machine-readable catalog, Mermaid lineage, and interactive SVG explorer (when `generateCatalog: true`) |
| `products/<d>/<n>/data-product.yaml` | User (Domain) | `dpf product add` / Domain team | Declarative product manifest (`consumes`, `capabilities`) |
| `products/<d>/<n>/pyproject.toml` | `[MANAGED]` | `CoreWorkspaceProvider` | Isolated per-product `uv` project (`dpf-<domain>-<name>`) |
| `products/<d>/<n>/schemas/raw.yaml` | State Snapshot | `dpf dev` (`--capture-schema-only`) | Captured DuckDB raw table columns & normalized SQL types |
| `products/<d>/<n>/.dlt/config.toml` | `[MANAGED]` | `DltIngestionProvider` | Non-secret `dlt` configuration |
| `products/<d>/<n>/.dlt/secrets.toml.example` | `[MANAGED]` | `DltIngestionProvider` | Example credentials template tailored to `prodEngine` |
| `products/<d>/<n>/ingest/pipeline.py` | `[MANAGED]` | `DltIngestionProvider` | Runs `dlt` pipeline targeting DuckDB (`local`) or `prodEngine` |
| `products/<d>/<n>/ingest/registry.py` | `[MANAGED]` | `DltIngestionProvider` | Auto-wires all custom `ingest/resources/*.py` modules |
| `products/<d>/<n>/ingest/resources/<res>.py` | `[SCAFFOLD]` | `DltIngestionProvider` | Per-resource `@dlt.resource` extractor (when custom sources exist) |
| `products/<d>/<n>/ingest/source.py` | `[SCAFFOLD]` | `DltIngestionProvider` | Re-exports `build_resources` from `ingest.registry` |
| `products/<d>/<n>/transform/config.yaml` | `[MANAGED]` | `SqlmeshTransformationProvider` | SQLMesh `local` DuckDB (`catalogs:` for consumed upstreams) + conditional `prod` gateway |
| `products/<d>/<n>/transform/external_models.yaml` | `[MANAGED]` | `SqlmeshTransformationProvider` | SQLMesh external schemas for `exposed_datasets` + `consumed_marts` |
| `products/<d>/<n>/transform/dbt_project.yml` | `[MANAGED]` | `DbtTransformationProvider` | dbt project config (`profile: <domain>_<name>`) |
| `products/<d>/<n>/transform/profiles.yml` | `[MANAGED]` | `DbtTransformationProvider` | dbt `local` DuckDB (with read-only `attach:` for consumed upstreams) + `prod` target |
| `products/<d>/<n>/transform/models/sources.yml` | `[MANAGED]` | `DbtTransformationProvider` | dbt `source()` declarations for `exposed_datasets` + `consumed_marts` |
| `products/<d>/<n>/transform/models/marts/schema.yml` | `[MANAGED]` | `DbtTransformationProvider` | dbt `unique` / `not_null` tests derived from `MartContract` |
| `products/<d>/<n>/transform/tests/assert_*_unique_key.sql` | `[MANAGED]` | `DbtTransformationProvider` | Composite `uniqueKey` singular dbt test (when > 1 key column) |
| `products/<d>/<n>/transform/models/staging/stg_<res>.sql` | `[SCAFFOLD]` | SQLMesh / dbt provider | Per-resource staging SQL selecting from `raw_<d>_<n>.<res>` |
| `products/<d>/<n>/transform/models/marts/<mart>.sql` | `[SCAFFOLD]` | SQLMesh / dbt provider | Starter mart SQL model (with contract audits for SQLMesh) |
| `products/<d>/<n>/transform/tests/test_<mart>.yaml` | `[SCAFFOLD]` | `SqlmeshTransformationProvider` | Starter SQLMesh YAML unit test |
| `products/<d>/<n>/transform/models/marts/unit_tests.yml` | `[SCAFFOLD]` | `DbtTransformationProvider` | Starter dbt unit tests |
| `products/<d>/<n>/export/pipeline.py` | `[MANAGED]` | `DltExportProvider` | Reads `<domain>_<name>.<fromMart>` and exports via `dlt` |
| `products/<d>/<n>/export/sink.py` | `[SCAFFOLD]` | `DltExportProvider` | `@dlt.destination` webhook/custom rETL sinks |
| `products/<d>/<n>/bi/dpf_marts.py` | `[MANAGED]` | `StreamlitBiProvider` | `MARTS` registry + `load_mart()` query helper |
| `products/<d>/<n>/bi/app.py` | `[SCAFFOLD]` | `StreamlitBiProvider` | Streamlit UI importing `MARTS` and `load_mart` from `bi/dpf_marts.py` |
| `products/<d>/<n>/api/dpf_marts.py` | `[MANAGED]` | `FastApiProvider` | `MARTS` registry + `load_mart()` query helper |
| `products/<d>/<n>/api/main.py` | `[SCAFFOLD]` | `FastApiProvider` | FastAPI app (`/health`, `/marts`, `/marts/{mart_id}`) importing `api/dpf_marts.py` |

---

## 2. End-to-End Capability Glue Flow

Capabilities inside a data product—and across products—are glued together by **compile-time IR contracts** plus **deterministic warehouse schema naming**.

```mermaid
flowchart LR
    Manifest["data-product.yaml"] -->|"Pass 1: ingestion"| DltIng["DltIngestionProvider"]
    DltIng -->|"[MANAGED] ingest/pipeline.py + [SCAFFOLD] ingest/source.py"| RawDB["DuckDB / prodEngine: raw_&lt;domain&gt;_&lt;name&gt;.&lt;resource&gt;"]
    DltIng -->|"ExposedDataset"| TransProv["Sqlmesh / Dbt Provider"]
    RawDB -->|"dpf dev (--capture-schema-only)"| RawYAML["schemas/raw.yaml"]
    RawYAML -->|"dpf sync"| TransProv
    TransProv -->|"[MANAGED] external_models.yaml or sources.yml"| MartDB["DuckDB / prodEngine: &lt;domain&gt;_&lt;name&gt;.&lt;mart&gt;"]
    TransProv -->|"ExposedMart"| ExpProv["DltExportProvider"]
    TransProv -->|"ExposedMart"| BiProv["StreamlitBiProvider"]
    TransProv -->|"consumes: domain/name.mart"| Downstream["Downstream ProductIR (consumed_marts)"]
    ExpProv -->|"[MANAGED] export/pipeline.py reads fromMart"| MartDB
    BiProv -->|"[MANAGED] bi/dpf_marts.py + [SCAFFOLD] bi/app.py"| MartDB
    Downstream -->|"Pass 2: WorkspaceIR"| Horizontal["pyproject.toml, CI, CODEOWNERS, Dagster, Catalog"]
```

### How Each Handoff Works

1. **Ingestion (`dlt`) → Storage (`raw_<domain>_<name>`)**:
   - `DltIngestionProvider` registers an `ExposedDataset` on `ProductIR` with `schema_name = "raw_<domain>_<name>"` and `table_names = ingestion.source.resources`.
   - At runtime, `[MANAGED]` `ingest/pipeline.py` runs `dlt` into `local_data/warehouse.duckdb` when `DPF_ENV=local` (or `platform.defaults.prodEngine` when `DPF_ENV=prod`), writing tables into `raw_<domain>_<name>`.

2. **Ingestion → Transformation (The Schema Capture Loop)**:
   - On the first `dpf sync`, `schemas/raw.yaml` does not exist yet, so `SqlmeshTransformationProvider` emits placeholder columns (`id: TEXT`, `sample_value: BIGINT`) in `transform/external_models.yaml` (and `DbtTransformationProvider` emits tables without columns in `transform/models/sources.yml`).
   - When you run `dpf dev <domain>/<name>` (or `dpf dev <domain>/<name> --capture-schema-only`), `dpf` executes `ingest/pipeline.py`, queries DuckDB's `information_schema.columns` for schema `raw_<domain>_<name>` (ignoring internal `_dlt%` tables), normalizes DuckDB types (e.g., `VARCHAR` → `TEXT`, `INTEGER` → `INT`, `TIMESTAMP WITH TIME ZONE` → `TIMESTAMPTZ`), writes `schemas/raw.yaml`, and **immediately re-runs `dpf sync`**.
   - Re-syncing feeds `schemas/raw.yaml` into `ProductIR.raw_schemas` → `ExposedDataset.table_columns`, updating `[MANAGED]` `transform/external_models.yaml` or `transform/models/sources.yml` with real column names and types.

3. **Transformation (`sqlmesh` / `dbt`) → Export (`dlt`)**:
   - `validate_workspace()` (`src/dpf/policy.py`) rejects any `export.targets[].fromMart` that is not declared in `capabilities.transformation.marts` (when transformation is configured).
   - `DltExportProvider` emits `[MANAGED]` `export/pipeline.py`, which queries `SELECT * FROM <domain>_<name>.<fromMart>` and writes to `local_data/exports/` (or `local_data/published_<target>.duckdb`) locally, or `DPF_EXPORT_DESTINATION` / `target.destination` in prod.

4. **Transformation → BI (`streamlit`)**:
   - `validate_workspace()` requires a product with `capabilities.bi` to have either local `transformation.marts` or at least one cross-product `consumes` entry.
   - `StreamlitBiProvider` collects both `product_ir.consumed_marts` and `product_ir.exposed_marts` and generates:
     - `[MANAGED]` `bi/dpf_marts.py` containing a `MARTS` dict (schema, mart name, columns, keys, local DuckDB path) and `load_mart(mart_id)`.
     - `[SCAFFOLD]` `bi/app.py`, which imports `MARTS` and `load_mart` so domain engineers can build custom Streamlit visualizations without worrying about connection plumbing.

5. **Cross-Product Glue (`consumes`)**:
   - A downstream product declares `consumes: ["<upstream_domain>/<upstream_name>.<mart_name>"]`.
   - `validate_workspace()` verifies the upstream product and mart exist, prevents self-references, and runs cycle detection.
   - `resolve_workspace()` topologically sorts products (`_order_products_by_consumes`) so upstream `ProductIR.exposed_marts` populate before downstream `ProductIR.consumed_marts`.
   - Downstream `external_models.yaml` / `sources.yml`, `bi/dpf_marts.py`, `orchestration/dagster_definitions.py` (`deps`), `catalog/CATALOG.md` (Mermaid lineage), and `dpf affected` (transitive PR blast radius) are all wired automatically from `consumes`.

---

## 3. Platform Engineer Workflows

Platform engineers own `platform.yaml`, provider governance, monorepo CI, and custom `dpf` plugins.

### Workflow P1: Bootstrap a New Platform Monorepo

1. Initialize the workspace (interactive wizard or flags):
   ```bash
   mkdir acme-data-platform && cd acme-data-platform
   dpf init acme-platform --prod-engine snowflake --transform-engine sqlmesh
   ```
   Use `--transform-engine both` (or `--allow-transform-engine dbt`) if domain teams may choose between SQLMesh and dbt.
2. Tune `platform.yaml` policies and horizontal extensions:
   - `policies.requireOwner`, `policies.requireDomainTag`, `policies.requireMartContracts`
   - `policies.allowedExportDestinations: ["filesystem", "s3", "postgres"]`
   - `policies.generateCodeowners: true`
   - `policies.generateDagster: true` (emits `orchestration/dagster_definitions.py`)
   - `policies.generateCatalog: true` (emits `catalog/catalog.yaml` and `catalog/CATALOG.md`)
3. Preview and apply workspace changes:
   ```bash
   dpf sync --dry-run --diff
   dpf sync --install
   ```

### Workflow P2: Roll Out Platform-Wide Upgrades & Enforce Governance

When you update `platform.yaml` (for example, changing `prodEngine`, enabling `generateCatalog`, or updating `defaults.dpfVersion`) or upgrade the `dpf` CLI:

1. Check fleet status and preview diffs:
   ```bash
   dpf status
   dpf sync --dry-run --diff
   ```
2. Re-synthesize all `[MANAGED]` files across every managed product (and prune stale ones if needed):
   ```bash
   dpf sync --prune
   ```
   > `[SCAFFOLD]` files owned by domain teams are untouched; ejected products (`managed: false`) are skipped by Pass 1.
3. Verify the entire monorepo passes policy, drift, and orphan checks:
   ```bash
   dpf check --strict
   ```
4. Troubleshoot environment or workspace issues across products:
   ```bash
   dpf doctor
   dpf doctor <domain>/<name> --full --json
   ```

### Workflow P3: Incremental PR CI & Affected-Product Testing

`GitHubActionsWorkspaceProvider` generates `.github/workflows/dpf-check.yml`:
1. Runs `uv sync --frozen`, `uv run dpf check`, `ruff check .`, and `pytest -v`.
2. Calls `uv run dpf affected --json` to compute impacted `<domain>/<name>` products from `git diff --name-only origin/main...HEAD` (transitively propagating across `consumes`, marking all products if `platform.yaml` changed, or marking shared-root products without their own `pyproject.toml` if root `pyproject.toml`/`uv.lock` changed).
3. Fans out a `test-affected` matrix job running `uv run dpf dev "<product>"` for each affected product.

### Workflow P4: Extend `dpf` with Custom Providers

To add a custom capability provider (e.g., a FastAPI API provider, custom ingestion/export provider, or horizontal catalog/governance provider):

1. Implement `ProductCapabilityProvider` (Pass 1) or `WorkspaceCapabilityProvider` (Pass 2) from `src/dpf/ir.py`.
2. Register it in your plugin package's `pyproject.toml` under `dpf.providers.ingestion`, `dpf.providers.transformation`, `dpf.providers.export`, `dpf.providers.bi`, or `dpf.workspace.providers`.
3. Verify discovery with `dpf plugins` and allow-list Pass 1 providers in `platform.yaml`.

---

## 4. Domain Engineer Workflows

Domain engineers own `products/<domain>/<name>/data-product.yaml`, extraction logic in `ingest/source.py`, SQL models/tests, and BI/app code.

### Workflow D1: Create & Onboard a New Data Product

1. Scaffold the product (interactive prompts or flags):
   ```bash
   dpf product add billing/invoices --owner team-billing@acme.com --tag finance
   ```
   Pass `--transform-engine dbt` if allowed by `platform.yaml`, or `--no-ingest` / `--no-export` to tailor capabilities.
2. Inspect the synthesized product contract and IR wiring:
   ```bash
   dpf status billing/invoices
   ```
3. Edit `products/billing/invoices/data-product.yaml` to declare:
   - `capabilities.ingestion.source`: `type: custom` or `type: verified` (e.g., a `dlt` verified source module), `name`, `resources` (table list), `writeDisposition` (`merge` | `append` | `replace`), and `primaryKey`.
   - `capabilities.transformation.marts`: list of mart names and `contract: { uniqueKey: [...], notNull: [...] }`.
   - Optional `capabilities.export.targets` (`fromMart`, `destination`, `format`) and/or `capabilities.bi` (`title`, `port`).
4. Sync `[MANAGED]` files and workspace deps:
   ```bash
   dpf sync --install
   ```
5. If `source.type == "custom"`, implement real extraction logic inside `[SCAFFOLD]` `products/billing/invoices/ingest/source.py` (replacing the stub `yield`).

### Workflow D2: Local DuckDB Dev Loop & Schema Capture

Run the full local pipeline against `products/billing/invoices/local_data/warehouse.duckdb`:

```bash
dpf dev billing/invoices
```

This runs five steps in order:
1. `ingest/pipeline.py` (`DPF_ENV=local`) → loads `raw_billing_invoices.*` into DuckDB.
2. `capture_raw_schemas()` + `dpf sync` → writes `schemas/raw.yaml` and updates `[MANAGED]` `transform/external_models.yaml` (or `transform/models/sources.yml`).
3. Transformation unit tests (`sqlmesh test` or part of `dbt build`).
4. Transformation execution & contract audits (`sqlmesh plan --no-prompts --auto-apply` or `dbt build`).
5. `export/pipeline.py` → exports contracted marts to `local_data/exports/` (or `local_data/published_<target>.duckdb`).

Useful iteration flags:
- `dpf dev billing/invoices --no-ingest`: iterate on SQL models without re-running ingestion.
- `dpf dev billing/invoices --test-only`: run transformation tests only.
- `dpf dev billing/invoices --capture-schema-only`: refresh `schemas/raw.yaml` and re-sync `external_models.yaml` / `sources.yml` without running transform/export.
- If `capabilities.bi` is enabled, launch the local dashboard:
  ```bash
  uv run streamlit run products/billing/invoices/bi/app.py
  ```

### Workflow D3: Add a New Resource to an Existing Source

Suppose `billing/invoices` already ingests `invoices` and you want to add `credit_notes`:

1. **Declare the resource** via CLI (which preserves comments in `data-product.yaml` and runs `dpf sync` automatically):
   ```bash
   dpf product source add-resource billing/invoices credit_notes
   ```
   *(Or edit `products/billing/invoices/data-product.yaml` directly and run `dpf sync`; you can also manage capabilities, marts, `consumes`, and export targets via `dpf product update`, `dpf product capability`, `dpf product mart`, `dpf product consume`, `dpf product export-target`, and `dpf product remove`.)*
2. **Update extraction** (if `source.type == "custom"`):
   - Because custom resources live in per-resource `[SCAFFOLD]` files (`ingest/resources/credit_notes.py`) and `[MANAGED]` `ingest/registry.py` auto-wires all declared resources, existing `ingest/resources/invoices.py` edits are preserved untouched.
   - *(If `source.type == "verified"`, `[MANAGED]` `ingest/pipeline.py` updates automatically via `dpf sync` to include `.with_resources("invoices", "credit_notes")`.)*
3. **Sync & capture schema**:
   ```bash
   dpf sync
   dpf dev billing/invoices
   ```
   - `dpf sync` scaffolds `transform/models/staging/stg_credit_notes.sql` automatically while leaving existing `stg_invoices.sql` edits untouched.
   - `dpf dev` ingests `credit_notes` into `raw_billing_invoices.credit_notes`, captures its columns into `schemas/raw.yaml`, and re-syncs `[MANAGED]` `external_models.yaml` / `sources.yml`.
4. **Wire into marts** (domain-owned `[SCAFFOLD]`):
   - Join `stg_credit_notes` in a mart model or add a new mart to `data-product.yaml` (`transformation.marts`), then run `dpf dev billing/invoices` to test and build.

### Workflow D4: Consume Another Data Product's Mart

To build a downstream analytics, export, or BI product from another product's contracted mart:

1. Declare `consumes` in your `data-product.yaml`:
   ```yaml
   consumes:
     - billing/invoices.mart_monthly_revenue
   ```
2. Run `dpf sync`:
   - `dpf` validates that `billing/invoices` and `mart_monthly_revenue` exist (and no cycles exist).
   - Downstream `transform/external_models.yaml` (or `models/sources.yml`), local DuckDB `ATTACH` / `catalogs:` configs, `bi/dpf_marts.py`, and `api/dpf_marts.py` are wired automatically to `billing_invoices.mart_monthly_revenue`.
3. Reference `billing_invoices.mart_monthly_revenue` in your downstream `[SCAFFOLD]` SQL models (or select it in `bi/app.py` / `api/main.py`). To build missing upstream DuckDB state locally before running your product, pass `--with-upstream`:
   ```bash
   dpf dev analytics/revenue --with-upstream
   ```
4. Inspect upstream/downstream lineage and blast radius anytime in the terminal or browser:
   ```bash
   dpf lineage analytics/revenue
   dpf explore --serve
   ```

### Workflow D5: Pre-PR Verification & Optional Eject

Before opening a pull request:
1. Run `dpf dev <domain>/<name>` and ensure `schemas/raw.yaml` (if present) is committed with your changes.
2. Run `dpf check` (confirm 0 policy violations and 0 managed-file drift).
3. If a product ever outgrows `dpf`'s templates and needs full manual control over `.dlt/*`, `transform/config.yaml`, `pyproject.toml`, or CI workflows, eject permanently:
   ```bash
   dpf product eject <domain>/<name>
   ```
   This strips all `# DO NOT EDIT - Managed by dpf ...` headers in the product and its per-product workflow, sets `managed: false` in `data-product.yaml`, and re-syncs the root workspace.
