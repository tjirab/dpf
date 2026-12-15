# Cross-Product Lineage & Catalog

Data products can depend on marts published by upstream products inside the same monorepo without duplicating ingestion or raw pipelines.

---

## 1. Declaring `consumes`

In the downstream product's `data-product.yaml`, reference any upstream mart using `<domain>/<name>.<mart>`:

```yaml
apiVersion: dpf.dev/v1alpha1
kind: DataProduct
metadata:
  name: retention_metrics
  domain: growth
  owner: "@acme/growth-data"
  tags: [growth]
consumes:
  - billing/invoices.mart_invoices
capabilities:
  transformation:
    provider: sqlmesh
    dialect: duckdb
    marts:
      - name: mart_retention
        contract:
          uniqueKey: [customer_id]
          notNull: [customer_id]
```

During `dpf check` and `dpf sync`:

- `validate_workspace()` verifies the upstream product and mart exist and checks for self-references or cycles.
- When `policies.maxConsumesDepth` is set, products in cycles are skipped for depth violations, and downstream products are measured along edges outside multi-node cycles.
- `resolve_workspace()` topologically sorts products (`_order_products_by_consumes`) so upstream `ProductIR.exposed_marts` populate before downstream `ProductIR.consumed_marts`.
- Both `SqlmeshTransformationProvider` and `DbtTransformationProvider` wire read-only local DuckDB `ATTACH` configs pointing to upstream `local_data/warehouse.duckdb` databases.
- `dpf dev growth/retention_metrics --with-upstream` builds upstream products first in topological order.

---

## 2. Inspecting Lineage & Blast Radius

Use `dpf lineage` from the terminal:

```bash
# Workspace-wide lineage graph
dpf lineage

# Upstream dependencies + downstream blast radius for one product
dpf lineage billing/invoices
dpf lineage billing/invoices --json
```

---

## 3. Enabling Catalog & Orchestration Outputs

Enable `generateCatalog` and `generateDagster` in `platform.yaml`:

```yaml
policies:
  generateCatalog: true
  generateDagster: true
```

Run `dpf sync` to synthesize:

- `catalog/catalog.yaml`: Machine-readable inventory and lineage edges.
- `catalog/CATALOG.md`: Markdown summary with an embedded Mermaid lineage diagram.
- `catalog/index.html`: Self-contained interactive HTML & SVG explorer (also generated/served on demand via `dpf explore --open` or `dpf explore --serve`).
- `orchestration/dagster_definitions.py`: Dagster `@asset` graph and schedules wired with `deps` from `consumes`.
