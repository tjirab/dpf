<p align="center">
  <img src="assets/dpf-light.svg#only-light" alt="dpf logo" width="160">
  <img src="assets/dpf.svg#only-dark" alt="dpf logo" width="160">
</p>

# Data Product Factory (`dpf`)

**Compile declarative `platform.yaml` guardrails and `data-product.yaml` specs into native, ejectable configurations for `dlt`, `SQLMesh`, `dbt-core`, `DuckDB`, `Streamlit`, `FastAPI`, `uv`, and GitHub Actions inside a single monorepo.**

[![Documentation Status](https://readthedocs.org/projects/dpf/badge/?version=latest)](https://dpf.readthedocs.io/en/latest/?badge=latest)
[![Python versions](https://img.shields.io/badge/python-3.12%2B-4a314d)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/github-tjirab%2Fdpf-a8ba9a)](https://github.com/tjirab/dpf)

Instead of wrapping data tools in a leaky runtime abstraction, `dpf` uses a **Projen-style synthesis model**. Platform engineering owns `platform.yaml` (approved providers, production engine, governance policies, and CI enforcement), while domain teams own `data-product.yaml` and their Python/SQL logic.

---

## Why Synthesize Instead of Wrap?

- **Zero runtime lock-in:** Synthesized pipelines execute directly with standard `dlt`, `sqlmesh`, `dbt`, `streamlit`, and `uvicorn` CLIs. Any product can opt out permanently via `dpf product eject <domain>/<name>`.
- **Two-persona separation:** Platform teams govern defaults, allow-lists, and CI in `platform.yaml`; domain teams focus on extractors, models, mart contracts, and consumption apps.
- **Compile-time IR contracts:** A two-pass Intermediate Representation (`ProductIR` -> `WorkspaceIR`) wires ingestion, transformation, export, BI, API, Dagster, and catalog metadata without coupling providers to each other's file formats.
- **Day-2+ lifecycle:** SHA-256 managed-file drift detection (`dpf check`), fleet-wide upgrades (`dpf sync`), DuckDB schema capture (`dpf dev`), and transitive PR blast-radius detection (`dpf affected`).

---

## Quickstart

=== "SQLMesh (Default)"

    ```bash
    # Install the dpf CLI from GitHub
    uv tool install git+https://github.com/tjirab/dpf.git

    # 1. Initialize a platform monorepo
    mkdir my-data-platform && cd my-data-platform
    dpf init acme-platform --prod-engine snowflake --transform-engine sqlmesh

    # 2. Add a data product (ingest + transform + export)
    dpf product add billing/invoices --owner team-billing@acme.com

    # 3. Install shared workspace deps & run the local DuckDB dev loop
    uv sync
    dpf dev billing/invoices

    # 4. Verify policies, contracts, and managed-file checksums
    dpf check
    ```

=== "dbt-core"

    ```bash
    # Install the dpf CLI from GitHub
    uv tool install git+https://github.com/tjirab/dpf.git

    # 1. Initialize a platform monorepo allowing dbt
    mkdir my-data-platform && cd my-data-platform
    dpf init acme-platform --prod-engine snowflake --transform-engine dbt

    # 2. Add a data product using dbt-core
    dpf product add billing/invoices --owner team-billing@acme.com --transform-engine dbt

    # 3. Install shared workspace deps & run the local DuckDB dev loop
    uv sync
    dpf dev billing/invoices

    # 4. Verify policies, contracts, and managed-file checksums
    dpf check
    ```

!!! tip "Interactive Onboarding"
    Running `dpf init` or `dpf product add` in an interactive terminal opens arrow-key menus for choosing your `prodEngine`, transformation engine (`sqlmesh`, `dbt`, or both), governance policies, and product capabilities. Pass `--non-interactive` in scripts and CI.

---

## Documentation Map

- [Product Vision & Roadmap](product.md) — Target audience, core pillars, explicit non-goals, capabilities matrix, and sequenced roadmap to `v1.0`.
- [Quickstart](quickstart.md) — End-to-end walkthrough from installation to ejecting a standalone product.
- [Workflows & Ownership](workflows.md) — `[MANAGED]` vs `[SCAFFOLD]` ownership matrix, capability glue flow, and Platform vs Domain workflows.
- [Capabilities & Providers](providers/ingestion.md) — Detailed reference for `dlt` ingestion/export, `SQLMesh`, `dbt-core`, `Streamlit`, `FastAPI`, and Pass 2 workspace providers.
- [CLI Reference](cli.md) — All streamlined `dpf` commands, `dpf product` subcommands, output modes (`table`, `json`, `txt`), and exit codes.
- [Manifest Configuration](configuration.md) — Complete field reference for `platform.yaml` and `data-product.yaml`.
- [Architecture](architecture.md) — Two-pass compiler architecture, module map, drift detection, CI integration, and modularity direction.
- [Security Policy](https://github.com/tjirab/dpf/blob/main/SECURITY.md) — Threat model, security baseline, mandatory invariants, and hardening backlog.
- [API Reference](api/models.md) — Auto-generated reference for `dpf.models`, `dpf.ir`, `dpf.engine`, `dpf.plugins`, `dpf.policy`, and `dpf.synthesizer`.
