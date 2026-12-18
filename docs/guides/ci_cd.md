# CI/CD & Production Engines

`GitHubActionsWorkspaceProvider` synthesizes repo-wide and per-product workflows targeting both local DuckDB verification in PRs and `DPF_ENV=prod` warehouse execution.

---

## Synthesized Workflows

### `.github/workflows/dpf-check.yml`

Triggered on pull requests and pushes to `main`:

1. **`check` job**: Installs workspace dependencies via `uv sync --frozen`, runs `dpf check`, exports the impacted product matrix via `dpf affected --json` (including transitive downstream consumers), and runs `ruff` / `pytest` when `tests/` exists.
2. **`test-affected` job**: Fans out across the `dpf affected --json` matrix and executes `dpf dev "<product>"` against local DuckDB for each impacted product.

### `.github/workflows/product-<domain>-<name>.yml`

One workflow per managed product, running in the configured GitHub Environment (`defaults.prodEnvironment`, default `prod`) with `DPF_ENV: prod` and `DPF_PROD_ENGINE: <prodEngine>`:

- **Zero `dpf` runtime dependency**: Installs only the product's isolated environment via `uv sync [--frozen] --project <product_path>` (plus `--extra prod` when `[project.optional-dependencies].prod` is defined) and invokes native commands with `uv run --no-sync --project <product_path>`.
- **Schema deploy vs. scheduled run (SQLMesh)**:
  - For scheduled products (`capabilities.ingestion.schedule` set), `push` to `main` (and `workflow_dispatch` with `mode=plan`) runs `sqlmesh ... test` + `sqlmesh ... plan --no-prompts --auto-apply`; `schedule` runs (and `workflow_dispatch` with `mode=run`, the default) execute `sqlmesh ... run`.
  - For unscheduled SQLMesh products, pushes and manual dispatches run `sqlmesh ... test` + `sqlmesh ... plan --no-prompts --auto-apply`.
  - For `dbt` products, all triggers run `dbt build`.
- **Concurrency protection**: Groups runs per product and ref (`product-<domain>/<name>-${{ github.ref }}`) with `cancel-in-progress: false` to prevent overlapping state updates.

---

## Production Engines (`prodEngine`)

`platform.yaml` sets `defaults.prodEngine` to one of:

- `snowflake`
- `bigquery`
- `postgres`
- `motherduck`
- `databricks`

Each product's `[MANAGED]` files switch automatically when `DPF_ENV=prod` is set:

- `ingest/pipeline.py` switches from local `duckdb` to the configured `dlt` production destination (documented in `.dlt/secrets.toml.example`).
- `transform/config.yaml` (SQLMesh) and `transform/profiles.yml` (dbt-core) activate the `prod` gateway/target when `DPF_ENV=prod`.
- `export/pipeline.py` reads from `prodEngine` and honors `DPF_EXPORT_DESTINATION` overrides.
- `bi/dpf_marts.py` and `api/dpf_marts.py` route `load_mart()` queries against the configured engine.

---

## GitHub Environment Variables & Secrets

Configure these `vars` and `secrets` in the target GitHub Environment (`defaults.prodEnvironment`, default `prod`):

| Engine / Feature | `vars.*` (non-secret config) | `secrets.*` (credentials) |
| :--- | :--- | :--- |
| **Snowflake** (`auto` / `password`) | `DPF_SNOWFLAKE_ACCOUNT`, `DPF_SNOWFLAKE_WAREHOUSE`, `DPF_SNOWFLAKE_DATABASE`, `DPF_SNOWFLAKE_ROLE` | `DPF_SNOWFLAKE_USER`, `DPF_SNOWFLAKE_PASSWORD` |
| **Snowflake** (`key_pair`) | Above + `DPF_SNOWFLAKE_PRIVATE_KEY_PATH` | `DPF_SNOWFLAKE_USER`, `DPF_SNOWFLAKE_PRIVATE_KEY`, `DPF_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE` |
| **Snowflake** (`oidc`) | Above + `DPF_SNOWFLAKE_AUTHENTICATOR` (default `oauth`) | `DPF_SNOWFLAKE_USER`, `DPF_SNOWFLAKE_TOKEN` |
| **BigQuery** | `DPF_BQ_PROJECT`, `DPF_BQ_METHOD` (default `oauth` or `service-account`), `DPF_BQ_LOCATION` (default `US`), `DPF_BQ_KEYFILE` (`key_pair`) | `DPF_BQ_CLIENT_EMAIL`, `DPF_BQ_PRIVATE_KEY` |
| **Postgres** | `DPF_PG_HOST`, `DPF_PG_PORT` (default `5432`), `DPF_PG_DATABASE`, `DPF_PG_SSLMODE` (`oidc`, default `require`) | `DPF_PG_USER`, `DPF_PG_PASSWORD` |
| **MotherDuck** | `DPF_MOTHERDUCK_DATABASE` (default `md:analytics`) | `DPF_MOTHERDUCK_TOKEN` (also exported as `MOTHERDUCK_TOKEN` for `dbt`) |
| **Databricks** | `DPF_DATABRICKS_HOST`, `DPF_DATABRICKS_HTTP_PATH`, `DPF_DATABRICKS_CATALOG` (default `main`), `DPF_DATABRICKS_AUTH_TYPE` (default `databricks-oauth` for SQLMesh/export, `oauth` for dbt steps) | `DPF_DATABRICKS_TOKEN` (`password` / `auto`), `DPF_DATABRICKS_CLIENT_ID`, `DPF_DATABRICKS_CLIENT_SECRET` (`auto` / `oidc`) |
| **SQLMesh state** | `DPF_SQLMESH_STATE_SCHEMA` (optional, or `DPF_SQLMESH_STATE_HOST` / `PORT` / `DATABASE`) | `DPF_SQLMESH_STATE_URL` (or `DPF_SQLMESH_STATE_USER` / `PASSWORD`) |
| **Secret provider** (`aws_secrets_manager` / `gcp_secret_manager` / `vault`) | `DPF_AWS_SECRET_ID`, `DPF_AWS_REGION`, `DPF_GCP_SECRET_NAME`, `VAULT_ADDR`, `DPF_VAULT_SECRET_PATH` | `VAULT_TOKEN` |
| **Export targets** (`filesystem` / `s3` / `gcs` / `postgres` / `webhook` / `custom`) | `DPF_EXPORT_BUCKET_URL`, `DPF_GCS_PROJECT_ID`, `DPF_PG_HOST` / `PORT` / `DATABASE` | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `DPF_GCS_CLIENT_EMAIL`, `DPF_GCS_PRIVATE_KEY`, `DPF_PG_USER` / `PASSWORD`, `<endpointEnv>` (default `DPF_EXPORT_WEBHOOK_URL`) |

---

## External Orchestrators & Custom CI Runners

Because every product directory is self-contained with its own `pyproject.toml` and native `dlt` / `sqlmesh` / `dbt` entrypoints, external orchestrators and custom runners execute the exact same commands as `product-<domain>-<name>.yml` with `DPF_ENV=prod` (without requiring `dpf` at runtime):

```bash
export DPF_ENV=prod
uv sync --frozen --project products/billing/invoices --extra prod
uv run --no-sync --project products/billing/invoices python products/billing/invoices/ingest/pipeline.py
uv run --no-sync --project products/billing/invoices sqlmesh -p products/billing/invoices/transform run
uv run --no-sync --project products/billing/invoices python products/billing/invoices/export/pipeline.py
```

- **Dagster**: Enable `policies.generateDagster: true` in `platform.yaml` to synthesize `orchestration/dagster_definitions.py` (`@asset` dependency graph from `consumes` and `ScheduleDefinition` entries from `capabilities.ingestion.schedule`). Run Dagster workers with `DPF_ENV=prod` and the environment variables above.
- **Workspace-wide `prod` group**: When a runner or shared tooling environment needs all managed products' production drivers together, the root `pyproject.toml` aggregates deduplicated `dlt` and `sqlmesh` / `dbt` prod extras into `[dependency-groups].prod` (`uv sync --group prod`).
- **Airflow / Kestra / Custom CI**: Invoke the `uv sync ... --extra prod` + `uv run --no-sync ...` commands above inside KubernetesPodOperator, BashOperator, or Kestra `io.kestra.plugin.scripts.shell.Commands` tasks, running `sqlmesh ... plan --no-prompts --auto-apply` during deployment steps and `sqlmesh ... run` (or `dbt build`) on scheduled DAG runs.
