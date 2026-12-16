# Contributing

Contributions to `dpf` are welcome. Follow the workflow and standards below to keep the codebase, templates, and documentation consistent.

---

## Development Setup

Clone the repository and sync all development and documentation dependencies with `uv`:

```bash
git clone https://github.com/tjirab/dpf.git
cd dpf
make sync
uv sync --frozen --group docs
```

To test a local `dpf` checkout globally against another repository:

```bash
make install   # runs: uv tool install --force --editable .
```

Run `make uninstall` when you want to switch back to a released CLI binary.

---

## Running Checks & Docs Locally

```bash
# Lint with ruff
make lint

# Run the pytest suite
make test

# Run lint + tests together
make check

# Serve documentation locally with live reload
make docs-serve

# Build documentation in strict mode (matches CI)
make docs-build
```

---

## Coding & Documentation Standards

- **Strict validation models:** Manifest schemas in `src/dpf/models.py` use `_StrictModel` (`extra="forbid"`, `populate_by_name=True`).
- **Strict template rendering:** Jinja2 templates in `src/dpf/templates/` render with `StrictUndefined` via `dpf.templates.render_template`.
- **Two-pass separation:** Keep Pass 1 product resolution (`ProductCapabilityProvider`) decoupled from Pass 2 horizontal synthesis (`WorkspaceCapabilityProvider`).
- **Design-drift guardrails:** Future features and refactors must preserve the locked CLI taxonomy, `dpf product` grouping, `check`/`doctor`/`status` boundaries, and JSON/flag contracts documented in `AGENTS.md` and [Architecture](architecture.md#11-locked-design-decisions-cli-contract) (enforced by `tests/test_cli_design_invariants.py`) unless explicitly approved/requested.
- **Strict docs build:** Always run `make docs-build` (`mkdocs build --strict`) before opening a PR when editing documentation, docstrings, or `mkdocs.yml`.

### Testing Guidelines

- **Reuse shared fixtures:** Use `dpf_repo`, `dpf_product_repo`, and `DpfCli` helpers (`run`, `run_json`, `add`, `edit_yaml`) from `tests/conftest.py` instead of repeating `CliRunner()`, `dpf init`, and YAML boilerplate.
- **Organize tests by module:** Extend the existing test file matching the `src/dpf/` module you changed; only create a new `tests/test_<module>.py` when adding a new source module (avoid per-PR or per-phase test files).
- **Prefer parametrized unit tests:** Test pure functions, validators, and providers directly with `@pytest.mark.parametrize`; keep `CliRunner` tests to thin happy-path and error-path integration checks.
- **Avoid branch and coverage bloat:** Share formatting and validation helpers in `src/dpf/` instead of duplicating conditional blocks, and reserve `# pragma: no cover` for trivial defensive OS/encoding guards.

---

## Pull Request Process

1. Create a branch off `main` using a conventional prefix (`feat/`, `fix/`, `docs/`, `chore/`).
2. Add or update unit tests covering any behavioral changes in `tests/`.
3. Ensure `make check` and `make docs-build` pass with zero errors or warnings.
4. Use conventional commit messages (e.g., `feat(cli): ...`, `docs(readthedocs): ...`).
