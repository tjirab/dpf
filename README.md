<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/dpf.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/dpf-light.svg">
    <img src="assets/dpf-light.svg" alt="dpf logo" width="160">
  </picture>
</p>

# Data Product Factory (`dpf`)

[![Documentation Status](https://readthedocs.org/projects/dpf/badge/?version=latest)](https://dpf.readthedocs.io/en/latest/?badge=latest)

An open-source, **Projen-style Data Product Factory** for Data Platform Teams.

Instead of wrapping data tools in a leaky runtime abstraction, `dpf` compiles declarative `platform.yaml` guardrails and `data-product.yaml` specs into **native, ejectable configurations** for `dlt`, `SQLMesh`, `dbt-core`, `DuckDB`, `uv`, and GitHub Actions inside a single monorepo.

---

## Why Synthesize Instead of Wrap?

- **Zero runtime lock-in:** Your pipelines execute with standard `dlt`, `sqlmesh`, and `dbt` CLIs directly. Run `dpf eject <domain>/<name>` anytime to disconnect a product cleanly.
- **Two-persona split:** Platform teams own `platform.yaml` (approved providers, `prodEngine`, policies, CI). Domain devs own `data-product.yaml` and their SQL/Python models.
- **Day-2+ lifecycle:** SHA-256 drift detection (`dpf check`), fleet-wide policy/CI upgrades (`dpf sync`), DuckDB schema capture (`dpf dev`), and PR affected-product detection (`dpf affected`).

---

## 5-Minute Quickstart

```bash
# Install latest release from GitHub (or use `--edge` / `dpf upgrade` later)
uv tool install git+https://github.com/tjirab/dpf.git

# Upgrade an existing local installation to the latest GitHub release
dpf upgrade

# 1. Initialize a platform monorepo (interactive onboarding or flags)
mkdir my-data-platform && cd my-data-platform
dpf init acme-platform --prod-engine snowflake --transform-engine sqlmesh

# 2. Add a data product (ingest + transform + export)
dpf add billing/invoices --owner team-billing@acme.com

# 3. Install shared uv workspace deps & run the local DuckDB dev loop
uv sync
dpf dev billing/invoices

# 4. Verify policies, contracts, and managed-file checksums
dpf check
```

To test a local `dpf` checkout or feature branch against another repository, install it globally in editable mode with:

```bash
make install   # runs: uv tool install --force --editable .
```

Run `make uninstall` (or `dpf upgrade --force`) when you want to switch back to a released version.

---

## CLI Commands

| Command | Description |
| :--- | :--- |
| `dpf init [NAME]` | Bootstrap `platform.yaml`, `uv` workspace, `.gitignore`, and `.github/workflows/dpf-check.yml`. |
| `dpf add <domain>/<name>` | Create `data-product.yaml` (`--ingest`, `--transform`, `--export`, `--bi`, `--api`, `--consume`) and synthesize files. |
| `dpf update [<domain>/<name>]` | Interactively or via flags update metadata, capabilities, settings, and `consumes` (comment-preserving). |
| `dpf capability add\|remove <product> [cap]` | Add or remove a capability (`ingestion`, `transformation`, `export`, `bi`, `api`) and sync/prune files. |
| `dpf mart add\|remove <product> <mart>` | Add or remove contracted transformation marts. |
| `dpf consume add\|remove <product> [ref]` | Add or remove upstream `<domain>/<name>.<mart>` dependencies. |
| `dpf source add\|remove\|add-resource\|remove-resource` | Manage ingestion sources and resource tables. |
| `dpf export-target add\|remove <product> <target>` | Manage export destinations/sinks on a product. |
| `dpf remove [<domain>/<name>]` | Remove a product manifest and prune managed files (or `--delete-files` to wipe user code too). |
| `dpf sync [--dry-run] [--prune]` | Two-pass synthesis across `platform.yaml` and all managed `data-product.yaml` files; `--prune` removes orphaned managed files. |
| `dpf check [--strict]` | Validate schemas, platform policies, mart contracts, SHA-256 managed-file checksums, and warn on orphaned managed files. |
| `dpf status` | Show a per-product summary table of capabilities, managed/ejected mode, drift, and policy status. |
| `dpf info [<domain>/<name>]` | Display `dpf` runtime, platform config, or detailed single-product metadata and local state. |
| `dpf doctor` | Verify local Python, `uv`, `git`, and workspace `.venv` packages. |
| `dpf debug [<domain>/<name>]` | Run categorized environment, git, workspace, and product diagnostics (with secret redaction). |
| `dpf dev <domain>/<name> [--with-upstream]` | Run local DuckDB `ingest` -> schema capture -> `sqlmesh`/`dbt` -> `export` (optionally building upstream `consumes` first). |
| `dpf capture-schema <domain>/<name>` | Snapshot DuckDB raw tables into `schemas/raw.yaml` and re-sync `external_models.yaml`. |
| `dpf lineage [<domain>/<name>]` | Inspect workspace lineage or a single product's upstream/downstream blast radius in the terminal. |
| `dpf explore [--open] [--serve]` | Generate (and optionally open or serve) the self-contained interactive HTML catalog & lineage explorer. |
| `dpf affected [--json]` | Detect `<domain>/<name>` products impacted by git diff or `--changed-file`. |
| `dpf eject <domain>/<name>` | Strip managed headers and set `managed: false` so the product becomes standalone. |
| `dpf plugins` | List registered product and horizontal workspace provider plugins. |
| `dpf upgrade [--check] [--edge] [--version TAG]` | Install or upgrade the local `dpf` CLI to the latest GitHub release (or `--edge` for `main`). |

---

## Extending `dpf` via `entry_points`

`dpf` uses a **two-pass compilation pipeline** (`ProductIR` -> `WorkspaceIR`) extensible via Python `entry_points`:

- **Product providers** (Pass 1): `dpf.providers.ingestion`, `dpf.providers.transformation`, `dpf.providers.export`, `dpf.providers.bi`, `dpf.providers.api`
- **Horizontal workspace providers** (Pass 2): `dpf.workspace.providers` (includes `tff` for Transformation Fitness Functions)
- **Workspace policy & fitness rules**: `dpf.policies` (`capability_fitness`, `mesh_fitness`, plus custom rules)

```toml
# In an external plugin package's pyproject.toml
[project.entry-points."dpf.workspace.providers"]
datahub = "my_dpf_plugin:DataHubCatalogProvider"
```

---

## Documentation

- **[Read the Docs (dpf.readthedocs.io)](https://dpf.readthedocs.io/)** — Full documentation, provider guides, CLI reference, and API docs.
- [docs/workflows.md](docs/workflows.md) — Plain-language IR overview, `[MANAGED]` vs `[SCAFFOLD]` ownership matrix, end-to-end capability glue flow, and Platform / Domain Engineer workflows.
- [docs/architecture.md](docs/architecture.md) — Compiler architecture, manifest schemas, two-pass IR engine, drift detection, and CI integration.
