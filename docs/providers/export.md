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
| `export/pipeline.py` | `[MANAGED]` | Always | Reads `<domain>_<name>.<fromMart>` from DuckDB (`DPF_ENV=local`) or `prodEngine` and exports via `dlt`. |
| `export/sink.py` | `[SCAFFOLD]` | When any target uses `destination: webhook` or `custom` | `@dlt.destination` reverse-ETL sink stub for custom HTTP/API delivery. |

At runtime, set `DPF_EXPORT_DESTINATION` when `DPF_ENV != "local"` to override the target destination dynamically without modifying managed files.
