# BI & Consumption (`Streamlit`)

The built-in BI provider (`dpf.providers.bi.StreamlitBiProvider`, `name = "streamlit"`) is an **optional starter template** that wires local and consumed marts into a ready-to-run Streamlit dashboard.

!!! tip "Enterprise BI Tools (Looker, Hex, Power BI, Tableau)"
    Teams consuming marts from external BI platforms can omit `capabilities.bi` and enable [`policies.generateContracts: true`](workspace.md#contractexporterworkspaceprovider-contracts) in `platform.yaml` to export BI-neutral YAML contracts, JSON Schemas, and OpenAPI specifications without generating Streamlit boilerplate.

---

## Manifest Configuration

```yaml
capabilities:
  bi:
    provider: streamlit
    title: Billing Invoices Dashboard
    port: 8501
```

### Options

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `provider` | `str` | `"streamlit"` | Provider name; must appear in `platform.providers.bi.allowed`. |
| `title` | `str \| null` | `null` | Dashboard title (defaults to `"<domain>/<name> Dashboard"`). |
| `port` | `int` (`1..65535`) | `8501` | Default Streamlit server port. |

!!! note "Mart Requirement"
    `validate_workspace()` requires every product declaring `capabilities.bi` to also declare at least one entry in `consumes` or local `capabilities.transformation.marts`.

---

## Synthesized Files

| Path | Ownership | Purpose |
| :--- | :--- | :--- |
| `bi/dpf_marts.py` | `[MANAGED]` | Exports `MARTS` metadata dictionary (schema, name, columns, keys, container-safe DuckDB paths) and `load_mart(mart_id)` query helper with `prodAuth` & `secretProvider` hooks. |
| `bi/app.py` | `[SCAFFOLD]` | Starter Streamlit app importing `MARTS` and `load_mart` from `bi/dpf_marts.py`. |

Run the dashboard locally using standard `streamlit`:

```bash
uv run streamlit run products/<domain>/<name>/bi/app.py
```
