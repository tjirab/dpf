# CLI Commands

Every workspace command operates relative to `--path` (default `.` for workspace commands; auto-detected from parent directories for `dpf product adopt`). Machine-readable commands support `-o/--output [table|json|txt]` and `--json`, returning JSON object envelopes with `"ok": bool` and suppressing interactive prompts whenever output format is not `table`.

---

## Exit Codes

| Code | Constant | Meaning |
| ---: | :--- | :--- |
| `0` | `EXIT_OK` | Command completed with no policy, drift, or runtime errors. |
| `1` | `EXIT_RUNTIME_ERROR` | Missing config/product, invalid YAML or identifier, `dpf dev` step failure, or toolchain/runtime failure in `dpf doctor`. |
| `2` | `EXIT_VALIDATION_ERROR` | Policy violation, managed-file checksum/parity drift, orphaned managed files under `dpf check --strict`, or pure policy/drift failures in `dpf doctor`. |

---

## Core Commands

### `dpf init [NAME]`

Initialize a new `dpf` monorepo with `platform.yaml`, `uv` workspace `pyproject.toml`, `.gitignore`, and `.github/workflows/dpf-check.yml`. Supports `-o/--output` and `--json`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Directory to initialize. |
| `--prod-engine` | `snowflake` | Production warehouse (`snowflake`, `bigquery`, `postgres`, `motherduck`). |
| `--transform-engine` | `sqlmesh` | Default transformation engine (`sqlmesh`, `dbt`, `dbt-core`, `both`). |
| `--allow-transform-engine` | `()` | Additional transformation engines to allow in `platform.yaml` (repeatable). |
| `--dpf-version` | `None` | Optional PEP 508 specifier, version, git/file URL, or local path for root `[dependency-groups].dev`. |
| `--tff / --no-tff` | `--no-tff` | Enable transformation fitness functions (`tff`) config and CI checks. |
| `--tff-fail-under INTEGER` | `None` | Minimum `tff` health score (0–100) required in CI (implies `--tff`). |
| `--interactive / --non-interactive` | auto | Force or disable interactive onboarding prompts. |

---

### `dpf sync`

Synthesize `[MANAGED]` files and create missing `[SCAFFOLD]` files across the monorepo (`ProductIR` -> `WorkspaceIR`). Supports `-o/--output` and `--json`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--dry-run` | `False` | Preview file actions (`create`, `update`, `unchanged`, `delete`) without writing. |
| `--diff` | `False` | Display colorized unified diffs for changed files. |
| `--prune` | `False` | Delete orphaned `[MANAGED]` files no longer declared in manifests. |
| `--force` | `False` | Overwrite locally modified `[MANAGED]` files. |
| `--install` | `False` | Run `uv sync` after syncing files (ignored with `--dry-run`). |

---

### `dpf check`

Deterministic CI and contract validation gate: validates manifests, platform policies (respecting `policies.enforcement` tiers and active waivers), mart contracts, cross-product `consumes` references, and SHA-256 `[MANAGED]` file checksums. Exits `0` when only `warn`-mode or baselined `ratchet` findings exist, and exits `2` on `error`-mode violations, unbaselined `ratchet` violations, expired waivers, managed-file drift, or `--strict` orphans. Supports `-o/--output` and `--json`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--diff` | `False` | Show unified diffs for drifted managed files. |
| `--strict` | `False` | Treat orphaned managed files as validation errors (exit code `2`). |
| `--update-baseline` | `False` | Write current active `ratchet`-mode violations to `.dpf-baseline.json`. |

---

### `dpf affected`

Compute `<domain>/<name>` products impacted by git diff or explicit `--changed-file` paths (including transitive downstream consumers). Supports `-o/--output` and `--json` (`{"ok": true, "products": [...]}`).

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--base TEXT` | `origin/main` | Git base ref for `git diff --name-only <base>...HEAD`. |
| `--changed-file TEXT` | `()` | Explicit changed file path(s) instead of running `git diff` (repeatable). |

---

## Product Lifecycle (`dpf product`)

All product manifest and lifecycle commands live under `dpf product` and support `-o/--output` and `--json`.

### `dpf product add [PRODUCT]`

Add a new data product (`<domain>/<name>`) and synthesize its product and workspace files. Passing an explicit `PRODUCT` skips the interactive wizard unless `--interactive` is set.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--owner TEXT` | `data-team@example.com` | Product owner (email, team handle, or GitHub team). |
| `--tag TEXT` | `core` | Metadata tag (repeatable). |
| `--ingest / --no-ingest` | `--ingest` | Enable `dlt` ingestion capability. |
| `--transform / --no-transform` | `--transform` | Enable transformation capability. |
| `--transform-engine` | platform default | Transformation provider (`sqlmesh`, `dbt`, `dbt-core`). |
| `--export / --no-export` | `--export` | Enable `dlt` export capability. |
| `--bi / --no-bi` | `--no-bi` | Enable Streamlit BI dashboard capability. |
| `--bi-title TEXT` | `None` | Optional BI dashboard title. |
| `--bi-port INTEGER` | `8501` | BI dashboard port. |
| `--api / --no-api` | `--no-api` | Enable FastAPI REST API capability. |
| `--api-title TEXT` | `None` | Optional FastAPI title. |
| `--api-port INTEGER` | `8000` | API server port. |
| `--consume TEXT` | `()` | Upstream mart to consume (`<domain>/<name>.<mart>`, repeatable). |
| `--sync / --no-sync` | `--sync` | Run workspace synthesis after creating `data-product.yaml`. |
| `--install / --no-install` | auto | Run `uv sync` after synthesizing workspace dependencies. |
| `--interactive / --non-interactive` | auto | Force or disable interactive capability prompts. |

---

### `dpf product adopt TARGET_PATH`

Inspect an existing dbt (`dbt_project.yml`) or SQLMesh (`config.yaml` + `models/`) project in place and scaffold a `managed: false` `data-product.yaml` manifest without generating CI, packaging, or orchestration files. Enables `dpf check`, `dpf lineage`, `dpf explore`, and `dpf affected` on brownfield repositories.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | auto-detect | Monorepo root containing `platform.yaml` (auto-detected from parent directories if omitted). |
| `--domain TEXT` | inferred | Override inferred `<domain>` identifier. |
| `--name TEXT` | inferred | Override inferred `<name>` identifier. |
| `--owner TEXT` | `data-team@example.com` | Product owner written to `metadata.owner`. |
| `--tag TEXT` | `adopted` | Metadata tag (repeatable). |
| `--consume TEXT` | `()` | Upstream mart to consume (`<domain>/<name>.<mart>`, repeatable). |
| `--force` | `False` | Overwrite an existing `data-product.yaml` in `TARGET_PATH`. |
| `--dry-run` | `False` | Preview the generated manifest without writing to disk. |

---

### `dpf product update [PRODUCT]`

Interactively or via flags update metadata (`--owner`, `--add-tag`, `--remove-tag`) and existing capability settings (`--schedule`, `--bi-title`, `--bi-port`, `--api-title`, `--api-port`) on a managed product while preserving comments in `data-product.yaml`. Use `dpf product capability` and `dpf product consume` to add/remove capabilities or `consumes` references.

Supports `--path`, `--dry-run`, `--diff`, `--sync / --no-sync`, `--prune / --no-prune`, `--interactive / --non-interactive`, `-o/--output`, and `--json`.

---

### `dpf product capability`

Add or remove capabilities (`ingestion`, `transformation`, `export`, `bi`, `api`) on an existing managed product.

- `dpf product capability add PRODUCT [CAPABILITY_NAME]` — Add and configure a capability (interactive prompts when `CAPABILITY_NAME` is omitted or `--interactive` is set, or via flags such as `--transform-engine`, `--mart-name`, `--source-type`, `--source-name`, `--resource`, `--write-disposition`, `--primary-key`, `--no-primary-key`, `--schedule`, `--target-name`, `--from-mart`, `--destination`, `--format`, `--endpoint-env`, `--bi-title`, `--bi-port`, `--api-title`, `--api-port`). Supports `--install / --no-install`.
- `dpf product capability remove PRODUCT [CAPABILITY_NAME]` — Remove a capability, prune orphaned `[MANAGED]` files (`--prune` by default), and preserve/report user-owned domain files.

---

### `dpf product mart`

Add or remove contracted transformation marts on an existing product.

- `dpf product mart add PRODUCT MART_NAME [--unique-key COL]... [--not-null COL]...` — Add a contracted mart (defaults to `id` for both keys when omitted).
- `dpf product mart remove PRODUCT MART_NAME` — Remove a mart (blocked atomically if referenced by `export`, downstream `consumes`, or required by `requireMartContracts`).

---

### `dpf product consume`

Add or remove upstream `<domain>/<name>.<mart>` dependencies on a product.

- `dpf product consume add PRODUCT [REF]` — Add a `consumes` reference (discovers available upstream marts interactively when `REF` is omitted).
- `dpf product consume remove PRODUCT [REF]` — Remove a `consumes` reference (blocked if `bi` or `api` depends on it with no local marts).

---

### `dpf product source`

Manage ingestion sources and resource tables on a product.

- `dpf product source add PRODUCT SOURCE_NAME [--type custom|verified] [--resource RES]... [--write-disposition merge|append|replace] [--primary-key KEY | --no-primary-key]` — Add an ingestion source (auto-promotes single `source` to `sources`).
- `dpf product source remove PRODUCT SOURCE_NAME` — Remove a source from a multi-source product.
- `dpf product source add-resource PRODUCT RESOURCE_NAME [--source SOURCE_NAME]` — Add a resource table to an ingestion source.
- `dpf product source remove-resource PRODUCT RESOURCE_NAME [--source SOURCE_NAME]` — Remove a resource table from an ingestion source.

---

### `dpf product export-target`

Manage export targets and reverse-ETL sinks on a product.

- `dpf product export-target add PRODUCT TARGET_NAME --from-mart MART [--destination ...] [--format ...] [--endpoint-env ENV]` — Add an export target.
- `dpf product export-target remove PRODUCT TARGET_NAME` — Remove an export target.

---

### `dpf product eject PRODUCT`

Disconnect `<domain>/<name>` (or specific managed files via `--file`) from `dpf sync` and `dpf check`. Without `--file`, strips `# DO NOT EDIT - Managed by dpf ...` / `-- DO NOT EDIT ...` headers under `products/<domain>/<name>/` and its per-product GitHub workflow, sets `managed: false` in `data-product.yaml`, and re-syncs the workspace. Supports `-o/--output` and `--json`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--file TEXT` | `()` | Opt out specific `[MANAGED]` file(s) relative to the product directory, adding them to `unmanagedFiles` and stripping their managed headers (repeatable). |

---

### `dpf product remove [PRODUCT]`

Remove a data product from the monorepo after verifying no downstream products consume its marts. By default, unlinks `data-product.yaml` and prunes `[MANAGED]` files and workflows while preserving user-authored domain files.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--delete-files` | `False` | Delete the entire product directory including user-owned domain code. |
| `-y / --yes` | `False` | Skip interactive confirmation prompt. |
| `--dry-run` | `False` | Preview removal and sync/prune plan without deleting files. |
| `--diff` | `False` | Show unified diffs for manifest and synced files. |
| `--sync / --no-sync` | `--sync` | Re-sync workspace files after removal. |
| `--prune / --no-prune` | `--prune` | Prune orphaned `[MANAGED]` files and per-product workflows. |
| `--interactive / --non-interactive` | auto | Force or disable interactive confirmation and product picker. |

---

## Local Dev

### `dpf dev PRODUCT`

Run the local DuckDB development pipeline (`ingest` -> `capture-schema` -> `transform` -> `export`) for `<domain>/<name>`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--ingest / --no-ingest` | `--ingest` | Run or skip the `ingest/pipeline.py` step. |
| `--export / --no-export` | `--export` | Run or skip the `export/pipeline.py` step. |
| `--capture-schema / --no-capture-schema` | `--capture-schema` | Snapshot DuckDB raw tables into `schemas/raw.yaml` and re-sync external models. |
| `--capture-schema-only` | `False` | Only capture DuckDB `raw_<domain>_<name>` schemas into `schemas/raw.yaml` and re-sync. |
| `--test-only` | `False` | Run transformation unit tests only. |
| `--with-upstream` | `False` | Run upstream `consumes` products in topological order first. |
| `--verbose` | `False` | Stream raw subprocess output directly. |
| `--install / --no-install` | `--install` | Automatically run `uv sync` if `.venv` or required product packages are missing. |

---

## Inspect & Diagnose

### `dpf status [PRODUCT]`

Display workspace fleet status or detailed metadata and local state for a single `<domain>/<name>` product. Supports `--path`, `-o/--output`, and `--json`.

- Without `PRODUCT`: shows workspace summary header (`platform`, `prodEngine`, `dpf` version, orphan count) and per-product fleet table (`Product`, `Owner`, `Capabilities`, `Mode`, `Drift`, `Policy`). Pass `--platform` / `--verbose` to include full `platform.yaml` defaults, providers, policies, and registered plugin summary.
- With `PRODUCT`: shows detailed configuration, IR contracts/marts, dependencies, local DuckDB/raw-schema state, file counts, and health.

---

### `dpf doctor [PRODUCT]`

Verify local toolchain (`python >= 3.12`, `uv`, `git`, `.venv`, required workspace packages), workspace health, and optional single-product runtime state (`local_data/warehouse.duckdb`, `schemas/raw.yaml`, transform binary, `.dlt/secrets.toml`). Supports `--path`, `-o/--output`, and `--json`.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--path PATH` | `.` | Monorepo root directory. |
| `--scope` | `all` | Limit checks to `all`, `toolchain`, `workspace`, or `product` (requires `PRODUCT`). |
| `--full / --verbose` | `False` | Include bug-report environment, git branch/commit/dirty state, and redacted `DPF_*` env vars. |

---

## Catalog & Lineage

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

## CLI Maintenance

### `dpf plugins`

List all active Pass 1 (`dpf.providers.*`), Pass 2 (`dpf.workspace.providers`), and `dpf.policies` plugins and their origin (`builtin` vs `entry_point:<dist>`). Supports `-o/--output` and `--json`.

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
