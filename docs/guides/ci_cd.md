# CI/CD & Production Engines

`GitHubActionsWorkspaceProvider` synthesizes repo-wide and per-product workflows targeting both local DuckDB verification in PRs and `DPF_ENV=prod` warehouse execution.

---

## Synthesized Workflows

### `.github/workflows/dpf-check.yml`

Triggered on pull requests and pushes to `main`:

1. **`check` job**: Installs workspace dependencies via `uv sync --frozen`, runs `dpf check`, exports the impacted product matrix via `dpf affected --json` (including transitive downstream consumers), and runs `ruff` / `pytest` when `tests/` exists.
2. **`test-affected` job**: Fans out across the `dpf affected --json` matrix and executes `dpf dev "<product>"` against local DuckDB for each impacted product.

### `.github/workflows/product-<domain>-<name>.yml`

One workflow per managed product, scheduled with `capabilities.ingestion.schedule` (if configured), syncing that product's isolated environment via `uv sync --project <product_path>` and running its `ingest`, `transform`, and `export` steps via `uv run --project <product_path>`.

---

## Production Engines (`prodEngine`)

`platform.yaml` sets `defaults.prodEngine` to one of:

- `snowflake`
- `bigquery`
- `postgres`
- `motherduck`

Each product's `[MANAGED]` files switch automatically when `DPF_ENV=prod` is set:

- `ingest/pipeline.py` switches from local `duckdb` to the configured `dlt` production destination (documented in `.dlt/secrets.toml.example`).
- `transform/config.yaml` (SQLMesh) and `transform/profiles.yml` (dbt-core) activate the `prod` gateway/target when `DPF_ENV=prod`.
- `export/pipeline.py` reads from `prodEngine` and honors `DPF_EXPORT_DESTINATION` overrides.
- `bi/dpf_marts.py` and `api/dpf_marts.py` route `load_mart()` queries against the configured engine.
