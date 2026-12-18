from __future__ import annotations

import ast
import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from click.testing import CliRunner

from dpf.cli import main


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _find_pg_bin(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    hb = Path("/opt/homebrew/bin") / name
    return str(hb) if hb.is_file() else None


@contextmanager
def _ephemeral_postgres(tmp_path: Path) -> Iterator[dict[str, str]]:
    """Provide Postgres connection settings from env (CI) or an ephemeral local cluster."""
    if os.environ.get("DPF_TEST_PG_HOST"):
        yield {
            "host": os.environ["DPF_TEST_PG_HOST"],
            "port": os.environ.get("DPF_TEST_PG_PORT", "5432"),
            "user": os.environ.get("DPF_TEST_PG_USER", "dpf"),
            "password": os.environ.get("DPF_TEST_PG_PASSWORD", "dpf"),
            "database": os.environ.get("DPF_TEST_PG_DATABASE", "dpf"),
        }
        return

    initdb = _find_pg_bin("initdb")
    pg_ctl = _find_pg_bin("pg_ctl")
    psql = _find_pg_bin("psql")
    if not (initdb and pg_ctl and psql):
        pytest.skip("Postgres binaries (initdb/pg_ctl/psql) and DPF_TEST_PG_HOST unavailable")

    pgdata = tmp_path / "pgdata"
    log_file = tmp_path / "postgres.log"
    port = _free_port()

    subprocess.run(
        [initdb, "-D", str(pgdata), "-U", "dpf", "--auth=trust", "--encoding=UTF8"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            pg_ctl,
            "-D",
            str(pgdata),
            "-l",
            str(log_file),
            "-o",
            f"-h 127.0.0.1 -p {port} -c unix_socket_directories=''",
            "start",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        subprocess.run(
            [
                psql,
                "-h",
                "127.0.0.1",
                "-p",
                str(port),
                "-U",
                "dpf",
                "-d",
                "postgres",
                "-c",
                "CREATE DATABASE dpf;",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        yield {
            "host": "127.0.0.1",
            "port": str(port),
            "user": "dpf",
            "password": "dpf",
            "database": "dpf",
        }
    finally:
        subprocess.run(
            [pg_ctl, "-D", str(pgdata), "stop", "-m", "immediate"],
            check=False,
            capture_output=True,
            text=True,
        )


def test_export_pipeline_renders_prod_engine_readers_and_prod_extras(tmp_path: Path) -> None:
    runner = CliRunner()
    for engine, expected_marker in (
        ("postgres", "import psycopg2"),
        ("motherduck", "DPF_MOTHERDUCK_DATABASE"),
        ("snowflake", "import snowflake.connector"),
        ("bigquery", "from google.cloud import bigquery"),
    ):
        repo = tmp_path / f"repo_{engine}"
        init_res = runner.invoke(
            main, ["init", "acme", "--path", str(repo), "--prod-engine", engine]
        )
        assert init_res.exit_code == 0
        assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

        export_py = repo / "products" / "billing" / "invoices" / "export" / "pipeline.py"
        code = export_py.read_text(encoding="utf-8")
        ast.parse(code, filename=str(export_py))
        assert expected_marker in code

        prod_toml = tomllib.loads(
            (repo / "products" / "billing" / "invoices" / "pyproject.toml").read_text(
                encoding="utf-8"
            )
        )
        if engine == "motherduck":
            assert "optional-dependencies" not in prod_toml["project"]
        else:
            prod_deps = prod_toml["project"]["optional-dependencies"]["prod"]
            assert f"dlt[{engine}]>=1.4.0" in prod_deps
            assert f"sqlmesh[{engine}]>=0.140.0" in prod_deps


def test_postgres_credential_mapping_consistency(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "pg_repo"
    assert (
        runner.invoke(
            main, ["init", "acme", "--path", str(repo), "--prod-engine", "postgres"]
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

    product_dir = repo / "products" / "billing" / "invoices"
    sqlmesh_cfg = (product_dir / "transform" / "config.yaml").read_text(encoding="utf-8")
    export_py = (product_dir / "export" / "pipeline.py").read_text(encoding="utf-8")
    secrets_ex = (product_dir / ".dlt" / "secrets.toml.example").read_text(encoding="utf-8")

    for var in ("DPF_PG_HOST", "DPF_PG_PORT", "DPF_PG_USER", "DPF_PG_PASSWORD", "DPF_PG_DATABASE"):
        assert var in sqlmesh_cfg
        assert var in export_py

    assert "[destination.postgres.credentials]" in secrets_ex
    assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0


def test_live_postgres_prod_e2e(tmp_path: Path) -> None:
    missing = [
        pkg
        for pkg in ("dlt", "sqlmesh", "psycopg2", "pyarrow")
        if importlib.util.find_spec(pkg) is None
    ]
    if missing:
        pytest.skip(f"Live Postgres E2E requires runtime packages: {', '.join(missing)}")

    with _ephemeral_postgres(tmp_path) as pg:
        runner = CliRunner()
        repo = tmp_path / "monorepo"
        assert (
            runner.invoke(
                main, ["init", "acme", "--path", str(repo), "--prod-engine", "postgres"]
            ).exit_code
            == 0
        )
        assert (
            runner.invoke(
                main,
                [
                    "product",
                    "add",
                    "billing/invoices",
                    "--path",
                    str(repo),
                    "--owner",
                    "bi@acme.com",
                ],
            ).exit_code
            == 0
        )
        assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0

        product_dir = repo / "products" / "billing" / "invoices"
        export_dir = tmp_path / "pg_exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        fake_home = tmp_path / "home"
        fake_home.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        state_url = (
            f"postgresql://{pg['user']}:{pg['password']}@{pg['host']}:{pg['port']}/{pg['database']}"
        )
        env.update(
            {
                "HOME": str(fake_home),
                "DPF_ENV": "prod",
                "DPF_PROD_ENGINE": "postgres",
                "DPF_SQLMESH_STATE_URL": state_url,
                "DPF_PG_HOST": pg["host"],
                "DPF_PG_PORT": pg["port"],
                "DPF_PG_USER": pg["user"],
                "DPF_PG_PASSWORD": pg["password"],
                "DPF_PG_DATABASE": pg["database"],
                "DESTINATION__POSTGRES__CREDENTIALS__HOST": pg["host"],
                "DESTINATION__POSTGRES__CREDENTIALS__PORT": pg["port"],
                "DESTINATION__POSTGRES__CREDENTIALS__USERNAME": pg["user"],
                "DESTINATION__POSTGRES__CREDENTIALS__PASSWORD": pg["password"],
                "DESTINATION__POSTGRES__CREDENTIALS__DATABASE": pg["database"],
                "DESTINATION__FILESYSTEM__BUCKET_URL": str(export_dir),
            }
        )

        # 1. dlt ingest into Postgres
        subprocess.run(
            [sys.executable, str(product_dir / "ingest" / "pipeline.py")],
            check=True,
            env=env,
            cwd=repo,
        )

        # 2. SQLMesh unit tests + plan against live Postgres prod gateway
        sqlmesh_exe = str(Path(sys.executable).parent / "sqlmesh")
        subprocess.run(
            [sqlmesh_exe, "-p", str(product_dir / "transform"), "test"],
            check=True,
            env=env,
            cwd=repo,
        )
        subprocess.run(
            [
                sqlmesh_exe,
                "-p",
                str(product_dir / "transform"),
                "plan",
                "--no-prompts",
                "--auto-apply",
            ],
            check=True,
            env=env,
            cwd=repo,
        )

        # Verify SQLMesh dialect transpilation from duckdb -> prod dialects via sqlglot
        import sqlglot

        for sql_path in (
            product_dir / "transform" / "models" / "staging" / "stg_invoices.sql",
            product_dir / "transform" / "models" / "marts" / "mart_invoices.sql",
        ):
            select_sql = "SELECT " + sql_path.read_text(encoding="utf-8").split("SELECT", 1)[1]
            for target_dialect in ("snowflake", "bigquery", "postgres", "databricks"):
                transpiled = sqlglot.transpile(select_sql, read="duckdb", write=target_dialect)
                assert len(transpiled) == 1 and "sample_value" in transpiled[0]

        # Verify schema & row parity in Postgres before export
        import psycopg2

        with psycopg2.connect(
            host=pg["host"],
            port=int(pg["port"]),
            user=pg["user"],
            password=pg["password"],
            dbname=pg["database"],
        ) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, sample_value FROM raw_billing_invoices.invoices")
                raw_rows = cur.fetchall()
                cur.execute("SELECT id, sample_value FROM billing_invoices.mart_invoices")
                mart_rows = cur.fetchall()

        assert raw_rows == [("invoices_1", 100)]
        assert mart_rows == [("invoices_1", 100)]

        # 3. dlt export reading from Postgres mart -> Parquet
        subprocess.run(
            [sys.executable, str(product_dir / "export" / "pipeline.py")],
            check=True,
            env=env,
            cwd=repo,
        )

        import pyarrow.parquet as pq

        parquet_files = list(export_dir.rglob("*.parquet"))
        assert parquet_files, f"Expected exported parquet files under {export_dir}"
        table = pq.read_table(parquet_files[0])
        records = table.to_pylist()
        assert len(records) == 1
        assert records[0]["id"] == "invoices_1"
        assert records[0]["sample_value"] == 100
