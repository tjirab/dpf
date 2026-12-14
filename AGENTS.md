# AGENTS.md — Contributor & Agent Guidelines for `dpf`

## Architecture & Code Invariants
- **Strict schemas**: Manifest schemas in `src/dpf/models.py` inherit `_StrictModel` (`extra="forbid"`, `populate_by_name=True`).
- **Strict templates**: Jinja2 templates in `src/dpf/templates/` render with `StrictUndefined` via `dpf.templates.render_template`.
- **Two-pass IR**: Keep Pass 1 product resolution (`ProductCapabilityProvider`) decoupled from Pass 2 horizontal synthesis (`WorkspaceCapabilityProvider`).
- **Lazy CLI imports**: Keep heavy imports (`pydantic`, `yaml`, `ruamel.yaml`, `jinja2`, `rich`, `pygments`) inside function bodies in `src/dpf/cli.py` and `src/dpf/ux.py` (enforced by `tests/test_lazy_imports.py`).

## Testing Guidelines (Prevent Test Wildgrowth)
1. **Reuse `tests/conftest.py`**: Use `dpf_repo`, `dpf_product_repo`, and `DpfCli` helpers (`run`, `run_json`, `add`, `edit_yaml`) instead of repeating `CliRunner()`, `dpf init`, `dpf add`, and YAML load/write boilerplate.
2. **Organize 1:1 by source module**: Add tests to the existing test file matching the module you changed (e.g., `test_models_and_policy.py`, `test_synthesizer_and_cli.py`, `test_workspace_deps.py`). Only create a new `tests/test_<module>.py` when introducing a new module under `src/dpf/`—never create per-PR or per-phase test files.
3. **Keep the test pyramid unit-heavy**: Test pure logic (`models`, `policy`, `engine`, `synthesizer`, providers) directly via `@pytest.mark.parametrize` rather than full `CliRunner` disk repos. Keep `CliRunner` coverage to thin happy-path and error-path integration checks per command/flag.
4. **Avoid coverage-chasing bloat**: Share output and error-formatting helpers in `src/dpf/` rather than duplicating branches, and reserve `# pragma: no cover` for trivial defensive OS/encoding guards.

## Validation Commands
- `make lint` (`uv run ruff check .`)
- `make test` (`uv run pytest -v`)
- `make docs-build` (`uv run --group docs mkdocs build --strict`) when editing docs or docstrings
