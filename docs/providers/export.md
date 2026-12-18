# Export (`dlt` & rETL Sinks)

The built-in export provider (`dpf.providers.dlt.DltExportProvider`, `name = "dlt"`) publishes contracted transformation marts to file, warehouse, or reverse-ETL webhook/custom targets.

---

## Manifest Configuration

```yaml
capabilities:
  export:
    provider: dlt
    targets:
      - name: invoices_parquet
        fromMart: mart_invoices
        destination: filesystem
        format: parquet
      - name: crm_sync
        fromMart: mart_invoices
        destination: webhook
        format: jsonl
        endpointEnv: CRM_WEBHOOK_URL
```

### Target Fields

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `name` | `str` | — | Target identifier. |
| `fromMart` | `str` | — | Mart name to query (`<domain>_<name>.<fromMart>`). Validated against `capabilities.transformation.marts` when transformation is present. |
| `destination` | `"filesystem" \| "duckdb" \| "postgres" \| "s3" \| "gcs" \| "webhook" \| "custom"` | `"filesystem"` | Export destination. May be restricted by `platform.policies.allowedExportDestinations`. |
| `format` | `"parquet" \| "jsonl" \| "table"` | `"parquet"` | Serialization format. |
| `endpointEnv` | `str \| null` | `null` | Environment variable holding the target endpoint for `webhook`/`custom` sinks (defaults to `DPF_EXPORT_WEBHOOK_URL`). |

---

## Synthesized Files

| Path | Ownership | Condition | Purpose |
| :--- | :--- | :--- | :--- |
| `.dlt/config.toml` | `[MANAGED]` | When not already emitted by ingestion | Non-secret `dlt` configuration. |
| `.dlt/secrets.toml.example` | `[MANAGED]` | When not already emitted by ingestion | Example credentials template for `prodEngine` and export targets. |
| `export/pipeline.py` | `[MANAGED]` | Always | Reads `<domain>_<name>.<fromMart>` from DuckDB (`DPF_ENV=local`) or `prodEngine` and exports via `dlt`. |
| `export/sink.py` | `[SCAFFOLD]` | When any target uses `destination: webhook` or `custom` | `@dlt.destination` reverse-ETL sink stub for custom HTTP/API delivery. |

### Production Reads, Streaming & Secret Hooks

- When `DPF_ENV != "local"`, `export/pipeline.py` hydrates credentials via `secretProvider` (`env`, `aws_secrets_manager`, `gcp_secret_manager`, `vault`, or custom `DPF_SECRET_HOOK`) and reads marts from `platform.defaults.prodEngine` (`snowflake`, `bigquery`, `postgres`, `motherduck`, or `databricks`), supporting key-pair/OIDC auth and falling back to `[destination.<prodEngine>.credentials]` in `.dlt/secrets.toml` / `dlt.secrets`.
- Mart readers stream rows in batches (`fetchmany` / BigQuery `page_size`) controlled by `DPF_EXPORT_BATCH_SIZE` (default `10000`) instead of buffering entire tables via `.fetchall()`.
- `DltExportProvider` registers `[project.optional-dependencies].prod` extras for `prodEngine` (`dlt[snowflake]`, `dlt[bigquery]`, `dlt[postgres]`, `dlt[databricks]`), export target destinations (`dlt[s3]`, `dlt[gs]`, `dlt[postgres]`), and `secretProvider` clients (`boto3`, `google-cloud-secret-manager`, `hvac`).
- At runtime, set `DPF_EXPORT_DESTINATION` when `DPF_ENV != "local"` to override the target destination dynamically without modifying managed files (`s3` and `gcs` targets default to `dlt`'s `filesystem` destination).
