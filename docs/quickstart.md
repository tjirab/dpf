# Quickstart

This walkthrough takes you from installing `dpf` to initializing a platform monorepo, running the local DuckDB development loop, checking governance compliance, and optionally ejecting a product.

---

## 1. Install `dpf`

Install the CLI globally via `uv tool`:

```bash
uv tool install git+https://github.com/tjirab/dpf.git
```

Verify the installation and toolchain prerequisites (`python >= 3.12`, `uv`, `git`):

```bash
dpf --version
dpf doctor
```

To upgrade an existing installation later, run `dpf upgrade` (latest release) or `dpf upgrade --edge` (latest `main`).

---

## 2. Initialize a Platform Monorepo

Create an empty directory and run `dpf init`:

```bash
mkdir acme-data-platform && cd acme-data-platform
dpf init acme-platform \
  --prod-engine snowflake \
  --transform-engine both \
  --non-interactive
```

This creates `platform.yaml` and runs an initial `dpf sync`, synthesizing:

- `pyproject.toml` (root dev/tooling dependencies)
- `.gitignore` (ignoring `.venv`, `local_data`, `.sqlmesh`, `.dlt` secrets/state)
- `.github/workflows/dpf-check.yml` (PR governance and affected-product CI matrix)

---

## 3. Add a Data Product

Create a `billing/invoices` data product with ingestion, transformation, and export:

```bash
dpf product add billing/invoices \
  --owner "@acme/billing-data" \
  --tag billing \
  --tag tier-1 \
  --non-interactive
```

`dpf product add` writes `products/billing/invoices/data-product.yaml` and immediately synthesizes all product-level `[MANAGED]` and `[SCAFFOLD]` files (including an isolated `products/billing/invoices/pyproject.toml`) plus workspace-level CI updates.

---

## 4. Run the Local DuckDB Loop

Install product dependencies (automatically via `dpf dev`, or explicitly with `uv sync --project products/billing/invoices`) and run the full local pipeline (`ingest` -> `capture-schema` -> `transform` -> `export`):

```bash
dpf dev billing/invoices
```

During `dpf dev billing/invoices`, `dpf`:

1. Executes `ingest/pipeline.py` with `DPF_ENV=local`, loading data into `products/billing/invoices/local_data/warehouse.duckdb`.
2. Introspects `raw_billing_invoices` tables from DuckDB, writes `schemas/raw.yaml`, and re-runs `dpf sync` so `external_models.yaml` (or `sources.yml`) reflects real ingested columns.
3. Runs transformation unit tests and builds staging and mart models with contract audits.
4. Executes `export/pipeline.py` to publish contracted marts to `local_data/`.

---

## 5. Inspect Governance, Lineage & Catalog

Check policies, mart contracts, and SHA-256 managed-file checksums:

```bash
dpf check
dpf status
```

If you enable `policies.generateCatalog: true` in `platform.yaml` and run `dpf sync`, you can inspect cross-product lineage in the terminal or browser:

```bash
dpf lineage
dpf explore --open
```

---

## 6. Opt Out Anytime (`dpf product eject`)

If a product ever needs custom structure outside `dpf` management, eject it cleanly:

```bash
dpf product eject billing/invoices
```

`dpf product eject` strips `# DO NOT EDIT - Managed by dpf ...` headers under `products/billing/invoices/` and its per-product workflow, sets `managed: false` in `data-product.yaml`, and re-syncs the workspace while keeping the product's `uv` workspace membership and `CODEOWNERS` entry intact.
