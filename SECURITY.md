# Security Policy & Threat Model

## Security Posture & Deployment Model

`dpf` is a **local-first CLI, compile-time monorepo synthesizer, and CI/CD workflow generator**.

- It is designed for **internal data-platform monorepos** shared by platform and domain engineering teams, where `platform.yaml` establishes guardrails and `data-product.yaml` defines individual products.
- There is **no hosted SaaS control plane** and no multi-tenant authentication/authorization server; `dpf explore --serve` binds strictly to `127.0.0.1`.
- The primary privilege boundary in CI sits between **lower-privilege or untrusted pull requests** (which should run deterministic validation gates) and **protected production environments** (which hold warehouse and secret-manager credentials).

---

## Threat Model & Trust Boundaries

| Boundary | Components | Primary Risks |
| :--- | :--- | :--- |
| **Manifests & Templates → Synthesized Code/Workflows** | `src/dpf/models.py`, `src/dpf/templates/**`, `src/dpf/synthesizer.py` | YAML, Python, SQL, or GitHub Actions injection via unescaped or insufficiently validated manifest fields (`schedule`, env maps, source names, paths). |
| **Plugin Discovery & Dynamic Hooks** | `src/dpf/plugins.py`, `src/dpf/templates/_partials/secret_hooks.py.j2`, `src/dpf/templates/dlt/ingest_pipeline.py.j2` | `importlib.metadata.entry_points` executes installed third-party packages (which can also override built-in providers); `DPF_SECRET_HOOK` dynamically imports `module.path:callable`; verified ingestion sources dynamically import `vsrc.name`. |
| **Local & CI Subprocess Execution** | `src/dpf/runner.py`, `src/dpf/affected.py`, `src/dpf/diagnostics.py`, `src/dpf/upgrade.py` | `dpf dev` executes repository-authored Python pipelines (`ingest/pipeline.py`, `export/pipeline.py`) and tool CLIs (`sqlmesh`, `dbt`) with the caller's environment; `dpf upgrade` invokes `uv tool install`. |
| **Production Credentials & Secret Hydration** | `src/dpf/templates/_partials/secret_hooks.py.j2`, `src/dpf/templates/dlt/secrets.toml.example.j2`, `src/dpf/templates/workspace/product_workflow.yml.j2`, `src/dpf/diagnostics.py` | Credential leakage across AWS Secrets Manager / GCP Secret Manager / Vault hydration, GitHub Environment secrets, generated config files, or `dpf doctor --full` diagnostic dumps. |
| **Static Catalog & Local Explorer Server** | `src/dpf/explorer.py`, `src/dpf/templates/workspace/catalog_index.html.j2` | `<script>` tag breakout via unescaped `</script>` sequences inside embedded JSON payloads, DOM/SVG XSS from manifest fields, or unintended localhost server exposure via `dpf explore --serve`. |
| **Synthesizer Filesystem Writes & Pruning** | `src/dpf/synthesizer.py`, `src/dpf/adopt.py`, `src/dpf/runner.py` | Out-of-root file creation, overwrite, or `--prune` deletion if an untrusted plugin emits a traversal `FileSpec.path` (e.g., `../...`) or traverses a symlink escape. |
| **CI Supply Chain** | `.github/workflows/*.yml`, synthesized `dpf-check.yml` and `product-*.yml` | Mutable third-party GitHub Action tags (`@v4`, `@v5`, `@v1`), executing untrusted PR code in CI, and installing `dpf` from a git URL prior to signed PyPI Trusted Publishing. |

---

## Current Security Baseline

The following protections are already implemented on `main`:

- **Strict manifest validation**: `PlatformConfig` and `DataProduct` inherit Pydantic v2 `_StrictModel` (`extra="forbid"`, `populate_by_name=True`) with explicit validators on `metadata.domain`, `metadata.name`, `endpointEnv`, `sqlmeshStateSchema`, `defaults.productsDir`, `defaults.prodEnvironment`, `defaults.dpfVersion`, and `unmanagedFiles`.
- **No shell interpolation**: Subprocess invocations across `runner.py`, `affected.py`, `diagnostics.py`, and `upgrade.py` pass explicit argument lists without `shell=True`.
- **Secret redaction in diagnostics**: `collect_safe_env_vars()` (`src/dpf/diagnostics.py`) collects only `DPF_*` keys for `dpf doctor --full` and redacts values matching `_SENSITIVE_ENV_RE`.
- **Symlink-safe orphan scanning**: `find_orphaned_managed_files()` (`src/dpf/synthesizer.py`) walks with `followlinks=False` and skips symlinks.
- **Loopback-only explorer & HTML escaping**: `dpf explore --serve` binds exclusively to `127.0.0.1`, and `catalog_index.html.j2` escapes rendered dynamic strings through `escapeHtml(...)`.
- **Isolated production workflows & `.gitignore`**: Synthesized `product-<domain>-<name>.yml` workflows scope execution to `environment: <prodEnvironment>` and trigger only on `schedule`, `workflow_dispatch`, and `push` to `main` (never `pull_request`). Generated `.gitignore` excludes `.dlt/secrets.toml`, DuckDB files, and local pipeline state.

---

## Mandatory Security Invariants

All changes to `dpf` (by humans or AI agents) must preserve these invariants:

1. **No `shell=True`**: Always pass explicit argument arrays to `subprocess.run` and never interpolate untrusted input into shell strings.
2. **Strict schema validation & safe template quoting**: Validate new manifest fields in `src/dpf/models.py` (`_StrictModel`) and serialize manifest-derived values safely into YAML/Python/SQL/HTML templates (e.g., `| tojson` in Jinja2).
3. **Workspace-bounded filesystem access**: Never write, modify, or delete files outside the workspace root, and never follow symlinks during scanning, syncing, or pruning.
4. **Safe HTML/JSON rendering & loopback serving**: Escape all dynamic HTML/SVG text in catalog templates, neutralize `<` in embedded `<script type="application/json">` payloads, and keep local HTTP servers bound to `127.0.0.1` by default.
5. **Zero leaked secrets**: Never commit, log, embed in catalog/contract exports, or emit unredacted credentials, tokens, or secret-manager payloads in CLI output or diagnostic reports.
6. **Least-privilege CI boundaries**: Synthesized PR check workflows must never reference production `environment` secrets or production warehouse write credentials.

---

## Known Security Hardening Backlog

The following gaps are tracked for pre-`1.0` hardening (see [docs/product.md](docs/product.md)):

1. **Escape JSON inside `<script>` tags (`src/dpf/explorer.py`, `src/dpf/templates/workspace/catalog_index.html.j2`)**: Escape `<` (`\u003c`), `>`, and `&` (or use a Jinja2 filter) before embedding `catalog_json` in `<script type="application/json">` to prevent `</script>` tag breakout from crafted manifest fields.
2. **Containment check on synthesizer writes and `--prune` deletions (`src/dpf/synthesizer.py`)**: Assert `target.resolve().is_relative_to(root.resolve())` (and reject symlinks in parent segments) before writing or unlinking any `FileSpec` target emitted by built-in or third-party plugins.
3. **Safe serialization in synthesized GitHub Actions workflows (`src/dpf/templates/workspace/product_workflow.yml.j2`, `dpf-check.yml.j2`)**: Use `| tojson` (or strict allowlist validators) for all manifest-derived strings — including `schedule`, `workflow_env`, `dbt_step_env`, and `product_path` — to eliminate YAML injection risk.
4. **Restrict dynamic imports (`src/dpf/models.py`, `src/dpf/templates/_partials/secret_hooks.py.j2`)**: Validate `IngestionSource.name` as a safe dotted Python module identifier when `type == "verified"`, and document/constrain `DPF_SECRET_HOOK` module loading in production environments.
5. **Opt-in safe mode for untrusted CI (`--no-plugins` / `DPF_NO_PLUGINS`)**: Allow `dpf check` to run with external `entry_points` discovery disabled when validating pull requests from untrusted forks or contributors.
6. **Supply-chain hardening (`.github/workflows/*.yml`, synthesized workflows, releases)**: Pin third-party GitHub Actions to full 40-character commit SHAs (kept current via Dependabot) and transition `dpf` distribution from git URLs to PyPI releases signed via OIDC Trusted Publishing.

---

## Supported Versions

Pre-`1.0`, only the latest `0.x` release and `main` receive security fixes:

| Version | Supported |
| :--- | :--- |
| Latest `0.x` / `main` | Yes |
| Older `0.x` releases | No |

---

## Reporting a Vulnerability

Please do **not** report suspected security vulnerabilities through public GitHub issues.

Use [GitHub Private Vulnerability Reporting](https://github.com/tjirab/dpf/security/advisories/new) (or navigate to **Security → Advisories → Report a vulnerability** in this repository) and include:

- A concise description of the vulnerability and its potential impact.
- Affected component/file(s) and commit hash or release version.
- Minimal reproduction steps or proof of concept.

We aim to acknowledge reports within **72 hours** and coordinate remediation before public disclosure.
