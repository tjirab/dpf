# AGENTS.md — Contributor & Agent Guidelines for `dpf`

Operational guidelines for AI coding agents and human contributors working on `dpf`. Read the deeper context as needed:
- [docs/product.md](docs/product.md) — product vision, pillars, non-goals, and sequenced roadmap
- [docs/architecture.md](docs/architecture.md) — two-pass compiler, manifest schemas, locked CLI invariants, and modularity direction
- [SECURITY.md](SECURITY.md) — threat model, security baseline, mandatory invariants, and hardening backlog
- [docs/contributing.md](docs/contributing.md) — local setup and contribution guide

---

## Repository Map

```text
src/dpf/
  models.py        # Strict Pydantic v2 manifests (PlatformConfig, DataProduct), YAML loaders
  policy.py        # validate_workspace(), tiered enforcement (warn/ratchet/error), waivers
  ir.py            # ProductIR, WorkspaceIR, ExposedDataset/Mart, FileSpec, provider protocols
  plugins.py       # Built-in registry + deterministic entry_points override loading
  engine.py        # Two-pass compilation orchestrator (resolve_workspace)
  synthesizer.py   # Sync planning, SHA-256 managed headers, drift & orphan detection, pruning
  lifecycle.py     # Product/workspace lifecycle mutations (large — do not grow)
  adopt.py         # Brownfield in-place adoption (dpf product adopt)
  upgrade.py       # CLI self-upgrade via uv tool install
  runner.py        # Local DuckDB dev loop, schema capture, eject_product
  diagnostics.py   # dpf status and categorized dpf doctor checks with secret redaction
  affected.py      # Git-diff transitive impact analysis
  explorer.py      # Catalog builder, dpf lineage, localhost dpf explore server
  ux.py            # Rich rendering, prompts, JSON/txt envelopes, exit codes (large — do not grow)
  cli/
    __init__.py    # Top-level Click CLI group (13 commands, 6 help sections)
    shared.py      # Shared decorators, output options, error helpers
    core.py        # init, sync, check, affected, plugins, upgrade, completion
    product.py     # dpf product lifecycle subcommands (large — do not grow)
    dev.py         # dpf dev
    inspect.py     # status, doctor, lineage, explore
  providers/       # Pass 1 (dlt, sqlmesh, dbt, bi, api) & Pass 2 (workspace, extensions)
  templates/       # StrictUndefined Jinja2 templates + shared _partials/ runtime helpers
tests/             # Pytest suite organized 1:1 by source module + conftest.py helpers
```

When inspecting large files (`cli/product.py`, `ux.py`, `lifecycle.py`, `runner.py`, `diagnostics.py`, `policy.py`), read targeted line ranges rather than whole files.

---

## Git Worktree & PR Workflow

- **Worktree isolation**: Always work in a dedicated git worktree off `origin/main` (e.g., `../agent-worktrees/dpf-<branch-slug>`). Never edit directly on `main`.
- **Branch naming**: `feat/<summary>`, `fix/<summary>`, `chore/<summary>`, or `docs/<summary>`.
- **Conventional commits**: `<type>(<scope>): <summary>` (or `<type>: <summary>`).
- **No auto-merge**: Never push directly to `main` and never run `gh pr merge`. Open pull requests for human review.

---

## Architecture, Modularity & Code Invariants

- **Python & style**: Python `>=3.12`, `from __future__ import annotations`, explicit type annotations. Ruff rules: `E, F, I, UP, B` (line length `100`).
- **Strict schemas**: Manifest schemas in `src/dpf/models.py` inherit `_StrictModel` (`extra="forbid"`, `populate_by_name=True`).
- **Strict templates**: Jinja2 templates in `src/dpf/templates/` render with `StrictUndefined` via `dpf.templates.render_template`.
- **Two-pass IR**: Keep Pass 1 product resolution (`ProductCapabilityProvider`) decoupled from Pass 2 horizontal synthesis (`WorkspaceCapabilityProvider`).
- **Lazy CLI imports**: Keep heavy imports (`pydantic`, `yaml`, `ruamel.yaml`, `jinja2`, `rich`, `pygments`) inside function bodies in `src/dpf/cli/` and `src/dpf/ux.py` (enforced by `tests/test_lazy_imports.py`).
- **Modularization rule (soft freeze + opportunistic extraction)**: Do **not** grow `src/dpf/cli/product.py`, `src/dpf/ux.py`, or `src/dpf/lifecycle.py` with new feature domains. Extract cohesive submodules opportunistically when touching them, preserving lazy imports and CLI invariants.
- **Frozen built-in provider boundary**: Built-in providers are frozen at today's set (`dlt`, `sqlmesh`, `dbt`, `streamlit`, `fastapi`, 5 `prodEngine` targets, and 7 horizontal workspace providers). Route new warehouses, orchestrators, catalogs, BI tools, and CI platforms into external `entry_points` plugins unless explicitly approved by the maintainer.
- **100% diff test coverage**: Cover every new and modified code path, edge case, and failure path with focused automated tests.

---

## Locked Design Decisions & Anti-Drift Policy

Future features, plugins, and refactors **must not drift** from these design decisions unless explicitly requested or approved by the user/maintainer (in which case update `tests/test_cli_design_invariants.py`, `AGENTS.md`, and `docs/architecture.md` in the same PR):

1. **Streamlined top-level CLI (13 commands, 6 help sections, zero deprecated aliases)**:
   - `Core`: `init`, `sync`, `check`, `affected`
   - `Product Lifecycle`: `product`
   - `Local Dev`: `dev`
   - `Inspect & Diagnose`: `status`, `doctor`
   - `Catalog & Lineage`: `lineage`, `explore`
   - `CLI Maintenance`: `plugins`, `upgrade`, `completion`
   - Never re-introduce `debug`, `info`, `capture-schema`, or flat product lifecycle commands at top level.
2. **Product lifecycle commands live strictly under `dpf product`**:
   - Canonical subcommands: `add`, `adopt`, `update`, `remove`, `eject`, `capability (add|remove)`, `mart (add|remove)`, `consume (add|remove)`, `source (add|remove|add-resource|remove-resource)`, `export-target (add|remove)`.
   - `dpf product update` is strictly scoped to metadata and existing capability settings (`--owner`, `--add-tag`, `--remove-tag`, `--schedule`, `--bi-title`, `--bi-port`, `--api-title`, `--api-port`, plus interactive mode). Do not re-add capability-creation or `consumes`-mutation flags to `update`.
3. **Non-overlapping inspection & diagnostic boundaries**:
   - `dpf check`: Deterministic CI & contract validation gate (manifests, policies, contracts, SHA-256 drift, orphans with `--strict`). Exits `2` on validation/drift failures.
   - `dpf doctor [PRODUCT]`: Local toolchain, workspace, and optional single-product runtime diagnostics (`--scope [all|toolchain|workspace|product]`, `--full`/`--verbose` for bug-report environment/git/`DPF_*` dump). Exits `1` for toolchain/runtime failures and `2` for pure policy/drift failures.
   - `dpf status [PRODUCT]`: Workspace summary header + fleet table (`--platform`/`--verbose` for full `platform.yaml` defaults, providers, policies, and plugins) or single-product detailed view.
4. **Uniform flags, machine-readable envelopes & prompt safety**:
   - All workspace commands use `@with_path_option` (`help=` + `show_default=True` when non-`None`); every CLI option must define non-empty `help=`.
   - Machine-readable commands use `@with_output_options` (`-o/--output [table|json|txt]`, `--json`) and suppress interactive prompts whenever `output_format != "table"`.
   - Boolean pipeline flags use paired `--flag/--no-flag` forms (`--ingest/--no-ingest`, `--export/--no-export`, `--capture-schema/--no-capture-schema`, `--install/--no-install`); never add `--skip-*` or `--sync-deps` flags.
   - JSON outputs return object envelopes with `"ok": bool` (and `"product"` as the canonical single-product identifier key; `{category, name, status, detail, hint}` for `doctor` checks). Errors in `json`/`txt` modes go through `emit_cli_error` with zero raw tracebacks or Rich panels.
5. **Automated enforcement**: `tests/test_cli_design_invariants.py` locks the CLI surface, help sections, option completeness, flag conventions, and JSON/error contracts in CI.

---

## Testing Guidelines (Prevent Test Wildgrowth)

1. **Reuse `tests/conftest.py`**: Use `dpf_repo`, `dpf_product_repo`, and `DpfCli` helpers (`run`, `run_json`, `add`, `edit_yaml`) instead of repeating `CliRunner()`, `dpf init`, `dpf product add`, and YAML load/write boilerplate.
2. **Organize 1:1 by source module**: Add tests to the existing test file matching the module you changed (e.g., `test_models_and_policy.py`, `test_synthesizer_and_cli.py`, `test_workspace_deps.py`). Only create a new `tests/test_<module>.py` when introducing a new module under `src/dpf/`—never create per-PR or per-phase test files.
3. **Keep the test pyramid unit-heavy**: Test pure logic (`models`, `policy`, `engine`, `synthesizer`, providers) directly via `@pytest.mark.parametrize` rather than full `CliRunner` disk repos. Keep `CliRunner` coverage to thin happy-path and error-path integration checks per command/flag.
4. **Avoid coverage-chasing bloat**: Share output and error-formatting helpers in `src/dpf/` rather than duplicating branches, and reserve `# pragma: no cover` for trivial defensive OS/encoding guards.

---

## Security Self-Check

Verify before finishing any change (full policy in [SECURITY.md](SECURITY.md)):

- [ ] Subprocesses pass explicit argument lists — never `shell=True`.
- [ ] New manifest fields inherit `_StrictModel` with validators, and templates serialize manifest values safely (e.g., `| tojson` in YAML workflows).
- [ ] Filesystem writes, scans, and `--prune` deletions stay bounded inside the workspace root and do not follow symlinks.
- [ ] Catalog/explorer HTML escapes dynamic values, neutralizes `<` in embedded JSON script blocks, and keeps local HTTP serving bound to `127.0.0.1`.
- [ ] No secrets, tokens, or unredacted credentials are committed, logged, embedded in exports, or printed by diagnostics.
- [ ] Synthesized PR check workflows never reference production environment secrets or write credentials.

---

## Validation Commands

Iterate with targeted tests while editing, then run the full checks before committing:

- `uv run pytest tests/test_<module>.py -v` — targeted unit/integration loop
- `make check` (`uv run ruff check . && uv run pytest -v`) — required before committing / opening a PR
- `make docs-build` (`uv run --group docs mkdocs build --strict`) — required when editing docs or docstrings
