# Ingestion (`dlt`)

The built-in ingestion provider (`dpf.providers.dlt.DltIngestionProvider`, `name = "dlt"`) compiles `capabilities.ingestion` into `dlt` configuration, credentials templates, a local/prod pipeline runner, and per-resource extractor scaffolds.

---

## Manifest Configuration

You can configure either a single `source` or multiple `sources` (for multi-source ingestion into the same raw schema `raw_<domain>_<name>`). Specifying both `source` and `sources` is rejected, and resource names must be unique across all sources in a product.

```yaml
capabilities:
  ingestion:
    provider: dlt
    schedule: "0 * * * *"
    sources:
      - type: custom
        name: stripe_custom
        resources: [invoices, customers]
        writeDisposition: merge
        primaryKey: id
      - type: verified
        name: hubspot
        resources: [contacts]
        writeDisposition: append
```

### Options

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `provider` | `str` | `"dlt"` | Provider name; must appear in `platform.providers.ingestion.allowed`. |
| `source` | `IngestionSource` | `null` | Single ingestion source (mutually exclusive with `sources`). |
| `sources` | `list[IngestionSource]` | `[]` | Multiple ingestion sources (mutually exclusive with `source`). |
| `schedule` | `str \| null` | `null` | Cron expression used by `GitHubActionsWorkspaceProvider` and `DagsterWorkspaceProvider`. |

Each `IngestionSource` supports:

- `type`: `"custom"` or `"verified"`
- `name`: Source identifier (non-empty string)
- `resources`: Non-empty list of resource/table names
- `writeDisposition`: `"merge"`, `"append"`, or `"replace"` (default `"merge"`)
- `primaryKey`: `str`, `list[str]`, or `null` (default `"id"`)

---

## Synthesized Files

| Path | Ownership | Condition | Purpose |
| :--- | :--- | :--- | :--- |
| `.dlt/config.toml` | `[MANAGED]` | Always | Non-secret `dlt` configuration. |
| `.dlt/secrets.toml.example` | `[MANAGED]` | Always | Example credentials template tailored to `platform.defaults.prodEngine`, `prodAuth`, and `secretProvider`. |
| `ingest/pipeline.py` | `[MANAGED]` | Always | Pipeline entrypoint switching `local_data/warehouse.duckdb` (`DPF_ENV=local`) vs `prodEngine` (`DPF_ENV=prod`) with secret-provider hook hydration. |
| `ingest/registry.py` | `[MANAGED]` | When any source has `type: custom` | Auto-imports and registers all `ingest/resources/<resource>.py` modules. |
| `ingest/resources/__init__.py` | `[MANAGED]` | When any source has `type: custom` | Package marker for custom resource modules. |
| `ingest/resources/<resource>.py` | `[SCAFFOLD]` | Per custom resource | `@dlt.resource` extractor stub with `write_disposition` and `primary_key`. |
| `ingest/source.py` | `[SCAFFOLD]` | When any source has `type: custom` | Re-exports `build_resources()` from `ingest.registry`. |

---

## Schema Capture Loop

`DltIngestionProvider` registers an `ExposedDataset` on `ProductIR` per configured source with `schema_name = "raw_<domain>_<name>"` and `table_columns = product_ir.raw_schemas`.

When you run `dpf dev <domain>/<name>` (or `dpf dev <domain>/<name> --capture-schema-only`), `dpf` inspects DuckDB `information_schema.columns` in `raw_<domain>_<name>` (ignoring internal `_dlt%` tables), normalizes SQL types, writes `schemas/raw.yaml`, and runs `dpf sync` so downstream `SQLMesh` or `dbt-core` models receive real column schemas.
