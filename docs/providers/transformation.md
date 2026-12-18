# Transformation (`SQLMesh` & `dbt-core`)

`dpf` ships two built-in Pass 1 transformation providers:

- **`sqlmesh`**: `dpf.providers.sqlmesh.SqlmeshTransformationProvider` (default)
- **`dbt`**: `dpf.providers.dbt.DbtTransformationProvider`

Both consume `product_ir.exposed_datasets` (from ingestion) and `product_ir.consumed_marts` (from upstream `consumes` declarations), convert each mart's `MartContract` into engine-native tests/audits, and emit `ExposedMart` entries onto `ProductIR`.

---

## Manifest Configuration

```yaml
capabilities:
  transformation:
    provider: sqlmesh # or dbt
    dialect: duckdb
    marts:
      - name: mart_invoices
        contract:
          uniqueKey: [invoice_id]
          notNull: [invoice_id, customer_id]
```

When `policies.requireMartContracts: true` (the default), at least one mart must be declared and every mart contract must specify `uniqueKey` or `notNull`.

---

## SQLMesh vs `dbt-core` Synthesis

=== "SQLMesh (`provider: sqlmesh`)"

    | Path | Ownership | Purpose |
    | :--- | :--- | :--- |
    | `transform/config.yaml` | `[MANAGED]` | Local DuckDB gateway (with read-only `catalogs:` attachments for consumed upstreams) plus conditional `prod` gateway (`DPF_ENV=prod`, supporting `snowflake`, `bigquery`, `postgres`, `motherduck`, and `databricks` with `prodAuth`, `state_connection`, and optional `state_schema`). |
    | `transform/external_models.yaml` | `[MANAGED]` | External table schemas wired from `exposed_datasets` (`schemas/raw.yaml`) and `consumed_marts`. |
    | `transform/models/staging/stg_<resource>.sql` | `[SCAFFOLD]` | Per-resource staging model selecting from `raw_<domain>_<name>.<resource>`. |
    | `transform/models/marts/<mart>.sql` | `[SCAFFOLD]` | Starter mart model with SQLMesh contract audits. |
    | `transform/tests/test_<mart>.yaml` | `[SCAFFOLD]` | Starter SQLMesh YAML unit test. |

    **Contract Audit Mapping:**

    - Single `uniqueKey`: `unique_values(columns := (<col>))`
    - Composite `uniqueKey`: `unique_combination_of_columns(columns := (<col1>, <col2>))`
    - `notNull`: `not_null(columns := (<cols>))`

=== "dbt-core (`provider: dbt`)"

    | Path | Ownership | Purpose |
    | :--- | :--- | :--- |
    | `transform/dbt_project.yml` | `[MANAGED]` | dbt project config (`profile: <domain>_<name>`). |
    | `transform/profiles.yml` | `[MANAGED]` | Local DuckDB target (with read-only `attach:` for consumed upstreams) plus conditional `prod` target (`DPF_ENV=prod`, supporting `prodAuth` key-pair/OIDC/password and `databricks`). |
    | `transform/models/sources.yml` | `[MANAGED]` | dbt `source()` definitions wired from `exposed_datasets` and `consumed_marts`. |
    | `transform/models/marts/schema.yml` | `[MANAGED]` | Column-level `unique` (single key) and `not_null` dbt schema tests. |
    | `transform/tests/assert_<mart>_unique_key.sql` | `[MANAGED]` | Composite `uniqueKey` singular dbt test (emitted when `len(uniqueKey) > 1`). |
    | `transform/models/staging/stg_<resource>.sql` | `[SCAFFOLD]` | Per-resource staging model selecting via `{{ source(...) }}`. |
    | `transform/models/marts/<mart>.sql` | `[SCAFFOLD]` | Starter mart model. |
    | `transform/models/marts/unit_tests.yml` | `[SCAFFOLD]` | Starter dbt unit tests. |

---

## Local Cross-Product `ATTACH`

When a product declares `consumes: ["<upstream_domain>/<upstream_name>.<mart>"]`, both `SqlmeshTransformationProvider` and `DbtTransformationProvider` wire read-only local DuckDB attachments (`collect_local_duckdb_attachments`) pointing to the upstream product's `local_data/warehouse.duckdb` (overridable via `DPF_UPSTREAM_<SCHEMA>_DUCKDB`). Run `dpf dev <domain>/<name> --with-upstream` to build upstream marts automatically before transforming downstream models.

---

## Production SQLMesh `state_connection` & Dialect Transpilation

When `DPF_ENV=prod` is active, `transform/config.yaml` renders both `gateways.prod.connection` and `gateways.prod.state_connection` (leaving `DPF_ENV=local` DuckDB execution untouched):

1. **`DPF_SQLMESH_STATE_URL`**: When set (unless `defaults.sqlmeshStateBackend: engine`), parses `postgresql://` / `postgres://`, `duckdb://`, or `md:` / `motherduck://` DSNs directly into `state_connection` (including `sslmode` query parameters).
2. **`DPF_SQLMESH_STATE_HOST`**: When `DPF_SQLMESH_STATE_URL` is unset and `DPF_SQLMESH_STATE_HOST` is set, configures a Postgres `state_connection` using `DPF_SQLMESH_STATE_HOST`, `DPF_SQLMESH_STATE_PORT` (default `5432`), `DPF_SQLMESH_STATE_USER`, `DPF_SQLMESH_STATE_PASSWORD`, `DPF_SQLMESH_STATE_DATABASE` (default `sqlmesh_state`), and optional `DPF_SQLMESH_STATE_SSLMODE`.
3. **Engine fallback**: When neither state env var is set, `sqlmeshStateBackend: auto` uses Postgres (`DPF_PG_*` defaults) when `prodEngine` is `databricks` (because Spark/Databricks is unsupported by SQLMesh as a state store) and otherwise reuses the configured `prodEngine` connection. Setting `sqlmeshStateBackend: postgres` always uses the Postgres fallback and includes `sqlmesh[postgres]>=0.140.0` in `prod` extras.
4. **Custom `state_schema`**: Configure `defaults.sqlmeshStateSchema` in `platform.yaml` or override at runtime with `DPF_SQLMESH_STATE_SCHEMA`.

Synthesized SQLMesh models set `model_defaults.dialect: <dialect>` (default `duckdb`) in `transform/config.yaml` so SQLMesh transpiles queries via SQLGlot when executing against differing `prodEngine` targets (`snowflake`, `bigquery`, `postgres`, `databricks`).
