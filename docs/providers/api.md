# API Serving (`FastAPI`)

The built-in API serving provider (`dpf.providers.api.FastApiProvider`, `name = "fastapi"`) exposes local and consumed marts over a FastAPI HTTP service.

---

## Manifest Configuration

```yaml
capabilities:
  api:
    provider: fastapi
    title: Billing Invoices API
    port: 8000
```

### Options

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `provider` | `str` | `"fastapi"` | Provider name; must appear in `platform.providers.api.allowed`. |
| `title` | `str \| null` | `null` | FastAPI application title (defaults to `"<domain>/<name> API"`). |
| `port` | `int` (`1..65535`) | `8000` | Default Uvicorn server port. |

!!! note "Mart Requirement"
    `validate_workspace()` requires every product declaring `capabilities.api` to also declare at least one entry in `consumes` or local `capabilities.transformation.marts`.

---

## Synthesized Files

| Path | Ownership | Purpose |
| :--- | :--- | :--- |
| `api/dpf_marts.py` | `[MANAGED]` | Exports `MARTS` metadata registry and `load_mart(mart_id)` DuckDB / `prodEngine` query helper. |
| `api/main.py` | `[SCAFFOLD]` | Starter FastAPI application exposing `/health`, `/marts`, and `/marts/{mart_id}`. |

Run the API locally with standard `uvicorn`:

```bash
uv run uvicorn --app-dir products/<domain>/<name> api.main:app --reload
```
