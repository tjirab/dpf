"""Local DuckDB runner, schema capture, and eject operations for data products."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

from dpf.engine import resolve_workspace
from dpf.models import LoadedProduct, discover_products, load_platform_config
from dpf.synthesizer import apply_sync_plan, compute_sync_plan

_MANAGED_HEADER_RE = re.compile(
    r"^(?:#|--)\s+DO NOT EDIT - Managed by dpf \(sha256:[0-9a-f]{64}\)\n"
)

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


def find_product(root: Path, product_id: str) -> LoadedProduct:
    """Locate a single LoadedProduct by '<domain>/<name>'."""
    for item in discover_products(root):
        if item.manifest.qualified_id == product_id:
            return item
    raise FileNotFoundError(f"Data product '{product_id}' not found under {root / 'products'}")


def resolve_python_executable(root: Path, override: str | None = None) -> str:
    """Resolve the monorepo Python interpreter (.venv/bin/python when available)."""
    if override:
        return override
    venv_py = root / ".venv" / "bin" / "python"
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


def _safe_env(root: Path, db_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("DPF_ENV", "local")
    env["DPF_LOCAL_DUCKDB_PATH"] = str(db_path)
    try:
        (Path.home() / ".sqlmesh").exists()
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

    py_exe = resolve_python_executable(root, python_bin)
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

    out_path = root / product.path / "schemas" / "raw.yaml"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": raw_schema, "tables": normalized}
    out_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return out_path


def run_product_dev(
    root: Path,
    product_id: str,
    *,
    skip_ingest: bool = False,
    skip_export: bool = False,
    capture_schema: bool = True,
    test_only: bool = False,
    python_bin: str | None = None,
) -> None:
    """Execute the local DuckDB development loop for a single data product."""
    product = find_product(root, product_id)
    product_dir = root / product.path
    db_path = product_dir / "local_data" / "warehouse.duckdb"
    py_exe = resolve_python_executable(root, python_bin)
    sqlmesh_exe = str(Path(py_exe).parent / "sqlmesh")
    env = _safe_env(root, db_path)
    caps = product.manifest.capabilities

    if caps.ingestion and not skip_ingest and not test_only:
        subprocess.run(
            [py_exe, str(product_dir / "ingest" / "pipeline.py")],
            check=True,
            env=env,
        )
        if capture_schema and product.manifest.managed:
            capture_raw_schemas(root, product, db_path, python_bin=py_exe)
            platform = load_platform_config(root)
            products = discover_products(root)
            _, specs = resolve_workspace(platform, products, root=root)
            actions = compute_sync_plan(root, specs)
            apply_sync_plan(root, actions)

    if caps.transformation:
        transform_dir = str(product_dir / "transform")
        subprocess.run([sqlmesh_exe, "-p", transform_dir, "test"], check=True, env=env)
        if not test_only:
            subprocess.run(
                [sqlmesh_exe, "-p", transform_dir, "plan", "--no-prompts", "--auto-apply"],
                check=True,
                env=env,
            )

    if caps.export and not skip_export and not test_only:
        subprocess.run(
            [py_exe, str(product_dir / "export" / "pipeline.py")],
            check=True,
            env=env,
        )


def eject_product(root: Path, product_id: str) -> list[Path]:
    """Disconnect a product from dpf sync/check and strip managed headers."""
    product = find_product(root, product_id)
    product_dir = root / product.path
    manifest_path = product_dir / "data-product.yaml"

    stripped: list[Path] = []
    for file_path in sorted(product_dir.rglob("*")):
        if not file_path.is_file():
            continue
        try:
            text = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        new_text, count = _MANAGED_HEADER_RE.subn("", text, count=1)
        if count:
            file_path.write_text(new_text, encoding="utf-8")
            stripped.append(file_path.relative_to(root))

    manifest_raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest_raw["managed"] = False
    manifest_path.write_text(yaml.safe_dump(manifest_raw, sort_keys=False), encoding="utf-8")

    platform = load_platform_config(root)
    products = discover_products(root)
    _, specs = resolve_workspace(platform, products, root=root)
    apply_sync_plan(root, compute_sync_plan(root, specs))
    return stripped
