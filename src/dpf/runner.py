"""Local DuckDB runner, schema capture, doctor checks, and eject operations."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dpf.models import LoadedProduct, PlatformConfig

_DUCKDB_INTROSPECT_SCRIPT = """
import json, sys, duckdb
db_path, schema_name = sys.argv[1], sys.argv[2]
with duckdb.connect(db_path, read_only=True) as conn:
    rows = conn.execute(
        \"\"\"
        SELECT table_name, column_name, data_type
        FROM information_schema.columns
        WHERE table_schema = ?
          AND table_name NOT LIKE '_dlt%'
        ORDER BY table_name, ordinal_position
        \"\"\",
        [schema_name],
    ).fetchall()
tables = {}
for table_name, col_name, data_type in rows:
    tables.setdefault(table_name, {})[col_name] = data_type
print(json.dumps(tables))
"""

_CHECK_PKGS_SCRIPT = """
import importlib.metadata as m, json, sys
missing = []
for pkg in sys.argv[1:]:
    try:
        m.version(pkg)
    except m.PackageNotFoundError:
        missing.append(pkg)
print(json.dumps(missing))
"""

_PEP508_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")

_TRANSFORM_PACKAGES: dict[str, tuple[str, ...]] = {
    "sqlmesh": ("sqlmesh",),
    "dbt": ("dbt-core", "dbt-duckdb"),
}

_TYPE_MAP = {
    "VARCHAR": "TEXT",
    "INTEGER": "INT",
    "BIGINT": "BIGINT",
    "DOUBLE": "DOUBLE",
    "FLOAT": "FLOAT",
    "BOOLEAN": "BOOLEAN",
    "DATE": "DATE",
    "TIMESTAMP": "TIMESTAMP",
    "TIMESTAMP WITH TIME ZONE": "TIMESTAMPTZ",
}


@dataclass(frozen=True)
class StepResult:
    """Timing and name of a completed `dpf dev` step."""

    name: str
    duration_s: float


@dataclass(frozen=True)
class DevRunResult:
    """Result summary of a `dpf dev` execution."""

    product: str
    steps: list[StepResult]


@dataclass(frozen=True)
class DoctorCheck:
    """Single environment readiness check for `dpf doctor`."""

    name: str
    ok: bool
    detail: str
    hint: str = ""


class DevStepError(RuntimeError):
    """Raised when a `dpf dev` pipeline step fails."""

    def __init__(self, step_name: str, command: list[str], returncode: int, output: str) -> None:
        self.step_name = step_name
        self.command = command
        self.returncode = returncode
        self.output = output
        super().__init__(f"Step '{step_name}' failed with exit code {returncode}")


def find_product(root: Path, product_id: str) -> LoadedProduct:
    """Locate a single LoadedProduct by '<domain>/<name>'."""
    from dpf.models import discover_products, resolve_products_root

    for item in discover_products(root):
        if item.manifest.qualified_id == product_id:
            return item
    raise FileNotFoundError(
        f"Data product '{product_id}' not found under {resolve_products_root(root)}"
    )


def _append_unique(target: list[str], items: Iterable[str]) -> None:
    for item in items:
        if item not in target:
            target.append(item)


def required_packages_for_product(product: LoadedProduct) -> tuple[str, ...]:
    """Return distribution package names required in `.venv` for a product."""
    caps = product.manifest.capabilities
    packages: list[str] = []
    if (caps.ingestion and caps.ingestion.provider == "dlt") or (
        caps.export and caps.export.provider == "dlt"
    ):
        _append_unique(packages, ("dlt",))
    if caps.transformation:
        _append_unique(packages, _TRANSFORM_PACKAGES.get(caps.transformation.provider, ()))
    if caps.bi and caps.bi.provider == "streamlit":
        _append_unique(packages, ("streamlit",))
    if caps.api and caps.api.provider == "fastapi":
        _append_unique(packages, ("fastapi", "uvicorn"))
    _append_unique(packages, ("duckdb",))
    for dep in product.manifest.dependencies:
        if ";" in dep:
            continue
        match = _PEP508_NAME_RE.match(dep.strip())
        if match:
            _append_unique(packages, (match.group(1),))
    return tuple(packages)


def find_missing_packages(python_exe: str, packages: Iterable[str]) -> list[str]:
    """Return package names from `packages` not installed in `python_exe`."""
    pkg_list = list(packages)
    if not pkg_list:
        return []
    proc = subprocess.run(
        [python_exe, "-c", _CHECK_PKGS_SCRIPT, *pkg_list],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return pkg_list
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return pkg_list
    if not isinstance(data, list):
        return pkg_list
    return [str(p) for p in data]


def product_project_dir(root: Path, product: LoadedProduct) -> Path:
    """Return isolated product directory when it has its own pyproject.toml, else workspace root."""
    if product.path != Path("."):
        candidate = root / product.path
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return root


def product_venv_python(root: Path, product: LoadedProduct) -> Path:
    """Return the `.venv/bin/python` path for a product's resolved project directory."""
    return product_project_dir(root, product) / ".venv" / "bin" / "python"


def _sync_cmd_str(project_rel: str | None) -> str:
    return f"uv sync --project {project_rel}" if project_rel else "uv sync"


def _run_uv_sync(
    root: Path, *, project_rel: str | None = None, verbose: bool = False
) -> None:
    sync_cmd = _sync_cmd_str(project_rel)
    uv_exe = shutil.which("uv")
    if not uv_exe:
        raise FileNotFoundError(
            "`uv` executable not found on PATH. Install uv (https://docs.astral.sh/uv/) "
            f"and run `{sync_cmd}` in the workspace root."
        )
    cmd = [uv_exe, "sync"]
    if project_rel:
        cmd.extend(["--project", project_rel])
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}
    }
    try:
        subprocess.run(
            cmd,
            cwd=root,
            env=env,
            check=True,
            capture_output=not verbose,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        combined = ((exc.stdout or "") + "\n" + (exc.stderr or "")).strip()
        raise DevStepError(
            f"Sync dependencies ({sync_cmd})", cmd, exc.returncode, combined
        ) from exc


def sync_product_dependencies(
    root: Path, product: LoadedProduct, *, verbose: bool = False
) -> None:
    """Run `uv sync` for a single product's isolated project (or root fallback)."""
    project_dir = product_project_dir(root, product)
    project_rel = product.path.as_posix() if project_dir != root else None
    _run_uv_sync(root, project_rel=project_rel, verbose=verbose)


def sync_workspace_dependencies(
    root: Path,
    *,
    verbose: bool = False,
    product: LoadedProduct | None = None,
) -> None:
    """Run `uv sync` for a specific product, or root plus all isolated product environments."""
    if product is not None:
        sync_product_dependencies(root, product, verbose=verbose)
        return

    has_platform = (root / "platform.yaml").is_file()
    if (root / "pyproject.toml").is_file() or not has_platform:
        _run_uv_sync(root, verbose=verbose)

    if has_platform:
        from dpf.models import discover_products

        for item in discover_products(root):
            if product_project_dir(root, item) != root:
                sync_product_dependencies(root, item, verbose=verbose)


def resolve_python_executable(
    root: Path,
    override: str | None = None,
    *,
    product: LoadedProduct | None = None,
) -> str:
    """Resolve the Python interpreter for a product or the workspace root."""
    if override:
        return override
    if product is not None:
        project_dir = product_project_dir(root, product)
        venv_py = project_dir / ".venv" / "bin" / "python"
        if venv_py.is_file():
            return str(venv_py)
        project_rel = product.path.as_posix() if project_dir != root else None
        sync_cmd = _sync_cmd_str(project_rel)
        label = (
            f"Product '{product.manifest.qualified_id}' .venv"
            if project_rel
            else "Workspace .venv"
        )
        raise FileNotFoundError(
            f"{label} not found at {venv_py}. "
            f"Run `{sync_cmd}` in {root} (or run `dpf dev` without `--no-install`)."
        )

    venv_py = root / ".venv" / "bin" / "python"
    if venv_py.is_file():
        return str(venv_py)
    raise FileNotFoundError(
        f"Workspace .venv not found at {venv_py}. "
        f"Run `uv sync` in {root} (or run `dpf dev` without `--no-install`)."
    )


def ensure_product_environment(
    root: Path,
    product: LoadedProduct,
    *,
    sync_deps: bool = True,
    verbose: bool = False,
    python_bin: str | None = None,
    on_deps_sync: Callable[[list[str]], None] | None = None,
) -> str:
    """Ensure product `.venv` exists with required packages, running `uv sync` if enabled."""
    if python_bin:
        return python_bin

    project_dir = product_project_dir(root, product)
    project_rel = product.path.as_posix() if project_dir != root else None
    sync_cmd = _sync_cmd_str(project_rel)
    venv_py = project_dir / ".venv" / "bin" / "python"
    required = required_packages_for_product(product)
    missing = (
        find_missing_packages(str(venv_py), required) if venv_py.is_file() else list(required)
    )
    if missing:
        label = (
            f"Product '{product.manifest.qualified_id}' .venv"
            if project_rel
            else "Workspace .venv"
        )
        if sync_deps and shutil.which("uv"):
            if on_deps_sync:
                on_deps_sync(missing)
            sync_product_dependencies(root, product, verbose=verbose)
            if not venv_py.is_file():
                raise FileNotFoundError(
                    f"{label} was not created at {venv_py} after `{sync_cmd}`."
                )
        else:
            hint = f"Run `{sync_cmd}` in {root} (or run `dpf dev` without `--no-install`)."
            if not venv_py.is_file():
                raise FileNotFoundError(f"{label} not found at {venv_py}. {hint}")
            dep_scope = "product" if project_rel else "workspace"
            raise RuntimeError(
                f"Missing {dep_scope} dependencies ({', '.join(missing)}) in {venv_py}. {hint}"
            )

    return str(venv_py)


def _safe_env(root: Path, db_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("DPF_ENV", "local")
    env["DPF_LOCAL_DUCKDB_PATH"] = str(db_path)
    try:
        for marker in (".sqlmesh", ".dbt"):
            (Path.home() / marker).exists()
    except PermissionError:
        fallback_home = root / "local_data" / ".home"
        fallback_home.mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(fallback_home)
    return env


def _normalize_sql_type(duckdb_type: str) -> str:
    upper = duckdb_type.strip().upper()
    return _TYPE_MAP.get(upper, upper)


def capture_raw_schemas(
    root: Path,
    product: LoadedProduct,
    db_path: Path,
    *,
    python_bin: str | None = None,
) -> Path:
    """Introspect dlt raw tables in DuckDB and write schemas/raw.yaml."""
    if not db_path.is_file():
        raise FileNotFoundError(f"DuckDB database not found at {db_path}")

    py_exe = resolve_python_executable(root, python_bin, product=product)
    raw_schema = f"raw_{product.manifest.slug}"
    proc = subprocess.run(
        [py_exe, "-c", _DUCKDB_INTROSPECT_SCRIPT, str(db_path), raw_schema],
        capture_output=True,
        text=True,
        check=True,
    )
    raw_tables: dict[str, dict[str, str]] = json.loads(proc.stdout)
    normalized = {
        table: {col: _normalize_sql_type(dtype) for col, dtype in cols.items()}
        for table, cols in raw_tables.items()
    }

    import yaml

    out_path = root / product.path / "schemas" / "raw.yaml"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": raw_schema, "tables": normalized}
    out_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return out_path


def _execute_step(
    name: str,
    fn: Callable[[], None],
    *,
    index: int,
    total: int,
    on_start: Callable[[int, int, str], None] | None,
    on_done: Callable[[str, float], None] | None,
) -> StepResult:
    if on_start:
        on_start(index, total, name)
    started = time.monotonic()
    fn()
    elapsed = time.monotonic() - started
    if on_done:
        on_done(name, elapsed)
    return StepResult(name=name, duration_s=elapsed)


def _run_subprocess(
    step_name: str, cmd: list[str], *, env: dict[str, str], verbose: bool
) -> None:
    try:
        subprocess.run(
            cmd,
            check=True,
            env=env,
            capture_output=not verbose,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        combined = ((exc.stdout or "") + "\n" + (exc.stderr or "")).strip()
        raise DevStepError(step_name, cmd, exc.returncode, combined) from exc


def resolve_upstream_products(
    products: list[LoadedProduct],
    product_id: str,
) -> list[str]:
    """Return transitive upstream product IDs for `product_id` in topological order."""
    from dpf.models import parse_consume_ref

    by_id = {p.manifest.qualified_id: p for p in products}
    visited: set[str] = set()
    visiting: set[str] = set()
    ordered: list[str] = []

    def _visit(qid: str) -> None:
        if qid in visited or qid in visiting:
            return
        item = by_id.get(qid)
        if item is None:
            return
        visiting.add(qid)
        for ref in item.manifest.consumes:
            upstream_id, _ = parse_consume_ref(ref)
            _visit(upstream_id)
        visiting.remove(qid)
        visited.add(qid)
        if qid != product_id:
            ordered.append(qid)

    _visit(product_id)
    return ordered


def run_product_dev(
    root: Path,
    product_id: str,
    *,
    skip_ingest: bool = False,
    skip_export: bool = False,
    capture_schema: bool = True,
    test_only: bool = False,
    with_upstream: bool = False,
    verbose: bool = False,
    sync_deps: bool = True,
    python_bin: str | None = None,
    on_deps_sync: Callable[[list[str]], None] | None = None,
    on_step_start: Callable[[int, int, str], None] | None = None,
    on_step_done: Callable[[str, float], None] | None = None,
) -> DevRunResult:
    """Execute the local DuckDB development loop for a single data product."""
    upstream_steps: list[StepResult] = []
    if with_upstream and not test_only:
        from dpf.models import discover_products

        for up_id in resolve_upstream_products(discover_products(root), product_id):
            up_start = (
                (lambda idx, total, name, uid=up_id: on_step_start(idx, total, f"[{uid}] {name}"))
                if on_step_start
                else None
            )
            up_done = (
                (lambda name, elapsed, uid=up_id: on_step_done(f"[{uid}] {name}", elapsed))
                if on_step_done
                else None
            )
            up_res = run_product_dev(
                root,
                up_id,
                skip_export=True,
                capture_schema=capture_schema,
                verbose=verbose,
                sync_deps=sync_deps,
                python_bin=python_bin,
                with_upstream=False,
                on_deps_sync=on_deps_sync,
                on_step_start=up_start,
                on_step_done=up_done,
            )
            upstream_steps.extend(
                StepResult(name=f"[{up_id}] {step.name}", duration_s=step.duration_s)
                for step in up_res.steps
            )

    product = find_product(root, product_id)
    product_dir = root / product.path
    db_path = product_dir / "local_data" / "warehouse.duckdb"
    py_exe = ensure_product_environment(
        root,
        product,
        sync_deps=sync_deps,
        verbose=verbose,
        python_bin=python_bin,
        on_deps_sync=on_deps_sync,
    )
    sqlmesh_exe = str(Path(py_exe).parent / "sqlmesh")
    env = _safe_env(root, db_path)
    caps = product.manifest.capabilities

    planned: list[tuple[str, Callable[[], None]]] = []

    if caps.ingestion and not skip_ingest and not test_only:
        planned.append(
            (
                "Ingest (dlt)",
                lambda: _run_subprocess(
                    "Ingest (dlt)",
                    [py_exe, str(product_dir / "ingest" / "pipeline.py")],
                    env=env,
                    verbose=verbose,
                ),
            )
        )
        if capture_schema and product.manifest.managed:

            def _capture_and_sync() -> None:
                from dpf.engine import resolve_workspace
                from dpf.models import discover_products, load_platform_config
                from dpf.synthesizer import apply_sync_plan, compute_sync_plan

                capture_raw_schemas(root, product, db_path, python_bin=py_exe)
                platform = load_platform_config(root)
                products = discover_products(root)
                wir, specs = resolve_workspace(platform, products, root=root)
                apply_sync_plan(
                    root,
                    compute_sync_plan(root, specs, unmanaged_paths=wir.unmanaged_files),
                )

            planned.append(("Capture schema & sync", _capture_and_sync))

    if caps.transformation:
        transform_dir = str(product_dir / "transform")
        if caps.transformation.provider == "dbt":
            dbt_exe = str(Path(py_exe).parent / "dbt")
            if test_only:
                planned.append(
                    (
                        "dbt tests",
                        lambda td=transform_dir: _run_subprocess(
                            "dbt tests",
                            [dbt_exe, "test", "--project-dir", td, "--profiles-dir", td],
                            env=env,
                            verbose=verbose,
                        ),
                    )
                )
            else:
                planned.append(
                    (
                        "dbt build",
                        lambda td=transform_dir: _run_subprocess(
                            "dbt build",
                            [dbt_exe, "build", "--project-dir", td, "--profiles-dir", td],
                            env=env,
                            verbose=verbose,
                        ),
                    )
                )
        else:
            planned.append(
                (
                    "SQLMesh tests",
                    lambda td=transform_dir: _run_subprocess(
                        "SQLMesh tests",
                        [sqlmesh_exe, "-p", td, "test"],
                        env=env,
                        verbose=verbose,
                    ),
                )
            )
            if not test_only:
                planned.append(
                    (
                        "SQLMesh plan & audits",
                        lambda td=transform_dir: _run_subprocess(
                            "SQLMesh plan & audits",
                            [sqlmesh_exe, "-p", td, "plan", "--no-prompts", "--auto-apply"],
                            env=env,
                            verbose=verbose,
                        ),
                    )
                )

    if caps.export and not skip_export and not test_only:
        planned.append(
            (
                "Export (dlt)",
                lambda: _run_subprocess(
                    "Export (dlt)",
                    [py_exe, str(product_dir / "export" / "pipeline.py")],
                    env=env,
                    verbose=verbose,
                ),
            )
        )

    total = len(planned)
    results: list[StepResult] = []
    for idx, (step_name, fn) in enumerate(planned, start=1):
        results.append(
            _execute_step(
                step_name,
                fn,
                index=idx,
                total=total,
                on_start=on_step_start,
                on_done=on_step_done,
            )
        )
    return DevRunResult(product=product_id, steps=[*upstream_steps, *results])


def collect_doctor_checks(root: Path, *, python_bin: str | None = None) -> list[DoctorCheck]:
    """Inspect local toolchain readiness for dpf and per-product execution."""
    checks: list[DoctorCheck] = []

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    checks.append(
        DoctorCheck(
            name="python",
            ok=sys.version_info >= (3, 12),
            detail=f"{py_ver} ({sys.executable})",
            hint="Install Python >= 3.12" if sys.version_info < (3, 12) else "",
        )
    )

    for binary, hint in (
        ("uv", "Install uv: https://docs.astral.sh/uv/"),
        ("git", "Install git to enable affected-product detection"),
    ):
        found = shutil.which(binary)
        if found:
            proc = subprocess.run([found, "--version"], capture_output=True, text=True)
            detail = proc.stdout.strip() or found
            checks.append(DoctorCheck(name=binary, ok=True, detail=detail))
        else:
            checks.append(DoctorCheck(name=binary, ok=False, detail="not found", hint=hint))

    has_platform = (root / "platform.yaml").is_file()
    if has_platform:
        root_venv_py = root / ".venv" / "bin" / "python"
        root_target_py = python_bin or (str(root_venv_py) if root_venv_py.is_file() else "")
        if not root_target_py:
            checks.append(
                DoctorCheck(
                    name="workspace .venv",
                    ok=False,
                    detail=f"missing at {root_venv_py}",
                    hint="Run `uv sync` in the monorepo root",
                )
            )
        else:
            checks.append(DoctorCheck(name="workspace .venv", ok=True, detail=root_target_py))

        import yaml

        from dpf.models import discover_products

        try:
            products = discover_products(root)
        except (FileNotFoundError, ValueError, yaml.YAMLError):
            products = []

        for product in products:
            project_dir = product_project_dir(root, product)
            isolated = project_dir != root
            prod_venv_py = project_dir / ".venv" / "bin" / "python"
            target_py = python_bin or (str(prod_venv_py) if prod_venv_py.is_file() else "")
            sync_cmd = _sync_cmd_str(product.path.as_posix() if isolated else None)
            if isolated:
                venv_name = f"{product.manifest.qualified_id} .venv"
                if not target_py:
                    checks.append(
                        DoctorCheck(
                            name=venv_name,
                            ok=False,
                            detail=f"missing at {prod_venv_py}",
                            hint=f"Run `{sync_cmd}` in the monorepo root",
                        )
                    )
                    continue
                checks.append(DoctorCheck(name=venv_name, ok=True, detail=target_py))
            elif not target_py:
                continue

            for pkg in required_packages_for_product(product):
                proc = subprocess.run(
                    [
                        target_py,
                        "-c",
                        f"import importlib.metadata as m; print(m.version('{pkg}'))",
                    ],
                    capture_output=True,
                    text=True,
                )
                check_name = f"{product.manifest.qualified_id}:{pkg}" if isolated else pkg
                if proc.returncode == 0:
                    checks.append(
                        DoctorCheck(name=check_name, ok=True, detail=proc.stdout.strip())
                    )
                else:
                    detail = (
                        f"not installed in {product.path.as_posix()}/.venv"
                        if isolated
                        else "not installed in workspace .venv"
                    )
                    checks.append(
                        DoctorCheck(
                            name=check_name,
                            ok=False,
                            detail=detail,
                            hint=f"Run `{sync_cmd}` in the monorepo root",
                        )
                    )

    return checks


def _resync_workspace_safe(root: Path, platform: PlatformConfig) -> None:
    """Re-sync non-conflicting workspace files without overwriting locally edited files."""
    from dpf.engine import resolve_workspace
    from dpf.models import discover_products
    from dpf.synthesizer import apply_sync_plan, compute_sync_plan

    products = discover_products(root)
    wir, specs = resolve_workspace(platform, products, root=root)
    actions = compute_sync_plan(root, specs, unmanaged_paths=wir.unmanaged_files)
    apply_sync_plan(root, [a for a in actions if not a.conflict])


def eject_product(root: Path, product_id: str) -> list[Path]:
    """Disconnect a product from dpf sync/check and strip managed headers."""
    from dpf.lifecycle import dump_manifest_roundtrip, load_manifest_roundtrip
    from dpf.models import load_platform_config
    from dpf.synthesizer import strip_managed_header

    product = find_product(root, product_id)
    product_dir = root / product.path
    manifest_path = product_dir / "data-product.yaml"

    candidates = [p for p in sorted(product_dir.rglob("*")) if p.is_file()]
    dp = product.manifest
    workflow_path = (
        root / ".github" / "workflows" / f"product-{dp.metadata.domain}-{dp.metadata.name}.yml"
    )
    if workflow_path.is_file():
        candidates.append(workflow_path)

    stripped: list[Path] = []
    for file_path in candidates:
        try:
            text = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        new_text, count = strip_managed_header(text)
        if count:
            file_path.write_text(new_text, encoding="utf-8")
            stripped.append(file_path.relative_to(root))

    manifest_raw = load_manifest_roundtrip(manifest_path)
    manifest_raw["managed"] = False
    manifest_path.write_text(dump_manifest_roundtrip(manifest_raw), encoding="utf-8")

    _resync_workspace_safe(root, load_platform_config(root))
    return stripped


def eject_product_files(
    root: Path, product_id: str, files: Iterable[str]
) -> tuple[list[str], list[Path]]:
    """Opt specific managed files out of dpf sync/check and strip their managed headers."""
    from dpf.engine import resolve_workspace
    from dpf.ir import FileOwnership
    from dpf.lifecycle import dump_manifest_roundtrip, load_manifest_roundtrip
    from dpf.models import discover_products, load_platform_config, normalize_unmanaged_file
    from dpf.synthesizer import strip_managed_header

    product = find_product(root, product_id)
    if not product.manifest.managed:
        raise ValueError(
            f"Data product '{product_id}' is already fully ejected (managed: false)."
        )

    platform = load_platform_config(root)
    products = discover_products(root)
    _, specs = resolve_workspace(platform, products, root=root)

    managed_relpaths = sorted(
        {
            spec.relative_path.relative_to(product.path).as_posix()
            for spec in specs
            if spec.ownership == FileOwnership.MANAGED
            and spec.relative_path.is_relative_to(product.path)
        }
    )
    managed_set = set(managed_relpaths)
    existing_unmanaged = set(product.manifest.unmanaged_files)
    product_prefix = f"{product.path.as_posix()}/"

    opted_out: list[str] = []
    for raw_file in files:
        cleaned = raw_file.strip().replace("\\", "/")
        if cleaned.startswith(product_prefix):
            cleaned = cleaned[len(product_prefix) :]
        rel = normalize_unmanaged_file(cleaned)
        if rel not in managed_set and rel not in existing_unmanaged:
            raise ValueError(
                f"'{rel}' is not a managed file of '{product_id}'. "
                f"Managed files: {', '.join(managed_relpaths) or 'none'}"
            )
        if rel not in opted_out:
            opted_out.append(rel)

    if not opted_out:
        raise ValueError("Specify at least one --file path to opt out.")

    product_dir = root / product.path
    stripped: list[Path] = []
    for rel in opted_out:
        file_path = product_dir / rel
        if not file_path.is_file():
            continue
        try:
            text = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        new_text, count = strip_managed_header(text)
        if count:
            file_path.write_text(new_text, encoding="utf-8")
            stripped.append(file_path.relative_to(root))

    manifest_path = product_dir / "data-product.yaml"
    manifest_raw = load_manifest_roundtrip(manifest_path)
    unmanaged_list = manifest_raw.get("unmanagedFiles")
    if unmanaged_list is None:
        unmanaged_list = []
        manifest_raw["unmanagedFiles"] = unmanaged_list
    for rel in opted_out:
        if rel not in unmanaged_list:
            unmanaged_list.append(rel)
    manifest_path.write_text(dump_manifest_roundtrip(manifest_raw), encoding="utf-8")

    _resync_workspace_safe(root, platform)
    return opted_out, stripped
