# Product Vision & Roadmap

> **`dpf` is an open-source, Projen-style compile-time Data Product Factory for lean data platform teams (2–20 engineers) wanting a zero-lock-in monorepo.**

Instead of wrapping data tools in a leaky runtime abstraction, `dpf` compiles declarative `platform.yaml` guardrails and `data-product.yaml` specs into native, ejectable configurations for `dlt`, `SQLMesh`, `dbt-core`, `DuckDB`, `Streamlit`, `FastAPI`, `uv`, and GitHub Actions.

---

## Five Core Pillars

1. **Compile, Don't Wrap (Zero Runtime Lock-In)**
   Synthesized data products execute directly with standard `python`, `dlt`, `sqlmesh`, `dbt`, `streamlit`, and `uvicorn` CLIs. Any product can opt out permanently via `dpf product eject <domain>/<name>` — or opt out individual files via `unmanagedFiles`.
2. **Two-Persona Contract Split**
   Platform engineering owns `platform.yaml` (approved providers, target `prodEngine`, auth and secret providers, governance policies, enforcement tiers, waivers, and CI). Domain engineers own `data-product.yaml` and their native Python/SQL models, dashboards, APIs, and tests.
3. **Day-2+ Fleet Governance & Lifecycle**
   SHA-256 managed-file drift detection, orphan pruning, tiered policy enforcement (`warn` / `ratchet` / `error`) with time-boxed waivers, cross-product `consumes` lineage, affected-product CI, isolated per-product `uv` environments, and brownfield `dpf product adopt` keep monorepos maintainable as product count grows.
4. **Lean Core, Extensible Ecosystem**
   Built-in providers are frozen at today's curated set. Additional warehouses, orchestrators, catalogs, BI tools, and CI platforms belong in external Python `entry_points` plugins (`dpf.providers.*`, `dpf.workspace.providers`, `dpf.policies`) with deterministic override precedence over built-ins.
5. **Agent-Ready by Design**
   Deterministic JSON object envelopes (`{"ok": bool, ...}`), zero-prompt non-interactive flags (`-o json`, `--non-interactive`), strict Pydantic schemas, and machine-verifiable `dpf check` gates make `dpf` first-class for AI coding agents authoring and validating data products — while remaining completely standalone with no hard coupling to any specific AI tool.

---

## Target Users & Operating Model

`dpf` is built for **lean data platform teams (2–20 engineers)** managing a shared data-product monorepo without dedicating a full team to building and maintaining custom internal tooling.

| Persona | Owns | Primary `dpf` Surfaces |
| :--- | :--- | :--- |
| **Platform Engineer** | `platform.yaml`, provider allow-lists, `prodEngine` & secret-provider defaults, policies/waivers, CI templates | `dpf init`, `dpf sync`, `dpf check`, `dpf status --platform`, `dpf plugins` |
| **Domain Engineer** | `products/<domain>/<name>/data-product.yaml`, custom extractors, staging/mart SQL, BI/API code, unit tests | `dpf product *`, `dpf dev`, `dpf lineage`, `dpf explore`, `dpf doctor` |
| **AI Coding Agent** | Automated scaffolding, manifest updates, and validation loops inside isolated branches/worktrees | `-o json` / `--non-interactive` commands, strict `data-product.yaml` schema, deterministic `dpf check` exit codes |

---

## Explicit Non-Goals

`dpf` intentionally will **not**:

- **Become a runtime orchestrator, scheduler, or execution engine.** `dpf` is compile-time only (with `dpf dev` strictly as a local developer convenience loop). Production scheduling and execution belong in GitHub Actions, Dagster, or external orchestrators.
- **Build a hosted SaaS control plane, web auth/RBAC server, or multi-tenant web app.** `dpf explore` remains a deterministic static HTML catalog and optional localhost (`127.0.0.1`) viewer.
- **Wrap or hide native SQL/Python model authoring.** Domain teams always edit standard `dlt`, `SQLMesh`, `dbt-core`, `Streamlit`, and `FastAPI` files directly.
- **Bloat core with duplicate or niche providers.** Extra warehouses, orchestrators (Airflow, Prefect), catalogs (DataHub, OpenMetadata), BI tools (Evidence, Lightdash), and CI platforms (GitLab CI, Azure DevOps) belong in external `entry_points` plugins rather than built-in core.

---

## Current Capabilities Matrix (`v0.6+`)

### Pass 1 — Product Capability Providers (Frozen Built-In Set)

| Capability | Built-In Provider(s) | Highlights |
| :--- | :--- | :--- |
| Ingestion | `dlt` | Verified and custom sources, multi-source pipelines, merge/append/replace write dispositions, DuckDB schema capture (`schemas/raw.yaml`), optional cron schedule |
| Transformation | `sqlmesh`, `dbt` | Local DuckDB dev targets with read-only `ATTACH`/catalogs for `consumes`, mart contracts (`uniqueKey`, `notNull`), staging/mart scaffolding, SQLMesh prod `state_connection` |
| Export | `dlt` | Filesystem, DuckDB, Postgres, S3, GCS, webhook, and custom `@dlt.destination` rETL / streaming exports |
| BI | `streamlit` | Managed `bi/dpf_marts.py` metadata registry + loader alongside scaffolded Streamlit app |
| API | `fastapi` | Managed `api/dpf_marts.py` registry + scaffolded FastAPI app (`/health`, `/marts`, `/marts/{mart_id}`) |

### Production Engines, Auth & Secret Providers

| Dimension | Supported Values |
| :--- | :--- |
| `defaults.prodEngine` | `snowflake`, `bigquery`, `postgres`, `motherduck`, `databricks` |
| `defaults.prodAuth` | `auto`, `password`, `key_pair`, `oidc` |
| `defaults.secretProvider` | `env`, `aws_secrets_manager`, `gcp_secret_manager`, `vault` (plus `DPF_SECRET_HOOK` override) |
| `defaults.sqlmeshStateBackend` | `auto`, `postgres`, `engine` (`engine` unsupported on Databricks) |

### Pass 2 — Horizontal Workspace Providers (Frozen Built-In Set of 7)

| Provider | Outputs & Purpose |
| :--- | :--- |
| `core_workspace` | Root `pyproject.toml`, per-product isolated `pyproject.toml` (`[project.optional-dependencies] prod`), workspace prod dependency group, `.gitignore` |
| `github_actions` | PR/push governance workflow (`dpf-check.yml`) and per-product production execution workflows (`product-<domain>-<name>.yml`) |
| `codeowners` | `.github/CODEOWNERS` generated from product `metadata.owner` |
| `dagster` | Optional `orchestration/dagster_definitions.py` assets and schedules |
| `catalog` | Optional `catalog/catalog.yaml`, `catalog/CATALOG.md` (Mermaid lineage), and self-contained interactive `catalog/index.html` |
| `tff` | Optional Transformation Fitness Functions (`transform/fitness_functions.yaml`) and CI wiring via `tjirab/tff@v1` |
| `contracts` | Optional BI-neutral YAML contracts, JSON Schemas, and OpenAPI specs under `contracts/` |

### Policy, Governance & Lifecycle

- **Tiered Policy Enforcement**: Per-rule `policies.enforcement` (`warn`, `ratchet`, `error`) and time-boxed, scoped `waivers` at platform or product level.
- **Brownfield Adoption & Isolation**: In-place `dpf product adopt` (`managed: false`), per-file `unmanagedFiles`, and isolated per-product `uv` runtime environments.
- **Impact & Diagnostics**: Transitive `dpf affected` blast radius, terminal `dpf lineage`, interactive `dpf explore`, and structured `dpf status` / `dpf doctor` diagnostics.

---

## Sequenced Roadmap

### Next (`0.7–0.9`) — Hardening & Adoption

1. **Production Hardening** — Staging/prod promotion ergonomics, OIDC and secret-provider hardening, SQLMesh/dbt prod CI resilience, and broader production engine test coverage.
2. **Brownfield Adoption Ergonomics** — Smoother `dpf product adopt` flows, incremental migration paths from `managed: false` to managed capabilities, and clearer `unmanagedFiles` workflows.
3. **Security Hardening** — Deliver the hardening backlog in [SECURITY.md](https://github.com/tjirab/dpf/blob/main/SECURITY.md): `<`-safe JSON embedding in `catalog/index.html`, synthesizer root-path containment, safer YAML quoting and action SHA pinning in synthesized workflows, `IngestionSource.name` validation, and optional `--no-plugins` safe mode.
4. **Opportunistic Core Modularization** — Soft-freeze growth in `src/dpf/cli/product.py`, `src/dpf/ux.py`, and `src/dpf/lifecycle.py`, extracting cohesive submodules when modifying them (see [architecture.md](architecture.md)).

### `v1.0` Release Gate

1. **Manifest Schema Freeze (`v1alpha1` → `v1`)** — Stabilize `platform.yaml` and `data-product.yaml`, add a deterministic migration path/command, and publish a backwards-compatibility contract.
2. **PyPI Distribution & Trusted Publishing** — Publish `dpf` to PyPI using OIDC Trusted Publishing and switch `dpf upgrade` and synthesized CI workflows to versioned PyPI releases by default.
3. **Real Warehouse E2E Confidence** — Expand live end-to-end production validation beyond Postgres across key supported `prodEngine` targets.

### Post-`v1.0` — Ecosystem & Agent Workflows

1. **Governance & Plugin Ecosystem** — First-party and community `entry_points` plugins (ODCS, OpenLineage, DataHub, GitLab CI, Airflow/Prefect, additional BI tools), plugin starter templates, and shareable policy packs.
2. **Deeper AI-Agent Authoring Workflows** — Richer structured diagnostics, machine-readable remediation hints, and optional synthesized workspace agent guidelines while staying completely tool-agnostic.

---

## Related Documents

- [Architecture](architecture.md) — Two-pass compiler design, manifest schemas, locked CLI invariants, and modularity direction.
- [Security Policy](https://github.com/tjirab/dpf/blob/main/SECURITY.md) — Threat model, security baseline, mandatory invariants, and hardening backlog.
- [Contributor & Agent Guidelines](https://github.com/tjirab/dpf/blob/main/AGENTS.md) — Repository map, workflow rules, anti-drift policy, and validation checklist.
