# AGENTS.md — Contributor & Agent Guidelines for `dpf`

## Architecture & Code Invariants
- **Strict schemas**: Manifest schemas in `src/dpf/models.py` inherit `_StrictModel` (`extra="forbid"`, `populate_by_name=True`).
- **Strict templates**: Jinja2 templates in `src/dpf/templates/` render with `StrictUndefined` via `dpf.templates.render_template`.
- **Two-pass IR**: Keep Pass 1 product resolution (`ProductCapabilityProvider`) decoupled from Pass 2 horizontal synthesis (`WorkspaceCapabilityProvider`).
- **Lazy CLI imports**: Keep heavy imports (`pydantic`, `yaml`, `ruamel.yaml`, `jinja2`, `rich`, `pygments`) inside function bodies in `src/dpf/cli/` and `src/dpf/ux.py` (enforced by `tests/test_lazy_imports.py`).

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

## Testing Guidelines (Prevent Test Wildgrowth)
1. **Reuse `tests/conftest.py`**: Use `dpf_repo`, `dpf_product_repo`, and `DpfCli` helpers (`run`, `run_json`, `add`, `edit_yaml`) instead of repeating `CliRunner()`, `dpf init`, `dpf product add`, and YAML load/write boilerplate.
2. **Organize 1:1 by source module**: Add tests to the existing test file matching the module you changed (e.g., `test_models_and_policy.py`, `test_synthesizer_and_cli.py`, `test_workspace_deps.py`). Only create a new `tests/test_<module>.py` when introducing a new module under `src/dpf/`—never create per-PR or per-phase test files.
3. **Keep the test pyramid unit-heavy**: Test pure logic (`models`, `policy`, `engine`, `synthesizer`, providers) directly via `@pytest.mark.parametrize` rather than full `CliRunner` disk repos. Keep `CliRunner` coverage to thin happy-path and error-path integration checks per command/flag.
4. **Avoid coverage-chasing bloat**: Share output and error-formatting helpers in `src/dpf/` rather than duplicating branches, and reserve `# pragma: no cover` for trivial defensive OS/encoding guards.

## Validation Commands
- `make lint` (`uv run ruff check .`)
- `make test` (`uv run pytest -v`)
- `make docs-build` (`uv run --group docs mkdocs build --strict`) when editing docs or docstrings
