# CLI Commands

Every `dpf` command operates relative to `--path` (default `.`). Machine-readable commands support `-o/--output [table|json|txt]` and `--json`.

---

## Exit Codes

| Code | Constant | Meaning |
| ---: | :--- | :--- |
| `0` | `EXIT_OK` | Command completed with no policy, drift, or runtime errors. |
| `1` | `EXIT_RUNTIME_ERROR` | Missing config/product, invalid YAML or identifier, `dpf dev` step failure, or failed `dpf doctor` / `dpf debug` check. |
| `2` | `EXIT_VALIDATION_ERROR` | Policy violation, managed-file checksum/parity drift, or orphaned managed files under `dpf check --strict`. |

---

## Command Reference

### `dpf init [NAME]`

Initialize a new `dpf` monorepo with `platform.yaml`, `uv` workspace `pyproject.toml`, `.gitignore`, and `.github/workflows/dpf-check.yml`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Directory to initialize. |
| `--prod-engine` | `snowflake` | Production warehouse (`snowflake`, `bigquery`, `postgres`, `motherduck`). |
| `--transform-engine` | `sqlmesh` | Default transformation engine (`sqlmesh`, `dbt`, `dbt-core`, `both`). |
| `--allow-transform-engine` | `()` | Additional transformation engines to allow in `platform.yaml` (repeatable). |
| `--dpf-version` | `None` | Optional PEP 508 specifier, version, git/file URL, or local path for root `[dependency-groups].dev`. |
| `--interactive / --non-interactive` | auto | Force or disable interactive onboarding prompts. |

---

### `dpf add [PRODUCT]`

Add a new data product (`<domain>/<name>`) and synthesize its product and workspace files.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--owner TEXT` | `data-team@example.com` | Product owner (email, team handle, or GitHub team). |
| `--tag TEXT` | `core` | Metadata tag (repeatable). |
| `--ingest / --no-ingest` | `--ingest` | Enable `dlt` ingestion capability. |
| `--transform / --no-transform` | `--transform` | Enable transformation capability. |
| `--transform-engine` | platform default | Transformation provider (`sqlmesh`, `dbt`, `dbt-core`). |
| `--export / --no-export` | `--export` | Enable `dlt` export capability. |
| `--sync / --no-sync` | `--sync` | Run workspace synthesis after creating `data-product.yaml`. |
| `--install / --no-install` | auto | Run `uv sync` after synthesizing workspace dependencies. |
| `--interactive / --non-interactive` | auto | Force or disable interactive capability prompts. |

---

### `dpf sync`

Synthesize `[MANAGED]` files and create missing `[SCAFFOLD]` files across the monorepo (`ProductIR` -> `WorkspaceIR`). Supports `-o/--output` and `--json`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--dry-run` | `False` | Preview file actions (`create`, `update`, `unchanged`, `delete`) without writing. |
| `--diff` | `False` | Display colorized unified diffs for changed files. |
| `--prune` | `False` | Delete orphaned `[MANAGED]` files no longer declared in manifests. |
| `--install` | `False` | Run `uv sync` after syncing files (ignored with `--dry-run`). |

---

### `dpf check`

Validate manifests, platform policies, mart contracts, cross-product `consumes` references, and SHA-256 `[MANAGED]` file checksums. Supports `-o/--output` and `--json`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--diff` | `False` | Show unified diffs for drifted managed files. |
| `--strict` | `False` | Treat orphaned managed files as validation errors (exit code `2`). |

---

### `dpf status`

Display a per-product summary table of owners, capabilities, managed/ejected mode, drift count, and policy violation count. Supports `--path`, `-o/--output`, and `--json`.

---

### `dpf doctor`

Verify local `python >= 3.12`, `uv`, `git`, and workspace `.venv` packages (`dlt`, `sqlmesh`, `dbt-core`, `duckdb`, `streamlit`, `fastapi`, `uvicorn` as required by discovered products). Supports `--path`, `-o/--output`, and `--json`.

---

### `dpf info [PRODUCT]`

Display `dpf` runtime version, workspace platform summary, plugins, or detailed metadata and local DuckDB state for a single `<domain>/<name>` product. Supports `--path`, `-o/--output`, and `--json`.

---

### `dpf debug [PRODUCT]`

Run categorized environment, git, workspace, and product diagnostics with automatic secret redaction. Supports `--path`, `-o/--output`, and `--json`.

---

### `dpf dev PRODUCT`

Run the local DuckDB development pipeline (`ingest` -> `capture-schema` -> `transform` -> `export`) for `<domain>/<name>`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--skip-ingest` | `False` | Skip the `ingest/pipeline.py` step. |
| `--skip-export` | `False` | Skip the `export/pipeline.py` step. |
| `--capture-schema / --no-capture-schema` | `--capture-schema` | Snapshot DuckDB raw tables into `schemas/raw.yaml` and re-sync external models. |
| `--test-only` | `False` | Run transformation unit tests only. |
| `--with-upstream` | `False` | Run upstream `consumes` products in topological order first. |
| `--verbose` | `False` | Stream raw subprocess output directly. |
| `--sync-deps / --no-sync-deps` | `--sync-deps` | Automatically run `uv sync` if `.venv` or required product packages are missing. |

---

### `dpf capture-schema PRODUCT`

Introspect DuckDB `raw_<domain>_<name>` tables in `local_data/warehouse.duckdb`, write `schemas/raw.yaml`, and re-run `dpf sync` to update `external_models.yaml` / `sources.yml`. Accepts `--path`.

---

### `dpf eject PRODUCT`

Strip `# DO NOT EDIT - Managed by dpf ...` / `-- DO NOT EDIT ...` headers under `products/<domain>/<name>/` and its per-product GitHub workflow, set `managed: false` in `data-product.yaml`, and re-sync the workspace. Accepts `--path`.

---

### `dpf affected`

Compute `<domain>/<name>` products impacted by git diff or explicit `--changed-file` paths (including transitive downstream consumers). Supports `-o/--output` and `--json`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--base TEXT` | `origin/main` | Git base ref for `git diff --name-only <base>...HEAD`. |
| `--changed-file TEXT` | `()` | Explicit changed file path(s) instead of running `git diff` (repeatable). |

---

### `dpf lineage [PRODUCT]`

Inspect workspace-wide product lineage or a single product's upstream dependencies and downstream blast radius. Supports `--path`, `-o/--output`, and `--json`.

---

### `dpf explore`

Generate and optionally open or serve the self-contained interactive HTML catalog and SVG lineage explorer (`catalog/index.html`).

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--out PATH` | `catalog/index.html` | Output HTML file path. |
| `--open / --no-open` | `--no-open` | Open the generated HTML explorer in the default browser. |
| `--serve` | `False` | Serve the explorer directory over localhost HTTP. |
| `--port INTEGER` | `8765` | Localhost HTTP port when `--serve` is set. |

---

### `dpf plugins`

List all active Pass 1 (`dpf.providers.*`) and Pass 2 (`dpf.workspace.providers`) plugins and their origin (`builtin` vs `entry_point:<dist>`). Supports `-o/--output` and `--json`.

---

### `dpf upgrade`

Install or upgrade the local `dpf` CLI from GitHub via `uv tool`. Supports `-o/--output` and `--json`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--version TEXT` | `None` | Install a specific GitHub release tag or ref (e.g. `v0.2.0`). |
| `--edge` | `False` | Install the latest commit from `main`. |
| `--check` | `False` | Check for a newer release without modifying the local installation. |
| `--force` | `False` | Reinstall even if already up to date or running from an editable checkout. |
| `--dry-run` | `False` | Print the resolved target and `uv` command without executing it. |

---

### `dpf completion SHELL`

Print shell completion script for `bash`, `zsh`, or `fish`.
