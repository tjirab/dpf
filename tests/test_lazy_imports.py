from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import dpf.cli
import dpf.ux
from dpf.cli import main

_HEAVY_DEPS = ("pydantic", "yaml", "ruamel", "jinja2", "rich", "pygments")


def _run_clean_python(code: str) -> list[str]:
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_cli_import_and_lightweight_commands_avoid_heavy_deps() -> None:
    loaded_on_import = _run_clean_python(
        "import json, sys; import dpf.cli; print(json.dumps(sorted(sys.modules)))"
    )
    for dep in _HEAVY_DEPS:
        assert dep not in loaded_on_import

    for cli_args in (["--version"], ["completion", "zsh"], ["plugins", "--json"]):
        loaded = _run_clean_python(
            "import json, sys; "
            "from click.testing import CliRunner; "
            "from dpf.cli import main; "
            f"res = CliRunner().invoke(main, {cli_args!r}); "
            "assert res.exit_code == 0, res.output; "
            "print(json.dumps(sorted(sys.modules)))"
        )
        for dep in _HEAVY_DEPS:
            assert dep not in loaded, f"{dep} was unexpectedly imported by {cli_args}"


def test_json_check_avoids_rich_and_pygments(tmp_path: Path) -> None:
    repo = tmp_path / "monorepo"
    res = CliRunner().invoke(main, ["init", "acme", "--path", str(repo)])
    assert res.exit_code == 0, res.output

    loaded = _run_clean_python(
        "import json, sys; "
        "from click.testing import CliRunner; "
        "from dpf.cli import main; "
        f"res = CliRunner().invoke(main, ['check', '--json', '--path', {str(repo)!r}]); "
        "assert res.exit_code == 0, res.output; "
        "print(json.dumps(sorted(sys.modules)))"
    )
    assert "rich" not in loaded
    assert "pygments" not in loaded


def test_ux_and_cli_lazy_getattr() -> None:
    from rich.prompt import Confirm, Prompt

    assert dpf.ux.Prompt is Prompt
    assert dpf.ux.Confirm is Confirm
    with pytest.raises(AttributeError):
        _ = dpf.ux.nonexistent_symbol

    from dpf.upgrade import UpgradeError, perform_upgrade

    assert dpf.cli.UpgradeError is UpgradeError
    assert dpf.cli.perform_upgrade is perform_upgrade
    with pytest.raises(AttributeError):
        _ = dpf.cli.nonexistent_symbol


def test_capture_schema_cli_lazy_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "monorepo"
    runner = CliRunner()
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    add_res = runner.invoke(
        main, ["product", "add", "billing/invoices", "--no-install", "--path", str(repo)]
    )
    assert add_res.exit_code == 0

    def _fake_capture(root: Path, product: object, db_path: Path) -> Path:
        out_path = root / product.path / "schemas" / "raw.yaml"  # type: ignore[attr-defined]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("schema: raw_billing_invoices\ntables: {}\n", encoding="utf-8")
        return out_path

    monkeypatch.setattr("dpf.runner.capture_raw_schemas", _fake_capture)
    res = runner.invoke(
        main, ["dev", "billing/invoices", "--capture-schema-only", "--path", str(repo)]
    )
    assert res.exit_code == 0, res.output
    assert "Captured raw schema" in res.output

    res_err = runner.invoke(
        main, ["dev", "missing/product", "--capture-schema-only", "--path", str(repo)]
    )
    assert res_err.exit_code != 0
